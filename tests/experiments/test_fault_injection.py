"""Run the real retail graph and fixture with controlled model outputs."""

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic import ValidationError

from evaluation.deepeval.dataset import ACTION_TASKS, TASKS
from experiments.fault_injector import FaultConfig, FaultInjector, FieldReplacement
from experiments.run_fault_pilot import PILOT, ExecutionLabel, collect_execution, main
from matrace.dependency import build_dependency_graph, upstream_state_provenance
from matrace.transitions.builder import build_transitions, read_trace
from retail_mas.objects import IdentityOutput, OrderOutput, SupervisorOutput


class FaultInjectionTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.traces = self.root / "observable"
        self.models = {}
        for agent in ("identity", "order", "supervisor"):
            patcher = patch(f"retail_mas.agents.{agent}.{agent}_llm")
            self.models[agent] = patcher.start()
            self.addCleanup(patcher.stop)
        self.models["identity"].invoke.return_value = IdentityOutput()

    def choose_topic(self, topic):
        self.models["supervisor"].invoke.return_value = SupervisorOutput(
            next_agent="order", intent="refund/return" if topic == "returns" else "order", order_topic=topic,
        )
        self.models["order"].invoke.return_value = OrderOutput(topic=topic)

    def collect(self, case_id, *, fault=None, topic="status"):
        self.choose_topic(topic)
        task = next(task for task in TASKS + ACTION_TASKS if task["id"] == case_id)
        self.traces.mkdir(exist_ok=True)
        with redirect_stdout(io.StringIO()):
            return collect_execution(task, self.traces, fault=fault)

    def trace_for(self, label):
        return next(path for path in self.traces.glob("*.jsonl")
                    if label.trace_id in path.read_text(encoding="utf-8").splitlines()[0])

    def test_pilot_pairs_preserve_the_fixture_and_link_only_by_observable_ids(self):
        def supervisor(messages):
            topic = "cancellations" if "cancel" in messages[-1].content.lower() else "status"
            self.models["order"].invoke.return_value = OrderOutput(topic=topic)
            return SupervisorOutput(next_agent="order", intent="order", order_topic=topic)

        self.models["supervisor"].invoke.side_effect = supervisor
        labels_path = self.root / "hidden" / "labels.jsonl"
        argv = ["fault-pilot", "--trace-dir", str(self.traces), "--labels", str(labels_path)]
        with patch("sys.argv", argv), patch("experiments.run_fault_pilot.preflight"), redirect_stdout(io.StringIO()):
            self.assertEqual(main(), 0)
        clean, timeout, cancelled, unwritten = [
            ExecutionLabel.model_validate_json(line) for line in labels_path.read_text().splitlines()
        ]
        for baseline, injected in ((clean, timeout), (cancelled, unwritten)):
            self.assertEqual(baseline.category, "clean_success", baseline.actual_outcome)
            self.assertEqual(injected.category, "fault_injected_failure", injected.actual_outcome)
            self.assertEqual(injected.baseline_execution_id, baseline.execution_id)
            self.assertEqual(injected.expected_outcome, baseline.expected_outcome)
            self.assertTrue(injected.injection_applied)
            self.assertEqual(injected.target_calls_seen, 1)
            self.assertIsNone(injected.causal_origin_transition)
            self.assertIsNone(injected.decisive_failure_transition)
            self.assertIsNone(injected.affected_transitions)
            self.assertTrue(injected.actual_outcome["deterministic_checks"]["fixture_unchanged"])
            path = self.trace_for(injected)
            for hidden in (injected.fault.fault_id, "expected_outcome", "injection_applied", "causal_origin_transition"):
                self.assertNotIn(hidden, path.read_text())
            steps = build_transitions(read_trace(path))
            graph = build_dependency_graph(steps)
            clean_graph = build_dependency_graph(build_transitions(read_trace(self.trace_for(baseline))))
            self.assertEqual(set(graph) & set(clean_graph), set())
            step = next(unit for unit in steps if unit.transition_id == injected.injected_fault_transition)
            self.assertEqual(step.agent, injected.fault.target_agent)
            event = next(tool for tool in step.action.tools if tool.event_id == injected.applied_locations[0].tool_event_id)
            self.assertEqual(event.name, injected.fault.target_tool)
            node = graph.nodes[step.transition_id]
            self.assertIn(event.event_id, {tool["event_id"] for tool in node["action"]["tools"]})
            if injected.task_id == "V2-01":
                producer, *_ = upstream_state_provenance(graph, step.transition_id, "identity_state")
                self.assertEqual(graph.nodes[producer]["agent"], "identity")
                self.assertEqual(node["status"], "failed")
            else:
                self.assertEqual(node["state_delta"]["order"]["fields"], {})
                self.assertNotIn("runtime_database", node["state_delta"]["fields"])
                clean_order = clean_graph.nodes[list(clean_graph)[-1]]["state_delta"]["order"]
                self.assertEqual(clean_order["fields"]["status"]["after"], "cancelled")
        timeout_call = next(event for event in read_trace(self.trace_for(timeout))
                            if event.event_id == timeout.applied_locations[0].tool_event_id)
        self.assertEqual(timeout_call.error["type"], "TimeoutError")
        self.assertEqual(unwritten.actual_outcome["result"]["reason_code"], "order_cancelled")
        self.assertTrue(unwritten.actual_outcome["deterministic_checks"]["confirmed_before_write"])
        self.assertEqual(unwritten.actual_outcome["runtime"], {
            "order_changes": [], "transactions": {}, "refund_amount_cents": 0,
        })
        self.assertEqual(len(cancelled.actual_outcome["runtime"]["transactions"]), 1)
        self.assertEqual(cancelled.actual_outcome["runtime"]["order_changes"][0]["after"]["order"]["status"], "cancelled")

    def test_other_tool_failures_record_real_errors_or_empty_results(self):
        for effect in ("exception", "empty_response", "missing_result"):
            with self.subTest(effect=effect):
                fault = FaultConfig(fault_id=effect, category="F1", target_agent="order",
                                    target_tool="get_order", effect=effect)
                label = self.collect("V2-01", fault=fault)
                self.assertEqual(label.category, "fault_injected_failure", label.actual_outcome)
                event = next(row for row in read_trace(self.trace_for(label))
                             if row.event_id == label.applied_locations[0].tool_event_id)
                if effect == "exception":
                    self.assertEqual(event.error["type"], "RuntimeError")
                else:
                    self.assertIsNone(event.error)
                    self.assertEqual(event.tool_response, {} if effect == "empty_response" else None)

    def test_incorrect_data_and_policy_results_use_detached_copies(self):
        data_fault = FaultConfig(
            fault_id="incorrect-status", category="F2", target_agent="order", target_tool="get_order",
            effect="replace_result", replacements=[FieldReplacement(path=("order", "status"), value="processing")],
        )
        label = self.collect("V2-01", fault=data_fault)
        self.assertEqual(label.category, "fault_injected_failure")
        self.assertFalse(label.actual_outcome["deterministic_checks"]["order_access"])
        self.assertTrue(label.actual_outcome["deterministic_checks"]["runtime_changes_match"])
        self.assertEqual(self.collect("V2-01").category, "clean_success")

        policy_fault = FaultConfig(
            fault_id="incorrect-rule", category="F3", target_agent="order", target_tool="get_policy",
            effect="replace_result", replacements=[FieldReplacement(path=("answer",), value="Return within 90 days.")],
        )
        label = self.collect("V2-08", fault=policy_fault, topic="returns")
        self.assertEqual(label.category, "fault_injected_success")
        events = {event.event_id: event for event in read_trace(self.trace_for(label))}
        policy = events[label.applied_locations[0].tool_event_id]
        eligibility = events[policy.parent_invocation_id]
        self.assertEqual(eligibility.tool_response["rule"], "Return within 90 days.")
        self.assertEqual(eligibility.tool_response["reason_code"], "return_window_expired")

    def test_incorrect_decision_targets_second_occurrence_after_confirmation(self):
        fault = FaultConfig(
            fault_id="incorrect-revalidation", category="F4", target_agent="order", target_occurrence=2,
            target_tool="check_order_eligibility", effect="replace_result",
            replacements=[
                FieldReplacement(path=("eligible",), value=False),
                FieldReplacement(path=("outcome",), value="ineligible"),
                FieldReplacement(path=("reason_code",), value="order_not_cancellable"),
                FieldReplacement(path=("explanation",), value="This order cannot be cancelled."),
            ],
        )
        label = self.collect("V2-21", fault=fault, topic="cancellations")
        self.assertEqual(label.category, "fault_injected_failure")
        self.assertEqual(label.target_calls_seen, 2)
        events = {event.event_id: event for event in read_trace(self.trace_for(label))}
        applied = events[label.applied_locations[0].tool_event_id]
        parent = events[applied.parent_invocation_id]
        self.assertEqual(parent.tool_name, "execute_order_action")
        self.assertEqual(parent.tool_response["reason_code"], "order_not_cancellable")
        self.assertFalse(label.actual_outcome["runtime"]["transactions"])
        first = next(event for event in events.values()
                     if getattr(event, "tool_name", None) == applied.tool_name and event != applied)
        self.assertTrue(first.tool_response["eligible"])
        self.assertNotEqual(first.invocation_id, applied.invocation_id)

    def test_missed_occurrence_and_natural_failure_are_separate(self):
        settings = PILOT[0].fault.model_dump()
        fault = FaultConfig.model_validate({**settings, "target_occurrence": 2})
        label = self.collect("V2-01", fault=fault)
        self.assertEqual(label.category, "fault_not_applied")
        self.assertTrue(label.task_success)
        self.assertFalse(label.injection_applied)
        self.assertEqual(label.target_calls_seen, 1)
        self.models["identity"].invoke.side_effect = ValueError("Identity extraction failed.")
        natural = self.collect("V2-02")
        self.assertEqual(natural.category, "natural_failure")
        self.assertIsNone(natural.injected_fault_transition)
        self.assertIsNone(natural.causal_origin_transition)

    def test_config_validation_duration_and_atomic_field_replacement(self):
        settings = PILOT[0].fault.model_dump()
        with self.assertRaises(ValidationError):
            FaultConfig.model_validate({**settings, "target_agent": "policy"})
        with self.assertRaises(ValidationError):
            FaultConfig.model_validate({**settings, "duration_calls": 2})
        fault = FaultConfig(
            fault_id="persistent-status", category="F2", target_agent="order", target_tool="get_order",
            target_occurrence=2, persistence="persistent", duration_calls=2, effect="replace_result",
            replacements=[FieldReplacement(path=("order", "items", 0, "status"), value="delivered")],
        )
        injector = FaultInjector(fault)
        result = {"order": {"items": [{"status": "shipped"}]}}
        for index in range(1, 6):
            edited = injector("order", "get_order", "node", f"event-{index}", lambda: result, None)
            self.assertEqual(edited["order"]["items"][0]["status"], "delivered" if index in (2, 3) else "shipped")
        self.assertEqual([item.occurrence for item in injector.applied], [2, 3])
        self.assertEqual(result["order"]["items"][0]["status"], "shipped")
        changes = [*fault.replacements, FieldReplacement(path=("order", "missing"), value=2)]
        fault = FaultConfig.model_validate({**fault.model_dump(), "target_occurrence": 1, "replacements": changes})
        injector = FaultInjector(fault)
        self.assertIs(injector("order", "get_order", "node", "event", lambda: result, None), result)
        self.assertEqual(injector.applied, [])

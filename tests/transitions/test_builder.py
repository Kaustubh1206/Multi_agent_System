"""Phase 4 validation using recorded pilot runs and explicit branched traces."""

import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dataset.utils.file_utils import ROOT
from evaluation.deepeval.dataset import ACTION_TASKS, TASKS
from evaluation.deepeval.runner import run_mas
from matrace.tracing.collector import TraceRecorder
from matrace.transitions.builder import build_transitions, diff_fields, read_trace
from matrace.transitions.schema import TransitionUnit
from retail_mas.objects import IdentityOutput, OrderOutput, SupervisorOutput


class TransitionBuilderTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def pilot_trace(self, case_id, topic):
        task = next(task for task in TASKS + ACTION_TASKS if task["id"] == case_id)
        path = self.directory / f"{case_id}.jsonl"
        with (
            TraceRecorder(path, task_id=case_id) as trace,
            patch("retail_mas.agents.supervisor.supervisor_llm") as supervisor,
            patch("retail_mas.agents.identity.identity_llm") as identity,
            patch("retail_mas.agents.order.order_llm") as order,
            redirect_stdout(io.StringIO()),
        ):
            supervisor.invoke.return_value = SupervisorOutput(next_agent="order", intent="order", order_topic=topic)
            identity.invoke.return_value = IdentityOutput(name="Alex Morgan")
            order.invoke.return_value = OrderOutput(topic=topic)
            _, checks = run_mas(task, trace=trace)
        self.assertTrue(all(checks.values()), checks)
        return path

    def test_clarification_preserves_model_evidence_and_distinct_invocations(self):
        events = list(read_trace(self.pilot_trace("V2-02", "status")))
        units = build_transitions(events)
        self.assertEqual(units, build_transitions(reversed(events)))
        self.assertEqual(len(units), 6)
        first_identity, second_identity = [unit for unit in units if unit.agent == "identity"]
        self.assertNotEqual(first_identity.transition_id, second_identity.transition_id)
        self.assertEqual(first_identity.belief[0].structured_output, {"name": "Alex Morgan", "email": None})
        self.assertEqual(first_identity.action.tools[0].name, "identify_customer")
        self.assertEqual(first_identity.feedback.tools[0].response, {"status": "ambiguous"})
        self.assertEqual(first_identity.action.route.destination, "supervisor")

        paused = next(unit for unit in units if unit.status == "interrupted")
        resumed = next(unit for unit in units if unit.feedback.resumes)
        self.assertEqual(resumed.feedback.resumes[0].interrupted_transition_id, paused.transition_id)
        self.assertIn(paused.transition_id, resumed.parent_ids)
        self.assertEqual(units[-1].state_producers["identity_state"], second_identity.transition_id)
        self.assertEqual(units[-1].feedback.agent_output["agent_result"]["reason_code"], "order_status_found")

    def test_policy_denial_keeps_nested_evidence_and_separate_status(self):
        unit = build_transitions(read_trace(self.pilot_trace("V2-08", "returns")))[-1]
        tools = {tool.name: tool for tool in unit.action.tools}
        feedback = {item.event_id: item for item in unit.feedback.tools}
        eligibility = tools["check_order_eligibility"]
        self.assertEqual(tools["get_policy"].parent_event_id, eligibility.event_id)
        self.assertEqual(feedback[eligibility.event_id].response["reason_code"], "return_window_expired")
        self.assertEqual(unit.status, "completed")
        self.assertEqual(unit.feedback.agent_output["agent_result"]["status"], "denied")
        self.assertIsNone(unit.state_delta.order)

    def test_confirmed_cancellation_computes_the_actual_order_delta(self):
        events = list(read_trace(self.pilot_trace("V2-21", "cancellations")))
        node = next(event for event in events if getattr(event, "database_changes", None))
        node.state_changes = [{"field": "wrong_field", "before": "wrong", "after": "wrong"}]
        unit = build_transitions(events)[-1]
        self.assertNotIn("wrong_field", unit.state_delta.fields)
        self.assertEqual(unit.state_delta.order.order_id, "ORD-2002")
        self.assertEqual(unit.state_delta.order.fields["status"].model_dump(),
                         {"operation": "updated", "before": "pending", "after": "cancelled"})
        runtime = unit.state_delta.fields["runtime_database"]
        self.assertEqual(runtime.before["transaction_count"], 0)
        self.assertEqual(runtime.after["transaction_count"], 1)
        self.assertIn("runtime_database", unit.writes)

    def test_diff_preserves_added_and_removed_nulls_and_boolean_changes(self):
        delta = diff_fields({"removed": None, "changed": {"flag": True}}, {"added": None, "changed": {"flag": 1}})
        self.assertEqual(delta["removed"].operation, "removed")
        self.assertEqual(delta["added"].operation, "added")
        self.assertEqual(delta["changed"].operation, "updated")

    def test_sibling_nodes_keep_their_explicit_dependencies(self):
        events = list(read_trace(self.pilot_trace("V2-08", "returns")))
        parent, child = [event for event in events if event.event_type == "node_invocation"]
        sibling = child.model_copy(update={"event_id": "branch-sibling", "invocation_id": "branch-sibling"})
        units = build_transitions([sibling, *reversed(events)])
        branches = [unit for unit in units if unit.invocation_id in {child.invocation_id, sibling.invocation_id}]
        self.assertEqual(len(branches), 2)
        self.assertEqual(branches[0].step, branches[1].step)
        self.assertEqual(branches[0].control_parent_id, f"tu:{parent.invocation_id}")
        self.assertEqual(branches[0].parent_ids, branches[1].parent_ids)
        self.assertNotIn(branches[0].transition_id, branches[1].parent_ids)
        self.assertNotIn(branches[1].transition_id, branches[0].parent_ids)

    def test_malformed_references_are_rejected(self):
        events = list(read_trace(self.pilot_trace("V2-08", "returns")))
        tool = next(event for event in events if event.event_type == "tool_call")
        index = events.index(tool)
        orphan = tool.model_copy(update={"invocation_id": "missing-node"})
        with self.assertRaisesRegex(ValueError, "unknown or mismatched owning invocation"):
            build_transitions([*events[:index], orphan, *events[index+1:]])
        cycle = tool.model_copy(update={"parent_invocation_id": tool.event_id})
        with self.assertRaisesRegex(ValueError, "cyclic parent or producer links"):
            build_transitions([*events[:index], cycle, *events[index+1:]])

    def test_cli_writes_validated_jsonl_and_leaves_existing_output_intact(self):
        trace = self.pilot_trace("V2-08", "returns")
        path = self.directory / "transitions" / "output.jsonl"
        command = [sys.executable, str(ROOT / "scripts/build_transitions.py"), str(trace), "-o", str(path)]
        first = subprocess.run(command, capture_output=True, text=True, check=True, cwd=self.directory)
        self.assertIn("Wrote 2 Transition Units", first.stdout)
        contents = path.read_bytes()
        rows = [TransitionUnit.model_validate_json(line) for line in contents.splitlines()]
        self.assertEqual([unit.step for unit in rows], [1, 2])
        second = subprocess.run(command, capture_output=True, text=True, cwd=self.directory)
        self.assertNotEqual(second.returncode, 0)
        self.assertEqual(path.read_bytes(), contents)

    def test_cli_rejects_truncated_trace_without_publishing_partial_output(self):
        trace = self.pilot_trace("V2-08", "returns")
        broken = self.directory / "incomplete.jsonl"
        broken.write_text("\n".join(trace.read_text().splitlines()[:-1]) + "\n")
        output = self.directory / "output.jsonl"
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/build_transitions.py"), str(trace), str(broken), "-o", str(output)],
            capture_output=True, text=True, cwd=self.directory,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exactly one execution start and finish", result.stderr)
        self.assertFalse(output.exists())

    def test_schema_rejects_tool_event_without_response_or_error(self):
        trace = self.pilot_trace("V2-08", "returns")
        rows = [json.loads(line) for line in trace.read_text().splitlines()]
        row = next(row for row in rows if row["event_type"] == "tool_call")
        row.pop("tool_response")
        trace.write_text("".join(json.dumps(row) + "\n" for row in rows))
        with self.assertRaisesRegex(ValueError, "requires an observed response or error"):
            build_transitions(read_trace(trace))

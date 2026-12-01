"""Check diagnosis grounding, model retry, and the observable-input boundary."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from langchain_core.messages import HumanMessage
from pydantic import ValidationError

from matrace.analyst.diagnose import analyze_region
from matrace.analyst.evidence import load_analysis_inputs
from matrace.analyst.schema import CandidateRegion, ObservedContext, ObservedOutcome
from matrace.dependency.builder import build_dependency_graph
from matrace.detection.dataset import load_collection
from matrace.detection.regions import AnomalyScore, build_candidate_region
from matrace.tracing.collector import TraceRecorder
from matrace.transitions.builder import build_transitions, read_trace
from tests.detection.test_regions import example_graph, example_scores


def example_region(*, flagged=True, fallback_top_k=1):
    graph = example_graph()
    return CandidateRegion.model_validate(build_candidate_region(
        graph, example_scores(graph, flagged=flagged), fallback_top_k=fallback_top_k,
    ))


def diagnose(region, model):
    context = ObservedContext(
        customer_request="Check my order.",
        observed_outcome=ObservedOutcome(termination="completed", result={"status": "denied"}, error=None),
    )
    return analyze_region(region, context, model, model_name="test-model")


def supported_reply():
    source_ref = {"transition_id": "tu:producer", "path": "/route/destination",
                  "observation": "Identity returned control without resolving the lookup."}
    consumer_ref = {"transition_id": "tu:symptom", "path": "/state_inputs/identity_state/verified",
                    "observation": "Order consumed the identity state."}
    return {
        "status": "diagnosed", "responsible_agent": "identity", "failure_transition_id": "tu:producer",
        "failure_category": "incorrect_decision", "root_cause": "Identity routed before resolving the lookup.",
        "summary": "The order transition consumed state after the identity transition.",
        "affected_transitions": ["tu:symptom", "tu:consumer"], "evidence": [source_ref, consumer_ref],
        "alternative_hypotheses": [], "transition_assessments": [{
            "transition_id": "tu:symptom", "role": "consumed_incorrect_information",
            "explanation": "Order consumed the identity state.", "evidence": [consumer_ref],
        }], "confidence": 0.7, "recovery_possible": True, "guidance": [{
            "agent": "identity", "transition_id": "tu:producer", "instruction": "Recheck identity before order lookup.",
        }],
    }


class AnalystTests(unittest.TestCase):
    def test_can_attribute_an_upstream_lower_scoring_agent_and_its_effects(self):
        model = Mock()
        model.invoke.return_value = supported_reply()
        diagnosis = diagnose(example_region(), model).diagnosis
        self.assertEqual(diagnosis.failure_transition_id, "tu:producer")
        self.assertEqual(diagnosis.transition_assessments[0].role, "consumed_incorrect_information")
        self.assertEqual(diagnosis.guidance[0].agent, "identity")
        self.assertEqual(model.invoke.call_count, 1)
        messages = model.invoke.call_args.args[0]
        prompt = json.loads(messages[1].content)
        self.assertEqual(prompt["candidate_region"]["seed_transition_ids"], ["tu:symptom"])
        self.assertEqual(prompt["context"]["customer_request"], "Check my order.")
        self.assertEqual(prompt["context"]["observed_outcome"]["result"]["status"], "denied")

    def test_retries_an_invalid_reference_and_omits_it_from_the_retry_prompt(self):
        bad_reply = supported_reply()
        bad_reply["evidence"][0]["path"] = "/invented_field"
        model = Mock()
        model.invoke.side_effect = [bad_reply, supported_reply()]
        report = diagnose(example_region(), model)
        self.assertEqual((report.source, report.attempts), ("model", 2))
        self.assertNotIn("invented_field", model.invoke.call_args.args[0][0].content)

    def test_rejects_wrong_agents_foreign_ids_and_unrelated_effects(self):
        for changes in ({"responsible_agent": "supervisor"}, {"affected_transitions": ["tu:far"]},
                        {"affected_transitions": ["tu:producer"]}, {"confidence": 1.1},
                        {"failure_transition_id": "tu:from-other-run"},
                        {"guidance": [{"agent": "policy", "transition_id": "tu:producer", "instruction": "Retry."}]}):
            with self.subTest(changes=changes):
                model = Mock()
                model.invoke.return_value = {**supported_reply(), **changes}
                report = diagnose(example_region(), model)
                self.assertEqual((report.source, report.attempts), ("invalid_model_output", 2))
                self.assertEqual(report.diagnosis.status, "uncertain")
                self.assertIsNone(report.diagnosis.failure_transition_id)

    def test_empty_candidate_skips_model_and_legitimate_denial_can_be_clear(self):
        model = Mock()
        report = diagnose(example_region(flagged=False, fallback_top_k=0), model)
        self.assertEqual((report.source, report.attempts, report.diagnosis.status), ("empty_region", 0, "uncertain"))
        model.invoke.assert_not_called()
        model.invoke.return_value = {
            **report.diagnosis.model_dump(), "status": "no_failure_observed", "summary": "The denial is consistent.",
        }
        report = diagnose(example_region(flagged=False), model)
        self.assertEqual(report.diagnosis.status, "no_failure_observed")
        self.assertIsNone(report.diagnosis.responsible_agent)

    def test_loads_trace_context_without_opening_labels(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            trace_path = root / "traces" / "task.jsonl"
            trace_path.parent.mkdir()
            with TraceRecorder(trace_path, task_id="example-task") as trace:
                initial = {"messages": [HumanMessage(content="Check my order.")]}
                with trace.node("supervisor", initial, 0) as node:
                    node.record({"agent_result": {"status": "denied"}}, "completed", "__end__")
                trace.finish({"status": "denied"}, "completed")

            graph = build_dependency_graph(build_transitions(read_trace(trace_path)))
            packet = build_candidate_region(graph, [AnomalyScore(
                **trace.metadata, transition_id=next(iter(graph)), agent="supervisor", anomaly_score=0.4, anomaly_flag=False,
            )])
            packets = root / "regions.jsonl"
            packets.write_text(json.dumps(packet) + "\n")
            manifest = root / "manifests" / "collections" / "sample.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(json.dumps({
                "schema_version": 1, "collection": "sample", "dataset_version": "retail-v2.0",
                "task_splits": {trace.task_id: "test"}, "labels_file": "missing-ground-truth.jsonl",
                "executions": [{**trace.metadata, "split": "test", "transition_count": 1,
                                "transitions_file": None, "graph_file": None, "trace_file": "traces/task.jsonl"}],
            }))
            collection, _ = load_collection(root, "sample")
            [(region, context)] = load_analysis_inputs(packets, collection, root, "test", [])
            self.assertEqual(region.execution_id, trace.execution_id)
            self.assertEqual(context.customer_request, "Check my order.")
            self.assertEqual(context.observed_outcome.result, {"status": "denied"})
            with self.assertRaises(ValidationError):
                CandidateRegion.model_validate({**packet, "expected_outcome": {"status": "approved"}})
            packet["nodes"][0]["agent"] = "order"
            packets.write_text(json.dumps(packet) + "\n")
            with self.assertRaisesRegex(ValueError, "disagree with the trace"):
                load_analysis_inputs(packets, collection, root, "test", [])

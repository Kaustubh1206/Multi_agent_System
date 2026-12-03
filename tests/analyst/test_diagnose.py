"""Check diagnosis grounding, model retry, and the observable-input boundary."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from langchain_core.messages import AIMessage, HumanMessage
from pydantic import ValidationError

from matrace.analyst.diagnose import analyze_region
from matrace.analyst.evidence import load_analysis_inputs
from matrace.analyst.prompt import SYSTEM_PROMPTS
from matrace.analyst.schema import CandidateRegion, ObservedContext, ObservedOutcome
from matrace.dependency.builder import build_dependency_graph
from matrace.detection.dataset import load_collection
from matrace.detection.regions import AnomalyScore, build_candidate_region
from matrace.tracing.collector import TraceRecorder
from matrace.transitions.builder import build_transitions, read_trace
from tests.detection.test_regions import example_graph, example_scores
from tests.features.test_extractor import pilot_executions


def example_region(*, flagged=True, fallback_top_k=1):
    graph = example_graph()
    return CandidateRegion.model_validate(build_candidate_region(
        graph, example_scores(graph, flagged=flagged), fallback_top_k=fallback_top_k,
    ))


def diagnose(region, model, **options):
    context = ObservedContext(
        customer_request="Check my order.",
        observed_outcome=ObservedOutcome(termination="completed", result={"status": "denied"}, error=None),
    )
    return analyze_region(region, context, model, model_name="test-model", **options)


def supported_draft():
    return {
        "status": "diagnosed", "origin": "T1", "category": "incorrect_decision",
        "cause": "Identity routed before resolving the lookup.",
        "summary": "The order transition consumed state after the identity transition.",
        "affected": ["T2", "T3"], "evidence": ["E2", "E5"],
        "assessments": [{
            "transition": "T2", "role": "consumed_incorrect_information",
            "explanation": "Order consumed the identity state.", "evidence": ["E5"],
        }], "confidence": 0.7, "recovery_possible": True, "guidance": [{
            "transition": "T1", "instruction": "Recheck identity before order lookup.",
        }],
    }


def reply(draft):
    return AIMessage(content=json.dumps(draft))


def pilot_region(task_id, *, faulted):
    units = next(units for units in pilot_executions() if units[0].task_id == task_id and (
        (units[-1].status == "failed" if task_id == "V2-01" else not units[-1].state_delta.order.fields) == faulted
    ))
    graph = build_dependency_graph(units)
    return CandidateRegion.model_validate(build_candidate_region(graph, example_scores(graph), full_trace=True))


def cite_final_step(messages, category, paths, **fields):
    node = json.loads(messages[-1].content)["candidate_region"]["nodes"][-1]
    aliases = {path: alias for alias, path in node["evidence_refs"].items()}
    return reply({
        "status": "diagnosed", "summary": "An observed failure at the final transition.",
        "origin": node["transition_id"], "category": category, "evidence": [aliases[path] for path in paths],
        **fields,
    })


class AnalystTests(unittest.TestCase):
    def test_prompt_experiment_keeps_the_observations_and_schema_fixed(self):
        region = example_region()
        baseline_model = Mock()
        baseline_model.invoke.return_value = reply(supported_draft())
        experiment_model = Mock()
        draft = {key: value for key, value in supported_draft().items() if key != "cause"}
        draft["summary"] = "The earliest observed failure is at the lookup. Its mechanism is unknown."
        experiment_model.invoke.side_effect = [AIMessage(content="Invalid response"), reply(draft)]

        baseline = diagnose(region, baseline_model)
        experiment = diagnose(region, experiment_model, prompt_version=3)
        first = baseline_model.invoke.call_args
        second, retry = experiment_model.invoke.call_args_list
        self.assertEqual((baseline.prompt_version, experiment.prompt_version, experiment.attempts), (2, 3, 2))
        self.assertEqual(first.args[0][0].content, SYSTEM_PROMPTS[2])
        self.assertEqual(second.args[0][0].content, SYSTEM_PROMPTS[3])
        self.assertTrue(retry.args[0][0].content.startswith(SYSTEM_PROMPTS[3] + "\n\n"))
        self.assertEqual(first.args[0][1].content, second.args[0][1].content)
        self.assertEqual(second.args[0][1].content, retry.args[0][1].content)
        self.assertEqual(first.kwargs, second.kwargs)
        self.assertEqual(experiment.diagnosis.failure_transition_id, baseline.diagnosis.failure_transition_id)
        self.assertEqual(experiment.diagnosis.evidence, baseline.diagnosis.evidence)
        self.assertEqual(experiment.diagnosis.guidance, baseline.diagnosis.guidance)

    def test_direct_evidence_requires_a_real_tool_error_and_its_citation(self):
        clean = pilot_region("V2-01", faulted=False)
        faulted = pilot_region("V2-01", faulted=True)
        model = Mock()
        model.invoke.side_effect = lambda messages, **_: cite_final_step(messages, "tool_execution_failure", ["/status"])
        baseline = diagnose(clean, model, prompt_version=3)
        self.assertEqual(baseline.diagnosis.status, "diagnosed")
        self.assertNotIn("require_direct_evidence", baseline.model_dump())

        report = diagnose(clean, model, prompt_version=3, require_direct_evidence=True)
        self.assertEqual(report.source, "invalid_model_output")
        self.assertIn("recorded tool error", report.attempt_issues[0].detail)
        self.assertTrue(report.require_direct_evidence)

        model.reset_mock()
        model.invoke.side_effect = lambda messages, **_: cite_final_step(
            messages, "tool_execution_failure", ["/status"] if model.invoke.call_count == 1 else ["/tools/0/error"],
        )
        report = diagnose(faulted, model, prompt_version=3, require_direct_evidence=True)
        self.assertEqual((report.source, report.attempts), ("model", 2))
        self.assertEqual(report.diagnosis.evidence[0].path, "/tools/0/error")
        refs = json.loads(model.invoke.call_args.args[0][1].content)["candidate_region"]["nodes"][-1]["evidence_refs"]
        error_alias = next(alias for alias, path in refs.items() if path == "/tools/0/error")
        self.assertIn(f"Cite {error_alias}", report.attempt_issues[0].detail)

    def test_direct_evidence_requires_a_conflicting_receipt_and_state_for_the_same_action(self):
        clean = pilot_region("V2-21", faulted=False)
        faulted = pilot_region("V2-21", faulted=True)
        action_index = next(index for index, tool in enumerate(faulted.nodes[-1].tools)
                            if tool.name == "execute_order_action")
        receipt = f"/tools/{action_index}/response"
        model = Mock()

        def stopped_at_claim(messages, **_):
            paths = ["/status", "/order_change"] if model.invoke.call_count == 1 else [receipt, "/order_change"]
            return cite_final_step(messages, "incorrect_action_execution", paths)

        model.invoke.side_effect = stopped_at_claim
        report = diagnose(faulted, model, prompt_version=3, require_direct_evidence=True)
        self.assertEqual((report.source, report.attempts), ("model", 2))
        self.assertEqual({ref.path for ref in report.diagnosis.evidence}, {receipt, "/order_change"})
        self.assertIn("conflicting order change for the same operation", report.attempt_issues[0].detail)

        lacking_state = faulted.model_copy(update={"nodes": [*faulted.nodes[:-1], faulted.nodes[-1].model_copy(
            update={"order_change": None},
        )]})
        unrelated_delta = faulted.nodes[-1].order_change.model_copy(update={"operation_id": "unrelated-action"})
        unrelated_state = faulted.model_copy(update={"nodes": [*faulted.nodes[:-1], faulted.nodes[-1].model_copy(
            update={"order_change": unrelated_delta},
        )]})
        for name, region, paths in (("matching", clean, [receipt, "/order_change"]),
                                    ("missing", lacking_state, [receipt]),
                                    ("different operation", unrelated_state, [receipt, "/order_change"])):
            with self.subTest(state=name):
                model.invoke.side_effect = lambda messages, **_: cite_final_step(messages, "incorrect_action_execution", paths)
                report = diagnose(region, model, prompt_version=3, require_direct_evidence=True)
                self.assertEqual(report.source, "invalid_model_output")
                self.assertEqual(report.diagnosis.status, "uncertain")

    def test_citation_only_retry_repairs_references_and_preserves_the_diagnosis(self):
        region = pilot_region("V2-21", faulted=True)
        model = Mock()

        def incomplete_draft(messages, **_):
            return cite_final_step(
                messages, "incorrect_action_execution", ["/status", "/order_change"],
                cause="The receipt and recorded order state disagree.", confidence=0.75,
            )

        model.invoke.side_effect = incomplete_draft
        baseline = diagnose(region, model, prompt_version=3)
        baseline_call = model.invoke.call_args
        model.reset_mock()

        def repair(messages, **_):
            if model.invoke.call_count == 1:
                return incomplete_draft(messages)
            node = json.loads(messages[-1].content)["candidate_region"]["nodes"][-1]
            action_index = next(index for index, tool in enumerate(node["tools"]) if tool["name"] == "execute_order_action")
            aliases = {path: alias for alias, path in node["evidence_refs"].items()}
            return reply({"evidence": [aliases[f"/tools/{action_index}/response"], aliases["/order_change"]]})

        model.invoke.side_effect = repair
        report = diagnose(region, model, prompt_version=3, require_direct_evidence=True, citation_only_retry=True)
        first, retry = model.invoke.call_args_list
        self.assertEqual(first, baseline_call)
        self.assertEqual(first.args[0][1].content, retry.args[0][1].content)
        self.assertEqual(retry.kwargs["format"]["required"], ["evidence"])
        self.assertEqual(set(retry.kwargs["format"]["properties"]), {"evidence"})
        self.assertEqual((report.source, report.attempts), ("model", 2))
        self.assertTrue(report.citation_only_retry)
        self.assertEqual(report.attempt_issues[0].retry_strategy, "citation_only")
        self.assertIn(report.attempt_issues[0].detail, retry.args[0][0].content)
        self.assertEqual(report.diagnosis.model_dump(exclude={"evidence"}), baseline.diagnosis.model_dump(exclude={"evidence"}))
        self.assertEqual([ref.path.rsplit("/", 1)[-1] for ref in report.diagnosis.evidence], ["response", "order_change"])

    def test_citation_only_retry_rejects_an_incomplete_or_changed_diagnosis(self):
        region = pilot_region("V2-21", faulted=True)
        for changes, kind in (({}, "evidence_validation"), ({"origin": "T1"}, "schema_validation")):
            with self.subTest(changes=changes):
                model = Mock()

                def incomplete_repair(messages, **_):
                    initial = cite_final_step(messages, "incorrect_action_execution", ["/order_change"])
                    if model.invoke.call_count == 1:
                        return initial
                    return reply({"evidence": json.loads(initial.content)["evidence"], **changes})

                model.invoke.side_effect = incomplete_repair
                report = diagnose(region, model, require_direct_evidence=True, citation_only_retry=True)
                self.assertEqual((report.source, report.attempts), ("invalid_model_output", 2))
                self.assertEqual(report.diagnosis.status, "uncertain")
                self.assertEqual(report.attempt_issues[0].retry_strategy, "citation_only")
                self.assertEqual(report.attempt_issues[1].kind, kind)

    def test_citation_only_retry_lets_model_reassess_without_supporting_evidence(self):
        region = pilot_region("V2-21", faulted=False)
        model = Mock()

        def reconsider(messages, **_):
            if model.invoke.call_count == 1:
                return cite_final_step(messages, "incorrect_action_execution", ["/order_change"])
            return reply({"status": "no_failure_observed", "summary": "The receipt matches the order state."})

        model.invoke.side_effect = reconsider
        report = diagnose(region, model, require_direct_evidence=True, citation_only_retry=True)
        self.assertEqual((report.source, report.attempts), ("model", 2))
        self.assertEqual(report.diagnosis.status, "no_failure_observed")
        self.assertIsNone(report.attempt_issues[0].retry_strategy)
        self.assertEqual(model.invoke.call_args.kwargs["format"], "json")

    def test_can_attribute_an_upstream_lower_scoring_agent_and_its_effects(self):
        model = Mock()
        model.invoke.return_value = reply(supported_draft())
        report = diagnose(example_region(), model)
        diagnosis = report.diagnosis
        self.assertEqual((report.source, report.prompt_version, report.attempt_issues), ("model", 2, []))
        self.assertEqual(diagnosis.failure_transition_id, "tu:producer")
        self.assertEqual(diagnosis.responsible_agent, "identity")
        self.assertEqual(diagnosis.transition_assessments[0].role, "consumed_incorrect_information")
        self.assertEqual(diagnosis.guidance[0].agent, "identity")
        self.assertEqual(diagnosis.evidence[1].path, "/state_inputs/identity_state")
        self.assertEqual(json.loads(diagnosis.evidence[1].observation), {"verified": True})
        self.assertEqual(model.invoke.call_count, 1)
        messages = model.invoke.call_args.args[0]
        prompt = json.loads(messages[1].content)
        self.assertEqual(prompt["candidate_region"]["seed_transition_ids"], ["T2"])
        self.assertEqual(prompt["candidate_region"]["edges"][0]["source"], "T1")
        self.assertEqual(model.invoke.call_args.kwargs["format"]["required"], ["status", "summary"])
        self.assertEqual(prompt["context"]["customer_request"], "Check my order.")
        self.assertEqual(prompt["context"]["observed_outcome"]["result"]["status"], "denied")

    def test_retries_an_invalid_reference_and_omits_it_from_the_retry_prompt(self):
        model = Mock()
        model.invoke.side_effect = [reply({**supported_draft(), "evidence": ["invented_reference"]}), reply(supported_draft())]
        report = diagnose(example_region(), model)
        self.assertEqual((report.source, report.attempts), ("model", 2))
        self.assertEqual(report.attempt_issues[0].kind, "evidence_validation")
        self.assertEqual(model.invoke.call_args.kwargs["format"], "json")
        self.assertNotIn("invented_reference", model.invoke.call_args.args[0][0].content)

    def test_rejects_wrong_agents_foreign_ids_ungrounded_evidence_and_unrelated_effects(self):
        for changes in ({"responsible_agent": "supervisor"}, {"affected": ["tu:far"]}, {"affected": ["T1"]},
                        {"origin": "T0"}, {"confidence": 1.1}, {"evidence": ["E5"]},
                        {"guidance": [{"transition": "T4", "instruction": "Retry."}]}):
            with self.subTest(changes=changes):
                model = Mock()
                model.invoke.return_value = reply({**supported_draft(), **changes})
                report = diagnose(example_region(), model)
                self.assertEqual((report.source, report.attempts), ("invalid_model_output", 2))
                self.assertEqual(len(report.attempt_issues), 2)
                self.assertEqual(report.diagnosis.status, "uncertain")
                self.assertIsNone(report.diagnosis.failure_transition_id)

    def test_reports_empty_output_and_truncation(self):
        model = Mock()
        model.invoke.side_effect = [AIMessage(content=""), AIMessage(
            content='{"status":"diagnosed",', response_metadata={"done_reason": "length"},
        )]
        report = diagnose(example_region(), model)
        self.assertEqual(report.source, "invalid_model_output")
        self.assertEqual([issue.kind for issue in report.attempt_issues], ["empty_output", "output_limit"])

    def test_empty_candidate_skips_model_and_legitimate_denial_can_be_clear(self):
        model = Mock()
        report = diagnose(example_region(flagged=False, fallback_top_k=0), model)
        self.assertEqual((report.source, report.attempts, report.diagnosis.status), ("empty_region", 0, "uncertain"))
        model.invoke.assert_not_called()
        model.invoke.return_value = reply({"status": "no_failure_observed", "summary": "The denial is consistent."})
        report = diagnose(example_region(flagged=False), model)
        self.assertEqual((report.source, report.diagnosis.status), ("model", "no_failure_observed"))
        self.assertIsNone(report.diagnosis.responsible_agent)

    def test_model_can_abstain_with_a_minimal_response(self):
        model = Mock()
        model.invoke.side_effect = [AIMessage(content="I need more information."), reply({
            "status": "uncertain", "summary": "The recorded payment is plausible but cannot be verified.",
        })]
        report = diagnose(example_region(flagged=False), model)
        self.assertEqual((report.source, report.diagnosis.status), ("model", "uncertain"))
        self.assertEqual([issue.kind for issue in report.attempt_issues], ["invalid_json"])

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

"""Verify that the guidance pilot uses observed operations and checks paired outcomes."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from experiments.recovery_guidance_pilot import EXPECTED_STRATEGIES, evaluate_guidance
from matrace.analyst.recovery_guidance import assess_recovery
from matrace.dependency.builder import build_dependency_graph
from tests.analyst.test_diagnose import cite_final_step, diagnose, pilot_region, reply
from tests.features.test_extractor import pilot_executions


def pilot_diagnosis(task_id, *, faulted, category, tool_name, evidence):
    region = pilot_region(task_id, faulted=faulted)
    units = next(units for units in pilot_executions() if units[0].execution_id == region.execution_id)
    index = next(index for index, tool in enumerate(region.nodes[-1].tools) if tool.name == tool_name)
    model = Mock()
    model.invoke.side_effect = lambda messages, **_: cite_final_step(
        messages, category, [path.format(index=index) for path in evidence],
    )
    return diagnose(region, model).diagnosis, build_dependency_graph(units)


class RecoveryGuidanceTests(unittest.TestCase):
    def test_guidance_uses_only_observed_tool_arguments_and_error(self):
        diagnosis, graph = pilot_diagnosis(
            "V2-01", faulted=True, category="tool_execution_failure", tool_name="get_order",
            evidence=["/tools/{index}/error"],
        )
        model = Mock()
        model.invoke.return_value = reply({"strategy": "retry_read_once"})
        result = assess_recovery(diagnosis, graph, model)
        self.assertEqual(result["status"], "guided")
        self.assertEqual(result["guidance"]["transition_id"], diagnosis.failure_transition_id)
        self.assertEqual(result["guidance"]["agent"], "order")
        self.assertIn("at most once", result["guidance"]["instruction"])
        packet = json.loads(model.invoke.call_args.args[0][1].content)
        self.assertEqual(set(packet), {"agent", "tool", "arguments", "evidence"})
        self.assertEqual(packet["evidence"]["tool_error"]["type"], "TimeoutError")

    def test_cancellation_reconciliation_rejects_retry_and_requires_the_cited_mismatch(self):
        model = Mock()
        options = {"category": "incorrect_action_execution", "tool_name": "execute_order_action",
                   "evidence": ["/tools/{index}/response", "/order_change"]}
        diagnosis, graph = pilot_diagnosis("V2-21", faulted=False, **options)
        self.assertEqual(assess_recovery(diagnosis, graph, model)["status"], "unsupported_evidence")
        model.invoke.assert_not_called()

        diagnosis, graph = pilot_diagnosis("V2-21", faulted=True, **options)
        missing_receipt = diagnosis.model_copy(update={"evidence": diagnosis.evidence[1:]})
        self.assertEqual(assess_recovery(missing_receipt, graph, model)["status"], "unsupported_evidence")
        model.invoke.assert_not_called()
        for strategy, expected_status in (("retry_read_once", "unsupported_strategy"),
                                          ("abstain", "abstained"), ("invented", "invalid_model_output")):
            with self.subTest(strategy=strategy):
                model.invoke.return_value = reply({"strategy": strategy})
                result = assess_recovery(diagnosis, graph, model)
                self.assertEqual(result["status"], expected_status)
                self.assertIsNone(result["guidance"])
        model.invoke.return_value = reply({"strategy": "reconcile_action"})
        result = assess_recovery(diagnosis, graph, model)
        self.assertEqual(result["status"], "guided")
        self.assertIn("order state and transaction ledger", result["guidance"]["instruction"])
        self.assertIn("customer confirmation", result["guidance"]["instruction"])

    def test_pilot_requires_all_injection_matches_expected_actions_and_zero_clean_guidance(self):
        pairs, reports, assessments = [], {}, {}
        for task_id, strategy in EXPECTED_STRATEGIES.items():
            faulted, clean = f"{task_id}-faulted", f"{task_id}-clean"
            pairs.append({
                "task_id": task_id, "verified": True, "target_agent": "order", "clean": {"execution_id": clean},
                "faulted": {"execution_id": faulted, "target_transition_id": faulted, "target_event_id": "recorded"},
            })
            for key in (faulted, clean):
                reports[key] = SimpleNamespace(diagnosis=SimpleNamespace(
                    status="diagnosed", failure_transition_id=key, responsible_agent="order",
                ))
            assessments[faulted] = {"guidance": {"instruction": "test"}, "strategy": strategy, "tool_event_id": "recorded"}
            assessments[clean] = {"guidance": None}

        check = evaluate_guidance(pairs, reports, assessments)
        self.assertTrue(check["passed"])
        self.assertEqual(check["metrics"]["injection_location_matches"], 3)
        wrong_tool = {**assessments["V2-01-faulted"], "tool_event_id": "other"}
        self.assertFalse(evaluate_guidance(pairs, reports, {**assessments, "V2-01-faulted": wrong_tool})["passed"])
        self.assertFalse(evaluate_guidance(pairs, reports, {**assessments, "V2-01-clean": wrong_tool})["passed"])
        self.assertFalse(evaluate_guidance([{**pairs[0], "verified": False}, *pairs[1:]], reports, assessments)["passed"])

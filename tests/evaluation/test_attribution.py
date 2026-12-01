"""Check offline attribution metrics and the execution identity join."""

import unittest

from evaluation.attribution import evaluate_attribution
from evaluation.detection import ExecutionEvidence
from matrace.analyst.schema import AnalysisResult, Diagnosis, EvidenceReference, RecoveryGuidance
from matrace.dependency.builder import build_dependency_graph
from tests.dependency.test_builder import unit


def sample_graph(key):
    return build_dependency_graph([
        unit("tu:injected", 1, "order", route="policy", execution=key),
        unit("tu:origin", 2, "policy", parent="tu:injected", route="order", execution=key),
        unit("tu:later", 3, "order", parent="tu:origin", execution=key),
    ])


def identity(graph):
    return {key: graph.graph[key] for key in ("execution_id", "trace_id", "task_id")}


def label(graph, category, success, *, injection=False, origin=None):
    return ExecutionEvidence(
        **identity(graph), category=category, task_success=success, injection_applied=injection,
        injected_fault_transition="tu:injected" if injection else None, causal_origin_transition=origin,
    )


def report(graph, status="uncertain", *, source="model", primary=None):
    agent = graph.nodes[primary]["agent"] if primary else None
    diagnosis = Diagnosis(
        status=status, responsible_agent=agent, failure_transition_id=primary,
        failure_category="other" if primary else None, root_cause="Test diagnosis." if primary else None,
        summary="Test report.", affected_transitions=[], alternative_hypotheses=[], transition_assessments=[],
        evidence=[EvidenceReference(transition_id=primary, path="/status", observation="Test.")] if primary else [],
        confidence=0.5, recovery_possible=True if primary else None,
        guidance=[RecoveryGuidance(agent=agent, transition_id=primary, instruction="Verify the lookup.")] if primary else [],
    )
    return AnalysisResult(**identity(graph), model="test-model", seed_strategy="top_k_fallback", source=source,
                          attempts=1, diagnosis=diagnosis)


class AttributionTests(unittest.TestCase):
    def test_matches_by_identity_and_scores_causal_origins_and_injection_locations_separately(self):
        graphs = {key: sample_graph(key) for key in ("clean", "wrong-step", "abstention", "invalid", "natural", "missing")}
        reports = [
            report(graphs["abstention"]),
            report(graphs["clean"], "no_failure_observed"),
            report(graphs["invalid"], source="invalid_model_output"),
            report(graphs["wrong-step"], "diagnosed", primary="tu:later"),
            report(graphs["natural"], "diagnosed", primary="tu:origin"),
        ]
        labels = {
            "clean": label(graphs["clean"], "clean_success", True),
            "wrong-step": label(graphs["wrong-step"], "fault_injected_failure", False, injection=True, origin="tu:origin"),
            "abstention": label(graphs["abstention"], "fault_injected_failure", False, injection=True),
            "invalid": label(graphs["invalid"], "natural_failure", False),
            "natural": label(graphs["natural"], "natural_failure", False, origin="tu:origin"),
        }
        result = evaluate_attribution(reports, graphs, labels)
        metrics = result["metrics"]
        self.assertEqual(metrics["evaluated_executions"], 5)
        self.assertEqual(metrics["missing_execution_ids"], ["missing"])
        self.assertEqual(metrics["primary_diagnosis_coverage"], 2 / 5)
        self.assertEqual(metrics["executions_with_guidance"], 2)
        self.assertEqual(metrics["by_execution_category"]["clean_success"]["no_failure_observed"], 1)
        self.assertEqual(metrics["by_execution_category"]["fault_injected_failure"]["uncertain"], 1)
        self.assertEqual(metrics["by_task_outcome"]["failure"]["invalid_model_output"], 1)
        self.assertEqual(metrics["causal_origin"]["joint_accuracy"], 0.5)
        self.assertEqual(metrics["causal_origin"]["mean_absolute_step_distance"], 0.5)
        self.assertEqual(metrics["injection_location"]["agent_accuracy"], 0.5)
        self.assertEqual(metrics["injection_location"]["step_accuracy"], 0)
        self.assertEqual(metrics["injection_location"]["step_distance_cases"], 1)
        self.assertEqual(metrics["injection_location"]["mean_absolute_step_distance"], 2)
        self.assertEqual(result["executions"][0]["execution_category"], "fault_injected_failure")

    def test_labeled_abstentions_are_misses_and_unavailable_labels_produce_null_rates(self):
        graph = sample_graph("case")
        metrics = evaluate_attribution(
            [report(graph)], {"case": graph},
            {"case": label(graph, "fault_injected_success", True, injection=True)},
        )["metrics"]
        self.assertEqual(metrics["injection_location"]["step_accuracy"], 0)
        self.assertIsNone(metrics["injection_location"]["mean_absolute_step_distance"])
        self.assertEqual(metrics["causal_origin"]["labeled_executions"], 0)
        self.assertIsNone(metrics["causal_origin"]["step_accuracy"])

    def test_rejects_missing_or_mismatched_labels_and_duplicate_reports(self):
        graph = sample_graph("case")
        graphs = {"case": graph}
        result = report(graph, "no_failure_observed")
        evidence = label(graph, "clean_success", True)
        with self.assertRaisesRegex(ValueError, "Missing evaluator label"):
            evaluate_attribution([result], graphs, {})
        with self.assertRaisesRegex(ValueError, "Evaluator label disagrees"):
            evaluate_attribution([result], graphs, {"case": evidence.model_copy(update={"trace_id": "wrong"})})
        with self.assertRaisesRegex(ValueError, "Duplicate Analyst report"):
            evaluate_attribution([result, result], graphs, {"case": evidence})
        with self.assertRaisesRegex(ValueError, "Analyst report disagrees"):
            evaluate_attribution([result.model_copy(update={"task_id": "wrong"})], graphs, {"case": evidence})

    def test_rejects_predictions_and_verified_targets_that_disagree_with_the_graph(self):
        graph = sample_graph("case")
        result = report(graph, "diagnosed", primary="tu:injected")
        wrong_agent = result.model_copy(update={"diagnosis": result.diagnosis.model_copy(update={"responsible_agent": "policy"})})
        evidence = label(graph, "fault_injected_failure", False, injection=True)
        with self.assertRaisesRegex(ValueError, "Predicted transition and agent disagree"):
            evaluate_attribution([wrong_agent], {"case": graph}, {"case": evidence})
        with self.assertRaisesRegex(ValueError, "Verified causal origin disagrees"):
            evaluate_attribution([result], {"case": graph}, {"case": evidence.model_copy(
                update={"causal_origin_transition": "outside-execution"},
            )})

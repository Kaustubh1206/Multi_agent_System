"""Exercise one-hop selection, score joins, and evaluation isolation."""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import networkx as nx

from dataset.utils.file_utils import ROOT, csv_text_lines, read_json
from evaluation.detection import ExecutionEvidence
from evaluation.regions import evaluate_regions
from matrace.dependency import build_dependency_graph
from matrace.detection.regions import AnomalyScore, build_candidate_region
from matrace.features.dataset import ROW_METADATA
from matrace.features.extractor import FEATURE_COLUMNS
from tests.dependency.test_builder import unit


def example_graph():
    producer = unit("tu:producer", 2, "identity", parent="tu:root", writes=("identity_state",))
    symptom = unit("tu:symptom", 4, "order", parent="tu:temporal", route="policy",
                   reads={"identity_state": "tu:producer"}).model_copy(update={
                       "observation": {"identity_state": {"verified": True}, "messages": ["repeated history"]},
                   })
    return build_dependency_graph([
        unit("tu:root", 1, "supervisor", route="identity"),
        producer,
        unit("tu:temporal", 3, "supervisor"),
        symptom,
        unit("tu:consumer", 5, "policy", parent="tu:symptom", route="order"),
        unit("tu:far", 6, "order", parent="tu:consumer", route="__end__"),
    ])


def example_scores(graph, *, flagged=True):
    return [
        AnomalyScore(
            **{key: graph.graph[key] for key in ("execution_id", "trace_id", "task_id")},
            transition_id=node, agent=graph.nodes[node]["agent"],
            anomaly_score=.8 if node == "tu:symptom" else .5,
            anomaly_flag=flagged and node == "tu:symptom",
        )
        for node in graph
    ]


class CandidateRegionsTests(unittest.TestCase):
    def test_one_hop_includes_low_score_producer_and_uses_only_data_and_control(self):
        graph = example_graph()
        region = build_candidate_region(graph, reversed(example_scores(graph)), fallback_top_k=3)
        self.assertEqual(region["seed_strategy"], "threshold")
        self.assertEqual(region["seed_transition_ids"], ["tu:symptom"])
        self.assertEqual([node["transition_id"] for node in region["nodes"]],
                         ["tu:producer", "tu:symptom", "tu:consumer"])
        producer, symptom, consumer = region["nodes"]
        self.assertEqual(producer["roles"], ["predecessor"])
        self.assertFalse(producer["anomaly_flag"])
        self.assertEqual(consumer["roles"], ["successor"])
        self.assertEqual(symptom["state_inputs"], {"identity_state": {"verified": True}})
        self.assertEqual(
            [(edge["source"], edge["target"], edge["type"]) for edge in region["edges"]],
            [("tu:producer", "tu:symptom", "data"), ("tu:symptom", "tu:consumer", "control")],
        )

    def test_ranked_fallback_and_abstention_keep_recorded_flags(self):
        graph = example_graph()
        scores = example_scores(graph, flagged=False)
        ranked = build_candidate_region(graph, list(reversed(scores)), fallback_top_k=2)
        self.assertEqual(ranked["seed_strategy"], "top_k_fallback")
        self.assertEqual(ranked["seed_transition_ids"], ["tu:symptom", "tu:root"])
        self.assertTrue(all(not node["anomaly_flag"] for node in ranked["nodes"]))
        abstained = build_candidate_region(graph, scores, fallback_top_k=0)
        self.assertEqual(abstained["seed_strategy"], "abstain")
        self.assertEqual(abstained["nodes"], [])
        self.assertEqual(abstained["edges"], [])
        self.assertEqual(abstained["full_transition_count"], 6)
        with self.assertRaisesRegex(ValueError, "one anomaly score per transition"):
            build_candidate_region(graph, scores[:-1])
        with self.assertRaisesRegex(ValueError, "duplicate score"):
            build_candidate_region(graph, [*scores, scores[-1]])

    def test_causal_origin_and_injection_location_have_independent_coverage(self):
        graph = example_graph()
        region = build_candidate_region(graph, example_scores(graph))
        label = ExecutionEvidence.model_validate({
            **{key: graph.graph[key] for key in ("execution_id", "trace_id", "task_id")},
            "category": "fault_injected_failure", "task_success": False, "injection_applied": True,
            "injected_fault_transition": "tu:symptom", "causal_origin_transition": "tu:producer",
        })
        graphs, evidence = {"execution-1": graph}, {"execution-1": label}
        metrics = evaluate_regions([region], graphs, evidence)
        self.assertEqual(metrics["causal_origin"]["seed_coverage"], 0)
        self.assertEqual(metrics["causal_origin"]["region_coverage"], 1)
        self.assertEqual(metrics["injection_location"]["seed_coverage"], 1)
        self.assertEqual(metrics["selected_transition_fraction"], .5)

        abstained = build_candidate_region(graph, example_scores(graph, flagged=False), fallback_top_k=0)
        metrics = evaluate_regions([abstained], graphs, evidence)
        self.assertEqual(metrics["causal_origin"]["region_coverage"], 0)
        self.assertEqual(metrics["injection_location"]["region_coverage"], 0)
        evidence["execution-1"] = label.model_copy(update={"causal_origin_transition": None})
        metrics = evaluate_regions([region], graphs, evidence)
        self.assertIsNone(metrics["causal_origin"]["region_coverage"])
        self.assertEqual(metrics["injection_location"]["region_coverage"], 1)

    def test_cli_builds_identical_packets_with_or_without_evaluator_labels(self):
        graph = example_graph()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "graphs").mkdir()
            (root / "manifests" / "collections").mkdir(parents=True)
            (root / "graphs" / "example.jsonl").write_text(json.dumps(nx.node_link_data(graph, edges="edges")) + "\n")
            (root / "manifests" / "collections" / "sample.json").write_text(json.dumps({
                "schema_version": 1, "collection": "sample", "dataset_version": "retail-v2.0",
                "task_splits": {"TASK-1": "test"}, "labels_file": "labels.jsonl",
                "executions": [{
                    **{key: graph.graph[key] for key in ("execution_id", "trace_id", "task_id")},
                    "split": "test", "transition_count": len(graph), "transitions_file": None,
                    "graph_file": "graphs/example.jsonl",
                }],
            }))
            score_file = root / "scores.csv"
            columns = (*ROW_METADATA, "agent", "anomaly_score", "anomaly_flag")
            rows = ([*(getattr(score, key) for key in columns), *([0] * len(FEATURE_COLUMNS))]
                    for score in example_scores(graph))
            score_file.write_text("\n".join(csv_text_lines((*columns, *FEATURE_COLUMNS), rows)) + "\n")
            command = [
                sys.executable, "-m", "experiments.identify_candidate_regions",
                "--collection", "sample", "--data-dir", temporary, "--scores", str(score_file),
            ]
            subprocess.run([*command, "--output-dir", str(root / "observable")], cwd=ROOT,
                           check=True, capture_output=True, text=True)
            (root / "labels.jsonl").write_text(json.dumps({
                **{key: graph.graph[key] for key in ("execution_id", "trace_id", "task_id")},
                "category": "fault_injected_failure", "task_success": False, "injection_applied": True,
                "injected_fault_transition": "tu:symptom", "causal_origin_transition": "tu:producer",
                "expected_outcome": "hidden evaluator evidence",
            }) + "\n")
            subprocess.run([*command, "--output-dir", str(root / "evaluated"), "--evaluate"], cwd=ROOT,
                           check=True, capture_output=True, text=True)
            packets = (root / "observable" / "test_regions.jsonl").read_bytes()
            self.assertEqual(packets, (root / "evaluated" / "test_regions.jsonl").read_bytes())
            self.assertNotIn(b"causal_origin_transition", packets)
            self.assertNotIn(b"hidden evaluator evidence", packets)
            coverage = read_json(root / "evaluated" / "test_region_coverage.json")
            self.assertEqual(coverage["metrics"]["causal_origin"]["region_hits"], 1)

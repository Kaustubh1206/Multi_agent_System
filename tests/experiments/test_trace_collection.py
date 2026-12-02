"""Exercise collection and import using the real graph with controlled models."""

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from experiments.audit_development_pilot import build_diagnostics
from experiments.collect_traces import main
from experiments.trace_corpus import collection_paths, scenario_splits
from experiments.validate_development_pilot import evaluate_pilot
from matrace.analyst.schema import CandidateRegion
from matrace.detection.dataset import load_collection
from matrace.detection.regions import load_region_graphs
from matrace.features.dataset import ROW_METADATA, extract_collection
from retail_mas.objects import IdentityOutput, OrderOutput, SupervisorOutput


class TraceCollectionTests(unittest.TestCase):
    def test_collect_and_reimport_clean_failed_and_applied_successful_runs(self):
        cases = ("V2-01", "V2-02", "V2-08", "V2-21")
        models = {"qwen3:4b": "test-supervisor", "qwen3:0.6b": "test-specialist"}
        with (
            TemporaryDirectory() as temporary,
            patch("retail_mas.agents.supervisor.supervisor_llm") as supervisor,
            patch("retail_mas.agents.order.order_llm") as order,
            patch("retail_mas.agents.identity.identity_llm") as identity,
            patch("experiments.collect_traces.preflight", return_value=models) as preflight,
            redirect_stdout(io.StringIO()),
        ):
            root = Path(temporary)

            def route(messages):
                query = messages[-1].content.lower()
                if "cancel" in query:
                    topic, intent = "cancellations", "order"
                elif "where" in query:
                    topic, intent = "status", "order"
                else:
                    topic, intent = "returns", "refund/return"
                order.invoke.return_value = OrderOutput(topic=topic)
                return SupervisorOutput(next_agent="order", intent=intent, order_topic=topic)

            supervisor.invoke.side_effect = route
            identity.invoke.return_value = IdentityOutput()
            args = ["collect", "--collection", "sample", "--data-dir", temporary,
                    *(argument for task in cases for argument in ("--case", task))]
            with patch.object(sys, "argv", args):
                self.assertEqual(main(), 0)

            paths = collection_paths(root, "sample")
            manifest = json.loads(paths["manifest"].read_text())
            labels = [json.loads(row) for row in paths["labels"].read_text().splitlines()]
            self.assertEqual(manifest["ollama_model_digests"], models)
            self.assertEqual(len(labels), 8)
            self.assertEqual({label["category"] for label in labels},
                             {"clean_success", "fault_injected_failure", "fault_injected_success"})
            self.assertEqual(len(paths["graphs"].read_text().splitlines()), 8)
            self.assertEqual(len(list(paths["traces"].glob("*.jsonl"))), 8)
            by_id = {execution["execution_id"]: execution for execution in manifest["executions"]}
            for label in labels:
                baseline = label["baseline_execution_id"]
                if baseline:
                    self.assertEqual(by_id[baseline]["split"], by_id[label["execution_id"]]["split"])
                self.assertTrue((root / by_id[label["execution_id"]]["trace_file"]).exists())
            for name in ("graphs", "transitions", "manifest"):
                contents = paths[name].read_text()
                self.assertNotIn('"injection_applied"', contents)
                self.assertNotIn('"expected_outcome"', contents)

            with patch.object(sys, "argv", ["collect", "--collection", "imported", "--data-dir", temporary,
                                            "--from-traces", str(paths["traces"]), "--from-labels",
                                            str(paths["labels"])]):
                self.assertEqual(main(), 0)
            imported = collection_paths(root, "imported")
            self.assertEqual(imported["labels"].read_bytes(), paths["labels"].read_bytes())
            self.assertEqual(imported["transitions"].read_bytes(), paths["transitions"].read_bytes())
            self.assertEqual(imported["graphs"].read_bytes(), paths["graphs"].read_bytes())
            imported_manifest = json.loads(imported["manifest"].read_text())
            self.assertIsNone(imported_manifest["ollama_model_digests"])
            self.assertEqual(imported_manifest["task_splits"], manifest["task_splits"])
            preflight.assert_called_once_with(None)

            report = evaluate_pilot(root, "sample")
            self.assertEqual(report["pairs_verified"], 3)
            timeout, exception, write = report["pairs"]
            self.assertEqual(timeout["faulted"]["tool_error_type"], "TimeoutError")
            self.assertEqual(exception["clean"]["tool_status"], "ambiguous")
            self.assertTrue(exception["faulted"]["scripted_prefix_matches"])
            self.assertFalse(exception["faulted"]["scripted_turns_match"])
            self.assertEqual(write["clean"]["order"]["after_status"], "cancelled")
            self.assertEqual(write["faulted"]["tool_status"], "completed")
            self.assertEqual(write["faulted"]["order"]["after_status"], "pending")

            collection, _ = load_collection(root, "sample")
            graphs = load_region_graphs(collection, root, "train")
            scored = [{**{key: row[key] for key in ROW_METADATA}, "anomaly_score": 0.4, "anomaly_flag": False,
                       "agent": graphs[row["execution_id"]].nodes[row["transition_id"]]["agent"]}
                      for row in extract_collection(collection, root)["train"]]
            packets, audit = build_diagnostics(graphs, scored, report["pairs"])
            self.assertEqual(packets, build_diagnostics(graphs, scored, [])[0])
            self.assertEqual(len(audit), 6)
            all_regions = {key: [CandidateRegion.model_validate_json(packet) for packet in payloads]
                           for key, payloads in packets.items()}
            for raw, enriched in zip(all_regions["rule_seeds"], all_regions["rule_evidence"], strict=True):
                self.assertEqual(raw.seed_transition_ids, enriched.seed_transition_ids)
                self.assertFalse(any(node.observed_violations for node in raw.nodes))
            expected = {"V2-01": "tool_error", "V2-02": "tool_error", "V2-21": "action_state_mismatch"}
            self.assertEqual({row["task_id"]: row["variants"]["rule_evidence"]["target_observed_violations"][0]
                              for row in audit if row["side"] == "faulted"}, expected)
            self.assertTrue(all(len(region.nodes) == region.full_transition_count for region in all_regions["full_trace"]))

            trace_path = root / by_id[write["faulted"]["execution_id"]]["trace_file"]
            events = [json.loads(row) for row in trace_path.read_text().splitlines()]
            mutation = next(event["database_changes"] for event in events if event.get("database_changes"))
            mutation["after"]["status"] = "cancelled"
            trace_path.write_text("".join(json.dumps(event) + "\n" for event in events))
            inconsistent = evaluate_pilot(root, "sample")
            self.assertEqual(inconsistent["pairs_verified"], 2)
            self.assertFalse(inconsistent["pairs"][2]["checks"]["cancellation_write_suppressed"])

    def test_splits_are_reproducible_for_the_same_catalog(self):
        tasks = [f"task-{index:02}" for index in range(32)]
        splits = scenario_splits(tasks, 42)
        self.assertEqual(splits, scenario_splits(reversed(tasks), 42))
        self.assertEqual(list(splits.values()).count("train"), 22)
        self.assertEqual(list(splits.values()).count("validation"), 5)
        self.assertEqual(list(splits.values()).count("test"), 5)

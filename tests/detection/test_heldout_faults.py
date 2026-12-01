"""Follow a held-out extension from recorded controls through frozen scoring."""

import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dataset.utils.file_utils import ROOT, read_json, read_jsonl
from experiments.collect_heldout_faults import DEFAULT_PLAN, main as collect_heldout
from experiments.collect_traces import main as collect_base
from experiments.trace_corpus import collection_paths
from matrace.detection.isolation_forest import load_detector
from retail_mas.objects import IdentityOutput, OrderOutput, SupervisorOutput


class HeldoutFaultTests(unittest.TestCase):
    def test_extension_scores_new_faults_with_the_original_frozen_detector(self):
        models = {"qwen3:4b": "test-supervisor", "qwen3:0.6b": "test-specialist"}
        with (
            TemporaryDirectory() as temporary,
            patch("retail_mas.agents.supervisor.supervisor_llm") as supervisor,
            patch("retail_mas.agents.order.order_llm") as order,
            patch("retail_mas.agents.identity.identity_llm") as identity,
            patch("experiments.collect_traces.preflight", return_value=models),
            patch("experiments.collect_heldout_faults.preflight", return_value=models) as preflight,
            redirect_stdout(io.StringIO()),
        ):
            root = Path(temporary)

            def route(messages):
                topic = "status" if "where" in messages[-1].content.lower() else "returns"
                order.invoke.return_value = OrderOutput(topic=topic)
                return SupervisorOutput(
                    next_agent="order", order_topic=topic, intent="order" if topic == "status" else "refund/return",
                )

            supervisor.invoke.side_effect = route
            identity.invoke.return_value = IdentityOutput()
            with patch.object(sys, "argv", [
                "collect", "--collection", "base", "--data-dir", temporary, "--clean-only",
                "--case", "V2-01", "--case", "V2-08", "--case", "V2-09",
            ]):
                self.assertEqual(collect_base(), 0)

            plan_path = root / "plan.json"
            test_plan = next(plan for plan in read_json(DEFAULT_PLAN) if plan["task_id"] == "V2-09")
            invalid_plan = {**test_plan, "task_id": "V2-08"}
            plan_path.write_text(json.dumps([invalid_plan]))
            extension_args = [
                "heldout", "--base-collection", "base", "--collection", "extension",
                "--data-dir", temporary, "--fault-plan", str(plan_path),
            ]
            with patch.object(sys, "argv", extension_args), redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit):
                    collect_heldout()
                self.assertIn("already assigned to test", error.getvalue())
            preflight.assert_not_called()

            base = collection_paths(root, "base")
            original_manifest = base["manifest"].read_bytes()
            original_labels = base["labels"].read_bytes()
            plan_path.write_text(json.dumps([test_plan]))
            with patch.object(sys, "argv", extension_args):
                self.assertEqual(collect_heldout(), 0)
            extension = collection_paths(root, "extension")
            self.assertEqual(base["manifest"].read_bytes(), original_manifest)
            self.assertEqual(base["labels"].read_bytes(), original_labels)
            parent = json.loads(original_manifest)
            extended = read_json(extension["manifest"])
            self.assertEqual(extended["heldout_from"], parent["collection"])
            self.assertEqual(extended["task_splits"], parent["task_splits"])
            control, injected = list(read_jsonl(extension["labels"]))
            self.assertEqual(control["category"], "clean_success")
            self.assertEqual(injected["baseline_execution_id"], control["execution_id"])
            self.assertEqual(injected["category"], "fault_injected_failure")
            self.assertTrue(injected["injection_applied"])
            self.assertEqual({run["split"] for run in extended["executions"]}, {"test"})
            original = next(run for run in parent["executions"] if run["execution_id"] == control["execution_id"])
            copied = next(run for run in extended["executions"] if run["execution_id"] == control["execution_id"])
            self.assertEqual((root / original["trace_file"]).read_bytes(), (root / copied["trace_file"]).read_bytes())

            def run(*args):
                return subprocess.run([sys.executable, *args, "--data-dir", temporary], cwd=ROOT, check=True,
                                      capture_output=True, text=True)

            for name in ("base", "extension"):
                run("scripts/extract_features.py", "--collection", name)
            model_dir = root / "model"
            run("-m", "experiments.train_detector", "--collection", "base", "--model-dir", str(model_dir))
            model_path = model_dir / "detector.joblib"
            saved = model_path.read_bytes()
            detector = load_detector(model_path)
            results = root / "results"
            run("-m", "experiments.evaluate_detection", "--collection", "extension",
                "--model-dir", str(model_dir), "--output-dir", str(results))
            report = read_json(results / "test_evaluation.json")
            self.assertEqual(report["collection"], "base")
            self.assertEqual(report["evaluation_collection"], "extension")
            self.assertEqual(report["threshold"], detector.threshold)
            self.assertEqual(report["metrics"]["injected_transitions"], 1)
            self.assertEqual(model_path.read_bytes(), saved)

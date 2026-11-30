"""Verify clean-only fitting, frozen thresholds and known-location metrics."""

import csv
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from dataset.utils.file_utils import ROOT
from evaluation.detection import ExecutionEvidence, evaluate_scores
from matrace.detection.isolation_forest import feature_matrix, fit_detector, load_detector
from matrace.features.dataset import ROW_METADATA, csv_lines
from matrace.features.extractor import FEATURE_COLUMNS


def transition(execution, step):
    values = {"agent_order": 1, "status_completed": 1, "latency_ms": step + len(execution), "in_degree": step}
    return {
        "execution_id": execution, "trace_id": f"trace-{execution}", "task_id": f"task-{execution}",
        "transition_id": f"tu:{execution}-{step}",
        "features": [values.get(column, 0) for column in FEATURE_COLUMNS],
    }


def execution_label(execution, category="clean_success", targets=()):
    applied = bool(targets)
    return {
        "execution_id": execution, "trace_id": f"trace-{execution}", "task_id": f"task-{execution}",
        "category": category, "task_success": category in ("clean_success", "fault_injected_success"),
        "fault": {"category": "F1"} if applied else None, "injection_applied": applied,
        "applied_locations": [{"invocation_id": target.removeprefix("tu:")} for target in targets],
        "injected_fault_transition": targets[0] if targets else None,
    }


class DetectorTests(unittest.TestCase):
    def test_cli_train_calibrate_and_score_without_labels(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "features" / "sample" / "master"
            directory.mkdir(parents=True)
            manifest_dir = root / "manifests" / "collections"
            manifest_dir.mkdir(parents=True)
            label_path = root / "labels.jsonl"
            model_dir = root / "model"
            results = root / "results"
            runs = {
                "clean-train": ("train", "clean_success", 12),
                "failed-train": ("train", "natural_failure", 4),
                "fault-train": ("train", "fault_injected_failure", 3),
                "clean-validation": ("validation", "clean_success", 8),
                "fault-validation": ("validation", "fault_injected_success", 3),
                "clean-test": ("test", "clean_success", 7),
            }
            records = {key: [transition(key, step) for step in range(count)] for key, (_, _, count) in runs.items()}
            manifest = {
                "schema_version": 1, "collection": "sample", "dataset_version": "retail-v2.0",
                "task_splits": {f"task-{key}": split for key, (split, _, _) in runs.items()},
                "labels_file": label_path.name,
                "executions": [{
                    **{field: records[key][0][field] for field in ("execution_id", "trace_id", "task_id")},
                    "split": split, "transition_count": count, "transitions_file": None, "graph_file": None,
                } for key, (split, _, count) in runs.items()],
            }
            (manifest_dir / "sample.json").write_text(json.dumps(manifest))
            (directory / "schema.json").write_text(json.dumps({
                "schema_version": 1, "collection": "sample", "dataset_version": "retail-v2.0",
                "columns": FEATURE_COLUMNS,
            }))
            labels = [execution_label(key, category, (f"tu:{key}-1",) if category.startswith("fault_") else ())
                      for key, (_, category, _) in runs.items()]
            label_path.write_text("".join(json.dumps(label) + "\n" for label in labels))
            for split in ("train", "validation"):
                rows = [row for key, (kind, _, _) in runs.items() if kind == split for row in records[key]]
                (directory / f"{split}.csv").write_text("\n".join(csv_lines(rows, FEATURE_COLUMNS)) + "\n")

            args = ["--collection", "sample", "--data-dir", temporary, "--model-dir", str(model_dir)]
            subprocess.run([sys.executable, "-m", "experiments.train_detector", *args, "--feature-set",
                            "transition-only"], cwd=ROOT, check=True, capture_output=True, text=True)
            detector = load_detector(model_dir / "detector.joblib")
            self.assertEqual((detector.training_executions, detector.training_transitions), (1, 12))
            self.assertEqual((detector.calibration_executions, detector.calibration_transitions), (1, 8))
            self.assertNotIn("in_degree", detector.columns)
            clean_validation = records["clean-validation"]
            reference = -detector.model.score_samples(feature_matrix(clean_validation, detector.columns))
            self.assertAlmostEqual(detector.threshold, np.quantile(reference, .95))

            test_rows = records["clean-test"]
            (directory / "test.csv").write_text("\n".join(csv_lines(test_rows, FEATURE_COLUMNS)) + "\n")
            label_path.unlink()
            subprocess.run([sys.executable, "-m", "experiments.evaluate_detection", *args,
                            "--output-dir", str(results), "--score-only"], cwd=ROOT, check=True,
                           capture_output=True, text=True)
            with (results / "test_scores.csv").open(newline="") as source:
                reader = csv.DictReader(source)
                self.assertEqual(reader.fieldnames, [*ROW_METADATA, "agent", "anomaly_score", "anomaly_flag", *detector.columns])
                rows = list(reader)
            self.assertEqual(len(rows), len(test_rows))
            for row, score in zip(rows, detector.scores(test_rows), strict=True):
                self.assertEqual(row["agent"], "order")
                self.assertAlmostEqual(float(row["anomaly_score"]), score)
                self.assertEqual(row["anomaly_flag"], str(score > detector.threshold))
            self.assertFalse((results / "test_evaluation.json").exists())

    def test_injected_success_is_a_target_and_other_faulted_steps_are_unlabeled(self):
        labels = {
            "clean": ExecutionEvidence.model_validate(execution_label("clean")),
            "fault": ExecutionEvidence.model_validate(
                execution_label("fault", "fault_injected_success", ("tu:fault-1",)),
            ),
            "natural": ExecutionEvidence.model_validate(execution_label("natural", "natural_failure")),
            "harness": ExecutionEvidence.model_validate(
                execution_label("harness", "execution_error", ("tu:harness-0",)),
            ),
        }
        scores = [
            {**transition(key, step), "anomaly_score": score, "anomaly_flag": score > .5}
            for key, step, score in [
                ("clean", 0, .2), ("clean", 1, .6), ("fault", 0, .9),
                ("fault", 1, .8), ("natural", 0, .7), ("harness", 0, .98),
            ]
        ]
        report = evaluate_scores(scores, labels)
        self.assertEqual(report["injected_transitions"], 1)
        self.assertEqual(report["transitions_without_step_labels"], 3)
        self.assertEqual(report["clean_false_positive_rate"], .5)
        self.assertEqual(report["hit_at_k"], {"1": 0, "3": 1, "5": 1})
        self.assertEqual(report["injected_transition_recall"], 1)
        self.assertEqual(report["average_precision"], 1)
        self.assertAlmostEqual(report["f1"], 2 / 3)
        clean_only = evaluate_scores(scores[:2], labels)
        self.assertIsNone(clean_only["average_precision"])
        self.assertIsNone(clean_only["injected_transition_recall"])
        self.assertIsNone(clean_only["hit_at_k"]["1"])
        labels["fault"] = labels["fault"].model_copy(update={"injected_fault_transition": "tu:fault-0"})
        with self.assertRaisesRegex(ValueError, "Primary fault location"):
            evaluate_scores(scores, labels)

    def test_empty_clean_validation_fails_before_threshold_can_be_chosen(self):
        with self.assertRaisesRegex(ValueError, "validation split for calibration"):
            fit_detector([transition("train", 0)], [], collection="sample", dataset_version="retail-v2.0")

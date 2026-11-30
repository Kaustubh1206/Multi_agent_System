"""Verify observable consistency signals, split integrity, and numeric export."""

import csv
import json
import shutil
import subprocess
import sys
import unittest
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

from dataset.utils.file_utils import ROOT
from matrace.dependency.builder import build_dependency_graph, read_transition_units
from matrace.features import FEATURE_COLUMNS, FEATURE_GROUPS, extract_execution_features
from matrace.features.dataset import ROW_METADATA, SPLITS, Collection, export_collection
from matrace.features.extractor import local_features
from matrace.transitions.schema import TransitionUnit


PILOT = ROOT / "data" / "transitions" / "phase5-pilot.jsonl"


def pilot_executions():
    executions = defaultdict(list)
    for unit in read_transition_units(PILOT):
        executions[unit.execution_id].append(unit)
    return list(executions.values())


class FeatureExtractionTests(unittest.TestCase):
    def test_real_pilot_flags_timeout_and_missing_write_from_observed_evidence(self):
        cancellation = []
        status = []
        for units in pilot_executions():
            graph = build_dependency_graph(units)
            features = dict(extract_execution_features(units, graph))
            first, last = units[0], units[-1]
            head = dict(zip(FEATURE_COLUMNS, features[first.transition_id], strict=True))
            final = dict(zip(FEATURE_COLUMNS, features[last.transition_id], strict=True))
            self.assertEqual(head["agent_supervisor"], 1)
            self.assertEqual(head["descendant_count"], len(units) - 1)
            self.assertEqual(final["ancestor_count"], len(units) - 1)
            self.assertGreater(final["incoming_data_edge_count"], 0)
            self.assertEqual(final["agent_order"], 1)

            if last.task_id == "V2-21":
                cancellation.append(final)
                self.assertEqual(final["action_receipt_count"], 1)
                self.assertEqual(final["action_cancel_order"], 1)
                self.assertEqual(final["action_state_mismatch_count"], int(not last.state_delta.order.fields))
            else:
                status.append(final)
                self.assertEqual(final["tool_get_order"], 1)
                self.assertEqual(final["tool_error_count"], int(last.status == "failed"))
                self.assertEqual(final["empty_tool_response_count"], 0)
                self.assertEqual(final["missing_output_count"], 0)
        self.assertEqual(sorted(row["order_modified_count"] for row in cancellation), [0, 1])
        self.assertEqual(sorted(row["exception_present"] for row in status), [0, 1])

    def test_missing_empty_and_error_free_denial_are_distinct(self):
        last = next(units[-1] for units in pilot_executions()
                    if units[-1].task_id == "V2-01" and units[-1].status == "failed")
        for response, expected in [(None, (0, 1)), ({}, (1, 0)), ({"status": "unavailable"}, (0, 0))]:
            feedback = last.feedback.tools[0].model_copy(update={"error": None, "response": response})
            changed = last.model_copy(update={"feedback": last.feedback.model_copy(update={"tools": [feedback]})})
            counts = local_features(changed)
            self.assertEqual((counts["empty_tool_response_count"], counts["missing_output_count"]), expected)
            self.assertEqual(counts["tool_error_count"], 0)

    def test_policy_reason_can_contradict_observed_return_window(self):
        last = next(unit for unit in read_transition_units(PILOT.with_name("pilot.jsonl"))
                    if unit.task_id == "V2-08" and unit.agent == "order")
        eligibility_id = next(tool.event_id for tool in last.action.tools if tool.name == "check_order_eligibility")
        self.assertEqual(local_features(last)["policy_mismatch_count"], 0)
        tools = [
            result.model_copy(update={"response": {**result.response, "days_since_delivery": 20, "window_days": 30}})
            if result.event_id == eligibility_id else result
            for result in last.feedback.tools
        ]
        changed = last.model_copy(update={"feedback": last.feedback.model_copy(update={"tools": tools})})
        self.assertEqual(local_features(changed)["policy_mismatch_count"], 1)

    def test_renaming_identifiers_preserves_every_numeric_feature(self):
        units = next(units for units in pilot_executions() if units[0].task_id == "V2-21")
        tokens = {
            units[0].execution_id: "changed-execution", units[0].trace_id: "changed-trace",
            units[0].task_id: "changed-task", "ORD-2002": "ORD-9999", "CUS-202": "CUS-999",
        }
        tokens.update({unit.invocation_id: f"changed-invocation-{unit.step}" for unit in units})
        renamed = []
        for unit in units:
            payload = unit.model_dump_json()
            for original, replacement in tokens.items():
                payload = payload.replace(original, replacement)
            renamed.append(TransitionUnit.model_validate_json(payload))
        original_rows = list(extract_execution_features(units, build_dependency_graph(units)))
        renamed_rows = list(extract_execution_features(renamed, build_dependency_graph(renamed)))
        self.assertNotEqual(original_rows[0][0], renamed_rows[0][0])
        self.assertEqual([row[1] for row in original_rows], [row[1] for row in renamed_rows])

    def collection(self, root):
        for directory in ("transitions", "graphs", "manifests/collections", "ground_truth"):
            (root / directory).mkdir(parents=True)
        shutil.copyfile(PILOT, root / "transitions" / "pilot.jsonl")
        graph_path = root / "graphs" / "pilot.jsonl"
        shutil.copyfile(ROOT / "data" / "graphs" / "phase5-pilot.jsonl", graph_path)
        (root / "ground_truth" / "unreadable.jsonl").write_text("This is deliberately invalid JSON.\n")
        splits = {"V2-01": "train", "V2-21": "validation", "audit": "test"}
        manifest = {
            "schema_version": 1, "collection": "pilot", "dataset_version": "retail-v2.0",
            "task_splits": splits, "labels_file": "ground_truth/unreadable.jsonl",
            "executions": [{
                "task_id": units[0].task_id, "trace_id": units[0].trace_id, "execution_id": units[0].execution_id,
                "split": splits[units[0].task_id], "transition_count": len(units),
                "transitions_file": "transitions/pilot.jsonl", "graph_file": "graphs/pilot.jsonl",
            } for units in pilot_executions()] + [{
                "task_id": "audit", "trace_id": "audit-trace", "execution_id": "audit-execution",
                "split": "test", "transition_count": 0, "transitions_file": None, "graph_file": None,
            }],
        }
        (root / "manifests/collections/pilot.json").write_text(json.dumps(manifest))
        return manifest, graph_path

    def test_cli_exports_split_vectors_without_reading_label_file(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.collection(root)
            command = [sys.executable, str(ROOT / "scripts/extract_features.py"), "--collection", "pilot",
                       "--data-dir", temporary]
            subprocess.run(command, cwd=root, check=True, capture_output=True, text=True)
            output = root / "features" / "pilot"
            schema = json.loads((output / "schema.json").read_text())
            self.assertEqual(schema["columns"], list(FEATURE_COLUMNS))
            self.assertEqual(schema["metadata_columns"], list(ROW_METADATA))
            self.assertEqual(schema["groups"]["graph"], list(FEATURE_GROUPS["graph"]))
            self.assertEqual(schema["mode"], "post_execution")
            self.assertEqual(schema["executions_without_units"], 1)
            for split, task_id, count in (("train", "V2-01", 12), ("validation", "V2-21", 10), ("test", None, 0)):
                rows = [json.loads(line) for line in (output / f"{split}.jsonl").read_text().splitlines()]
                self.assertEqual(len(rows), count)
                self.assertEqual(schema["splits"][split]["rows"], count)
                with (output / f"{split}.csv").open(newline="") as source:
                    reader = csv.DictReader(source)
                    self.assertEqual(reader.fieldnames, [*ROW_METADATA, *FEATURE_COLUMNS])
                    flat_rows = list(reader)
                self.assertEqual(len(flat_rows), count)
                for row, flat in zip(rows, flat_rows, strict=True):
                    self.assertEqual(set(row), {"task_id", "execution_id", "trace_id", "transition_id", "features"})
                    self.assertEqual(row["task_id"], task_id)
                    self.assertEqual(len(row["features"]), len(FEATURE_COLUMNS))
                    self.assertTrue(all(type(value) in (int, float) for value in row["features"]))
                    self.assertEqual([flat[field] for field in ROW_METADATA], [row[field] for field in ROW_METADATA])
                    self.assertEqual([json.loads(flat[column]) for column in FEATURE_COLUMNS], row["features"])
            original = (output / "train.jsonl").read_bytes()
            repeated = subprocess.run(command, cwd=root, capture_output=True, text=True)
            self.assertNotEqual(repeated.returncode, 0)
            self.assertEqual((output / "train.jsonl").read_bytes(), original)

            original_csv = {split: (output / f"{split}.csv").read_bytes() for split in SPLITS}
            for split in SPLITS:
                (output / f"{split}.csv").unlink()
            (root / "manifests/collections/pilot.json").unlink()
            del schema["metadata_columns"]
            (output / "schema.json").write_text(json.dumps(schema))

            validation = output / "validation.jsonl"
            original_validation = validation.read_text()
            lines = original_validation.splitlines()
            malformed = json.loads(lines[0])
            malformed["features"][0] = "not numeric"
            lines[0] = json.dumps(malformed)
            validation.write_text("\n".join(lines) + "\n")
            result = subprocess.run([*command, "--from-jsonl"], cwd=root, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("finite numeric features", result.stderr)
            self.assertFalse(list(output.glob("*.csv")))

            validation.write_text(original_validation)
            subprocess.run([*command, "--from-jsonl"], cwd=root, check=True, capture_output=True, text=True)
            for split, expected in original_csv.items():
                self.assertEqual((output / f"{split}.csv").read_bytes(), expected)
            self.assertEqual((output / "train.jsonl").read_bytes(), original)

    def test_rejects_cross_split_and_unobserved_graph_inputs(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, graph_path = self.collection(root)
            output = root / "features" / "pilot"
            collection = Collection.model_validate(manifest)
            collection.executions[0].split = "test"
            with self.assertRaisesRegex(ValueError, "splits disagree"):
                export_collection(collection, root, output)

            collection = Collection.model_validate(manifest)
            collection.executions[0].transitions_file = "ground_truth/unreadable.jsonl"
            with self.assertRaisesRegex(ValueError, "Expected a transitions JSONL path"):
                export_collection(collection, root, output)

            rows = [json.loads(line) for line in graph_path.read_text().splitlines()]
            rows[0]["edges"].pop()
            graph_path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            with self.assertRaisesRegex(ValueError, "Stored graph and Transition Units disagree"):
                export_collection(Collection.model_validate(manifest), root, output)
            self.assertFalse(output.exists())

    def test_master_export_and_deferred_splits_preserve_the_existing_vectors(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            _, graph_path = self.collection(root)
            command = [sys.executable, str(ROOT / "scripts/extract_features.py"), "--collection", "pilot",
                       "--data-dir", temporary]

            def run(*flags, check=True):
                return subprocess.run([*command, *flags], cwd=root, check=check, capture_output=True, text=True)

            run("--master")
            master = root / "features" / "pilot" / "master"
            self.assertEqual({path.name for path in master.iterdir()}, {"master.csv", "master.jsonl", "schema.json"})
            with (master / "master.csv").open(newline="") as source:
                reader = csv.DictReader(source)
                self.assertEqual(reader.fieldnames, [*ROW_METADATA, *FEATURE_COLUMNS])
                self.assertEqual(len(list(reader)), 22)

            csv_path = master / "master.csv"
            original = csv_path.read_text()
            csv_path.write_text(original + original.splitlines()[1] + "\n")
            rejected = run("--split-master", check=False)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("Duplicate transition ID", rejected.stderr)
            self.assertFalse((master / "train.csv").exists())
            csv_path.write_text(original)
            run("--split-master")

            legacy = root / "legacy"
            run("--output-dir", str(legacy))
            for split in SPLITS:
                self.assertEqual((master / f"{split}.csv").read_bytes(), (legacy / f"{split}.csv").read_bytes())
            graph_path.unlink()
            train = legacy / "train.jsonl"
            train_rows = [json.loads(line) for line in train.read_text().splitlines()]
            train_rows[0]["expected_outcome"] = "evaluator-only"
            train.write_text("".join(json.dumps(row) + "\n" for row in train_rows))
            run("--output-dir", str(legacy), "--master", "--from-jsonl")
            self.assertEqual((legacy / "master" / "master.csv").read_bytes(), csv_path.read_bytes())
            self.assertEqual((legacy / "master" / "master.jsonl").read_bytes(), (master / "master.jsonl").read_bytes())

"""Exercise legacy and versioned paths with real readers and staged artifacts."""

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import networkx as nx
from langchain_core.messages import HumanMessage

from dataset.fixture import load_fixture
from dataset.paths import collection_artifact_path, collection_paths, resolve_dataset_paths, split_feature_paths
from dataset.scenarios import load_scenario_suite
from dataset.utils.file_utils import DATA_DIR, ROOT, read_json
from dataset.validators.scenario_validator import validate_pilot
from experiments.trace_corpus import manifest_metadata
from matrace.analyst.evidence import load_analysis_inputs
from matrace.dependency import build_dependency_graph
from matrace.detection.dataset import load_collection, load_split_features
from matrace.detection.regions import AnomalyScore, build_candidate_region, load_region_graphs
from matrace.features.dataset import extract_collection
from matrace.tracing.collector import TraceRecorder
from matrace.transitions.builder import build_transitions, read_trace


class DatasetPathTests(unittest.TestCase):
    def test_archive_preserves_the_dataset_hash_keys_and_runtime_fixture(self):
        active = resolve_dataset_paths()
        manifest = read_json(active.manifest)
        hashes = manifest_metadata(active)["reference_files_sha256"]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "dataset" / manifest["dataset_version"]
            extras = (DATA_DIR / "scenarios/pilot.json", DATA_DIR / "fixtures/fixture_manifest.json")
            for original in (*active.reference_files(manifest), *extras):
                destination = archive / original.relative_to(DATA_DIR)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(original, destination)

            resolved = resolve_dataset_paths(root)
            self.assertEqual(resolved.root, archive)
            self.assertEqual(manifest_metadata(resolved)["reference_files_sha256"], hashes)
            self.assertEqual(load_fixture(resolved.database), load_fixture(active.database))
            self.assertEqual(load_scenario_suite(root), load_scenario_suite())
            self.assertEqual(len(validate_pilot(root, ROOT / "docs/business_rules.md")), 10)

            compact_manifest = archive / "dataset_manifest.json"
            resolved.manifest.rename(compact_manifest)
            policy = archive / "policies/policies.json"
            policy.parent.mkdir()
            resolved.policy.rename(policy)
            versioned = resolve_dataset_paths(root, version=manifest["dataset_version"])
            self.assertEqual(versioned.manifest, compact_manifest)
            self.assertEqual(versioned.policy, policy)
            self.assertEqual(load_scenario_suite(root, version=manifest["dataset_version"]), load_scenario_suite())

    def test_rejects_dataset_references_outside_the_resolved_root(self):
        paths = resolve_dataset_paths()
        with self.assertRaisesRegex(ValueError, "Path must stay within"):
            paths.reference("../outside.jsonl")


class CollectionPathTests(unittest.TestCase):
    def test_versioned_readers_load_graphs_features_and_analyst_evidence(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            name = "sample"
            paths = collection_paths(root, name, schema_version=2)
            for artifact in paths.values():
                artifact.parent.mkdir(parents=True, exist_ok=True)
            paths["traces"].mkdir()
            trace_path = paths["traces"] / "case.jsonl"
            with TraceRecorder(trace_path, task_id="TASK-1") as trace:
                with trace.node("supervisor", {"messages": [HumanMessage(content="Help with an order.")]}, 0) as node:
                    node.record({"agent_result": {"status": "denied"}}, "completed", "__end__")
                trace.finish({"status": "denied"}, "completed")
            units = build_transitions(read_trace(trace_path))
            graph = build_dependency_graph(units)
            paths["graphs"].write_text(json.dumps(nx.node_link_data(graph, edges="edges")) + "\n")
            paths["transitions"].write_text("".join(unit.model_dump_json() + "\n" for unit in units))
            manifest = {
                "schema_version": 2, "collection": name, "dataset_version": "retail-v2.0",
                "task_splits": {"TASK-1": "test"}, "labels_file": paths["labels"].relative_to(root).as_posix(),
                "executions": [{
                    **trace.metadata, "split": "test", "transition_count": len(units),
                    "trace_file": trace_path.relative_to(root).as_posix(),
                    "transitions_file": paths["transitions"].relative_to(root).as_posix(),
                    "graph_file": paths["graphs"].relative_to(root).as_posix(),
                }],
            }
            paths["manifest"].write_text(json.dumps(manifest))

            collection, _ = load_collection(root, name)
            self.assertEqual(collection_artifact_path(root, collection, manifest["labels_file"], "labels"), paths["labels"])
            graphs = load_region_graphs(collection, root, "test")
            graph = graphs[trace.execution_id]
            region = build_candidate_region(graph, [AnomalyScore(
                **trace.metadata, transition_id=units[0].transition_id, agent="supervisor",
                anomaly_score=0.4, anomaly_flag=False,
            )])
            regions_path = root / "regions.jsonl"
            regions_path.write_text(json.dumps(region) + "\n")
            [(candidate, context)] = load_analysis_inputs(regions_path, collection, root, "test", [])
            self.assertEqual(candidate.execution_id, trace.execution_id)
            self.assertEqual(context.customer_request, "Help with an order.")
            self.assertFalse(paths["labels"].exists())

            export = root / "feature-export"
            subprocess.run([sys.executable, "scripts/extract_features.py", "--collection", name,
                            "--data-dir", directory, "--output-dir", str(export)], cwd=ROOT, check=True,
                           capture_output=True, text=True)
            processed = root / "processed" / name
            (processed / "features").mkdir()
            (processed / "ml_datasets").mkdir()
            shutil.copyfile(export / "schema.json", processed / "features/schema.json")
            shutil.copyfile(export / "test.csv", processed / "ml_datasets/test.csv")
            schema_dir, csv_dir = split_feature_paths(root, collection)
            self.assertEqual(load_split_features(collection, csv_dir, "test", schema_dir=schema_dir),
                             extract_collection(collection, root)["test"])

            with self.assertRaisesRegex(ValueError, "Expected a graphs JSONL path"):
                collection_artifact_path(root, collection, manifest["labels_file"], "graphs")
            other_graph = collection_paths(root, "other", schema_version=2)["graphs"]
            with self.assertRaisesRegex(ValueError, "Expected a graphs JSONL path"):
                collection_artifact_path(root, collection, other_graph, "graphs")

            paths["manifest"].write_text(json.dumps({**manifest, "schema_version": 1}))
            with self.assertRaisesRegex(ValueError, "schema version does not match its layout"):
                load_collection(root, name)
            legacy = collection_paths(root, name)["manifest"]
            legacy.parent.mkdir(parents=True)
            legacy.touch()
            with self.assertRaisesRegex(ValueError, "exists in both"):
                load_collection(root, name)

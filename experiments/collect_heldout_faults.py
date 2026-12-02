"""Add faulted variants to an existing test cohort with its recorded clean controls."""

import argparse
import re
import shutil
from collections import Counter
from pathlib import Path

from pydantic import TypeAdapter

from dataset.paths import collection_artifact_path
from dataset.utils.file_utils import DATA_DIR, ROOT, read_jsonl, records_by_id
from evaluation.deepeval.dataset import ACTION_TASKS, PHASE2_TASKS, TASKS
from evaluation.deepeval.runner import preflight
from evaluation.detection import ExecutionEvidence
from matrace.detection.dataset import load_collection
from matrace.features.dataset import manifest_executions
from matrace.tracing.schema import ToolCall
from matrace.transitions.builder import read_trace

from .run_fault_pilot import ExecutionLabel, FaultPlan, collect_execution
from .trace_corpus import collection_paths, index_traces, linked_executions, manifest_metadata, publish_collection


DEFAULT_PLAN = ROOT / "configs" / "heldout_faults.json"


def plan_heldout_runs(plans, base, cases):
    if not plans:
        raise ValueError("The held-out fault plan needs at least one variant.")
    if len({plan.fault.fault_id for plan in plans}) != len(plans):
        raise ValueError("Fault IDs in a plan must be unique.")
    eligible = {run.task_id for run in manifest_executions(base).values() if run.split == "test"}
    invalid = {plan.task_id for plan in plans} - (eligible & cases.keys())
    if invalid:
        raise ValueError("Held-out faults require scenarios already assigned to test: " + ", ".join(sorted(invalid)))


def recorded_controls(plans, collection, manifest, data_dir, cases):
    task_ids = {plan.task_id for plan in plans}
    executions = records_by_id(manifest["executions"], "execution_id")
    labels = []
    traces = {}
    tool_counts = {}
    labels_path = collection_artifact_path(data_dir, collection, manifest["labels_file"], "labels")
    for raw in read_jsonl(labels_path):
        execution_id = raw["execution_id"]
        run = executions.get(execution_id)
        if run is None or run["task_id"] not in task_ids or run["split"] != "test" or not run["transition_count"]:
            continue
        if not ExecutionEvidence.model_validate(raw).verified_clean:
            continue
        label = ExecutionLabel.model_validate(raw)
        if (label.task_id, label.trace_id) != (run["task_id"], run["trace_id"]):
            raise ValueError(f"Original control trace and label disagree for execution {execution_id}")
        path = collection_artifact_path(data_dir, collection, run["trace_file"], "traces")
        events = list(read_trace(path))
        identity = (label.trace_id, label.execution_id, label.task_id)
        if not events or any((event.trace_id, event.execution_id, event.task_id) != identity for event in events):
            raise ValueError(f"Original raw control trace disagrees with its label for execution {execution_id}")
        labels.append(label)
        traces[execution_id] = path
        tool_counts[execution_id] = Counter((event.agent, event.tool_name) for event in events if isinstance(event, ToolCall))
    if not labels:
        raise ValueError("The selected scenarios have no verified clean test controls.")
    controls = linked_executions(labels, traces, cases)
    baselines = {}
    for plan in plans:
        fault = plan.fault
        baseline = next((label for label in controls.values() if label.task_id == plan.task_id
                         and tool_counts[label.execution_id][(fault.target_agent, fault.target_tool)] >= fault.target_occurrence),
                        None)
        if baseline is None:
            raise ValueError(f"No clean test control for {plan.task_id} reached {fault.target_agent}.{fault.target_tool} "
                             f"at occurrence {fault.target_occurrence}.")
        baselines[fault.fault_id] = baseline
    return controls, traces, baselines


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-collection", required=True, help="Collection used for the already trained detector.")
    parser.add_argument("--collection", required=True, help="New output collection name.")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR, help="Artifact root. Defaults to data/.")
    parser.add_argument("--fault-plan", type=Path, default=DEFAULT_PLAN)
    parser.add_argument("--repeats", type=int, default=1, help="New executions per planned fault.")
    args = parser.parse_args()
    data_dir = args.data_dir.resolve()
    try:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", args.collection):
            raise ValueError("Collection name must use letters, digits, hyphens, or underscores.")
        if args.repeats < 1:
            raise ValueError("--repeats must be positive.")
        paths = collection_paths(data_dir, args.collection)
        versioned_manifest = collection_paths(data_dir, args.collection, schema_version=2)["manifest"]
        if existing := next((path for path in (*paths.values(), versioned_manifest) if path.exists()), None):
            raise ValueError(f"Collection path already exists: {existing}")
        base, manifest = load_collection(data_dir, args.base_collection)
        if manifest.get("heldout_from"):
            raise ValueError("Choose the original collection used to train the detector.")
        cases = {task["id"]: task for task in TASKS + ACTION_TASKS + PHASE2_TASKS}
        plans = TypeAdapter(list[FaultPlan]).validate_json(args.fault_plan.read_bytes())
        plan_heldout_runs(plans, base, cases)
        controls, source_traces, baselines = recorded_controls(plans, base, manifest, data_dir, cases)
        metadata = manifest_metadata()
        reference_hashes = manifest.get("reference_files_sha256")
        if base.dataset_version != metadata["dataset_version"] or (
            reference_hashes and reference_hashes != metadata["reference_files_sha256"]
        ):
            raise ValueError("Current fixture or authored scenarios differ from the recorded test controls.")
        models = preflight(None)
        for name, digest in (manifest.get("ollama_model_digests") or {}).items():
            if digest is not None and models.get(name) != digest:
                raise ValueError(f"Ollama model {name} differs from the one recorded for the test controls.")

        paths["traces"].mkdir(parents=True, exist_ok=False)
        for key in ("labels", "transitions", "graphs", "manifest"):
            paths[key].parent.mkdir(parents=True, exist_ok=True)
        with paths["labels"].open("x", encoding="utf-8") as output:
            for execution_id, label in controls.items():
                source = source_traces[execution_id]
                shutil.copyfile(source, paths["traces"] / source.name)
                output.write(label.model_dump_json() + "\n")
            output.flush()
            for plan in plans:
                for _ in range(args.repeats):
                    label = collect_execution(cases[plan.task_id], paths["traces"], fault=plan.fault,
                                              baseline=baselines[plan.fault.fault_id])
                    output.write(label.model_dump_json() + "\n")
                    output.flush()
        traces = index_traces(paths["traces"])
        labels = linked_executions(
            (ExecutionLabel.model_validate(row) for row in read_jsonl(paths["labels"])), traces, cases,
        )
        metadata = {
            **metadata, "collection": args.collection, "source": "heldout_fault_extension",
            "heldout_from": base.collection, "ollama_model_digests": models,
            "split_seed": manifest.get("split_seed"), "task_splits": base.task_splits,
        }
        execution_count, graph_count = publish_collection(paths, traces, labels, data_dir, metadata)
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        parser.error(str(error))
    counts = Counter(label.category for label in labels.values())
    applied = counts["fault_injected_failure"] + counts["fault_injected_success"]
    print(f"Published {execution_count} test executions with {graph_count} graphs, including {len(controls)} recorded clean controls.")
    print(f"Verified applied faults: {applied}/{len(plans) * args.repeats}")
    print(", ".join(f"{category}={count}" for category, count in sorted(counts.items())))
    print(f"Manifest: {paths['manifest']}")
    return 0 if applied else 1


if __name__ == "__main__":
    raise SystemExit(main())

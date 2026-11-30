"""Collect a versioned corpus of observable retail runs and evaluator labels."""

import argparse
import json
import re
import shutil
from collections import Counter, defaultdict
from pathlib import Path

from pydantic import TypeAdapter

from dataset.utils.file_utils import DATA_DIR, ROOT, read_jsonl
from evaluation.deepeval.dataset import ACTION_TASKS, PHASE2_TASKS, TASKS
from evaluation.deepeval.runner import preflight

from .run_fault_pilot import ExecutionLabel, FaultPlan, collect_execution
from .trace_corpus import (
    collection_paths, derive_artifacts, index_traces, linked_executions, manifest_metadata,
    publish_artifacts, scenario_splits,
)


DEFAULT_PLAN = ROOT / "configs" / "fault_collection.json"


def plan_runs(args, cases):
    selected = set(args.case or cases)
    if unknown := selected - cases.keys():
        raise ValueError(f"Unknown or unsupported scenarios: {', '.join(sorted(unknown))}")
    plans = ([] if args.clean_only else TypeAdapter(list[FaultPlan]).validate_json(
        (args.fault_plan or DEFAULT_PLAN).read_bytes()
    ))
    if unknown := {plan.task_id for plan in plans} - cases.keys():
        raise ValueError(f"Unknown or unsupported scenarios in the fault plan: {', '.join(sorted(unknown))}")
    if len({plan.fault.fault_id for plan in plans}) != len(plans):
        raise ValueError("Fault IDs in a plan must be unique.")
    if args.fault_plan and (excluded := {plan.task_id for plan in plans} - selected):
        raise ValueError(f"Custom fault plan references unselected scenarios: {', '.join(sorted(excluded))}")
    by_task = defaultdict(list)
    for plan in plans:
        if plan.task_id in selected:
            by_task[plan.task_id].append(plan.fault)
    return {task_id: by_task[task_id] for task_id in sorted(selected)}


def collect_runs(trace_dir, labels_out, runs, cases, repeats):
    def record(task, **kwargs):
        label = collect_execution(task, trace_dir, **kwargs)
        labels_out.write(label.model_dump_json() + "\n")
        labels_out.flush()
        return label

    for task_id, faults in runs.items():
        for _ in range(repeats):
            baseline = record(cases[task_id])
            for fault in faults:
                record(cases[task_id], fault=fault, baseline=baseline)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", required=True, help="New collection name.")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR, help="Artifact output root. Defaults to data/.")
    parser.add_argument("--case", action="append", help="Repeat to select cases. Defaults to all supported cases.")
    parser.add_argument("--repeats", type=int, default=1, help="Executions per case and fault combination.")
    parser.add_argument("--split-seed", type=int, default=42, help="Scenario split seed. Defaults to 42.")
    faults = parser.add_mutually_exclusive_group()
    faults.add_argument("--clean-only", action="store_true", help="Collect baseline executions.")
    faults.add_argument("--fault-plan", type=Path, help="Override configs/fault_collection.json.")
    parser.add_argument("--from-traces", type=Path, help="Import existing raw traces from a directory.")
    parser.add_argument("--from-labels", type=Path, help="Import the matching evaluator label JSONL file.")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", args.collection):
        parser.error("--collection must use letters, digits, hyphens, or underscores.")
    if args.repeats < 1:
        parser.error("--repeats must be positive.")
    if (args.from_traces is None) != (args.from_labels is None):
        parser.error("--from-traces and --from-labels are required together.")
    importing = args.from_labels is not None
    if importing and (args.case or args.repeats != 1 or args.clean_only or args.fault_plan):
        parser.error("Case, repeat, and fault options apply to live collection.")

    data_dir = args.data_dir.resolve()
    cases = {task["id"]: task for task in TASKS + ACTION_TASKS + PHASE2_TASKS}
    paths = collection_paths(data_dir, args.collection)
    splits = scenario_splits(cases, args.split_seed)
    try:
        if existing := next((path for path in paths.values() if path.exists()), None):
            raise ValueError(f"Collection path already exists: {existing}")
        if importing:
            source_traces = index_traces(args.from_traces)
            imported = linked_executions(
                (ExecutionLabel.model_validate(row) for row in read_jsonl(args.from_labels)), source_traces, cases,
            )
            models = None
        else:
            runs = plan_runs(args, cases)
            models = preflight(None)

        metadata = manifest_metadata()
        paths["traces"].mkdir(parents=True, exist_ok=False)
        for key in ("labels", "transitions", "graphs", "manifest"):
            paths[key].parent.mkdir(parents=True, exist_ok=True)

        if importing:
            for execution_id in imported:
                source = source_traces[execution_id]
                shutil.copyfile(source, paths["traces"] / source.name)
            with paths["labels"].open("xb") as output, args.from_labels.open("rb") as source:
                shutil.copyfileobj(source, output)
        else:
            total = args.repeats * sum(1 + len(faults) for faults in runs.values())
            print(f"Collecting {total} executions across {len(runs)} scenarios.", flush=True)
            with paths["labels"].open("x", encoding="utf-8") as output:
                collect_runs(paths["traces"], output, runs, cases, args.repeats)

        traces = index_traces(paths["traces"])
        labels = linked_executions(
            (ExecutionLabel.model_validate(row) for row in read_jsonl(paths["labels"])), traces, cases,
        )
        transitions, graphs, records = derive_artifacts(paths, traces, labels, splits, data_dir)
        manifest = {
            **metadata, "collection": args.collection, "source": "imported" if importing else "live",
            "ollama_model_digests": models, "split_seed": args.split_seed, "task_splits": splits,
            "labels_file": paths["labels"].relative_to(data_dir).as_posix(), "executions": records,
        }
        publish_artifacts((
            (paths["transitions"], transitions),
            (paths["graphs"], graphs),
            (paths["manifest"], [json.dumps(manifest, ensure_ascii=False, indent=2)]),
        ))
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))

    counts = Counter(label.category for label in labels.values())
    print(f"Collected {len(records)} executions and built {len(graphs)} graphs.")
    print(", ".join(f"{category}={count}" for category, count in sorted(counts.items())))
    print(f"Manifest: {paths['manifest']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

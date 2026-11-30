"""Build linked corpus artifacts while keeping evaluator labels separate."""

import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

import networkx as nx

from dataset.utils.file_utils import DATABASE_FILES, DATA_DIR, ROOT, read_json
from matrace.dependency import build_dependency_graph
from matrace.tracing.schema import ExecutionStarted, NodeInvocation, ToolCall
from matrace.transitions.builder import build_transitions, read_trace


def collection_paths(data_dir, name):
    return {
        "traces": data_dir / "traces" / "collections" / name,
        "labels": data_dir / "ground_truth" / "execution_labels" / f"{name}.jsonl",
        "transitions": data_dir / "transitions" / "collections" / f"{name}.jsonl",
        "graphs": data_dir / "graphs" / "collections" / f"{name}.jsonl",
        "manifest": data_dir / "manifests" / "collections" / f"{name}.json",
    }


def scenario_splits(tasks, seed):
    """Assign the full task catalog so selecting a subset never changes a split."""
    ranked = sorted(tasks, key=lambda task: (hashlib.sha256(f"{seed}:{task}".encode()).digest(), task))
    train_end = round(0.70 * len(ranked))
    validation_end = train_end + round(0.15 * len(ranked))
    return {
        task: "train" if index < train_end else "validation" if index < validation_end else "test"
        for index, task in enumerate(ranked)
    }


def index_traces(directory):
    indexed = {}
    for path in sorted(directory.glob("*.jsonl")):
        with path.open(encoding="utf-8") as source:
            start = ExecutionStarted.model_validate_json(source.readline())
        if start.execution_id in indexed:
            raise ValueError(f"Multiple raw traces for execution {start.execution_id}")
        indexed[start.execution_id] = path
    return indexed


def linked_executions(labels, traces, cases):
    by_id = {}
    for label in labels:
        if label.execution_id in by_id:
            raise ValueError(f"Duplicate label for execution {label.execution_id}")
        if label.task_id not in cases or label.expected_outcome != cases[label.task_id]["expected"]:
            raise ValueError(f"Label {label.execution_id} disagrees with the authored scenario {label.task_id}")
        if label.injection_applied != bool(label.applied_locations) or (label.injection_applied and label.fault is None):
            raise ValueError(f"Execution {label.execution_id} has inconsistent fault evidence")
        by_id[label.execution_id] = label
    if not by_id:
        raise ValueError("The collection needs at least one labeled execution")
    for execution_id, label in by_id.items():
        if execution_id not in traces:
            raise ValueError(f"No raw trace for execution {execution_id}")
        if label.baseline_execution_id is not None:
            baseline = by_id.get(label.baseline_execution_id)
            if baseline is None or baseline.task_id != label.task_id or baseline.fault is not None:
                raise ValueError(f"Execution {execution_id} has an invalid clean comparison link")
    return by_id


def manifest_metadata():
    dataset_path = DATA_DIR / "manifests" / "dataset_manifest.json"
    dataset = read_json(dataset_path)
    reference_paths = (dataset_path, DATA_DIR / dataset["tasks_file"], DATA_DIR / dataset["outcomes_file"],
                       *(DATA_DIR / "database" / name for name in DATABASE_FILES))
    try:
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip())
    except (OSError, subprocess.CalledProcessError):
        revision, dirty = None, None
    return {
        "schema_version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "dataset_version": dataset["dataset_version"],
        "policy_version": dataset["policy_version"],
        "evaluation_date": dataset["evaluation_date"],
        "reference_files_sha256": {str(path.relative_to(DATA_DIR)): hashlib.sha256(path.read_bytes()).hexdigest()
                                   for path in reference_paths},
        "collection_tool_revision": revision,
        "working_tree_dirty": dirty,
    }


def derive_artifacts(paths, traces, labels, splits, data_dir):
    transitions, graphs, records = [], [], []
    for execution_id, label in labels.items():
        trace_path = traces[execution_id]
        events = list(read_trace(trace_path))
        identity = (label.trace_id, execution_id, label.task_id)
        if not events or any((event.trace_id, event.execution_id, event.task_id) != identity for event in events):
            raise ValueError(f"Trace and label IDs disagree for execution {execution_id}")
        by_event = {event.event_id: event for event in events}
        for location in label.applied_locations:
            tool = by_event.get(location.tool_event_id)
            if not isinstance(tool, ToolCall) or (tool.invocation_id, tool.agent, tool.tool_name) != (
                location.invocation_id, label.fault.target_agent, label.fault.target_tool,
            ):
                raise ValueError(f"Fault label disagrees with the tool event in execution {execution_id}")
        if label.category == "execution_error" and not any(isinstance(event, NodeInvocation) for event in events):
            units = []
        else:
            units = build_transitions(events)
            graph = build_dependency_graph(units)
            graphs.append(json.dumps(nx.node_link_data(graph, edges="edges"), ensure_ascii=False, allow_nan=False))
            transitions.extend(unit.model_dump_json() for unit in units)
        records.append({
            "execution_id": execution_id, "trace_id": label.trace_id, "task_id": label.task_id,
            "split": splits[label.task_id], "trace_file": trace_path.relative_to(data_dir).as_posix(),
            "transition_count": len(units),
            "transitions_file": paths["transitions"].relative_to(data_dir).as_posix() if units else None,
            "graph_file": paths["graphs"].relative_to(data_dir).as_posix() if units else None,
        })
    return transitions, graphs, records


def publish_artifacts(artifacts):
    """Publish derived files without overwriting an existing collection."""
    written = []
    try:
        for path, lines in artifacts:
            temporary = None
            try:
                with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as output:
                    temporary = Path(output.name)
                    for line in lines:
                        output.write(line + "\n")
                path.hardlink_to(temporary)
                written.append(path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
    except BaseException:
        for path in written:
            path.unlink()
        raise

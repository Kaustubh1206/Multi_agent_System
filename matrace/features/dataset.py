"""Load a versioned collection and export observable feature rows by split."""

import json
from collections import defaultdict
from typing import Literal

import networkx as nx
from pydantic import BaseModel, NonNegativeInt

from dataset.utils.file_utils import publish_artifacts, read_jsonl
from matrace.dependency.builder import build_dependency_graph, read_transition_units
from matrace.tracing.schema import Identifier

from .extractor import FEATURE_COLUMNS, FEATURE_GROUPS, extract_execution_features


SPLITS = ("train", "validation", "test")
Split = Literal["train", "validation", "test"]


class Execution(BaseModel):
    execution_id: Identifier
    trace_id: Identifier
    task_id: Identifier
    split: Split
    transition_count: NonNegativeInt
    transitions_file: Identifier | None
    graph_file: Identifier | None


class Collection(BaseModel):
    schema_version: Literal[1]
    collection: Identifier
    dataset_version: Identifier
    task_splits: dict[Identifier, Split]
    executions: list[Execution]


def observable_path(data_dir, filename, directory):
    path = (data_dir / filename).resolve()
    if not path.is_relative_to(data_dir / directory) or path.suffix != ".jsonl":
        raise ValueError(f"Expected a {directory} JSONL path under {data_dir / directory}: {filename}")
    return path


def collection_artifacts(collection, data_dir):
    """Index the manifest's observable inputs and check the task-level split."""
    data_dir = data_dir.resolve()
    execution_ids = set()
    paths = {}
    for execution in collection.executions:
        execution_id = execution.execution_id
        if execution_id in execution_ids:
            raise ValueError(f"Duplicate execution in collection manifest: {execution_id}")
        execution_ids.add(execution_id)
        if collection.task_splits.get(execution.task_id) != execution.split:
            raise ValueError(f"Scenario and execution splits disagree for {execution_id}")
        if execution.transition_count == 0 and execution.transitions_file is None and execution.graph_file is None:
            continue
        if not execution.transition_count or execution.transitions_file is None or execution.graph_file is None:
            raise ValueError(f"Missing or inconsistent observable artifacts for {execution_id}")
        paths[execution_id] = (
            observable_path(data_dir, execution.transitions_file, "transitions"),
            observable_path(data_dir, execution.graph_file, "graphs"),
        )
    return paths


def load_executions(paths):
    transitions, graphs = defaultdict(list), {}
    for path in sorted({transition_file for transition_file, _ in paths.values()}):
        for unit in read_transition_units(path):
            if unit.execution_id not in paths or paths[unit.execution_id][0] != path:
                raise ValueError(f"Unexpected execution {unit.execution_id} in {path}")
            transitions[unit.execution_id].append(unit)
    for path in sorted({graph_file for _, graph_file in paths.values()}):
        for record in read_jsonl(path):
            if not isinstance(record, dict) or record.get("directed") is not True or record.get("multigraph") is not True:
                raise ValueError(f"Expected a directed multigraph in {path}")
            graph = nx.node_link_graph(record, edges="edges")
            execution_id = graph.graph.get("execution_id")
            if execution_id not in paths or paths[execution_id][1] != path:
                raise ValueError(f"Unexpected execution {execution_id} in {path}")
            if execution_id in graphs:
                raise ValueError(f"Duplicate graph for execution {execution_id}")
            graphs[execution_id] = graph
    return transitions, graphs


def extract_collection(collection, data_dir):
    paths = collection_artifacts(collection, data_dir)
    if not paths:
        raise ValueError("Collection contains no executions with Transition Units and graphs")
    transitions, graphs = load_executions(paths)
    rows = {split: [] for split in SPLITS}
    for execution in collection.executions:
        execution_id = execution.execution_id
        if execution_id not in paths:
            continue
        units = sorted(transitions[execution_id], key=lambda unit: (unit.step, unit.started_at, unit.transition_id))
        if len(units) != execution.transition_count or execution_id not in graphs:
            raise ValueError(f"Missing graph or incomplete Transition Units for {execution_id}")
        if any((unit.trace_id, unit.task_id) != (execution.trace_id, execution.task_id) for unit in units):
            raise ValueError(f"Manifest and Transition Unit IDs disagree for {execution_id}")
        observed = build_dependency_graph(units)
        if not nx.utils.graphs_equal(observed, graphs[execution_id]):
            raise ValueError(f"Stored graph and Transition Units disagree for {execution_id}")
        for transition_id, vector in extract_execution_features(units, observed):
            rows[execution.split].append({
                "execution_id": execution_id, "trace_id": execution.trace_id, "task_id": execution.task_id,
                "transition_id": transition_id, "features": vector,
            })
    return rows


def export_collection(collection, data_dir, output_dir):
    output = {split: output_dir / f"{split}.jsonl" for split in SPLITS}
    output["schema"] = output_dir / "schema.json"
    if existing := next((path for path in output.values() if path.exists()), None):
        raise FileExistsError(f"Feature output already exists: {existing}")
    rows = extract_collection(collection, data_dir)
    counts = {split: {"rows": len(records), "executions": len({row["execution_id"] for row in records})}
              for split, records in rows.items()}
    schema = {
        "schema_version": 1, "collection": collection.collection, "dataset_version": collection.dataset_version,
        "mode": "post_execution", "columns": FEATURE_COLUMNS, "groups": FEATURE_GROUPS,
        "splits": counts, "executions_without_units": sum(item.transition_count == 0 for item in collection.executions),
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    publish_artifacts([
        *((output[split], [json.dumps(row, allow_nan=False) for row in records]) for split, records in rows.items()),
        (output["schema"], [json.dumps(schema, indent=2)]),
    ])
    return schema

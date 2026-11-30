"""Load a versioned collection and export observable feature rows by split."""

import csv
import json
import math
from collections import Counter, defaultdict
from io import StringIO
from itertools import chain
from typing import Literal

import networkx as nx
from pydantic import BaseModel, NonNegativeInt

from dataset.utils.file_utils import publish_artifacts, read_json, read_jsonl
from matrace.dependency.builder import build_dependency_graph, read_transition_units
from matrace.tracing.schema import Identifier

from .extractor import FEATURE_COLUMNS, FEATURE_GROUPS, extract_execution_features


SPLITS = ("train", "validation", "test")
ROW_METADATA = ("execution_id", "trace_id", "task_id", "transition_id")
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


def manifest_executions(collection):
    """Check that each execution uses its assigned scenario split."""
    executions = {}
    for execution in collection.executions:
        execution_id = execution.execution_id
        if execution_id in executions:
            raise ValueError(f"Duplicate execution in collection manifest: {execution_id}")
        if collection.task_splits.get(execution.task_id) != execution.split:
            raise ValueError(f"Scenario and execution splits disagree for {execution_id}")
        executions[execution_id] = execution
    return executions


def collection_artifacts(collection, data_dir):
    """Index the manifest's observable inputs and check the task-level split."""
    data_dir = data_dir.resolve()
    paths = {}
    for execution_id, execution in manifest_executions(collection).items():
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


def csv_lines(records, columns):
    """Flatten feature arrays into cells in the schema's column order."""
    buffer = StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow((*ROW_METADATA, *columns))
    yield buffer.getvalue().removesuffix("\r\n")
    for row in records:
        buffer.seek(0)
        buffer.truncate()
        writer.writerow([*(row[field] for field in ROW_METADATA), *row["features"]])
        yield buffer.getvalue().removesuffix("\r\n")


def check_new_outputs(paths):
    if existing := next((path for path in paths if path.exists()), None):
        raise FileExistsError(f"Feature output already exists: {existing}")


def csv_artifacts(output_dir, rows, columns):
    return [(output_dir / f"{split}.csv", csv_lines(rows[split], columns)) for split in SPLITS]


def load_feature_schema(directory, collection_name):
    schema = read_json(directory / "schema.json")
    if (not isinstance(schema, dict) or schema.get("schema_version") != 1 or schema.get("collection") != collection_name
            or schema.get("columns") != list(FEATURE_COLUMNS)):
        raise ValueError("Saved feature schema does not match this collection and feature version")
    return schema


def validate_feature_row(row, location):
    if not isinstance(row, dict) or any(not isinstance(row.get(key), str) or not row[key] for key in ROW_METADATA):
        raise ValueError(f"{location}: missing or invalid row identifiers")
    vector = row.get("features")
    if not isinstance(vector, list) or len(vector) != len(FEATURE_COLUMNS) or any(
        type(value) is not int and (type(value) is not float or not math.isfinite(value)) for value in vector
    ):
        raise ValueError(f"{location}: expected {len(FEATURE_COLUMNS)} finite numeric features")


def load_split_vectors(output_dir, schema):
    rows = {}
    for split in SPLITS:
        path = output_dir / f"{split}.jsonl"
        rows[split] = list(read_jsonl(path))
        if len(rows[split]) != schema["splits"][split]["rows"]:
            raise ValueError(f"Row count disagrees with schema for {path}")
        for number, row in enumerate(rows[split], start=1):
            validate_feature_row(row, f"{path}:{number}")
    return rows


def export_existing_csv(output_dir, collection_name):
    """Add CSV files to a Phase 7 export using its saved schema and rows."""
    check_new_outputs(output_dir / f"{split}.csv" for split in SPLITS)
    schema = load_feature_schema(output_dir, collection_name)
    rows = load_split_vectors(output_dir, schema)
    publish_artifacts(csv_artifacts(output_dir, rows, FEATURE_COLUMNS))
    return schema


def feature_schema(collection, rows):
    counts = {split: {"rows": len(records), "executions": len({row["execution_id"] for row in records})}
              for split, records in rows.items()}
    return {
        "schema_version": 1, "collection": collection.collection, "dataset_version": collection.dataset_version,
        "mode": "post_execution", "columns": FEATURE_COLUMNS, "groups": FEATURE_GROUPS,
        "metadata_columns": ROW_METADATA,
        "splits": counts, "executions_without_units": sum(item.transition_count == 0 for item in collection.executions),
    }


def export_collection(collection, data_dir, output_dir):
    output = {split: output_dir / f"{split}.jsonl" for split in SPLITS}
    output["schema"] = output_dir / "schema.json"
    check_new_outputs([*output.values(), *(output_dir / f"{split}.csv" for split in SPLITS)])
    rows = extract_collection(collection, data_dir)
    schema = feature_schema(collection, rows)
    output_dir.mkdir(parents=True, exist_ok=True)
    publish_artifacts([
        *((output[split], [json.dumps(row, allow_nan=False) for row in records]) for split, records in rows.items()),
        *csv_artifacts(output_dir, rows, FEATURE_COLUMNS),
        (output["schema"], [json.dumps(schema, indent=2)]),
    ])
    return schema


def group_master_rows(collection, records):
    """Assign rows by the manifest and verify exact execution coverage."""
    executions = manifest_executions(collection)
    rows = {split: [] for split in SPLITS}
    seen = set()
    counts = Counter()
    for row in records:
        execution_id = row["execution_id"]
        execution = executions.get(execution_id)
        if execution is None or (execution.task_id, execution.trace_id) != (row["task_id"], row["trace_id"]):
            raise ValueError(f"Feature row disagrees with the collection manifest for execution {execution_id}")
        transition = row["transition_id"]
        if transition in seen:
            raise ValueError(f"Duplicate transition ID in master dataset: {transition}")
        seen.add(transition)
        counts[execution_id] += 1
        rows[execution.split].append({key: row[key] for key in (*ROW_METADATA, "features")})
    for execution_id, execution in executions.items():
        if counts[execution_id] != execution.transition_count:
            raise ValueError(f"Transition count disagrees with the collection manifest for execution {execution_id}")
    return rows


def export_master(collection, data_dir, output_dir, *, from_jsonl=False):
    directory = output_dir / "master"
    csv_path, jsonl_path, schema_path = (directory / name for name in ("master.csv", "master.jsonl", "schema.json"))
    check_new_outputs((csv_path, jsonl_path, schema_path))
    if from_jsonl:
        schema = load_feature_schema(output_dir, collection.collection)
        if schema["dataset_version"] != collection.dataset_version:
            raise ValueError("Saved features and collection manifest use different dataset versions")
        rows = load_split_vectors(output_dir, schema)
    else:
        rows = extract_collection(collection, data_dir)
    rows = group_master_rows(collection, chain.from_iterable(rows.values()))
    schema = feature_schema(collection, rows)
    records = list(chain.from_iterable(rows.values()))
    if not records:
        raise ValueError("Collection contains no feature rows")
    directory.mkdir(parents=True, exist_ok=True)
    publish_artifacts([
        (csv_path, csv_lines(records, FEATURE_COLUMNS)),
        (jsonl_path, (json.dumps(row, allow_nan=False) for row in records)),
        (schema_path, [json.dumps(schema, indent=2)]),
    ])
    return schema


def read_master_csv(path):
    with path.open(encoding="utf-8", newline="") as source:
        reader = csv.DictReader(source)
        if reader.fieldnames != [*ROW_METADATA, *FEATURE_COLUMNS]:
            raise ValueError(f"Master CSV columns disagree with the feature schema: {path}")
        for record in reader:
            location = f"{path}:{reader.line_num}"
            if None in record:
                raise ValueError(f"{location}: unexpected extra CSV cells")
            try:
                values = [json.loads(record[column]) for column in FEATURE_COLUMNS]
            except (TypeError, ValueError) as error:
                raise ValueError(f"{location}: expected {len(FEATURE_COLUMNS)} finite numeric features") from error
            row = {**{key: record[key] for key in ROW_METADATA}, "features": values}
            validate_feature_row(row, location)
            yield row


def export_master_splits(collection, output_dir):
    directory = output_dir / "master"
    check_new_outputs(directory / f"{split}.csv" for split in SPLITS)
    schema = load_feature_schema(directory, collection.collection)
    if schema["dataset_version"] != collection.dataset_version:
        raise ValueError("Saved features and collection manifest use different dataset versions")
    rows = group_master_rows(collection, read_master_csv(directory / "master.csv"))
    schema = feature_schema(collection, rows)
    publish_artifacts(csv_artifacts(directory, rows, FEATURE_COLUMNS))
    return schema

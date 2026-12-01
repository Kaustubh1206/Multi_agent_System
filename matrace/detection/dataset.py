"""Read observable Phase 7 CSVs and their collection metadata."""

import re

from dataset.utils.file_utils import read_json
from matrace.features.dataset import Collection, group_feature_rows, load_feature_schema, manifest_executions, read_feature_csv


def load_collection(data_dir, name):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name):
        raise ValueError("Collection name must use letters, digits, hyphens, or underscores.")
    manifest = read_json(data_dir / "manifests" / "collections" / f"{name}.json")
    collection = Collection.model_validate(manifest)
    if collection.collection != name:
        raise ValueError("Manifest collection name disagrees with --collection.")
    return collection, manifest


def feature_directory(data_dir, collection, explicit):
    if explicit is not None:
        return explicit
    base = data_dir / "features" / collection
    return base / "master" if (base / "master" / "schema.json").is_file() else base


def frozen_model_collection(data_dir, collection, manifest, split):
    """Allow a frozen detector to score its collection or a verified test extension."""
    base_name = manifest.get("heldout_from")
    if base_name is None:
        return collection.collection
    if split != "test" or base_name == collection.collection or manifest.get("source") != "heldout_fault_extension":
        raise ValueError("An extended collection can only use its base detector for held-out test scoring.")
    base, base_manifest = load_collection(data_dir, base_name)
    if (base_manifest.get("heldout_from") or collection.dataset_version != base.dataset_version
            or collection.task_splits != base.task_splits):
        raise ValueError("Held-out collection and base split assignments or dataset version disagree.")
    reference = manifest_executions(base)
    runs = manifest_executions(collection)
    controls = set()
    for key, run in runs.items():
        if run.split != "test":
            raise ValueError(f"Held-out execution {key} must belong to the test split.")
        original = reference.get(key)
        if original:
            if (run.task_id, run.trace_id, run.transition_count) != (
                original.task_id, original.trace_id, original.transition_count,
            ) or original.split != "test":
                raise ValueError(f"Held-out control {key} disagrees with its original test execution.")
            controls.add(run.task_id)
    if not runs or {run.task_id for run in runs.values()} != controls:
        raise ValueError("Each extended scenario needs an original test control.")
    return base.collection


def load_split_features(collection, directory, split):
    schema = load_feature_schema(directory, collection.collection)
    if schema["dataset_version"] != collection.dataset_version:
        raise ValueError("Saved features and collection manifest use different dataset versions.")
    path = directory / f"{split}.csv"
    if not path.is_file():
        raise FileNotFoundError(f"Missing {path}. Export the split CSVs first.")
    return group_feature_rows(collection, read_feature_csv(path), splits=(split,))[split]

"""Read observable Phase 7 CSVs and their collection metadata."""

import re

from dataset.utils.file_utils import read_json
from matrace.features.dataset import Collection, group_feature_rows, load_feature_schema, read_feature_csv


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


def load_split_features(collection, directory, split):
    schema = load_feature_schema(directory, collection.collection)
    if schema["dataset_version"] != collection.dataset_version:
        raise ValueError("Saved features and collection manifest use different dataset versions.")
    path = directory / f"{split}.csv"
    if not path.is_file():
        raise FileNotFoundError(f"Missing {path}. Export the split CSVs first.")
    return group_feature_rows(collection, read_feature_csv(path), splits=(split,))[split]

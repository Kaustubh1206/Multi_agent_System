"""Resolve dataset and collection paths across the two artifact layouts."""

import re
from dataclasses import dataclass
from pathlib import Path

from .utils.file_utils import DATABASE_FILES, DATA_DIR, read_json


def contained_path(root, reference):
    path = (root / reference).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"Path must stay within {root}: {reference}")
    return path


@dataclass(frozen=True)
class DatasetPaths:
    root: Path
    manifest: Path

    @property
    def database(self):
        return self.root / "database"

    @property
    def policy(self):
        directory = self.root / "policies" if self.manifest.parent == self.root else self.database
        return directory / "policies.json"

    def reference(self, filename):
        return contained_path(self.root, filename)

    def reference_files(self, manifest):
        return (
            self.manifest, self.reference(manifest["tasks_file"]), self.reference(manifest["outcomes_file"]),
            *(self.policy if name == "policies.json" else self.database / name for name in DATABASE_FILES),
        )


def resolve_dataset_paths(data_dir=DATA_DIR, *, version=None):
    """Read the active legacy fixture or an explicitly selected versioned dataset."""
    root = Path(data_dir).resolve()
    selected = version or "retail-v2.0"
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", selected):
        raise ValueError(f"Invalid dataset version: {selected!r}")
    archive = root / "dataset" / selected
    roots = (archive, root) if version else (root, archive)
    for candidate in roots:
        for relative in ("manifests/dataset_manifest.json", "dataset_manifest.json"):
            manifest = contained_path(candidate, relative)
            if manifest.is_file():
                if version is not None and read_json(manifest)["dataset_version"] != version:
                    raise ValueError(f"Dataset manifest {manifest} does not declare {version}.")
                return DatasetPaths(candidate, manifest)
    raise FileNotFoundError(f"No dataset manifest for {selected} under {root}.")


def collection_paths(data_dir, name, *, schema_version=1):
    """Return paths for a collection. Writers default to the legacy layout."""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name):
        raise ValueError("Collection name must use letters, digits, hyphens, or underscores.")
    if schema_version == 1:
        return {
            "traces": data_dir / "traces" / "collections" / name,
            "labels": data_dir / "ground_truth" / "execution_labels" / f"{name}.jsonl",
            "transitions": data_dir / "transitions" / "collections" / f"{name}.jsonl",
            "graphs": data_dir / "graphs" / "collections" / f"{name}.jsonl",
            "manifest": data_dir / "manifests" / "collections" / f"{name}.json",
        }
    if schema_version != 2:
        raise ValueError(f"Unsupported collection manifest schema version: {schema_version}")
    execution = data_dir / "executions" / name
    processed = data_dir / "processed" / name
    return {
        "traces": execution / "raw_traces",
        "labels": execution / "ground_truth" / "execution_labels.jsonl",
        "transitions": processed / "transition_units" / "transitions.jsonl",
        "graphs": processed / "dependency_graphs" / "graphs.jsonl",
        "manifest": execution / "collection_manifest.json",
    }


def resolve_collection_manifest(data_dir, name):
    root = Path(data_dir).resolve()
    legacy = contained_path(root, collection_paths(root, name)["manifest"])
    current = contained_path(root, collection_paths(root, name, schema_version=2)["manifest"])
    if current.exists():
        if legacy.exists():
            raise ValueError(f"Collection {name} exists in both legacy and versioned layouts.")
        return current, 2
    return legacy, 1


def collection_artifact_path(data_dir, collection, filename, kind):
    """Check that a manifest reference stays inside the matching artifact subtree."""
    root = Path(data_dir).resolve()
    path = (root / filename).resolve()
    if collection.schema_version == 1:
        scope = root if kind == "labels" else root / kind
    else:
        default = collection_paths(root, collection.collection, schema_version=collection.schema_version)[kind]
        scope = default if kind == "traces" else default.parent
    if not path.is_relative_to(scope) or path.suffix != ".jsonl":
        raise ValueError(f"Expected a {kind} JSONL path under {scope}: {filename}")
    return path


def split_feature_paths(data_dir, collection, explicit=None):
    """Return the schema directory and the split CSV directory."""
    if explicit is not None:
        return explicit, explicit
    if collection.schema_version == 2:
        processed = data_dir / "processed" / collection.collection
        features, splits = processed / "features", processed / "ml_datasets"
        if features.exists() or splits.exists():
            return features, splits
    legacy = data_dir / "features" / collection.collection
    directory = legacy / "master" if (legacy / "master" / "schema.json").is_file() else legacy
    return directory, directory

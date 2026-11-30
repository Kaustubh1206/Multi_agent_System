"""Export Phase 7 numeric vectors from a collected MA-TRACE execution corpus."""

import argparse
import re
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dataset.utils.file_utils import DATA_DIR
from matrace.features.dataset import Collection, export_collection, export_existing_csv


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", required=True, help="Collection name from data/manifests/collections.")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR, help="Artifact root. Defaults to data/.")
    parser.add_argument("--output-dir", type=Path, help="Feature output. Defaults to data/features/COLLECTION.")
    parser.add_argument("--from-jsonl", action="store_true", help="Add CSV files to an existing feature export.")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", args.collection):
        parser.error("--collection must use letters, digits, hyphens, or underscores.")
    data_dir = args.data_dir.resolve()
    manifest_path = data_dir / "manifests" / "collections" / f"{args.collection}.json"
    output = args.output_dir or data_dir / "features" / args.collection
    try:
        if args.from_jsonl:
            schema = export_existing_csv(output, args.collection)
        else:
            collection = Collection.model_validate_json(manifest_path.read_bytes())
            if collection.collection != args.collection:
                raise ValueError("Manifest collection name disagrees with --collection")
            schema = export_collection(collection, data_dir, output)
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.error(str(error))

    print(f"Wrote train.csv, validation.csv, and test.csv to {output} ({len(schema['columns'])} features per transition)")
    for split, counts in schema["splits"].items():
        print(f"{split}: {counts['rows']} transitions across {counts['executions']} executions")
    if schema["executions_without_units"]:
        print(f"Executions without Transition Units: {schema['executions_without_units']}")


if __name__ == "__main__":
    main()

"""Export Phase 7 numeric vectors from a collected MA-TRACE execution corpus."""

import argparse
import re
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dataset.utils.file_utils import DATA_DIR
from matrace.features.dataset import Collection, export_collection, export_existing_csv, export_master, export_master_splits


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", required=True, help="Collection name from data/manifests/collections.")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR, help="Artifact root. Defaults to data/.")
    parser.add_argument("--output-dir", type=Path, help="Feature output. Defaults to data/features/COLLECTION.")
    parser.add_argument("--from-jsonl", action="store_true", help="Reuse an existing split JSONL feature export.")
    layout = parser.add_mutually_exclusive_group()
    layout.add_argument("--master", action="store_true", help="Export one master CSV and JSONL for EDA.")
    layout.add_argument("--split-master", action="store_true", help="Create split CSVs from the master CSV and manifest.")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", args.collection):
        parser.error("--collection must use letters, digits, hyphens, or underscores.")
    if args.split_master and args.from_jsonl:
        parser.error("--split-master takes the master CSV as input.")
    data_dir = args.data_dir.resolve()
    manifest_path = data_dir / "manifests" / "collections" / f"{args.collection}.json"
    output = args.output_dir or data_dir / "features" / args.collection
    try:
        if args.from_jsonl and not args.master:
            schema = export_existing_csv(output, args.collection)
        else:
            collection = Collection.model_validate_json(manifest_path.read_bytes())
            if collection.collection != args.collection:
                raise ValueError("Manifest collection name disagrees with --collection")
            if args.master:
                schema = export_master(collection, data_dir, output, from_jsonl=args.from_jsonl)
            elif args.split_master:
                schema = export_master_splits(collection, output)
            else:
                schema = export_collection(collection, data_dir, output)
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.error(str(error))

    directory = output / "master" if args.master or args.split_master else output
    files = "master.csv and master.jsonl" if args.master else "train.csv, validation.csv, and test.csv"
    print(f"Wrote {files} to {directory} ({len(schema['columns'])} features per transition)")
    for split, counts in schema["splits"].items():
        print(f"{split}: {counts['rows']} transitions across {counts['executions']} executions")
    if schema["executions_without_units"]:
        print(f"Executions without Transition Units: {schema['executions_without_units']}")


if __name__ == "__main__":
    main()

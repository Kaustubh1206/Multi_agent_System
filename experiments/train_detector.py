"""Train on clean successes and calibrate a frozen threshold on clean validation."""

import argparse
from pathlib import Path

from dataset.paths import collection_artifact_path, split_feature_paths
from dataset.utils.file_utils import DATA_DIR, ROOT
from evaluation.detection import load_evidence, verified_clean_rows
from matrace.detection.dataset import load_collection, load_split_features
from matrace.detection.isolation_forest import FEATURE_SETS, fit_detector, save_detector


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", required=True, help="Execution collection to train on.")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR, help="Artifact root. Defaults to data/.")
    parser.add_argument("--features-dir", type=Path, help="Directory containing split CSVs and schema.json.")
    parser.add_argument("--feature-set", choices=tuple(FEATURE_SETS), default="graph-aware")
    parser.add_argument("--model-dir", type=Path, help="Output directory for detector.joblib.")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    try:
        collection, manifest = load_collection(args.data_dir, args.collection)
        model_dir = args.model_dir or ROOT / "models" / "anomaly_detection" / args.collection / args.feature_set
        destination = model_dir / "detector.joblib"
        if destination.exists():
            raise FileExistsError(f"Detector already exists: {destination}")
        schema_dir, directory = split_feature_paths(args.data_dir, collection, args.features_dir)
        train = load_split_features(collection, directory, "train", schema_dir=schema_dir)
        validation = load_split_features(collection, directory, "validation", schema_dir=schema_dir)
        labels_path = collection_artifact_path(args.data_dir, collection, manifest["labels_file"], "labels")
        evidence = load_evidence(labels_path, train + validation)
        detector = fit_detector(
            verified_clean_rows(train, evidence), verified_clean_rows(validation, evidence),
            collection=collection.collection, dataset_version=collection.dataset_version,
            feature_set=args.feature_set, seed=args.seed,
        )
        save_detector(detector, destination)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    print(f"Training used {detector.training_transitions} clean transitions across {detector.training_executions} executions.")
    print(f"Calibration used {detector.calibration_transitions} clean transitions across {detector.calibration_executions} executions.")
    print(f"Frozen threshold (95th percentile): {detector.threshold:.8f}")
    print(f"Saved {args.feature_set} detector to {destination}")


if __name__ == "__main__":
    main()

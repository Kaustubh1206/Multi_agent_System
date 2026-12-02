"""Score a collection split with an already calibrated Phase 8 detector."""

import argparse
import json
from pathlib import Path

from dataset.paths import collection_artifact_path, split_feature_paths
from dataset.utils.file_utils import DATA_DIR, ROOT, csv_text_lines, publish_artifacts
from evaluation.detection import evaluate_scores, load_evidence
from matrace.detection.dataset import frozen_model_collection, load_collection, load_split_features
from matrace.detection.isolation_forest import FEATURE_SETS, load_detector
from matrace.features.dataset import ROW_METADATA


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", required=True, help="Execution collection to score.")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR, help="Artifact root. Defaults to data/.")
    parser.add_argument("--features-dir", type=Path, help="Directory containing split CSVs and schema.json.")
    parser.add_argument("--split", choices=("validation", "test"), default="test")
    parser.add_argument("--feature-set", choices=tuple(FEATURE_SETS), default="graph-aware")
    parser.add_argument("--model-dir", type=Path, help="Directory containing the trained detector.joblib.")
    parser.add_argument("--output-dir", type=Path, help="Destination for score CSV and evaluation JSON.")
    parser.add_argument("--score-only", action="store_true", help="Export scores without loading evaluator labels.")
    args = parser.parse_args()
    try:
        collection, manifest = load_collection(args.data_dir, args.collection)
        model_collection = frozen_model_collection(args.data_dir, collection, manifest, args.split)
        model_dir = args.model_dir or ROOT / "models" / "anomaly_detection" / model_collection / args.feature_set
        detector = load_detector(model_dir / "detector.joblib")
        if (detector.collection, detector.dataset_version) != (model_collection, collection.dataset_version):
            raise ValueError("Detector and feature collection do not match.")
        schema_dir, directory = split_feature_paths(args.data_dir, collection, args.features_dir)
        rows = load_split_features(collection, directory, args.split, schema_dir=schema_dir)
        scores = detector.score_transitions(rows)

        metadata = (*ROW_METADATA, "agent", "anomaly_score", "anomaly_flag")
        output = args.output_dir or ROOT / "results" / "anomaly_detection" / args.collection / detector.feature_set
        score_path = output / f"{args.split}_scores.csv"
        score_lines = csv_text_lines(
            (*metadata, *detector.columns),
            ([*(row[key] for key in metadata), *row["observable_features"].values()] for row in scores),
        )
        artifacts = [(score_path, score_lines)]
        if not args.score_only:
            labels_path = collection_artifact_path(args.data_dir, collection, manifest["labels_file"], "labels")
            evidence = load_evidence(labels_path, scores)
            metrics = evaluate_scores(scores, evidence)
            report = {
                **detector.metadata(), "evaluation_collection": collection.collection,
                "evaluation_split": args.split, "metrics": metrics,
            }
            artifacts.append((output / f"{args.split}_evaluation.json", [json.dumps(report, indent=2, allow_nan=False)]))
        output.mkdir(parents=True, exist_ok=True)
        publish_artifacts(artifacts)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    print(f"Scored {len(scores)} {args.split} transitions at threshold {detector.threshold:.8f}")
    print(f"Scores: {score_path}")
    if not args.score_only:
        print(f"Clean false-positive rate: {metrics['clean_false_positive_rate']}")
        print(f"Verified injected transitions: {metrics['injected_transitions']}")
        print(f"Evaluation: {output / f'{args.split}_evaluation.json'}")


if __name__ == "__main__":
    main()

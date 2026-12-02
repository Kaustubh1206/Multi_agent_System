"""Build compact candidate failure regions from saved scores and dependency graphs."""

import argparse
import json
from pathlib import Path

from dataset.paths import collection_artifact_path
from dataset.utils.file_utils import DATA_DIR, ROOT, publish_artifacts
from evaluation.detection import load_evidence
from evaluation.regions import evaluate_regions
from matrace.detection.dataset import load_collection
from matrace.detection.isolation_forest import FEATURE_SETS
from matrace.detection.regions import build_candidate_regions, load_region_graphs, read_anomaly_scores


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", required=True, help="Scored execution collection.")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR, help="Artifact root. Defaults to data/.")
    parser.add_argument("--split", choices=("test", "validation"), default="test")
    parser.add_argument("--feature-set", choices=tuple(FEATURE_SETS), default="graph-aware")
    parser.add_argument("--scores", type=Path, help="Phase 8 score CSV. Defaults to the standard results path.")
    parser.add_argument("--output-dir", type=Path, help="Destination for candidate packets and optional coverage.")
    parser.add_argument("--fallback-top-k", type=int, default=1, help="Seeds when there are no flags. Set 0 to abstain.")
    parser.add_argument("--evaluate", action="store_true", help="Measure coverage separately with evaluator labels.")
    parser.add_argument("--labels", type=Path, help="Optional evaluator labels for --evaluate.")
    args = parser.parse_args()
    if args.fallback_top_k < 0:
        parser.error("--fallback-top-k must be nonnegative.")
    if args.labels and not args.evaluate:
        parser.error("--labels requires --evaluate.")
    try:
        collection, manifest = load_collection(args.data_dir, args.collection)
        scores_path = args.scores or (
            ROOT / "results" / "anomaly_detection" / args.collection / args.feature_set / f"{args.split}_scores.csv"
        )
        graphs = load_region_graphs(collection, args.data_dir, args.split)
        scores = read_anomaly_scores(scores_path, FEATURE_SETS[args.feature_set])
        regions = build_candidate_regions(graphs, scores, fallback_top_k=args.fallback_top_k)

        output = args.output_dir or ROOT / "results" / "candidate_regions" / args.collection / args.feature_set
        regions_path = output / f"{args.split}_regions.jsonl"
        artifacts = [(regions_path, (json.dumps(region, ensure_ascii=False, allow_nan=False) for region in regions))]
        if args.evaluate:
            labels_path = args.labels or collection_artifact_path(args.data_dir, collection, manifest["labels_file"], "labels")
            evidence = load_evidence(labels_path, regions)
            metrics = evaluate_regions(regions, graphs, evidence)
            report = {
                "schema_version": 1, "collection": collection.collection, "split": args.split,
                "feature_set": args.feature_set, "fallback_top_k": args.fallback_top_k, "metrics": metrics,
            }
            coverage_path = output / f"{args.split}_region_coverage.json"
            artifacts.append((coverage_path, [json.dumps(report, indent=2, allow_nan=False)]))
        output.mkdir(parents=True, exist_ok=True)
        publish_artifacts(artifacts)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.error(str(error))

    retained = sum(len(region["nodes"]) for region in regions)
    total = sum(region["full_transition_count"] for region in regions)
    print(f"Processed {len(regions)} executions and retained {retained}/{total} transitions.")
    print(f"Candidate regions: {regions_path}")
    if args.evaluate:
        for name, group in (("Verified causal origins", metrics["causal_origin"]),
                            ("Verified injection locations", metrics["injection_location"])):
            if group["labeled_executions"]:
                print(f"{name} covered: {group['region_hits']}/{group['labeled_executions']}")
            else:
                print(f"{name} available for coverage: 0")
        print(f"Coverage report: {coverage_path}")


if __name__ == "__main__":
    main()

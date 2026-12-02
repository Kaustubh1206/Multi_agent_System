"""Evaluate saved Phase 10 Analyst diagnoses without invoking a model."""

import argparse
import json
from pathlib import Path

from dataset.paths import collection_artifact_path
from dataset.utils.file_utils import DATA_DIR, ROOT, publish_artifacts, read_jsonl
from evaluation.attribution import DISPOSITIONS, evaluate_attribution
from evaluation.detection import load_evidence
from matrace.analyst.schema import AnalysisResult
from matrace.detection.dataset import load_collection
from matrace.detection.isolation_forest import FEATURE_SETS
from matrace.detection.regions import load_region_graphs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", required=True, help="Collection analyzed in Phase 10.")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR, help="Manifest, graph and label root. Defaults to data/.")
    parser.add_argument("--split", choices=("test", "validation", "train"), default="test")
    parser.add_argument("--feature-set", choices=tuple(FEATURE_SETS), default="graph-aware")
    parser.add_argument("--diagnoses", type=Path, help="Phase 10 diagnosis JSONL. Defaults to the standard results path.")
    parser.add_argument("--labels", type=Path, help="Evaluator labels. Defaults to the collection manifest's label file.")
    parser.add_argument("--output-dir", type=Path, help="Destination for the report. Defaults to the diagnosis directory.")
    args = parser.parse_args()
    try:
        collection, manifest = load_collection(args.data_dir, args.collection)
        diagnoses_path = args.diagnoses or (
            ROOT / "results" / "analyst" / args.collection / args.feature_set / f"{args.split}_diagnoses.jsonl"
        )
        labels_path = args.labels or collection_artifact_path(args.data_dir, collection, manifest["labels_file"], "labels")
        reports = [AnalysisResult.model_validate(row) for row in read_jsonl(diagnoses_path)]
        graphs = load_region_graphs(collection, args.data_dir, args.split)
        evidence = load_evidence(labels_path, [
            {"execution_id": report.execution_id, "trace_id": report.trace_id, "task_id": report.task_id}
            for report in reports
        ])
        result = evaluate_attribution(reports, graphs, evidence)
        output = args.output_dir or diagnoses_path.parent
        evaluation_path = output / f"{args.split}_attribution_evaluation.json"
        payload = {
            "schema_version": 1, "collection": collection.collection, "split": args.split,
            "feature_set": args.feature_set, "diagnoses_file": str(diagnoses_path), "labels_file": str(labels_path),
            **result,
        }
        output.mkdir(parents=True, exist_ok=True)
        publish_artifacts([(evaluation_path, [json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False)])])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.error(str(error))

    metrics = result["metrics"]
    print(f"Evaluated {metrics['evaluated_executions']}/{metrics['expected_executions']} executions with Transition Units.")
    for category, counts in metrics["by_execution_category"].items():
        breakdown = ", ".join(f"{key}={counts[key]}" for key in DISPOSITIONS if counts[key])
        print(f"{category}: {breakdown}")
    print(f"Executions with recovery guidance: {metrics['executions_with_guidance']}")
    for reference, key in (("Verified causal origins", "causal_origin"), ("Verified injection locations", "injection_location")):
        group = metrics[key]
        if group["labeled_executions"]:
            print(f"{reference} matched by the primary diagnosis: {group['step_hits']}/{group['labeled_executions']}")
        else:
            print(f"{reference} available for evaluation: 0")
    print(f"Evaluation: {evaluation_path}")


if __name__ == "__main__":
    main()

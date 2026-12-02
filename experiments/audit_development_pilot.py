"""Score a pilot with a saved detector and export comparable Analyst packets."""

import argparse
import json
from collections import defaultdict
from pathlib import Path

from dataset.utils.file_utils import DATA_DIR, ROOT, publish_artifacts
from matrace.detection.dataset import load_collection
from matrace.detection.isolation_forest import load_detector
from matrace.detection.regions import AnomalyScore, build_candidate_region, load_region_graphs
from matrace.features.dataset import extract_collection

from .validate_development_pilot import evaluate_pilot


VARIANTS = {
    "baseline": {},
    "rule_seeds": {"rule_seeds": True},
    "rule_evidence": {"rule_seeds": True, "include_observed_violations": True},
    "full_trace": {"full_trace": True},
}


def packet_metrics(packet, encoded, target):
    node = next((node for node in packet["nodes"] if node["transition_id"] == target), None)
    return {
        "seed_strategy": packet["seed_strategy"],
        "retained_transitions": len(packet["nodes"]),
        "packet_bytes": len(encoded.encode("utf-8")),
        "target_present": node is not None,
        "target_observed_violations": [finding["kind"] for finding in node.get("observed_violations", [])] if node else [],
    }


def build_diagnostics(graphs, scored_rows, pairs):
    scores = defaultdict(list)
    for row in scored_rows:
        score = AnomalyScore.model_validate({field: row[field] for field in AnomalyScore.model_fields})
        scores[score.execution_id].append(score)
    if scores.keys() != graphs.keys():
        raise ValueError("Expected scores for every execution with a dependency graph in the development split.")

    pair_runs = {pair[side]["execution_id"]: (pair, side) for pair in pairs for side in ("clean", "faulted")}
    if not pair_runs.keys() <= graphs.keys():
        raise ValueError("All pilot pairs must belong to the requested development split and have recorded graphs.")
    packets = {name: [] for name in VARIANTS}
    summaries = []
    for key, graph in graphs.items():
        pair, side = pair_runs.get(key, (None, None))
        target = pair[side]["target_transition_id"] if pair else None
        variants = {}
        for name, options in VARIANTS.items():
            packet = build_candidate_region(graph, scores[key], **options)
            payload = json.dumps(packet, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            packets[name].append(payload)
            if pair:
                variants[name] = packet_metrics(packet, payload, target)
        if pair:
            indexed = {score.transition_id: score for score in scores[key]}
            ranked = sorted(graph, key=lambda node: indexed[node].anomaly_score, reverse=True)
            summaries.append({
                "execution_id": key, "task_id": pair["task_id"], "side": side,
                "pair_verified": pair["verified"],
                "injection_applied_and_linked": side == "faulted" and pair["checks"]["applied_location_matches_trace"],
                "target_transition_id": target, "full_transition_count": len(graph),
                "target_score": indexed[target].anomaly_score if target is not None else None,
                "target_rank": ranked.index(target) + 1 if target is not None else None,
                "target_flagged": indexed[target].anomaly_flag if target is not None else None,
                "variants": variants,
            })
    return packets, summaries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", required=True, help="Saved development collection.")
    parser.add_argument("--detector", required=True, type=Path, help="Trusted local detector.joblib to score without refitting.")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR, help="Collection artifact root.")
    parser.add_argument("--split", choices=("train", "validation"), default="train")
    parser.add_argument("--output-dir", type=Path, help="New directory for the audit and Analyst packets.")
    args = parser.parse_args()
    output = args.output_dir or ROOT / "results" / "development_pilot" / args.collection / "diagnostics"
    destination = output / "diagnostic_audit.json"
    packet_paths = {name: output / f"{name}_regions.jsonl" for name in VARIANTS}
    try:
        collection, manifest = load_collection(args.data_dir, args.collection)
        if any(path.exists() or path.is_symlink() for path in (destination, *packet_paths.values())):
            raise FileExistsError(output)

        pilot = evaluate_pilot(args.data_dir, args.collection)
        detector = load_detector(args.detector)
        if detector.dataset_version != collection.dataset_version:
            raise ValueError("The frozen detector and pilot must use the same dataset version.")
        rows = extract_collection(collection, args.data_dir)[args.split]
        graphs = load_region_graphs(collection, args.data_dir, args.split)
        packets, summaries = build_diagnostics(graphs, detector.score_transitions(rows), pilot["pairs"])

        output.mkdir(parents=True, exist_ok=True)
        report = {
            "schema_version": 1, "collection": args.collection, "collection_source": manifest.get("source"), "split": args.split,
            "detector": str(args.detector), "detector_collection": detector.collection, "threshold": detector.threshold,
            "feature_set": detector.feature_set, "pairs_verified": pilot["pairs_verified"], "runs": summaries,
        }
        publish_artifacts([
            (destination, [json.dumps(report, indent=2, allow_nan=False)]),
            *((packet_paths[name], rows) for name, rows in packets.items()),
        ])
    except FileExistsError:
        parser.error(f"Audit outputs already exist in {output}. Use the saved packets or choose a new --output-dir to rerun.")
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))
    print(f"Audited {len(summaries)} paired runs on the {args.split} split. Verified pairs: {pilot['pairs_verified']}.")
    print(f"Audit and observable Analyst packets: {output}")


if __name__ == "__main__":
    main()

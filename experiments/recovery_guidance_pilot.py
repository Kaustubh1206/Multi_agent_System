"""Assess and evaluate recovery guidance on the six verified development runs."""

import argparse
import json
from pathlib import Path

from langchain_ollama import ChatOllama
from ollama import ResponseError

from dataset.utils.file_utils import DATA_DIR, ROOT, publish_artifacts, read_jsonl, records_by_id
from matrace.analyst.recovery_guidance import assess_recovery
from matrace.analyst.schema import AnalysisResult
from matrace.detection.dataset import load_collection
from matrace.detection.regions import load_region_graphs

from .validate_development_pilot import evaluate_pilot


EXPECTED_STRATEGIES = {"V2-01": "retry_read_once", "V2-02": "retry_read_once", "V2-21": "reconcile_action"}


def evaluate_guidance(pairs, reports, assessments):
    expected_ids = {pair[side]["execution_id"] for pair in pairs for side in ("clean", "faulted")}
    if (len(pairs) != len(EXPECTED_STRATEGIES) or {pair["task_id"] for pair in pairs} != EXPECTED_STRATEGIES.keys()
            or len(expected_ids) != 2 * len(pairs) or expected_ids != reports.keys() or expected_ids != assessments.keys()):
        raise ValueError("Expected one diagnosis and assessment for each of the six paired development runs.")

    runs = []
    for pair in pairs:
        for side in ("clean", "faulted"):
            target = pair[side]
            key = target["execution_id"]
            diagnosis = reports[key].diagnosis
            assessment = assessments[key]
            guided = assessment["guidance"] is not None
            if side == "faulted":
                strategy = EXPECTED_STRATEGIES[pair["task_id"]]
                matched = (diagnosis.failure_transition_id, diagnosis.responsible_agent) == (
                    target["target_transition_id"], pair["target_agent"],
                )
                appropriate = (matched and guided and assessment.get("strategy") == strategy
                               and assessment.get("tool_event_id") == target["target_event_id"])
            else:
                strategy, matched, appropriate = None, None, not guided
            runs.append({
                "execution_id": key, "task_id": pair["task_id"], "side": side, "diagnosis_status": diagnosis.status,
                "failure_transition_id": diagnosis.failure_transition_id, "responsible_agent": diagnosis.responsible_agent,
                "expected_strategy": strategy, "injection_location_matched": matched,
                "appropriate_guidance": appropriate, **assessment,
            })

    faulted = [run for run in runs if run["side"] == "faulted"]
    metrics = {
        "verified_pairs": sum(pair["verified"] for pair in pairs),
        "injection_location_matches": sum(run["injection_location_matched"] for run in faulted),
        "faulted_runs_with_appropriate_guidance": sum(run["appropriate_guidance"] for run in faulted),
        "clean_runs_with_guidance": sum(run["side"] == "clean" and run["guidance"] is not None for run in runs),
    }
    passed = metrics["verified_pairs"] == len(pairs) and all(run["appropriate_guidance"] for run in runs)
    return {"passed": passed, "metrics": metrics, "runs": runs}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", required=True, help="Saved six-run development collection.")
    parser.add_argument("--diagnoses", required=True, type=Path, help="Saved prompt v3 diagnoses with both evidence flags.")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR, help="Trace, graph, and manifest root.")
    parser.add_argument("--split", choices=("train", "validation"), default="train")
    parser.add_argument("--output-dir", type=Path, help="New directory for the pilot report.")
    args = parser.parse_args()

    try:
        collection, _ = load_collection(args.data_dir, args.collection)
        output = args.output_dir or ROOT / "results" / "development_pilot" / args.collection / "recovery_guidance"
        path = output / "recovery_guidance_pilot.json"
        if path.exists():
            raise FileExistsError(f"Pilot report already exists: {path}. Choose another --output-dir.")
        reports = records_by_id(read_jsonl(args.diagnoses), "execution_id")
        graphs = load_region_graphs(collection, args.data_dir, args.split)
        if len(graphs) != 6 or reports.keys() != graphs.keys():
            raise ValueError("The pilot requires the original six executions and a saved diagnosis for each.")
        reports = {key: AnalysisResult.model_validate(row) for key, row in reports.items()}
        for key, report in reports.items():
            graph = graphs[key]
            if (report.trace_id, report.task_id) != (graph.graph["trace_id"], graph.graph["task_id"]):
                raise ValueError(f"Diagnosis disagrees with the observed execution {key}.")
            if not (report.prompt_version == 3 and report.require_direct_evidence and report.citation_only_retry):
                raise ValueError("Use prompt v3 diagnoses with both direct evidence and citation-only retry enabled.")
        models = {report.model for report in reports.values()}
        if len(models) != 1:
            raise ValueError("The saved diagnoses must use the same Analyst model on all six runs.")

        model_name = models.pop()
        model = ChatOllama(model=model_name, temperature=0, reasoning=False, num_ctx=16384, num_predict=256)
        assessments = {key: assess_recovery(report.diagnosis, graphs[key], model) for key, report in reports.items()}

        verified = evaluate_pilot(args.data_dir, args.collection)
        result = evaluate_guidance(verified["pairs"], reports, assessments)
        payload = {
            "schema_version": 1, "collection": args.collection, "split": args.split,
            "collection_source": verified["collection_source"], "model": model_name,
            "diagnoses_file": str(args.diagnoses), **result,
        }
        output.mkdir(parents=True, exist_ok=True)
        publish_artifacts([(path, [json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False)])])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ResponseError) as error:
        parser.error(str(error))

    for run in result["runs"]:
        print(f"{run['task_id']} {run['side']}: {run['status']}")
    metrics = result["metrics"]
    print(f"Injection locations matched: {metrics['injection_location_matches']}/3")
    print(f"Faulted runs with appropriate guidance: {metrics['faulted_runs_with_appropriate_guidance']}/3")
    print(f"Clean runs with guidance: {metrics['clean_runs_with_guidance']}/3")
    print(f"Guidance pilot: {'passed' if result['passed'] else 'failed'}")
    print(f"Report: {path}")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

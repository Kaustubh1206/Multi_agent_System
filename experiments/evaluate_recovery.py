"""Compare one full retail re-execution with blind, generic, and targeted feedback."""

import argparse
import json
from pathlib import Path
from statistics import mean

from pydantic import TypeAdapter

from dataset.paths import collection_artifact_path
from dataset.utils.file_utils import DATA_DIR, ROOT, publish_artifacts, read_json, read_jsonl, records_by_id
from evaluation.deepeval.dataset import ACTION_TASKS, TASKS
from evaluation.deepeval.runner import preflight
from matrace.analyst.schema import RecoveryGuidance
from matrace.detection.dataset import load_collection
from matrace.tracing.schema import ExecutionFinished, ModelCall, NodeInvocation, ToolCall
from matrace.transitions.builder import read_trace
from retail_mas.recovery import READ_CHECKS, RECONCILE

from .run_fault_pilot import ExecutionLabel, FaultPlan, collect_execution
from .validate_development_pilot import PLAN, evaluate_pilot


SCHEDULES = ("transient_cleared", "persistent")
METHODS = ("blind_retry", "generic_feedback", "matrace_guidance")
GENERIC = {"agent": None, "strategy": "generic"}
BUSINESS_CHECKS = {
    "status", "reason_code", "final_response_present", "customer", "order_access", "eligibility", "merchandise_value",
    "runtime_changes_match", "refund_amount_cents", "transaction", "fixture_unchanged", "confirmed_before_write",
}


def replay_inputs(data_dir, name, guidance_file):
    collection, manifest = load_collection(data_dir, name)
    verified = evaluate_pilot(data_dir, name)
    report = read_json(guidance_file)
    if (report["schema_version"], report["collection"], report["collection_source"]) != (
        1, name, verified["collection_source"],
    ) or report["passed"] is not True or not all(pair["verified"] for pair in verified["pairs"]):
        raise ValueError("Phase 11 requires a passing guidance report and verified pairs for this collection.")

    labels_path = collection_artifact_path(data_dir, collection, manifest["labels_file"], "labels")
    labels = records_by_id(read_jsonl(labels_path), "execution_id")
    runs = records_by_id(report["runs"], "execution_id")
    expected_ids = {pair[side]["execution_id"] for pair in verified["pairs"] for side in ("clean", "faulted")}
    if runs.keys() != expected_ids:
        raise ValueError("The guidance report must cover all six verified development runs.")

    cases = records_by_id(TASKS + ACTION_TASKS, "id")
    plans = {plan.task_id: plan.fault for plan in TypeAdapter(list[FaultPlan]).validate_json(PLAN.read_bytes())}
    inputs = []
    for pair in verified["pairs"]:
        task_id = pair["task_id"]
        clean, faulted = pair["clean"], pair["faulted"]
        original = ExecutionLabel.model_validate(labels[faulted["execution_id"]])
        observation = runs[original.execution_id]
        guidance = RecoveryGuidance.model_validate(observation["guidance"])
        expected_instruction = READ_CHECKS.get(pair["target_tool"], RECONCILE)
        strategy = "reconcile_action" if pair["target_tool"] == "execute_order_action" else "retry_read_once"
        if (runs[clean["execution_id"]]["guidance"] is not None or observation["status"] != "guided"
                or observation["task_id"] != task_id or observation["side"] != "faulted"
                or observation["strategy"] != strategy
                or observation["tool_event_id"] != faulted["target_event_id"]
                or (guidance.transition_id, guidance.agent, guidance.instruction) != (
                    faulted["target_transition_id"], pair["target_agent"], expected_instruction,
                )):
            raise ValueError(f"Guidance disagrees with the verified operation for {task_id}.")

        if pair["target_tool"] == "execute_order_action":
            runtime = original.actual_outcome.get("runtime")
            if not runtime or runtime != {"order_changes": [], "transactions": {}, "refund_amount_cents": 0}:
                raise ValueError(f"The original action's recorded state and ledger must show no committed write for {task_id}.")
        inputs.append((cases[task_id], plans[task_id], original, {"agent": guidance.agent, "strategy": strategy}))
    return inputs


def replay_row(label, trace_path, trace_root):
    events = list(read_trace(trace_path))
    finish = next(event for event in events if isinstance(event, ExecutionFinished))
    checks = label.actual_outcome.get("deterministic_checks", {})
    business = {key: passed for key, passed in checks.items() if key in BUSINESS_CHECKS}
    workflow = {key: passed for key, passed in checks.items() if key not in BUSINESS_CHECKS and key != "tool_sequence"}
    business_correct = bool(business) and all(business.values())
    workflow_correct = bool(workflow) and all(workflow.values())
    runtime = label.actual_outcome.get("runtime")
    return {
        "execution_id": label.execution_id, "trace_id": label.trace_id, "trace_file": trace_path.relative_to(trace_root).as_posix(),
        "category": label.category, "termination": finish.termination, "fault_applied": label.injection_applied,
        "recovered": business_correct and workflow_correct, "business_correct": business_correct,
        "workflow_correct": workflow_correct, "original_tool_sequence_matched": checks.get("tool_sequence"),
        "deterministic_checks": checks, "transactions": len(runtime["transactions"]) if runtime else None,
        "agent_invocations": sum(isinstance(event, NodeInvocation) for event in events),
        "tool_calls": sum(isinstance(event, ToolCall) for event in events),
        "model_calls": sum(isinstance(event, ModelCall) for event in events), "latency_ms": finish.duration_ms,
    }


def compare_replays(inputs, schedules, output):
    """Use a new graph, fixture, and fault injector for each single replay."""
    rows = []
    for schedule in schedules:
        for task, fault, original, feedback in inputs:
            replay_fault = fault.model_copy(update={"persistence": "persistent"}) if schedule == "persistent" else None
            for method, advice in zip(METHODS, (None, GENERIC, feedback), strict=True):
                trace_dir = output / "traces" / schedule / task["id"] / method
                trace_dir.mkdir(parents=True)
                label = collect_execution(task, trace_dir, fault=replay_fault, recovery_feedback=advice)
                [trace_path] = trace_dir.glob("*.jsonl")
                rows.append({"task_id": task["id"], "original_execution_id": original.execution_id,
                             "schedule": schedule, "method": method, "feedback_agent": advice["agent"] if advice else None,
                             **replay_row(label, trace_path, output)})
    return rows


def summarize(rows, schedules):
    summaries = []
    for schedule in schedules:
        for method in METHODS:
            attempts = [row for row in rows if (row["schedule"], row["method"]) == (schedule, method)]
            recovered = sum(row["recovered"] for row in attempts)
            summaries.append({
                "schedule": schedule, "method": method, "attempts": len(attempts), "recovered": recovered,
                "recovery_rate": recovered / len(attempts), "applied_faults": sum(row["fault_applied"] for row in attempts),
                "business_successes": sum(row["business_correct"] for row in attempts),
                "workflow_successes": sum(row["workflow_correct"] for row in attempts),
                **{f"mean_{key}": mean(row[key] for row in attempts)
                   for key in ("agent_invocations", "tool_calls", "model_calls", "latency_ms")},
            })
    return summaries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", required=True, help="Verified Phase 10.5 development collection.")
    parser.add_argument("--guidance-report", required=True, type=Path, help="Passing recovery_guidance_pilot.json.")
    parser.add_argument("--data-dir", default=DATA_DIR, type=Path, help="Original trace, label, and manifest root.")
    parser.add_argument("--schedule", choices=SCHEDULES, action="append", help="Repeat to select schedules. Defaults to both.")
    parser.add_argument("--output-dir", type=Path, help="New destination for replay traces and the comparison report.")
    args = parser.parse_args()
    schedules = tuple(dict.fromkeys(args.schedule or SCHEDULES))
    output = args.output_dir or ROOT / "results" / "development_pilot" / args.collection / "phase11_reexecution"
    try:
        if output.exists():
            raise FileExistsError(f"Recovery output already exists: {output}. Choose another --output-dir.")
        inputs = replay_inputs(args.data_dir, args.collection, args.guidance_report)
        models = preflight(None)
        output.mkdir(parents=True)
        rows = compare_replays(inputs, schedules, output)
        summaries = summarize(rows, schedules)
        report = output / "recovery_evaluation.json"
        payload = {"schema_version": 1, "collection": args.collection, "guidance_report": str(args.guidance_report),
                   "ollama_model_digests": models, "replays_per_method_per_case_per_schedule": 1,
                   "summary": summaries, "executions": rows}
        publish_artifacts([(report, [json.dumps(payload, indent=2, allow_nan=False)])])
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        parser.error(str(error))

    for row in summaries:
        print(f"{row['schedule']} {row['method']}: recovered={row['recovered']}/{row['attempts']}, "
              f"applied_faults={row['applied_faults']}")
    print(f"Report: {report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

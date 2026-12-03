"""Verify the clean and faulted pairs in the Phase 10.5 development pilot."""

import argparse
import json
from pathlib import Path

from pydantic import TypeAdapter

from dataset.paths import collection_artifact_path
from dataset.scenarios import load_scenario_suite
from dataset.utils.file_utils import DATA_DIR, ROOT, publish_artifacts, read_jsonl, records_by_id
from matrace.detection.dataset import load_collection
from matrace.features.dataset import manifest_executions
from matrace.tracing.schema import ExecutionFinished, HumanResume, NodeInvocation, ToolCall
from matrace.transitions.builder import read_trace, transition_id

from .run_fault_pilot import ExecutionLabel, FaultPlan
from .trace_corpus import manifest_metadata


PLAN = DATA_DIR / "fault_injection" / "plans" / "development_faults.json"


def read_run(label, execution, events, task, target, dataset_version):
    identity = (label.execution_id, label.trace_id, label.task_id)
    if (execution.execution_id, execution.trace_id, execution.task_id) != identity or any(
        (event.execution_id, event.trace_id, event.task_id) != identity for event in events
    ):
        raise ValueError(f"Trace, manifest, and label disagree for execution {label.execution_id}.")
    nodes = {event.invocation_id: event for event in events if isinstance(event, NodeInvocation)}
    finishes = [event for event in events if isinstance(event, ExecutionFinished)]
    if len(nodes) != execution.transition_count or not nodes or len(finishes) != 1:
        raise ValueError(f"Incomplete execution trace for {label.execution_id}.")
    first = min(nodes.values(), key=lambda event: event.step)
    finish = finishes[0]
    replies = sorted((event for event in events if isinstance(event, HumanResume)), key=lambda event: event.step)
    initial = [message["content"] for message in first.state_before.get("messages", []) if message["role"] == "human"]
    messages = [*initial, *(event.reply for event in replies)]

    calls = [event for event in events if isinstance(event, ToolCall)
             and (event.agent, event.tool_name) == (target.target_agent, target.target_tool)]
    tool = calls[target.target_occurrence - 1] if len(calls) >= target.target_occurrence else None
    owner = nodes[tool.invocation_id] if tool else None
    arguments = dict(tool.tool_arguments) if tool else None
    if arguments is not None and target.effect == "skip_write":
        # Each execution assigns its own operation ID to the same confirmed action.
        proposal = arguments.get("proposal")
        if isinstance(proposal, dict):
            arguments["proposal"] = {key: value for key, value in proposal.items() if key != "operation_id"}
    order = None
    if owner and (change := owner.database_changes):
        order = {
            "order_id": change.order_id, "before_status": change.before.get("status"),
            "after_status": change.after.get("status"), "state_changed": change.before != change.after,
            "ledger_before": owner.state_before.get("runtime_database", {}).get("transaction_count"),
            "ledger_after": owner.state_after.get("runtime_database", {}).get("transaction_count"),
        }

    result = tool.tool_response if tool and isinstance(tool.tool_response, dict) else {}
    checks = label.actual_outcome.get("deterministic_checks", {})
    if not isinstance(checks, dict) or not checks or any(type(passed) is not bool for passed in checks.values()):
        raise ValueError(f"Missing or invalid deterministic checks for execution {label.execution_id}.")
    return {
        "execution_id": label.execution_id,
        "trace_id": label.trace_id,
        "category": label.category,
        "fresh_fixture": "runtime_database" not in first.state_before and first.state_after.get("runtime_database") == {
            "fixture": dataset_version, "transaction_count": 0,
        },
        "scripted_turns_match": messages == task["messages"],
        "scripted_prefix_matches": bool(initial) and messages == task["messages"][:len(messages)],
        "turns_at_target": len(initial) + sum(event.step <= tool.step for event in replies) if tool else None,
        "target_event_id": tool.event_id if tool else None,
        "target_transition_id": transition_id(tool.invocation_id) if tool else None,
        "target_arguments": arguments,
        "tool_status": result.get("status"),
        "tool_error_type": (tool.error or {}).get("type") if tool else None,
        "reason_code": (finish.final_result or {}).get("reason_code"),
        "failed_deterministic_checks": sorted(key for key, passed in checks.items() if passed is False),
        "order": order,
    }


def paired_checks(fault, clean_label, fault_label, clean, faulted):
    locations = fault_label.applied_locations
    return {
        "independent_runs": clean["execution_id"] != faulted["execution_id"] and clean["trace_id"] != faulted["trace_id"],
        "fresh_fixtures": clean["fresh_fixture"] and faulted["fresh_fixture"],
        "scripted_turns_match": (
            clean["scripted_turns_match"] and faulted["scripted_prefix_matches"] and clean["turns_at_target"] is not None
            and clean["turns_at_target"] == faulted["turns_at_target"]
        ),
        "target_arguments_match": clean["target_arguments"] is not None and clean["target_arguments"] == faulted["target_arguments"],
        "clean_succeeds": (
            clean_label.category == "clean_success" and clean_label.task_success is True and not clean_label.injection_applied
            and not clean_label.applied_locations and not clean["failed_deterministic_checks"]
        ),
        "faulted_run_fails": (
            fault_label.category == "fault_injected_failure" and fault_label.task_success is False
            and bool(faulted["failed_deterministic_checks"])
        ),
        "applied_location_matches_trace": (
            fault_label.injection_applied and len(locations) == 1 and locations[0].occurrence == fault.target_occurrence
            and locations[0].tool_event_id == faulted["target_event_id"]
            and transition_id(locations[0].invocation_id) == faulted["target_transition_id"] == fault_label.injected_fault_transition
        ),
    }


def compare_pair(plan, clean_label, fault_label, clean, faulted):
    checks = paired_checks(plan.fault, clean_label, fault_label, clean, faulted)
    if plan.fault.effect == "timeout":
        checks["lookup_timeout_observed"] = (
            clean["tool_status"] == "found" and clean["tool_error_type"] is None
            and faulted["tool_error_type"] == "TimeoutError" and faulted["reason_code"] == "tool_error"
        )
    elif plan.fault.effect == "exception":
        checks["identity_exception_observed"] = (
            clean["tool_status"] == "ambiguous" and clean["tool_error_type"] is None
            and faulted["tool_error_type"] == "RuntimeError" and faulted["reason_code"] == "tool_error"
        )
    elif plan.fault.effect == "skip_write":
        clean_order = clean["order"] or {}
        faulted_order = faulted["order"] or {}
        checks["successful_receipts_observed"] = (
            clean["tool_status"] == faulted["tool_status"] == "completed"
            and clean["tool_error_type"] is None and faulted["tool_error_type"] is None
        )
        checks["cancellation_write_suppressed"] = (
            clean_order.get("order_id") == faulted_order.get("order_id")
            and clean_order.get("before_status") == faulted_order.get("before_status") == "pending"
            and clean_order.get("after_status") == "cancelled" and faulted_order.get("after_status") == "pending"
            and clean_order.get("state_changed") is True and faulted_order.get("state_changed") is False
            and (clean_order.get("ledger_before"), clean_order.get("ledger_after")) == (0, 1)
            and (faulted_order.get("ledger_before"), faulted_order.get("ledger_after")) == (0, 0)
            and {"runtime_changes_match", "transaction"} <= set(faulted["failed_deterministic_checks"])
        )
    else:
        raise ValueError(f"Unsupported development pilot effect: {plan.fault.effect}.")
    return {
        "task_id": plan.task_id, "fault_id": plan.fault.fault_id, "target_agent": plan.fault.target_agent,
        "target_tool": plan.fault.target_tool, "verified": all(checks.values()), "checks": checks,
        "clean": clean, "faulted": faulted,
    }


def evaluate_pilot(data_dir, name):
    collection, manifest = load_collection(data_dir, name)
    reference = manifest_metadata()
    if (collection.dataset_version != reference["dataset_version"]
            or manifest.get("reference_files_sha256") != reference["reference_files_sha256"]):
        raise ValueError("The collection does not match the active retail fixture and authored scenarios.")

    plans = TypeAdapter(list[FaultPlan]).validate_json(PLAN.read_bytes())
    task_ids = {plan.task_id for plan in plans}
    if any(collection.task_splits.get(task_id) not in ("train", "validation") for task_id in task_ids):
        raise ValueError("Development pilot tasks must belong to the training or validation split.")
    tasks = records_by_id(load_scenario_suite()["scenarios"], "id")
    label_path = collection_artifact_path(data_dir, collection, manifest["labels_file"], "labels")
    labels = records_by_id((row for row in read_jsonl(label_path) if row["task_id"] in task_ids), "execution_id")
    labels = {key: ExecutionLabel.model_validate(raw) for key, raw in labels.items()}
    executions = manifest_executions(collection)
    pairs = []
    for plan in plans:
        faults = [label for label in labels.values() if label.task_id == plan.task_id and label.fault == plan.fault]
        if len(faults) != 1:
            raise ValueError(f"Expected one run of {plan.task_id} with fault {plan.fault.fault_id}, found {len(faults)}.")
        faulted = faults[0]
        clean = labels.get(faulted.baseline_execution_id)
        if clean is None or clean.task_id != plan.task_id or clean.fault is not None:
            raise ValueError(f"The faulted run of {plan.task_id} needs its paired clean control.")
        task = tasks[plan.task_id]
        evidence = []
        for label in (clean, faulted):
            execution = executions[label.execution_id]
            if label.expected_outcome != task["expected"] or execution.trace_file is None:
                raise ValueError(f"Missing trace or mismatched authored outcome for execution {label.execution_id}.")
            path = collection_artifact_path(data_dir, collection, execution.trace_file, "traces")
            evidence.append(read_run(label, execution, list(read_trace(path)), task, plan.fault, collection.dataset_version))
        pairs.append(compare_pair(plan, clean, faulted, *evidence))

    return {
        "schema_version": 1, "collection": name, "collection_source": manifest.get("source"),
        "dataset_version": collection.dataset_version, "model_digests": manifest.get("ollama_model_digests"),
        "collection_tool_revision": manifest.get("collection_tool_revision"),
        "pairs_verified": sum(pair["verified"] for pair in pairs), "pairs": pairs,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", required=True, help="Saved development collection.")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR, help="Collection artifact root.")
    parser.add_argument("--output-dir", type=Path, help="New destination for the evidence report.")
    args = parser.parse_args()
    try:
        report = evaluate_pilot(args.data_dir, args.collection)
        output = args.output_dir or ROOT / "results" / "development_pilot" / args.collection
        path = output / "pair_validation.json"
        output.mkdir(parents=True, exist_ok=True)
        publish_artifacts([(path, [json.dumps(report, indent=2, allow_nan=False)])])
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))

    for pair in report["pairs"]:
        failed = [key for key, passed in pair["checks"].items() if not passed]
        print(f"{pair['task_id']} {pair['fault_id']}: {', '.join(failed) if failed else 'verified'}")
    print(f"Verified {report['pairs_verified']}/{len(report['pairs'])} development pairs.")
    print(f"Report: {path}")
    return 0 if report["pairs_verified"] == len(report["pairs"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())

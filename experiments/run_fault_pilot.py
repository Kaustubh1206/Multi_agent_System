"""Collect paired runs with local traces and a separate ground-truth JSONL."""

import argparse
import sys
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter

from evaluation.deepeval.dataset import ACTION_TASKS, PHASE2_TASKS, TASKS
from evaluation.deepeval.runner import preflight, run_mas
from matrace.tracing.collector import TraceRecorder
from matrace.transitions.builder import transition_id

from .fault_injector import AppliedFault, FaultConfig, FaultInjector


class FaultPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    fault: FaultConfig


class ExecutionLabel(BaseModel):
    trace_id: str
    execution_id: str
    task_id: str
    baseline_execution_id: str | None = None
    category: Literal["clean_success", "natural_failure", "fault_injected_failure",
                      "fault_injected_success", "fault_not_applied", "execution_error"]
    fault: FaultConfig | None = None
    injection_applied: bool
    target_calls_seen: int
    applied_locations: list[AppliedFault]
    injected_fault_transition: str | None = None
    causal_origin_transition: str | None = None
    decisive_failure_transition: str | None = None
    affected_transitions: list[str] | None = None
    task_success: bool | None
    expected_outcome: dict[str, JsonValue]
    actual_outcome: dict[str, JsonValue]


PILOT = (
    FaultPlan(task_id="V2-01", fault=FaultConfig(
        fault_id="pilot-order-timeout", category="F1", target_agent="order",
        target_tool="get_order", effect="timeout",
    )),
    FaultPlan(task_id="V2-21", fault=FaultConfig(
        fault_id="pilot-cancellation-write", category="F5", target_agent="order",
        target_tool="execute_order_action", effect="skip_write",
    )),
)


def collect_execution(task, trace_dir, *, fault=None, baseline=None, recovery_feedback=None):
    injector = FaultInjector(fault) if fault else None
    path = trace_dir / f"{task['id']}-{uuid4()}.jsonl"
    trace = TraceRecorder(path, task_id=task["id"], tool_interceptor=injector)
    try:
        with trace:
            case, checks = run_mas(task, trace=trace, capture_runtime=True, recovery_feedback=recovery_feedback)
    except Exception as error:
        if not trace.finished:
            raise
        success = None
        actual = {"error": type(error).__name__}
        print(f"  Execution error: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
    else:
        success = all(checks.values())
        actual = {"result": case.metadata["structured_result"], "termination": case.metadata["termination"],
                  "runtime": case.metadata["runtime_outcome"], "deterministic_checks": checks}

    applied = sorted(injector.applied, key=lambda location: location.occurrence) if injector else []
    if success is None:
        category = "execution_error"
    elif applied:
        category = "fault_injected_success" if success else "fault_injected_failure"
    elif injector:
        category = "fault_not_applied"
    else:
        category = "clean_success" if success else "natural_failure"
    label = ExecutionLabel(
        **trace.metadata, baseline_execution_id=baseline.execution_id if baseline else None,
        category=category, fault=fault, injection_applied=bool(applied),
        target_calls_seen=injector.target_calls_seen if injector else 0,
        applied_locations=applied,
        injected_fault_transition=transition_id(applied[0].invocation_id) if applied else None,
        task_success=success, expected_outcome=task["expected"], actual_outcome=actual,
    )
    print(f"{task['id']} {category}: {path}", flush=True)
    return label


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace-dir", type=Path, required=True, help="Directory for observable execution traces.")
    parser.add_argument("--labels", type=Path, required=True, help="New JSONL file for evaluator ground truth.")
    parser.add_argument("--fault-plan", type=Path, help="JSON array of task IDs and fault configurations.")
    parser.add_argument("--control", action="append", default=[], metavar="TASK_ID",
                        help="Run an additional case without a fault.")
    args = parser.parse_args()
    if args.labels.resolve().is_relative_to(args.trace_dir.resolve()):
        parser.error("Store ground-truth labels outside the observable trace directory.")

    cases = {task["id"]: task for task in TASKS + ACTION_TASKS + PHASE2_TASKS}
    try:
        plans = (TypeAdapter(list[FaultPlan]).validate_json(args.fault_plan.read_bytes())
                 if args.fault_plan else PILOT)
        unknown = ({plan.task_id for plan in plans} | set(args.control)) - cases.keys()
        if unknown:
            raise ValueError("Unknown or unsupported task IDs: " + ", ".join(sorted(unknown)))
        if not plans and not args.control:
            raise ValueError("Select a fault plan or a control task.")
        if len({plan.fault.fault_id for plan in plans}) != len(plans):
            raise ValueError("Fault IDs in a plan must be unique.")
        if args.labels.exists():
            raise ValueError(f"Choose a new labels file: {args.labels}")
        preflight(None)
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))

    args.trace_dir.mkdir(parents=True, exist_ok=True)
    args.labels.parent.mkdir(parents=True, exist_ok=True)
    complete = True
    with args.labels.open("x", encoding="utf-8") as labels:
        def record(task, **kwargs):
            label = collect_execution(task, args.trace_dir, **kwargs)
            labels.write(label.model_dump_json() + "\n")
            labels.flush()
            return label

        for task_id in args.control:
            label = record(cases[task_id])
            complete &= label.task_success is not None
        for plan in plans:
            task = cases[plan.task_id]
            baseline = record(task)
            injected = record(task, fault=plan.fault, baseline=baseline)
            complete &= baseline.task_success is not None and injected.task_success is not None and injected.injection_applied
    print(f"Ground truth: {args.labels}", flush=True)
    return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main())

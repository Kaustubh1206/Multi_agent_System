"""Select verified normal rows and evaluate against known injection locations."""

from collections import defaultdict
from typing import Literal

from pydantic import BaseModel, Field, StrictBool
from sklearn.metrics import average_precision_score, f1_score

from dataset.utils.file_utils import read_jsonl
from matrace.tracing.schema import Identifier, JsonObject
from matrace.transitions.builder import transition_id


class AppliedLocation(BaseModel):
    invocation_id: Identifier


class ExecutionEvidence(BaseModel):
    execution_id: Identifier
    trace_id: Identifier
    task_id: Identifier
    category: Literal[
        "clean_success", "natural_failure", "fault_injected_failure", "fault_injected_success",
        "fault_not_applied", "execution_error",
    ]
    task_success: StrictBool | None
    injection_applied: StrictBool
    fault: JsonObject | None = None
    injected_fault_transition: Identifier | None = None
    causal_origin_transition: Identifier | None = None
    applied_locations: list[AppliedLocation] = Field(default_factory=list)

    @property
    def verified_clean(self):
        return (self.category == "clean_success" and self.task_success is True and not self.injection_applied
                and self.fault is None and self.injected_fault_transition is None and not self.applied_locations)


def load_evidence(path, rows):
    identities = {row["execution_id"]: (row["trace_id"], row["task_id"]) for row in rows}
    evidence = {}
    for raw in read_jsonl(path):
        if raw["execution_id"] not in identities:
            continue
        label = ExecutionEvidence.model_validate(raw)
        execution_id = label.execution_id
        if execution_id in evidence or identities[execution_id] != (label.trace_id, label.task_id):
            raise ValueError(f"Duplicate or mismatched evaluator label for execution {execution_id}")
        evidence[execution_id] = label
    return evidence


def verified_clean_rows(rows, evidence):
    eligible = {key for key, label in evidence.items() if label.verified_clean}
    return [row for row in rows if row["execution_id"] in eligible]


def applied_transition_ids(label, known_nodes):
    if label.category not in ("fault_injected_failure", "fault_injected_success") or not label.injection_applied:
        return set()
    targets = {transition_id(location.invocation_id) for location in label.applied_locations}
    if label.injected_fault_transition:
        if targets and label.injected_fault_transition not in targets:
            raise ValueError(f"Primary fault location disagrees with applied locations for {label.execution_id}")
        targets.add(label.injected_fault_transition)
    if not targets or targets - known_nodes:
        raise ValueError(f"Applied fault locations disagree with scored transitions for {label.execution_id}")
    return targets


def evaluate_scores(scores, evidence):
    by_execution = defaultdict(list)
    for row in scores:
        by_execution[row["execution_id"]].append(row)

    normal = []
    target_rows = []
    ranks = []
    for execution_id, rows in by_execution.items():
        label = evidence.get(execution_id)
        if label is None:
            continue
        if label.verified_clean:
            normal.extend(rows)
        elif targets := applied_transition_ids(label, {row["transition_id"] for row in rows}):
            target_rows.extend(row for row in rows if row["transition_id"] in targets)
            ranked = sorted(rows, key=lambda row: row["anomaly_score"], reverse=True)
            ranks.append(next(index for index, row in enumerate(ranked, start=1) if row["transition_id"] in targets))

    metrics = {
        "scored_executions": len(by_execution), "scored_transitions": len(scores),
        "clean_transitions": len(normal), "injected_executions": len(ranks),
        "injected_transitions": len(target_rows),
        "transitions_without_step_labels": len(scores) - len(normal) - len(target_rows),
        "clean_false_positive_rate": sum(row["anomaly_flag"] for row in normal) / len(normal) if normal else None,
        "injected_transition_recall": (
            sum(row["anomaly_flag"] for row in target_rows) / len(target_rows) if target_rows else None
        ),
        "hit_at_k": {str(k): sum(rank <= k for rank in ranks) / len(ranks) if ranks else None for k in (1, 3, 5)},
        "average_precision": None, "f1": None,
    }
    if normal and target_rows:
        truth = [0] * len(normal) + [1] * len(target_rows)
        candidates = normal + target_rows
        metrics["average_precision"] = float(average_precision_score(
            truth, [row["anomaly_score"] for row in candidates],
        ))
        metrics["f1"] = float(f1_score(truth, [row["anomaly_flag"] for row in candidates], zero_division=0))
    return metrics

"""Select verified retail failures for a matched recovery experiment."""

from dataclasses import dataclass
from typing import Literal

from pydantic import Field, model_validator

from dataset.paths import collection_artifact_path
from dataset.utils.file_utils import read_jsonl, records_by_id
from evaluation.deepeval.dataset import ACTION_TASKS, PHASE2_TASKS, TASKS
from matrace.analyst.schema import AnalysisResult
from matrace.dependency import build_dependency_graph
from matrace.detection.dataset import load_collection
from matrace.features.dataset import Split, manifest_executions
from matrace.tracing.schema import Identifier, Record
from matrace.transitions.builder import build_transitions, read_trace
from retail_mas.recovery import READ_CHECKS

from .run_fault_pilot import ExecutionLabel
from .trace_corpus import manifest_metadata
from .validate_development_pilot import paired_checks, read_run


Schedule = Literal["transient_cleared", "persistent"]
SCHEDULES = ("transient_cleared", "persistent")


class RecoveryManifest(Record):
    schema_version: Literal[1]
    collection: Identifier
    split: Split
    schedules: list[Schedule] = Field(min_length=1)
    executions: list[Identifier] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_selection(self):
        if len(set(self.schedules)) != len(self.schedules) or len(set(self.executions)) != len(self.executions):
            raise ValueError("List each fault schedule and source execution once.")
        return self


@dataclass(frozen=True)
class ReplayCase:
    task: dict
    original: ExecutionLabel
    assessment: dict

    @property
    def feedback(self):
        guidance = self.assessment.get("guidance")
        if guidance:
            return {"agent": guidance["agent"], "strategy": self.assessment["strategy"]}
        return None

    def metadata(self):
        fault = self.original.fault
        return {
            "task_id": self.task["id"], "title": self.task["title"], "family": self.task["category"],
            "fault": {"id": fault.fault_id, "category": fault.category, "effect": fault.effect,
                      "agent": fault.target_agent, "tool": fault.target_tool},
            "diagnosis_transition_id": self.assessment.get("diagnosis_transition_id"),
            "guidance_status": self.assessment["status"], "guidance": self.assessment.get("guidance"),
        }


def require_no_committed_write(label):
    if label.actual_outcome.get("runtime") != {"order_changes": [], "transactions": {}, "refund_amount_cents": 0}:
        raise ValueError(f"The original action's recorded state and ledger must show no committed write for {label.task_id}.")


def verify_case(data_dir, collection, runs, labels, tasks, key, split):
    original = ExecutionLabel.model_validate(labels[key])
    clean = ExecutionLabel.model_validate(labels[original.baseline_execution_id])
    fault = original.fault
    if (fault is None or clean.fault is not None or original.task_id != clean.task_id
            or any(runs[label.execution_id].split != split for label in (original, clean))):
        raise ValueError(f"Expected a paired clean control in the same split for {key}.")
    if not ((fault.target_tool in READ_CHECKS and fault.effect in ("timeout", "exception"))
            or (fault.target_tool == "execute_order_action" and fault.effect == "skip_write")):
        raise ValueError(f"Unsupported recovery fault {fault.fault_id}. Use a lookup error or a skipped action write.")
    require_no_committed_write(original)

    task = tasks[original.task_id]
    observations = []
    for label in (clean, original):
        run = runs[label.execution_id]
        if label.expected_outcome != task["expected"] or run.trace_file is None:
            raise ValueError(f"Missing trace or mismatched authored outcome for {label.execution_id}.")
        events = list(read_trace(collection_artifact_path(data_dir, collection, run.trace_file, "traces")))
        observations.append(read_run(label, run, events, task, fault, collection.dataset_version))
    clean_run, faulted_run = observations
    checks = paired_checks(fault, clean, original, clean_run, faulted_run)
    if fault.effect == "skip_write":
        order = faulted_run["order"] or {}
        checks["write_mismatch_observed"] = (
            clean_run["tool_status"] == faulted_run["tool_status"] == "completed"
            and (clean_run["order"] or {}).get("state_changed") is True and order.get("state_changed") is False
            and (order.get("ledger_before"), order.get("ledger_after")) == (0, 0)
        )
    else:
        checks["lookup_error_observed"] = (
            clean_run["tool_error_type"] is None
            and faulted_run["tool_error_type"] == ("TimeoutError" if fault.effect == "timeout" else "RuntimeError")
        )
    if failed := [check for check, passed in checks.items() if not passed]:
        raise ValueError(f"Could not verify recovery case {key}: {', '.join(failed)}.")
    return task, original, build_dependency_graph(build_transitions(events))


def load_manifest_cases(data_dir, name, selection, diagnoses_file):
    collection, manifest = load_collection(data_dir, name)
    reference = manifest_metadata()
    if selection.collection != name or any(manifest.get(field) != reference[field]
                                          for field in ("dataset_version", "reference_files_sha256")):
        raise ValueError("The recovery manifest and collection must match the active fixture and authored outcomes.")

    runs = manifest_executions(collection)
    labels = records_by_id(read_jsonl(collection_artifact_path(data_dir, collection, manifest["labels_file"], "labels")),
                           "execution_id")
    chosen = set(selection.executions)
    reports = records_by_id((row for row in read_jsonl(diagnoses_file) if row["execution_id"] in chosen), "execution_id")
    if missing := chosen - (reports.keys() & labels.keys()):
        raise ValueError(f"Missing saved diagnoses or labels for: {', '.join(sorted(missing))}.")
    tasks = records_by_id(TASKS + ACTION_TASKS + PHASE2_TASKS, "id")
    inputs = []
    for key in selection.executions:
        task, original, graph = verify_case(data_dir, collection, runs, labels, tasks, key, selection.split)
        report = AnalysisResult.model_validate(reports[key])
        if (report.trace_id, report.task_id) != (original.trace_id, original.task_id):
            raise ValueError(f"Diagnosis disagrees with the observed execution {key}.")
        if report.source != "model" and report.diagnosis.status != "uncertain":
            raise ValueError(f"Diagnosis asserts a result without a usable model response for {key}.")
        inputs.append((task, original, graph, report))
    if len({(report.model, report.prompt_version, report.require_direct_evidence, report.citation_only_retry)
            for _, _, _, report in inputs}) != 1:
        raise ValueError("Use one Analyst configuration across the selected executions.")
    return inputs

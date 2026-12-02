"""Load the analyst's observable inputs from Phase 9 packets and local traces."""

from dataset.paths import collection_artifact_path
from dataset.utils.file_utils import read_jsonl, records_by_id
from matrace.features.dataset import manifest_executions
from matrace.tracing.schema import ExecutionFinished, NodeInvocation
from matrace.transitions.builder import read_trace, transition_id

from .schema import CandidateRegion, ObservedContext, ObservedOutcome


def read_observed_context(path, region):
    events = list(read_trace(path))
    identity = (region.execution_id, region.trace_id, region.task_id)
    if any((event.execution_id, event.trace_id, event.task_id) != identity for event in events):
        raise ValueError(f"Trace and candidate region IDs disagree for {region.execution_id}.")
    recorded = sorted((event for event in events if isinstance(event, NodeInvocation)), key=lambda event: event.step)
    nodes = {transition_id(event.invocation_id): (event.agent, event.step) for event in recorded}
    if len(recorded) != region.full_transition_count or len(nodes) != len(recorded) or any(
        nodes.get(node.transition_id) != (node.agent, node.step) for node in region.nodes
    ):
        raise ValueError(f"Candidate transitions disagree with the trace for {region.execution_id}.")
    finishes = [event for event in events if isinstance(event, ExecutionFinished)]
    if len(finishes) != 1:
        raise ValueError(f"Expected one recorded execution finish for {region.execution_id}.")
    result = finishes[0]
    request = next((message["content"] for message in recorded[0].state_before.get("messages", [])
                    if message["role"] == "human"), None)
    return ObservedContext(
        customer_request=request,
        observed_outcome=ObservedOutcome(termination=result.termination, result=result.final_result, error=result.error),
    )


def load_analysis_inputs(path, collection, data_dir, split, execution_ids):
    regions = records_by_id(read_jsonl(path), "execution_id")
    runs = {key: run for key, run in manifest_executions(collection).items() if run.split == split and run.transition_count}
    if not runs or regions.keys() != runs.keys():
        raise ValueError(f"Expected one candidate packet per recorded {split} execution in {path}.")
    selected = set(execution_ids) if execution_ids else runs.keys()
    if missing := selected - runs.keys():
        raise ValueError(f"Unknown {split} execution IDs: {', '.join(sorted(missing))}.")
    inputs = []
    for key, raw in regions.items():
        if key not in selected:
            continue
        region = CandidateRegion.model_validate(raw)
        run = runs[key]
        if (region.trace_id, region.task_id, region.full_transition_count) != (
            run.trace_id, run.task_id, run.transition_count,
        ) or run.trace_file is None:
            raise ValueError(f"Candidate region and trace manifest disagree for {key}.")
        trace_path = collection_artifact_path(data_dir, collection, run.trace_file, "traces")
        inputs.append((region, read_observed_context(trace_path, region)))
    return inputs

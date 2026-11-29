"""Deterministic conversion from Phase 3 events to agent-level Transition Units."""

import json
from collections import defaultdict
from graphlib import CycleError, TopologicalSorter

from pydantic import TypeAdapter, ValidationError

from matrace.tracing.schema import (
    EntryRoute, ExecutionFinished, ExecutionStarted, HumanResume, ModelCall, NodeInvocation, ToolCall, TraceEvent,
)
from .schema import (
    Action, Feedback, FieldChange, ModelDecision, OrderDelta, Resume, StateDelta, ToolAction,
    ToolFeedback, TransitionUnit,
)


_EVENT_ADAPTER = TypeAdapter(TraceEvent)


def read_trace(path):
    with path.open(encoding="utf-8") as source:
        for number, line in enumerate(source, start=1):
            try:
                yield _EVENT_ADAPTER.validate_json(line)
            except ValidationError as exc:
                raise ValueError(f"line {number}: invalid trace event\n{exc}") from exc


def transition_id(invocation_id):
    return f"tu:{invocation_id}" if invocation_id is not None else None


def diff_fields(before, after):
    """Compare JSON field values, including changes between absent and null."""
    delta = {}
    for key in sorted(before.keys() | after.keys()):
        if key not in before:
            delta[key] = FieldChange(operation="added", after=after[key])
        elif key not in after:
            delta[key] = FieldChange(operation="removed", before=before[key])
        elif json.dumps(before[key], sort_keys=True) != json.dumps(after[key], sort_keys=True):
            delta[key] = FieldChange(operation="updated", before=before[key], after=after[key])
    return delta


def operation_fields(event):
    return {
        "event_id": event.event_id, "parent_event_id": event.parent_invocation_id,
        "started_at": event.started_at, "ended_at": event.ended_at, "latency_ms": event.duration_ms,
    }


def to_transition(node, events, dependencies):
    models = sorted((event for event in events if isinstance(event, ModelCall)),
                    key=lambda event: (event.started_at, event.event_id))
    tools = sorted((event for event in events if isinstance(event, ToolCall)),
                   key=lambda event: (event.started_at, event.event_id))
    replies = sorted((event for event in events if isinstance(event, HumanResume)),
                     key=lambda event: (event.received_at, event.event_id))
    database = node.database_changes
    order_delta = (OrderDelta(order_id=database.order_id, operation_id=database.operation_id,
                             fields=diff_fields(database.before, database.after)) if database else None)

    return TransitionUnit(
        trace_id=node.trace_id, execution_id=node.execution_id, task_id=node.task_id,
        transition_id=transition_id(node.invocation_id), invocation_id=node.invocation_id,
        step=node.step, agent=node.agent, observation=node.agent_input,
        belief=[ModelDecision(**operation_fields(event), structured_output=event.structured_output,
                              output_type=event.output_type, error=event.error)
                for event in models] or None,
        action=Action(route=node.route, tools=[
            ToolAction(**operation_fields(event), name=event.tool_name, arguments=event.tool_arguments)
            for event in tools
        ]),
        feedback=Feedback(agent_output=node.agent_output, interrupts=node.interrupts, error=node.error,
                          tools=[ToolFeedback(event_id=event.event_id, response=event.tool_response,
                                              error=event.error) for event in tools],
                          resumes=[Resume(event_id=event.event_id, reply=event.reply, received_at=event.received_at,
                                          interrupted_transition_id=transition_id(event.parent_invocation_id))
                                   for event in replies]),
        state_delta=StateDelta(fields=diff_fields(node.state_before, node.state_after), order=order_delta),
        reads=sorted(node.state_fields_consumed), writes=sorted(node.state_fields_produced),
        control_parent_id=transition_id(node.parent_invocation_id),
        state_producers={key: transition_id(parent) for key, parent in sorted(node.state_producers.items())},
        parent_ids=[transition_id(parent) for parent in sorted(dependencies)],
        status=node.status, started_at=node.started_at, ended_at=node.ended_at,
        latency_ms=node.duration_ms, retry_count=node.retry_count,
    )


def build_transitions(events):
    """Build one unit per invocation in a completed trace file, including failed attempts."""
    by_id = {}
    identity = None
    for event in events:
        key = (event.trace_id, event.execution_id, event.task_id)
        if identity is None:
            identity = key
        if key != identity:
            raise ValueError("Expected events from a single trace, execution, and task")
        if event.event_id in by_id:
            raise ValueError(f"Duplicate event ID {event.event_id}")
        by_id[event.event_id] = event

    starts = [event for event in by_id.values() if isinstance(event, ExecutionStarted)]
    ends = [event for event in by_id.values() if isinstance(event, ExecutionFinished)]
    if len(starts) != 1 or len(ends) != 1:
        raise ValueError("Trace must contain exactly one execution start and finish record")

    nodes = {event.event_id: event for event in by_id.values() if isinstance(event, NodeInvocation)}
    if not nodes:
        raise ValueError("Trace contains no recorded node invocations")
    if ends[0].last_invocation_id not in nodes:
        raise ValueError("Trace finish references an unknown invocation")

    entries = [event for event in by_id.values() if isinstance(event, EntryRoute)]
    if len(entries) != 1 or entries[0].source != "__start__" or not any(
        node.agent == entries[0].destination and node.parent_invocation_id is None for node in nodes.values()
    ):
        raise ValueError("Trace entry route does not match a root invocation")

    links = {}
    for node in nodes.values():
        if node.invocation_id != node.event_id or node.route.source != node.agent:
            raise ValueError(f"Node event {node.event_id} has mismatched invocation ID or routing source")
        if set(node.state_producers) != set(node.state_fields_consumed):
            raise ValueError(f"Invocation {node.invocation_id} has mismatched reads and producer fields")
        links[node.invocation_id] = (set(node.state_producers.values()) | {node.parent_invocation_id}) - {None}

    children = defaultdict(list)
    for event in by_id.values():
        if not isinstance(event, (ModelCall, ToolCall, HumanResume)):
            continue
        owner = nodes.get(event.invocation_id)
        if owner is None or (event.agent, event.step) != (owner.agent, owner.step):
            raise ValueError(f"Child event {event.event_id} has an unknown or mismatched owning invocation")
        children[owner.invocation_id].append(event)

        parent_id = event.parent_invocation_id
        if isinstance(event, HumanResume):
            if parent_id is not None:
                paused = nodes.get(parent_id)
                if paused is None or paused.status != "interrupted":
                    raise ValueError(f"Resume {event.event_id} references an invalid interrupted invocation")
                links[owner.invocation_id].add(parent_id)
        else:
            parent = by_id.get(parent_id)
            if parent_id != owner.invocation_id and (
                not isinstance(parent, (ToolCall, ModelCall)) or parent.invocation_id != owner.invocation_id
            ):
                raise ValueError(f"Operation {event.event_id} has an invalid parent event")
            links[event.event_id] = {parent_id}

    for node_id in nodes:
        unknown = links[node_id] - nodes.keys()
        if unknown:
            raise ValueError(f"Invocation {node_id} has unknown invocation dependencies: {sorted(unknown)}")
    try:
        TopologicalSorter(links).prepare()
    except CycleError as exc:
        raise ValueError(f"Trace contains cyclic parent or producer links: {exc.args[1]}") from exc

    ordered_nodes = sorted(nodes.values(), key=lambda node: (node.step, node.started_at, node.invocation_id))
    return [to_transition(node, children[node.invocation_id], links[node.invocation_id]) for node in ordered_nodes]

"""Validated Transition Units derived from observable execution evidence."""

from typing import Literal

from pydantic import AwareDatetime, JsonValue, NonNegativeInt, PositiveInt

from matrace.tracing.schema import Identifier, Interrupt, JsonObject, Latency, Record, RoutingDecision


class FieldChange(Record):
    operation: Literal["added", "removed", "updated"]
    before: JsonValue = None
    after: JsonValue = None


class OrderDelta(Record):
    order_id: Identifier
    operation_id: Identifier
    fields: dict[str, FieldChange]


class StateDelta(Record):
    fields: dict[str, FieldChange]
    order: OrderDelta | None = None


class ObservedOperation(Record):
    event_id: Identifier
    parent_event_id: Identifier
    started_at: AwareDatetime
    ended_at: AwareDatetime
    latency_ms: Latency


class ModelDecision(ObservedOperation):
    structured_output: JsonObject | None
    output_type: str | None
    error: JsonObject | None


class ToolAction(ObservedOperation):
    name: Identifier
    arguments: JsonObject


class ToolFeedback(Record):
    event_id: Identifier
    response: JsonValue
    error: JsonObject | None


class Resume(Record):
    event_id: Identifier
    interrupted_transition_id: Identifier | None
    received_at: AwareDatetime
    reply: JsonValue


class Action(Record):
    route: RoutingDecision
    tools: list[ToolAction]


class Feedback(Record):
    agent_output: JsonObject
    tools: list[ToolFeedback]
    interrupts: list[Interrupt]
    resumes: list[Resume]
    error: JsonObject | None


class TransitionUnit(Record):
    schema_version: Literal[1] = 1
    trace_id: Identifier
    execution_id: Identifier
    task_id: Identifier
    transition_id: Identifier
    invocation_id: Identifier
    step: PositiveInt
    agent: Identifier
    observation: JsonObject
    belief: list[ModelDecision] | None
    action: Action
    feedback: Feedback
    state_delta: StateDelta
    reads: list[Identifier]
    writes: list[Identifier]
    control_parent_id: Identifier | None
    state_producers: dict[str, Identifier | None]
    parent_ids: list[Identifier]
    status: Literal["completed", "interrupted", "failed"]
    started_at: AwareDatetime
    ended_at: AwareDatetime
    latency_ms: Latency
    retry_count: NonNegativeInt

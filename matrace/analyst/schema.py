"""Observable candidate packets and structured analyst reports."""

from typing import Annotated, Literal

from pydantic import Field, FiniteFloat, NonNegativeInt, PositiveInt, StringConstraints, model_validator

from matrace.tracing.schema import Identifier, Interrupt, JsonObject, Record, RoutingDecision
from matrace.transitions.schema import FieldChange, ModelDecision, OrderDelta, Resume, ToolAction, ToolFeedback


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ObservedTool(ToolAction, ToolFeedback):
    """One paired tool action and result from a Phase 9 packet."""


class CandidateTransition(Record):
    transition_id: Identifier
    agent: Identifier
    step: PositiveInt
    status: Literal["completed", "interrupted", "failed"]
    anomaly_score: FiniteFloat
    anomaly_flag: bool
    roles: list[Literal["seed", "predecessor", "successor"]]
    route: RoutingDecision
    model_decisions: list[ModelDecision]
    agent_result: JsonObject | None
    error: JsonObject | None
    interrupts: list[Interrupt]
    resumes: list[Resume]
    tools: list[ObservedTool]
    state_inputs: JsonObject
    state_changes: dict[str, FieldChange]
    order_change: OrderDelta | None


class DataDependency(Record):
    source: Identifier
    target: Identifier
    type: Literal["data"]
    field: Identifier
    state_version: Identifier


class ControlDependency(Record):
    source: Identifier
    target: Identifier
    type: Literal["control"]
    route: RoutingDecision


class CandidateRegion(Record):
    schema_version: Literal[1]
    execution_id: Identifier
    trace_id: Identifier
    task_id: Identifier
    full_transition_count: PositiveInt
    seed_strategy: Literal["threshold", "top_k_fallback", "abstain"]
    seed_transition_ids: list[Identifier]
    nodes: list[CandidateTransition]
    edges: list[Annotated[DataDependency | ControlDependency, Field(discriminator="type")]]

    @model_validator(mode="after")
    def validate_region(self):
        nodes = {node.transition_id: node for node in self.nodes}
        seeds = set(self.seed_transition_ids)
        flagged = {node.transition_id for node in self.nodes if node.anomaly_flag}
        if len(nodes) != len(self.nodes) or len(nodes) > self.full_transition_count:
            raise ValueError("Invalid number of distinct candidate transitions.")
        if (len(seeds) != len(self.seed_transition_ids) or not seeds <= nodes.keys()
                or seeds != {node.transition_id for node in self.nodes if "seed" in node.roles}):
            raise ValueError("Candidate seed IDs disagree with the nodes.")
        if self.seed_strategy == "threshold" and (not seeds or seeds != flagged):
            raise ValueError("Threshold seeds must match the flagged nodes.")
        if self.seed_strategy == "top_k_fallback" and (not seeds or flagged):
            raise ValueError("Fallback requires seeds and no flagged nodes.")
        if self.seed_strategy == "abstain" and (nodes or seeds):
            raise ValueError("Abstention requires an empty candidate region.")
        for edge in self.edges:
            source, target = nodes.get(edge.source), nodes.get(edge.target)
            if source is None or target is None or edge.source == edge.target:
                raise ValueError("Dependency endpoints must be distinct candidate transitions.")
            if isinstance(edge, DataDependency) and edge.state_version != edge.source:
                raise ValueError("A data dependency must reference its observed producer.")
            if isinstance(edge, ControlDependency) and (
                edge.route != source.route or (edge.route.source, edge.route.destination) != (source.agent, target.agent)
            ):
                raise ValueError("A control dependency must match the observed route.")
        return self


class ObservedOutcome(Record):
    termination: Literal["completed", "awaiting_input", "failed", "aborted"]
    result: JsonObject | None
    error: JsonObject | None


class ObservedContext(Record):
    customer_request: str | list[str] | None
    observed_outcome: ObservedOutcome


class EvidenceReference(Record):
    transition_id: Identifier
    path: Annotated[str, Field(pattern=r"^(/([^~/]|~[01])*)+$")]
    observation: Text


class Hypothesis(Record):
    transition_id: Identifier
    explanation: Text
    evidence: list[EvidenceReference] = Field(min_length=1)


class TransitionAssessment(Record):
    transition_id: Identifier
    role: Literal[
        "introduced_failure", "consumed_incorrect_information", "propagated_failure", "executed_correctly", "visible_symptom",
    ]
    explanation: Text
    evidence: list[EvidenceReference] = Field(min_length=1)


class RecoveryGuidance(Record):
    agent: Identifier
    transition_id: Identifier
    instruction: Text


class Diagnosis(Record):
    status: Literal["diagnosed", "uncertain", "no_failure_observed"]
    responsible_agent: Identifier | None
    failure_transition_id: Identifier | None
    failure_category: Literal[
        "tool_execution_failure", "incorrect_data_retrieval", "incorrect_policy_retrieval", "incorrect_decision",
        "incorrect_action_execution", "other",
    ] | None
    root_cause: Text | None
    summary: Text
    affected_transitions: list[Identifier]
    evidence: list[EvidenceReference]
    alternative_hypotheses: list[Hypothesis] = Field(max_length=3)
    transition_assessments: list[TransitionAssessment]
    confidence: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
    recovery_possible: bool | None
    guidance: list[RecoveryGuidance]

    @model_validator(mode="after")
    def validate_diagnosis(self):
        primary = (self.responsible_agent, self.failure_transition_id, self.failure_category, self.root_cause)
        if self.status == "diagnosed":
            if any(field is None for field in primary):
                raise ValueError("A diagnosis requires a primary transition, its agent, category, and root cause.")
            if not any(ref.transition_id == self.failure_transition_id for ref in self.evidence):
                raise ValueError("A diagnosis must cite evidence from the primary transition.")
        elif any(field is not None for field in primary) or self.affected_transitions or self.recovery_possible is not None:
            raise ValueError("An unresolved or clear execution cannot assert a primary cause, effects, or recoverability.")
        if len(set(self.affected_transitions)) != len(self.affected_transitions):
            raise ValueError("Affected transition IDs must be distinct.")
        if bool(self.guidance) != (self.recovery_possible is True):
            raise ValueError("Agent guidance is required exactly when recovery is considered possible.")
        if self.status == "no_failure_observed" and (
            self.alternative_hypotheses or any(item.role != "executed_correctly" for item in self.transition_assessments)
        ):
            raise ValueError("A clear execution cannot assign fault-related roles or suspects.")
        return self


class AnalysisResult(Record):
    schema_version: Literal[1] = 1
    execution_id: Identifier
    trace_id: Identifier
    task_id: Identifier
    model: Identifier
    prompt_version: Literal[1] = 1
    seed_strategy: Literal["threshold", "top_k_fallback", "abstain"]
    source: Literal["model", "empty_region", "invalid_model_output"]
    attempts: NonNegativeInt
    diagnosis: Diagnosis

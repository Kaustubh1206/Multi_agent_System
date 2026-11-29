"""Apply one configured fault at a tool boundary during a synthetic run."""

import json
from copy import deepcopy
from threading import Lock
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictStr, model_validator


TOOL_AGENTS = {
    "identify_customer": {"identity"},
    "get_order": {"order"},
    "get_policy": {"order", "policy"},
    "check_order_eligibility": {"order"},
    "execute_order_action": {"order"},
}
TOOL_ERRORS = {"timeout", "exception"}
RETRIEVAL_AND_DECISION_TOOLS = {
    "F2": {"identify_customer", "get_order"},
    "F3": {"get_policy"},
    "F4": {"check_order_eligibility"},
    "F5": {"execute_order_action"},
}
PathIndex = Annotated[int, Field(strict=True, ge=0)]


class FieldReplacement(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    path: tuple[StrictStr | PathIndex, ...] = Field(min_length=1)
    value: JsonValue


class FaultConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fault_id: str = Field(min_length=1)
    target_agent: Literal["identity", "order", "policy"]
    target_tool: str
    target_occurrence: int = Field(default=1, ge=1, strict=True)
    category: Literal["F1", "F2", "F3", "F4", "F5"]
    effect: Literal["timeout", "exception", "empty_response", "missing_result", "replace_result", "skip_write"]
    replacements: tuple[FieldReplacement, ...] = ()
    persistence: Literal["transient", "persistent"] = "transient"
    duration_calls: int | None = Field(default=None, ge=2, strict=True)

    @model_validator(mode="after")
    def validate_target_and_effect(self):
        if self.target_agent not in TOOL_AGENTS.get(self.target_tool, ()):
            raise ValueError("The target agent does not invoke the target tool.")
        if self.category == "F1":
            allowed = self.effect in TOOL_ERRORS | {"empty_response", "missing_result"}
        else:
            action_failure = self.category == "F5" and self.effect in TOOL_ERRORS | {"skip_write"}
            allowed = self.target_tool in RETRIEVAL_AND_DECISION_TOOLS[self.category] and (
                self.effect == "replace_result" or action_failure
            )
        if not allowed:
            raise ValueError("The tool and effect must match the fault category.")
        if (self.effect == "replace_result") != bool(self.replacements):
            raise ValueError("Field replacements are required only for replace_result.")
        paths = sorted((replacement.path for replacement in self.replacements), key=len)
        if any(longer[:len(shorter)] == shorter
               for index, shorter in enumerate(paths) for longer in paths[index + 1:]):
            raise ValueError("Field replacement paths must be distinct and cannot overlap.")
        if self.persistence == "transient" and self.duration_calls is not None:
            raise ValueError("A transient fault lasts one call. Set duration_calls only for persistent faults.")
        return self


class AppliedFault(BaseModel):
    occurrence: int
    invocation_id: str
    tool_event_id: str


def replace_fields(result, replacements):
    """Apply one atomic edit to a detached result. Missing paths leave the result intact."""
    edited = deepcopy(result)
    try:
        for replacement in replacements:
            cursor = edited
            for segment in replacement.path[:-1]:
                cursor = cursor[segment]
            key = replacement.path[-1]
            if isinstance(cursor, dict) and key not in cursor:
                return result
            cursor[key] = deepcopy(replacement.value)
    except (KeyError, IndexError, TypeError):
        return result
    if json.dumps(edited, sort_keys=True) == json.dumps(result, sort_keys=True):
        return result
    return edited


class FaultInjector:
    """A fresh instance per execution. Counters survive checkpoints and human replies."""

    def __init__(self, config: FaultConfig):
        self.config = config.model_copy(deep=True)
        self.target_calls_seen = 0
        self.applied: list[AppliedFault] = []
        self._lock = Lock()

    def __call__(self, agent, tool, invocation_id, event_id, invoke, without_writes):
        config = self.config
        if (agent, tool) != (config.target_agent, config.target_tool):
            return invoke()

        with self._lock:
            self.target_calls_seen += 1
            occurrence = self.target_calls_seen
        offset = occurrence - config.target_occurrence
        duration = 1 if config.persistence == "transient" else config.duration_calls
        if offset < 0 or duration is not None and offset >= duration:
            return invoke()

        location = AppliedFault(occurrence=occurrence, invocation_id=invocation_id, tool_event_id=event_id)
        if config.effect in TOOL_ERRORS:
            self._record(location)
            if config.effect == "timeout":
                raise TimeoutError("Retail operation timed out.")
            raise RuntimeError("Retail operation failed.")
        if config.effect in {"empty_response", "missing_result"}:
            self._record(location)
            return {} if config.effect == "empty_response" else None
        if config.effect == "skip_write":
            result = without_writes()
            if result["status"] == "completed" and not result.get("replayed"):
                self._record(location)
            return result

        result = invoke()
        edited = replace_fields(result, config.replacements)
        if edited is not result:
            self._record(location)
        return edited

    def _record(self, location):
        with self._lock:
            self.applied.append(location)

"""Incremental, local JSONL capture of observable graph execution."""

import json
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from time import perf_counter
from uuid import uuid4

from langchain_core.messages import BaseMessage
from langgraph.errors import GraphInterrupt
from pydantic import BaseModel


SCHEMA_VERSION = 1
HISTORY_FIELDS = {"agent_history", "supervisor_history", "tool_history", "execution_history"}
_current_node = ContextVar("matrace_invocation", default=None)
_current_operation = ContextVar("matrace_operation", default=None)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def observable(value):
    if isinstance(value, BaseMessage):
        content = value.content
        if isinstance(content, list):
            content = [part if isinstance(part, str) else part["text"] for part in content
                       if isinstance(part, str) or (isinstance(part, dict) and part.get("type") == "text" and "text" in part)]
        return {"role": value.type, "content": content}
    if isinstance(value, BaseModel):
        return observable(value.model_dump())
    if isinstance(value, dict):
        return {str(key): observable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [observable(item) for item in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return {"type": type(value).__name__}


def state_view(state):
    values = {key: observable(value) for key, value in state.items()
              if key not in HISTORY_FIELDS and key != "runtime_database"}
    if "runtime_database" in state:
        database = state["runtime_database"]
        values["runtime_database"] = {
            "fixture": database.get("dataset_version", database.get("policy_version", "simple-retail-v1")),
            "transaction_count": len(database.get("transactions", {})),
        }
    return values


class ObservedState(dict):
    """Track top-level lookups made by a node, including missing values."""

    def __init__(self, values):
        super().__init__(values)
        self.reads = set()

    def __getitem__(self, key):
        self.reads.add(key)
        return super().__getitem__(key)

    def __contains__(self, key):
        self.reads.add(key)
        return super().__contains__(key)

    def get(self, key, default=None):
        self.reads.add(key)
        return super().get(key, default)


class TraceRecorder:
    """One recorder per conversation, shared across its graph resumes."""

    def __init__(self, path, *, task_id=None, tool_interceptor=None):
        self.path = path
        self._tool_interceptor = tool_interceptor
        self.execution_id = str(uuid4())
        self.trace_id = str(uuid4())
        self.task_id = task_id or f"manual-{self.execution_id}"
        self.step = 0
        self.previous_invocation = None
        self.interrupted_invocation = None
        self.producers = {}
        self.finished = False

    @property
    def metadata(self):
        return {"trace_id": self.trace_id, "execution_id": self.execution_id, "task_id": self.task_id}

    def __enter__(self):
        self.stream = self.path.open("x", encoding="utf-8")
        self.started = perf_counter()
        self.emit("execution_started", started_at=utc_now())
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            if not self.finished:
                self.finish(None, "failed" if exc_type else "aborted",
                            error={"type": exc_type.__name__} if exc_type else None)
        finally:
            self.stream.close()

    def emit(self, event_type, *, event_id=None, **fields):
        record = {"schema_version": SCHEMA_VERSION, **self.metadata, "event_type": event_type,
                  "event_id": event_id or str(uuid4()), **fields}
        self.stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
        self.stream.flush()

    def finish(self, result, termination, *, error=None):
        self.emit("execution_finished", ended_at=utc_now(), termination=termination,
                  duration_ms=round((perf_counter() - self.started) * 1000, 3),
                  final_result=observable(result), error=error, last_invocation_id=self.previous_invocation)
        self.finished = True

    @contextmanager
    def node(self, agent, state, retry_count):
        self.step += 1
        if self.step == 1:
            self.emit("route", step=0, source="__start__", destination=agent)
        invocation = Invocation(self, agent, state, retry_count)
        token = _current_node.set(invocation)
        try:
            yield invocation
        except GraphInterrupt as exc:
            invocation.record(None, "interrupted", None,
                              interrupts=[{"id": pause.id, "value": observable(pause.value)}
                                          for pause in exc.args[0]])
            self.interrupted_invocation = invocation.id
            raise
        except Exception as exc:
            invocation.record(None, "failed", None, error={"type": type(exc).__name__})
            raise
        finally:
            self.previous_invocation = invocation.id
            _current_node.reset(token)


class Invocation:
    def __init__(self, recorder, agent, state, retry_count):
        self.recorder = recorder
        self.id = str(uuid4())
        self.agent = agent
        self.retry_count = retry_count
        self.step = recorder.step
        self.started_at = utc_now()
        self.start = perf_counter()
        self.before = state_view(state)
        self.inputs = ObservedState(state)

    def record(self, update, status, destination, *, error=None, interrupts=None, database_changes=None):
        writes = update or {}
        output = state_view(writes)
        after = {**self.before, **output}
        if "messages" in output:
            after["messages"] = [*self.before.get("messages", []), *output["messages"]]
        changes = [{"field": key, "before": self.before.get(key), "after": value,
                    "producer_invocation_id": self.id}
                   for key, value in after.items() if key not in self.before or self.before[key] != value]
        reads = sorted(self.inputs.reads)
        self.recorder.emit(
            "node_invocation", event_id=self.id, agent=self.agent, invocation_id=self.id, step=self.step,
            parent_invocation_id=self.recorder.previous_invocation, retry_count=self.retry_count,
            status=status, started_at=self.started_at, ended_at=utc_now(),
            duration_ms=round((perf_counter() - self.start) * 1000, 3),
            agent_input={key: self.before[key] for key in reads if key in self.before},
            agent_output=output, state_before=self.before, state_after=after, state_changes=changes,
            state_fields_consumed=reads, state_fields_produced=sorted(writes),
            state_producers={key: self.recorder.producers.get(key) for key in reads},
            route={"source": self.agent, "destination": destination},
            interrupts=interrupts or [], error=error, database_changes=database_changes,
        )
        self.recorder.producers.update({change["field"]: self.id for change in changes})


@contextmanager
def observe_operation(event_type, *, event_id=None, **inputs):
    invocation = _current_node.get()
    details = {}
    if invocation is None:
        yield details
        return
    operation_id = event_id or str(uuid4())
    parent_id = _current_operation.get() or invocation.id
    token = _current_operation.set(operation_id)
    started_at, start = utc_now(), perf_counter()
    error = None
    try:
        yield details
    except Exception as exc:
        error = {"type": type(exc).__name__}
        if event_type == "tool_call":
            error["message"] = str(exc)
        raise
    finally:
        _current_operation.reset(token)
        invocation.recorder.emit(
            event_type, event_id=operation_id, **observable(inputs), **observable(details),
            agent=invocation.agent, invocation_id=invocation.id, parent_invocation_id=parent_id,
            step=invocation.step, started_at=started_at, ended_at=utc_now(),
            duration_ms=round((perf_counter() - start) * 1000, 3), error=error,
        )


def observe_resume(reply):
    invocation = _current_node.get()
    if invocation is not None:
        recorder = invocation.recorder
        recorder.emit("human_resume", agent=invocation.agent, invocation_id=invocation.id,
                      parent_invocation_id=recorder.interrupted_invocation, step=invocation.step,
                      reply=observable(reply), received_at=utc_now())
        recorder.interrupted_invocation = None


def observe_tool(name, arguments, invoke, *, event_id=None, without_writes=None):
    """Record the tool outcome seen by its caller, including nested calls."""
    with observe_operation("tool_call", event_id=event_id, tool_name=name, tool_arguments=arguments) as observation:
        node = _current_node.get()
        intercept = node.recorder._tool_interceptor if node else None
        result = (intercept(node.agent, name, node.id, _current_operation.get(), invoke, without_writes)
                  if intercept else invoke())
        observation["tool_response"] = result
        return result


def observe_nested_tool(tool, arguments, config):
    """Capture direct tool-to-tool calls without changing the evaluation tool history."""
    return observe_tool(tool.name, arguments, lambda: tool.func(**arguments, config=config))

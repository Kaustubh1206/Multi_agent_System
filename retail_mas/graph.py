from contextlib import nullcontext
from datetime import datetime, timezone
from time import perf_counter
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from matrace.tracing.collector import TraceRecorder

from .agents.common import customer_id, finish
from .agents.identity import identity_node
from .agents.order import order_node
from .agents.policy import policy_node
from .agents.supervisor import supervisor_node
from .objects import AgentResult
from .state import RetailInput, RetailOutput, RetailState
from .tools.lookup import load_database, owned_order


def route_supervisor(state: RetailState) -> str:
    result = state.get("agent_result")
    if result and result["agent"] == "supervisor":
        return END  # Unsupported request or a model failure.
    if state.get("clarification_question"):
        return "supervisor"  # Checkpoint first, then pause for the human.
    pending = state.get("pending_agent")
    if pending == "order" and not customer_id(state):
        return "identity"
    if pending:
        return pending
    if state["next_agent"] == "order" and not customer_id(state):
        return "identity"
    return state["next_agent"]


def route_specialist(state: RetailState) -> str:
    result = state["agent_result"]
    if result["status"] == "needs_information":
        return "supervisor"  # The supervisor owns all human interruptions.
    if (result["agent"] == "identity" and result["status"] == "completed"
            and state["next_agent"] == "order"):
        return "order"  # Continue the original order request after identification.
    return END


def observed_order_change(state, update):
    if "runtime_database" not in update or "runtime_database" not in state:
        return None
    references = update["agent_result"]["references"]
    customer_id, order_id = references["customer_id"], references["order_id"]
    before = owned_order(state["runtime_database"], customer_id, order_id)
    after = owned_order(update["runtime_database"], customer_id, order_id)
    return {"order_id": order_id, "operation_id": references["operation_id"],
            "before": before, "after": after}


def observed_node(name, node, route):
    """Initialize checkpoint-local runtime state and record each completed node step."""
    fields = ("intent", "order_topic", "order_id", "next_agent", "pending_agent",
              "clarification_question", "agent_result", "pending_action", "identity_state", "policy_state")

    def invoke(state: RetailState, runtime: Runtime):
        start = perf_counter()
        started_at = datetime.now(timezone.utc).isoformat()
        trace = runtime.context if isinstance(runtime.context, TraceRecorder) else None
        attempt = runtime.execution_info.node_attempt if runtime.execution_info else 1
        with trace.node(name, state, attempt - 1) if trace else nullcontext() as invocation:
            initialization = {}
            if "execution_id" not in state:
                initialization["execution_id"] = trace.execution_id if trace else str(uuid4())
            if "runtime_database" not in state:
                try:
                    initialization["runtime_database"] = load_database()
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    update = finish(AgentResult(
                        agent=name, status="failed", reason_code="fixture_error",
                        customer_message="The synthetic retail data could not be loaded.",
                        error=type(exc).__name__,
                    ))
                else:
                    if invocation:
                        invocation.inputs.update(initialization)
                    update = node(invocation.inputs if invocation else {**state, **initialization})
            else:
                update = node(invocation.inputs if invocation else state)

            changes = {**initialization, **update}
            after = {**state, **changes}
            destination = route(after)
            if invocation:
                result = update.get("agent_result") or {}
                failed = result.get("status") == "failed"
                error = {"type": result.get("error"), "reason_code": result["reason_code"]} if failed else None
                invocation.record(changes, "failed" if failed else "completed", destination,
                                  error=error, database_changes=observed_order_change(state, update))
            execution_id = after["execution_id"]
            sequence = len(state.get("execution_history", [])) + 1
            before_values = {key: state.get(key) for key in fields}
            after_values = {key: after.get(key) for key in fields}
            execution = {
                "execution_id": execution_id, "invocation_id": invocation.id if invocation else f"{execution_id}:{sequence}",
                "sequence": sequence, "node": name, "route": destination,
                "started_at": started_at, "duration_ms": round((perf_counter() - start) * 1000, 3),
                "before": before_values, "after": after_values,
                "state_changes": [key for key in fields if before_values[key] != after_values[key]],
                "tool_events": update.get("tool_history", []),
            }
            return {**changes, "execution_history": [execution]}

    return invoke


def build_graph(checkpointer=None):
    builder = StateGraph(RetailState, input_schema=RetailInput, output_schema=RetailOutput)
    builder.add_node("supervisor", observed_node("supervisor", supervisor_node, route_supervisor))
    for name, node in (("identity", identity_node), ("order", order_node), ("policy", policy_node)):
        builder.add_node(name, observed_node(name, node, route_specialist))
    builder.add_edge(START, "supervisor")
    builder.add_conditional_edges("supervisor", route_supervisor,
                                 {name: name for name in ("supervisor", "identity", "order", "policy", END)})
    for name in ("identity", "order", "policy"):
        builder.add_conditional_edges(name, route_specialist,
                                     {target: target for target in ("supervisor", "order", END)})
    return builder.compile(checkpointer=checkpointer)


# The development server supplies checkpointing. Direct callers supply their own.
graph = build_graph()

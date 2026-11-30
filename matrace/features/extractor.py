"""Extract one fixed, interpretable feature vector per Transition Unit."""

import networkx as nx

from .consistency import FEATURE_NAMES as CONSISTENCY_NAMES, RECEIPT_FIELDS, STATUSES, as_object, consistency_features


AGENTS = ("supervisor", "identity", "order", "policy")
NODE_STATUSES = ("completed", "interrupted", "failed")
TOOLS = tuple(STATUSES)
ACTIONS = tuple(RECEIPT_FIELDS)

FEATURE_GROUPS = {
    "execution": (
        "latency_ms", "tool_call_count", "model_call_count", "retry_count", "resume_count",
        "exception_present", "tool_error_count", "empty_tool_response_count", "missing_output_count",
        "action_attempt_count", "action_receipt_count",
    ),
    "state": ("state_read_count", "state_write_count", "state_modified_count", "order_modified_count"),
    "consistency": CONSISTENCY_NAMES,
    "categorical": (
        *(f"agent_{agent}" for agent in (*AGENTS, "other")),
        *(f"status_{status}" for status in NODE_STATUSES),
        *(f"tool_{tool}" for tool in (*TOOLS, "other")),
        *(f"action_{action}" for action in (*ACTIONS, "other")),
    ),
    "graph": (
        "in_degree", "out_degree", "incoming_data_edge_count", "incoming_control_edge_count",
        "ancestor_count", "descendant_count", "dependency_depth", "upstream_error_count",
        "upstream_consistency_violation_count",
    ),
}
FEATURE_COLUMNS = tuple(name for group in FEATURE_GROUPS.values() for name in group)


def is_empty(value):
    return value in ({}, [], "") or isinstance(value, str) and not value.strip()


def local_features(unit):
    feedback = {result.event_id: result for result in unit.feedback.tools}
    results = [feedback.get(tool.event_id) for tool in unit.action.tools]
    models = unit.belief or []
    tool_errors = sum(result is not None and result.error is not None for result in results)
    action_tools = [tool for tool in unit.action.tools if tool.name == "execute_order_action"]
    action_receipts = sum(result is not None and result.error is None
                          and as_object(result.response).get("status") == "completed"
                          for result in (feedback.get(tool.event_id) for tool in action_tools))
    known_actions = set()
    unknown_action = False
    for tool in action_tools:
        action = as_object(tool.arguments.get("proposal")).get("action")
        if action in ACTIONS:
            known_actions.add(action)
        else:
            unknown_action = True
    tools = {tool.name for tool in unit.action.tools}
    return {
        "latency_ms": unit.latency_ms,
        "tool_call_count": len(unit.action.tools),
        "model_call_count": len(models),
        "retry_count": unit.retry_count,
        "resume_count": len(unit.feedback.resumes),
        "exception_present": int(unit.feedback.error is not None or tool_errors > 0
                                 or any(model.error is not None for model in models)),
        "tool_error_count": tool_errors,
        "empty_tool_response_count": sum(result is not None and result.error is None and is_empty(result.response)
                                         for result in results),
        "missing_output_count": (
            sum(result is None or result.error is None and result.response is None for result in results)
            + sum(model.error is None and model.structured_output is None for model in models)
        ),
        "action_attempt_count": len(action_tools),
        "action_receipt_count": action_receipts,
        "state_read_count": len(set(unit.reads) - {"execution_id"}),
        "state_write_count": len(set(unit.writes) - {"execution_id"}),
        "state_modified_count": len(unit.state_delta.fields.keys() - {"execution_id"}),
        "order_modified_count": len(unit.state_delta.order.fields) if unit.state_delta.order else 0,
        **consistency_features(unit, feedback),
        **{f"agent_{agent}": int(unit.agent == agent) for agent in AGENTS},
        "agent_other": int(unit.agent not in AGENTS),
        **{f"status_{status}": int(unit.status == status) for status in NODE_STATUSES},
        **{f"tool_{tool}": int(tool in tools) for tool in TOOLS},
        "tool_other": int(bool(tools.difference(TOOLS))),
        **{f"action_{action}": int(action in known_actions) for action in ACTIONS},
        "action_other": int(unknown_action),
    }


def extract_execution_features(units, graph):
    """Return ordered vectors for an execution and its validated dependency graph."""
    local = {unit.transition_id: local_features(unit) for unit in units}
    depths = {}
    for node in nx.topological_sort(graph):
        depths[node] = max((depths[parent] + 1 for parent in graph.predecessors(node)), default=0)
    for node, features in local.items():
        ancestors = nx.ancestors(graph, node)
        incoming = [edge["type"] for _, _, edge in graph.in_edges(node, data=True)]
        structural = {
            "in_degree": len(graph.pred[node]),
            "out_degree": len(graph.succ[node]),
            "incoming_data_edge_count": incoming.count("data"),
            "incoming_control_edge_count": incoming.count("control"),
            "ancestor_count": len(ancestors),
            "descendant_count": len(nx.descendants(graph, node)),
            "dependency_depth": depths[node],
            "upstream_error_count": sum(bool(local[parent]["exception_present"] or local[parent]["status_failed"])
                                        for parent in ancestors),
            "upstream_consistency_violation_count": sum(any(local[parent][key] for key in CONSISTENCY_NAMES)
                                                        for parent in ancestors),
        }
        values = {**features, **structural}
        yield node, [values[column] for column in FEATURE_COLUMNS]

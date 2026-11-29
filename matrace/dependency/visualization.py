"""Export an execution graph as a Graphviz diagram."""

import json
from collections import defaultdict


EDGE_STYLES = {
    "temporal": ("#52525b", "dotted"),
    "control": ("#1d4ed8", "solid"),
    "data": ("#047857", "dashed"),
}


def to_dot(graph, *, selected=None):
    """Render invocation status and typed edges without embedding full state payloads."""
    title = json.dumps(f"{graph.graph['task_id']} · {graph.graph['execution_id']}", ensure_ascii=False)
    lines = [
        "digraph execution {",
        f"  graph [label={title}, labelloc=t, rankdir=LR, fontname=Helvetica, pad=0.25]",
        '  node [shape=box, style="rounded,filled", fontname=Helvetica, margin="0.14,0.09"]',
        "  edge [fontname=Helvetica, fontsize=10]",
    ]
    names = {}
    for index, (node, unit) in enumerate(graph.nodes(data=True)):
        name = names[node] = f"n{index}"
        status = unit["status"]
        color = {"completed": "#eff6ff", "interrupted": "#fef3c7", "failed": "#fee2e2"}[status]
        label = f"{unit['step']}. {unit['agent']}\n{status}"
        result = unit["feedback"]["agent_output"].get("agent_result")
        if isinstance(result, dict) and result.get("reason_code"):
            label += f"\n{result['reason_code']}"
        highlight = ', color="#7c3aed", penwidth=2.5' if node == selected else ""
        lines.append(f'  {name} [label={json.dumps(label, ensure_ascii=False)}, fillcolor="{color}"{highlight}]')

    edge_labels = defaultdict(list)
    for source, target, edge in graph.edges(data=True):
        fields = edge_labels[source, target, edge["type"]]
        if edge["type"] == "data":
            fields.append(edge["field"])
        elif edge.get("resume_event_ids"):
            fields.append("human resume")
    for (source, target, kind), fields in edge_labels.items():
        color, style = EDGE_STYLES[kind]
        label = "\n".join([kind, *fields])
        lines.append(
            f'  {names[source]} -> {names[target]} '
            f'[label={json.dumps(label, ensure_ascii=False)}, color="{color}", fontcolor="{color}", style={style}]'
        )
    return "\n".join([*lines, "}", ""])

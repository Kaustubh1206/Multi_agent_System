"""Inspect MA-TRACE Transition Units and dependency graphs in a local browser."""

import argparse
import json
import sys
from pathlib import Path

import networkx as nx
import streamlit as st

PROJECT_ROOT = str(Path(__file__).resolve().parents[1])
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from matrace.dependency import build_dependency_graph, build_dependency_graphs, candidate_subgraph
from matrace.dependency.visualization import EDGE_STYLES, to_dot
from matrace.transitions.schema import TransitionUnit


@st.cache_data(show_spinner=False)
def load_graphs(payload):
    records = [json.loads(line) for line in payload.decode("utf-8-sig").splitlines() if line.strip()]
    if not records or any(not isinstance(record, dict) for record in records):
        raise ValueError("Choose a nonempty Transition Unit or dependency graph JSONL file.")
    if "nodes" not in records[0]:
        return build_dependency_graphs(TransitionUnit.model_validate(record) for record in records)

    graphs = []
    for record in records:
        graph = nx.node_link_graph(record, edges="edges")
        observed = build_dependency_graph(
            TransitionUnit.model_validate(attrs) for _, attrs in graph.nodes(data=True)
        )
        if not nx.utils.graphs_equal(graph, observed):
            raise ValueError("A dependency graph disagrees with its recorded Transition Units.")
        graphs.append(observed)
    return graphs


def transition_label(unit):
    return f"{unit['step']:02d} · {unit['agent'].title()} · {unit['status']}"


def show_graph(graph, selected):
    scopes, filters = st.columns(2)
    scope = scopes.selectbox("Graph scope", ["Full execution", "Upstream", "Downstream"])
    kinds = filters.multiselect("Dependencies", list(EDGE_STYLES), default=list(EDGE_STYLES))
    if scope == "Full execution":
        visible = nx.subgraph_view(
            graph, filter_edge=lambda source, target, key: graph.edges[source, target, key]["type"] in kinds,
        )
    else:
        visible = candidate_subgraph(graph, selected, direction=scope.lower(), edge_types=kinds)
    diagram = to_dot(visible, selected=selected)
    st.graphviz_chart(diagram, width="stretch", alt="Recorded dependencies between Transition Units")
    st.download_button("Download visible graph (.dot)", diagram, file_name="execution.dot", mime="text/vnd.graphviz")


def show_units(graph, selected):
    st.table([
        {
            "Step": unit["step"],
            "Agent": unit["agent"].title(),
            "Status": unit["status"],
            "ms": round(unit["latency_ms"], 1),
            "Route to": unit["action"]["route"]["destination"],
            "Tools": ", ".join(tool["name"] for tool in unit["action"]["tools"]),
        }
        for _, unit in graph.nodes(data=True)
    ], hide_index=True, border="horizontal")

    unit = graph.nodes[selected]
    st.subheader(transition_label(unit))
    st.caption(f"{unit['transition_id']} · {unit['latency_ms']:.1f} ms · {unit['retry_count']} retries")
    with st.expander("Inputs, decisions, and routing"):
        st.json({"observation": unit["observation"], "decisions": unit["belief"],
                 "route": unit["action"]["route"], "resumes": unit["feedback"]["resumes"],
                 "interrupts": unit["feedback"]["interrupts"]}, expanded=1)
    with st.expander("Tool calls and results", expanded=bool(unit["action"]["tools"])):
        results = {result["event_id"]: result for result in unit["feedback"]["tools"]}
        calls = [
            {**tool, **results.get(tool["event_id"], {})}
            for tool in unit["action"]["tools"]
        ]
        if calls:
            st.json(calls, expanded=2)
        else:
            st.caption("No tool calls recorded.")
    with st.expander("State changes and producers"):
        st.json({"state_delta": unit["state_delta"], "state_producers": unit["state_producers"],
                 "reads": unit["reads"], "writes": unit["writes"]}, expanded=2)
    with st.expander("Agent output and errors"):
        st.json({"output": unit["feedback"]["agent_output"], "error": unit["feedback"]["error"]}, expanded=1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, nargs="?", help="Optional JSONL file to open at launch.")
    args = parser.parse_args()
    st.set_page_config(page_title="MA-TRACE Execution Viewer", layout="wide")
    st.title("MA-TRACE execution viewer")
    upload = st.sidebar.file_uploader("Transition Units or dependency graph", type="jsonl")

    if upload is None and args.input is None:
        st.info("Upload a Transition Unit or dependency graph JSONL file to inspect an execution.")
        return
    try:
        payload = upload.getvalue() if upload is not None else args.input.read_bytes()
        graphs = load_graphs(payload)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, nx.NetworkXException) as error:
        st.error(f"Could not open the execution data. {error}")
        return

    by_execution = {graph.graph["execution_id"]: graph for graph in graphs}
    executions, transitions = st.columns(2)
    execution = executions.selectbox(
        "Execution", list(by_execution),
        format_func=lambda key: f"{by_execution[key].graph['task_id']} · {key[:8]}",
    )
    graph = by_execution[execution]
    unit_ids = list(graph)
    selected = transitions.selectbox(
        "Transition", unit_ids, index=len(unit_ids) - 1, key=f"transition-{execution}",
        format_func=lambda key: transition_label(graph.nodes[key]),
    )
    deps, units = st.tabs(["Dependency graph", "Transition units"])
    with deps:
        show_graph(graph, selected)
    with units:
        show_units(graph, selected)


if __name__ == "__main__":
    main()

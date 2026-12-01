"""Build and query directed execution graphs using recorded invocation links."""

from collections import defaultdict

import networkx as nx
from pydantic import ValidationError

from matrace.transitions.schema import TransitionUnit


def read_transition_units(path):
    with path.open(encoding="utf-8") as source:
        for number, line in enumerate(source, start=1):
            try:
                yield TransitionUnit.model_validate_json(line)
            except ValidationError as error:
                raise ValueError(f"{path}:{number}: invalid Transition Unit\n{error}") from error


def build_dependency_graph(units):
    """Create a MultiDiGraph for one execution with edges from observed evidence."""
    ordered = sorted(units, key=lambda unit: (unit.step, unit.started_at, unit.transition_id))
    if not ordered:
        raise ValueError("Expected at least one Transition Unit")

    first = ordered[0]
    graph = nx.MultiDiGraph(
        schema_version=1, execution_id=first.execution_id, trace_id=first.trace_id, task_id=first.task_id,
    )
    by_id = {}
    invocations = set()
    for unit in ordered:
        if (unit.execution_id, unit.trace_id, unit.task_id) != (first.execution_id, first.trace_id, first.task_id):
            raise ValueError("Expected Transition Units from one execution, trace, and task")
        if unit.transition_id in by_id or unit.invocation_id in invocations:
            raise ValueError(f"Duplicate transition or invocation ID at {unit.transition_id}")
        if unit.ended_at < unit.started_at:
            raise ValueError(f"Transition {unit.transition_id} ends before it starts")
        if unit.action.route.source != unit.agent:
            raise ValueError(f"Transition {unit.transition_id} has a mismatched routing source")
        by_id[unit.transition_id] = unit
        invocations.add(unit.invocation_id)
        graph.add_node(unit.transition_id, **unit.model_dump(mode="json"))

    for unit in ordered:
        add_dependencies(graph, unit, by_id)

    if not nx.is_directed_acyclic_graph(graph):
        raise ValueError(f"Execution {first.execution_id} contains a dependency cycle")
    for source, target in graph.edges():
        if by_id[source].ended_at > by_id[target].started_at:
            raise ValueError(f"Dependency {source} → {target} runs before its source ends")
    return graph


def add_dependencies(graph, unit, units):
    target = unit.transition_id
    if set(unit.state_producers) != set(unit.reads):
        raise ValueError(f"Transition {target} has mismatched read and provenance fields")

    temporal = {}
    if unit.control_parent_id is not None:
        temporal[unit.control_parent_id] = []
    for resume in unit.feedback.resumes:
        if resume.interrupted_transition_id is not None:
            temporal.setdefault(resume.interrupted_transition_id, []).append(resume.event_id)

    parents = set(temporal) | (set(unit.state_producers.values()) - {None})
    if parents != set(unit.parent_ids):
        raise ValueError(f"Transition {target} has parent IDs that disagree with recorded dependencies")
    if unknown := parents - units.keys():
        raise ValueError(f"Transition {target} references unknown predecessors: {sorted(unknown)}")

    for source, event_ids in sorted(temporal.items()):
        evidence = []
        if source == unit.control_parent_id:
            evidence.append("invocation_parent")
            route = units[source].action.route
            if route.destination == unit.agent:
                graph.add_edge(source, target, key="control", type="control", route=route.model_dump(mode="json"))
        if event_ids:
            if units[source].status != "interrupted":
                raise ValueError(f"Transition {target} resumes a transition that did not interrupt")
            evidence.append("human_resume")
        graph.add_edge(source, target, key="temporal", type="temporal", evidence=evidence,
                       resume_event_ids=sorted(event_ids))

    for field, source in sorted(unit.state_producers.items()):
        if source is not None:
            if field not in units[source].writes:
                raise ValueError(f"Transition {source} did not write {field!r} consumed by {target}")
            graph.add_edge(source, target, key=f"data:{field}", type="data", field=field, state_version=source)


def build_dependency_graphs(units):
    """Group an entire JSONL collection by execution ID, including interleaved units."""
    by_execution = defaultdict(list)
    traces = {}
    for unit in units:
        if traces.setdefault(unit.trace_id, unit.execution_id) != unit.execution_id:
            raise ValueError(f"Trace {unit.trace_id} belongs to multiple executions")
        by_execution[unit.execution_id].append(unit)
    if not by_execution:
        raise ValueError("Expected at least one Transition Unit")
    return [build_dependency_graph(by_execution[execution_id]) for execution_id in sorted(by_execution)]


def observed_dependency_graph(record):
    """Rebuild a saved graph from its embedded Transition Units and check the links."""
    if not isinstance(record, dict) or record.get("directed") is not True or record.get("multigraph") is not True:
        raise ValueError("Expected a saved directed dependency multigraph.")
    graph = nx.node_link_graph(record, edges="edges")
    observed = build_dependency_graph(TransitionUnit.model_validate(attrs) for _, attrs in graph.nodes(data=True))
    if not nx.utils.graphs_equal(graph, observed):
        raise ValueError("A dependency graph disagrees with its recorded Transition Units.")
    return observed


def upstream_state_provenance(graph, transition_id, field):
    """Return producer transition IDs for a field, newest first along its observed lineage."""
    if transition_id not in graph:
        raise nx.NodeNotFound(f"Transition {transition_id} is absent from the graph")
    versions = []
    current = transition_id
    while True:
        producer = next((source for source, _, key in graph.in_edges(current, keys=True)
                         if key == f"data:{field}"), None)
        if producer is None:
            return versions
        versions.append(producer)
        current = producer


def candidate_subgraph(graph, transition_id, *, direction="upstream", edge_types=None, max_depth=None):
    """Extract the evidence around a transition by direction, edge type, and hop count."""
    if direction not in ("upstream", "downstream"):
        raise ValueError("direction must be upstream or downstream")
    if max_depth is not None and max_depth < 0:
        raise ValueError("max_depth must be nonnegative")
    eligible = graph
    if edge_types is not None:
        allowed = set(edge_types)
        eligible = nx.subgraph_view(
            graph, filter_edge=lambda source, target, key: graph.edges[source, target, key]["type"] in allowed,
        )
    traversal = eligible.reverse(copy=False) if direction == "upstream" else eligible
    selected = nx.single_source_shortest_path_length(traversal, transition_id, cutoff=max_depth)
    return eligible.subgraph(selected).copy()

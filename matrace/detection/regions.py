"""Select one-hop candidate regions using scores and recorded dependencies."""

import csv
from collections import defaultdict

import networkx as nx
from pydantic import FiniteFloat

from dataset.paths import collection_artifact_path
from dataset.utils.file_utils import read_jsonl
from matrace.dependency.builder import observed_dependency_graph
from matrace.features.consistency import action_state_mismatch, as_object
from matrace.features.dataset import ROW_METADATA, manifest_executions
from matrace.features.extractor import AGENTS
from matrace.tracing.schema import Identifier, Record
from matrace.transitions.schema import TransitionUnit


DEPENDENCY_TYPES = {"data", "control"}
SUMMARY_FIELDS = {"messages", "agent_result", "execution_id"}


class AnomalyScore(Record):
    execution_id: Identifier
    trace_id: Identifier
    task_id: Identifier
    transition_id: Identifier
    agent: Identifier
    anomaly_score: FiniteFloat
    anomaly_flag: bool


def read_anomaly_scores(path, columns):
    score_columns = (*ROW_METADATA, "agent", "anomaly_score", "anomaly_flag")
    with path.open(encoding="utf-8", newline="") as source:
        reader = csv.DictReader(source)
        if reader.fieldnames != [*score_columns, *columns]:
            raise ValueError(f"Score CSV columns disagree with the selected feature set: {path}")
        for row in reader:
            if None in row or any(row[key] is None for key in reader.fieldnames):
                raise ValueError(f"{path}:{reader.line_num}: unexpected number of CSV cells")
            yield AnomalyScore.model_validate({key: row[key] for key in score_columns})


def load_region_graphs(collection, data_dir, split):
    runs = manifest_executions(collection)
    expected = {}
    for key, run in runs.items():
        if run.split == split and run.transition_count:
            if run.graph_file is None:
                raise ValueError(f"Missing graph file in manifest for execution {key}")
            expected[key] = collection_artifact_path(data_dir, collection, run.graph_file, "graphs")

    graphs = {}
    for path in sorted(set(expected.values())):
        for record in read_jsonl(path):
            key = record["graph"]["execution_id"]
            if key not in runs:
                raise ValueError(f"Unknown execution {key} in {path}")
            if key not in expected:
                continue
            if expected[key] != path or key in graphs:
                raise ValueError(f"Unexpected or duplicate dependency graph for execution {key}")
            graph = observed_dependency_graph(record)
            run = runs[key]
            if (graph.graph["trace_id"], graph.graph["task_id"], len(graph)) != (
                run.trace_id, run.task_id, run.transition_count,
            ):
                raise ValueError(f"Dependency graph disagrees with the manifest for execution {key}")
            graphs[key] = graph
    if missing := expected.keys() - graphs.keys():
        raise ValueError(f"Missing dependency graphs for executions: {', '.join(sorted(missing))}")
    return graphs


def checked_scores(graph, scores):
    indexed = {}
    for score in scores:
        node = score.transition_id
        if node not in graph or node in indexed:
            raise ValueError(f"Unexpected or duplicate score for transition {node}")
        identity = (score.execution_id, score.trace_id, score.task_id)
        if identity != (graph.graph["execution_id"], graph.graph["trace_id"], graph.graph["task_id"]):
            raise ValueError(f"Anomaly score disagrees with the graph for transition {node}")
        agent = graph.nodes[node]["agent"]
        if score.agent != (agent if agent in AGENTS else "other"):
            raise ValueError(f"Scored agent disagrees with the recorded agent for transition {node}")
        indexed[node] = score
    if len(indexed) != len(graph):
        raise ValueError(f"Expected one anomaly score per transition in execution {graph.graph['execution_id']}")
    return indexed


def node_evidence(unit, score, roles, input_fields):
    feedback = unit["feedback"]
    results = {row["event_id"]: row for row in feedback["tools"]}
    return {
        "transition_id": unit["transition_id"], "agent": unit["agent"], "step": unit["step"],
        "status": unit["status"], "anomaly_score": score.anomaly_score, "anomaly_flag": score.anomaly_flag,
        "roles": roles, "route": unit["action"]["route"],
        "model_decisions": unit["belief"] or [], "agent_result": feedback["agent_output"].get("agent_result"),
        "error": feedback["error"], "interrupts": feedback["interrupts"], "resumes": feedback["resumes"],
        "tools": [{**tool, **results.get(tool["event_id"], {})} for tool in unit["action"]["tools"]],
        "state_inputs": {field: unit["observation"][field] for field in sorted(input_fields - SUMMARY_FIELDS)
                         if field in unit["observation"]},
        "state_changes": {field: delta for field, delta in unit["state_delta"]["fields"].items()
                          if field not in SUMMARY_FIELDS},
        "order_change": unit["state_delta"]["order"],
    }


def observed_violations(unit):
    """Describe pilot signals with evidence paths in the observable candidate node."""
    feedback = {result.event_id: result for result in unit.feedback.tools}
    findings = []
    for index, tool in enumerate(unit.action.tools):
        result = feedback.get(tool.event_id)
        if result is None:
            continue
        if result.error is not None:
            findings.append({
                "kind": "tool_error", "tool_event_id": tool.event_id,
                "description": "The tool recorded an execution error.",
                "evidence_paths": [f"/tools/{index}/error"],
            })
        receipt = as_object(result.response)
        if (tool.name == "execute_order_action" and result.error is None and receipt.get("status") == "completed"
                and action_state_mismatch(unit, as_object(tool.arguments.get("proposal")), receipt)):
            findings.append({
                "kind": "action_state_mismatch", "tool_event_id": tool.event_id,
                "description": "The completed action receipt disagrees with the recorded state change.",
                "evidence_paths": [f"/tools/{index}/response", "/order_change"],
            })
    return findings


def build_candidate_region(graph, scores, *, fallback_top_k=1, rule_seeds=False, include_observed_violations=False,
                           full_trace=False):
    """Expand flagged transitions by one hop and retain only data/control evidence."""
    if fallback_top_k < 0:
        raise ValueError("Fallback top-K must be nonnegative.")
    by_id = checked_scores(graph, scores)
    ranked = sorted(graph, key=lambda node: by_id[node].anomaly_score, reverse=True)
    findings = ({node: observed_violations(TransitionUnit.model_validate(graph.nodes[node])) for node in ranked}
                if rule_seeds or include_observed_violations else {})
    rule_targets = {node for node, violations in findings.items() if violations} if rule_seeds else set()
    seeds = [node for node in ranked if by_id[node].anomaly_flag or node in rule_targets]
    strategy = "rule_assisted" if rule_targets else "threshold"
    if full_trace:
        seeds, strategy = ranked, "full_trace"
    elif not seeds:
        seeds = ranked[:fallback_top_k]
        strategy = "top_k_fallback" if seeds else "abstain"

    dependencies = nx.subgraph_view(
        graph, filter_edge=lambda source, target, key: graph.edges[source, target, key]["type"] in DEPENDENCY_TYPES,
    )
    upstream = {parent for seed in seeds for parent in dependencies.predecessors(seed)}
    downstream = {child for seed in seeds for child in dependencies.successors(seed)}
    seed_ids = set(seeds)
    region = dependencies.subgraph(seed_ids | upstream | downstream)
    order = {node: index for index, node in enumerate(graph)}

    input_fields = defaultdict(set)
    edges = []
    ordered_edges = sorted(region.edges(keys=True, data=True),
                           key=lambda edge: (order[edge[0]], order[edge[1]], edge[2]))
    for source, target, _, edge in ordered_edges:
        if edge["type"] == "data":
            input_fields[target].add(edge["field"])
        edges.append({"source": source, "target": target, **edge})

    nodes = []
    for node in region.nodes:
        roles = [role for role, ids in (("seed", seed_ids), ("predecessor", upstream), ("successor", downstream))
                 if node in ids]
        evidence = node_evidence(graph.nodes[node], by_id[node], roles, input_fields[node])
        if include_observed_violations and findings[node]:
            evidence["observed_violations"] = findings[node]
        nodes.append(evidence)
    nodes.sort(key=lambda unit: order[unit["transition_id"]])
    return {
        "schema_version": 1,
        **{key: graph.graph[key] for key in ("execution_id", "trace_id", "task_id")},
        "full_transition_count": len(graph),
        "seed_strategy": strategy, "seed_transition_ids": seeds,
        "nodes": nodes, "edges": edges,
    }


def build_candidate_regions(graphs, scores, *, fallback_top_k=1):
    by_execution = defaultdict(list)
    for score in scores:
        if score.execution_id not in graphs:
            raise ValueError(f"Unexpected execution in score CSV: {score.execution_id}")
        by_execution[score.execution_id].append(score)
    return [build_candidate_region(graph, by_execution[key], fallback_top_k=fallback_top_k)
            for key, graph in graphs.items()]

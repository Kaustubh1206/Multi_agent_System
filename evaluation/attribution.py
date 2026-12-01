"""Evaluate saved Analyst diagnoses against independently recorded labels."""

from collections import Counter, defaultdict

from .detection import applied_transition_ids


DISPOSITIONS = ("no_failure_observed", "uncertain", "diagnosed", "invalid_model_output", "empty_region")
TASK_OUTCOMES = {True: "success", False: "failure", None: "unknown"}


def compare_attribution(diagnosis, targets, graph):
    if not targets:
        return None
    primary = diagnosis.failure_transition_id
    agents = {graph.nodes[target]["agent"] for target in targets}
    step_hit = primary in targets
    agent_hit = diagnosis.responsible_agent in agents
    return {
        "target_transitions": sorted(targets),
        "target_agents": sorted(agents),
        "primary_prediction": primary is not None,
        "agent_hit": agent_hit,
        "step_hit": step_hit,
        "joint_hit": agent_hit and step_hit,
        "absolute_step_distance": (
            min(abs(graph.nodes[primary]["step"] - graph.nodes[target]["step"]) for target in targets)
            if primary is not None else None
        ),
    }


def attribution_metrics(comparisons):
    labeled = len(comparisons)
    agent_hits = sum(row["agent_hit"] for row in comparisons)
    step_hits = sum(row["step_hit"] for row in comparisons)
    joint_hits = sum(row["joint_hit"] for row in comparisons)
    distances = [row["absolute_step_distance"] for row in comparisons if row["absolute_step_distance"] is not None]
    return {
        "labeled_executions": labeled,
        "primary_predictions": sum(row["primary_prediction"] for row in comparisons),
        "agent_hits": agent_hits,
        "step_hits": step_hits,
        "joint_hits": joint_hits,
        "agent_accuracy": agent_hits / labeled if labeled else None,
        "step_accuracy": step_hits / labeled if labeled else None,
        "joint_accuracy": joint_hits / labeled if labeled else None,
        "step_distance_cases": len(distances),
        "mean_absolute_step_distance": sum(distances) / len(distances) if distances else None,
    }


def disposition_counts(counter):
    return {status: counter[status] for status in DISPOSITIONS}


def evaluate_attribution(reports, graphs, evidence):
    """Join by execution identity, then score the submitted diagnoses."""
    statuses = Counter()
    by_category = defaultdict(Counter)
    by_outcome = defaultdict(Counter)
    rows = []
    seen = set()
    for report in reports:
        key = report.execution_id
        if key in seen:
            raise ValueError(f"Duplicate Analyst report for execution {key}.")
        seen.add(key)
        graph, label = graphs.get(key), evidence.get(key)
        if graph is None or (graph.graph["trace_id"], graph.graph["task_id"]) != (report.trace_id, report.task_id):
            raise ValueError(f"Analyst report disagrees with the recorded execution {key} in the requested split.")
        if label is None:
            raise ValueError(f"Missing evaluator label for execution {key}.")
        if (label.trace_id, label.task_id) != (report.trace_id, report.task_id):
            raise ValueError(f"Evaluator label disagrees with the Analyst report for execution {key}.")

        diagnosis = report.diagnosis
        if report.source != "model" and diagnosis.status != "uncertain":
            raise ValueError(f"Expected an abstention without a usable model response for execution {key}.")
        primary = diagnosis.failure_transition_id
        if primary is not None and (primary not in graph or graph.nodes[primary]["agent"] != diagnosis.responsible_agent):
            raise ValueError(f"Predicted transition and agent disagree with the recorded graph for execution {key}.")

        origin = label.causal_origin_transition
        if origin is not None and origin not in graph:
            raise ValueError(f"Verified causal origin disagrees with the recorded graph for execution {key}.")
        causal_targets = {origin} if origin is not None and label.task_success is False else set()
        injection_targets = applied_transition_ids(label, graph.nodes)

        disposition = diagnosis.status if report.source == "model" else report.source
        outcome = TASK_OUTCOMES[label.task_success]
        statuses[disposition] += 1
        by_category[label.category][disposition] += 1
        by_outcome[outcome][disposition] += 1
        rows.append({
            "execution_id": key,
            "trace_id": report.trace_id,
            "task_id": report.task_id,
            "execution_category": label.category,
            "task_outcome": outcome,
            "diagnosis_status": diagnosis.status,
            "source": report.source,
            "disposition": disposition,
            "responsible_agent": diagnosis.responsible_agent,
            "failure_transition_id": primary,
            "summary": diagnosis.summary,
            "alternative_hypotheses": [hypothesis.model_dump(mode="json") for hypothesis in diagnosis.alternative_hypotheses],
            "guidance_available": bool(diagnosis.guidance),
            "causal_origin": compare_attribution(diagnosis, causal_targets, graph),
            "injection_location": compare_attribution(diagnosis, injection_targets, graph),
        })

    if not rows:
        raise ValueError("The diagnosis file contains no Analyst reports.")
    return {
        "metrics": {
            "expected_executions": len(graphs),
            "evaluated_executions": len(rows),
            "missing_execution_ids": sorted(graphs.keys() - seen),
            "primary_diagnosis_coverage": statuses["diagnosed"] / len(rows),
            "executions_with_guidance": sum(row["guidance_available"] for row in rows),
            "dispositions": disposition_counts(statuses),
            "by_execution_category": {key: disposition_counts(by_category[key]) for key in sorted(by_category)},
            "by_task_outcome": {key: disposition_counts(by_outcome[key]) for key in TASK_OUTCOMES.values()},
            **{target: attribution_metrics([row[target] for row in rows if row[target] is not None])
               for target in ("causal_origin", "injection_location")},
        },
        "executions": rows,
    }

"""Measure candidate coverage without using evaluator labels in selection."""

from collections import Counter

from .detection import applied_transition_ids


def coverage_summary(cases):
    count = len(cases)
    seed_hits = sum(seed for seed, _ in cases)
    region_hits = sum(region for _, region in cases)
    return {
        "labeled_executions": count, "seed_hits": seed_hits, "region_hits": region_hits,
        "seed_coverage": seed_hits / count if count else None,
        "region_coverage": region_hits / count if count else None,
    }


def evaluate_regions(regions, graphs, evidence):
    causal = []
    injected = []
    strategies = Counter()
    for region in regions:
        strategies[region["seed_strategy"]] += 1
        execution_id = region["execution_id"]
        label = evidence.get(execution_id)
        if label is None:
            continue
        known = set(graphs[execution_id])
        seeds = set(region["seed_transition_ids"])
        candidates = {node["transition_id"] for node in region["nodes"]}
        origin = label.causal_origin_transition
        if origin:
            if origin not in known:
                raise ValueError(f"Causal origin disagrees with the recorded graph for {execution_id}")
            causal.append((origin in seeds, origin in candidates))
        if targets := applied_transition_ids(label, known):
            injected.append((bool(seeds & targets), bool(candidates & targets)))

    count = len(regions)
    selected = sum(len(region["nodes"]) for region in regions)
    full = sum(region["full_transition_count"] for region in regions)
    return {
        "executions": count, "strategy_counts": dict(sorted(strategies.items())),
        "selected_transitions": selected, "full_transitions": full,
        "mean_region_size": selected / count if count else None,
        "selected_transition_fraction": selected / full if full else None,
        "causal_origin": coverage_summary(causal),
        "injection_location": coverage_summary(injected),
    }

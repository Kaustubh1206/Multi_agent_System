# Phase 9 candidate failure regions

Use the saved Phase 8 anomaly scores and the recorded dependency graphs.
Run the following for the held-out test collection.

```bash
uv run --frozen python -m experiments.identify_candidate_regions \
  --collection retail-v2-batch-001-heldout --evaluate
```

## What goes into a region

Each flagged Transition Unit becomes a seed. The candidate set contains the
seeds and their direct predecessors and successors connected by data or
control edges. Expansion stops after one hop. Temporal edges are excluded.
A low-scoring state producer can enter the region because of the value
consumed by a flagged transition.

If an execution has no flags, the default fallback uses its highest-scoring
transition as the seed. The packet records `top_k_fallback` and preserves the
original anomaly flags. Equal scores use graph execution order.
Set `--fallback-top-k N` for a different fallback size or `--fallback-top-k 0`
to abstain. Choose a fresh `--output-dir` to compare two settings.

The observable `test_regions.jsonl` contains one packet per execution, with
the selection reason, seed IDs, retained dependency edges, and selected
Transition Units. Each unit includes scores, routing decisions, relevant
state inputs and changes, and paired tool actions and feedback. The packet
omits repeated message history and keeps recorded model decisions, agent
results, and human resume evidence. Pass it to the [Phase 10 LLM Analyst](llm_analyst.md).

## How to read coverage

`--evaluate` joins evaluator labels after selection and publishes metrics in
`test_region_coverage.json`. The two artifacts are stored under
`results/candidate_regions/retail-v2-batch-001-heldout/graph-aware/`.
Run without `--evaluate` for just the observable packets.

The report compares seed coverage with region coverage and records how many
transitions were retained. Each abstention counts as a miss when that
execution has a known target. For multiple injected steps in one execution,
coverage measures whether the region contains any recorded injection target.

`causal_origin` tracks independently verified causal-origin labels when
present in the evaluator data. `injection_location` tracks verified applied
fault locations separately. An experiment with injection locations and zero
verified causal origins has a `null` causal coverage rate. Use
`--labels PATH` with `--evaluate` to measure from an evaluator label file
containing the verified origins.

Use `--feature-set transition-only` for Phase 8 scores from that model or
`--split validation` for the validation score export. Use `--scores PATH`
if the Phase 8 CSV lives at a custom path.

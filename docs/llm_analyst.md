# Phase 10 LLM Analyst

With Ollama serving `qwen3:4b` and the [Phase 9 candidate regions](candidate_regions.md)
already saved, run the Analyst on the held-out test collection.

```bash
uv run --frozen python -m experiments.analyze_failures \
  --collection retail-v2-batch-001-heldout
```

The command writes one report per execution to
`results/analyst/retail-v2-batch-001-heldout/graph-aware/test_diagnoses.jsonl`.
Use `--execution-id ID` to start with one execution, `--model NAME` to use
another installed Ollama model, and `--output-dir PATH` for each repeated run.
Use `--regions PATH` for a custom Phase 9 export and `--data-dir PATH` for its
collection manifest and traces. `--split validation` and
`--feature-set transition-only` select the corresponding Phase 9 artifacts.

## Evidence available to the Analyst

The command combines the first customer request and recorded final result from
the observed trace with the candidate graph. The graph supplies anomaly flags
and scores, routing decisions, tool arguments and responses, policy evidence
recorded during the run, and relevant state changes. The manifest identifies
the trace files. The command opens the observable traces and candidate packets
without loading experimental labels, expected outcomes, or fault plans.

## Reading the reports

| Diagnosis status | Meaning |
|---|---|
| `diagnosed` | A primary transition and responsible agent are supported by cited evidence. |
| `uncertain` | The record supports no primary attribution. The model can list ranked hypotheses with citations. |
| `no_failure_observed` | The Analyst found the observed behavior consistent with the request and recorded evidence. |

Evidence citations use a Transition Unit ID and a JSON Pointer into its Phase 9
node. For example, `/tools/0/response` identifies the first tool response.
The model selects short references such as `T1` and `E3` from the prompt.
The Analyst fills in the recorded transition ID, agent, evidence path, and observed value.
The validator checks citation paths, the primary agent and transition, recovery
guidance targets, and downstream dependency paths for affected transitions.
Transition assessments distinguish introducing a failure, consuming incorrect
information, propagating a failure, executing correctly, and showing a symptom.

The report's `source` distinguishes a model response from an empty candidate
region and an abstention after invalid model output. Empty regions skip the
model call. A rejected structured response gets one retry with Ollama's JSON mode.
The terminal and the report's `attempt_issues` show why an attempt was rejected.
For `output_limit` errors, `--max-output-tokens` adjusts the response budget.
`confidence` is the model's self-reported estimate. Recovery guidance is advisory. Root-cause accuracy
requires independently verified causal-origin labels.

## Offline attribution evaluation

Run the evaluator on the saved diagnoses. For a run written to `retry`, use
the following command. The evaluator uses the saved manifest, graphs, and
labels entirely offline.

```bash
uv run --frozen python -m experiments.evaluate_attribution \
  --collection retail-v2-batch-001-heldout \
  --diagnoses results/analyst/retail-v2-batch-001-heldout/retry/test_diagnoses.jsonl
```

The terminal shows the Analyst dispositions by execution category. The
`test_attribution_evaluation.json` report also lists the matched executions,
their deterministic task outcomes, the Analyst summaries and hypotheses, and
the number of diagnoses with recovery guidance. Model abstentions, invalid
model responses, and empty regions have separate counts. A partial diagnosis
export lists the execution IDs without reports.

Causal-origin accuracy uses failed executions with a verified origin label.
Injection-location accuracy uses verified applied injections and includes
both successful and failed injected executions. Agent and step hits are
reported independently and jointly. Accuracy denominators include every
evaluated execution with the relevant label, including abstentions. A rate
is `null` when that label is unavailable on every evaluated execution. Mean
absolute step distance uses only labeled executions with a primary prediction.

Use `--labels PATH` to evaluate against an independently verified label file.
Use `--output-dir PATH` to store another report while preserving prior results.

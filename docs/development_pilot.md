# Phase 10.5 paired development pilot

The pilot uses three existing retail-v2.0 training scenarios. It collects one
clean execution and one faulted execution per case. Each execution starts from
an independent JSON fixture. The clean run completes the authored turns. A
faulted run can stop early after receiving the same turns up to its target
operation. [Development fault plan](../data/fault_injection/plans/development_faults.json)

| Case | Clean evidence | Faulted evidence |
|---|---|---|
| `V2-01` order lookup | The Order agent receives `found` for the requested order. | The same lookup records `TimeoutError` and the execution ends with `tool_error`. |
| `V2-02` identity lookup | The explicit full name yields `ambiguous`. The email reply identifies the customer and the Order agent retrieves the order. | The first identity lookup records `RuntimeError` and the execution ends before the email reply. |
| `V2-21` confirmed cancellation | The tool returns `completed`, the order moves from `pending` to `cancelled`, and the ledger grows from zero to one entry. | The tool returns `completed`, the recorded order stays `pending`, and the ledger stays empty. The transaction and state-change checks fail. |

## Run the pilot

With the retail Ollama models available, collect the six executions under a
new name and run the offline verifier.

```bash
uv run --frozen python -m experiments.collect_traces \
  --collection retail-v2-development-pairs-002 \
  --case V2-01 --case V2-02 --case V2-21 \
  --fault-plan data/fault_injection/plans/development_faults.json

uv run --frozen python -m experiments.validate_development_pilot \
  --collection retail-v2-development-pairs-002
```

The verifier joins each applied fault to its clean control and recorded tool
event. It checks the source fixture hashes, customer turns, tool arguments,
fresh state, deterministic outcomes, and the evidence from the table. The
output is `results/development_pilot/retail-v2-development-pairs-002/pair_validation.json`.
A failed check is recorded and produces a nonzero exit status. Use a new
collection name for a new run and `--output-dir` to keep multiple verification
reports. The verifier can also read the corresponding pairs from an existing
saved development collection with `--data-dir`.

## Audit where evidence is lost

Score the development runs with the frozen detector from the original
collection. The audit records target rank, threshold flag, region inclusion,
packet size, and observed violations. Use a trusted detector artifact.

```bash
uv run --frozen python -m experiments.audit_development_pilot \
  --collection retail-v2-development-pairs-002 \
  --detector models/anomaly_detection/retail-v2-batch-001/graph-aware/detector.joblib
```

The `diagnostics/` directory under the pilot results contains `diagnostic_audit.json`
and four observable packet exports. Use the saved packets for Analyst runs.
For another audit, give `--output-dir` a new destination.

| Export | Selection and content |
|---|---|
| `baseline_regions.jsonl` | The original Phase 9 threshold and fallback. |
| `rule_seeds_regions.jsonl` | Adds seeds for recorded tool errors and action receipts that conflict with state changes. |
| `rule_evidence_regions.jsonl` | Uses the same seeds and adds citable findings with tool event IDs and evidence paths. |
| `full_trace_regions.jsonl` | Includes every recorded transition in the structured packet format. |

Use the same Analyst model on each export. The `--split train` flag evaluates
the development traces with their original split assignment. The command below
uses the rule-evidence packet. Use a fresh output directory for each variant.

```bash
pilot=retail-v2-development-pairs-002
output=results/development_pilot/$pilot
uv run --frozen python -m experiments.analyze_failures \
  --collection "$pilot" --split train \
  --regions "$output/diagnostics/rule_evidence_regions.jsonl" \
  --output-dir "$output/rule_evidence"

uv run --frozen python -m experiments.evaluate_attribution \
  --collection "$pilot" --split train \
  --diagnoses "$output/rule_evidence/train_diagnoses.jsonl"
```

Review citations and guidance in `train_diagnoses.jsonl` alongside the audit
and attribution reports. The pilot reports contain evaluator-only pair links
and applied fault locations. Use only the `*_regions.jsonl` exports as Analyst
packets. Keep causal-origin labels unset until controlled correction verifies them.

## Compare the observed-failure prompt

Prompt version 2 is the baseline. Use version 3 with the same six
`rule_evidence` packets and the same installed `qwen3:4b` model. Version 3
asks the Analyst to cite the observed failure location and state any unknown
mechanism explicitly. It uses the existing report format and citation checks.

```bash
pilot=retail-v2-development-pairs-002
output=results/development_pilot/$pilot
uv run --frozen python -m experiments.analyze_failures \
  --collection "$pilot" --split train --model qwen3:4b --prompt-version 3 \
  --regions "$output/diagnostics/rule_evidence_regions.jsonl" \
  --output-dir "$output/rule_evidence_prompt_v3" &&
uv run --frozen python -m experiments.evaluate_attribution \
  --collection "$pilot" --split train \
  --diagnoses "$output/rule_evidence_prompt_v3/train_diagnoses.jsonl"
```

Compare the `rule_evidence` and `rule_evidence_prompt_v3` reports by execution
ID. Review primary agent and step matches, the underlying citations, clean-run
dispositions, and the specificity of recovery guidance. The `root_cause` field
can describe the localized observable failure and its unknown mechanism.
Causal-origin accuracy still requires independently verified labels.

### Test direct evidence checks

Run prompt v3 again with `--require-direct-evidence` and write to a fresh
directory such as `rule_evidence_prompt_v3_direct`. The model receives the
same initial prompt, packets, and response schema as in the v3 baseline.

- `tool_execution_failure` requires a citation to a recorded tool error at
  the selected transition.
- `incorrect_action_execution` requires citations to the completed action
  receipt and the conflicting recorded order change for the same operation.

The Analyst gets one retry when a claim fails the evidence check. The report
records the check setting and any rejected claims in `attempt_issues`.
Other diagnosis categories use the existing citation checks. Evaluate the new
`train_diagnoses.jsonl` with `experiments.evaluate_attribution`, then compare
both clean-run dispositions and injected agent and step matches with v3.

### Test a citation-only retry

Add `--citation-only-retry` alongside `--require-direct-evidence` and write
to a new directory such as `rule_evidence_prompt_v3_citation_retry`. On a
direct evidence validation error, the Analyst gets a citation-only retry if
the selected transition contains the required citable observations. Its
response can replace the primary evidence list, and the diagnosis is
validated again. If the selected transition lacks supporting evidence, the
Analyst can still reconsider the entire diagnosis with the standard retry.

The report marks the variant with `citation_only_retry` and records
`retry_strategy: citation_only` on attempts that trigger the narrower retry.
Compare the new report with `rule_evidence_prompt_v3_direct`. Check whether
the faulted cancellation's citations cover the receipt and recorded order
change, and compare the clean-run dispositions and verified injection matches.

## Assess recovery guidance on the fixed diagnoses

Use the six saved v3 diagnoses with direct evidence and citation-only retry.
The guidance pilot reads the recorded Transition Units for those diagnoses
and uses the same Analyst model for a separate structured assessment. It asks
for one bounded lookup retry, reconciliation of a completed action, or
abstention. Eligibility requires the original diagnosis to cite an observed
tool error or a receipt that contradicts the recorded change for the same
operation. Accepted choices render policy-based instructions for that agent.
The existing diagnoses are reused as inputs and no action is executed.

```bash
pilot=retail-v2-development-pairs-002
output=results/development_pilot/$pilot
uv run --frozen python -m experiments.recovery_guidance_pilot \
  --collection "$pilot" \
  --diagnoses "$output/rule_evidence_prompt_v3_citation_retry/train_diagnoses.jsonl" \
  --output-dir "$output/recovery_guidance"
```

The report checks the three comparisons against verified trace pairs. Passing
requires matching all three injected transitions, giving appropriate guidance
for each verified tool event, and giving no guidance on any clean run. A
failed pilot writes its report and exits with status 1. Give reruns a fresh
output directory. This pilot measures the guarded system's recommendations.
The effect of following those recommendations requires a separate controlled
correction and guided re-execution experiment.

## Run Phase 11 full re-execution

Use the passing guidance report and original six-run collection. For each of
the three injected failures, replay the original customer turns on a fresh
fixture with blind retry, generic failure feedback, and MA-TRACE guidance
addressed to the diagnosed agent. The cancellation case is eligible only
after the recorded order state and ledger show the original run made no
write. Each replay still requires customer confirmation and the normal
ownership, eligibility, and transaction checks.

```bash
pilot=retail-v2-development-pairs-002
output=results/development_pilot/$pilot
uv run --frozen python -m experiments.evaluate_recovery \
  --collection "$pilot" \
  --guidance-report "$output/recovery_guidance/recovery_guidance_pilot.json" \
  --output-dir "$output/phase11_reexecution"
```

The default comparison runs 18 executions. Within each fault schedule every
method gets one full replay per case with the same model settings, inputs,
and fault plan. `transient_cleared` models the original one-off fault ending
before re-execution. `persistent` re-applies the fault from the recorded
tool occurrence for every method. Use `--schedule` to select one schedule.

The output contains new local traces and `recovery_evaluation.json`, with
business and workflow checks, the original exact tool-sequence comparison,
applied faults, agent, tool, and model call counts, and latency. Read results
by schedule. When a transient fault clears and all methods succeed, that
result measures recovery after fault clearance. The persistent comparison
tests whether feedback helps when the same failure mechanism remains active.

## Explore saved results in Streamlit

```bash
uv run --frozen streamlit run scripts/view_recovery.py
```

The viewer discovers `recovery_evaluation.json` reports under
`results/development_pilot/`. Use `-- --reports-dir path/to/results --data-dir
path/to/data` after the script name for an archive or another local collection.
Select one or more report batches, then filter by schedule, task family, fault,
agent, or method. The Task trace tab loads the selected original and replay
JSONL files on demand. Keep the replay traces next to their report and the
original traces and manifest together under the data directory.

## Replay a larger set of verified cases

Collect a fresh collection with `experiments.collect_traces` and its
`--fault-plan` option. Build the candidate regions and save Analyst diagnoses
for the split you want to replay. Create a selection JSON file with the
**faulted execution IDs** from that collection's labels, one per entry.
Each selected execution must link to a successful clean control in the same
split. The runner checks fixture hashes, authored outcomes, raw trace evidence,
and the applied tool event before replaying anything.

```json
{
  "schema_version": 1,
  "collection": "retail-v2-recovery-batch",
  "split": "validation",
  "schedules": ["transient_cleared", "persistent"],
  "executions": ["faulted-execution-id-from-the-labels"]
}
```

```bash
uv run --frozen python -m experiments.evaluate_recovery \
  --collection retail-v2-recovery-batch \
  --case-manifest recovery_cases.json \
  --diagnoses path/to/validation_diagnoses.jsonl
```

This mode supports recorded `get_order` and `identify_customer` timeouts or
exceptions, and `execute_order_action` skipped writes with verified unchanged
state and an empty ledger. It records recovery assessment status for every
selected case. An Analyst abstention stays in the comparison and the guided
arm replays without advice for that case. Every method gets the same number
of replays under the selected schedules.

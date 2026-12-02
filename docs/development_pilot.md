# Phase 10.5 paired development pilot

The pilot uses two existing retail-v2.0 training scenarios. It collects one
clean execution and one faulted execution per case. Each execution starts from
an independent JSON fixture and uses the same authored customer turns as its
pair. [Development fault plan](../data/fault_injection/plans/development_faults.json)

| Case | Clean evidence | Faulted evidence |
|---|---|---|
| `V2-01` order lookup | The Order agent receives `found` for the requested order. | The same lookup records `TimeoutError` and the execution ends with `tool_error`. |
| `V2-21` confirmed cancellation | The tool returns `completed`, the order moves from `pending` to `cancelled`, and the ledger grows from zero to one entry. | The tool returns `completed`, the recorded order stays `pending`, and the ledger stays empty. The transaction and state-change checks fail. |

## Run the pilot

With the retail Ollama models available, collect the four executions under a
new name and run the offline verifier.

```bash
uv run --frozen python -m experiments.collect_traces \
  --collection retail-v2-development-pairs-001 \
  --case V2-01 --case V2-21 \
  --fault-plan data/fault_injection/plans/development_faults.json

uv run --frozen python -m experiments.validate_development_pilot \
  --collection retail-v2-development-pairs-001
```

The verifier joins each applied fault to its clean control and recorded tool
event. It checks the source fixture hashes, customer turns, tool arguments,
fresh state, deterministic outcomes, and the evidence from the table. The
output is `results/development_pilot/retail-v2-development-pairs-001/pair_validation.json`.
A failed check is recorded and produces a nonzero exit status. Use a new
collection name for a new run and `--output-dir` to keep multiple verification
reports. The verifier can also read the corresponding pairs from an existing
saved development collection with `--data-dir`.

Keep the validation report with evaluation artifacts. It contains pair links
and applied fault locations. The next approval step uses replay evidence to
verify causal origins and then tests whether the Analyst can give grounded guidance.

# Phase 3 execution traces

The collector writes versioned JSONL from actual MAS invocations. Each
conversation has one trace ID and execution ID. For a scenario run, the task ID
is the scenario ID. Interactive runs receive a generated task ID.

Run the three pilot cases with the local Ollama MAS models:

```bash
uv run --frozen python -m evaluation.deepeval.focus --deterministic-only \
  --case V2-02 --case V2-08 --case V2-21 --trace-dir data/traces/pilot
```

Each run writes one file with a unique name. The runner reports deterministic
results separately and saves the trace even when a case fails its checks.
`--deterministic-only` skips the DeepEval judge. For an interactive trace, use
`uv run --frozen python run_local.py --trace /tmp/retail-trace.jsonl`. Use a new
filename for each run.

## What each record contains

Every line includes `schema_version`, `trace_id`, `task_id`, `execution_id`,
`event_type`, and a unique `event_id`.

| Event | Evidence |
|---|---|
| `execution_started` and `execution_finished` | Start and end time, elapsed time, termination, and the final MAS result. |
| `route` | Entry from `__start__` to the first observed node. |
| `node_invocation` | Agent, unique invocation ID, parent invocation ID, step, actual retry count, timing, and status. Includes consumed input, written output, before/after state, state changes, and the route's source and destination. |
| `model_call` | The agent's declared structured output, or an error type if the call failed. |
| `tool_call` | Tool name, arguments, result, timing, and error information. Nested calls link to the enclosing tool's event ID. |
| `human_resume` | The observed reply and a link from the resumed invocation to the interrupted one. |

A paused invocation has its own ID and records the interrupt payload. A resumed
node receives a new ID. Completed routing records can include a self-loop or
`__end__`. A paused or aborted attempt has no selected destination. Child events
can appear before the node's final record. Join them by invocation ID and use
`step` to reconstruct node order.

`state_fields_consumed` contains top-level fields the node actually looked up.
`state_fields_produced` contains fields the node wrote. `state_producers`
links each read to the last invocation that changed the field. A null producer
denotes an initial input or a field without a previous recorded writer. Confirmed
retail writes include the affected order before and after, linked to the
transaction's operation ID. The database snapshot contains only the fixture
identity and transaction count.

The local artifact contains customer-visible messages, declared model outputs,
and observable tool and state data. Ground truth, judge scores, raw model
reasoning metadata, and the full runtime database are kept outside the trace.

## LangSmith

To enable hosted observability for an authorized run, set
`LANGSMITH_TRACING=true`, `LANGSMITH_API_KEY`, and optionally
`LANGSMITH_PROJECT` in your local environment or ignored `.env`.
The native graph and tool spans use the normal LangSmith integration. When
local export is enabled, run metadata carries the same trace, task, and
execution IDs for correlation. The JSONL collector works independently of
LangSmith.

If LangSmith reports that `LANGSMITH_AGENT_ENVIRONMENT` needs
`LANGSMITH_AGENT_ID`, check both the shell environment and the repository
`.env`. Standard project tracing uses `LANGSMITH_PROJECT`. Remove both
`LANGSMITH_AGENT_*` address variables for that setup, or set both to the
values of your deployed LangSmith agent. A failed remote span start can also
produce repeated `No indexed run ID` messages.

For a local-JSONL-only run, prefix the command with
`LANGSMITH_TRACING=false LANGSMITH_TRACING_V2=false`. The local collector
still writes to the trace path you supply.

# Phase 4 Transition Units

The builder turns Phase 3 JSONL into versioned Transition Unit JSONL. It uses one
unit per recorded agent invocation, including pauses, resumes, retries, and
failed attempts. Tool and model events remain attached to the responsible
invocation and retain their event IDs. This supports investigating a specific
tool call inside an agent invocation.

From the repository root, pass one or more local traces and a new output path.

```bash
uv run --frozen python scripts/build_transitions.py \
  data/traces/pilot/*.jsonl --output data/transitions/pilot.jsonl
```

Each input contains one execution with its start and finish records. The command
validates the event schemas and references before publishing the output. It uses
explicit invocation links, and reports incomplete traces, invalid links, and
duplicate IDs. You can repeat the conversion with a different output filename.

## Unit fields

| Field | Evidence |
|---|---|
| `agent`, `invocation_id`, and `transition_id` | The observed agent and invocation. A stable transition ID adds the prefix `tu:` to the original invocation ID. |
| `trace_id`, `task_id`, `execution_id`, and `step` | The original execution identifiers and recorded step. |
| `observation` | The node's observed input values. |
| `belief` | Structured model outputs and their event IDs. The value is null for a node without a recorded model call. |
| `action` | Routing decision and any tool names, arguments, and timing. |
| `feedback` | Agent output, tool responses or errors matched by event ID, interrupt payloads, and human replies. |
| `state_delta` | Added, removed, and updated fields computed from the before and after snapshots. A confirmed action can also carry a delta for the affected order. |
| `reads`, `writes`, `state_producers`, and `parent_ids` | Observed field access and links to prior Transition Units. The control parent is available separately in `control_parent_id`. |
| `status`, `started_at`, `ended_at`, `latency_ms`, and `retry_count` | The invocation's recorded execution status and timing. A correct policy denial remains a completed invocation with the denial in its agent output. |

The builder recomputes field changes from the snapshots. Each change includes the
operation and before/after values so an absent value is distinguishable from a
recorded null. In the output, parent IDs come from recorded control flow, observed
state producers, and pause/resume links. Step order is for inspection and gives
parallel siblings a reproducible output order.

The conversion uses local trace evidence and runs without Ollama, DeepEval, or
LangSmith. Expected outcomes and execution labels stay in the separate evaluation
artifacts.

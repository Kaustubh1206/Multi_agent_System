# Controlled failure injection

Phase 5 runs the retail MAS against a new in-memory copy of the synthetic JSON fixture for each execution. The injector intercepts selected tool calls while the graph is running. The same agents and routing rules process the observed results for clean and fault runs.

## Run the paired pilot

Start Ollama with the existing `qwen3:4b` and `qwen3:0.6b` models, then run from the repository root.

```sh
uv run --frozen python -m experiments.run_fault_pilot \
  --trace-dir data/traces/phase5 \
  --labels data/ground_truth/execution_labels/phase5-pilot.jsonl
```

Each pair uses the same task, fixture, and scripted replies. The runner supplies replies when the graph pauses. It creates a fresh graph, checkpoint thread, and runtime database for each execution.

| Case | Injected fault | Expected observation if the target is reached |
|---|---|---|
| V2-01 | F1 on the Order agent's first `get_order` call | The agent receives a tool timeout and cannot report the order. |
| V2-21 | F5 on the Order agent's `execute_order_action` call | After confirmation, the tool returns a cancellation receipt. The final runtime order is still pending and the ledger is empty. |

Append `--control V2-02` to include a clean duplicate-name run that can reproduce the observed natural failure. Choose a new labels filename for each collection. You can use `scripts/build_transitions.py` on the trace directory. [Transition Unit guide](transition_units.md)

Local collection also works with hosted tracing disabled. [LangSmith setup and troubleshooting](execution_traces.md#langsmith)

## Target a custom fault

Pass `--fault-plan path/to/plan.json` to replace the default pairs. The plan is a JSON array. Each entry requests one fault configuration for one execution, with its own clean comparison.

```json
[
  {
    "task_id": "V2-21",
    "fault": {
      "fault_id": "cancel-revalidation",
      "category": "F4",
      "target_agent": "order",
      "target_tool": "check_order_eligibility",
      "target_occurrence": 2,
      "effect": "replace_result",
      "replacements": [
        {"path": ["eligible"], "value": false},
        {"path": ["outcome"], "value": "ineligible"},
        {"path": ["reason_code"], "value": "order_not_cancellable"},
        {"path": ["explanation"], "value": "This order cannot be cancelled."}
      ],
      "persistence": "transient"
    }
  }
]
```

| Category | Supported boundary and effects |
|---|---|
| F1 Tool execution failure | Simulate a timeout or exception at an instrumented tool boundary. Return an empty object with `empty_response` or JSON null with `missing_result`. |
| F2 Incorrect data retrieval | Replace fields returned by `identify_customer` or `get_order`. |
| F3 Incorrect policy retrieval | Replace fields returned by `get_policy` under Order or Policy. Order uses fixture facts and deterministic rules for eligibility, so altered policy text can leave the decision unchanged. |
| F4 Incorrect decision | Replace fields returned by the Order agent's `check_order_eligibility`, including the nested recheck after confirmation. |
| F5 Incorrect action execution | Fail `execute_order_action` before it writes, alter its receipt, or use `skip_write`. That effect runs the confirmed action against a private scratch copy and discards its changes before the caller receives the receipt. |

`target_occurrence` starts at 1 and counts calls to the specified tool under the specified agent, including nested calls and calls after a human reply. A transient fault applies only at that occurrence. A persistent fault can affect the same target for the remaining run or for `duration_calls` matching calls starting at the selected occurrence. The timeout effect raises immediately.

Use `replace_result` with existing object keys or zero-based array indices. The replacements form one atomic edit. A missing path or an identical result leaves the call unchanged. The injector records a fault as applied only when it changes the observed result, raises a simulated error, or discards a successful write.

## Interpret the evaluator labels

Observable JSONL contains the tool response or error, agent outcome, and observed state changes. Keep the separate label JSONL out of the anomaly detector and LLM Analyst inputs. Each label records the original authored outcome, the actual outcome and persisted runtime changes, deterministic checks, and the fault configuration if supplied.

Use `trace_id` and `execution_id` to join artifacts offline. Each applied location links the affected tool event to its agent invocation. `injected_fault_transition` identifies the Transition Unit containing the first applied location. `causal_origin_transition`, `decisive_failure_transition`, and `affected_transitions` are null until supported by a controlled correction or review. A clean comparison can show that the outcome changes when the fault is absent. Compare decision inputs and downstream behavior before attributing a failure to a specific step.

`task_success` records whether all authored deterministic checks passed. Free-text answer quality can be evaluated separately. The runner distinguishes clean successes, natural failures, fault-injected failures, and fault-injected successes. A fault target that is never reached or changed is labeled `fault_not_applied`. A harness error is labeled `execution_error` with no task verdict. The command exits nonzero for an unapplied fault or a harness error.

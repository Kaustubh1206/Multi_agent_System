# Retail support — version 2

The default runtime now reads **`evaluation/retail-v2/`**: 20 fictional customers,
30 orders, and policy `retail-v2.0`, evaluated at the fixture date 2026-11-15.
It does not read `evaluation/simple-retail/`. That smaller dataset and the
`simple-retail-version-1` branch remain as the original baseline.

## Run locally

With Python 3.12 and uv:

```bash
uv sync --frozen
ollama pull qwen3:4b
ollama pull qwen3:0.6b
```

Start `ollama serve` if the local service is not already running, then run:

```bash
uv run --frozen python run_local.py --trace /tmp/retail-run.jsonl
```

Use a new trace filename for each run. Direct Python callers can use
`build_graph(InMemorySaver())` with a unique thread ID per experiment. The
LangGraph development server supplies its own checkpointing.

Example conversation after updating:

```text
You: The tea gift box in ORD-2013 arrived damaged. Can I get a refund?
Agent: Please provide your full name or email address.
You: priya.nair@example.com
Agent: [Damage was reported within 7 days; human review is required.
        No review case, return, or refund has been submitted or approved.]
```

Priya is CUS-213. Her order is nested under her v2 customer record. The final
structured status is `needs_review`, reason `damage_review_required`. This is
an explanation of the review requirement, not a handoff to a real review service.

Try these requests in separate runs. Supply the synthetic email if asked to
identify yourself, then reply `yes` to confirm the proposed action.

| Request | Synthetic email | Expected result |
|---|---|---|
| Cancel ORD-2002. | `morgan.chen@example.com` | The order is cancelled in this run. |
| Please return 1 unit of ITEM-2003 from ORD-2003. | `jordan.patel@example.com` | One unit is pending return. |
| Process approved refund REF-2025 for ORD-2025. | `casey.rivera@example.com` | The approved refund is posted in the simulation. |

## Files

| File | Responsibility |
|---|---|
| `src/prompts.py` | Prompts for supervisor, identity, order, and policy agents |
| `src/models.py` | Supervisor qwen3:4b; specialists qwen3:0.6b |
| `src/objects.py` | Structured model outputs and common agent result |
| `src/state.py` | Shared state and specialist substates |
| `src/nodes.py` | Agent logic, order policy checks, human interrupts, item/condition input |
| `src/actions.py` | Structured action proposals and runtime changes |
| `src/graphs.py` | Routing, runtime initialization, and execution records |
| `src/tools.py` | JSON fixture loading, authorized lookups, and policy retrieval |

## Supported behavior

- **Identity:** unique full-name or email matching, ignoring case and surrounding
  whitespace. Duplicate names require email. Explicit email replies do not depend
  on model extraction. Corrections replace stale inputs. A typed customer ID is
  not proof of identity. This is prototype identification, not production login.
- **Ownership:** order tools search only the identified customer's orders,
  including their second or later order. Unknown and inaccessible orders get the
  same generic unavailable response. Optional `verified_user_id` is trusted
  application input; otherwise lookup sets `identity_state.customer_id`.
- **Status:** order/item and split-shipment facts, actual delivery dates, and
  recorded estimates labeled as estimates. No invented shipping updates.
- **Returns:** clarify item/quantity when ambiguous; check captured payment,
  delivered units, previous/pending returns, category windows, membership at
  purchase, final sale, condition, packaging, and hygiene seals. Calculate paid
  merchandise value after discounts without claiming an approved refund.
- **Damage:** reports within seven days require review, including perishable and
  final-sale items. Late damage reports do not automatically get an exception.
- **Actions:** explicit requests can cancel a pending order, submit an eligible
  return as pending, or simulate posting a previously approved refund. The order
  node asks for confirmation bound to the customer, order, and action, then
  rechecks the preconditions before changing runtime state. Eligibility questions
  remain read-only.
- **Policy:** public returns, refunds, cancellation, shipping, and identification
  rules, retrieved from the same versioned policy as the active dataset.

The supervisor saves the original request, a short public action plan, and its
operation before collecting identity. The plan is observable intended actions,
not private reasoning. Prompts contain a few invented teaching examples; gold
evaluation scenarios and expected answers are never loaded into MAS prompts.
Order calculations and eligibility checks live beside the order node in
`src/nodes.py`; `src/tools.py` retrieves records and policy text.
Model-proposed and executed topics are recorded separately. Names,
emails, and clarification answers cannot silently change a status request into a
return request. The original order/item selectors and later corrections remain
in conversation state across human interruptions.

Any missing required input returns `needs_information` and pauses in the
supervisor. Resume with `Command(resume="the human reply")` using the same thread.
The saved specialist then continues without another supervisor classification.
`InMemorySaver` is process-local; persistent storage is needed across restarts.

## Remaining limits

Each new experiment loads an independent copy of the JSON fixture into Python
dictionaries. The conversation checkpoint retains that copy across clarification
and confirmation. Successful changes are recorded once in a per-run transaction
ledger and leave the source files untouched. Use a fresh thread for each
experiment or full retry.

Posting a refund requires an existing approved refund record on a captured
payment. A pending return does not create an approval. Review-case submission,
real payments, and recovery after injected failures remain outside this runtime.

Explicit English item IDs, unique full product names, numeric quantities, and
simple condition answers are supported. Ambiguous or missing data requires
clarification. Return decisions use the fixed fixture clock, not today's host
clock. Dataset records are never changed by these tools.

## Traces and evaluation

- `messages`: customer inputs, questions, human replies, and agent responses.
- `supervisor_history`: classified tasks, a public action plan, and `human_resume` continuation events.
- `agent_history`: structured outcomes and failure categories.
- `tool_history`: evidence IDs, arguments, results/errors, timing.
- `order_state`: executed/model topics, authorized order, and eligibility result.
- `execution_history`: completed node invocations with run and step IDs,
  routing, timing, selected before/after state, and tool events. Successful
  actions include the changed runtime field.
- `graph.get_state_history(config)`: snapshots across checkpoints and interruptions.

Model runs carry prompt version `retail-v9`. Tool run metadata links to state
through evidence IDs. Attach LangChain callbacks or enable LangSmith tracing
before execution for full model inputs/outputs, exceptions, run relationships,
and usage metadata when supplied by Ollama. Credentials belong in secure
settings. The JSONL export contains node records rather than full model spans.
The DeepEval workflow is documented in
[Evaluations/README.md](Evaluations/README.md).

## Dataset and tests

The older `evaluation/retail-scenarios-v1` branch was used only as a reference;
its files were not imported. V2 uses `customers.json` for customers and nested
order, item, payment, and refund records, `policies.json` for rules,
`policy.md` as the readable policy, and `scenarios.json` for expected outcomes.

`implementation_status` distinguishes `read_only_supported`, `mutation_supported`,
and `requires_recovery`. The 32 supported Phase 2 scenarios have authored
ground truth for eligibility, permissions, tool milestones, and state changes.
The scenario definitions are separate from results.
Never feed expected outcomes, private fixture records, or injected failures into
model prompts. Give every scenario fresh fixture state and a new thread.

```bash
.venv/bin/python -m unittest discover -s tests -v
```

Tests cover baseline compatibility, v2 integrity, and v2 runtime behavior. Runtime
tests use real data, tools, graphs, and checkpoints with controlled model outputs;
they do not establish live Ollama accuracy. The old baseline tests explicitly
select `simple-retail` so passing them cannot hide a default-dataset mismatch.

## Run DeepEval directly

All application and evaluation dependencies now use the root environment:

```bash
uv sync --frozen
source .venv/bin/activate
python Evaluations/task_completion.py
# Focus on Task Completion and Answer Correctness, using the same MAS responses:
python Evaluations/focus.py
# Or run all seven metrics on each MAS response:
python Evaluations/eval_all.py
```

The `Evaluations/` folder follows the reference repository: `dataset.py` contains
25 explicit task inputs and expected answers from the latest retail-v2 scenarios,
`model.py` configures the Ollama judge, and there is a separate Python entrypoint
for each of seven parameters. Every script runs the MAS and shows native DeepEval
progress and results. No saved baseline, trace collection command, separate scoring
command, or nested evaluation environment is needed.

The default judge is `llama3.1:8b`. Select the supervisor-sized judge with
`python Evaluations/eval_all.py --model qwen3:4b`. Judge quality has not been
benchmarked here; inspect reasons against human-reviewed cases. With Ollama
running, `--case V2-16` or `--limit 3` provides a small first run.

The parameters are task completion, step efficiency, plan quality, plan adherence,
argument correctness, tool correctness, and answer correctness. Select the confirmed
and declined cancellation cases with `--case V2-21 --case V2-22`. Three injected
recovery cases remain skipped. Missing plans and judge failures
cannot become automatic passes. See [Evaluations/README.md](Evaluations/README.md)
for individual scripts, setup and evidence limits.

Run the full Phase 2 suite with `python Evaluations/eval_all.py --all-cases --deterministic-only`
to check the MAS outputs and runtime changes without a judge.

The [first 25-case review](Evaluations/1_Evaluation_analysis.md) separates missing
or unclear answers from judge/input problems. The revised `answer-task-v2`
protocol scores customer-visible text and case-specific workflow requirements;
keep its results separate from the original report. The two focused metric
definitions live in their respective scripts; shared execution remains in
`Evaluations/runner.py`.

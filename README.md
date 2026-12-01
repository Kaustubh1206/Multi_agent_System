# Retail support — version 2

The runtime uses the fictional `retail-v2.0` fixture with 20 customers and
30 orders. Its reference date is November 15, 2026.

## Project layout

| Path | Contents |
|---|---|
| `retail_mas/` | Four LangGraph agents, prompts, tools, graph, and state |
| `dataset/` | Fixture loading, scenario schemas, independent ground truth, and validators |
| `data/database/` | Customer, product, order, payment, policy, and historical transaction JSON |
| `data/scenarios/` | Scenario inputs and the pilot plan |
| `data/ground_truth/` | Authored expected outcomes joined to scenarios by ID |
| `data/fixtures/` and `data/manifests/` | Versioned fixture metadata, the simple-retail baseline, and dataset metadata |
| `evaluation/` | Deterministic checks, DeepEval runner and metric implementations |
| `matrace/` | Local traces, Transition Units, dependency graphs, features, detection, and diagnosis |
| `experiments/` | Controlled faults, paired runs, and versioned execution collections |
| `configs/` | Default experimental fault plan |
| `scripts/` | Dataset validation, trace conversion, graph export, and viewing |
| `notebooks/` | Exploratory analysis of the numeric feature dataset |
| `tests/` | Tests grouped by component |
| `docs/` | Business rules and operating guides, with research notes under `docs/notes/` |
| `results/` | DeepEval reports and diagnostic logs |
| `main.py` | Interactive retail MAS entry point |

The fixture loader joins the six JSON collections into the nested order records
used by the graph. The runner receives scenario inputs and keeps authored
outcomes available to the evaluator. See the [data dictionary](docs/data_dictionary.md).

## Run locally

With Python 3.12 and uv:

```bash
uv sync --frozen
ollama pull qwen3:4b
ollama pull qwen3:0.6b
```

Start `ollama serve` if the local service is not already running, then run:

```bash
uv run --frozen python main.py --trace /tmp/retail-run.jsonl
```

Use a new trace filename for each run. Direct Python callers can import
`build_graph` from `retail_mas.graph` and call it with `InMemorySaver()`,
using a unique thread ID per experiment. The LangGraph development server
supplies its own checkpointing.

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
Order calculations and eligibility checks live in
`retail_mas/tools/eligibility.py`; `retail_mas/tools/lookup.py` retrieves records and policy text.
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
settings. The [execution trace guide](docs/execution_traces.md) documents the
local JSONL schema, the Phase 3 pilot command, and LangSmith setup.
Use the [Transition Unit guide](docs/transition_units.md) to convert those traces.
Use the [controlled fault pilot guide](docs/fault_injection.md) to collect Phase 5 runs.
Build per-execution dependency graphs from those runs. [Dependency graph guide](docs/dependency_graphs.md)
Collect a broader set of clean and faulted execution artifacts for feature engineering. [Corpus collection guide](docs/trace_collection.md)
Export numeric Transition Unit features grouped by dataset split. [Feature engineering guide](docs/feature_engineering.md)
Run the Phase 10 LLM Analyst on saved candidate regions. [LLM Analyst guide](docs/llm_analyst.md)
The [DeepEval guide](evaluation/deepeval/README.md) documents scoring.

## Dataset and tests

The scenario inputs live in `data/scenarios/all_tasks.jsonl`. The expected
outcomes live in `data/ground_truth/expected_outcomes.jsonl`. The runner joins
them using the scenario ID. The offline validator checks both sets of records,
the fixture, and the ten pilot specifications.

`implementation_status` distinguishes `read_only_supported`, `mutation_supported`,
and `requires_recovery`. The 32 supported Phase 2 scenarios have authored
ground truth for eligibility, permissions, tool milestones, and state changes.
The scenario definitions are separate from results.
Never feed expected outcomes, private fixture records, or injected failures into
model prompts. Give every scenario fresh fixture state and a new thread.

```bash
uv run --frozen python scripts/validate_dataset.py
uv run --frozen python -m unittest discover -s tests -t . -v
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
python evaluation/deepeval/task_completion.py
# Focus on Task Completion and Answer Correctness, using the same MAS responses:
python evaluation/deepeval/focus.py
# Or run all seven metrics on each MAS response:
python evaluation/deepeval/eval_all.py
```

The default DeepEval run uses the 25 read-only baseline cases. The runner
reads their customer turns and authored answers from the dataset and evaluates
the observed MAS responses. The seven metrics share the same runner.

The default judge is `llama3.1:8b`. Select the supervisor-sized judge with
`python evaluation/deepeval/eval_all.py --model qwen3:4b`. Judge quality has not been
benchmarked here; inspect reasons against human-reviewed cases. With Ollama
running, `--case V2-16` or `--limit 3` provides a small first run.

The parameters are task completion, step efficiency, plan quality, plan adherence,
argument correctness, tool correctness, and answer correctness. Select the confirmed
and declined cancellation cases with `--case V2-21 --case V2-22`. Three injected
recovery cases remain skipped. Missing plans and judge failures
cannot become automatic passes. See [the DeepEval guide](evaluation/deepeval/README.md)
for individual scripts, setup and evidence limits.

Run the full Phase 2 suite with `python evaluation/deepeval/eval_all.py --all-cases --deterministic-only`
to check the MAS outputs and runtime changes without a judge.

The [first 25-case review](results/deepeval/1_Evaluation_analysis.md) separates missing
or unclear answers from judge/input problems. The revised `answer-task-v2`
protocol scores customer-visible text and case-specific workflow requirements;
keep its results separate from the original report. The two focused metric
definitions live in `evaluation/metrics/`, with shared execution in
`evaluation/deepeval/runner.py`.

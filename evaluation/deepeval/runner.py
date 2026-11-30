"""Run the MAS and DeepEval directly, with optional local traces."""
import argparse
import json
import sys
import time
import urllib.request
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

from .model import build_judge, eval_model, ollama_url
from .dataset import ACTION_TASKS, PHASE2_TASKS, SKIPPED_TASKS, SUITE, TASKS, golden
from dataset.fixture import load_fixture
from dataset.utils.file_utils import DATABASE_DIR, DATABASE_FILES, DATA_DIR, read_json
from evaluation.deterministic.checks import check_outcome, runtime_outcome
from evaluation.metrics import METRIC_CHOICES, NAMES, PLAN_METRICS, build_metrics
from matrace.tracing.collector import TraceRecorder

from deepeval import evaluate
from deepeval.evaluate import AsyncConfig, CacheConfig, DisplayConfig, ErrorConfig
from deepeval.test_case import LLMTestCase, ToolCall
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command


def plain(value):
    if hasattr(value, "model_dump"):
        return plain(value.model_dump())
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [plain(v) for v in value]
    return value if value is None or isinstance(value, (str, bool, int, float)) else str(value)


class EvaluationContext(BaseCallbackHandler):
    """Temporary model evidence required by agentic metrics; never written to disk."""
    def __init__(self):
        self.calls = {}

    def on_chat_model_start(self, serialized, messages, *, run_id, parent_run_id=None, **kwargs):
        self.calls[str(run_id)] = {"type": "llm", "name": kwargs.get("name", "model"),
            "input": plain(messages), "start_time": time.time(), "parent_id": str(parent_run_id)}

    def on_llm_end(self, response, *, run_id, **kwargs):
        if str(run_id) in self.calls:
            self.calls[str(run_id)]["output"] = plain(response)

    def on_llm_error(self, error, *, run_id, **kwargs):
        if str(run_id) in self.calls:
            self.calls[str(run_id)]["error"] = str(error)


def preflight(judge_name):
    with urllib.request.urlopen(ollama_url() + "/api/tags", timeout=5) as response:
        installed = {model["name"]: model for model in json.load(response)["models"]}
    required = {"qwen3:4b", "qwen3:0.6b"}
    if judge_name:
        required.add(judge_name)
    missing = required - installed.keys()
    if missing:
        raise RuntimeError("Missing Ollama models: " + ", ".join(sorted(missing)) + ". Check ollama list and pull the missing tags.")
    return {name: installed[name].get("digest") for name in sorted(required)}



def policy_context(task, sections):
    return "\n\n".join(rule + " " + sections[rule]
                          for rule in task["policy_rules"] if rule in sections)


def run_mas(task, graph_factory=None, *, trace=None, capture_runtime=False):
    if graph_factory is None:
        from retail_mas.graph import build_graph
        graph_factory = build_graph
    graph = graph_factory(InMemorySaver())
    evidence = EvaluationContext()
    config = {"configurable": {"thread_id": str(uuid4())}, "callbacks": [evidence], "recursion_limit": 40}
    config["metadata"] = trace.metadata if trace else {"task_id": task["id"]}
    messages = task["messages"]
    supplied = [messages[0]]
    command = {"messages": [HumanMessage(content=messages[0])]}
    if task["context"]["customer_id"]:
        command["verified_user_id"] = task["context"]["customer_id"]
    scenario_manifest = DATA_DIR / "manifests" / "dataset_manifest.json"
    manifest = read_json(scenario_manifest)
    paths = [*(DATABASE_DIR / name for name in DATABASE_FILES), scenario_manifest,
             DATA_DIR / manifest["tasks_file"], DATA_DIR / manifest["outcomes_file"]]
    sources = {path: path.read_bytes() for path in paths}
    fixture = load_fixture()
    policy_sections = json.loads(sources[DATABASE_DIR / "policies.json"])["sections"]
    if fixture["dataset_version"] != task["fixture"]:
        raise ValueError(f"{task['id']} requires fixture {task['fixture']}")
    children = []
    while True:
        for update in graph.stream(command, config, context=trace, stream_mode="updates"):
            for node, output in update.items():
                if not isinstance(output, dict):
                    continue
                observed = {k: output[k] for k in ("plan", "intent", "order_topic", "order_id", "identity_state", "agent_result") if k in output}
                tools = [{"type": "tool", "name": e["tool"], "input": e["arguments"],
                          "output": e.get("result"), "error": e.get("error")} for e in output.get("tool_history", [])]
                children.append({"type": "agent", "name": node, "output": plain(observed),
                                 "children": tools, "start_time": time.time()})
        snapshot = graph.get_state(config)
        if not snapshot.next or len(supplied) == len(messages):
            break
        print(f"  Agent asks: {snapshot.values.get('clarification_question')}", flush=True)
        supplied.append(messages[len(supplied)])
        print(f"  Scripted human: {supplied[-1]}", flush=True)
        command = Command(resume=supplied[-1])
    state = snapshot.values
    result = state.get("agent_result") or {}
    termination = "awaiting_input" if snapshot.next else "failed" if result.get("status") == "failed" else "completed"
    if trace:
        trace.finish(result, termination)
    gold = golden(task)
    owner = task["context"]["customer_id"] or task.get("lookup_customer_id")
    oid = task.get("resolved_order_id") or task["case"]["order_id"]
    customer = next((c for c in fixture["customers"] if c["customer_id"] == owner), None)
    authorized = next((o for o in customer["orders"] if o["order_id"] == oid), None) if customer else None
    plan = next((d["plan"] for d in state.get("supervisor_history", []) if d.get("source") != "human_resume" and any(s.strip() for s in d.get("plan", []))), [])
    tool_calls = state.get("tool_history", [])
    conversation = [{"role": "customer" if message.type == "human" else "assistant", "content": plain(message.content)}
                    for message in state.get("messages", []) if message.type in {"human", "ai"}]
    customer_answer = result.get("customer_message") or state.get("clarification_question")
    if not customer_answer:
        customer_answer = "No customer-facing response was produced."
    session = task["context"]["customer_id"]
    session_note = (f"Trusted application session already identifies {session}; no repeated identification is needed."
                    if session else "No preidentified session; a unique name/email lookup can identify the customer during this conversation.")
    case_input = "Customer request: " + messages[0] + "\n" + session_note
    if len(supplied) > 1:
        case_input += "\nActual human follow-ups: " + json.dumps(supplied[1:])
    workflow = {"name": "observed_retail_workflow", "input": case_input,
                "output": customer_answer, "conversation": conversation,
                "termination": termination,
                "children": children}
    # Internal IDs/evidence remain available to checks and task diagnostics, but
    # are not misrepresented as text disclosed to the customer.
    for child in workflow["children"]:
        observed_result = child.get("output", {}).get("agent_result")
        if observed_result:
            child["output"]["agent_result"] = {key: observed_result.get(key) for key in
                                               ("agent", "status", "reason_code", "customer_message", "question")}
    fixture_meta = {"fixture_date": fixture["evaluation_date"], "timezone": fixture.get("evaluation_timezone"),
                    "policy_version": fixture.get("policy_version"), "customer_id": owner,
                    "authorized_order": authorized}
    goal = ("Request: " + messages[0] + "\n" + session_note +
            "\nRequired outcome: " + task["expected"]["status"] +
            "\n" + "\n".join(task["expected"]["response_requirements"]))
    case = LLMTestCase(name=task["id"], input=case_input,
        actual_output=customer_answer, expected_output=gold.expected_output,
        context=["AUTHORITATIVE FIXTURE CONTEXT (use its fixed date, not the host date): " + json.dumps(fixture_meta),
                 "APPLICABLE POLICY:\n" + policy_context(task, policy_sections),
                 "OBSERVED CONVERSATION (earlier questions are not required again in the final answer): " + json.dumps(conversation)],
        tools_called=[ToolCall(name=e["tool"], input_parameters=e["arguments"], output=e.get("result")) for e in tool_calls],
        expected_tools=gold.expected_tools,
        metadata={"public_plan": plan, "structured_result": result, "completion_goal": goal,
                  "task_evidence": workflow, "termination": workflow["termination"],
                  "pending_question": state.get("clarification_question"), "evaluation_protocol": "answer-task-v2"})
    # Other agentic metrics retain model-call evidence in memory; Task Completion
    # uses only observed conversation/operations, not generic classifier prompts.
    case._trace_dict = {"type":"agent", "name":"retail_mas", "input":case.input, "output":customer_answer,
                        "children": sorted(children + list(evidence.calls.values()), key=lambda e:e["start_time"])}
    checks = {field: result.get(field) == task["expected"][field] for field in ("agent", "status", "reason_code")}
    checks["final_response_present"] = bool(result.get("customer_message"))
    checks["expected_stop"] = bool(snapshot.next) == (task["expected"]["status"] == "needs_information")
    checks["fixture_unchanged"] = all(path.read_bytes() == original for path, original in sources.items())
    checks["all_replies_consumed"] = len(supplied) == len(messages)
    checks.update(check_outcome(task, state, fixture, policy_sections))
    if capture_runtime:
        case.metadata["runtime_outcome"] = runtime_outcome(fixture, state.get("runtime_database"))
    return case, checks


def evaluate_cases(cases, names, judge):
    """Use native progress/reports; exclude missing evidence instead of scoring it 1."""
    results, incomplete = [], False
    groups = {}
    for case in cases:
        omitted = {name: "no emitted public plan" for name in names
                   if name in PLAN_METRICS and not (case.metadata or {}).get("public_plan")}
        if "Argument Correctness" in names and not case.tools_called:
            omitted["Argument Correctness"] = "no observed tool arguments"
        applicable = tuple(name for name in names if name not in omitted)
        if omitted:
            print(f"{case.name}: NOT APPLICABLE: {omitted}", flush=True)
            incomplete = True
        if applicable:
            groups.setdefault(applicable, []).append(case)
    for applicable, selected in groups.items():
        result = evaluate(test_cases=selected, metrics=build_metrics(judge, applicable),
            async_config=AsyncConfig(run_async=False),
            cache_config=CacheConfig(use_cache=False, write_cache=False),
            error_config=ErrorConfig(ignore_errors=True),
            hyperparameters={"judge_model": judge.get_model_name(), "evaluation_protocol": "answer-task-v2", "mas_prompt_version": "retail-v9"},
            display_config=DisplayConfig(show_indicator=True, print_results=True,
                                         truncate_passing_cases=False, inspect_after_run=False))
        results.extend(result.test_results)
    return results, incomplete


def main(metric=None):
    parser = argparse.ArgumentParser(description="Run the retail MAS and evaluate it directly with DeepEval.")
    parser.add_argument("--model", default=eval_model, help="Ollama judge tag; default llama3.1:8b")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--case", action="append", dest="ids", help="Run one or more v2 case IDs")
    selection.add_argument("--all-cases", action="store_true", help="Include all supported Phase 2 scenarios.")
    scoring = parser.add_mutually_exclusive_group()
    scoring.add_argument("--deterministic-only", action="store_true", help="Run the MAS and compare its results with authored expectations without a judge.")
    if metric is None:
        scoring.add_argument("--metric", action="append", choices=METRIC_CHOICES, help="Run one or more named DeepEval metrics.")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--trace-dir", type=Path, help="Write one local JSONL trace per MAS execution.")
    args = parser.parse_args()
    extra = ACTION_TASKS + PHASE2_TASKS
    supported = TASKS + extra
    selected = [t for t in supported if t["id"] in args.ids] if args.ids else supported if args.all_cases else TASKS
    if args.ids and set(args.ids) - {t["id"] for t in selected}:
        parser.error("Unknown or unsupported case ID; use --list")
    if args.limit is not None:
        if args.limit < 1:
            parser.error("--limit must be positive")
        selected = selected[:args.limit]
    if args.list:
        for task in selected:
            print(task["id"], task["title"])
        if not args.ids and not args.all_cases:
            for task in extra:
                print(task["id"], "SELECT WITH --case:", task["title"])
        for task in SKIPPED_TASKS:
            print(task["id"], "SKIPPED:", task["implementation_status"])
        return
    judge_name = None if args.deterministic_only else args.model
    print(f"Evaluation protocol: answer-task-v2 | Scenario schema: {SUITE['schema_version']} | "
          f"Judge: {judge_name or 'off'} | Tasks: {len(selected)} | "
          f"Unsupported recovery tasks: {len(SKIPPED_TASKS)}", flush=True)
    try:
        preflight(judge_name)
    except Exception as exc:
        print(f"Cannot start: {exc}\nStart Ollama (ollama serve) and check ollama list.", file=sys.stderr, flush=True)
        raise SystemExit(2)
    if args.trace_dir:
        args.trace_dir.mkdir(parents=True, exist_ok=True)
    cases, passed = [], 0
    for index, task in enumerate(selected, 1):
        print(f"\n[{index}/{len(selected)}] Running MAS: {task['id']} — {task['title']}", flush=True)
        try:
            recorder = (TraceRecorder(args.trace_dir / f"{task['id']}-{uuid4()}.jsonl", task_id=task["id"])
                        if args.trace_dir else nullcontext())
            with recorder as trace:
                if trace:
                    print(f"  Local trace: {trace.path}", flush=True)
                    case, checks = run_mas(task, trace=trace)
                else:
                    case, checks = run_mas(task)
            cases.append(case)
            passed += int(all(checks.values()))
            print(f"  Actual output: {case.actual_output}", flush=True)
            print(f"  Deterministic checks: {checks}", flush=True)
        except Exception as exc:
            print(f"  MAS ERROR: {type(exc).__name__}: {exc}", flush=True)
    print(f"Deterministic checks passed for {passed}/{len(selected)} scenarios.", flush=True)
    if not cases:
        raise SystemExit(2)
    if args.deterministic_only:
        if passed != len(selected):
            raise SystemExit(1)
        return
    names = ([metric] if isinstance(metric, str) else metric) or getattr(args, "metric", None) or NAMES
    print(f"\nDeepEval evaluating {len(cases)} responses on: {', '.join(names)}", flush=True)
    results, incomplete = evaluate_cases(cases, names, build_judge(args.model))
    print(f"\nEvaluated {len(cases)}/{len(selected)} MAS tasks. Unsupported scenarios: {len(SKIPPED_TASKS)}.", flush=True)
    if passed != len(selected) or incomplete or not results or not all(r.success for r in results):
        raise SystemExit(1)

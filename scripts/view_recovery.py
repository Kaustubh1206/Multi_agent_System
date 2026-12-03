"""Explore saved recovery comparisons and local execution traces in Streamlit."""

import argparse
import sys
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

from dataset.paths import collection_artifact_path, contained_path
from dataset.scenarios import load_scenario_suite
from dataset.utils.file_utils import read_json, read_jsonl
from matrace.dependency import build_dependency_graph
from matrace.dependency.visualization import to_dot
from matrace.detection.dataset import load_collection
from matrace.tracing.schema import ExecutionFinished, NodeInvocation, ToolCall
from matrace.transitions.builder import build_transitions, read_trace
from retail_mas.recovery import REPLAY_INSTRUCTIONS


METHODS = {"blind_retry": "Blind retry", "generic_feedback": "Generic feedback", "matrace_guidance": "MA-TRACE guidance"}
SCHEDULES = {"transient_cleared": "Fault cleared", "persistent": "Fault persisted"}
METHOD_COLORS = ["#64748b", "#5282ca", "#078676"]
UNKNOWN = "Unknown"
STYLE = """
<style>
    .block-container { max-width: 86rem; padding-top: 3rem; }
    [data-testid="stMetric"] { border: 1px solid #94a3b855; border-top: 3px solid #078676;
        border-radius: 10px; padding: 0.9rem 1rem; }
    [data-testid="stMetricValue"] { font-variant-numeric: tabular-nums; }
    [data-testid="stHeadingWithActionElements"] h1 { letter-spacing: -.04em; }
</style>
"""


@st.cache_data(show_spinner=False)
def task_catalog(data_dir):
    return {task["id"]: task for task in load_scenario_suite(data_dir)["scenarios"]}


def collection_links(data_dir, name):
    try:
        collection, manifest = load_collection(data_dir, name)
    except FileNotFoundError:
        return {}, {}
    traces = {run.execution_id: collection_artifact_path(data_dir, collection, run.trace_file, "traces")
              for run in collection.executions if run.trace_file}
    if not manifest.get("labels_file"):
        return traces, {}
    labels = collection_artifact_path(data_dir, collection, manifest["labels_file"], "labels")
    faults = {row["execution_id"]: row.get("fault") or {} for row in read_jsonl(labels)} if labels.is_file() else {}
    return traces, faults


def load_batches(paths, data_dir, reports_dir):
    try:
        tasks = task_catalog(data_dir)
    except FileNotFoundError:
        tasks = task_catalog(PROJECT / "data")
    collections, rows = {}, {}
    for path in paths:
        report = read_json(path)
        if report.get("schema_version") != 1 or not isinstance(report.get("executions"), list):
            raise ValueError(f"Expected a version 1 recovery report in {path.name}.")
        name = report["collection"]
        if name not in collections:
            collections[name] = collection_links(data_dir, name)
        traces, faults = collections[name]
        instructions = {}
        if report.get("guidance_report"):
            reference = (PROJECT / report["guidance_report"]).resolve()
            candidates = (reference, path.parent.parent / "recovery_guidance" / "recovery_guidance_pilot.json")
            guidance_path = next((candidate for candidate in candidates
                                  if candidate.resolve().is_relative_to(reports_dir) and candidate.is_file()), None)
            if guidance_path:
                instructions = {item["execution_id"]: item for item in read_json(guidance_path)["runs"]}
        targets = {row["original_execution_id"]: row["feedback_agent"] for row in report["executions"]
                   if row.get("feedback_agent")}
        for row in report["executions"]:
            key = row["execution_id"]
            if key in rows:
                if rows[key]["row"] != row or rows[key]["collection"] != name:
                    raise ValueError(f"Conflicting data for replay {key}.")
                continue
            task = tasks.get(row["task_id"], {})
            original = row["original_execution_id"]
            case = report.get("cases", {}).get(original, {})
            fault = case.get("fault") or faults.get(original, {})
            decision = case or instructions.get(original, {})
            guidance = decision.get("guidance") or {}
            effect = fault.get("effect")
            rows[key] = {
                **row, "row": row, "collection": name, "batch": str(path.parent.relative_to(reports_dir)),
                "family": case.get("family", task.get("category", UNKNOWN)).replace("_", " ").title(),
                "title": case.get("title", task.get("title", row["task_id"])),
                "agent": (fault.get("agent") or fault.get("target_agent") or targets.get(original) or UNKNOWN).title(),
                "fault_type": f"{fault['category']} · {effect.replace('_', ' ')}" if effect else UNKNOWN,
                "method_label": METHODS[row["method"]], "schedule_label": SCHEDULES[row["schedule"]],
                "original_trace": traces.get(original),
                "replay_trace": contained_path(path.parent, row["trace_file"]),
                "guidance": guidance, "guidance_status": decision.get("guidance_status") or decision.get("status"),
                "diagnosis_transition_id": (case.get("diagnosis_transition_id") or guidance.get("transition_id")
                                            or decision.get("failure_transition_id")),
            }
    return list(rows.values())


def recovery_chart(grouped):
    order = list(METHODS.values())
    chart = alt.Chart(grouped).encode(
        x=alt.X("schedule_label:N", title=None, sort=list(SCHEDULES.values()), axis=alt.Axis(labelAngle=0)),
        xOffset=alt.XOffset("method_label:N", sort=order),
        y=alt.Y("rate:Q", title="Recovery rate", scale=alt.Scale(domain=[0, 1.12]),
                axis=alt.Axis(format="%", values=[0, .25, .5, .75, 1])),
    )
    bars = chart.mark_bar(cornerRadiusTopLeft=5, cornerRadiusTopRight=5).encode(
        color=alt.Color("method_label:N", title=None, scale=alt.Scale(domain=order, range=METHOD_COLORS),
                        legend=alt.Legend(orient="top")),
        tooltip=[alt.Tooltip("method_label:N", title="Method"), alt.Tooltip("schedule_label:N", title="Fault schedule"),
                 alt.Tooltip("count:N", title="Recovered / attempts"), alt.Tooltip("rate:Q", title="Recovery rate", format=".1%"),
                 alt.Tooltip("applied:Q", title="Applied faults", format="d"),
                 alt.Tooltip("latency:Q", title="Mean latency (ms)", format=".1f"),
                 alt.Tooltip("tool_calls:Q", title="Mean tool calls", format=".1f")],
    )
    return (bars + chart.mark_text(dy=-10, fontWeight="bold").encode(text="count:N")).properties(height=320)


def show_overview(rows):
    counters = st.columns(4)
    counters[0].metric("Original failures", len({row["original_execution_id"] for row in rows}))
    counters[1].metric("Replay attempts", len(rows))
    counters[2].metric("Recovered", sum(row["recovered"] for row in rows))
    counters[3].metric("Faults applied", sum(row["fault_applied"] for row in rows))
    grouped = (pd.DataFrame(rows).groupby(["method_label", "schedule_label"], sort=False, as_index=False)
               .agg(recovered=("recovered", "sum"), attempts=("recovered", "size"), applied=("fault_applied", "sum"),
                    latency=("latency_ms", "mean"), tool_calls=("tool_calls", "mean"), model_calls=("model_calls", "mean")))
    grouped["rate"] = grouped["recovered"] / grouped["attempts"]
    grouped["count"] = grouped["recovered"].astype(str) + "/" + grouped["attempts"].astype(str)
    st.subheader("Recovery by method and schedule")
    st.altair_chart(recovery_chart(grouped), width="stretch")
    st.dataframe(grouped.drop(columns=["rate", "count"]).rename(columns={
        "schedule_label": "Schedule", "method_label": "Method", "attempts": "Attempts", "recovered": "Recovered",
        "applied": "Applied faults", "tool_calls": "Mean tool calls", "model_calls": "Mean model calls",
        "latency": "Mean latency (ms)",
    }).round(2), hide_index=True, width="stretch")


def show_trace(path, execution, heading, selected=None):
    st.subheader(heading)
    if path is None or not path.is_file():
        st.info("Trace unavailable. Check the report folder and the original collection's data directory.")
        return
    try:
        events = list(read_trace(path))
        if not events or any(event.execution_id != execution for event in events):
            raise ValueError("Trace belongs to a different execution.")
        finish = next(event for event in events if isinstance(event, ExecutionFinished))
        nodes = [event for event in events if isinstance(event, NodeInvocation)]
        graph = build_dependency_graph(build_transitions(events)) if nodes else None
    except (OSError, ValueError, KeyError, StopIteration) as error:
        st.warning(f"Could not load this trace. {error}")
        return

    result = finish.final_result or {}
    reason = result.get("reason_code") or "Outcome unavailable"
    st.caption(f"{finish.termination.title()} · {reason.replace('_', ' ')} · {finish.duration_ms:,.0f} ms")
    if result.get("customer_message"):
        st.write(result["customer_message"])
    if graph is not None:
        st.graphviz_chart(to_dot(graph, selected=selected), width="stretch", alt="Recorded invocation dependencies")
    feedback = next((event.agent_input["recovery_feedback"] for event in nodes if "recovery_feedback" in event.agent_input), None)
    if isinstance(feedback, dict) and (instruction := REPLAY_INSTRUCTIONS.get((feedback.get("strategy"), feedback.get("agent")))):
        with st.expander("Feedback used in this replay"):
            st.write(instruction)
    changes = [{"Order": change.order_id, "Before": change.before.get("status"), "After": change.after.get("status"),
                "Ledger before": event.state_before.get("runtime_database", {}).get("transaction_count"),
                "Ledger after": event.state_after.get("runtime_database", {}).get("transaction_count")}
               for event in nodes if (change := event.database_changes) is not None]
    if changes:
        st.dataframe(changes, hide_index=True, width="stretch")
    tools = [{"Step": event.step, "Agent": event.agent.title(), "Tool": event.tool_name,
              "Result": (event.error or {}).get("type") or
              (event.tool_response.get("status", "Returned") if isinstance(event.tool_response, dict) else "No result")}
             for event in events if isinstance(event, ToolCall)]
    if tools:
        st.dataframe(tools, hide_index=True, width="stretch")


def show_drill_down(rows):
    sources = {(row["batch"], row["original_execution_id"]): row for row in rows}
    controls = st.columns(2)
    source = controls[0].selectbox("Original execution", list(sources), format_func=lambda key: (
        f"{sources[key]['task_id']} · {sources[key]['title']} · {key[1][:8]} · {key[0]}"
    ))
    replays = {row["execution_id"]: row for row in rows if (row["batch"], row["original_execution_id"]) == source}
    choice = controls[1].selectbox("Replay", list(replays), format_func=lambda key: (
        f"{replays[key]['schedule_label']} · {replays[key]['method_label']} · "
        f"{'Recovered' if replays[key]['recovered'] else 'Unrecovered'}"
    ))
    row = replays[choice]
    guidance = row["guidance"]
    if guidance:
        st.info(f"Analyst recommendation for **{guidance['agent'].title()}** · {guidance['instruction']}")
    elif row["guidance_status"]:
        st.caption(f"Guidance assessment · {row['guidance_status'].replace('_', ' ')}")
    if failed := [name.replace("_", " ") for name, passed in row.get("deterministic_checks", {}).items() if not passed]:
        st.caption("Failed replay checks · " + ", ".join(failed))
    original, replay = st.columns(2)
    with original:
        show_trace(row["original_trace"], row["original_execution_id"], "Original failure", row["diagnosis_transition_id"])
    with replay:
        show_trace(row["replay_trace"], choice, "Replay outcome")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports-dir", type=Path, default=PROJECT / "results" / "development_pilot")
    parser.add_argument("--data-dir", type=Path, default=PROJECT / "data")
    args = parser.parse_args()

    st.set_page_config(page_title="MA-TRACE Recovery", layout="wide")
    st.markdown(STYLE, unsafe_allow_html=True)
    st.title("MA-TRACE recovery")
    root = args.reports_dir.resolve()
    paths = sorted({path.resolve() for path in root.rglob("recovery_evaluation.json")
                    if path.is_file() and path.resolve().is_relative_to(root)})
    if not paths:
        st.info(f"No recovery reports found under `{root}`. Point `--reports-dir` to a folder containing saved reports.")
        return
    st.sidebar.header("Filters")
    chosen = st.sidebar.multiselect("Report batches", paths, default=paths[:1],
                                    format_func=lambda path: str(path.parent.relative_to(root)))
    if not chosen:
        st.info("Select at least one report batch.")
        return
    try:
        rows = load_batches(chosen, args.data_dir.resolve(), root)
    except (OSError, ValueError, KeyError, TypeError) as error:
        st.error(f"Could not load recovery reports. {error}")
        return
    for label, field in (("Fault schedule", "schedule_label"), ("Task family", "family"), ("Fault type", "fault_type"),
                         ("Agent", "agent"), ("Recovery method", "method_label")):
        values = sorted({row[field] for row in rows})
        selected = st.sidebar.multiselect(label, values, placeholder=f"All {label.lower()} values")
        if selected:
            rows = [row for row in rows if row[field] in selected]
    if not rows:
        st.info("No replays match these filters.")
        return
    overview, details = st.tabs(["Overview", "Task trace"])
    with overview:
        show_overview(rows)
    with details:
        show_drill_down(rows)


if __name__ == "__main__":
    main()

"""Exercise the trace pilot on the real graph with controlled models."""

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver

from evaluation.deepeval.dataset import ACTION_TASKS, TASKS
from evaluation.deepeval.runner import main, run_mas
from matrace.tracing.collector import TraceRecorder
from retail_mas.graph import build_graph
from retail_mas.objects import IdentityOutput, OrderOutput, SupervisorOutput


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.models = {}
        for name in ("supervisor", "identity", "order"):
            patcher = patch(f"retail_mas.agents.{name}.{name}_llm")
            self.models[name] = patcher.start()
            self.addCleanup(patcher.stop)
        self.models["identity"].invoke.return_value = IdentityOutput(name="Alex Morgan")

    def record_case(self, case_id, topic):
        task = next(task for task in TASKS + ACTION_TASKS if task["id"] == case_id)
        self.models["supervisor"].invoke.return_value = SupervisorOutput(
            next_agent="order", intent="order", order_topic=topic,
        )
        self.models["order"].invoke.return_value = OrderOutput(topic=topic)
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "trace.jsonl"
            with TraceRecorder(path, task_id=case_id) as trace, redirect_stdout(io.StringIO()):
                _, checks = run_mas(task, trace=trace)
            records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(all(checks.values()), checks)
        return records

    def test_duplicate_name_links_extraction_lookup_pause_and_resume(self):
        rows = self.record_case("V2-02", "status")
        self.assertEqual(rows[0]["event_type"], "execution_started")
        self.assertEqual(rows[1]["source"], "__start__")
        self.assertEqual(rows[1]["destination"], "supervisor")
        self.assertEqual({row["task_id"] for row in rows}, {"V2-02"})
        self.assertEqual(len({row["trace_id"] for row in rows}), 1)
        self.assertEqual(len({row["execution_id"] for row in rows}), 1)
        self.assertEqual(len({row["event_id"] for row in rows}), len(rows))

        invocations = [row for row in rows if row["event_type"] == "node_invocation"]
        self.assertEqual([event["step"] for event in invocations], list(range(1, len(invocations) + 1)))
        self.assertEqual([event["parent_invocation_id"] for event in invocations],
                         [None, *[event["invocation_id"] for event in invocations[:-1]]])
        self.assertTrue(all(event["started_at"] <= event["ended_at"] for event in invocations))
        self.assertTrue(all(event["duration_ms"] >= 0 and event["retry_count"] == 0 for event in invocations))
        self.assertIn({"source": "identity", "destination": "supervisor"},
                      [event["route"] for event in invocations])
        self.assertEqual(invocations[-1]["route"], {"source": "order", "destination": "__end__"})

        extraction = next(row for row in rows if row["event_type"] == "model_call" and row["agent"] == "identity")
        self.assertEqual(extraction["structured_output"]["name"], "Alex Morgan")
        lookup = next(row for row in rows if row.get("tool_name") == "identify_customer")
        self.assertEqual(lookup["tool_response"]["status"], "ambiguous")
        self.assertEqual(lookup["invocation_id"], extraction["invocation_id"])
        paused = next(row for row in invocations if row["status"] == "interrupted")
        resumed = next(row for row in rows if row["event_type"] == "human_resume")
        self.assertEqual(resumed["parent_invocation_id"], paused["invocation_id"])
        self.assertEqual(resumed["reply"], "alex.morgan.east@example.com")

        order = invocations[-1]
        producer = next(row for row in invocations if row["invocation_id"] == order["state_producers"]["identity_state"])
        self.assertEqual(producer["agent"], "identity")
        self.assertIn("identity_state", order["state_fields_consumed"])
        self.assertIn("identity_state", producer["state_fields_produced"])
        self.assertEqual(order["state_before"]["identity_state"]["customer_id"], "CUS-209")
        self.assertEqual(rows[-1]["final_result"]["reason_code"], "order_status_found")
        self.assertNotIn("expected_output", json.dumps(rows))
        self.assertNotIn("completion_goal", json.dumps(rows))

    def test_supervisor_self_loop_and_resume_are_distinct_invocations(self):
        rows = self.record_case("V2-03", "status")
        invocations = [row for row in rows if row["event_type"] == "node_invocation"]
        first, paused, resumed = invocations[:3]
        self.assertEqual(first["route"], {"source": "supervisor", "destination": "supervisor"})
        self.assertEqual(paused["status"], "interrupted")
        self.assertEqual(paused["parent_invocation_id"], first["invocation_id"])
        self.assertEqual(resumed["parent_invocation_id"], paused["invocation_id"])
        self.assertEqual(resumed["state_after"]["order_id"], "ORD-2022")

    def test_correct_denial_has_policy_evidence_and_no_write(self):
        rows = self.record_case("V2-08", "returns")
        eligibility = next(row for row in rows if row.get("tool_name") == "check_order_eligibility")
        policy = next(row for row in rows if row.get("tool_name") == "get_policy")
        self.assertEqual(policy["parent_invocation_id"], eligibility["event_id"])
        self.assertEqual(eligibility["tool_response"]["reason_code"], "return_window_expired")
        self.assertFalse(any(row.get("database_changes") for row in rows))
        self.assertEqual(rows[-1]["termination"], "completed")
        self.assertEqual(rows[-1]["final_result"]["status"], "denied")

    def test_confirmed_cancellation_records_owned_order_change(self):
        rows = self.record_case("V2-21", "cancellations")
        execution = next(row for row in rows if row.get("tool_name") == "execute_order_action")
        nested = next(row for row in rows if row.get("parent_invocation_id") == execution["event_id"])
        self.assertEqual(nested["tool_name"], "check_order_eligibility")
        node = next(row for row in rows if row.get("database_changes"))
        change = node["database_changes"]
        self.assertEqual(change["before"]["status"], "pending")
        self.assertEqual(change["after"]["status"], "cancelled")
        self.assertEqual(change["operation_id"], execution["tool_response"]["operation_id"])
        self.assertEqual(node["state_after"]["runtime_database"]["transaction_count"], 1)
        self.assertNotIn("customers", node["state_after"]["runtime_database"])

    def test_failure_and_hidden_message_metadata(self):
        self.models["supervisor"].invoke.return_value = SupervisorOutput(
            next_agent="order", intent="order", order_topic="status",
        )
        self.models["order"].invoke.return_value = OrderOutput(topic="status")
        graph = build_graph(InMemorySaver())
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "failed.jsonl"
            with TraceRecorder(path, task_id="failed-test") as trace, patch(
                "retail_mas.tools.lookup.owned_order", side_effect=OSError("Synthetic lookup unavailable")
            ):
                result = graph.invoke({
                    "messages": [HumanMessage(content="Where is ORD-2001?",
                                              additional_kwargs={"reasoning_content": "DO_NOT_RECORD"})],
                    "verified_user_id": "CUS-201",
                }, {"configurable": {"thread_id": "failure"}}, context=trace)
                trace.finish(result["agent_result"], "failed")
            text = path.read_text(encoding="utf-8")
            rows = [json.loads(line) for line in text.splitlines()]
        self.assertNotIn("DO_NOT_RECORD", text)
        tool = next(row for row in rows if row.get("tool_name") == "get_order")
        self.assertEqual(tool["error"], {"type": "OSError", "message": "Synthetic lookup unavailable"})
        self.assertEqual(rows[-2]["status"], "failed")
        self.assertEqual(rows[-1]["final_result"]["reason_code"], "tool_error")

    def test_cli_exports_traces_even_when_deterministic_checks_fail(self):
        self.models["supervisor"].invoke.return_value = SupervisorOutput(
            next_agent="order", intent="order", order_topic="status",
        )
        self.models["identity"].invoke.side_effect = ValueError("Identity extraction failed.")
        self.models["order"].invoke.return_value = OrderOutput(topic="status")
        with TemporaryDirectory() as temporary:
            trace_dir = Path(temporary) / "traces"
            with patch("sys.argv", ["focus.py", "--deterministic-only", "--case", "V2-02",
                                    "--trace-dir", str(trace_dir)]), patch(
                "evaluation.deepeval.runner.preflight"
            ), redirect_stdout(io.StringIO()) as output:
                with self.assertRaises(SystemExit) as raised:
                    main(["Task Completion", "Answer Correctness"])
            self.assertEqual(raised.exception.code, 1)
            self.assertIn("Deterministic checks passed for 0/1", output.getvalue())
            path, = trace_dir.glob("V2-02-*.jsonl")
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["final_result"]["reason_code"], "model_error")
        extraction = next(row for row in rows if row["event_type"] == "model_call" and row["agent"] == "identity")
        self.assertEqual(extraction["error"]["type"], "ValueError")

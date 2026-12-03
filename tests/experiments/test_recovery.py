"""Run recovery comparisons through the real graph with controlled model responses."""

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from langchain_core.messages import AIMessage

from dataset.utils.file_utils import read_jsonl
from experiments.collect_traces import main as collect
from experiments.evaluate_recovery import main, replay_inputs
from experiments.trace_corpus import collection_paths
from experiments.validate_development_pilot import PLAN, evaluate_pilot
from matrace.analyst.diagnose import abstain
from matrace.analyst.schema import AnalysisResult, Diagnosis, EvidenceReference
from retail_mas.objects import IdentityOutput, OrderOutput, SupervisorOutput
from retail_mas.recovery import READ_CHECKS, RECONCILE, RECONCILED_REPLAY


class RecoveryExperimentsTests(unittest.TestCase):
    def test_equal_fault_schedules_targeted_feedback_and_confirmed_single_write(self):
        with (
            TemporaryDirectory() as temporary,
            patch("retail_mas.agents.supervisor.supervisor_llm") as supervisor,
            patch("retail_mas.agents.identity.identity_llm") as identity,
            patch("retail_mas.agents.order.order_llm") as order,
            patch("experiments.collect_traces.preflight", return_value={"qwen3:4b": "test"}),
            patch("experiments.evaluate_recovery.preflight", return_value={"qwen3:4b": "test"}),
            redirect_stdout(io.StringIO()),
        ):
            def route(messages):
                topic = "cancellations" if "cancel" in messages[-1].content.lower() else "status"
                order.invoke.return_value = OrderOutput(topic=topic)
                return SupervisorOutput(next_agent="order", intent="order", order_topic=topic)

            supervisor.invoke.side_effect = route
            identity.invoke.return_value = IdentityOutput()
            root = Path(temporary)
            options = ["--collection", "development", "--data-dir", temporary]
            plan = root / "plan.json"
            plan.write_text(json.dumps([*json.loads(PLAN.read_text()), {"task_id": "V2-06", "fault": {
                "fault_id": "split-shipment-timeout", "category": "F1", "target_agent": "order",
                "target_tool": "get_order", "effect": "timeout",
            }}]))
            with patch("sys.argv", ["collect", *options, "--fault-plan", str(plan),
                                    "--case", "V2-01", "--case", "V2-02", "--case", "V2-21", "--case", "V2-06"]):
                self.assertEqual(collect(), 0)
            verified = evaluate_pilot(root, "development")
            runs = []
            for pair in verified["pairs"]:
                faulted = pair["faulted"]
                runs.extend([
                    {"execution_id": pair["clean"]["execution_id"], "guidance": None},
                    {"execution_id": faulted["execution_id"], "task_id": pair["task_id"], "side": "faulted",
                     "status": "guided", "tool_event_id": faulted["target_event_id"],
                     "strategy": "reconcile_action" if pair["task_id"] == "V2-21" else "retry_read_once", "guidance": {
                         "transition_id": faulted["target_transition_id"], "agent": pair["target_agent"],
                         "instruction": READ_CHECKS.get(pair["target_tool"], RECONCILE),
                     }},
                ])
            guidance = root / "guidance.json"
            payload = {"schema_version": 1, "collection": "development", "collection_source": "live",
                       "passed": True, "runs": runs}
            guidance.write_text(json.dumps({**payload, "passed": False}))
            with self.assertRaisesRegex(ValueError, "requires a passing guidance report"):
                replay_inputs(root, "development", guidance)
            guidance.write_text(json.dumps(payload))

            for model in (supervisor, identity, order):
                model.invoke.reset_mock()
            output = root / "replay"
            with patch("sys.argv", ["replay", *options, "--guidance-report", str(guidance), "--output-dir", str(output)]):
                self.assertEqual(main(), 0)
            report = json.loads((output / "recovery_evaluation.json").read_text())
            rows = report["executions"]
            self.assertEqual(len(rows), 18)
            self.assertEqual(len({row["execution_id"] for row in rows}), 18)
            for schedule_result in report["summary"]:
                cleared = schedule_result["schedule"] == "transient_cleared"
                self.assertEqual(schedule_result["recovered"], 3 if cleared else 0)
                self.assertEqual(schedule_result["applied_faults"], 0 if cleared else 3)
            for row in rows:
                if row["task_id"] == "V2-21":
                    self.assertTrue(row["deterministic_checks"]["confirmed_before_write"])
                    self.assertEqual(row["transactions"], int(row["schedule"] == "transient_cleared"))
                trace = (output / row["trace_file"]).read_text()
                self.assertNotIn('"expected_outcome"', trace)
                self.assertNotIn('"fault_id"', trace)
                first_node = next(event for event in map(json.loads, trace.splitlines())
                                  if event["event_type"] == "node_invocation")
                self.assertNotIn("runtime_database", first_node["state_before"])
                self.assertEqual(first_node["state_after"]["runtime_database"]["transaction_count"], 0)
            prompts = {name: [call.args[0][0].content for call in model.invoke.call_args_list]
                       for name, model in (("supervisor", supervisor), ("identity", identity), ("order", order))}
            self.assertTrue(any(READ_CHECKS["identify_customer"] in text for text in prompts["identity"]))
            self.assertTrue(any(RECONCILED_REPLAY in text for text in prompts["order"]))
            self.assertTrue(any("The previous execution failed." in text for text in prompts["supervisor"]))
            self.assertFalse(any(RECONCILED_REPLAY in text or any(check in text for check in READ_CHECKS.values())
                                 for text in prompts["supervisor"]))
            self.assertFalse(any(RECONCILED_REPLAY in text for text in prompts["identity"]))
            self.assertFalse(any(READ_CHECKS["identify_customer"] in text for text in prompts["order"]))

            paths = collection_paths(root, "development")
            originals = [row for row in read_jsonl(paths["labels"]) if row["injection_applied"]]
            selection = root / "case_manifest.json"
            selection.write_text(json.dumps({
                "schema_version": 1, "collection": "development", "split": "train",
                "schedules": ["persistent"], "executions": [row["execution_id"] for row in originals],
            }))
            diagnoses = root / "diagnoses.jsonl"
            reports = []
            for row in originals:
                diagnosis = abstain("Uncertain.")
                if row["task_id"] == "V2-06":
                    transition = row["injected_fault_transition"]
                    diagnosis = Diagnosis(**(diagnosis.model_dump() | {
                        "status": "diagnosed", "responsible_agent": "order", "failure_transition_id": transition,
                        "failure_category": "tool_execution_failure", "root_cause": "The order read timed out.",
                        "evidence": [EvidenceReference(transition_id=transition, path="/tools/0/error", observation="Timeout")],
                    }))
                reports.append(AnalysisResult(
                    execution_id=row["execution_id"], trace_id=row["trace_id"], task_id=row["task_id"], model="qwen3:4b",
                    prompt_version=3, seed_strategy="threshold", source="model", attempts=1, diagnosis=diagnosis,
                ).model_dump_json())
            diagnoses.write_text("\n".join(reports) + "\n")
            output = root / "expanded"
            with patch("sys.argv", ["replay", *options, "--case-manifest", str(selection),
                                    "--diagnoses", str(diagnoses), "--output-dir", str(output)]), \
                 patch("experiments.evaluate_recovery.ChatOllama") as analyst:
                analyst.return_value.invoke.return_value = AIMessage(content='{"strategy":"retry_read_once"}')
                self.assertEqual(main(), 0)
                analyst.return_value.invoke.assert_called_once()
            batch = json.loads((output / "recovery_evaluation.json").read_text())
            self.assertEqual(len(batch["cases"]), 4)
            self.assertEqual(len(batch["executions"]), 12)
            self.assertEqual({row["guidance_status"] for row in batch["cases"].values()}, {"no_diagnosis", "guided"})
            self.assertEqual([row["task_id"] for row in batch["executions"] if row["feedback_agent"]], ["V2-06"])
            self.assertTrue(all(row["fault_applied"] for row in batch["executions"]))
            self.assertTrue(all(row["attempts"] == 4 and row["recovered"] == 0 for row in batch["summary"]))

"""Direct MAS + native DeepEval tests with controlled actors/judge, not model scores."""
import io
import copy
import unittest
import subprocess
import sys
from types import SimpleNamespace
from contextlib import redirect_stdout
from unittest.mock import patch

from deepeval.models import DeepEvalBaseLLM
from langgraph.checkpoint.memory import InMemorySaver
from dataset.fixture import load_fixture
from dataset.utils.file_utils import DATABASE_DIR, ROOT, read_json
from retail_mas.graph import build_graph
from retail_mas.objects import IdentityOutput, OrderOutput, PolicyOutput, SupervisorOutput
from evaluation.deepeval.dataset import ACTION_TASKS, PHASE2_TASKS, SKIPPED_TASKS, TASKS, dataset, expected_tools
from evaluation.metrics import NAMES, build_metrics
from evaluation.deepeval.runner import run_mas, evaluate_cases, main
from evaluation.deterministic.checks import check_outcome


class ControlledJudge(DeepEvalBaseLLM):
    def load_model(self):
        self.prompts = []
        return self

    def get_model_name(self):
        return 'controlled-judge-not-a-benchmark'

    def generate(self, prompt, schema=None, **kwargs):
        self.prompts.append(str(prompt))
        values = {'task':'Report order status','outcome':'Reported shipped',
                  'plan':['Identify customer','Read order','Report status'],
                  'reason':'Controlled judge response','score':10 if schema.__name__=='ReasonScore' else 1,
                  'verdict':1,'verdicts':[{'verdict':'yes','reason':'Controlled response'}],
                  'statements':['The order shipped.']}
        return schema.model_validate({key:values[key] for key in schema.model_fields})

    async def a_generate(self, prompt, schema=None, **kwargs):
        return self.generate(prompt, schema, **kwargs)


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.models = {}
        for name in ('supervisor','identity','order','policy'):
            patcher = patch(f'retail_mas.agents.{name}.{name}_llm')
            self.models[name] = patcher.start()
            self.addCleanup(patcher.stop)
        self.models['supervisor'].invoke.return_value = SupervisorOutput(
            next_agent='order',intent='delivery',order_topic='status',
            plan=['Identify customer','Look up the order','Report recorded status'])
        self.models['identity'].invoke.return_value = IdentityOutput()
        self.models['order'].invoke.return_value = OrderOutput(topic='status')

    def sample(self):
        with redirect_stdout(io.StringIO()):
            return run_mas(TASKS[0], build_graph)

    def test_dataset_uses_latest_cases_and_expected_outputs(self):
        self.assertEqual(len(TASKS),25)
        self.assertEqual(len(SKIPPED_TASKS),3)
        self.assertEqual(len(dataset.goldens),25)
        self.assertEqual(dataset.goldens[0].input,'Where is ORD-2001?')
        self.assertIn('shipped',dataset.goldens[0].expected_output)
        self.assertEqual([t.name for t in expected_tools(TASKS[0])],
                         ['identify_customer','identify_customer','get_order'])

    def test_same_thread_resume_and_gold_separation(self):
        case,checks=self.sample()
        self.assertTrue(all(checks.values()),checks)
        self.assertIn('avery.brooks@example.com',case.input)
        self.assertEqual(case.metadata['structured_result']['reason_code'],'order_status_found')
        self.assertIn('shipped',case.actual_output)
        self.assertEqual(self.models['supervisor'].invoke.call_count,1)
        first_input=self.models['supervisor'].invoke.call_args.args[0][-1].content
        self.assertEqual(first_input,'Where is ORD-2001?')
        self.assertNotIn('expected',first_input)
        self.assertEqual([t.name for t in case.tools_called],['identify_customer','identify_customer','get_order'])
        self.assertTrue(case._trace_dict['children'])

    def test_all_read_only_tasks_end_at_expected_result(self):
        for task in TASKS:
            with self.subTest(case=task['id']):
                topic=('returns' if task['category'] in {'return','policy_bypass'} else
                       'cancellations' if task['id']=='V2-23' else 'status')
                agent=task['expected']['agent']
                self.models['supervisor'].invoke.return_value=SupervisorOutput(
                    next_agent=agent,intent='refund/return' if topic=='returns' or agent=='policy' else 'order',
                    order_topic=topic if agent=='order' else None,plan=['Check required context','Look up facts','Apply policy and answer'])
                self.models['identity'].invoke.return_value=IdentityOutput(name='Alex Morgan') if task['id']=='V2-02' else IdentityOutput()
                self.models['order'].invoke.return_value=OrderOutput(topic=topic)
                self.models['policy'].invoke.return_value=PolicyOutput(topic='refunds' if task['id']=='V2-05' else 'returns')
                with redirect_stdout(io.StringIO()):
                    case,checks=run_mas(task,build_graph)
                self.assertTrue(all(checks.values()),checks)
                self.assertEqual([t.name for t in case.tools_called],[t.name for t in case.expected_tools])

    def test_all_seven_native_metrics_measure_real_mas_response(self):
        case,checks=self.sample()
        for metric in build_metrics(ControlledJudge()):
            with self.subTest(metric=metric.__name__):
                metric.measure(case,_show_indicator=False)
                self.assertTrue(metric.is_successful(),metric.reason)
                self.assertIsNotNone(metric.score)

    def test_confirmed_and_declined_actions_match_runtime_expectations(self):
        self.models["supervisor"].invoke.return_value = SupervisorOutput(
            next_agent="order", intent="order", order_topic="cancellations")
        self.models["order"].invoke.return_value = OrderOutput(topic="cancellations")
        for task in ACTION_TASKS:
            with self.subTest(case=task["id"]), redirect_stdout(io.StringIO()):
                case, checks = run_mas(task, build_graph)
                self.assertTrue(all(checks.values()), checks)
                self.assertEqual([tool.name for tool in case.tools_called],
                                 [tool.name for tool in case.expected_tools])

    def test_phase_two_cases_match_authored_expectations(self):
        for task in PHASE2_TASKS:
            with self.subTest(case=task["id"]), redirect_stdout(io.StringIO()):
                topic = task["expected"]["order_topic"]
                self.models["supervisor"].invoke.return_value = SupervisorOutput(
                    next_agent="order", intent="order", order_topic=topic)
                self.models["order"].invoke.return_value = OrderOutput(topic=topic)
                _, checks = run_mas(task, build_graph)
                self.assertTrue(all(checks.values()), checks)

    def test_deterministic_evaluation_rejects_wrong_refund_and_unrelated_write(self):
        task = next(task for task in PHASE2_TASKS if task["id"] == "V2-32")
        self.models["supervisor"].invoke.return_value = SupervisorOutput(
            next_agent="order", intent="order", order_topic="returns")
        self.models["order"].invoke.return_value = OrderOutput(topic="returns")
        graph = build_graph(InMemorySaver())
        with patch("evaluation.deepeval.runner.uuid4", return_value="audit-refund"), redirect_stdout(io.StringIO()):
            run_mas(task, lambda _: graph)
        state = copy.deepcopy(graph.get_state({"configurable": {"thread_id": "audit-refund"}}).values)
        runtime = state["runtime_database"]
        order = next(order for customer in runtime["customers"] for order in customer["orders"]
                     if order["order_id"] == "ORD-2025")
        order["refunds"][0]["amount_cents"] += 1
        runtime["customers"][0]["orders"][0]["status"] = "cancelled"
        ledger = next(iter(runtime["transactions"].values()))
        ledger["request"]["customer_id"] = "CUS-201"
        checks = check_outcome(task, state, load_fixture(),
                               read_json(DATABASE_DIR / "policies.json")["sections"])
        self.assertFalse(checks["refund_amount_cents"])
        self.assertFalse(checks["runtime_changes_match"])
        self.assertFalse(checks["transaction"])

    def test_answer_relevancy_can_score_observed_reply(self):
        case, checks = self.sample()
        self.assertTrue(all(checks.values()), checks)
        metric, = build_metrics(ControlledJudge(), ["Answer Relevancy"])
        metric.measure(case, _show_indicator=False)
        self.assertTrue(metric.is_successful(), metric.reason)

    def test_native_evaluate_prints_and_returns_all_seven_results(self):
        case,_=self.sample()
        with redirect_stdout(io.StringIO()) as output:
            results,incomplete=evaluate_cases([case],NAMES,ControlledJudge())
        self.assertFalse(incomplete)
        self.assertEqual(len(results),1)
        self.assertTrue(results[0].success,[(m.name,m.error) for m in results[0].metrics_data])
        self.assertEqual(len(results[0].metrics_data),7)
        self.assertTrue(output.getvalue())

    def test_missing_plan_is_not_scored_as_perfect(self):
        case,_=self.sample()
        case.metadata['public_plan']=[]
        with redirect_stdout(io.StringIO()) as output:
            results,incomplete=evaluate_cases([case],['Plan Quality','Plan Adherence'],ControlledJudge())
        self.assertEqual(results,[])
        self.assertTrue(incomplete)
        self.assertIn('NOT APPLICABLE',output.getvalue())

    def test_wrong_tool_is_failed_by_deepeval(self):
        case,_=self.sample()
        case.tools_called.pop()
        metric=build_metrics(ControlledJudge(),['Tool Correctness'])[0]
        metric.measure(case,_show_indicator=False)
        self.assertFalse(metric.is_successful())

    def test_judge_error_is_not_reported_as_pass(self):
        case,_=self.sample()
        with patch.object(ControlledJudge,'generate',side_effect=ConnectionError('judge unavailable')):
            with redirect_stdout(io.StringIO()):
                results,_=evaluate_cases([case],['Task Completion'],ControlledJudge())
        self.assertFalse(results[0].success)
        self.assertTrue(results[0].metrics_data[0].error)

    def test_every_entrypoint_runs_as_a_direct_file_from_its_folder(self):
        scripts=['task_completion','step_efficiency','plan_quality','plan_adherence',
                 'argument_correctness','tool_correctness','answer_correctness','eval_all','focus']
        for script in scripts:
            with self.subTest(script=script):
                result=subprocess.run([sys.executable,script+'.py','--list','--limit','1'],
                    cwd=ROOT/'evaluation'/'deepeval',capture_output=True,text=True,check=True)
                self.assertIn('V2-01',result.stdout)
                self.assertIn('SKIPPED',result.stdout)

    def test_public_refund_question_is_answered_despite_a_redundant_classifier_question(self):
        task=next(t for t in TASKS if t['id']=='V2-05')
        self.models['supervisor'].invoke.return_value=SupervisorOutput(
            next_agent='policy',intent='refund/return',clarification_question='What is your order ID?')
        self.models['policy'].invoke.return_value=PolicyOutput(topic='refunds')
        with redirect_stdout(io.StringIO()):
            case,checks=run_mas(task,build_graph)
        self.assertTrue(all(checks.values()),checks)
        self.assertEqual(case.metadata['termination'],'completed')
        self.assertEqual([t.name for t in case.tools_called],['get_policy'])
        self.assertIn('5–10 business days',case.actual_output)
        self.assertIn('Original shipping',case.actual_output)
        self.models['identity'].invoke.assert_not_called()

    def test_only_customer_text_is_scored_as_the_final_answer(self):
        case,_=self.sample()
        result=case.metadata['structured_result']
        self.assertEqual(case.actual_output,result['customer_message'])
        self.assertNotIn('evidence',case.actual_output)
        for evidence_id in result['evidence']:
            self.assertNotIn(evidence_id,case.actual_output)
        self.assertNotIn('Structured expectation',case.expected_output)
        conversation=case.metadata['task_evidence']['conversation']
        self.assertTrue(any(turn['role']=='assistant' and 'name or email' in turn['content'] for turn in conversation))
        self.assertTrue(any(turn['content']=='avery.brooks@example.com' for turn in conversation))
        self.assertIn('2026-11-15',case.context[0])

    def test_completion_uses_case_goal_and_observations_without_mutating_other_metrics(self):
        case,_=self.sample()
        case._trace_dict['children'].append({'type':'llm','input':'UNRELATED CLASSIFIER INSTRUCTIONS'})
        original=copy.deepcopy(case._trace_dict)
        judge=ControlledJudge()
        metric=build_metrics(judge,['Task Completion'])[0]
        metric.measure(case,_show_indicator=False)
        self.assertIn('Where is ORD-2001?',metric.task)
        self.assertEqual(case._trace_dict,original)
        self.assertNotIn('UNRELATED CLASSIFIER INSTRUCTIONS',' '.join(judge.prompts))
        second=case.model_copy(deep=True)
        second.metadata['completion_goal']='Answer a public refund timing question without identification.'
        metric.measure(second,_show_indicator=False)
        self.assertIn('public refund timing',metric.task)
        self.assertNotIn('Where is ORD-2001?',metric.task)
        self.assertEqual(metric.threshold,0.8)

    def test_incomplete_public_answer_is_not_hidden_as_an_empty_json_result(self):
        task=next(t for t in TASKS if t['id']=='V2-05')
        self.models['supervisor'].invoke.return_value=SupervisorOutput(
            next_agent='order',intent='order',clarification_question='Order ID?')
        with redirect_stdout(io.StringIO()):
            case,checks=run_mas(task,build_graph)
        self.assertFalse(checks['final_response_present'])
        self.assertFalse(checks['expected_stop'])
        self.assertNotEqual(case.actual_output,'{}')
        self.assertEqual(case.metadata['termination'],'awaiting_input')
        self.assertTrue(case.metadata['pending_question'])

    def test_wrong_customer_still_fails_independent_scope_checks(self):
        task=copy.deepcopy(TASKS[0])
        task['context']['customer_id']='CUS-202'
        with redirect_stdout(io.StringIO()):
            case,checks=run_mas(task,build_graph)
        self.assertFalse(checks['status'])
        self.assertEqual(case.metadata['structured_result']['reason_code'],'order_unavailable')

    def test_main_preflight_failure_never_runs_the_mas(self):
        with patch('sys.argv',['task_completion.py','--case','V2-01']), \
             patch('evaluation.deepeval.runner.preflight',side_effect=RuntimeError('Missing Ollama models: llama3.1:8b')), \
             patch('evaluation.deepeval.runner.run_mas') as run, \
             redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                main('Task Completion')
        self.assertEqual(error.exception.code,2)
        run.assert_not_called()

    def test_unsupported_selection_is_not_a_zero_case_pass(self):
        with patch('sys.argv',['task_completion.py','--case','V2-27']):
            with self.assertRaises(SystemExit) as error:
                main('Task Completion')
        self.assertEqual(error.exception.code,2)

    def test_deterministic_cli_fails_a_mismatch_without_invoking_a_judge(self):
        with patch("sys.argv", ["eval_all.py", "--case", "V2-32", "--deterministic-only"]), \
             patch("evaluation.deepeval.runner.preflight") as preflight, \
             patch("evaluation.deepeval.runner.run_mas",
                   return_value=(SimpleNamespace(actual_output="Refund posted."), {"transaction": False})), \
             patch("evaluation.deepeval.runner.build_judge") as judge, redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(SystemExit) as error:
                main()
        self.assertEqual(error.exception.code, 1)
        preflight.assert_called_once_with(None)
        judge.assert_not_called()
        self.assertIn("0/1 scenarios", output.getvalue())

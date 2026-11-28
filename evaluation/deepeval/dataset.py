"""Adapt authored scenarios to DeepEval cases."""
from deepeval.dataset import EvaluationDataset, Golden
from deepeval.test_case import ToolCall

from dataset.scenarios import load_scenario_suite


SUITE = load_scenario_suite()
SCENARIOS = SUITE["scenarios"]
TASKS, ACTION_TASKS, PHASE2_TASKS, SKIPPED_TASKS = [], [], [], []
for scenario in SCENARIOS:
    status = scenario["implementation_status"]
    if status == "requires_recovery":
        SKIPPED_TASKS.append(scenario)
    elif answer := scenario.get("deepeval_answer"):
        target = TASKS if status == "read_only_supported" else ACTION_TASKS
        target.append({**scenario, "expected_output": answer})
    else:
        PHASE2_TASKS.append({
            **scenario,
            "expected_output": " ".join(scenario["expected"]["response_requirements"]),
        })


def expected_tools(task):
    """Independent expected tool sequence; never inferred from the MAS response."""
    return [ToolCall(name=name) for name in task["expected"]["tools"]]


def golden(task):
    return Golden(
        name=task["id"], input=task["messages"][0],
        expected_output=task["expected_output"],
        expected_tools=expected_tools(task),
        additional_metadata={"scenario_id": task["id"], "scripted_replies": task["messages"][1:]},
    )


dataset = EvaluationDataset(goldens=[golden(task) for task in TASKS])

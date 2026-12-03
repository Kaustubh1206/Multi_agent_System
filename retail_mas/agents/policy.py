"""Answer public retail policy questions."""
import re

from langchain_core.messages import SystemMessage

from ..models import specialist_model
from ..objects import AgentResult, PolicyOutput
from ..prompts import PROMPT_VERSION
from ..prompts.policy import policy_system_prompt
from ..state import RetailState
from ..tools.lookup import get_policy
from .common import call_tool, failure, finish, invoke_structured, recovery_prompt


policy_llm = specialist_model.with_structured_output(PolicyOutput).with_config(
    run_name="policy_classification", metadata={"prompt_version": PROMPT_VERSION}
)


def policy_answer(policy, question):
    """Select relevant facts from the retrieved policy, without another generation."""
    text = policy["answer"]
    if policy["version"] != "retail-v2.0":
        return text
    query = question.casefold()
    window_question = any(term in query for term in ("window", "how long", "how many days", "extra time"))
    other_return_facts = any(term in query for term in
                            ("damag", "condition", "packag", "seal", "final", "nonreturn", "payment", "submit", "confirm"))
    if policy["topic"] == "returns" and window_question and not other_return_facts:
        rows = [line for line in text.splitlines() if line.startswith("| ")
                and not line.startswith("| Item category")]
        categories = [name for name in ("electronics", "hygiene", "perishable", "standard") if name in query]
        if categories:
            if "plus" in query or "member" in query:
                categories += ["standard"] if "standard" not in categories else []
            rows = [row for category in categories for row in rows
                    if row.split("|")[1].strip().casefold() == category]
        if rows:
            facts = []
            for row in rows:
                parts = [part.strip() for part in row.strip("|").split("|")]
                if len(parts) == 3:
                    facts.append(f"{parts[0]}: {parts[1]}. Conditions: {parts[2]}.")
            answer = " ".join(facts)
            paragraphs = [" ".join(p.split()) for p in text.split("\n\n")]
            exclusions = next((p for p in paragraphs if p.startswith("Final-sale items")), "")
            answer += " " + " ".join(re.split(r"(?<=[.!?])\s+", exclusions)[:3])
            return answer.strip()
    if policy["topic"] == "refunds" and any(term in query for term in
            ("when", "how long", "arriv", "shipping", "delivery fee", "posting")) and not any(term in query for term in ("how much", "amount", "discount")):
        timing = next((" ".join(p.split()) for p in text.split("\n\n")
                       if p.startswith("Original shipping")), "")
        if timing:
            return timing
    return text


def policy_node(state: RetailState) -> dict:
    events = []
    try:
        request = invoke_structured(policy_llm, [
            SystemMessage(content=recovery_prompt(policy_system_prompt, state, "policy")), *state["messages"],
        ])
        policy = call_tool(get_policy, {"topic": request.topic}, events, state.get("runtime_database"))
        if policy["status"] != "found":
            return finish(AgentResult(
                agent="policy", status="denied", reason_code="policy_not_available",
                customer_message="The current policy covers returns, refunds, and cancellations; it does not answer that question.",
                evidence=[events[-1]["id"]],
            ), events)
        return finish(AgentResult(
            agent="policy", status="completed", reason_code="policy_answered",
            customer_message=policy_answer(policy, state.get("customer_request", "")), references={"policy_version": policy["version"]},
            evidence=[events[-1]["id"]],
        ), events, policy_state={"topic": request.topic, "version": policy["version"]})
    except Exception as exc:
        return failure("policy", exc, events)

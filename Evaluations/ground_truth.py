"""Compare observed results with authored acceptance criteria, without MAS logic."""

from copy import deepcopy
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt, model_validator


class DatabaseChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str
    item_id: str | None = None
    refund_id: str | None = None
    field: str
    before: str | int | None = Field(validation_alias="from")
    to: str | int

    @model_validator(mode="after")
    def validate_target(self):
        if self.item_id and self.refund_id:
            raise ValueError("A change must target the order, an item, or a refund")
        return self


class ExpectedAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["cancel_order", "submit_return", "process_refund"]
    item_id: str | None = None
    quantity: PositiveInt | None = None
    refund_id: str | None = None

    @model_validator(mode="after")
    def validate_target(self):
        if self.type != "cancel_order" and (not self.item_id or self.quantity is None):
            raise ValueError("An item and quantity are required for return and refund actions")
        if self.type == "process_refund" and not self.refund_id:
            raise ValueError("An approved refund ID is required")
        return self


class ExpectedOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent: str
    status: str
    reason_code: str
    response_requirements: list[str]
    intent: list[str]
    order_topic: str | None
    policy_topic: str | None
    eligibility: Literal["eligible", "ineligible", "needs_review", "needs_information"] | None
    action: ExpectedAction | None
    refund_amount_cents: NonNegativeInt
    merchandise_value_cents: NonNegativeInt | None
    database_changes: list[DatabaseChange]
    order_access: Literal["owned", "unavailable", "none"]
    milestones: list[str]
    tools: list[str]

    @model_validator(mode="after")
    def validate_action(self):
        if bool(self.action) != bool(self.database_changes):
            raise ValueError("Only a committed action may declare database changes")
        if (self.refund_amount_cents > 0) != bool(self.action and self.action.type == "process_refund"):
            raise ValueError("A positive posted amount requires an expected refund action")
        return self


def order_records(database):
    return {
        order["order_id"]: (customer["customer_id"], order)
        for customer in database["customers"]
        for order in customer["orders"]
    }


def expected_database(fixture, policy_sections, changes):
    database = {**deepcopy(fixture), "policy_sections": policy_sections}
    orders = order_records(database)
    for change in changes:
        _, record = orders[change.order_id]
        if change.item_id:
            record = next(item for item in record["items"] if item["item_id"] == change.item_id)
        if change.refund_id:
            record = next(refund for refund in record["refunds"] if refund["refund_id"] == change.refund_id)
        if record.get(change.field) != change.before:
            raise ValueError(f"Ground truth starts from an incorrect fixture value for {change.order_id}.{change.field}")
        record[change.field] = change.to
    return database


def posted_total(database):
    return sum(
        refund["amount_cents"]
        for _, order in order_records(database).values()
        for refund in order["refunds"]
        if refund["status"] == "posted"
    )


def observed_milestones(history):
    events = []
    for step in history:
        before, after = step["before"], step["after"]
        if step["node"] == "supervisor" and after["order_id"] is None and after["clarification_question"]:
            events.append("order_id_requested")
        result = after.get("agent_result")
        if result and result != before.get("agent_result"):
            events.append(result["reason_code"])
    return events


def ordered_subsequence(expected, observed):
    seen = iter(observed)
    return all(any(event == milestone for event in seen) for milestone in expected)


def transaction_matches(expected, transactions, executions, result, owner, order_id, reply):
    action = expected.action
    if not action:
        return not transactions and not executions
    if len(transactions) != 1 or len(executions) != 1:
        return False
    operation_id, entry = next(iter(transactions.items()))
    request = {
        "operation_id": operation_id, "action": action.type,
        "customer_id": owner, "order_id": order_id, "item_id": action.item_id,
        "quantity": action.quantity, "refund_id": action.refund_id,
        "amount_cents": expected.refund_amount_cents or None,
    }
    effect = expected.database_changes[0]
    scope = "refund" if effect.refund_id else "item" if effect.item_id else "order"
    change = {"field": f"{scope}.{effect.field}", "before": effect.before, "after": effect.to}
    if effect.refund_id:
        change["refund_id"] = effect.refund_id
    if effect.item_id:
        change["item_id"] = effect.item_id
    receipt = {"status": "completed", "reason_code": expected.reason_code, "order_id": order_id,
               "action": action.type, "operation_id": operation_id, "change": change}
    call = executions[0]
    arguments = call.get("arguments", {})
    return (
        all(entry.get("request", {}).get(key) == value for key, value in request.items())
        and entry.get("result") == receipt
        and arguments.get("proposal") == entry["request"]
        and arguments.get("reply") == reply.strip()
        and call.get("result") == receipt
        and result.get("references", {}).get("operation_id") == operation_id
    )


def check_outcome(task, state, fixture, policy_sections):
    expected = ExpectedOutcome.model_validate(task["expected"])
    result = state.get("agent_result") or {}
    runtime = state.get("runtime_database")
    owner = task["context"]["customer_id"] or task.get("lookup_customer_id")
    order_id = task.get("resolved_order_id") or task["case"]["order_id"]
    calls = state.get("tool_history", [])
    reads = [call for call in calls if call["tool"] in {"get_order", "check_order_eligibility"}]
    executions = [call for call in calls if call["tool"] == "execute_order_action"]
    eligible_calls = [call.get("result") or {} for call in reads if call["tool"] == "check_order_eligibility"]
    eligibility = eligible_calls[-1] if eligible_calls else {}
    history = state.get("execution_history", [])
    checks = {
        "intent": state.get("intent") in expected.intent,
        "order_topic": state.get("order_topic") == expected.order_topic,
        "policy_topic": state.get("policy_state", {}).get("topic") == expected.policy_topic,
        "eligibility": eligibility.get("outcome") == expected.eligibility and (
            expected.eligibility is None or eligibility.get("eligible") is (expected.eligibility == "eligible")
        ),
        "merchandise_value": eligibility.get("merchandise_value_cents") == expected.merchandise_value_cents,
        "tool_sequence": [call["tool"] for call in calls] == expected.tools,
        "milestones": ordered_subsequence(expected.milestones, observed_milestones(history)),
    }
    if owner:
        checks["customer"] = (state.get("verified_user_id") or state.get("identity_state", {}).get("customer_id")) == owner
    if order_id and expected.agent == "order":
        checks["order_retained"] = state.get("order_id") == order_id

    ownership = all(
        call["arguments"].get("customer_id") == owner and call["arguments"].get("order_id") == order_id
        for call in reads
    )
    if expected.order_access == "none":
        checks["order_access"] = not reads
    elif expected.order_access == "unavailable":
        checks["order_access"] = ownership and len(reads) == 1 and reads[0].get("result") == {"status": "unavailable"}
    else:
        fixture_owner, order = order_records(fixture)[order_id]
        lookups = [call for call in reads if call["tool"] == "get_order"]
        checks["order_access"] = bool(lookups) and ownership and owner == fixture_owner and all(
            call.get("result") == {"status": "found", "order": order} for call in lookups
        )

    checks["runtime_changes_match"] = runtime is not None and (
        {key: value for key, value in runtime.items() if key != "transactions"}
        == expected_database(fixture, policy_sections, expected.database_changes)
    )
    checks["refund_amount_cents"] = runtime is not None and posted_total(runtime) - posted_total(fixture) == expected.refund_amount_cents
    transactions = runtime.get("transactions") if runtime is not None else None
    checks["transaction"] = isinstance(transactions, dict) and transaction_matches(
        expected, transactions, executions, result, owner, order_id, task["messages"][-1]
    )
    if expected.action:
        confirmation_step = next((step["sequence"] for step in history if
            (step["after"].get("agent_result") or {}).get("reason_code") == "action_confirmation_required"), None)
        write_steps = [step["sequence"] for step in history if
                       any(call["tool"] == "execute_order_action" for call in step["tool_events"])]
        checks["confirmed_before_write"] = confirmation_step is not None and len(write_steps) == 1 and write_steps[0] > confirmation_step
    return checks

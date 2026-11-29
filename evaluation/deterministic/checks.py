"""Check observed behavior, transactions, and state against authored outcomes."""
from dataset.ground_truth.expected_outcomes import expected_database, order_records, posted_total
from dataset.schemas.scenario import ExpectedOutcome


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


def runtime_outcome(fixture, runtime):
    if runtime is None:
        return None
    before, after = order_records(fixture), order_records(runtime)
    orders = []
    for order_id in sorted(before.keys() | after.keys()):
        original, current = before.get(order_id), after.get(order_id)
        if original != current:
            orders.append({
                "order_id": order_id,
                "before": {"customer_id": original[0], "order": original[1]} if original else None,
                "after": {"customer_id": current[0], "order": current[1]} if current else None,
            })
    return {
        "order_changes": orders,
        "transactions": runtime["transactions"],
        "refund_amount_cents": posted_total(runtime) - posted_total(fixture),
    }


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

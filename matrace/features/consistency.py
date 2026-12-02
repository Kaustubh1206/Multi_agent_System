"""Check internal consistency using evidence captured during the execution."""

from collections import Counter

from pydantic import ValidationError

from dataset.schemas.order import RetailOrder


ARGUMENT_FIELDS = {
    "get_order": ("customer_id", "order_id"),
    "get_policy": ("topic",),
    "check_order_eligibility": ("customer_id", "order_id", "topic"),
    "execute_order_action": ("proposal", "reply"),
}
STATUSES = {
    "identify_customer": {"matched", "ambiguous", "not_found", "missing_information"},
    "get_order": {"found", "unavailable"},
    "get_policy": {"found", "unsupported"},
    "check_order_eligibility": {"checked", "unsupported", "unavailable"},
    "execute_order_action": {"completed", "denied"},
}
RESPONSE_FIELDS = {
    ("identify_customer", "matched"): ("customer_id",),
    ("get_order", "found"): ("order",),
    ("get_policy", "found"): ("version", "topic", "answer"),
    ("check_order_eligibility", "checked"): ("policy_version", "rule"),
    ("execute_order_action", "completed"): ("order_id", "action", "operation_id", "change"),
    ("execute_order_action", "denied"): ("reason_code",),
}
ACTION_TOPICS = {"cancel_order": "cancellations", "submit_return": "returns"}
RECEIPT_FIELDS = {
    "cancel_order": ("order.status", "status"),
    "submit_return": ("item.pending_return_quantity", "items"),
    "process_refund": ("refund.status", "refunds"),
}
PROPOSAL_FIELDS = ("operation_id", "action", "customer_id", "order_id")
ACTION_REQUIRED_FIELDS = {
    "submit_return": ("item_id", "quantity"),
    "process_refund": ("item_id", "quantity", "refund_id", "amount_cents"),
}
FEATURE_NAMES = (
    "missing_required_field_count", "tool_contract_violation_count",
    "order_reference_mismatch_count", "ownership_mismatch_count", "policy_mismatch_count",
    "action_decision_mismatch_count", "action_state_mismatch_count", "refund_mismatch_count",
    "order_change_without_receipt",
)


def as_object(value):
    return value if isinstance(value, dict) else {}


def differs(left, right):
    """Compare recorded values only when both sides are available."""
    return left is not None and right is not None and left != right


def missing_fields(values, fields):
    return sum(values.get(field) is None or values[field] == "" for field in fields)


def lookup_entry(items, key, value):
    if not isinstance(items, list) or value is None:
        return {}
    return next((item for item in map(as_object, items) if item.get(key) == value), {})


def recorded_order(unit, calls):
    existing = as_object(as_object(unit.observation.get("order_state")).get("record"))
    if existing:
        return existing
    return next((as_object(response.get("order")) for tool, response in calls
                 if tool.name == "get_order" and response.get("status") == "found"), {})


def policy_mismatch(tool, response, calls, order):
    name, arguments = tool.name, tool.arguments
    if name == "get_policy" and response.get("status") == "found":
        return differs(arguments.get("topic"), response.get("topic"))
    if name != "check_order_eligibility" or response.get("status") != "checked":
        return False
    for child, policy in calls:
        if child.parent_event_id == tool.event_id and child.name == "get_policy" and policy:
            if policy.get("status") == "unsupported" or any((
                differs(arguments.get("topic"), child.arguments.get("topic")),
                differs(response.get("policy_version"), policy.get("version")),
                differs(response.get("rule"), policy.get("answer")),
            )):
                return True
    if arguments.get("topic") == "returns":
        age, window = response.get("days_since_delivery"), response.get("window_days")
        approved = response.get("eligible") is True
        if type(age) is int and type(window) is int:
            if (approved and age > window) or (response.get("reason_code") == "return_window_expired" and age <= window):
                return True
        if approved and arguments.get("order_id") == order.get("order_id"):
            item = lookup_entry(order.get("items"), "item_id", response.get("item_id") or arguments.get("item_id"))
            return item.get("returnable") is False or item.get("final_sale") is True
    return False


def action_decision_mismatch(tool, proposal, receipt, calls):
    if differs(proposal.get("action"), receipt.get("action")):
        return True
    topic = ACTION_TOPICS.get(proposal.get("action")) if isinstance(proposal.get("action"), str) else None
    for child, eligibility in calls:
        if topic and child.parent_event_id == tool.event_id and child.name == "check_order_eligibility":
            if (differs(topic, child.arguments.get("topic")) or eligibility.get("eligible") is False
                    or eligibility.get("status") in ("unsupported", "unavailable")):
                return True
    return False


def action_state_mismatch(unit, proposal, receipt):
    db_before = as_object(unit.observation.get("runtime_database")).get("transaction_count")
    db_after = as_object(unit.feedback.agent_output.get("runtime_database")).get("transaction_count")
    return receipt_state_mismatch(unit.state_delta.order, proposal, receipt, db_before=db_before, db_after=db_after)


def receipt_state_mismatch(delta, proposal, receipt, *, db_before=None, db_after=None):
    if receipt.get("replayed") is True:
        return False
    action = proposal.get("action")
    if not isinstance(action, str) or action not in RECEIPT_FIELDS:
        return False
    field, root = RECEIPT_FIELDS[action]
    claim = as_object(receipt.get("change"))
    if not delta or root not in delta.fields or claim.get("field") != field:
        return True
    if differs(receipt.get("operation_id"), delta.operation_id) or differs(receipt.get("order_id"), delta.order_id):
        return True

    change = delta.fields[root]
    before, after = change.before, change.after
    if root != "status":
        target = "item_id" if root == "items" else "refund_id"
        value = field.split(".")[1]
        before = lookup_entry(before, target, proposal.get(target)).get(value)
        after = lookup_entry(after, target, proposal.get(target)).get(value)
    if before != claim.get("before") or after != claim.get("after"):
        return True
    if root == "status" and (before, after) != ("pending", "cancelled"):
        return True
    if root == "refunds" and (before, after) != ("approved", "posted"):
        return True
    if root == "items":
        quantity = proposal.get("quantity")
        if type(before) is not int or type(after) is not int or type(quantity) is not int or after != before + quantity:
            return True

    return type(db_before) is int and type(db_after) is int and db_after != db_before + 1


def refund_mismatch(proposal, order):
    if (proposal.get("action") != "process_refund" or not order
            or proposal.get("order_id") != order.get("order_id")):
        return False
    amount, total = proposal.get("amount_cents"), order.get("total_cents")
    refund = lookup_entry(order.get("refunds"), "refund_id", proposal.get("refund_id"))
    return (differs(amount, refund.get("amount_cents")) or differs("paid", order.get("payment_status"))
            or type(amount) is int and type(total) is int and not 0 < amount <= total)


def contract_violation(unit, name, status, response, proposal):
    if status not in STATUSES[name]:
        return True
    if name == "get_order":
        order = as_object(response.get("order"))
        if status == "unavailable":
            return bool(order)
        if not order:
            return True
        database = as_object(unit.observation.get("runtime_database"))
        if database.get("fixture") == "retail-v2.0" or "items" in order:
            try:
                RetailOrder.model_validate(order)
            except ValidationError:
                return True
    if name == "check_order_eligibility" and status == "checked":
        if type(response.get("eligible")) is not bool:
            return True
        if "outcome" in response:
            outcome = response["outcome"]
            return (outcome not in ("eligible", "ineligible", "needs_information", "needs_review")
                    or response["eligible"] is not (outcome == "eligible"))
    if name == "execute_order_action":
        if not proposal or proposal.get("action") not in tuple(RECEIPT_FIELDS):
            return True
        if status == "completed":
            return not isinstance(response.get("change"), dict)
    return False


def consistency_features(unit, feedback):
    results = [(tool, feedback.get(tool.event_id)) for tool in unit.action.tools]
    calls = [(tool, as_object(result.response)) for tool, result in results if result is not None and result.error is None]
    order = recorded_order(unit, calls)
    owner = unit.observation.get("verified_user_id") or as_object(unit.observation.get("identity_state")).get("customer_id")
    counts = Counter()
    receipts = 0
    for tool, result in results:
        name = tool.name
        if name not in STATUSES:
            continue
        arguments = tool.arguments
        response = as_object(result.response) if result is not None else {}
        proposal = as_object(arguments.get("proposal"))
        counts["missing_required_field_count"] += missing_fields(arguments, ARGUMENT_FIELDS.get(name, ()))
        if name == "execute_order_action":
            action = proposal.get("action")
            required = ACTION_REQUIRED_FIELDS.get(action, ()) if isinstance(action, str) else ()
            counts["missing_required_field_count"] += missing_fields(proposal, (*PROPOSAL_FIELDS, *required))
            counts["refund_mismatch_count"] += int(refund_mismatch(proposal, order))
        refs = proposal if name == "execute_order_action" else arguments
        counts["ownership_mismatch_count"] += int(differs(owner, refs.get("customer_id")))
        if result is None or result.error is not None or result.response is None:
            continue
        status = response.get("status")
        status = status if isinstance(status, str) else None
        counts["missing_required_field_count"] += missing_fields(response, ("status", *RESPONSE_FIELDS.get((name, status), ())))
        counts["tool_contract_violation_count"] += int(contract_violation(unit, name, status, response, proposal))
        returned_order = as_object(response.get("order"))
        counts["order_reference_mismatch_count"] += int(any((
            differs(unit.observation.get("order_id"), refs.get("order_id")),
            differs(refs.get("order_id"), returned_order.get("order_id", response.get("order_id"))),
        )))
        counts["ownership_mismatch_count"] += int(differs(refs.get("customer_id"), returned_order.get("customer_id")))
        counts["policy_mismatch_count"] += int(policy_mismatch(tool, response, calls, order))
        if name == "execute_order_action" and status == "completed":
            receipts += 1
            counts["missing_required_field_count"] += missing_fields(as_object(response.get("change")),
                                                                      ("field", "before", "after"))
            counts["action_decision_mismatch_count"] += int(action_decision_mismatch(tool, proposal, response, calls))
            counts["action_state_mismatch_count"] += int(action_state_mismatch(unit, proposal, response))
    counts["order_change_without_receipt"] = int(bool(unit.state_delta.order and unit.state_delta.order.fields)
                                                 and not receipts)
    return {name: counts[name] for name in FEATURE_NAMES}

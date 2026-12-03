"""Handle private orders, return eligibility, and confirmed actions."""
import json
import re
from copy import deepcopy
from uuid import uuid4

from langchain_core.messages import HumanMessage, SystemMessage

from ..models import specialist_model
from ..objects import AgentResult, OrderOutput
from ..prompts import PROMPT_VERSION
from ..prompts.order import order_system_prompt
from ..state import RetailState
from ..tools.eligibility import check_order_eligibility
from ..tools.lookup import get_order, owned_order
from ..tools.order_actions import PendingAction, approved_refund, confirmation_choice, execute_order_action, requested_action
from .common import EMAIL, call_tool, customer_id, failure, finish, invoke_structured, recovery_prompt


order_llm = specialist_model.with_structured_output(OrderOutput).with_config(
    run_name="order_classification", metadata={"prompt_version": PROMPT_VERSION}
)

REFUND_ID = re.compile(r"\bREF-\d+\b", re.IGNORECASE)


def active_human_texts(state, original_request):
    messages = [m.content for m in state["messages"] if isinstance(m, HumanMessage) and isinstance(m.content, str)]
    start = next((i for i in range(len(messages) - 1, -1, -1) if messages[i] == original_request), 0)
    return messages[start:]


def return_inputs(order, texts):
    """Read explicit selectors/condition answers; never guess a multi-item target."""
    inputs = {}
    for text in texts:
        if match := re.search(r"\bITEM-\d+(?:-[A-Z])?\b", text, re.I):
            inputs["item_id"] = match.group().upper()
        else:
            named = [i for i in order["items"] if i["product_name"].casefold() in text.casefold()]
            if len(named) == 1:
                inputs["item_id"] = named[0]["item_id"]
        if match := re.search(r"\b(?:return|quantity|qty)\s*:?\s*(\d+)\b|\b(\d+)\s+units?\b", text, re.I):
            inputs["quantity"] = int(match.group(1) or match.group(2))
        # An email's local part is not an item-condition declaration.
        text = EMAIL.sub("", text).casefold()
        if re.search(r"\bdamaged\b", text) and not re.search(r"\bnot damaged\b", text):
            inputs["condition"] = "damaged"
        elif re.search(r"\bnot unused\b", text):
            inputs["condition"] = "used"
        elif re.search(r"\bunused\b|\bnot used\b", text):
            inputs["condition"] = "unused"
        elif re.search(r"\btried on\b", text):
            inputs["condition"] = "tried_on"
        elif re.search(r"\bused\b", text):
            inputs["condition"] = "used"
        if re.search(r"\b(?:no|without|not in|not with) (?:the )?original packaging\b", text):
            inputs["packaging"] = False
        elif "original packaging" in text:
            inputs["packaging"] = True
        if re.search(r"\b(?:unsealed|opened)\b", text):
            inputs["seal"] = "opened"
        elif re.search(r"\b(?:sealed|unopened)\b", text):
            inputs["seal"] = "sealed"
    return inputs


def order_status_message(order_id, order):
    if "items" not in order:
        return f"Order {order_id} ({order['product']}) is {order['status']}."
    message = f"Order {order_id} is {order['status']}."
    if order['status'] == 'cancelled':
        return message
    for item in order["items"]:
        message += f" {item['item_id']} ({item['product_name']}) is {item['fulfillment_status']}."
        if item["delivered_on"]:
            message += f" Delivered on {item['delivered_on']}."
    for shipment in order["shipments"]:
        message += f" Shipment {shipment['shipment_id']}: {shipment['tracking_status']}."
        if shipment.get("estimated_delivery_on"):
            message += f" Recorded delivery estimate: {shipment['estimated_delivery_on']} (not a guarantee)."
    return message


def request_confirmation(action, events, references, order_state, explanation=""):
    question = f"{explanation} Confirm that you want me to {action.description()}. Reply yes or no.".strip()
    return finish(AgentResult(
        agent="order", status="needs_information", reason_code="action_confirmation_required",
        customer_message=question, question=question,
        references=references, evidence=[event["id"] for event in events],
    ), events, order_state=order_state, pending_action=action.model_dump())


def resolve_confirmation(state, references, events):
    action = PendingAction.model_validate(state["pending_action"])
    order_state = state.get("order_state", {})
    if (action.customer_id, action.order_id) != (references["customer_id"], references["order_id"]):
        return finish(AgentResult(
            agent="order", status="denied", reason_code="action_context_changed",
            customer_message="The confirmed action no longer matches this customer and order.",
        ), pending_action=None)
    reply = state["messages"][-1].content
    choice = confirmation_choice(reply, action)
    if choice == "clarify":
        return request_confirmation(action, events, references, order_state)
    if choice == "declined":
        return finish(AgentResult(
            agent="order", status="completed", reason_code="action_declined",
            customer_message="I left the order unchanged.", references=references,
        ), pending_action=None)

    # Publish the copy only after a successful tool result. Earlier checkpoints and
    # evidence retain their original values.
    database = deepcopy(state["runtime_database"])
    result = call_tool(execute_order_action, {"proposal": action.model_dump(), "reply": reply},
                       events, database, writes_database=True)
    if result["status"] != "completed":
        return finish(AgentResult(
            agent="order", status="denied", reason_code=result["reason_code"],
            customer_message=result.get("explanation") or "The action no longer meets the requirements. No change was made.",
            references=references, evidence=[events[-1]["id"]],
        ), events, pending_action=None)

    messages = {
        "cancel_order": f"Order {action.order_id} was cancelled in this simulation. No refund was issued.",
        "submit_return": f"A return for {action.quantity} unit(s) of {action.item_id} was submitted and is pending. No refund was issued.",
        "process_refund": f"Approved refund {action.refund_id} was posted to the original payment method in this simulation.",
    }
    record = owned_order(database, action.customer_id, action.order_id)
    return finish(AgentResult(
        agent="order", status="completed", reason_code=result["reason_code"],
        customer_message=messages[action.action], references={**references, "operation_id": action.operation_id},
        evidence=[events[-1]["id"]],
    ), events, pending_action=None, runtime_database=database,
        order_state={**order_state, "record": deepcopy(record), "execution": result})


def propose_refund(order, texts, events, references, order_state):
    refund_id = next((match.group().upper() for text in reversed(texts) if (match := REFUND_ID.search(text))), None)
    if not refund_id:
        question = "What is the approved refund ID?"
        return finish(AgentResult(
            agent="order", status="needs_information", reason_code="refund_id_required",
            customer_message=question, question=question, references=references,
            evidence=[event["id"] for event in events],
        ), events, order_state=order_state)
    refund, reason = approved_refund(order, refund_id)
    if reason:
        return finish(AgentResult(
            agent="order", status="denied", reason_code=reason,
            customer_message=("That refund is already posted." if reason == "refund_already_posted"
                              else "No approved refund for that ID is available to process."),
            references=references, evidence=[event["id"] for event in events],
        ), events, order_state=order_state)
    action = PendingAction(operation_id=str(uuid4()), action="process_refund", **references, refund_id=refund_id,
                           item_id=refund["item_id"], quantity=refund["quantity"], amount_cents=refund["amount_cents"])
    return request_confirmation(action, events, references, order_state)


def order_node(state: RetailState) -> dict:
    events = []
    owner = customer_id(state)
    order_id = state.get("order_id")
    if not owner or not order_id:
        question = ("Please provide your full name or email address." if not owner
                    else "What is your order ID?")
        return finish(AgentResult(
            agent="order", status="needs_information", reason_code="missing_order_context",
            customer_message=question, question=question,
        ))
    references = {"customer_id": owner, "order_id": order_id}
    try:
        if state.get("pending_action"):
            return resolve_confirmation(state, references, events)
        database = state.get("runtime_database")
        original_request = state.get("customer_request") or next(
            (message.content for message in state["messages"] if isinstance(message, HumanMessage)), ""
        )
        action_requested = requested_action(original_request)
        assigned_topic = state.get("order_topic")
        topic_source = "supervisor"
        if assigned_topic is None:
            # Compatibility with older checkpoints that stored only the broad intent.
            assigned_topic = {"order": "status", "delivery": "status", "refund/return": "returns"}.get(state.get("intent"))
            topic_source = "supervisor_intent"
        context = {"original_request": original_request, "assigned_topic": assigned_topic,
                   "order_id": order_id}
        request = invoke_structured(order_llm, [
            SystemMessage(content=recovery_prompt(order_system_prompt, state, "order") + "\nAssigned task: " + json.dumps(context)),
            HumanMessage(content=original_request),
        ])
        # Clarification answers and a smaller model's classification cannot change
        # the saved task. Preserve its proposed topic so disagreements remain visible.
        topic = assigned_topic or request.topic
        order_state = {"topic": topic, "model_topic": request.topic,
                       "topic_source": topic_source if assigned_topic else "order_model", "record": {}}
        if topic == "unsupported":
            return finish(AgentResult(
                agent="order", status="denied", reason_code="unsupported_order_request",
                customer_message="I can check order status and return or cancellation eligibility, but cannot access refund-payment status or perform actions.",
            ), order_state=order_state)
        lookup = call_tool(get_order, references, events, database)
        if lookup["status"] != "found":
            return finish(AgentResult(
                agent="order", status="denied", reason_code="order_unavailable",
                customer_message="This order is unavailable for the identified customer.",
                references=references, evidence=[events[-1]["id"]],
            ), events, order_state=order_state)
        order = lookup["order"]
        if action_requested == "process_refund":
            return propose_refund(order, active_human_texts(state, original_request), events, references,
                                  {**order_state, "record": order})
        status, reason = "completed", "partial_shipment" if order["status"] == "partially_shipped" else "order_status_found"
        if topic == "status":
            message = order_status_message(order_id, order)
        else:
            selectors = return_inputs(order, active_human_texts(state, original_request)) if topic == "returns" and "items" in order else {}
            eligibility = call_tool(check_order_eligibility,
                                    {**references, "topic": topic, **selectors}, events, database)
            if eligibility["status"] != "checked":
                raise ValueError("Eligibility lookup did not complete")
            references["policy_version"] = eligibility["policy_version"]
            if database and database.get("policy_version") == "retail-v2.0" and eligibility["eligible"] and (
                action_requested == "cancel_order"
                or (action_requested == "submit_return" and "item_id" in eligibility)
            ):
                action = PendingAction(
                    operation_id=str(uuid4()), action=action_requested, customer_id=owner, order_id=order_id,
                    item_id=eligibility.get("item_id"), quantity=eligibility.get("quantity"),
                    condition=selectors.get("condition"), packaging=selectors.get("packaging"),
                    seal=selectors.get("seal"),
                )
                return request_confirmation(
                    action, events, references, {**order_state, "record": order, "eligibility": eligibility},
                    eligibility.get("explanation") or eligibility["rule"],
                )
            if "outcome" in eligibility:
                status = {"eligible": "completed", "ineligible": "denied",
                          "needs_information": "needs_information", "needs_review": "needs_review"}[eligibility["outcome"]]
                if "item_id" in selectors:
                    references["item_id"] = selectors["item_id"]
                return finish(AgentResult(
                    agent="order", status=status, reason_code=eligibility["reason_code"],
                    customer_message=eligibility["explanation"], question=eligibility.get("question"),
                    references=references, evidence=[event["id"] for event in events],
                ), events, order_state={**order_state, "record": order, "eligibility": eligibility})
            allowed = eligibility["eligible"]
            status = "completed" if allowed else "denied"
            reason = "return_eligible" if allowed else "return_not_eligible"
            if topic == "returns":
                age = eligibility["days_since_delivery"]
                if age is not None and age > 30:
                    reason = "return_window_expired"
                detail = f" It was delivered {age} days ago." if age is not None else " It has not been delivered."
                message = f"Order {order_id} is {'eligible' if allowed else 'not eligible'} for return." + detail
                message += " " + eligibility["rule"] + " No return has been requested."
            else:
                reason = "cancellation_eligible" if allowed else "cancellation_not_eligible"
                message = f"Order {order_id} {'can' if allowed else 'cannot'} be cancelled under the policy."
                message += " " + eligibility["rule"] + " No cancellation has been performed."
        return finish(AgentResult(
            agent="order", status=status, reason_code=reason, customer_message=message,
            references=references, evidence=[event["id"] for event in events],
        ), events, order_state={**order_state, "record": order})
    except Exception as exc:
        return {**failure("order", exc, events), "pending_action": None}

import json
import re
from copy import deepcopy
from datetime import date, datetime, timezone
from time import perf_counter
from uuid import uuid4

from langchain_core.tools import tool
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt
from pydantic import ValidationError

from .actions import PendingAction, apply_confirmed_action, approved_refund, confirmation_choice, requested_action
from .models import specialist_model, supervisor_model
from .objects import AgentResult, IdentityOutput, OrderOutput, PolicyOutput, SupervisorOutput
from .prompts import (identity_system_prompt, order_system_prompt,
                      policy_system_prompt, supervisor_system_prompt, PROMPT_VERSION)
from .state import RetailState
from . import tools as retail_tools
from .tools import get_order, get_policy, identify_customer


supervisor_llm = supervisor_model.with_structured_output(SupervisorOutput).with_config(
    run_name="supervisor_decision", metadata={"prompt_version": PROMPT_VERSION}
)
identity_llm = specialist_model.with_structured_output(IdentityOutput).with_config(
    run_name="identity_extraction", metadata={"prompt_version": PROMPT_VERSION}
)
order_llm = specialist_model.with_structured_output(OrderOutput).with_config(
    run_name="order_classification", metadata={"prompt_version": PROMPT_VERSION}
)
policy_llm = specialist_model.with_structured_output(PolicyOutput).with_config(
    run_name="policy_classification", metadata={"prompt_version": PROMPT_VERSION}
)


def call_tool(tool, arguments, events, database=None):
    """Native tool spans plus a compact state record linked to the agent result."""
    event = {"id": str(uuid4()), "tool": tool.name, "arguments": arguments,
             "started_at": datetime.now(timezone.utc).isoformat()}
    started = perf_counter()
    events.append(event)
    try:
        config = {"metadata": {"evidence_id": event["id"]}}
        if database is not None:
            config["configurable"] = {"retail_database": database}
        event["result"] = tool.invoke(arguments, config=config)
        return event["result"]
    except Exception as exc:
        event["error"] = type(exc).__name__
        event["error_message"] = str(exc)
        raise
    finally:
        event["duration_ms"] = round((perf_counter() - started) * 1000, 3)


def finish(result: AgentResult, events=None, **updates):
    events = events or []
    data = result.model_dump()
    return {
        "agent_result": data,
        "agent_history": [data],
        "tool_history": events,
        "messages": [AIMessage(content=result.customer_message)],
        "clarification_question": result.question,
        "pending_agent": result.agent if result.status == "needs_information" else None,
        **updates,
    }


def failure(agent, exc, events):
    reason = "model_error"
    if events and "error" in events[-1]:
        reason = "tool_error"
    elif isinstance(exc, (ValidationError, OutputParserException)):
        reason = "invalid_model_output"
    return finish(AgentResult(
        agent=agent, status="failed", reason_code=reason,
        customer_message="I could not complete this step. Please try again later.",
        evidence=[event["id"] for event in events], error=type(exc).__name__,
    ), events)


def customer_id(state):
    return state.get("verified_user_id") or state.get("identity_state", {}).get("customer_id")


ORDER_ID = re.compile(r"\bORD-\d+\b", re.IGNORECASE)
EMAIL = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.IGNORECASE)
REFUND_ID = re.compile(r"\bREF-\d+\b", re.IGNORECASE)


def latest_order_id(messages):
    # Only human text supplies identifiers; assistant/model text is not evidence.
    for message in reversed(messages):
        if isinstance(message, HumanMessage) and isinstance(message.content, str):
            if match := ORDER_ID.search(message.content):
                return match.group().upper()
    return None


def supervisor_node(state: RetailState) -> dict:
    new_messages = []
    if question := state.get("clarification_question"):
        reply = interrupt({"question": question})
        if not isinstance(reply, str) or not reply.strip():
            raise ValueError("Resume with a non-empty human reply string.")
        new_messages.append(HumanMessage(content=reply.strip()))

    messages = [*state["messages"], *new_messages]
    order_id = (state["order_id"] if new_messages and state.get("pending_action")
                else latest_order_id(messages) or state.get("order_id"))
    pending = state.get("pending_agent")
    previous_result = state.get("agent_result") or {}
    if not pending and previous_result.get("status") == "needs_information":
        pending = previous_result["agent"]  # Also resume checkpoints made before this field existed.
    if new_messages and pending:
        # A name/email/order-ID answer belongs to the saved task, not a new intent.
        decision = {"plan": state.get("plan", []), "intent": state.get("intent"), "next_agent": state["next_agent"],
                    "order_id": order_id, "user_id": state.get("user_id"),
                    "customer_request": state.get("customer_request", ""),
                    "order_topic": state.get("order_topic"), "clarification_question": None}
        return {**decision, "messages": new_messages, "agent_result": None,
                "pending_agent": pending, "supervisor_history": [{**decision, "source": "human_resume", "resume_agent": pending}]}

    context = {"order_id": order_id, "user_id": state.get("user_id"),
               "identified_customer_id": customer_id(state)}
    try:
        response = supervisor_llm.invoke([
            SystemMessage(content=supervisor_system_prompt + "\nKnown state: " + json.dumps(context)),
            *messages,
        ])
    except Exception as exc:
        update = failure("supervisor", exc, [])
        update["messages"] = new_messages + update["messages"]
        return {**update, "order_id": order_id, "pending_action": None}

    decision = response.model_dump()
    decision["customer_request"] = next((message.content for message in reversed(messages)
                                         if isinstance(message, HumanMessage)), "")
    # Preserve explicit identifiers even if the classifier omits/hallucinates them.
    decision["order_id"] = order_id
    decision["user_id"] = response.user_id or state.get("user_id")
    action = requested_action(decision["customer_request"])
    if action:
        decision["next_agent"] = "order"
        decision["order_topic"] = "cancellations" if action == "cancel_order" else "returns"
    if response.intent == "unsupported" and not action:
        update = finish(AgentResult(
            agent="supervisor", status="denied", reason_code="unsupported_request",
            customer_message="I can help with retail identity, order, and policy questions.",
        ))
        update["messages"] = new_messages + update["messages"]
        return {**decision, **update, "pending_action": None, "supervisor_history": [decision]}
    if response.intent in {"order", "delivery"} and response.next_agent != "policy":
        decision["next_agent"] = "order"
    if decision["next_agent"] == "order":
        if decision["order_topic"] is None:
            decision["order_topic"] = {"order": "status", "delivery": "status",
                                       "refund/return": "returns"}.get(response.intent)
        # Required fields are checked in code, not in a model-generated question.
        decision["clarification_question"] = None if order_id else "What is your order ID?"
        pending = "order" if not order_id else None
    else:
        decision["order_topic"] = None
        pending = None
        if decision["next_agent"] == "policy":
            # All public policy topics are answerable without identifiers.
            decision["clarification_question"] = None
    if decision["clarification_question"]:
        new_messages.append(AIMessage(content=decision["clarification_question"]))
    return {**decision, "messages": new_messages, "agent_result": None, "pending_action": None,
            "pending_agent": pending, "supervisor_history": [decision]}


def identity_node(state: RetailState) -> dict:
    events = []
    try:
        human_messages = [message for message in state["messages"]
                          if isinstance(message, HumanMessage) and isinstance(message.content, str)]
        # A correction replaces earlier lookup inputs instead of combining stale data.
        inputs = human_messages[-1:] if state.get("pending_agent") == "identity" else human_messages
        email_message = next((message for message in reversed(inputs) if EMAIL.search(message.content)), None)
        email = EMAIL.search(email_message.content).group() if email_message else None
        if email_message and EMAIL.fullmatch(email_message.content.strip(" <>")):
            identity = {"name": None, "email": email}
        else:
            lookup = identity_llm.invoke([
                SystemMessage(content=identity_system_prompt), *inputs,
            ])
            # Explicit email wins over omitted/mistyped model extraction. A model
            # name must occur in the input, and alongside that email if both exist.
            name_sources = [email_message] if email_message else inputs
            name = lookup.name
            if not name or not any(name.casefold() in message.content.casefold() for message in name_sources):
                name = None
            identity = {"name": name, "email": email}
        found = call_tool(identify_customer, identity, events, state.get("runtime_database"))
        if found["status"] != "matched":
            question = ("Please provide your full name or email address."
                        if found["status"] == "missing_information" else
                        "I could not identify a unique customer. Please provide your email or correct full name.")
            return finish(AgentResult(
                agent="identity", status="needs_information", reason_code=found["status"],
                customer_message=question, question=question, evidence=[events[-1]["id"]],
            ), events, identity_state={**identity, "customer_id": None})
        return finish(AgentResult(
            agent="identity", status="completed", reason_code="customer_identified",
            customer_message="I found your customer record.",
            references={"customer_id": found["customer_id"]}, evidence=[events[-1]["id"]],
        ), events, identity_state={**identity, "customer_id": found["customer_id"]})
    except Exception as exc:
        return failure("identity", exc, events)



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


def order_return_decision(order, item_id, quantity, today, condition=None, packaging=None, seal=None):
    def outcome(kind, reason, message, question=None, **details):
        return {"outcome": kind, "reason_code": reason, "explanation": message,
                "question": question, "eligible": kind == "eligible", **details}

    items = order["items"]
    if not item_id and len(items) > 1:
        choices = "; ".join(f"{i['item_id']} ({i['product_name']})" for i in items)
        question = f"Which item would you like to return? {choices}"
        return outcome("needs_information", "item_required", question, question)
    item = next((i for i in items if i["item_id"] == item_id), None) if item_id else items[0]
    if not item:
        return outcome("ineligible", "item_unavailable", "That item is unavailable in this order.")
    if not item["delivered_on"] or item["fulfillment_status"] != "delivered":
        return outcome("ineligible", "item_not_delivered", "This item has not been delivered, so it cannot be returned yet.")
    if order["payment_status"] != "paid":
        return outcome("ineligible", "payment_not_captured", "The order has no captured payment available for this return.")
    available = item["quantity"] - item["returned_quantity"] - item["pending_return_quantity"]
    if available <= 0:
        return outcome("ineligible", "return_already_requested", f"{item['returned_quantity']} unit(s) are already returned and {item['pending_return_quantity']} are pending return. No units remain for another request; no duplicate return can be requested.")
    if quantity is None and available > 1:
        question = f"How many units of {item['item_id']} would you like to return? {available} are available."
        return outcome("needs_information", "quantity_required", question, question)
    quantity = 1 if quantity is None else quantity
    if quantity < 1 or quantity > available:
        return outcome("ineligible", "invalid_return_quantity", f"Choose between 1 and {available} available units.")
    age = (today - date.fromisoformat(item["delivered_on"])).days
    if age < 0:
        raise ValueError("An item delivery date is in the future")
    # A damage claim may require review; it never converts directly to approval.
    actual_condition = (condition if item["condition"] == "unknown" or condition in {"damaged", "used", "tried_on"}
                        else item["condition"]) or item["condition"]
    if actual_condition == "damaged":
        reported = date.fromisoformat(item["damage_reported_on"]) if item["damage_reported_on"] else today
        report_age = (reported - date.fromisoformat(item["delivered_on"])).days
        if 0 <= report_age <= 7:
            return outcome("needs_review", "damage_review_required",
                           f"Damage was reported {report_age} days after delivery, within the 7-day review window. "
                           "This requires human review, including for perishable or final-sale goods. "
                           "No review case has been submitted and no return or refund has been approved.",
                           days_since_delivery=age, policy_rules=["P6"])
        return outcome("ineligible", "damage_report_window_expired",
                       "The 7-day damage-review exception has expired. Discretionary assistance may be requested, but no exception or refund is promised.")
    if item["final_sale"] or not item["returnable"] or item["category"] == "perishable":
        reason = "final_sale" if item["final_sale"] else "item_not_returnable"
        explanation = ("This item is marked final sale, so it is excluded from change-of-mind returns."
                       if item["final_sale"] else "This item is marked nonreturnable or is perishable, so it is excluded from change-of-mind returns.")
        return outcome("ineligible", reason, explanation)
    window = {"standard": 45 if order["membership_at_purchase"] == "plus" else 30,
              "electronics": 14, "hygiene": 30}[item["category"]]
    category = item["category"]
    rule_explanation = (f"Standard-category items use membership at purchase ({order['membership_at_purchase']}); later membership changes do not extend that window."
                        if category == "standard" else
                        "Electronics have a 14-day window for every membership tier."
                        if category == "electronics" else
                        "Hygiene items must be unused and sealed and have a 30-day window.")
    if age > window:
        return outcome("ineligible", "return_window_expired",
                       f"This item was delivered {age} days ago, outside its {window}-day return window. " + rule_explanation)
    actual_packaging = False if packaging is False else (packaging if item["original_packaging"] is None else item["original_packaging"])
    actual_seal = "opened" if seal == "opened" else (seal if item["seal"] == "unknown" else item["seal"])
    if actual_condition == "unknown" or actual_packaging is None or (item["category"] == "hygiene" and actual_seal == "unknown"):
        question = ("Is the item unused or only tried on, with its original packaging?"
                    if category == "standard" else "Is the item unused and in its original packaging?")
        if category == "hygiene":
            question += " Is it still sealed?"
        return outcome("needs_information", "item_condition_required", question, question)
    if item["category"] == "hygiene" and actual_seal != "sealed":
        return outcome("ineligible", "opened_hygiene_item", "Opened hygiene items cannot be returned for change of mind.")
    acceptable = {"unused", "tried_on"} if item["category"] == "standard" else {"unused"}
    if actual_condition not in acceptable or not actual_packaging:
        return outcome("ineligible", "item_condition_ineligible", "The item's condition or packaging does not meet the return policy.")
    value = item["line_total_cents"] * quantity
    details = {"item_id": item["item_id"], "quantity": quantity, "days_since_delivery": age,
               "window_days": window, "policy_rules": ["P4", "P5"]}
    if value % item["quantity"] == 0:
        details["merchandise_value_cents"] = value // item["quantity"]
    value_note = ""
    if "merchandise_value_cents" in details:
        cents = details["merchandise_value_cents"]
        value_note = f" Paid merchandise value: USD {cents // 100}.{cents % 100:02d} before applicable tax; this is not an approved refund."
    return outcome("eligible", "return_eligible",
                   f"{quantity} unit(s) of {item['item_id']} are eligible: delivered {age} days ago, "
                   f"within the {window}-day window. {rule_explanation} "
                   f"{available} unit(s) remain available after earlier returns or requests. "
                   "Explicit confirmation is required before submission. "
                   "No return has been requested or refund issued." + value_note, **details)


@tool
def check_order_eligibility(customer_id: str, order_id: str, topic: str,
                            item_id: str | None = None, quantity: int | None = None,
                            condition: str | None = None, packaging: bool | None = None,
                            seal: str | None = None, config: RunnableConfig = None) -> dict:
    """Check returns/cancellation rules against the dataset clock and an authorized order."""
    # Recheck authorization here instead of trusting a model-supplied order record.
    database = retail_tools.runtime_database(config)
    order = retail_tools.owned_order(database, customer_id, order_id)
    if order is None:
        return {"status": "unavailable"}
    policy = get_policy.func(topic, {"configurable": {"retail_database": database}})
    if policy["status"] != "found":
        return {"status": "unsupported"}
    result = {"status": "checked", "policy_version": policy["version"], "rule": policy["answer"]}
    if "items" in order:
        today = date.fromisoformat(database["evaluation_date"])
        result["evaluation_date"] = today.isoformat()
        if topic == "returns":
            result.update(order_return_decision(order, item_id, quantity, today, condition, packaging, seal))
        elif topic == "cancellations":
            allowed = order["status"] == "pending"
            result.update(eligible=allowed, outcome="eligible" if allowed else "ineligible",
                          reason_code="cancellation_eligible" if allowed else "order_not_cancellable",
                          explanation=f"Order {order_id} is {order['status']}. " +
                          ("It is eligible for cancellation after explicit confirmation. " if allowed else "It cannot be cancelled through this flow. ") +
                          "No cancellation or refund has been performed.")
        return result
    if topic == "returns":
        today = date.fromisoformat(database["evaluation_date"])
        age = ((today - date.fromisoformat(order["delivered_on"])).days
               if order["delivered_on"] else None)
        eligible = order["status"] == "delivered" and order["returnable"] and age is not None and 0 <= age <= 30
        result.update(eligible=eligible, days_since_delivery=age, evaluation_date=today.isoformat())
    elif topic == "cancellations":
        result.update(eligible=order["status"] == "pending")
    return result


@tool
def execute_order_action(proposal: dict, reply: str, config: RunnableConfig) -> dict:
    """Apply one explicitly confirmed action to the order node's private working copy."""
    action = PendingAction.model_validate(proposal)
    if confirmation_choice(reply, action) != "confirmed":
        return {"status": "denied", "reason_code": "confirmation_required"}
    database = config["configurable"]["retail_database"]
    prior = database["transactions"].get(action.operation_id)
    if prior:
        if prior["request"] != action.model_dump():
            return {"status": "denied", "reason_code": "operation_conflict"}
        return {**prior["result"], "replayed": True}
    eligibility = {}
    if action.action != "process_refund":
        topic = "cancellations" if action.action == "cancel_order" else "returns"
        eligibility = check_order_eligibility.func(
            action.customer_id, action.order_id, topic, action.item_id, action.quantity,
            action.condition, action.packaging, action.seal, config)
    return apply_confirmed_action(database, action, eligibility)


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
    result = call_tool(execute_order_action, {"proposal": action.model_dump(), "reply": reply}, events, database)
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
    record = retail_tools.owned_order(database, action.customer_id, action.order_id)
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
        request = order_llm.invoke([
            SystemMessage(content=order_system_prompt + "\nAssigned task: " + json.dumps(context)),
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
        request = policy_llm.invoke([
            SystemMessage(content=policy_system_prompt), *state["messages"],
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

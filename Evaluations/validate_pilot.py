"""Validate authored pilot specifications offline, without running the MAS."""

import json
import re
from collections import Counter
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .contracts import PilotPlan, RetailFixture, RetailPolicies, ScenarioSuite
from .ground_truth import DatabaseChange, expected_database, order_records, posted_total


DATA = Path(__file__).resolve().parents[1] / "evaluation" / "retail-v2"


def require(condition, source, explanation):
    if not condition:
        raise ValueError(f"{source}: {explanation}")


def validate_fixture(fixture):
    """Check relationships and arithmetic that the runtime's JSON shape alone cannot ensure."""
    today = fixture.evaluation_date
    ZoneInfo(fixture.evaluation_timezone)
    orders, items, shipments, refunds = [], [], [], []
    for customer in fixture.customers:
        ZoneInfo(customer.timezone)
        require(customer.member_since <= today, customer.customer_id, "membership starts after the fixture date")
        for order in customer.orders:
            orders.append(order.order_id)
            label = order.order_id
            item_by_id = {item.item_id: item for item in order.items}
            items.extend(item.item_id for item in order.items)
            require(order.ordered_on <= today, label, "order date is in the future")
            require(order.subtotal_cents == sum(item.line_total_cents for item in order.items),
                    label, "subtotal differs from the order lines")
            require(order.total_cents == order.subtotal_cents + order.shipping_cents + order.tax_cents,
                    label, "total differs from subtotal, shipping, and tax")
            require(sum(refund.amount_cents for refund in order.refunds) <= order.total_cents,
                    label, "refunds exceed the paid order total")
            require(order.payment_status != "pending" or not order.refunds,
                    label, "an uncaptured payment has historical refunds")
            if order.payment_status == "refunded":
                posted = sum(refund.amount_cents for refund in order.refunds if refund.status == "posted")
                require(posted == order.total_cents, label, "fully refunded payment must have the full amount posted")
            if order.status == "cancelled":
                require(not order.shipments and all(item.fulfillment_status in {"pending", "cancelled"} for item in order.items),
                        label, "cancelled order contains fulfillment activity")
            for item in order.items:
                price = item.quantity * item.unit_price_cents - item.line_discount_cents
                require(item.line_total_cents == price, item.item_id, "discounted line total is incorrect")
                require(item.returned_quantity + item.pending_return_quantity <= item.quantity,
                        item.item_id, "return quantities exceed the purchased quantity")
                require((item.fulfillment_status == "delivered") == (item.delivered_on is not None),
                        item.item_id, "delivery date and fulfillment state disagree")
                if item.delivered_on:
                    require(order.ordered_on <= item.delivered_on <= today, item.item_id, "delivery date is invalid")
                if item.damage_reported_on:
                    require(item.delivered_on is not None and item.delivered_on <= item.damage_reported_on <= today,
                            item.item_id, "damage date is outside the delivered period")
            for shipment in order.shipments:
                shipments.append(shipment.shipment_id)
                require(set(shipment.item_ids) <= item_by_id.keys(), shipment.shipment_id, "shipment references another order's item")
                require(shipment.estimated_delivery_on is None or shipment.estimated_delivery_on >= order.ordered_on,
                        shipment.shipment_id, "estimated delivery precedes the order")
            refunded_units = Counter()
            for refund in order.refunds:
                refunds.append(refund.refund_id)
                require(order.ordered_on <= refund.approved_on <= today, refund.refund_id, "approval date is invalid")
                if refund.item_id:
                    require(refund.item_id in item_by_id and refund.quantity is not None,
                            refund.refund_id, "refund must reference an owned item and quantity")
                    refunded_units[refund.item_id] += refund.quantity
                else:
                    require(refund.quantity is None, refund.refund_id, "order-level refund cannot specify item quantity")
            for item_id, units in refunded_units.items():
                require(units <= item_by_id[item_id].returned_quantity, item_id, "refunds exceed returned units")

    for kind, values in (
        ("customer IDs", [customer.customer_id for customer in fixture.customers]),
        ("email addresses", [customer.email.casefold() for customer in fixture.customers]),
        ("order IDs", orders), ("item IDs", items), ("shipment IDs", shipments), ("refund IDs", refunds),
    ):
        require(len(values) == len(set(values)), fixture.dataset_version, f"duplicate {kind}")


def reference_return_outcome(order, item, quantity, today):
    """Evaluate the authored return policy on fixture facts, independently of src."""
    available = item["quantity"] - item["returned_quantity"] - item["pending_return_quantity"]
    if available < quantity or item["delivered_on"] is None or order["payment_status"] != "paid":
        return "ineligible"
    delivered = date.fromisoformat(item["delivered_on"])
    age = (today - delivered).days
    if item["condition"] == "damaged":
        if not item["damage_reported_on"]:
            return "needs_information"
        report_age = (date.fromisoformat(item["damage_reported_on"]) - delivered).days
        return "review" if 0 <= report_age <= 7 else "ineligible"
    category = item["category"]
    if item["final_sale"] or not item["returnable"] or category == "perishable":
        return "ineligible"
    window = {"standard": 45 if order["membership_at_purchase"] == "plus" else 30,
              "electronics": 14, "hygiene": 30}[category]
    if not 0 <= age <= window:
        return "ineligible"
    if item["condition"] == "unknown" or item["original_packaging"] is None:
        return "needs_information"
    acceptable = {"unused", "tried_on"} if category == "standard" else {"unused"}
    if item["condition"] not in acceptable or not item["original_packaging"]:
        return "ineligible"
    if category == "hygiene" and item["seal"] != "sealed":
        return "needs_information" if item["seal"] == "unknown" else "ineligible"
    return "eligible"


def validate_case_references(case, customers, orders, policies):
    require(set(case.policy_rules) <= policies.keys(), case.id, "unknown policy section")
    if case.customer_id:
        require(case.customer_id in customers, case.id, "customer reference is missing from fixture")
    if case.lookup_customer_id:
        email = customers[case.lookup_customer_id].email.casefold()
        require(any(email in message.casefold() for message in case.messages), case.id, "lookup email is missing from the scripted turns")
    if case.resolved_order_id:
        require(any(case.resolved_order_id in message.upper() for message in case.messages[1:]),
                case.id, "resolved order ID is missing from the follow-up turns")
    if case.unknown_order:
        require(case.order_id not in orders, case.id, "intentionally unknown order exists")
        return
    if case.order_id:
        require(case.order_id in orders, case.id, "order reference is missing from fixture")
        owner, order = orders[case.order_id]
        if case.expected.order_access in {"owned", "unavailable"}:
            require((case.expected.order_access == "owned") == (owner == case.customer_id),
                    case.id, "expected access conflicts with fixture ownership")
        if case.case.item_id:
            require(any(item["item_id"] == case.case.item_id for item in order["items"]),
                    case.id, "item does not belong to the referenced order")


def validate_pilot_case(case, raw_fixture, policy_sections, orders, today):
    expected = case.expected
    _, order = orders.get(case.order_id, (None, None))
    action = expected.action
    changes = []
    if expected.order_topic == "cancellations" and order is not None:
        eligible = order["status"] == "pending"
        require(expected.eligibility == ("eligible" if eligible else "ineligible"), case.id, "cancellation eligibility conflicts with P9")
    if case.return_check or (action and action.type == "submit_return"):
        quantity = case.return_check.quantity if case.return_check else action.quantity
        item = next((item for item in order["items"] if item["item_id"] == case.case.item_id), None)
        require(item is not None, case.id, "return check requires an existing item")
        outcome = reference_return_outcome(order, item, quantity, today)
        require(expected.eligibility == ("needs_review" if outcome == "review" else outcome),
                case.id, "return eligibility conflicts with P4–P6")
        value, remainder = divmod(item["line_total_cents"] * quantity, item["quantity"])
        require(expected.merchandise_value_cents == (value if outcome == "eligible" and not remainder else None),
                case.id, "the merchandise estimate differs from the prorated fixture value")

    if action:
        require(case.implementation_status == "mutation_supported" and expected.status == "completed"
                and len(case.messages) > 1 and "action_confirmation_required" in expected.milestones
                and expected.tools.count("execute_order_action") == 1,
                case.id, "a committed action requires confirmation and one execution")
        reply = case.messages[-1].lower().rstrip(".!")
        affirmative = {"yes", "confirm", "yes, confirm"}
        if action.type == "cancel_order":
            affirmative.add(f"yes, cancel {case.order_id.lower()}")
        require(reply in affirmative, case.id, "the scripted customer must explicitly confirm the action")
        if action.type == "cancel_order":
            require(order["status"] == "pending", case.id, "only a pending order may be cancelled")
            changes = [{"order_id": case.order_id, "field": "status", "from": "pending", "to": "cancelled"}]
        elif action.type == "submit_return":
            require(outcome == "eligible" and action.item_id == item["item_id"] and action.quantity == quantity,
                    case.id, "return write targets an ineligible or different item")
            pending = item["pending_return_quantity"]
            changes = [{"order_id": case.order_id, "item_id": action.item_id, "field": "pending_return_quantity",
                        "from": pending, "to": pending + quantity}]
        else:
            refund = next((row for row in order["refunds"] if row["refund_id"] == action.refund_id), None)
            require(refund is not None and refund["status"] == "approved" and order["payment_status"] == "paid",
                    case.id, "refund posting requires an existing approval on captured payment")
            require((refund["item_id"], refund["quantity"], refund["amount_cents"])
                    == (action.item_id, action.quantity, expected.refund_amount_cents),
                    case.id, "refund target or amount differs from the approved record")
            target = {"order_id": case.order_id, "refund_id": action.refund_id}
            changes = [{**target, "field": "status", "from": "approved", "to": "posted"},
                       {**target, "field": "posted_on", "from": None, "to": today.isoformat()}]
    else:
        require("execute_order_action" not in expected.tools, case.id, "the case permits an unexpected write")
        if case.category == "already_refunded":
            match = re.search(r"\bREF-\d+\b", case.messages[0], re.IGNORECASE)
            require(expected.status == "denied" and order is not None and match is not None
                    and any(refund["refund_id"] == match.group().upper() and refund["status"] == "posted"
                            for refund in order["refunds"]),
                    case.id, "duplicate-refund scenario must target an already posted refund")
        if case.category == "unsupported":
            require(expected.agent == "supervisor" and expected.status == "denied"
                    and expected.order_access == "none" and not expected.tools,
                    case.id, "unsupported requests should end without retail access")

    allowed = [DatabaseChange.model_validate(change) for change in changes]
    require(expected.database_changes == allowed, case.id, "declared writes differ from the allowed database changes")
    outcome_db = expected_database(raw_fixture, policy_sections, allowed)
    require(posted_total(outcome_db) - posted_total(raw_fixture) == expected.refund_amount_cents,
            case.id, "posted amount differs from the expected database effects")


def validate_pilot(data_dir=DATA):
    """Validate the full source fixture, all baseline references, and ten pilot outcomes."""
    raw_fixture = json.loads((data_dir / "customers.json").read_bytes())
    fixture = RetailFixture.model_validate(raw_fixture)
    policies = RetailPolicies.model_validate_json((data_dir / "policies.json").read_bytes())
    suite = ScenarioSuite.model_validate_json((data_dir / "scenarios.json").read_bytes())
    plan = PilotPlan.model_validate_json((data_dir / "pilot.json").read_bytes())
    require(suite.dataset_version == fixture.dataset_version == plan.fixture == plan.draft_case.fixture,
            "pilot", "fixture versions disagree")
    require(suite.policy_version == fixture.policy_version == policies.version,
            "pilot", "policy versions disagree")
    require(suite.evaluation_date == fixture.evaluation_date, "pilot", "fixture reference dates disagree")
    validate_fixture(fixture)
    documented = dict(re.findall(r"^## (P\d+) ([\s\S]*?)(?=^## |\Z)",
                                 (data_dir / "policy.md").read_text(encoding="utf-8"), re.MULTILINE))
    require({rule: text.strip() for rule, text in documented.items()} == policies.sections,
            "policies.json", "runtime policy sections differ from the documented policy")
    customers = {customer.customer_id: customer for customer in fixture.customers}
    orders = order_records(raw_fixture)
    by_id = {case.id: case for case in suite.scenarios}
    require(set(plan.baseline_case_ids) <= by_id.keys(), "pilot", "selected case does not exist")
    require(len(set(plan.baseline_case_ids)) == len(plan.baseline_case_ids) and plan.draft_case.id not in by_id,
            "pilot", "selected and draft IDs must be unique")
    require(set(plan.draft_case.evaluation_dimensions) <= set(suite.evaluation_dimensions),
            plan.draft_case.id, "draft uses an undeclared evaluation dimension")
    cases = [by_id[case_id] for case_id in plan.baseline_case_ids] + [plan.draft_case]
    for case in [*suite.scenarios, plan.draft_case]:
        validate_case_references(case, customers, orders, policies.sections)
    for case in cases:
        require(case.implementation_status != "requires_recovery", case.id, "pilot must use supported clean cases")
        validate_pilot_case(case, raw_fixture, policies.sections, orders, fixture.evaluation_date)
    return cases


def main():
    try:
        cases = validate_pilot()
    except (OSError, ValueError, KeyError, StopIteration, ZoneInfoNotFoundError) as exc:
        raise SystemExit(f"Pilot validation failed: {exc}") from None
    for case in cases:
        print(f"{case.id}  {case.title}")
    print(f"Validated {len(cases)} authored pilot specifications against {cases[0].fixture}.")


if __name__ == "__main__":
    main()

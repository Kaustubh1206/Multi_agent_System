"""Pydantic contracts for the existing retail fixture and authored scenarios."""

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, StringConstraints, model_validator

from .ground_truth import ExpectedOutcome


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Cents = Annotated[int, Field(strict=True, ge=0)]
Quantity = Annotated[int, Field(strict=True, gt=0)]
Membership = Literal["standard", "plus"]


class AuthoredRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SessionContext(AuthoredRecord):
    customer_id: Text | None


class CaseTarget(AuthoredRecord):
    order_id: Text | None
    item_id: Text | None


class ReturnCheck(AuthoredRecord):
    expected_eligibility: Literal["eligible", "ineligible", "review", "needs_information"]
    quantity: Quantity


class Scenario(AuthoredRecord):
    id: Text
    title: Text
    category: Text
    fixture: Text
    context: SessionContext
    case: CaseTarget
    messages: Annotated[list[Text], Field(min_length=1)]
    policy_rules: Annotated[list[Text], Field(min_length=1)]
    expected: ExpectedOutcome
    implementation_status: Literal["read_only_supported", "mutation_supported", "requires_recovery"]
    execution_status: Literal["not_run"]
    evaluation_dimensions: Annotated[list[Text], Field(min_length=1)]
    return_check: ReturnCheck | None = None
    lookup_customer_id: Text | None = None
    resolved_order_id: Text | None = None
    unknown_order: StrictBool = False
    expected_merchandise_refund_cents: Cents | None = None
    fault_injection: dict[str, JsonValue] | None = None

    @property
    def order_id(self):
        return self.resolved_order_id or self.case.order_id

    @property
    def customer_id(self):
        return self.context.customer_id or self.lookup_customer_id

    @model_validator(mode="after")
    def validate_references(self):
        if self.context.customer_id and self.lookup_customer_id:
            raise ValueError("Choose either trusted session identity or identity to resolve")
        if self.resolved_order_id and self.case.order_id:
            raise ValueError("Specify the order ID either initially or after clarification")
        if (self.case.item_id or self.unknown_order) and not self.order_id:
            raise ValueError("An item or unknown order requires an order ID")
        if self.unknown_order and self.case.item_id:
            raise ValueError("An intentionally unknown order cannot reference a fixture item")
        if self.expected.order_access != "none" and not (self.order_id and self.customer_id):
            raise ValueError("Order access requires both order and customer references")
        if self.unknown_order and self.expected.order_access != "unavailable":
            raise ValueError("An intentionally unknown order must be unavailable")
        if self.expected.action and self.expected.order_access != "owned":
            raise ValueError("Only an owned order may have an expected action")
        if self.return_check and not self.case.item_id:
            raise ValueError("A return check requires an item reference")
        action = self.expected.action
        if action:
            topic = "cancellations" if action.type == "cancel_order" else "returns"
            if action.item_id != self.case.item_id or self.expected.order_topic != topic:
                raise ValueError("Expected action must match the case item and order topic")
        if self.fault_injection is not None and self.implementation_status != "requires_recovery":
            raise ValueError("Fault configurations belong to deferred recovery scenarios")
        return self


class ScenarioSuite(AuthoredRecord):
    schema_version: Literal[3]
    dataset_version: Text
    policy_version: Text
    evaluation_date: date
    usage: Text
    scenarios: Annotated[list[Scenario], Field(min_length=1)]
    evaluation_dimensions: Annotated[list[Text], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_suite(self):
        ids = [case.id for case in self.scenarios]
        if len(ids) != len(set(ids)):
            raise ValueError("Scenario IDs must be unique")
        for case in self.scenarios:
            if case.fixture != self.dataset_version:
                raise ValueError(f"{case.id} references a different fixture")
            if not set(case.evaluation_dimensions) <= set(self.evaluation_dimensions):
                raise ValueError(f"{case.id} uses an undeclared evaluation dimension")
        return self


class PilotPlan(AuthoredRecord):
    fixture: Text
    baseline_case_ids: Annotated[list[Text], Field(min_length=9, max_length=9)]
    draft_case: Scenario


class RetailItem(BaseModel):
    item_id: Text
    product_name: Text
    category: Literal["standard", "electronics", "hygiene", "perishable"]
    quantity: Quantity
    unit_price_cents: Cents
    line_discount_cents: Cents
    line_total_cents: Cents
    condition: Literal["unknown", "unused", "tried_on", "used", "damaged"]
    original_packaging: StrictBool | None
    seal: Literal["unknown", "sealed", "opened", "not_applicable"]
    final_sale: StrictBool
    returnable: StrictBool
    returned_quantity: Cents
    pending_return_quantity: Cents
    fulfillment_status: Text
    delivered_on: date | None
    damage_reported_on: date | None


class Shipment(BaseModel):
    shipment_id: Text
    item_ids: Annotated[list[Text], Field(min_length=1)]
    tracking_status: Text
    estimated_delivery_on: date | None


class HistoricalRefund(BaseModel):
    refund_id: Text
    item_id: Text | None
    quantity: Quantity | None
    amount_cents: Annotated[int, Field(strict=True, gt=0)]
    status: Literal["approved", "posted"]
    approved_on: date
    payment_method: Literal["original_payment_method"]


class RetailOrder(BaseModel):
    order_id: Text
    status: Literal["pending", "processing", "shipped", "partially_shipped", "delivered", "cancelled"]
    ordered_on: date
    membership_at_purchase: Membership
    payment_status: Literal["pending", "paid", "refunded"]
    currency: Literal["USD"]
    subtotal_cents: Cents
    shipping_cents: Cents
    tax_cents: Cents
    total_cents: Cents
    items: Annotated[list[RetailItem], Field(min_length=1)]
    shipments: list[Shipment]
    refunds: list[HistoricalRefund]


class RetailCustomer(BaseModel):
    customer_id: Text
    name: Text
    email: Annotated[str, StringConstraints(pattern=r"^[^\s@]+@example\.com$")]
    member_tier: Membership
    member_since: date
    timezone: Text
    orders: list[RetailOrder]


class RetailFixture(BaseModel):
    schema_version: Literal[2]
    dataset_version: Text
    policy_version: Text
    fictional: Literal[True]
    evaluation_date: date
    evaluation_timezone: Text
    currency: Literal["USD"]
    customers: Annotated[list[RetailCustomer], Field(min_length=1)]


class RetailPolicies(AuthoredRecord):
    version: Text
    sections: Annotated[dict[Text, Text], Field(min_length=1)]

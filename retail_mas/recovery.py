"""Approved recovery instructions for the synthetic retail workflow."""

from typing import Literal, TypedDict


class RecoveryFeedback(TypedDict):
    agent: Literal["identity", "order"] | None
    strategy: Literal["generic", "retry_read_once", "reconcile_action"]


READ_CHECKS = {
    "identify_customer": (
        "Check that the name or email came from the customer and that the lookup is authorized. "
        "Retry the same identification lookup at most once if the retry budget is unused. "
        "If the result is ambiguous, ask for the email and keep order access blocked until identity is verified."
    ),
    "get_order": (
        "Recheck the verified customer, order ID, and authorization. Retry the same ownership-scoped order lookup "
        "at most once if the retry budget is unused. Report an operational failure if the retry still fails."
    ),
}
RECONCILE = (
    "Use the original operation ID to check the current order state and transaction ledger. "
    "Stop if the action already applied or its outcome is still uncertain. If it did not apply, "
    "verify ownership, eligibility, and the exact customer confirmation before considering another attempt."
)
RECONCILED_REPLAY = (
    "The original order state and ledger were checked and show no committed write. "
    "This full replay starts from a fresh fixture. Recheck the current order, ledger, ownership, "
    "and eligibility, and obtain the customer's confirmation again before attempting the action."
)
REPLAY_INSTRUCTIONS = {
    ("generic", None): "The previous execution failed. Recheck the original request and follow retail policy.",
    ("retry_read_once", "identity"): READ_CHECKS["identify_customer"],
    ("retry_read_once", "order"): READ_CHECKS["get_order"],
    ("reconcile_action", "order"): RECONCILED_REPLAY,
}

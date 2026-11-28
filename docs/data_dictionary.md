# Retail dataset files

The active fixture is `retail-v2.0`. It uses a fixed date of November 15, 2026
and integer USD cents. The [fixture manifest](../data/fixtures/fixture_manifest.json)
identifies the active fixture and the original simple-retail baseline.

| File | Records and keys |
|---|---|
| `data/database/customers.json` | Fixture metadata and customers keyed by `customer_id`. |
| `data/database/products.json` | Catalog names and policy categories keyed by `product_id`. Prices and eligibility flags at purchase live on order lines. |
| `data/database/orders.json` | Orders keyed by `order_id`, linked to the owner and payment. Lines reference a catalog product and keep quantities, purchase prices, fulfillment, and return state. |
| `data/database/payments.json` | Payment status keyed by `payment_id` with the associated `order_id`. |
| `data/database/policies.json` | Versioned policy sections described in the [business rules](business_rules.md). |
| `data/database/transactions.json` | Historical approved and posted refunds keyed by `refund_id`, linked to the payment and item where applicable. |
| `data/scenarios/all_tasks.jsonl` | One row per scenario ID with customer turns and scenario metadata. |
| `data/ground_truth/expected_outcomes.jsonl` | One row per scenario ID with authored outcomes, evaluator-only labels, and reference answers where applicable. |
| `data/scenarios/pilot.json` | Nine baseline case IDs plus the draft unsupported-request case. |
| `data/manifests/dataset_manifest.json` | Schema and fixture versions, evaluation dimensions, and the two JSONL paths. |

The retail graph loads a fresh nested copy of the fixture for each conversation.
A confirmed simulated action changes the conversation's runtime records and
its transaction ledger. The evaluation pipeline compares those records with the
authored expectations and checks the source files for unexpected changes.

"""D2 checks use the authored fixture and mutate temporary copies only."""

import json
import unittest
from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from Evaluations.contracts import RetailFixture, Scenario
from Evaluations.ground_truth import order_records
from Evaluations.validate_pilot import DATA, reference_return_outcome, validate_fixture, validate_pilot


class PilotContractTests(unittest.TestCase):
    def test_pilot_uses_nine_baseline_records_and_one_draft(self):
        cases = validate_pilot()
        self.assertEqual(len(cases), 10)
        self.assertEqual(len({case.id for case in cases}), 10)
        self.assertEqual(cases[-1].id, "PILOT-10")
        self.assertEqual(cases[-1].expected.tools, [])
        self.assertTrue(all(case.execution_status == "not_run" for case in cases))
        for case in cases:
            with self.subTest(case=case.id):
                self.assertEqual(Scenario.model_validate_json(case.model_dump_json(by_alias=True)), case)

    def test_envelope_rejects_blank_customer_turns(self):
        case = validate_pilot()[0].model_dump()
        case["messages"] = ["  "]
        with self.assertRaisesRegex(ValidationError, "messages.0"):
            Scenario.model_validate(case)

    def test_fixture_rejects_non_integer_amounts_and_cross_order_shipments(self):
        fixture = json.loads((DATA / "customers.json").read_bytes())
        orders = order_records(fixture)
        _, order = orders["ORD-2001"]
        charge = order["total_cents"]
        order["total_cents"] = float(charge)
        with self.assertRaisesRegex(ValidationError, "total_cents"):
            RetailFixture.model_validate(fixture)
        order["total_cents"] = charge
        order["shipments"][0]["item_ids"] = ["ITEM-2002"]
        with self.assertRaisesRegex(ValueError, "shipment references another order's item"):
            validate_fixture(RetailFixture.model_validate(fixture))

    def test_reference_window_includes_day_30_and_excludes_day_31(self):
        fixture = json.loads((DATA / "customers.json").read_bytes())
        today = RetailFixture.model_validate(fixture).evaluation_date
        orders = order_records(fixture)
        for order_id, outcome in (("ORD-2004", "eligible"), ("ORD-2005", "ineligible")):
            with self.subTest(order=order_id):
                _, order = orders[order_id]
                self.assertEqual(reference_return_outcome(order, order["items"][0], 1, today), outcome)

    def test_pilot_rejects_wrong_reference_amount_and_side_effect(self):
        def wrong_reference(case):
            case["context"]["customer_id"] = "CUS-202"

        def wrong_amount(case):
            case["expected"]["refund_amount_cents"] += 1

        def extra_write(case):
            case["expected"]["database_changes"].append(
                {"order_id": "ORD-2002", "field": "payment_status", "from": "paid", "to": "refunded"}
            )

        def wrong_reply(case):
            case["messages"][-1] = "No."

        variants = (
            ("V2-24", wrong_reference, "expected access conflicts with fixture ownership"),
            ("V2-32", wrong_amount, "refund target or amount differs from the approved record"),
            ("V2-21", extra_write, "declared writes differ from the allowed database changes"),
            ("V2-21", wrong_reply, "scripted customer must explicitly confirm"),
        )
        for case_id, alter, error in variants:
            with self.subTest(case=case_id, error=error), TemporaryDirectory() as temporary:
                root = Path(temporary)
                for name in ("customers.json", "policies.json", "policy.md", "pilot.json"):
                    copy2(DATA / name, root / name)
                suite = json.loads((DATA / "scenarios.json").read_bytes())
                alter(next(case for case in suite["scenarios"] if case["id"] == case_id))
                (root / "scenarios.json").write_text(json.dumps(suite), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, error):
                    validate_pilot(root)

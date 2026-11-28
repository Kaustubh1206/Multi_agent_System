"""D2 checks use the authored fixture and mutate temporary copies only."""

import json
import unittest
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from dataset.schemas.customer import RetailFixture
from dataset.schemas.scenario import Scenario
from dataset.ground_truth.expected_outcomes import order_records
from dataset.fixture import load_fixture
from dataset.ground_truth.reference_rules import reference_return_outcome
from dataset.scenarios import load_scenario_suite
from dataset.utils.file_utils import DATA_DIR, DATABASE_DIR, ROOT, read_json, read_jsonl
from dataset.validators.database_validator import validate_fixture
from dataset.validators.scenario_validator import validate_pilot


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
        fixture = load_fixture()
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
        fixture = load_fixture()
        today = RetailFixture.model_validate(fixture).evaluation_date
        orders = order_records(fixture)
        for order_id, outcome in (("ORD-2004", "eligible"), ("ORD-2005", "ineligible")):
            with self.subTest(order=order_id):
                _, order = orders[order_id]
                self.assertEqual(reference_return_outcome(order, order["items"][0], 1, today), outcome)

    def test_fixture_rejects_a_payment_linked_to_another_order(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary) / "database"
            copytree(DATABASE_DIR, root)
            path = root / "orders.json"
            orders = read_json(path)
            orders[0]["payment_id"] = orders[1]["payment_id"]
            path.write_text(json.dumps(orders), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "does not match its order"):
                load_fixture(root)

    def test_scenario_join_rejects_missing_ground_truth(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary) / "data"
            copytree(DATA_DIR, root)
            path = root / "ground_truth" / "expected_outcomes.jsonl"
            lines = path.read_text(encoding="utf-8").splitlines()
            path.write_text("\n".join(lines[1:]) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Task and ground-truth IDs differ"):
                load_scenario_suite(root)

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

        tasks = "scenarios/all_tasks.jsonl"
        outcomes = "ground_truth/expected_outcomes.jsonl"
        variants = (
            (tasks, "V2-24", wrong_reference, "expected access conflicts with fixture ownership"),
            (outcomes, "V2-32", wrong_amount, "refund target or amount differs from the approved record"),
            (outcomes, "V2-21", extra_write, "declared writes differ from the allowed database changes"),
            (tasks, "V2-21", wrong_reply, "scripted customer must explicitly confirm"),
        )
        for source, case_id, alter, error in variants:
            with self.subTest(case=case_id, error=error), TemporaryDirectory() as temporary:
                root = Path(temporary) / "data"
                copytree(DATA_DIR, root)
                path = root / source
                rows = list(read_jsonl(path))
                alter(next(case for case in rows if case["id"] == case_id))
                path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, error):
                    validate_pilot(root, policy_doc=ROOT / "docs" / "business_rules.md")

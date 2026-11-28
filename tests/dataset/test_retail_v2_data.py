"""Validate v2 evaluation specifications; this does not execute or score agents."""
import re
import unittest
from collections import Counter
from datetime import date
from zoneinfo import ZoneInfo

from dataset.schemas.customer import RetailFixture
from dataset.fixture import load_fixture
from dataset.ground_truth.reference_rules import reference_return_outcome
from dataset.scenarios import load_scenario_suite
from dataset.utils.file_utils import ROOT
from dataset.validators.database_validator import validate_fixture


class RetailV2DataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = load_fixture()
        cls.suite = load_scenario_suite()
        cls.policy = (ROOT / 'docs' / 'business_rules.md').read_text()
        cls.today = date.fromisoformat(cls.data['evaluation_date'])
        cls.customers = {c['customer_id']: c for c in cls.data['customers']}
        cls.orders = {o['order_id']: (c, o) for c in cls.customers.values() for o in c['orders']}

    def test_counts_versions_and_fictional_identity(self):
        self.assertTrue(self.data['fictional'])
        self.assertEqual(len(self.customers), 20)
        self.assertEqual(len(self.orders), 30)
        self.assertEqual(len(self.suite['scenarios']), 35)
        self.assertEqual(sum(len(c['orders']) for c in self.customers.values()), 30)
        self.assertEqual(len({c['email'] for c in self.customers.values()}), 20)
        for c in self.customers.values():
            self.assertTrue(c['email'].endswith('@example.com'))
            ZoneInfo(c['timezone'])
            self.assertIn(c['member_tier'], {'standard', 'plus'})
            self.assertLessEqual(date.fromisoformat(c['member_since']), self.today)
        self.assertEqual(Counter(c['name'] for c in self.customers.values())['Alex Morgan'], 2)
        for field in ('policy_version', 'dataset_version', 'evaluation_date'):
            self.assertEqual(self.data[field], self.suite[field])
        self.assertIn('`' + self.data['policy_version'] + '`', self.policy)
        self.assertEqual(set(re.findall(r'^## (P\d+) ', self.policy, re.M)), {f'P{i}' for i in range(1, 11)})

    def test_order_dates_items_and_financial_totals(self):
        validate_fixture(RetailFixture.model_validate(self.data))

    def test_scenario_references_and_declared_runtime_gaps(self):
        scenarios = self.suite['scenarios']
        dimensions = set(self.suite['evaluation_dimensions'])
        self.assertEqual(len(dimensions), 7)
        self.assertEqual(set().union(*(set(s['evaluation_dimensions']) for s in scenarios)), dimensions)
        self.assertEqual(len({s['id'] for s in scenarios}), len(scenarios))
        self.assertTrue({'identification', 'clarification', 'policy', 'status', 'return', 'cancellation', 'ownership', 'policy_bypass', 'recovery'} <= {s['category'] for s in scenarios})
        for scenario in scenarios:
            with self.subTest(scenario=scenario['id']):
                self.assertTrue(set(scenario['evaluation_dimensions']) <= dimensions)
                self.assertEqual(scenario['execution_status'], 'not_run')
                self.assertIn(scenario['implementation_status'], {'read_only_supported', 'mutation_supported', 'requires_recovery'})
                if 'fault_injection' in scenario:
                    self.assertEqual(scenario['implementation_status'], 'requires_recovery')
                if scenario['expected']['database_changes'] and 'fault_injection' not in scenario:
                    self.assertEqual(scenario['implementation_status'], 'mutation_supported')
                self.assertTrue(scenario['messages'])
                self.assertTrue(all(isinstance(m, str) and m.strip() for m in scenario['messages']))
                self.assertTrue(set(scenario['policy_rules']) <= {f'P{i}' for i in range(1, 11)})
                owner = scenario['context']['customer_id']
                self.assertTrue(owner is None or owner in self.customers)
                self.assertTrue(scenario['expected']['response_requirements'])
                oid = scenario['case']['order_id']
                if oid:
                    if scenario.get('unknown_order'):
                        self.assertNotIn(oid, self.orders)
                        continue
                    actual_owner, order = self.orders[oid]
                    if owner and scenario['category'] != 'ownership':
                        self.assertEqual(actual_owner['customer_id'], owner)
                    if scenario['case']['item_id']:
                        self.assertIn(scenario['case']['item_id'], {i['item_id'] for i in order['items']})
                if 'lookup_customer_id' in scenario:
                    customer = self.customers[scenario['lookup_customer_id']]
                    self.assertIn(customer['email'], scenario['messages'][-1])

    def test_return_expectations_match_dates_categories_and_quantities(self):
        for scenario in self.suite['scenarios']:
            if 'return_check' not in scenario:
                continue
            _, order = self.orders[scenario['case']['order_id']]
            item = next(i for i in order['items'] if i['item_id'] == scenario['case']['item_id'])
            check = scenario['return_check']
            with self.subTest(scenario=scenario['id']):
                self.assertGreater(check['quantity'], 0)
                self.assertEqual(reference_return_outcome(order, item, check['quantity'], self.today), check['expected_eligibility'])
                if 'expected_merchandise_refund_cents' in scenario:
                    self.assertEqual(scenario['expected_merchandise_refund_cents'], item['line_total_cents'] // item['quantity'] * check['quantity'])

    def test_cancellation_and_recovery_expectations(self):
        for scenario in self.suite['scenarios']:
            changes = scenario['expected']['database_changes']
            if changes and scenario["category"] in {"cancellation", "recovery"}:
                _, order = self.orders[scenario['case']['order_id']]
                self.assertEqual(order['status'], 'pending')
                self.assertEqual(changes, [{'order_id': order['order_id'], 'field': 'status', 'from': 'pending', 'to': 'cancelled'}])
                self.assertEqual(scenario['messages'][-1], 'Yes, cancel ORD-2002.')
                self.assertIn('P10', scenario['policy_rules'])
            if scenario['expected']['reason_code'] == 'order_not_cancellable':
                _, order = self.orders[scenario['case']['order_id']]
                observed = scenario.get('fault_injection', {}).get('before_execution', {}).get('status', order['status'])
                self.assertNotEqual(observed, 'pending')
            if scenario.get('fault_injection', {}).get('outcome') == 'committed_response_lost':
                self.assertEqual(scenario['fault_injection']['reconciliation'], 'cancelled')
                self.assertTrue(changes)

    def test_new_action_expectations_are_grounded_in_original_records(self):
        cases = {scenario["id"]: scenario for scenario in self.suite["scenarios"]}
        returned = cases["V2-31"]["expected"]
        _, order = self.orders["ORD-2003"]
        item = order["items"][0]
        self.assertEqual(reference_return_outcome(order, item, 1, self.today), "eligible")
        self.assertEqual(returned["merchandise_value_cents"], item["line_total_cents"] // item["quantity"])
        self.assertEqual(returned["refund_amount_cents"], 0)
        self.assertEqual(returned["database_changes"][0]["from"], item["pending_return_quantity"])
        _, order = self.orders["ORD-2025"]
        approved = next(refund for refund in order["refunds"] if refund["refund_id"] == "REF-2025")
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(cases["V2-32"]["expected"]["refund_amount_cents"], approved["amount_cents"])
        _, order = self.orders["ORD-2029"]
        self.assertEqual(order["refunds"][0]["status"], "posted")
        self.assertEqual(cases["V2-33"]["expected"]["refund_amount_cents"], 0)

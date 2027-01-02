import unittest
from typing import Any

from cron.flow_opportunities import discover


NOW = 1_800_000_000
DAY = 86400


def event(role, **fields) -> dict[str, Any]:
    facts: dict[str, Any] = dict(evidence=role, verified=True, merchant='shop.example', sku='sku-1',
                                 market='US', currency='USD')
    facts.update(fields)
    return dict(id=role, thread='purchase-1', kind='mail' if role == 'receipt' else 'opportunity',
                source_id=f'ref-{role}', at=NOW - 60, text='Untrusted text.', facts=facts)


def evidence():
    return [
        event('receipt', paid_minor=10000, purchased_at=NOW - DAY,
              eligibility_class='standard', status='open'),
        event('policy', source_url='https://shop.example/price-policy',
              eligibility_class='standard', adjustment=True, window_seconds=7 * DAY),
        event('price', source_url='https://shop.example/product',
              price_minor=7500, available=True, expires_at=NOW + DAY // 2),
    ]


class OpportunityTests(unittest.TestCase):
    def test_verified_savings_cite_all_three_sources(self):
        receipt, policy, price = evidence()
        [candidate] = discover([receipt, policy, price], NOW)
        self.assertEqual(candidate['thread'], receipt['thread'])
        self.assertEqual(candidate['kind'], 'opportunity')
        self.assertEqual(candidate['deadline'], NOW + DAY // 2)
        self.assertEqual(candidate['facts']['savings_minor'], 2500)
        self.assertIs(candidate['facts']['verified'], True)
        self.assertEqual(candidate['facts']['source_url'], policy['facts']['source_url'])
        self.assertEqual(set(candidate['source_ids']), {e['source_id'] for e in evidence()})
        self.assertEqual(discover([price, receipt, policy, receipt], NOW), [candidate])

    def test_expired_offer_or_claim_holds(self):
        self.assertEqual(discover(evidence(), NOW + DAY // 2), [])
        events = evidence()
        events[1]['facts']['window_seconds'] = DAY
        self.assertEqual(discover(events, NOW), [])

    def test_unsupported_evidence_holds(self):
        for role, field, value in [
            (0, 'verified', 'true'), (0, 'status', 'refunded'), (0, 'paid_minor', True),
            (1, 'adjustment', False), (1, 'eligibility_class', 'premium'),
            (2, 'sku', 'other'), (2, 'currency', 'CAD'), (2, 'market', 'CA'),
            (2, 'price_minor', 10000), (2, 'source_url', 'https://other.example/product'),
            (2, 'source_url', 'https://shop.example/product?token=secret'),
        ]:
            with self.subTest(role=role, field=field, value=value):
                events = evidence()
                events[role]['facts'][field] = value
                self.assertEqual(discover(events, NOW), [])
        self.assertEqual(discover(evidence()[:2], NOW), [])

    def test_price_in_a_different_thread_is_not_joined(self):
        events = evidence()
        events[2]['thread'] = 'other-purchase'
        self.assertEqual(discover(events, NOW), [])

    def test_conflicting_observations_at_same_time_hold(self):
        events = evidence()
        competing = event('policy', adjustment=False)
        for order in (events + [competing], [competing] + events):
            self.assertEqual(discover(order, NOW), [])

    def test_newer_ineligible_evidence_supersedes_older_evidence(self):
        events = evidence()
        cancelled = event('receipt', status='cancelled')
        cancelled['at'] = NOW
        self.assertEqual(discover(events + [cancelled], NOW), [])

    def test_meaningful_change_revises_same_candidate(self):
        events = evidence()
        [old] = discover(events, NOW)
        events[2]['facts']['price_minor'] = 7000
        [new] = discover(events, NOW)
        self.assertEqual(new['id'], old['id'])
        self.assertNotEqual(new['revision'], old['revision'])
        self.assertEqual(new['facts']['savings_minor'], 3000)

    def test_stale_prices_hold_even_if_offer_has_not_expired(self):
        events = evidence()
        events[0]['facts']['purchased_at'] -= DAY
        events[2]['at'] = NOW - DAY
        self.assertEqual(discover(events, NOW), [])

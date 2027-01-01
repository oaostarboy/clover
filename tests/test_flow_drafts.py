import json
import unittest

from cron.flow_drafts import prepare


def candidate(kind='mail', **facts):
    return dict(id='x', revision='r1', thread='t', kind=kind, summary='Scope changed.',
                source_ids=['source-1'], facts=facts)


class DraftTests(unittest.TestCase):
    def test_verified_email_has_full_fallback_and_escaped_card(self):
        body = 'North façade\nLiteral "))\\ and $500.'
        result = prepare(candidate(verified=True, to='maya@example.com', subject='New scope', body=body), 0)
        self.assertIn(body, result['text'])
        self.assertEqual(json.loads('[' + result['card'][len('root = Email('):-1] + ']'),
                         ['maya@example.com', 'New scope', body, ''])
        self.assertLessEqual(len(result['cardText'].splitlines()), 3)
        self.assertEqual(result['source_ids'], ['source-1'])

    def test_missing_price_never_surfaces_unverified_body_or_send_card(self):
        result = prepare(candidate(verified=True, to='maya@example.com', body='I will do it for $500.', missing=['price']), 0)
        self.assertIsNone(result['card'])
        self.assertIn('price', result['text'])
        self.assertNotIn('$500', result['text'])

    def test_revision_is_owned_by_reconciler(self):
        c = candidate(verified=True, to='maya@example.com', body='New scope.')
        self.assertEqual(prepare(c, 0)['revision'], 'r1')
        c.update(revision='r2', facts=dict(c['facts'], body='Reduced scope.'))
        self.assertEqual(prepare(c, 0)['revision'], 'r2')
        self.assertNotIn('New scope.', prepare(c, 0)['text'])

    def test_meeting_draft_is_read_only(self):
        result = prepare(candidate('calendar', verified=True, subject='Kickoff', body='Discuss the brief.'), 0)
        self.assertIn('Discuss the brief.', result['text'])
        self.assertIn('Review', result['cardText'])
        self.assertIsNone(result['card'])

    def test_other_supported_previews_have_one_recommendation(self):
        for kind in ('comparison', 'goal', 'job', 'opportunity', 'promise'):
            with self.subTest(kind=kind):
                result = prepare(candidate(kind), 0)
                self.assertIn('Scope changed.', result['text'])
                self.assertLessEqual(len(result['cardText'].splitlines()), 3)

    def test_no_recipient_or_unsupported_provenance_never_gets_send_card(self):
        self.assertIsNone(prepare(candidate(verified=True, body='Ready.'), 0)['card'])
        self.assertIsNone(prepare(candidate(verified=True, to='name@example.com\nBcc: no@example.com', body='Ready.'), 0)['card'])
        c = candidate(verified=True, to='maya@example.com', body='Ready.')
        c['source_ids'] = []
        self.assertIsNone(prepare(c, 0))

    def test_only_literal_true_verifies_draft_and_no_raw_url_is_forwarded(self):
        result = prepare(candidate(verified='true', body='unsupported claim', source_url='https://example.com/?token=secret'), 0)
        self.assertIsNone(result['card'])
        self.assertNotIn('unsupported claim', result['text'])
        self.assertNotIn('secret', result['text'])

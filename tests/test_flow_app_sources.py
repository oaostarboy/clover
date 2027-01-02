import unittest

from cron.flow_app_sources import evidence

SCOPE = '["profile","charm","private","gmail-1","project"]'
ROW = dict(id='mail:1', thread='thread:1', source_id='mail:1', kind='mail',
           at=10, text='New request', facts={'subject': 'New request'})


def result(**changes):
    return dict({'followthrough_scope': SCOPE, 'followthrough_account': 'gmail-1',
                 'followthrough_events': [ROW]}, **changes)


class SourceEvidenceTests(unittest.TestCase):
    def test_current_read_needs_no_registered_ids(self):
        self.assertEqual(evidence('latest_email', result(), SCOPE, 11), [ROW])

    def test_revoked_or_wrong_account_has_no_evidence(self):
        self.assertEqual(evidence('latest_email', result(), None, 11), [])
        self.assertEqual(evidence('latest_email', result(followthrough_account='gmail-2'), SCOPE, 11), [])

    def test_inbox_cannot_certify_completion(self):
        for event in [dict(ROW, kind='sent'), dict(ROW, facts={'verified': True})]:
            self.assertEqual(evidence('latest_email', result(followthrough_events=[event]), SCOPE, 11), [])

    def test_calendar_read_is_separate(self):
        event = dict(ROW, kind='calendar', facts={'deadline': 100})
        payload = result(followthrough_events=[event])
        self.assertEqual(evidence('calendar_events', payload, SCOPE, 11), [event])
        self.assertEqual(evidence('latest_email', payload, SCOPE, 11), [])

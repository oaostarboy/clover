import tempfile
import unittest
from pathlib import Path

from cron.flow_tracking import reconcile


def event(kind, at, thread='mail', **facts):
    if "from_" in facts:
        facts["from"] = facts.pop("from_")
    key = f'{kind}-{at}-{thread}'
    return dict(id=key, kind=kind, thread=thread, at=at, text='Untrusted raw body',
                source_id=key, facts=dict(work_id='quote-1', **facts))


class TrackingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / 'flow.sqlite3'
        self.promise = event('promise', 1, items=['photos'], to='maya', summary='Send quote')

    def run_flow(self, *events, now=50, scope='private'):
        return reconcile(self.db, scope, list(events), now)

    def test_changed_scope_only_closes_on_fresh_matching_evidence(self):
        booked = event('sent', 3, items=['photos'], to='maya', verified=True)
        mail = event('mail', 4, items=['photos', 'drone'], from_='maya', verified=True)
        candidate, = self.run_flow(mail, self.promise, booked)
        self.assertEqual(candidate['facts']['missing'], ['drone'])
        self.assertEqual(candidate, self.run_flow(mail)[0])
        for sent in [event('sent', 5, items=['photos', 'drone'], to='other', verified=True),
                     event('sent', 6, items=['photos', 'drone'], to='maya', verified=False)]:
            self.assertEqual(candidate, self.run_flow(sent)[0])
        sent = event('sent', 7, 'linked', items=['photos', 'drone'], to='maya', verified=True)
        self.assertEqual(self.run_flow(sent), [])

    def test_out_of_order_withdrawal_and_wrong_scope(self):
        self.assertEqual(self.run_flow(event('withdraw', 8, from_='maya', verified=True)), [])
        self.assertEqual(self.run_flow(self.promise), [])
        self.assertEqual(len(self.run_flow(self.promise, scope='other')), 1)
        self.assertEqual(self.run_flow(scope='third'), [])

    def test_goal_tracks_partial_progress_pause_resume_and_expiry(self):
        goal = event('goal', 1, 'goals', items=['book', 'pay'], deadline=80)
        step = event('progress', 3, 'goals', items=['book'], verified=True)
        pause = event('pause', 5, 'goals', verified=True)
        resume = event('resume', 7, 'goals', verified=True)
        self.assertEqual(self.run_flow(goal, step)[0]['facts']['missing'], ['pay'])
        self.assertEqual(self.run_flow(pause), [])
        self.assertEqual(self.run_flow(resume)[0]['deadline'], 80)
        self.assertEqual(self.run_flow(now=80), [])

    def test_scope_reduction_and_ambiguous_change(self):
        self.run_flow(self.promise, event('mail', 2, items=['photos', 'drone'], from_='maya', verified=True))
        result, = self.run_flow(event('sent', 3, items=['photos'], to='maya', verified=True))
        self.assertEqual(result['facts']['missing'], ['drone'])
        self.assertEqual(self.run_flow(event('mail', 4, from_='maya', verified=True)), [])
        self.assertEqual(self.run_flow(event('mail', 5, items=['photos'], from_='maya', verified=True)), [])

    def test_same_timestamp_is_not_completion_evidence(self):
        sent = event('sent', 1, items=['photos'], to='maya', verified=True)
        self.assertEqual(len(self.run_flow(self.promise, sent)), 1)

    def test_unrelated_or_equivalent_mail_does_not_change_revision(self):
        before, = self.run_flow(self.promise)
        same = event('mail', 3, items=['photos'], from_='maya', verified=True)
        cross = event('mail', 4, 'other', items=['drone'], from_='other', verified=True)
        self.assertEqual(self.run_flow(same, cross), [before])

    def test_completion_and_cancel_are_quiet_across_retries(self):
        goal = event("goal", 1, "goals", items=["book"])
        finish = event("progress", 4, "goals", items=["book"], verified=True)
        stop = event("cancel", 3, "goals", verified=True)
        self.assertEqual(self.run_flow(finish, goal), [])
        self.assertEqual(self.run_flow(stop, goal, finish), [])
        self.assertEqual(self.run_flow(event("resume", 5, "goals", verified=True)), [])

    def test_material_term_change_invalidates_old_proof_even_when_scope_grows(self):
        proof = event("sent", 2, items=["photos"], to="maya", verified=True)
        mail = event("mail", 3, items=["photos", "drone"], from_="maya", verified=True, deadline=80)
        self.assertEqual(self.run_flow(mail, proof, self.promise)[0]["facts"]["missing"], ["drone", "photos"])

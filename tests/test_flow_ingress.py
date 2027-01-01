from pathlib import Path
import tempfile
import unittest

from cron import flow_events as flow


class Ingress(unittest.TestCase):
    def test_mail_and_calendar_share_due_batch_but_project_does_not(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            db = Path(directory) / 'flow.db'
            allow = True
            wakes = []
            callback = flow.inbox_callback(db, 'account/project', 'mailbox', lambda: allow,
                                           lambda e, u: ('work', 'fixture', 80, {}),
                                           wakes.append)
            callback('1', ('2',), 100)
            self.assertEqual(wakes, [115])
            cal = flow.calendar_event('calendar/item', 'rev2', 'work', 'changed', 90, {})
            flow.ingest(db, 'account/project', [cal], 110)
            flow.ingest(db, 'account/other', [cal], 110)
            self.assertEqual(flow.pending(db, 'account/project', 115), [])
            self.assertEqual(flow.next_ready_at(db, 'account/project'), 125)
            batch = flow.pending(db, 'account/project', 125)
            self.assertEqual([e['kind'] for e in batch], ['mail', 'calendar'])
            flow.ack(db, 'account/project', [e['id'] for e in batch])
            callback('1', ('2',), 130)
            self.assertEqual(wakes, [115])
            allow = False
            callback('1', ('3',), 133)
            self.assertIsNone(flow.next_ready_at(db, 'account/project'))
            self.assertEqual(flow.pending(db, 'account/other', 200), [cal])

    def test_continuous_arrivals_cannot_starve_thread(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            db = Path(directory) / 'flow.db'
            for t in range(100, 160, 10):
                job = flow.job_event('execution', str(t), 'work', '', t, {})
                flow.ingest(db, 'scope', [job], t)
            self.assertEqual(flow.next_ready_at(db, 'scope'), 160)
            self.assertEqual(len(flow.pending(db, 'scope', 160)), 6)

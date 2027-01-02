from pathlib import Path
import tempfile
import unittest

from cron import flow_events as flow


class Events(unittest.TestCase):
    def test_scoped_burst_and_replay(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            db = Path(directory) / 'flow.db'
            def event(i, kind, at):
                return dict(id=i, kind=kind, at=at, text='fixture', thread='work', source_id=i)
            first = event('first', 'mail', 10)
            second = event('second', 'calendar', 9)
            flow.ingest(db, 'a', [first], 100)
            flow.ingest(db, 'b', [first], 100)
            flow.ingest(db, 'a', [second], 102)
            self.assertEqual(flow.pending(db, 'a', 102), [])
            self.assertEqual(flow.pending(db, 'a', 1000), [second, first])
            flow.ack(db, 'a', ['first', 'second'])
            flow.ingest(db, 'a', [first, second], 1001)
            self.assertEqual(flow.pending(db, 'a', 2000), [])
            self.assertEqual(flow.pending(db, 'b', 2000), [first])

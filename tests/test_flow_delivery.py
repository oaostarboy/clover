import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cron.flow_delivery import confirmed, delay_warning, enqueue


class OutboxTest(unittest.TestCase):
    def test_fresh_process_sees_host_receipt(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as root:
            db = Path(root) / 'followthrough.sqlite3'
            scope = '["p","charm","chat","account","project"]'
            delivery = enqueue(db, scope, dict(id='job', revision='1', text='Ready'), 1)
            with sqlite3.connect(db) as conn:
                conn.execute('UPDATE flow_outbox SET ack_id=? WHERE delivery_id=?', ('entry', delivery))
            module_dir = Path(__file__).resolve().parents[1] / 'cron'
            script = ('import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); '
                      'from flow_delivery import confirmed; '
                      'assert confirmed(Path(sys.argv[2]), sys.argv[3], sys.argv[4])')
            subprocess.run([sys.executable, '-B', '-c', script, str(module_dir), str(db), scope, delivery],
                           check=True, timeout=10)

    def test_replay_replacement_and_receipt(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as root:
            db = Path(root) / 'followthrough.sqlite3'
            scope = '["p","charm","chat","account","project"]'
            other = '["p","charm","other","account","project"]'
            first = dict(id='job', revision='one', thread='work', text='Ready', source_ids=['job'])
            second = dict(first, revision='two', text='Updated')
            a = enqueue(db, scope, first, 10)
            self.assertEqual(a, enqueue(db, scope, first, 11))
            b = enqueue(db, scope, second, 12)
            self.assertNotEqual(a, b)
            self.assertEqual(a, enqueue(db, scope, first, 13))
            self.assertFalse(confirmed(db, scope, b))
            self.assertFalse(delay_warning(db, scope, b, 16, 5))
            self.assertTrue(delay_warning(db, scope, b, 17, 5))
            with sqlite3.connect(db) as conn:
                rows = conn.execute('SELECT delivery_id, payload FROM flow_outbox').fetchall()
                self.assertEqual(rows, [(b, rows[0][1])])
                self.assertEqual(json.loads(rows[0][1]), second)
                conn.execute('UPDATE flow_outbox SET ack_id=? WHERE delivery_id=?', ('message', b))
            self.assertTrue(confirmed(db, scope, b))
            self.assertFalse(confirmed(db, other, b))
            self.assertFalse(delay_warning(db, scope, b, 60, 5))
            self.assertNotEqual(b, enqueue(db, other, second, 13))

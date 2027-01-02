from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cron import flow_events, flow_pipeline, flow_producers


class ProducersTest(unittest.TestCase):
    def test_sources_share_debounce_and_revocation_is_silent(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            config = {'proactive': {'followthrough': {'enabled': True, 'scope': dict(
                profile='profile', charm='charm', privateChat='dm', account='account',
                project='project'), 'wake_job_id': 'owned'}}}
            scope = flow_pipeline.enrollment(config)[0]
            granted = True
            admits = lambda kind, source: granted and (kind, source) in {
                ('calendar', 'calendar/item'), ('job', 'execution'), ('mail', 'mailbox')}
            with patch.object(flow_producers, 'current_config', lambda _: config), \
                 patch.object(flow_producers, 'arm', return_value=True) as wake:
                p = flow_producers.Producers(home, scope, admits)
                self.assertTrue(p.calendar('calendar/item', '1', 'work', 90, {'deadline': 300}, 100))
                self.assertTrue(p.job('execution', '1', 'work', 100, {'items': ['photos']}, 110))
                p.job('execution', '1', 'work', 100, {'items': ['photos']}, 113)
                callback = p.mail('mailbox', lambda epoch, uid: ('work', 'Update', 101, {'from': 'hello@example.test', 'items': ['photos']}))
                callback(1, [8], 114)
                db = flow_pipeline.database(home)
                self.assertEqual(flow_events.next_ready_at(db, scope), 129)
                self.assertEqual(flow_events.pending(db, scope, 128), [])
                events = flow_events.pending(db, scope, 129)
                self.assertEqual([e['kind'] for e in events], ['calendar', 'job', 'mail'])
                self.assertTrue(all(e['facts']['work_id'] == 'work' for e in events))
                self.assertEqual(wake.call_args.args[-1], 129)
                granted = False
                self.assertFalse(p.job('execution', '2', 'work', 120, {}, 120))
                callback(1, [9], 120)
                self.assertEqual(flow_events.next_ready_at(db, scope), 129)
                granted = True
                config['proactive']['followthrough']['enabled'] = False
                self.assertFalse(p.calendar('calendar/item', '2', 'work', 120, {}, 120))
                self.assertEqual(len(flow_events.pending(db, scope, 200)), 3)

    def test_real_job_store_rearms_only_the_exact_owned_wake(self):
        import time
        from cron import jobs
        from clover_constants import get_clover_home
        from datetime import datetime, timezone
        home = get_clover_home()
        config = {"proactive": {"followthrough": {"enabled": True, "scope": dict(
            profile="profile", charm="charm", privateChat="dm", account="account",
            project="project"), "wake_job_id": "owned"}}}
        scope = flow_pipeline.enrollment(config)[0]
        now = time.time()
        job = dict(id="owned", name="owned", checkin_role="check", deliver="local",
                   schedule=dict(kind="once"), state="completed", enabled=False,
                   repeat=dict(times=1, completed=1))
        jobs.save_jobs([job])
        with patch.object(flow_producers, "current_config", lambda _: config):
            p = flow_producers.Producers(home, scope, lambda *args: True)
            p.job("execution", "1", "work", now, {}, now)
            self.assertFalse(jobs.load_jobs()[0]["enabled"])
            job["followthrough_wake"] = dict(home=str(home.resolve()), scope=scope)
            jobs.save_jobs([job])
            flow_producers.sync_wake(home, now)
            first = jobs.load_jobs()[0]
            p.job("execution", "1", "work", now, {}, now+2)
            self.assertEqual(jobs.load_jobs()[0], first)
            p.job("execution", "2", "work", now, {}, now+5)
            second = jobs.load_jobs()[0]
            self.assertEqual(datetime.fromisoformat(second["next_run_at"]).timestamp() -
                             datetime.fromisoformat(first["next_run_at"]).timestamp(), 5)
            self.assertFalse(flow_producers.ready_to_run(second, home, now+19))
            self.assertTrue(flow_producers.ready_to_run(second, home, now+21))
            config["proactive"]["followthrough"]["enabled"] = False
            self.assertFalse(flow_producers.ready_to_run(second, home, now+21))

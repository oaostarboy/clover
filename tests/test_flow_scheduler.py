import json
import sqlite3
import time
from contextlib import closing

import yaml


def test_verified_mail_wakes_real_scheduler(tmp_path, monkeypatch):
    from cron import flow_pipeline, flow_producers, scheduler, jobs
    home = tmp_path / 'home'
    managed = tmp_path / 'managed'
    home.mkdir()
    managed.mkdir()
    monkeypatch.setenv('CLOVER_HOME', str(home))
    monkeypatch.setenv('CLOVER_MANAGED_DIR', str(managed))
    cfg = {'proactive': {'checkin': {'active_hours': {'start': '00:00', 'end': '00:00'}, 'timezone': 'UTC'},
                         'followthrough': {'enabled': True, 'wake_job_id': 'flow-wake', 'scope': dict(
                             profile='profile', charm='charm', privateChat='123', account='account', project='project')}}}
    path = managed / 'config.yaml'
    now = time.time()
    who = 'maya@example.test'
    mailbox = 'a' * 64
    cfg['proactive']['followthrough']['native_mail'] = {
        'home': str(home), 'fingerprint': mailbox, 'messages': {'1:8': {
            'thread': 'quote', 'at': now-800, 'facts': {'from': who, 'items': ['photos', 'drone']}}}}
    path.write_text(yaml.safe_dump(cfg))
    enrolled = flow_pipeline.enrollment(cfg)
    assert enrolled is not None
    scope = enrolled[0]
    flow_pipeline.ingest_authorized(home, cfg, scope, [dict(id='promise', source_id='promise', thread='quote',
        kind='promise', at=now-900, text='', facts=dict(work_id='quote', verified=True, to=who, items=['photos']))], now-400)
    from gateway.inbox_watcher_controls import Binding
    binding = Binding(None, None)
    monkeypatch.setattr(binding, 'snapshot', lambda: {
        'source': {'account': 'account', 'fingerprint': mailbox},
        'destination': {'chat_id': '123'}})
    flow_producers.attach_mail(binding, home)
    binding.on_followthrough_mail('1', ('8',), now-300)
    assert [j['id'] for j in jobs.load_jobs()] == ['flow-wake']
    scheduler.tick(verbose=False)
    with closing(sqlite3.connect(flow_pipeline.database(home))) as conn:
        row = conn.execute('SELECT payload FROM flow_delivery_authority').fetchone()
        assert row is not None
        preview = json.loads(row[0])
        assert preview['card'].startswith('root = Email(')
        assert 'drone' in preview['text'] and '(not sent)' in preview['text']
        scheduler.tick(verbose=False)
        assert conn.execute('SELECT count(*) FROM flow_outbox').fetchone() == (1,)
        cfg['proactive']['followthrough']['enabled'] = False
        path.write_text(yaml.safe_dump(cfg))
        binding.on_followthrough_mail('1', ('8',), now)
        scheduler.tick(verbose=False)
        assert conn.execute('SELECT count(*) FROM flow_delivery_authority').fetchone() == (0,)
        assert conn.execute('SELECT count(*) FROM flow_outbox').fetchone() == (1,)

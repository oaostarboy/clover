import json
import sqlite3
import time
from contextlib import closing

import yaml


def test_host_snapshot_reaches_scheduled_preview(tmp_path, monkeypatch):
    from cron import flow_pipeline, scheduler
    home = tmp_path / 'home'
    managed = tmp_path / 'managed'
    (home / 'cron').mkdir(parents=True)
    managed.mkdir()
    monkeypatch.setenv('CLOVER_HOME', str(home))
    monkeypatch.setenv('CLOVER_MANAGED_DIR', str(managed))
    scope = dict(profile='p', charm='c', privateChat='private', account='gmail-1', project='project')
    cfg = {'proactive': {'checkin': {'active_hours': {'start': '00:00', 'end': '00:00'}, 'timezone': 'UTC'},
                         'followthrough': {'enabled': True, 'scope': scope, 'read_tools': ['latest_email']}}}
    (managed / 'config.yaml').write_text(yaml.safe_dump(cfg))
    now = time.time()
    enrolled = flow_pipeline.enrollment(cfg)
    assert enrolled is not None
    binding = enrolled[0]
    row = dict(id='mail:provider-id', thread='mail-thread:provider-thread', at=now-600,
               subject='Drone shots for Friday?', recipient='maya@example.test')
    db = flow_pipeline.database(home)
    with closing(sqlite3.connect(db)) as con, con:
        con.execute('CREATE TABLE flow_host_mail(scope TEXT PRIMARY KEY, observed_at REAL, payload TEXT)')
        con.execute('INSERT INTO flow_host_mail VALUES (?,?,?)', (binding, now, json.dumps([row])))
    monkeypatch.setattr(scheduler, '_run_check_or_job', lambda *a, **k: None)
    scheduler.run_job({'checkin_role': 'check'})
    with closing(sqlite3.connect(db)) as con:
        rows = con.execute('SELECT payload FROM flow_outbox').fetchall()
    assert len(rows) == 1
    assert 'Drone shots for Friday?' in rows[0][0]
    assert 'I’ll review' in json.loads(rows[0][0])['card']
    scheduler.run_job({'checkin_role': 'check'})
    with closing(sqlite3.connect(db)) as con, con:
        assert con.execute('SELECT count(*) FROM flow_outbox').fetchone() == (1,)
        con.execute('UPDATE flow_host_mail SET scope=?', (binding.replace('gmail-1', 'gmail-2'),))
    scheduler.run_job({'checkin_role': 'check'})
    with closing(sqlite3.connect(db)) as con:
        assert con.execute('SELECT count(*) FROM flow_delivery_authority').fetchone() == (0,)

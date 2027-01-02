import json
import sqlite3
from contextlib import closing

from cron import flow_pipeline as pipeline


def config():
    return {'proactive': {'checkin': {'active_hours': {'start': '00:00', 'end': '00:00'}, 'timezone': 'UTC'},
                         'followthrough': {'enabled': True, 'scope': dict(zip(
                             ('profile', 'charm', 'privateChat', 'account', 'project'),
                             ('profile', 'charm', 'chat', 'account', 'project')))}}}


def event(kind, at, **facts):
    return dict(id=kind, source_id=kind, thread='quote', kind=kind, text='', at=at,
                facts=dict(work_id='quote', verified=True, **facts))


def test_real_pipeline_authority_receipt_and_invalidation(tmp_path):
    cfg = config()
    enrolled = pipeline.enrollment(cfg)
    assert enrolled is not None
    now = 1800000000
    who = 'maya@example.test'
    events = [event('promise', now-900, items=['photos'], to=who),
              event('mail', now-800, items=['photos', 'drone'], to=who,
                    subject='Revised quote', body='I can include drone shots.', **{'from': who})]
    pipeline.ingest_authorized(tmp_path, cfg, enrolled[0], events, now-400)
    batch = pipeline.pending(tmp_path, enrolled, now)
    assert len(batch) == 2
    gate = lambda: True  # trusted config boundary
    pipeline.advance(tmp_path, enrolled, batch, [], now, gate)
    with closing(sqlite3.connect(pipeline.database(tmp_path))) as conn, conn:
        row = conn.execute('''SELECT o.delivery_id, o.payload, a.payload FROM flow_outbox o
            JOIN flow_delivery_authority a USING(scope, delivery_id)''').fetchone()
        assert row and row[1] == row[2]
        assert json.loads(row[1])['thread'] == 'quote'
        assert 'Email' in row[1]
        conn.executemany('INSERT INTO flow_feedback VALUES (?,?,?,?)', [
            (row[0], 'wrong scope', 'never', now),
            (row[0], enrolled[0], 'send', now),
            (row[0], enrolled[0], 'never', now+1000),
            (row[0], enrolled[0], 'dismissed', now),
        ])
        conn.execute('UPDATE flow_outbox SET ack_id = ? WHERE delivery_id = ?', ('private-chat-entry', row[0]))
    pipeline.advance(tmp_path, enrolled, [], [], now+1, gate)
    with closing(sqlite3.connect(pipeline.database(tmp_path))) as conn:
        assert conn.execute('SELECT count(*) FROM flow_delivery_authority').fetchone() == (0,)
        assert conn.execute('SELECT counted FROM flow_pipeline_delivery').fetchone() == (1,)
        assert conn.execute('SELECT count(*) FROM flow_outbox').fetchone() == (1,)
        assert conn.execute('SELECT decision FROM flow_policy_feedback').fetchone() == ('dismissed',)
    pipeline.advance(tmp_path, enrolled, [], [], now+1001, gate)
    with closing(sqlite3.connect(pipeline.database(tmp_path))) as conn:
        assert conn.execute('SELECT decision FROM flow_policy_feedback').fetchone() == ('dismissed',)


def test_new_source_evidence_revokes_unacknowledged_preview_before_next_pass(tmp_path):
    cfg = config()
    enrolled = pipeline.enrollment(cfg)
    assert enrolled is not None
    scope = enrolled[0]
    now = 1800000000
    who = 'maya@example.test'
    pipeline.advance(tmp_path, enrolled, [event('promise', now-800, items=['photos'], to=who)], [], now, lambda: True)
    with closing(sqlite3.connect(pipeline.database(tmp_path))) as conn:
        assert conn.execute('SELECT count(*) FROM flow_delivery_authority').fetchone() == (1,)
    pipeline.ingest_authorized(tmp_path, cfg, scope,
                               [event('sent', now+1, items=['photos'], to=who)], now+1)
    with closing(sqlite3.connect(pipeline.database(tmp_path))) as conn:
        assert conn.execute('SELECT count(*) FROM flow_delivery_authority').fetchone() == (0,)
    pipeline.advance(tmp_path, enrolled, pipeline.pending(tmp_path, enrolled, now+400), [], now+400, lambda: True)
    with closing(sqlite3.connect(pipeline.database(tmp_path))) as conn:
        assert conn.execute('SELECT count(*) FROM flow_delivery_authority').fetchone() == (0,)

import json
import socket
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pytest
import yaml


@pytest.fixture
def check(tmp_path, monkeypatch):
    from cron import checkin_sources, flow_pipeline, scheduler

    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('CLOVER_HOME', str(home))
    monkeypatch.setenv('CLOVER_MANAGED_DIR', str(tmp_path / 'managed'))
    cfg = {'proactive': {'checkin': {'timezone': 'UTC', 'active_hours': {'start': '08:00', 'end': '20:00'}},
                         'followthrough': {'enabled': True, 'settings': {'optional_suggestions': True},
                                          'scope': dict(profile='p', charm='c', privateChat='chat', account='a', project='p')}}}
    connections = {'mail': False, 'calendar': False, 'tasks': False}
    monkeypatch.setattr(checkin_sources, 'connected', lambda: connections)
    def fail(*args, **kwargs):
        pytest.fail('empty check must not launch an agent')
    monkeypatch.setattr(scheduler, '_run_check_or_job', fail)
    monkeypatch.setattr(socket.socket, 'connect', fail)
    monkeypatch.setattr(socket.socket, 'connect_ex', fail)

    def run(at='2027-01-02T09:00:00+00:00'):
        (home / 'config.yaml').write_text(yaml.safe_dump(cfg))
        monkeypatch.setattr(scheduler.time, 'time', lambda: datetime.fromisoformat(at).timestamp())
        assert scheduler.run_job({'checkin_role': 'check'}) == (True, scheduler.SILENT_MARKER, scheduler.SILENT_MARKER, None)
        with closing(sqlite3.connect(flow_pipeline.database(home))) as conn:
            return [json.loads(row[0]) for row in conn.execute('SELECT payload FROM flow_delivery_authority')]

    return run, cfg, connections, home


def test_hi_then_morning_offers_optional_review(check):
    from cron import flow_local, flow_pipeline
    run, cfg, _, home = check
    db = flow_pipeline.database(home)
    db.parent.mkdir()
    scope, _ = flow_pipeline.enrollment(cfg)
    morning = datetime.fromisoformat('2027-01-02T09:00:00+00:00').timestamp()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('CREATE TABLE flow_local_input(scope, source_id, seq, at, kind, text)')
        conn.execute('INSERT INTO flow_local_input VALUES (?, ?, ?, ?, ?, ?)',
                     (scope, 'greeting', 1, morning - 18 * 3600, 'user', 'Hi'))
    # Fixture: the existing local assessment already found no unfinished work.
    flow_local.remember(db, scope, flow_local.snapshot(db, scope, morning), None)
    [preview] = run()
    assert preview['thread'].startswith('optional-suggestion:')
    assert 'subscription' in preview['text'].lower()
    assert preview['text'].endswith('?')
    assert preview['card'] is None
    assert run() == [preview]  # retry the same unacknowledged delivery
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE flow_outbox SET ack_id='fixture-chat-insertion'")
    assert run() == []
    assert run('2027-01-03T09:00:00+00:00') == []  # same topic, new revision
    assert run('2028-01-01T09:00:00+00:00') == []  # never repeat a shown topic


def test_no_new_records_can_offer_then_cool_down(check):
    from cron import flow_pipeline
    run, _, _, home = check
    [preview] = run('2027-01-07T09:00:00+00:00')
    assert 'subscription' in preview['text'].lower()
    with closing(sqlite3.connect(flow_pipeline.database(home))) as conn, conn:
        conn.execute("UPDATE flow_outbox SET ack_id='fixture-chat-insertion'")
    # Saturday price comparison is a different topic but still on cooldown.
    assert run('2027-01-09T09:00:00+00:00') == []
    [preview] = run('2027-01-16T09:00:00+00:00')
    assert 'comparing' in preview['text']


@pytest.mark.parametrize('gate', ['quiet', 'disabled', 'opt-out', 'connected', 'paused'])
def test_optional_suggestion_stays_quiet(check, gate):
    run, cfg, connections, _ = check
    proactive = cfg['proactive']
    if gate == 'disabled':
        proactive['followthrough']['settings'].clear()
    if gate == 'opt-out':
        proactive['suggestions'] = {'enabled': False}
    if gate == 'connected':
        connections['calendar'] = True
    if gate == 'paused':
        proactive['checkin']['paused_until'] = '2027-01-03T00:00:00+00:00'
    assert run('2027-01-02T05:00:00+00:00' if gate == 'quiet' else '2027-01-02T09:00:00+00:00') == []

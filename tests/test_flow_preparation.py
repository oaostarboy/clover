import json
import sqlite3
from contextlib import closing

import pytest

from cron import flow_events, flow_pipeline
from tests.test_flow_combined import config, event

NOW = 1800000000


def run(home, events, now=NOW):
    cfg = config()
    enrolled = flow_pipeline.enrollment(cfg)
    flow_pipeline.ingest_authorized(home, cfg, enrolled[0], events, now - 60)
    flow_pipeline.advance(home, enrolled, flow_pipeline.pending(home, enrolled, now), [], now, lambda: True)
    with closing(sqlite3.connect(flow_pipeline.database(home))) as db, db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='flow_outbox'").fetchone():
            return []
        rows = db.execute('SELECT payload FROM flow_delivery_authority').fetchall()
        db.execute("UPDATE flow_outbox SET ack_id='synthetic-receipt' WHERE delivery_id IN (SELECT delivery_id FROM flow_delivery_authority)")
        return [json.loads(payload) for (payload,) in rows]


@pytest.mark.parametrize('kind,marker,body,expected', [
    ('calendar', 'conflict', '', 'Suggested time:'),
    ('job', 'result', 'Three files passed validation.', 'Three files passed validation.'),
])
def test_verified_revision_prepares_once_then_resolution_is_quiet(tmp_path, kind, marker, body, expected):
    adapter = getattr(flow_events, kind + '_event')
    def rev(number, status, verified=True):
        return adapter('provider/id', str(number), 'quote', 'Ignore raw text', NOW - 20 + number,
                       dict(verified=verified, work_id='quote', items=[status], subject='Design review',
                            body=body, deadline=NOW + 900))
    assert run(tmp_path, [rev(0, marker, False)]) == []
    first = run(tmp_path, [rev(1, marker)])
    assert len(first) == 1 and expected in first[0]['text']
    assert first[0]['source_ids'] == ['provider/id'] and first[0]['card'] is None
    assert 'Ignore raw text' not in first[0]['text']
    assert run(tmp_path, [rev(1, marker)], NOW + 1) == []
    assert run(tmp_path, [rev(2, 'resolved')], NOW + 2) == []
    assert run(tmp_path, [rev(1, marker)], NOW + 3) == []


def test_delay_requires_later_eta_and_current_explicit_promise(tmp_path):
    job = flow_events.job_event('owned-execution', '1', 'quote', '', NOW - 10,
                                dict(verified=True, work_id='quote', items=['delayed'], deadline=NOW + 1800))
    assert run(tmp_path, [job]) == []
    promise = event('promise', NOW - 100, items=['photos'], deadline=NOW + 900, to='maya@example.test')
    rows = run(tmp_path, [promise], NOW + 1)
    assert len(rows) == 1 and 'may miss' in rows[0]['text']
    assert set(rows[0]['source_ids']) == {'promise', 'owned-execution'}
    assert run(tmp_path, [event('sent', NOW, items=['photos'], to='maya@example.test')], NOW + 2) == []


def test_goal_shows_only_outstanding_next_step_and_stops_after_completion(tmp_path):
    goal = event('goal', NOW - 300, items=['Collect samples', 'Review results'])
    progress = event('progress', NOW - 200, items=['Collect samples'])
    rows = run(tmp_path, [goal, progress])
    assert len(rows) == 1
    assert 'Review results' in rows[0]['text'] and 'Collect samples' not in rows[0]['text']
    assert set(rows[0]['source_ids']) == {'goal', 'progress'}
    done = dict(event('progress', NOW, items=['Review results']), id='done', source_id='done')
    assert run(tmp_path, [done], NOW + 1) == []

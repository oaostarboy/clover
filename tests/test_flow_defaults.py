import json
import sqlite3

import pytest

from cron import checkin_jobs, flow_pipeline, flow_producers, scheduler


@pytest.mark.parametrize('prefs,expected', [({}, True), ({'checkin': {'deliver': 'local'}}, True),
                                             ({'checkin': {'enabled': False}}, False),
                                             ({'followthrough': {'enabled': False}}, False)])
def test_app_defaults(tmp_path, monkeypatch, prefs, expected):
    monkeypatch.setenv('CLOVER_HOME', str(tmp_path))
    monkeypatch.setattr(scheduler, '_expand_routing_tokens', lambda _: [])
    raw = json.dumps({'proactive': prefs})
    path = tmp_path / 'config.yaml'
    path.write_text(raw)
    db = flow_pipeline.database(tmp_path)
    db.parent.mkdir(exist_ok=True)
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE flow_private_chat(bot TEXT PRIMARY KEY)')
        conn.execute("INSERT INTO flow_private_chat VALUES ('one')")
    enrolled = flow_pipeline.enrollment(flow_producers.current_config(tmp_path))
    assert bool(enrolled and enrolled[1]['enabled']) is expected
    if expected:
        assert enrolled is not None
        assert enrolled[1]['_read_tools'] == []
        assert flow_pipeline.still_enrolled(tmp_path, enrolled)
        assert checkin_jobs.seed_default_jobs()
        assert checkin_jobs.find_jobs()['check']['deliver'] == 'local'
        assert not checkin_jobs.seed_default_jobs()
        path.write_text('proactive: {checkin: {enabled: false}}')
        assert not flow_pipeline.still_enrolled(tmp_path, enrolled)
    else:
        assert not checkin_jobs.seed_default_jobs()
        assert path.read_text() == raw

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
        assert enrolled[1]['_optional_suggestions'] is True
        assert flow_pipeline.still_enrolled(tmp_path, enrolled)
        assert checkin_jobs.seed_default_jobs()
        assert checkin_jobs.find_jobs()['check']['deliver'] == 'local'
        assert not checkin_jobs.seed_default_jobs()
        path.write_text('proactive: {checkin: {enabled: false}}')
        assert not flow_pipeline.still_enrolled(tmp_path, enrolled)
    else:
        assert not checkin_jobs.seed_default_jobs()
        assert path.read_text() == raw


@pytest.mark.parametrize('optout', [False, 'false', None])
def test_inferred_binding_preserves_opt_out_without_inheriting_reads(tmp_path, optout):
    db = flow_pipeline.database(tmp_path)
    db.parent.mkdir()
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE flow_private_chat(bot TEXT PRIMARY KEY)')
        conn.execute("INSERT INTO flow_private_chat VALUES ('one')")
    cfg = {'proactive': {'followthrough': {'settings': {'optional_suggestions': optout},
                                          'read_tools': ['latest_email']}}}
    _, settings = flow_pipeline.enrollment(flow_pipeline.private_defaults(tmp_path, cfg))
    assert settings['_read_tools'] == []
    assert settings['_optional_suggestions'] is False


@pytest.mark.parametrize('change', [
    {'scope': {'account': 'connected'}}, {'scope': {'charm': 'other'}},
    {'settings': {'optional_suggestions': False}}, {'settings': False},
    {'read_tools': ['latest_email']}, {'native_mail': True},
])
def test_local_default_does_not_bypass_scope_or_flow_policy(change):
    scope = dict(profile='local', charm='one', privateChat='one', account='clover:local', project='clover:chat')
    flow = {'enabled': True, **change, 'scope': {**scope, **change.get('scope', {})}}
    _, settings = flow_pipeline.enrollment({'proactive': {'followthrough': flow}})
    assert settings['_optional_suggestions'] is False


@pytest.mark.parametrize('suggestions', [{'enabled': False}, {'preferred_timing': 'never'},
                                         {'preferred_timing': {}}, False])
def test_local_default_respects_suggestions_policy(suggestions):
    scope = dict(profile='local', charm='one', privateChat='one', account='clover:local', project='clover:chat')
    _, settings = flow_pipeline.enrollment({'proactive': {'suggestions': suggestions,
                                                        'followthrough': {'enabled': True, 'scope': scope}}})
    assert settings['_optional_suggestions'] is False

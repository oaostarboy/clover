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


def test_assessed_greeting_stays_quiet(check):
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
    flow_local.remember(db, scope, flow_local.snapshot(db, scope, morning), None)
    assert run() == []


def test_no_records_stay_quiet(check):
    assert check[0]() == []


@pytest.mark.parametrize('topic,text,question', [
    ('balcony herbs', 'My basil keeps wilting on the balcony.', 'Want to try tracking when the pot dries out?'),
    ('waltz practice', 'I keep losing the beat while practicing waltzes.', 'Want to try counting aloud before adding steps?'),
])
def test_model_idea_uses_fresh_user_evidence(topic, text, question):
    from cron import flow_drafts, flow_local
    rows = [dict(source_id='turn', seq=1, at=100, kind='user', text=text)]
    response = json.dumps(dict(kind='optional_suggestion', source_ids=['turn'], topic=topic,
                               summary=text, question=question))
    candidate = flow_local.candidate(response, rows, {'turn'}, 100, allow_optional=True)
    assert flow_drafts.prepare(candidate, 100)['text'].endswith(question)
    assert flow_local.candidate(response, rows, set(), 100, allow_optional=True) is None
    assert flow_local.candidate(response, rows, {'turn'}, 100) is None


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


@pytest.mark.parametrize('case', ['opted-out-plan', 'opted-out-idea', 'enabled-idea', 'default-plan',
                                  'read-tools', 'french', 'retitled', 'cancelled', 'unrelated', 'cached',
                                  'bad-settings', 'bad-ideas', 'never', 'disabled'])
def test_fresh_chat_through_scheduler_to_private_outbox(tmp_path, monkeypatch, case):
    from cron import checkin_sources
    from tests.test_flow_initiative import _harness

    monkeypatch.setattr(checkin_sources, 'connected', lambda: dict(mail=False, calendar=False, tasks=False))

    def no_network(*args, **kwargs):
        pytest.fail('scheduled chat check must not use the network')

    monkeypatch.setattr(socket.socket, 'connect', no_network)
    monkeypatch.setattr(socket.socket, 'connect_ex', no_network)
    h = _harness(tmp_path, monkeypatch, host_local=True)
    config_file = tmp_path / 'managed' / 'config.yaml'
    cfg = yaml.safe_load(config_file.read_text())
    enabled = case in ('enabled-idea', 'default-plan', 'read-tools')
    flow = cfg['proactive']['followthrough']
    if case == 'read-tools':
        flow['read_tools'] = ['calendar']
    elif case == 'bad-settings':
        flow['settings'] = []
    elif case in ('bad-ideas', 'never', 'disabled'):
        cfg['proactive']['suggestions'] = {'bad-ideas': [], 'never': {'preferred_timing': 'never'},
                                           'disabled': {'enabled': False}}[case]
    elif not enabled:
        cfg['proactive']['followthrough']['settings'] = {'optional_suggestions': False}
    config_file.write_text(yaml.safe_dump(cfg))
    if not case.endswith('-idea'):
        h.add({'french': 'Je dois préparer une liste pour Maya vendredi.',
               'cancelled': 'The shoot was cancelled.', 'unrelated': 'My basil keeps wilting.'}.get(
                   case, 'I promised Maya a packing checklist for Friday’s shoot but haven’t made it yet.'))
        expected = 'Packing checklist\n- Charge batteries\n- Pack spare cards'
        response = dict(topic='shoot packing', summary='Maya is waiting for the checklist.', preview=expected)
    else:
        h.add('My basil keeps wilting on the balcony.')
        expected = 'Want to track when the basil pot dries out?'
        response = dict(kind='optional_suggestion', source_ids=['user:1'], topic='balcony herbs',
                        summary='The basil keeps wilting.', question=expected)
    if case == 'retitled':
        response['preview'] = 'Before leaving home\n- Bring spare batteries'
    if case == 'cached':
        import time
        from cron import flow_local
        rows = flow_local.snapshot(h.db, h.scope, time.time())
        proposal = flow_local.candidate(json.dumps(dict(response, source_ids=['user:1'])), rows, {'user:1'})
        assert proposal
        flow_local.remember(h.db, h.scope, rows, proposal)
    h.check(response)
    with closing(sqlite3.connect(h.db)) as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='flow_outbox'").fetchone()
        outbox = conn.execute('SELECT scope,payload FROM flow_outbox').fetchall() if exists else []
    if not enabled:
        assert outbox == []
        assert not h.prompts
    else:
        assert len(h.prompts) == 1
        prompt = h.prompts[0].split('Records:\n', 1)[0]
        assert 'Without a stated goal, you may invent' not in prompt
        assert ('"kind":"optional_suggestion"' in prompt) is (case != 'read-tools')
        [(scope, payload)] = outbox
        assert scope == h.scope
        text = json.loads(payload)['text']
        if not case.endswith('-idea'):
            assert text == ('Packing checklist\n\nMaya is waiting for the checklist.\n\n'
                            '• Charge batteries\n• Pack spare cards')
        else:
            assert text.endswith(expected)


@pytest.mark.parametrize('shown', [False, True])
def test_opting_out_drops_a_card_not_shown_yet(tmp_path, monkeypatch, shown):
    from tests.test_flow_initiative import _harness

    h = _harness(tmp_path, monkeypatch, host_local=True)
    h.add('I promised Maya a packing checklist for Friday')
    assert h.check('Packing checklist')
    if not shown:
        with closing(sqlite3.connect(h.db)) as conn, conn:
            conn.execute('UPDATE flow_outbox SET ack_id=NULL')
    config_file = tmp_path / 'managed' / 'config.yaml'
    cfg = yaml.safe_load(config_file.read_text())
    cfg['proactive']['followthrough']['settings'] = {'optional_suggestions': False}
    config_file.write_text(yaml.safe_dump(cfg))
    assert bool(h.check()) is shown
    assert len(h.prompts) == 1

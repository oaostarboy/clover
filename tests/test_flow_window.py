"""Earlier messages stay in view; only new records may spend a call or trigger a card."""
import json
import sqlite3
import sys
import time
import types

import yaml

from cron import flow_local

PLAN = dict(source_id='a', seq=1, at=100, kind='user', text='Picnic with Noor on Friday')
CANCEL = dict(source_id='b', seq=2, at=101, kind='user', text='cancel that')


def test_prompt_marks_new_and_keeps_older_context():
    rows = json.loads(flow_local.prompt([PLAN, CANCEL], {'b'}).split('Records:\n', 1)[1])
    assert [(r['text'], r['new']) for r in rows] == [(PLAN['text'], False), ('cancel that', True)]
    assert 'new' not in PLAN


def test_card_needs_a_new_record_which_is_the_trigger():
    def ask(ids):
        return flow_local.candidate(json.dumps(dict(source_ids=ids, summary='s', preview='p')),
                                    [PLAN, CANCEL], {'a'})
    assert ask(['b']) is None
    assert ask(['a', 'b'])['revision'] == ask(['a'])['revision']


def test_failed_record_is_retried_once_only(tmp_path):
    db = tmp_path / 't.db'
    assert flow_local.claim(db, 's', [PLAN]) == [PLAN]
    flow_local.release(db, 's', [PLAN])
    assert flow_local.claim(db, 's', [PLAN]) == [PLAN]
    flow_local.release(db, 's', [PLAN])
    assert flow_local.claim(db, 's', [PLAN]) == []


def _harness(tmp_path, monkeypatch, outputs):
    from clover_cli import runtime_provider
    from cron import flow_pipeline, scheduler

    home, managed = tmp_path / 'home', tmp_path / 'managed'
    (home / 'cron').mkdir(parents=True)
    managed.mkdir()
    monkeypatch.setenv('CLOVER_HOME', str(home))
    monkeypatch.setenv('CLOVER_MANAGED_DIR', str(managed))
    monkeypatch.setenv('CLOVER_CRON_TIMEOUT', '0')
    cfg = {'proactive': {'checkin': {'timezone': 'UTC', 'min_gap_minutes': 0, 'max_per_day': 10,
                                     'active_hours': {'start': '00:00', 'end': '00:00'}},
                         'followthrough': {'enabled': True, 'scope': dict(
                             profile='p', charm='c', privateChat='chat', account='clover:local',
                             project='clover:chat')}}}
    (managed / 'config.yaml').write_text(yaml.safe_dump(cfg))
    scope = flow_pipeline.enrollment(cfg)[0]
    db = flow_pipeline.database(home)
    calls = []

    class Agent:
        def __init__(self, **kwargs):
            self.tools = []

        def run_conversation(self, prompt):
            rows = json.loads(prompt.split('Records:\n', 1)[1])
            calls.append([(r['text'], r['new']) for r in rows])
            out = outputs.pop(0)
            if isinstance(out, Exception):
                raise out
            if out == 'failed':
                return {'final_response': '', 'failed': True, 'error': 'HTTP 529', 'messages': []}
            if out is None:
                return {'final_response': 'null', 'messages': []}
            cards = json.loads(prompt.split('Live cards:\n', 1)[1].split('\n', 1)[0])
            if out == 'cancel':
                return {'final_response': json.dumps({'retire': [c['card'] for c in cards]}), 'messages': []}
            return {'final_response': json.dumps(dict(summary='why', preview=out,
                    source_ids=[r['source_id'] for r in rows],
                    **({'replaces': cards[0]['card']} if cards else {}))), 'messages': []}

    monkeypatch.setitem(sys.modules, 'run_agent', types.SimpleNamespace(AIAgent=Agent))
    monkeypatch.setattr(runtime_provider, 'resolve_runtime_provider', lambda **kw: {
        'provider': 'test', 'api_key': 'fixture', 'base_url': 'http://fixture.invalid',
        'api_mode': 'chat_completions'})
    now = time.time() - 30

    def add(seq, text):
        with sqlite3.connect(db) as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS flow_local_input (scope TEXT, source_id TEXT,
                seq INTEGER, at REAL, kind TEXT, text TEXT, PRIMARY KEY(scope,source_id))''')
            conn.execute('INSERT INTO flow_local_input VALUES (?,?,?,?,?,?)',
                         (scope, str(seq), seq, now + seq, 'user', text))

    def check():
        scheduler.run_job({'id': 'ci', 'name': 'check', 'schedule_display': 'x',
                           'checkin_role': 'check', 'model': 'fixture'})
        with sqlite3.connect(db) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='flow_delivery_authority'").fetchone():
                return []
            conn.execute("UPDATE flow_outbox SET ack_id='entry' WHERE delivery_id IN "
                         "(SELECT delivery_id FROM flow_delivery_authority)")
            return [json.loads(r[0])['text'] for r in conn.execute('SELECT payload FROM flow_delivery_authority')]

    return add, check, calls


def test_cancel_and_change_see_the_older_plan(tmp_path, monkeypatch):
    add, check, calls = _harness(tmp_path, monkeypatch, ['pack list', 'saturday list', 'cancel'])
    add(1, 'Picnic with Noor on Friday')
    assert 'pack list' in check()[0]
    add(2, 'make it Saturday')
    assert 'saturday list' in check()[0]
    assert calls[1] == [('Picnic with Noor on Friday', False), ('make it Saturday', True)]
    add(3, 'cancel that')
    assert check() == []
    assert calls[2][-1] == ('cancel that', True) and len(calls[2]) == 3
    check()
    assert len(calls) == 3


def test_failed_call_gets_one_retry_across_restarts(tmp_path, monkeypatch):
    add, check, calls = _harness(tmp_path, monkeypatch, [RuntimeError('boom'), 'failed', 'never'])
    add(1, 'Picnic on Friday')
    for _ in range(4):
        check()  # every check reopens the database, as a restarted process does
    assert len(calls) == 2


def test_retry_succeeds(tmp_path, monkeypatch):
    add, check, calls = _harness(tmp_path, monkeypatch, ['failed', 'pack list'])
    add(1, 'Picnic on Friday')
    check()
    assert 'pack list' in check()[0]
    check()
    assert len(calls) == 2


def test_restart_does_not_reassess(tmp_path):
    db = tmp_path / 't.db'
    assert flow_local.claim(db, 's', [PLAN]) == [PLAN]
    code = ('import sys; from pathlib import Path; from cron import flow_local;'
            'print(flow_local.claim(Path(sys.argv[1]), "s", [%r]))' % PLAN)
    import subprocess
    assert subprocess.check_output([sys.executable, '-c', code, str(db)], text=True).strip() == '[]'

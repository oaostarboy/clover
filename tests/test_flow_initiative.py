"""One-shot check command, topic feedback, card lifetime and the usage cap."""
import json
import sqlite3
import sys
import time
import types

import pytest
import yaml


def _harness(tmp_path, monkeypatch, *, host_local=False, **checkin):
    from clover_cli import runtime_provider
    from cron import flow_pipeline, scheduler

    home, managed = tmp_path / 'home', tmp_path / 'managed'
    (home / 'cron').mkdir(parents=True)
    managed.mkdir()
    monkeypatch.setenv('CLOVER_HOME', str(home))
    monkeypatch.setenv('CLOVER_MANAGED_DIR', str(managed))
    monkeypatch.setenv('CLOVER_CRON_TIMEOUT', '0')
    settings = {'timezone': 'UTC', 'min_gap_minutes': 0, 'max_per_day': 3,
                'active_hours': {'start': '00:00', 'end': '00:00'}, **checkin}
    cfg = {'model': {'default': 'fixture'}, 'proactive': {'checkin': settings, 'followthrough': {'enabled': True, 'scope': dict(
        profile='p', charm='c', privateChat='chat', account='clover:local', project='clover:chat')}}}
    if host_local:
        cfg['proactive']['followthrough']['scope'].update(profile='local', charm='chat')
    (managed / 'config.yaml').write_text(yaml.safe_dump(cfg))
    scope = flow_pipeline.enrollment(cfg)[0]
    db = flow_pipeline.database(home)
    (home / 'config.yaml').write_text('model:\n  default: fixture\n')
    state = types.SimpleNamespace(outputs=[], prompts=[], agents=[], db=db, scope=scope, seq=0, home=home)

    class Agent:
        def __init__(self, **kwargs):
            self.tools = []
            self.max_tokens = None
            state.agents.append(self)

        def run_conversation(self, prompt):
            state.prompts.append(prompt)
            rows = records()
            out = state.outputs.pop(0)
            if callable(out):
                out = out(prompt)
            if isinstance(out, str):  # a new card about the newest record
                out = {'summary': 'why ' + out, 'preview': out, 'topic': out,
                       'source_ids': [[r for r in rows if r['new']][-1]['source_id']]}
            elif out and 'preview' in out:
                out = {'source_ids': [[r for r in rows if r['new']][-1]['source_id']], **out}
            return {'final_response': json.dumps(out), 'messages': []}

    def records():
        return json.loads(state.prompts[-1].split('Records:\n', 1)[1])

    monkeypatch.setitem(sys.modules, 'run_agent', types.SimpleNamespace(AIAgent=Agent))
    monkeypatch.setattr(runtime_provider, 'resolve_runtime_provider', lambda **kw: {
        'provider': 'test', 'api_key': 'fixture', 'base_url': 'http://fixture.invalid',
        'api_mode': 'chat_completions'})
    now = time.time() - 300

    def add(text, reply=None):
        state.seq += 1
        with sqlite3.connect(db) as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS flow_local_input (scope TEXT, source_id TEXT,
                seq INTEGER, at REAL, kind TEXT, text TEXT, PRIMARY KEY(scope,source_id))''')
            conn.execute('INSERT INTO flow_local_input VALUES (?,?,?,?,?,?)',
                         (scope, f'user:{state.seq}', state.seq, now + state.seq, 'user', text))
            if reply:
                conn.execute('''CREATE TABLE IF NOT EXISTS flow_local_reply (scope TEXT, source_id TEXT,
                    seq INTEGER, text TEXT, PRIMARY KEY(scope,source_id))''')
                conn.execute('INSERT INTO flow_local_reply VALUES (?,?,?,?)', (scope, f'r{state.seq}', state.seq, reply))

    def check(*outputs):
        """One real check, then the host's part: insert every authorized card and ACK it."""
        state.outputs[:] = outputs
        scheduler.run_job({'id': 'ci', 'name': 'check', 'schedule_display': 'x',
                           'checkin_role': 'check', 'model': 'fixture'})
        with sqlite3.connect(db) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='flow_outbox'").fetchone():
                conn.execute("""UPDATE flow_outbox SET ack_id='followthrough:'||delivery_id WHERE ack_id IS NULL
                    AND delivery_id IN (SELECT delivery_id FROM flow_delivery_authority)""")
        return live()

    def live():
        with sqlite3.connect(db) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='flow_delivery_authority'").fetchone():
                return {}
            return {json.loads(p)['text'].split('\n\n')[1]: (d, e) for d, p, e in conn.execute(
                'SELECT delivery_id,payload,expires_at FROM flow_delivery_authority WHERE expires_at>?',
                (time.time(),))}

    def decide(card, decision):
        """The host's followThroughFeedback write."""
        with sqlite3.connect(db) as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS flow_feedback(delivery_id TEXT NOT NULL,scope TEXT NOT NULL,
                decision TEXT NOT NULL,at REAL NOT NULL,PRIMARY KEY(delivery_id,scope,decision))''')
            conn.execute('INSERT INTO flow_feedback VALUES (?,?,?,?)', (card[0], scope, decision, time.time()))

    state.add, state.check, state.live, state.decide, state.records = add, check, live, decide, records
    return state


def _card_id(prompt, title):
    cards = json.loads(prompt.split('Live cards:\n', 1)[1].split('\n', 1)[0])
    return next(c['card'] for c in cards if title in c['title'])


# --- one-shot command -------------------------------------------------------

def test_one_shot_command_runs_only_the_followthrough_check(tmp_path, monkeypatch):
    from cron import flow_check, scheduler

    h = _harness(tmp_path, monkeypatch)
    ran = []
    monkeypatch.setattr(scheduler, 'tick', lambda *a, **k: ran.append('tick'))
    h.add('I need a picnic list for Friday')
    h.outputs[:] = ['pack list']
    assert flow_check.run_once() == 0
    assert len(h.prompts) == 1 and not ran
    assert not (h.home / 'cron' / 'jobs.json').exists()
    assert flow_check.run_once() == 0  # nothing new: no second call
    assert len(h.prompts) == 1


def test_one_shot_command_does_nothing_without_a_grant(tmp_path, monkeypatch):
    from cron import flow_check

    monkeypatch.setenv('CLOVER_HOME', str(tmp_path))
    monkeypatch.setenv('CLOVER_MANAGED_DIR', str(tmp_path / 'managed'))
    assert flow_check.run_once() == 0


def test_command_and_gateway_job_share_one_lock(tmp_path, monkeypatch):
    import subprocess
    from cron import flow_check

    h = _harness(tmp_path, monkeypatch)
    h.add('I need a picnic list for Friday')
    lock = h.db.with_suffix('.lock')
    holder = subprocess.Popen([sys.executable, '-c', (
        'import fcntl,sys; f=open(sys.argv[1],"a+b"); fcntl.flock(f,fcntl.LOCK_EX); '
        'print("held",flush=True); sys.stdin.read()'), str(lock)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert holder.stdout.readline()
        assert flow_check.run_once() == 0
        assert h.prompts == []
        h.check()
        assert h.prompts == []
    finally:
        holder.stdin.close()
        holder.wait(10)


def test_cli_has_the_command():
    import argparse
    from clover_cli.subcommands.cron import build_cron_parser

    root = argparse.ArgumentParser()
    build_cron_parser(root.add_subparsers(dest='command'), cmd_cron=lambda a: None)
    assert root.parse_args(['cron', 'followthrough']).cron_command == 'followthrough'


# --- feedback ---------------------------------------------------------------

def test_never_silences_one_topic_not_everything(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    h.add('tomato leaves are yellow')
    h.decide(h.check('Tomato leaf guide')['Tomato leaf guide'], 'never')
    h.add('cooking for six on Saturday')  # arrives before the next check
    assert 'Saturday dinner plan' in h.check('Saturday dinner plan')
    assert 'Tomato leaf guide' in h.prompts[-1].split('Records:\n')[0]
    h.add('the tomatoes look yellow again')
    assert 'Yellow tomato leaf guide' not in h.check(
        {'summary': 's', 'preview': 'Yellow tomato leaf guide', 'topic': 'Tomato leaf guide'})


def test_dismissed_near_copy_is_rejected_in_code(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    h.add('tomato leaves are yellow')
    title = 'Yellow bottom tomato leaves: match the pattern, then fix'
    h.decide(h.check({'summary': 's', 'preview': title, 'topic': 'tomato-yellowing'})[title], 'dismissed')
    h.add('still yellow today')
    again = 'Yellow lower tomato leaves: match the pattern, then fix one thing'
    assert again not in h.check({'summary': 's', 'preview': again, 'topic': 'leaf-diagnosis'})


@pytest.mark.parametrize('title,topic', [('Tomato leaf guide', 'tomato leaf guide'), ('Guide: leaf tomato', 'leaf tomato guide')])
def test_later_holds_the_topic_for_a_day_then_lets_it_back(tmp_path, monkeypatch, title, topic):
    h = _harness(tmp_path, monkeypatch, max_per_day=10)
    again = {'summary': 's', 'preview': title, 'topic': topic}
    h.add('tomato leaves are yellow')
    first = h.check('Tomato leaf guide')['Tomato leaf guide']
    h.decide(first, 'later')
    h.add('tomatoes still yellow')
    assert {card[0] for card in h.check(again).values()} <= {first[0]}  # nothing new
    assert 'Tomato leaf guide' in h.prompts[-1].split('Records:\n')[0]
    h.add('cooking for six on Saturday')
    assert 'Saturday dinner plan' in h.check('Saturday dinner plan')  # other topics go on
    with sqlite3.connect(h.db) as conn:
        conn.execute('UPDATE flow_feedback SET at=at-90000')  # the harness dates messages five minutes back
    h.add('tomatoes yellow again')
    assert h.check(again)[title][0] != first[0]


@pytest.mark.parametrize('age,offset,back', [
    (86400, -1, False), (86401, 0, False), (9 * 86400, -1, False),
    (86401, 1, False), (86401, 86399, False),  # heard during the hold
    (86402, 86401, True), (9 * 86400, 8 * 86400, True)])
def test_later_requires_a_trigger_from_after_the_hold_even_for_cached_cards(tmp_path, monkeypatch, age, offset, back):
    from cron import flow_local

    h = _harness(tmp_path, monkeypatch, max_per_day=10)
    h.add('Tomato leaves are yellow')
    first = h.check('Tomato leaf guide')['Tomato leaf guide']
    h.decide(first, 'later')
    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now + age)
    with sqlite3.connect(h.db) as conn:
        conn.execute('UPDATE flow_feedback SET at=?', (now,))
        conn.execute('CREATE TABLE flow_app_record(scope, source_id, at, kind, text, expires)')
        conn.execute('INSERT INTO flow_app_record VALUES (?, ?, ?, ?, ?, ?)',
                     (h.scope, 'file:1', now + offset, 'file', 'Tomato leaf notes', time.time() + 3600))
    rows = flow_local.snapshot(h.db, h.scope, time.time())
    proposal = flow_local.candidate(json.dumps(dict(source_ids=['file:1'], topic='Tomato leaf guide',
                                                    summary='Leaf notes', preview='Tomato leaf guide')),
                                    rows, {'file:1'}, time.time())
    assert proposal
    flow_local.remember(h.db, h.scope, rows, proposal)
    h.check()
    with sqlite3.connect(h.db) as conn:
        count = conn.execute('SELECT count(*) FROM flow_outbox WHERE delivery_id != ?', (first[0],)).fetchone()[0]
    assert count == int(back)


def test_never_outlives_many_newer_choices(tmp_path, monkeypatch):
    from cron import flow_local

    h = _harness(tmp_path, monkeypatch)
    h.add('tomato leaves are yellow')
    h.decide(h.check('Tomato leaf guide')['Tomato leaf guide'], 'never')
    with sqlite3.connect(h.db) as conn:
        for n in range(12):
            conn.execute("INSERT INTO flow_pipeline_delivery SELECT scope,?,replace(candidate,'Tomato leaf guide',?),expires_at,0,1 "
                         "FROM flow_pipeline_delivery WHERE delivery_id NOT LIKE 'x%' LIMIT 1", (f'x{n}', f'subject{n}'))
            conn.execute('INSERT INTO flow_feedback VALUES (?,?,?,?)', (f'x{n}', h.scope, 'later', time.time()))
    titles = [c['title'] for c in flow_local.declined(h.db, h.scope, time.time() + 1)]
    assert len(titles) == 13 and 'Tomato leaf guide' in titles


def test_three_nevers_in_a_row_back_off(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch, max_per_day=10)
    for title in ('alpha garden', 'bravo dinner', 'charlie travel'):
        h.add(title)
        h.decide(h.check(title)[title], 'never')
    calls = len(h.prompts)
    h.add('delta taxes')
    h.check('delta taxes')
    assert len(h.prompts) == calls


# --- card life --------------------------------------------------------------

def test_small_talk_keeps_the_card_and_it_lasts_a_day(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    h.add('lunches are a mess every week')
    first = h.check('Five lunches')['Five lunches']
    assert first[1] - time.time() > 23 * 3600
    h.add('morning!')
    assert h.live()['Five lunches'][0] == first[0]
    assert h.check(None)['Five lunches'][0] == first[0]


def test_plan_deadline_shortens_the_card(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    h = _harness(tmp_path, monkeypatch)
    h.add('meeting in two hours')
    until = datetime.fromtimestamp(time.time() + 7200, timezone.utc).isoformat()
    card = h.check({'summary': 's', 'preview': 'Meeting notes', 'topic': 'm', 'until': until})['Meeting notes']
    assert abs(card[1] - time.time() - 7200) < 60


def test_change_replaces_at_once_and_cancel_removes(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch, min_gap_minutes=90)
    h.add('meeting the landlord Tuesday')
    assert 'Tuesday script' in h.check('Tuesday script')
    h.add('he moved it to Thursday')
    live = h.check(lambda p: {'summary': 's', 'preview': 'Thursday script', 'topic': 'landlord',
                              'replaces': _card_id(p, 'Tuesday script')})
    assert list(live) == ['Thursday script']
    h.add('cancelled, he fixed it')
    assert h.check(lambda p: {'retire': [_card_id(p, 'Thursday script')]}) == {}


def test_replacement_counts_toward_the_daily_cards(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch, max_per_day=2)
    h.add('meeting Tuesday')
    h.check('Tuesday script')
    h.add('now Thursday')
    h.check(lambda p: {'summary': 's', 'preview': 'Thursday script', 'topic': 'x',
                       'replaces': _card_id(p, 'Tuesday script')})
    h.add('now Friday')
    live = h.check(lambda p: {'summary': 's', 'preview': 'Friday script', 'topic': 'x',
                              'replaces': _card_id(p, 'Thursday script')})
    assert live == {}  # outdated card goes; no third card today
    h.add('something else entirely')
    h.check('another')
    assert len(h.prompts) == 3  # cards used and none live: no call


# --- usage ------------------------------------------------------------------

def test_calls_stop_at_eight_a_day(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    for n in range(12):
        h.add(f'chatter {n}')
        h.check(None)
    assert len(h.prompts) == 8


def test_call_cap_is_a_setting(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch, max_checks_per_day=2)
    for n in range(4):
        h.add(f'chatter {n}')
        h.check(None)
    assert len(h.prompts) == 2


def test_no_call_while_a_new_card_could_not_be_shown(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch, min_gap_minutes=90)
    h.add('alpha')
    h.decide(h.check('alpha card')['alpha card'], 'dismissed')
    h.add('bravo')
    h.check('bravo card')
    assert len(h.prompts) == 1  # held by the gap with no live card: wait, don't pay


def test_output_is_capped_and_single_attempt(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    h.add('alpha')
    h.check(None)
    agent = h.agents[-1]
    assert agent.max_tokens == 1500
    assert agent._api_max_retries == 1
    assert agent._max_length_continuations == 1
    assert agent.reasoning_config == {'enabled': True, 'effort': 'low'}  # some models reject 'disabled'


def test_prompt_has_trimmed_replies_and_plain_text(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    h.add('é' * 1500, reply='Already answered: ' + 'z' * 900)
    h.check(None)
    h.add('café again')
    h.check(None)
    prompt = h.prompts[-1]
    assert 'café again' in prompt and '\\u00e9' not in prompt
    assert 'Already answered' in prompt and 'z' * 401 not in prompt
    assert 'é' * 601 not in prompt  # older context is trimmed


def test_taking_back_the_message_removes_its_card(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    h.add('meeting the landlord Tuesday')
    assert h.check('Tuesday script')
    with sqlite3.connect(h.db) as conn:
        conn.execute("DELETE FROM flow_local_input WHERE source_id='user:1'")
    assert h.live() == {}


def test_active_hours_follow_the_computers_zone_when_none_is_set(monkeypatch):
    from datetime import datetime, timezone
    from cron import checkin_gate

    monkeypatch.setenv('TZ', 'Etc/GMT+5')  # UTC-5
    time.tzset()
    monkeypatch.setattr(checkin_gate, 'resolve_tz', lambda name='': None)
    at = lambda hour: datetime(2027, 1, 1, hour, tzinfo=timezone.utc)
    try:
        assert checkin_gate.evaluate({}, at(21), [])[0]      # 16:00 here
        assert not checkin_gate.evaluate({}, at(10), [])[0]  # 05:00 here
    finally:
        monkeypatch.undo()
        time.tzset()

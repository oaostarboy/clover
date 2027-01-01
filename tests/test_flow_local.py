import sqlite3

from cron import flow_local


def add(db, seq, text, *, scope='private', kind='user', at=None):
    with sqlite3.connect(db) as conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS flow_local_input (
          scope TEXT,source_id TEXT,seq INTEGER,at REAL,kind TEXT,text TEXT,
          PRIMARY KEY(scope,source_id))''')
        conn.execute('INSERT INTO flow_local_input VALUES (?,?,?,?,?,?)',
                     (scope, str(seq), seq, at if at is not None else 100 + seq, kind, text))


def test_snapshot_reads_only_recent_scoped_host_records(tmp_path):
    db = tmp_path / 'flow.db'
    assert flow_local.snapshot(db, 'private', 90000) == []
    assert not db.exists()
    add(db, 1, 'stale', at=100)
    add(db, 2, 'other chat', scope='other', at=89900)
    add(db, 3, 'chat goal', at=89901)
    add(db, 4, 'job succeeded', kind='job_result', at=89902)
    add(db, 5, 'future', at=99999)
    add(db, 6, 'assistant chatter', kind='assistant', at=89903)
    assert [row['text'] for row in flow_local.snapshot(db, 'private', 90000)] == ['chat goal', 'job succeeded']


def test_ordinary_check_prepares_unrelated_goals_then_goes_quiet(tmp_path, monkeypatch):
    import json
    import sys
    import time
    import types

    import yaml
    from clover_cli import runtime_provider
    from cron import flow_pipeline, scheduler

    home = tmp_path / 'home'
    (home / 'cron').mkdir(parents=True)
    managed = tmp_path / 'managed'
    managed.mkdir()
    monkeypatch.setenv('CLOVER_HOME', str(home))
    monkeypatch.setenv('CLOVER_MANAGED_DIR', str(managed))
    cfg = {'proactive': {'checkin': {'timezone': 'UTC', 'min_gap_minutes': 0,
        'max_per_day': 10, 'active_hours': {'start': '00:00', 'end': '00:00'}},
        'followthrough': {'enabled': True, 'scope': dict(profile='p', charm='c',
         privateChat='chat', account='clover:local', project='clover:chat')}}}
    (managed / 'config.yaml').write_text(yaml.safe_dump(cfg))
    scope, _ = flow_pipeline.enrollment(cfg)
    db = flow_pipeline.database(home)
    calls = []
    outputs = iter([
        ('The shop opens Monday.', 'Before opening: print a test receipt, void it, and confirm the cash drawer opens.'),
        ('The train replaced the flight.', 'Put the charger and a snack in your day bag; download the train ticket before leaving.'),
        None,
    ])

    class FixtureAgent:
        def __init__(self, **kwargs):
            self.tools = [{'function': {'name': 'read_file'}}]

        def run_conversation(self, prompt):
            assert self.tools == []
            assert not self.valid_tool_names
            rows = json.loads(prompt.split('Records:\n', 1)[1])
            assert all(row['text'] != 'wrong scope' for row in rows)
            calls.append(rows[-1]['text'])
            response = next(outputs)
            cards = json.loads(prompt.split('Live cards:\n', 1)[1].split('\n', 1)[0])
            if response is None:  # cancelled plans remove their cards
                payload = {'retire': [card['card'] for card in cards]} if cards else None
            else:
                payload = dict(summary=response[0], preview=response[1], source_ids=[rows[-1]['source_id']],
                               **({'replaces': cards[0]['card']} if cards else {}))
            return {'final_response': json.dumps(payload), 'messages': []}

    monkeypatch.setitem(sys.modules, 'run_agent', types.SimpleNamespace(AIAgent=FixtureAgent))
    monkeypatch.setattr(runtime_provider, 'resolve_runtime_provider', lambda **kw: {
        'provider': 'test', 'api_key': 'fixture', 'base_url': 'http://fixture.invalid',
        'api_mode': 'chat_completions'})
    monkeypatch.setenv('CLOVER_CRON_TIMEOUT', '0')
    job = {'id': 'ci', 'name': 'check', 'schedule_display': 'scheduled', 'checkin_role': 'check', 'model': 'fixture'}

    def check():
        ok, _, report, error = scheduler.run_job(job)
        assert ok, error
        assert report == scheduler.SILENT_MARKER
        with sqlite3.connect(db) as conn:
            return [json.loads(row[0]) for row in conn.execute('SELECT payload FROM flow_delivery_authority')]

    now = time.time() - 30
    add(db, 1, 'wrong scope', scope='other', at=now)
    assert check() == []
    add(db, 2, 'I installed the checkout terminal. Shop opens Monday.', scope=scope, at=now)
    first, = check()
    assert first['card'] is None and 'test receipt' in first['text']
    assert check() == [first] and len(calls) == 1
    add(db, 3, 'For my trip I switched from flying to taking the train.', scope=scope, at=now+1)
    with sqlite3.connect(db) as conn:
        # A new message alone does not remove a card.
        assert conn.execute('SELECT count(*) FROM flow_delivery_authority').fetchone() == (1,)
    # The host's part: the first card reached the chat.
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE flow_outbox SET ack_id='entry'")
    second, = check()
    assert second['revision'] != first['revision'] and 'train ticket' in second['text']
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE flow_outbox SET ack_id='entry-2' WHERE ack_id IS NULL")
    add(db, 4, 'I cancelled the trip and finished the shop checks.', scope=scope, at=now+2)
    assert check() == [] and check() == [] and len(calls) == 3
    add(db, 5, 'The shop expansion is planned for Friday.', scope=scope, at=now+3)
    cfg['proactive']['checkin']['paused'] = True
    (managed / 'config.yaml').write_text(yaml.safe_dump(cfg))
    assert check() == [] and len(calls) == 3


def test_candidate_rejects_unknown_sources_and_action_fields():
    import json
    rows = [dict(source_id='known', seq=1, at=100, kind='user', text='unfinished goal')]
    base = dict(summary='Reason', preview='Prepared work', source_ids=['known'])
    assert flow_local.candidate(json.dumps({**base, 'source_ids': ['unknown']}), rows, {'known'}) is None
    assert flow_local.candidate(json.dumps({**base, 'action': 'send'}), rows, {'known'}) is None

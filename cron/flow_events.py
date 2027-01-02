"""Durable, scoped debounce queue for admitted follow-through evidence.

Callers own consent, source validation, wake scheduling and single-consumer
serialization. Thread keys must be assigned by trusted correlation, never
inferred from subjects, display names, or model output here.
"""
import json
import math
import sqlite3
from contextlib import closing

QUIET_SECONDS = 15
MAX_WAIT_SECONDS = 60
KINDS = frozenset('mail calendar job promise sent withdraw goal progress pause resume cancel opportunity'.split())
_REQUIRED = frozenset(('id', 'thread', 'kind', 'text', 'at', 'source_id'))


def _key(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        raise ValueError('invalid flow key')
    return value


def _time(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('invalid flow timestamp')
    return value


def _open(db):
    conn = sqlite3.connect(db)
    try:
        conn.execute('''CREATE TABLE IF NOT EXISTS flow_event_queue (
            scope TEXT NOT NULL, id TEXT NOT NULL, thread TEXT NOT NULL,
            at REAL NOT NULL, received REAL NOT NULL, payload TEXT,
            PRIMARY KEY (scope, id))''')
        conn.execute('''CREATE INDEX IF NOT EXISTS flow_event_waiting
            ON flow_event_queue(scope, thread, received) WHERE payload IS NOT NULL''')
    except BaseException:
        conn.close()
        raise
    return conn


def ingest(db, scope, events, now):
    """Insert atomically; duplicate IDs neither replace evidence nor reset debounce."""
    _key(scope)
    _time(now)
    rows = []
    for e in events:
        if (not isinstance(e, dict) or not _REQUIRED <= e.keys()
                or e.keys() - (_REQUIRED | {'facts'}) or e['kind'] not in KINDS
                or not isinstance(e['text'], str) or not isinstance(e.get('facts', {}), dict)):
            raise ValueError('invalid flow event')
        payload = json.dumps(e, ensure_ascii=False, allow_nan=False)
        if len(payload.encode()) > 32768:
            raise ValueError('flow event too large')
        _key(e['source_id'])
        rows.append((scope, _key(e['id']), _key(e['thread']), _time(e['at']), now, payload))
    if rows:
        with closing(_open(db)) as conn, conn:
            conn.executemany('''INSERT INTO flow_event_queue VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope, id) DO NOTHING''', rows)


def pending(db, scope, now):
    """Read a ready snapshot in occurrence order; leave it durable until acked."""
    _key(scope)
    _time(now)
    if not db.exists():
        return []
    with closing(_open(db)) as conn:
        return [json.loads(payload) for (payload,) in conn.execute('''
            WITH ready AS (
                SELECT thread FROM flow_event_queue WHERE scope = ? AND payload IS NOT NULL
                GROUP BY thread HAVING max(received) <= ? OR min(received) <= ?
            )
            SELECT q.payload FROM flow_event_queue q JOIN ready USING (thread)
            WHERE q.scope = ? AND q.payload IS NOT NULL ORDER BY q.at, q.id
        ''', (scope, now - QUIET_SECONDS, now - MAX_WAIT_SECONDS, scope))]


def ack(db, scope, ids):
    """Scrub acknowledged content while retaining scoped replay tombstones."""
    _key(scope)
    rows = [(scope, _key(i)) for i in ids]
    if rows and db.exists():
        with closing(_open(db)) as conn, conn:
            conn.executemany('''UPDATE flow_event_queue SET payload = NULL, thread = ''
                WHERE scope = ? AND id = ? AND payload IS NOT NULL''', rows)


def _source_event(kind, source_id, revision, thread, text, at, facts):
    event_id = json.dumps([kind, _key(source_id), _key(revision)], separators=(',', ':'))
    return dict(id=event_id, source_id=source_id, kind=kind, thread=_key(thread),
                text=text, at=_time(at), facts=facts)


def calendar_event(source_id, revision, thread, text, at, facts):
    """Adapt a permission-checked calendar revision; source_id includes calendar identity."""
    return _source_event('calendar', source_id, revision, thread, text, at, facts)


def job_event(source_id, revision, thread, text, at, facts):
    """Adapt a verified job update; source_id identifies the owned execution."""
    return _source_event('job', source_id, revision, thread, text, at, facts)


def next_ready_at(db, scope):
    """Earliest durable due time, or None; a scheduler should recheck when it fires."""
    _key(scope)
    if not db.exists():
        return None
    with closing(_open(db)) as conn:
        return conn.execute("""
            SELECT min(due) FROM (
                SELECT min(max(received) + ?, min(received) + ?) AS due
                FROM flow_event_queue WHERE scope = ? AND payload IS NOT NULL
                GROUP BY thread
            )
        """, (QUIET_SECONDS, MAX_WAIT_SECONDS, scope)).fetchone()[0]


def inbox_callback(db, scope, mailbox_id, allowed, resolve, wake_at, *, ingest_rows=ingest):
    """Build a gated watcher callback using server-bound scope and correlation.

    Resolve a UID reference to (thread, text, occurrence_time, typed_facts) or
    None; never infer ownership or correlation from visible headers. wake_at
    must request one coalesced existing check, not run an agent synchronously.
    """
    _key(scope)
    _key(mailbox_id)

    def on_new_mail(epoch, uids, now):
        if not allowed():
            return
        rows = []
        for uid in uids:
            source_id = json.dumps([mailbox_id, epoch, uid], separators=(',', ':'))
            match = resolve(epoch, uid)
            if match is not None:
                thread, text, at, facts = match
                rows.append(_source_event('mail', source_id, '1', thread, text, at, facts))
        if not rows or not allowed():
            return
        ingest_rows(db, scope, rows, now)
        due = next_ready_at(db, scope)
        if due is not None and allowed():
            wake_at(max(now, due))

    return on_new_mail

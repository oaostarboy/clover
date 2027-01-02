"""Durable preview hand-off; only the host records a chat insertion receipt."""

import hashlib
import json
import math
import sqlite3
from contextlib import closing


def _scope(scope):
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError('trusted scope required')


def enqueue(db, scope, preview, now):
    """Queue one revision; a replay never resurrects a superseded revision."""
    _scope(scope)
    candidate, revision = preview['id'], preview['revision']
    if not all(isinstance(x, str) and x.strip() for x in (candidate, revision)):
        raise ValueError('candidate id and revision required')
    if not math.isfinite(now):
        raise ValueError('finite timestamp required')
    identity = json.dumps([scope, candidate, revision], separators=(',', ':'))
    delivery_id = 'flow-' + hashlib.sha256(identity.encode()).hexdigest()
    payload = json.dumps(preview, separators=(',', ':'), allow_nan=False)
    db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('''CREATE TABLE IF NOT EXISTS flow_outbox (
            delivery_id TEXT PRIMARY KEY, scope TEXT NOT NULL, payload TEXT NOT NULL,
            created_at REAL NOT NULL, ack_id TEXT)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS flow_delivery_revisions (
            delivery_id TEXT PRIMARY KEY, scope TEXT NOT NULL, candidate TEXT NOT NULL,
            created_at REAL NOT NULL)''')
        conn.execute('''CREATE INDEX IF NOT EXISTS flow_delivery_candidate
            ON flow_delivery_revisions(scope, candidate, created_at)''')
        if conn.execute('SELECT 1 FROM flow_delivery_revisions WHERE delivery_id=?',
                        (delivery_id,)).fetchone():
            return delivery_id
        latest = conn.execute('''SELECT MAX(created_at) FROM flow_delivery_revisions
            WHERE scope=? AND candidate=?''', (scope, candidate)).fetchone()[0]
        conn.execute('INSERT INTO flow_delivery_revisions VALUES (?, ?, ?, ?)',
                     (delivery_id, scope, candidate, now))
        if latest is not None and latest > now:
            return delivery_id
        conn.execute('''DELETE FROM flow_outbox WHERE scope=? AND coalesce(ack_id, '')=''
            AND delivery_id IN (SELECT delivery_id FROM flow_delivery_revisions
                WHERE scope=? AND candidate=?)''', (scope, scope, candidate))
        conn.execute('''INSERT INTO flow_outbox (delivery_id, scope, payload, created_at)
            VALUES (?, ?, ?, ?) ON CONFLICT(delivery_id) DO NOTHING''',
                     (delivery_id, scope, payload, now))
    return delivery_id


def _receipt(db, scope, delivery_id):
    _scope(scope)
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
            return conn.execute('''SELECT ack_id, created_at FROM flow_outbox
                WHERE scope=? AND delivery_id=?''', (scope, delivery_id)).fetchone()
    except sqlite3.OperationalError as exc:
        if not db.exists() or str(exc) == 'no such table: flow_outbox':
            return None
        raise


def confirmed(db, scope, delivery_id):
    """True only after the trusted host records a durable chat message id."""
    row = _receipt(db, scope, delivery_id)
    return bool(row and row[0])


def delay_warning(db, scope, delivery_id, now, after):
    """Whether the current pending delivery is overdue; does not send a warning."""
    if not math.isfinite(now) or not math.isfinite(after) or after < 0:
        raise ValueError('finite now and nonnegative delay required')
    row = _receipt(db, scope, delivery_id)
    return bool(row and not row[0] and now - row[1] >= after)

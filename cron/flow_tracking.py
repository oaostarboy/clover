"""Reconcile source-grounded, scoped commitments and goals; never dispatch actions."""

from collections import defaultdict
from contextlib import closing
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import sqlite3
from typing import Any

_SNAPSHOTS = {'calendar', 'job'}
_KINDS = {'promise', 'mail', 'sent', 'withdraw', 'goal', 'progress', 'pause', 'resume', 'cancel'} | _SNAPSHOTS


def _dump(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def _string(value, limit=512):
    return value if isinstance(value, str) and value.strip() and len(value) <= limit else None


def _number(value):
    return value if type(value) in (int, float) and abs(value) <= 1e15 and isfinite(value) else None


def _normalize(event):
    kind = event.get('kind')
    if not isinstance(kind, str) or kind not in _KINDS:
        return None
    result = {key: _string(event.get(key)) for key in ('id', 'thread', 'source_id')}
    at = _number(event.get('at'))
    raw = event.get('facts')
    if not all(result.values()) or at is None or not isinstance(raw, dict):
        return None
    work = _string(raw.get('work_id'))
    if work is None:
        return None
    facts: dict[str, Any] = {'work_id': work}
    for key, limit in [('summary', 512), ('to', 512), ('from', 512), ('subject', 512), ('body', 8000)]:
        value = _string(raw.get(key), limit)
        if value is not None:
            facts[key] = value
    deadline = _number(raw.get('deadline'))
    if deadline is not None:
        facts['deadline'] = deadline
    items = raw.get('items')
    if isinstance(items, list) and len(items) <= 100 and all(_string(item, 200) for item in items):
        facts['items'] = sorted(set(items))
    if raw.get('verified') is True:
        facts['verified'] = True
    # Never persist the source body in `text` or arbitrary model-proposed fields.
    return dict(result, kind=kind, at=at, facts=facts)


def _candidate(scope, work_id, events, now):
    origin = None
    draft: dict[str, Any] = {}
    required = {}
    proofs = {}
    changes = []
    paused = stopped = held = False
    terminal_at = None
    for event in events:
        kind, at, f = event['kind'], event['at'], event['facts']
        items = f.get('items')
        if kind in ('promise', 'goal'):
            if not items or (kind == 'promise' and not f.get('to')):
                continue
            if origin and (kind != origin['kind'] or event['thread'] != origin['thread']
                           or f.get('to') != origin['facts'].get('to') or at <= origin['at']):
                continue
            if terminal_at is not None and at <= terminal_at:
                continue
            origin = event
            required = dict.fromkeys(items, at)
            proofs = {}
            changes = [event]
            paused = stopped = held = False
            draft = dict(f)
            continue
        if not origin or not f.get('verified') or stopped or at <= origin['at']:
            continue
        goal = origin['kind'] == 'goal'
        same_thread = event['thread'] == origin['thread']
        party = origin['facts'].get('to')
        terms_changed = any(key in f and f[key] != draft.get(key)
                            for key in ('deadline', 'subject', 'body'))
        if kind in ('pause', 'resume', 'cancel') and same_thread:
            if kind == 'cancel':
                stopped, terminal_at = True, at
            elif goal and paused != (kind == 'pause'):
                paused = kind == 'pause'
                changes.append(event)
        elif not goal and kind in ('mail', 'withdraw') and same_thread and f.get('from') == party:
            if kind == 'withdraw':
                stopped, terminal_at = True, at
            elif items is None:
                held = True
            elif held or set(items) != required.keys() or terms_changed:
                held = False
                if terms_changed:
                    # Same deliverables but different material terms need fresh proof.
                    required = dict.fromkeys(items, at)
                    proofs.clear()
                else:
                    required = {item: required.get(item, at) for item in items}
                    proofs = {item: proof for item, proof in proofs.items() if item in required}
                changes.append(event)
                draft['verified_reply'] = bool(f.get('body'))
                for key in ('subject', 'body'):
                    draft.pop(key, None)  # Don't reuse a draft for superseded scope.
                draft.update({k: f[k] for k in ('from', 'subject', 'body', 'summary', 'deadline') if k in f})
                if items and not f.get('body'):
                    draft['verified_reply'] = True
                    draft['body'] = ('Thanks for the update. I’ll review the revised scope ('
                                     + ', '.join(sorted(items)) + ') and follow up to confirm.')
        elif ((goal and kind == 'progress' and same_thread)
              or (not goal and kind == 'sent' and f.get('to') == party)):
            for item in items or ():
                if item in required and at > required[item]:
                    proofs.setdefault(item, event)

    if not origin or paused or stopped or held:
        return None
    deadline = draft.get('deadline')
    if deadline is not None and now >= deadline:
        return None
    missing = sorted(required.keys() - proofs.keys())
    if not missing:
        return None
    kind = origin['kind']
    sources = list(dict.fromkeys(e['source_id'] for e in changes + list(proofs.values())))
    facts = dict(draft, items=sorted(required), missing=missing)
    identity = sha256(_dump([scope, work_id, kind]).encode()).hexdigest()
    revision = sha256(_dump([identity, facts, sources, [e['id'] for e in changes],
                             sorted((i, e['id'], e['at']) for i, e in proofs.items())]).encode()).hexdigest()
    result = dict(id=identity, thread=origin['thread'], kind=kind,
                  summary=draft.get('summary', 'Goal follow-up' if kind == 'goal' else 'Commitment follow-up'),
                  revision=revision, source_ids=sources, facts=facts)
    if deadline is not None:
        result['deadline'] = deadline
    return result


def _preparations(scope, snapshots, candidates, now):
    """Interpret the adapter's singleton items marker; deadline is start or ETA."""
    promises = {(c['thread'], c['facts']['work_id']): c for c in candidates
                if c['kind'] == 'promise' and 'deadline' in c}
    replacements = set()
    prepared = []
    for (kind, source), (_, event) in sorted(snapshots.items()):
        if event is None:
            continue
        f, thread = event['facts'], event['thread']
        marker, timing = f.get('items'), f.get('deadline')
        title = _string(f.get('subject'), 240)
        deadline = event['at'] + 86400
        sources = [source]
        basis = None
        replaced = None
        if kind == 'calendar' and marker == ['conflict'] and title and timing is not None and now < timing <= 253402300799:
            summary = f'Calendar conflict: {title}'
            facts = {'alternative_at': timing, 'meeting_notes': f.get('body')}
            deadline = min(deadline, timing)
        elif kind == 'job' and marker == ['result'] and title and _string(f.get('body'), 6000):
            summary = f'Job result: {title}'
            facts = {'job_result': f['body']}
        elif kind == 'job' and marker == ['delayed'] and timing is not None and timing <= 253402300799:
            promise = promises.get((thread, f['work_id']))
            if (not promise or promise['facts'].get('verified') is not True
                    or timing <= promise['deadline']):
                continue
            summary = 'This job may miss your promised deadline.'
            facts = {'eta': timing, 'promised_at': promise['deadline']}
            deadline = min(deadline, promise['deadline'])
            basis = promise['revision']
            replaced = promise['id']
            sources += promise['source_ids']
        else:
            continue
        if deadline <= now:
            continue
        if replaced is not None:
            replacements.add(replaced)
        identity = sha256(_dump([scope, kind, source, thread]).encode()).hexdigest()
        revision = sha256(_dump([identity, summary, facts, sources, basis]).encode()).hexdigest()
        prepared.append(dict(id=identity, thread=thread, kind=kind, summary=summary,
                             revision=revision, source_ids=list(dict.fromkeys(sources)),
                             facts=facts, deadline=deadline))
    return prepared + [c for c in candidates if c['id'] not in replacements]


def reconcile(db: Path, scope: str, events: list[dict], now: float) -> list[dict]:
    """Ingest immutable typed records and return the current open candidates.

    Caller establishes scope and provenance. A work_id is a server-resolved
    relationship, not a guess from similar text. `verified` is owner-checked.
    """
    if not isinstance(scope, str) or not scope.strip() or _number(now) is None:
        raise ValueError('reconcile requires trusted scope and finite UTC time')
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('''CREATE TABLE IF NOT EXISTS flow_tracking_events (
            scope TEXT NOT NULL, event_id TEXT NOT NULL, at REAL NOT NULL,
            payload TEXT NOT NULL, PRIMARY KEY (scope, event_id))''')
        for event in events:
            normalized = _normalize(event) if isinstance(event, dict) else None
            if normalized is not None:
                conn.execute('INSERT OR IGNORE INTO flow_tracking_events VALUES (?, ?, ?, ?)',
                             (scope, normalized['id'], normalized['at'], _dump(normalized)))
        groups = defaultdict(list)
        latest = {}
        for (payload,) in conn.execute('''SELECT payload FROM flow_tracking_events
                WHERE scope = ? AND at <= ? ORDER BY at, event_id''', (scope, now)):
            event = json.loads(payload)
            if event['kind'] in _SNAPSHOTS:
                if event['facts'].get('verified') is not True:
                    continue
                key = (event['kind'], event['source_id'])
                at = event['at']
                previous_at, previous = latest.get(key, (None, None))
                # Opaque revision IDs do not order simultaneous updates.
                if previous_at == at and (previous is None or
                        (previous['thread'], previous['facts']) != (event['thread'], event['facts'])):
                    event = None
                latest[key] = (at, event)
            else:
                groups[event['facts']['work_id']].append(event)
        candidates = [candidate for work_id, records in sorted(groups.items())
                      if (candidate := _candidate(scope, work_id, records, now)) is not None]
        return _preparations(scope, latest, candidates, now)

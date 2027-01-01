"""Consume only top-level observations attached by the private host read caller."""

import json

KINDS = {'latest_email': 'mail', 'read_email': 'mail', 'calendar_events': 'calendar'}
_FIELDS = {'id', 'thread', 'source_id', 'text', 'kind', 'at', 'facts'}


def evidence(tool, payload, scope, now):
    """Validate an authenticated host response, never a model-supplied object."""
    if tool not in KINDS or not isinstance(payload, dict) or not isinstance(scope, str):
        return []
    if payload.get('followthrough_scope') != scope:
        return []
    try:
        parts = json.loads(scope)
    except (ValueError, RecursionError):
        return []
    if (not isinstance(parts, list) or len(parts) != 5
            or not all(isinstance(p, str) and p.strip() for p in parts)
            or payload.get('followthrough_account') != parts[3]):
        return []
    rows = payload.get('followthrough_events')
    if not isinstance(rows, list) or len(rows) > 32:
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict) or row.keys() != _FIELDS or row['kind'] != KINDS[tool]:
            continue
        if any(not isinstance(row[k], str) or not 0 < len(row[k]) <= 512
               for k in ('id', 'thread', 'source_id', 'text')):
            continue
        if type(row['at']) not in (int, float) or not 0 < row['at'] <= now:
            continue
        facts = row['facts']
        if not isinstance(facts, dict) or not facts.keys() <= {'subject', 'deadline'}:
            continue
        if 'subject' in facts and (not isinstance(facts['subject'], str) or len(facts['subject']) > 512):
            continue
        if 'deadline' in facts and (row['kind'] != 'calendar' or type(facts['deadline']) not in (int, float)
                                    or not row['at'] < facts['deadline'] <= 1e12):
            continue
        out.append(row)
    return out


def scheduled_mail(db, scope, now):
    """Read the bounded current snapshot; absence is not mailbox evidence."""
    import re
    import sqlite3
    from contextlib import closing

    if not db.is_file():
        return []
    try:
        with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
            row = conn.execute('SELECT observed_at,payload FROM flow_host_mail WHERE scope=?', (scope,)).fetchone()
        if (row is None or type(row[0]) not in (float, int) or not 0 <= now - row[0] < 300
                or not isinstance(row[1], str) or len(row[1]) > 12000):
            return []
        records = json.loads(row[1])
    except (sqlite3.Error, ValueError, RecursionError):
        return []
    if not isinstance(records, list) or len(records) > 5:
        return []
    candidates = []
    for record in records:
        if not isinstance(record, dict) or record.keys() != {'id', 'thread', 'at', 'subject', 'recipient'}:
            continue
        source, thread, at, subject, recipient = (record[k] for k in ('id', 'thread', 'at', 'subject', 'recipient'))
        if not all(isinstance(x, str) and 0 < len(x) <= 254 and not any(ord(c) < 32 for c in x)
                   for x in (source, thread, subject, recipient)):
            continue
        if not (source.startswith('mail:') and thread.startswith('mail-thread:') and
                re.fullmatch(r'[A-Za-z0-9._+\-]+@[A-Za-z0-9.\-]+', recipient) and
                subject.rstrip().endswith('?') and type(at) in (int, float) and 0 <= now - at < 86400):
            continue
        candidates.append(dict(id=thread, thread=thread, revision=source, kind='mail',
                               summary='Unread question: ' + subject, source_ids=[source], deadline=at + 86400,
                               facts=dict(subject='Re: ' + subject, to=recipient, verified=True,
                                          body='Thanks for checking in. I’ll review your question and get back to you.')))
    return candidates

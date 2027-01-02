"""Choose private follow-through previews, never authorize actions.

The caller owns consent, evidence, latest revisions, serialization with delivery,
and proof of durable chat insertion before recording `shown`.
"""
from __future__ import annotations

import math
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cron import checkin_gate
from cron.flow_optional import KIND as OPTIONAL_SUGGESTION, WEEK

_DAY = 86400
_TOPIC_PREFIX = "optional-suggestion:"


def _topic_words(thread):
    # Match simple word reorderings, not speculative semantic similarities.
    return tuple(sorted(thread[len(_TOPIC_PREFIX):].split("-"))) if thread.startswith(_TOPIC_PREFIX) else (thread,)


@contextmanager
def _transaction(db):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS flow_policy_feedback (
            scope TEXT NOT NULL, id TEXT NOT NULL, revision TEXT NOT NULL,
            thread TEXT NOT NULL, kind TEXT NOT NULL, shown REAL NOT NULL,
            last_shown REAL NOT NULL, decision TEXT NOT NULL, decided REAL NOT NULL,
            PRIMARY KEY(scope,id,revision))""")
        yield conn


def _identity(candidate):
    values = tuple(candidate.get(key) for key in ("id", "revision", "thread", "kind"))
    if not all(isinstance(v, str) and v.strip() for v in values):
        raise ValueError("invalid candidate identity")
    return values


def _validate(scope, now):
    if not isinstance(scope, str) or not scope.strip() or not math.isfinite(now):
        raise ValueError("invalid scope or time")


def feedback(db, scope, candidate, decision, now):
    """Record an acknowledged insertion or authenticated choice on that preview."""
    _validate(scope, now)
    id_, revision, thread, kind = _identity(candidate)
    if decision not in {"shown", "accepted", "dismissed", "later", "never"}:
        raise ValueError("invalid feedback decision")
    with _transaction(db) as conn:
        if decision == "shown":
            conn.execute("""INSERT INTO flow_policy_feedback VALUES (?,?,?,?,?,?,?,'shown',?)
                ON CONFLICT(scope,id,revision) DO UPDATE SET
                last_shown=excluded.last_shown, decision='shown', decided=excluded.decided
                WHERE decision='later' AND excluded.last_shown >= decided + ?
                  AND excluded.last_shown >= last_shown + ?
                  AND thread=excluded.thread AND kind=excluded.kind""",
                (scope, id_, revision, thread, kind, now, now, now, _DAY,
                 WEEK if kind == OPTIONAL_SUGGESTION else 0))
        else:
            conn.execute("""UPDATE flow_policy_feedback SET decision=?, decided=?
                WHERE scope=? AND id=? AND revision=? AND thread=? AND kind=?
                  AND decision='shown' AND last_shown <= ?""",
                (decision, now, scope, id_, revision, thread, kind, now))


def select(db, scope, candidates, now, settings):
    """Return at most one current candidate; selecting does not charge a send."""
    _validate(scope, now)
    if settings.get("enabled") is not True or settings.get("paused") is True:
        return []
    cfg = checkin_gate.merged_settings(settings)
    try:
        stamp = datetime.fromtimestamp(now, timezone.utc)
        tz = ZoneInfo(cfg["timezone"]) if cfg["timezone"] else checkin_gate.resolve_tz()
        paused = cfg["paused_until"]
        if paused:
            until = datetime.fromisoformat(paused)
            if until.tzinfo is None or until > stamp:
                return []
        for key in ("max_per_day", "min_gap_minutes"):
            if type(cfg[key]) is not int or cfg[key] < 0:
                return []
        # Pin the resolved timezone when available so gate and cap agree.
        if isinstance(tz, ZoneInfo):
            cfg["timezone"] = tz.key
        if not checkin_gate.evaluate(cfg, stamp, [])[0]:
            return []
    except (ValueError, TypeError, KeyError, OverflowError, ZoneInfoNotFoundError):
        return []

    with _transaction(db) as conn:
        history = conn.execute("""SELECT id,revision,thread,kind,last_shown,decision,decided,shown
            FROM flow_policy_feedback WHERE scope=?""", (scope,)).fetchall()
    # Both the original and latest display count during a one-day deferral.
    sends = [datetime.fromtimestamp(t, timezone.utc)
             for row in history for t in {row[4], row[7]}]
    if not checkin_gate.evaluate(cfg, stamp, sends)[0]:
        return []
    seen = {(row[0], row[1]): row for row in history}
    muted = {(row[2], row[3]) for row in history if row[5] == "never"}
    refused_topics = {_topic_words(row[2]) for row in history
                      if row[3] == OPTIONAL_SUGGESTION and row[5] in {"never", "dismissed"}}
    optional_history = [row for row in history if row[3] == OPTIONAL_SUGGESTION]
    last_optional = max((row[4] for row in optional_history), default=-math.inf)
    ordered_optional = sorted(optional_history, key=lambda row: row[4])
    latest_by_thread = {row[2]: row for row in ordered_optional}
    latest_by_topic = {_topic_words(row[2]): row for row in ordered_optional}
    preference = {}
    for _, _, _, kind, _, decision, decided, _ in history:
        if now - 30 * _DAY <= decided <= now and decision in {"accepted", "dismissed"}:
            preference[kind] = preference.get(kind, 0) + (1 if decision == "accepted" else -1)

    eligible = []
    for candidate in candidates:
        try:
            id_, revision, thread, kind = _identity(candidate)
            facts = candidate["facts"]
            sources = candidate["source_ids"]
            if not isinstance(facts, dict) or not isinstance(sources, list) or not sources:
                continue
            if not all(isinstance(s, str) and s.strip() for s in sources):
                continue
            if not isinstance(candidate["summary"], str) or not candidate["summary"].strip():
                continue
            if (thread, kind) in muted or facts.get("quiet_refresh") is True or facts.get("meaningful_change") is False:
                continue
            if kind == OPTIONAL_SUGGESTION:
                topic = _topic_words(thread)
                latest = latest_by_thread.get(thread)
                if topic in refused_topics or now < last_optional + WEEK:
                    continue
                # Later follows reordered words, but ordinary repeat rules use the exact thread.
                topic_feedback = latest_by_topic.get(topic)
                if topic_feedback and topic_feedback[5] == "later" and now < topic_feedback[6] + _DAY:
                    continue
                if latest and (latest[5] != "later" or now < latest[6] + _DAY):
                    continue
            previous = seen.get((id_, revision))
            if previous and (previous[5] != "later" or now < previous[6] + _DAY):
                continue
            deadline = candidate.get("deadline")
            if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline)):
                continue
            if kind == OPTIONAL_SUGGESTION and deadline is not None and deadline <= now:
                continue
            urgent = deadline is not None and deadline <= now + _DAY
            weight = max(-2, min(2, preference.get(kind, 0)))
            rank = (not urgent, -weight, deadline if deadline is not None else math.inf, id_, revision)
            eligible.append((rank, candidate))
        except (AttributeError, KeyError, ValueError, OverflowError):
            continue
    return [min(eligible, key=lambda item: item[0])[1]] if eligible else []

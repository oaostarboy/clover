"""Structured slash-command card payloads for ACP clients.

Cards are carried as additive Clover metadata under
``AgentMessageChunk.field_meta["clover"]["commandCard"]`` (serialized on the
wire as ``_meta.clover.commandCard``), matching the repository's existing
``_meta.clover.helper`` and ``_meta.clover.sessionProvenance`` conventions.

Every slash command continues to send its plain-text fallback in
``content.text``, so existing ACP clients keep working unchanged while iOS and
Desktop can render native gauge/list/moment/picker cards from typed fields.
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

from acp.schema import AgentMessageChunk, TextContentBlock

COMMAND_CARD_VERSION = 1

CARD_KINDS = frozenset({"gauge", "list", "moment", "picker", "plain"})

_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_STAT_LINE_RE = re.compile(r"^\s*(.+?)\s+\|\s+(?:(\d+)(?:\s+([+-]+))?|Bin\b.*)$")


@dataclass
class CommandOutcome:
    """Result of executing an ACP slash command.

    ``text`` is always populated as the backward-compatible plain-text reply.
    ``card`` is the optional structured ``commandCard`` dict attached under
    ``_meta.clover.commandCard``.
    ``follow_up_prompt`` (when set) is run as a normal agent turn right after
    sending the command reply (used by model-turn commands like ``/plan``,
    ``/learn``, ``/init``, ``/moa``, ``/goal <text>``, and ``/blueprint`` seeds).
    """

    text: str
    card: Optional[dict[str, Any]] = None
    follow_up_prompt: Optional[str] = None
    session_info_changed: bool = False


def build_command_card(
    command: str,
    *,
    kind: str = "plain",
    title: str = "",
    summary: Optional[str] = None,
    data: Optional[Mapping[str, Any]] = None,
    actions: Optional[Sequence[Mapping[str, Any]]] = None,
) -> dict[str, Any]:
    """Build a normalized ``commandCard`` payload dict."""
    normalized_kind = kind if kind in CARD_KINDS else "plain"
    card: dict[str, Any] = {
        "version": COMMAND_CARD_VERSION,
        "command": str(command).lstrip("/").lower(),
        "kind": normalized_kind,
        "title": title or f"/{str(command).lstrip('/')}",
        "data": dict(data or {}),
    }
    if summary:
        card["summary"] = str(summary)
    if actions:
        card["actions"] = [dict(a) for a in actions]
    return card


def wrap_command_meta(card: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    """Wrap a ``commandCard`` payload under the ``_meta.clover`` namespace."""
    if not card:
        return None
    return {"clover": {"commandCard": dict(card)}}


def make_command_update(
    text: str,
    card: Optional[Mapping[str, Any]] = None,
) -> AgentMessageChunk:
    """Create an ACP ``AgentMessageChunk`` carrying text + optional ``commandCard``."""
    return AgentMessageChunk(
        session_update="agent_message_chunk",
        content=TextContentBlock(type="text", text=text),
        field_meta=wrap_command_meta(card),
    )


def parse_diff_files(
    *,
    stat: str = "",
    diff: str = "",
    untracked: Optional[Sequence[str]] = None,
) -> list[dict[str, Any]]:
    """Extract per-file ``{path, additions, deletions, untracked}`` entries.

    Prefers exact ``+``/``-`` counts from unified ``diff`` text when present,
    falling back to ``git diff --stat`` summary lines when only stat output is
    available.
    """
    by_path: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def _ensure(path: str, *, is_untracked: bool = False) -> dict[str, Any]:
        entry = by_path.get(path)
        if entry is None:
            entry = {
                "path": path,
                "additions": 0,
                "deletions": 0,
                "untracked": is_untracked,
            }
            by_path[path] = entry
            order.append(path)
        elif is_untracked:
            entry["untracked"] = True
        return entry

    if diff:
        current: Optional[dict[str, Any]] = None
        for line in diff.splitlines():
            m = _DIFF_HEADER_RE.match(line)
            if m:
                current = _ensure(m.group(2))
                continue
            if current is None:
                continue
            if line.startswith("+++") or line.startswith("---"):
                continue
            if line.startswith("+"):
                current["additions"] += 1
            elif line.startswith("-"):
                current["deletions"] += 1

    if stat:
        for line in stat.splitlines():
            m = _STAT_LINE_RE.match(line)
            if not m:
                continue
            path = m.group(1).strip()
            if path.startswith("...") or "changed," in path:
                continue
            entry = _ensure(path)
            if not diff and m.group(2):
                marks = m.group(3) or ""
                if marks:
                    total = int(m.group(2))
                    plus = marks.count("+")
                    minus = marks.count("-")
                    if plus + minus > 0:
                        est_add = round(total * plus / (plus + minus))
                        entry["additions"] = est_add
                        entry["deletions"] = max(0, total - est_add)

    for path in untracked or ():
        _ensure(str(path), is_untracked=True)

    return [by_path[p] for p in order]


def extract_pending_write_items(subsystem: str) -> tuple[bool, list[dict[str, Any]]]:
    """Read ``tools.write_approval`` gate status and pending items safely."""
    try:
        from tools import write_approval as wa

        enabled = bool(wa.write_approval_enabled(subsystem))
        raw_items = wa.list_pending(subsystem) or []
    except Exception:
        return False, []

    items: list[dict[str, Any]] = []
    for rec in raw_items:
        if not isinstance(rec, Mapping):
            continue
        item_id = str(rec.get("id") or "")
        payload = rec.get("payload") if isinstance(rec.get("payload"), Mapping) else {}
        skill_name = str(
            rec.get("skill")
            or payload.get("name")
            or payload.get("target")
            or rec.get("name")
            or ""
        )
        action = str(rec.get("action") or payload.get("action") or "write")
        summary = str(
            rec.get("summary")
            or rec.get("gist")
            or payload.get("description")
            or payload.get("content")
            or ""
        ).strip()
        if len(summary) > 160:
            summary = summary[:157] + "..."
        items.append(
            {
                "id": item_id,
                "skill": skill_name,
                "action": action,
                "summary": summary,
            }
        )
    return enabled, items


def build_status_card(
    *,
    version: str,
    session_id: str,
    model: str,
    provider: str,
    cwd: str,
    message_count: int,
    user_turns: int,
    running: bool,
    queued: int,
    tokens: Optional[int] = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "version": version,
        "sessionId": session_id,
        "model": model,
        "provider": provider,
        "cwd": cwd,
        "messageCount": message_count,
        "userTurns": user_turns,
        "running": bool(running),
        "queued": int(queued),
    }
    if isinstance(tokens, int):
        data["tokens"] = tokens
    return build_command_card(
        "status",
        kind="gauge",
        title="Session status",
        summary=f"{model} · {message_count} messages · {'running' if running else 'idle'}",
        data=data,
    )


def build_context_card(
    *,
    message_count: int,
    roles: Mapping[str, int],
    model: str,
    provider: str,
    used_tokens: int,
    window_size: int,
    threshold_tokens: int,
    compression_enabled: bool,
) -> dict[str, Any]:
    usage_pct = round((used_tokens / window_size) * 100, 1) if window_size > 0 and used_tokens > 0 else 0.0
    compression_due = bool(threshold_tokens > 0 and used_tokens >= threshold_tokens)
    actions = (
        [{"id": "compress", "label": "Shorten chat", "command": "/compress", "style": "primary"}]
        if message_count > 0
        else None
    )
    return build_command_card(
        "context",
        kind="gauge",
        title="Chat size",
        summary=(
            f"{used_tokens:,} / {window_size:,} tokens ({usage_pct:.1f}%)"
            if window_size > 0 and used_tokens > 0
            else f"{message_count} messages"
        ),
        data={
            "messageCount": int(message_count),
            "roles": {
                "user": int(roles.get("user", 0)),
                "assistant": int(roles.get("assistant", 0)),
                "tool": int(roles.get("tool", 0)),
                "system": int(roles.get("system", 0)),
            },
            "model": model,
            "provider": provider,
            "usedTokens": int(used_tokens),
            "windowSize": int(window_size),
            "thresholdTokens": int(threshold_tokens),
            "usagePercent": usage_pct,
            "compressionEnabled": bool(compression_enabled),
            "compressionDue": compression_due,
        },
        actions=actions,
    )


def build_compress_card(
    *,
    before_messages: int,
    after_messages: int,
    before_tokens: int,
    after_tokens: int,
    compressed: bool,
    error: Optional[str] = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "beforeMessages": int(before_messages),
        "afterMessages": int(after_messages),
        "beforeTokens": int(before_tokens),
        "afterTokens": int(after_tokens),
        "compressed": bool(compressed),
    }
    if error:
        data["error"] = str(error)
    summary = (
        f"{before_messages} → {after_messages} messages (~{before_tokens:,} → ~{after_tokens:,} tokens)"
        if compressed
        else (error or "Nothing to compress")
    )
    return build_command_card(
        "compress",
        kind="moment",
        title="Chat shortened" if compressed else "Compress",
        summary=summary,
        data=data,
    )


def build_undo_card(
    *,
    status: str,
    undone_count: int = 0,
    undone_turns: int = 0,
    removed_messages: int = 0,
    undone_user_texts: Optional[Sequence[str]] = None,
    error: Optional[str] = None,
    busy: bool = False,
) -> dict[str, Any]:
    """Build a structured ``commandCard`` payload for ``/undo``."""
    normalized_status = status if status in {"done", "noop", "error"} else "error"
    data: dict[str, Any] = {
        "status": normalized_status,
        "undoneCount": int(undone_count),
        "undoneTurns": int(undone_turns),
        "removedMessages": int(removed_messages),
    }
    if normalized_status == "done":
        data["undoneUserTexts"] = [str(s) for s in (undone_user_texts or ())]
    if busy:
        data["busy"] = True
    if error:
        data["error"] = str(error)
    if normalized_status == "done":
        title = "Undid last turn" if undone_turns == 1 else f"Undid {undone_turns} turns"
        summary = f"{undone_turns} turn(s) undone ({removed_messages} message(s))"
    elif normalized_status == "noop":
        title = "Nothing to undo"
        summary = "No turns to undo"
    else:
        title = "Undo failed"
        summary = str(error or "Could not undo")
    return build_command_card(
        "undo",
        kind="moment",
        title=title,
        summary=summary,
        data=data,
    )


def build_pending_writes_card(
    command: str,
    *,
    title: str,
    approval_enabled: bool,
    pending: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    items = []
    actions: list[dict[str, Any]] = []
    for raw in pending:
        item = dict(raw)
        item_id = str(item.get("id") or "")
        item_actions = []
        if item_id:
            item_actions = [
                {
                    "id": f"approve:{item_id}",
                    "label": "Approve",
                    "command": f"/{command} approve {item_id}",
                    "style": "primary",
                },
                {
                    "id": f"reject:{item_id}",
                    "label": "Reject",
                    "command": f"/{command} reject {item_id}",
                    "style": "destructive",
                },
            ]
            item["actions"] = item_actions
            actions.extend(item_actions)
        items.append(item)

    return build_command_card(
        command,
        kind="list",
        title=title,
        summary=f"{len(items)} pending" if items else ("No pending changes" if approval_enabled else "Approval off"),
        data={
            "approvalEnabled": bool(approval_enabled),
            "pendingCount": len(items),
            "pending": items,
        },
        actions=actions or None,
    )


def build_goal_data(mgr: Any) -> dict[str, Any]:
    s = getattr(mgr, "state", None)
    if s is None:
        return {
            "goal": None,
            "state": "none",
            "active": False,
            "paused": False,
            "turnsUsed": 0,
            "maxTurns": int(getattr(mgr, "default_max_turns", 0) or 0),
            "subgoals": [],
        }
    return {
        "goal": getattr(s, "goal", None),
        "state": str(getattr(s, "status", "none") or "none"),
        "active": str(getattr(s, "status", "")) == "active",
        "paused": str(getattr(s, "status", "")) == "paused",
        "turnsUsed": int(getattr(s, "turns_used", 0) or 0),
        "maxTurns": int(getattr(s, "max_turns", 0) or 0),
        "lastVerdict": getattr(s, "last_verdict", None),
        "pausedReason": getattr(s, "paused_reason", None),
        "subgoals": list(getattr(s, "subgoals", None) or []),
    }


def goal_on_hold_text(state: Any) -> str:
    """What the app says about a waiting goal; nothing wakes it up there."""
    if state.waiting_until:
        minutes = max(1, math.ceil((state.waiting_until - time.time()) / 60))
        until = f"for about {minutes} min"
    else:
        until = "until a background task ends"
    reason = f": {state.waiting_reason}" if state.waiting_reason else "."
    return (
        f"⏳ Goal on hold {until}{reason}\n"
        "It does not start again by itself. Write a message after that, "
        "or send /goal resume to go on now."
    )


def build_goal_notice_card(mgr: Any, title: str, text: str) -> dict[str, Any]:
    """Card for a goal loop that stopped by itself (done, paused, on hold)."""
    data = build_goal_data(mgr)
    actions = [
        {"id": "goal:resume", "label": "Resume", "command": "/goal resume"},
        {"id": "goal:clear", "label": "Clear", "command": "/goal clear", "style": "destructive"},
    ]
    open_goal = data["state"] in {"active", "paused"}
    return build_command_card(
        "goal",
        kind="picker" if open_goal else "plain",
        title=title,
        summary=text,
        data=data,
        actions=actions if open_goal else None,
    )


def build_heartbeat_data(mgr: Any) -> dict[str, Any]:
    import time

    s = getattr(mgr, "state", None)
    if s is None or getattr(s, "status", "") == "cleared":
        return {
            "prompt": None,
            "intervalSeconds": 0,
            "interval": None,
            "nextRunAt": None,
            "state": "none",
            "active": False,
            "paused": False,
            "fireCount": 0,
        }
    interval = int(getattr(s, "interval_seconds", 0) or 0)
    last_fired = float(getattr(s, "last_fired_at", 0.0) or 0.0)
    created_at = float(getattr(s, "created_at", 0.0) or 0.0)
    anchor = last_fired or created_at
    next_run = (anchor + interval) if (getattr(s, "status", "") == "active" and interval > 0 and anchor > 0) else None
    interval_label = None
    if interval > 0:
        try:
            from clover_cli.heartbeat import format_interval

            interval_label = format_interval(interval)
        except Exception:
            interval_label = f"{interval}s"
    return {
        "prompt": getattr(s, "prompt", None),
        "intervalSeconds": interval,
        "interval": interval_label,
        "nextRunAt": (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(next_run))
            if next_run
            else None
        ),
        "state": str(getattr(s, "status", "none") or "none"),
        "active": str(getattr(s, "status", "")) == "active",
        "paused": str(getattr(s, "status", "")) == "paused",
        "fireCount": int(getattr(s, "fire_count", 0) or 0),
    }


def build_loop_data(mgr: Any) -> dict[str, Any]:
    import time

    s = getattr(mgr, "state", None)
    if s is None or getattr(s, "status", "") == "cleared":
        return {
            "prompt": None,
            "intervalSeconds": 0,
            "interval": None,
            "nextRunAt": None,
            "state": "none",
            "active": False,
            "paused": False,
            "ticksFired": 0,
            "maxTicks": 0,
        }
    interval = float(getattr(s, "interval_seconds", 0.0) or getattr(s, "current_delay", 0.0) or 0.0)
    next_due = float(getattr(s, "next_due_at", 0.0) or 0.0)
    interval_label = None
    if interval > 0:
        try:
            from clover_cli.loops import format_interval

            interval_label = format_interval(interval)
        except Exception:
            interval_label = f"{int(interval)}s"
    return {
        "prompt": getattr(s, "prompt", None),
        "mode": getattr(s, "mode", "interval"),
        "intervalSeconds": interval,
        "interval": interval_label,
        "nextRunAt": (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(next_due))
            if next_due > 0
            else None
        ),
        "state": str(getattr(s, "status", "none") or "none"),
        "active": str(getattr(s, "status", "")) == "active",
        "paused": str(getattr(s, "status", "")) == "paused",
        "ticksFired": int(getattr(s, "ticks_fired", 0) or 0),
        "maxTicks": int(getattr(s, "max_ticks", 0) or 0),
    }

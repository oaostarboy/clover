"""Additional ACP slash command handlers delegating to shared engine modules.

Each handler has signature ``(server, args: str, state: SessionState) -> CommandOutcome``
and returns both a backward-compatible plain-text reply and a structured
``commandCard`` payload under ``_meta.clover.commandCard``.
"""

from __future__ import annotations

import logging
import mimetypes
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from acp_adapter.command_cards import (
    CommandOutcome,
    build_command_card,
    build_goal_data,
    build_heartbeat_data,
    build_loop_data,
    build_pending_writes_card,
    extract_pending_write_items,
    parse_diff_files,
)
from agent.i18n import t

logger = logging.getLogger(__name__)


def _cmd_agents(server: Any, args: str, state: Any) -> CommandOutcome:
    now = time.time()
    items: list[dict[str, Any]] = []

    try:
        sessions = list(getattr(server.session_manager, "_sessions", {}).values())
    except Exception:
        sessions = [state]
    for sess in sessions:
        running = bool(getattr(sess, "is_running", False))
        prompt_preview = str(getattr(sess, "current_prompt_text", "") or "").strip()
        title = prompt_preview[:60] if prompt_preview else f"Session {sess.session_id[:12]}"
        items.append(
            {
                "id": sess.session_id,
                "kind": "session",
                "title": title,
                "state": "running" if running else "idle",
                "seconds": 0,
            }
        )

    with server._bg_lock:
        bg_snapshot = list(server._bg_tasks.values())
    for task in bg_snapshot:
        started = float(task.get("startedAt") or now)
        finished = task.get("finishedAt")
        elapsed = int(max(0, (float(finished) if finished else now) - started))
        items.append(
            {
                "id": str(task.get("id") or ""),
                "kind": "background",
                "title": str(task.get("title") or "Background task"),
                "state": str(task.get("state") or "running"),
                "seconds": elapsed,
            }
        )

    try:
        from tools.process_registry import process_registry

        for proc in process_registry.list_sessions() or []:
            items.append(
                {
                    "id": str(proc.get("session_id") or ""),
                    "kind": "process",
                    "title": str(proc.get("command") or "process")[:80],
                    "state": str(proc.get("status") or "unknown"),
                    "seconds": int(proc.get("uptime_seconds") or 0),
                }
            )
    except Exception:
        logger.debug("ACP /agents could not query process_registry", exc_info=True)

    active_count = sum(1 for i in items if i["state"] == "running")
    if not items:
        text = "No active agents or background tasks."
    else:
        lines = [f"Agents and tasks ({active_count} running, {len(items)} total):"]
        for item in items:
            lines.append(
                f"• [{item['state']}] {item['title']} ({item['kind']}, {item['seconds']}s)"
            )
        text = "\n".join(lines)

    card = build_command_card(
        "agents",
        kind="list",
        title="Agents & tasks",
        summary=f"{active_count} running · {len(items)} total",
        data={"items": items, "count": len(items), "runningCount": active_count},
    )
    return CommandOutcome(text=text, card=card)


def _cmd_bg(server: Any, args: str, state: Any) -> CommandOutcome:
    prompt_text = args.strip()
    if not prompt_text or prompt_text.lower() == "list":
        with server._bg_lock:
            tasks = list(server._bg_tasks.values())
        if not tasks and not prompt_text:
            text = "Usage: /bg <prompt>"
            card = build_command_card(
                "bg",
                kind="moment",
                title="Background task",
                summary="Usage: /bg <prompt>",
                data={"taskId": None, "state": "usage", "result": None, "tasks": []},
            )
            return CommandOutcome(text=text, card=card)
        lines = ["Background tasks:" if tasks else "No background tasks yet."]
        for rec in tasks[-10:]:
            lines.append(f"• {rec['id']} [{rec['state']}] — {rec['title']}")
        card = build_command_card(
            "bg",
            kind="moment",
            title="Background tasks",
            summary=f"{len(tasks)} task(s)",
            data={"taskId": None, "state": "list", "result": None, "tasks": tasks[-20:]},
        )
        return CommandOutcome(text="\n".join(lines), card=card)

    task_id = f"bg_{time.strftime('%H%M%S')}_{os.urandom(3).hex()}"
    record: dict[str, Any] = {
        "id": task_id,
        "sessionId": state.session_id,
        "prompt": prompt_text,
        "title": prompt_text[:80],
        "state": "running",
        "startedAt": time.time(),
        "finishedAt": None,
        "result": None,
        "error": None,
    }
    with server._bg_lock:
        server._bg_tasks[task_id] = record

    def _run_bg() -> None:
        try:
            bg_agent = server.session_manager._make_agent(
                session_id=f"{state.session_id}:{task_id}",
                cwd=state.cwd,
                model=state.model or getattr(state.agent, "model", None),
            )
            res = bg_agent.run_conversation(
                user_message=prompt_text,
                conversation_history=[],
                task_id=task_id,
            )
            final = ""
            if isinstance(res, dict):
                final = str(res.get("final_response") or "")
            with server._bg_lock:
                record["state"] = "done"
                record["result"] = final
                record["finishedAt"] = time.time()
        except Exception as exc:
            with server._bg_lock:
                record["state"] = "failed"
                record["error"] = str(exc)
                record["result"] = f"Error: {exc}"
                record["finishedAt"] = time.time()

    thread = threading.Thread(target=_run_bg, name=f"clover-acp-{task_id}", daemon=True)
    thread.start()

    preview = prompt_text[:60] + ("..." if len(prompt_text) > 60 else "")
    text = f"Started background task `{task_id}`: {preview}\nUse /results or /agents to check its status."
    card = build_command_card(
        "bg",
        kind="moment",
        title="Background task started",
        summary=preview,
        data={
            "taskId": task_id,
            "state": "running",
            "prompt": prompt_text,
            "result": None,
        },
        actions=[{"id": "results", "label": "View results", "command": "/results", "style": "secondary"}],
    )
    return CommandOutcome(text=text, card=card)


def _cmd_results(server: Any, args: str, state: Any) -> CommandOutcome:
    key = args.strip()
    items: list[dict[str, Any]] = []

    with server._bg_lock:
        for rec in server._bg_tasks.values():
            if rec.get("sessionId") == state.session_id or not rec.get("sessionId"):
                items.append(
                    {
                        "id": str(rec.get("id") or ""),
                        "title": str(rec.get("title") or "background task"),
                        "state": str(rec.get("state") or "running"),
                        "result": rec.get("result"),
                        "error": rec.get("error"),
                        "source": "session",
                    }
                )

    try:
        db = server.session_manager._get_db()
        if db is not None and hasattr(db, "inbox_for_owners"):
            for rec in db.inbox_for_owners([state.session_id]) or []:
                rec_id = str(rec.get("key") or "")
                if any(existing["id"] == rec_id for existing in items):
                    continue
                items.append(
                    {
                        "id": rec_id,
                        "title": str(rec.get("title") or "background task"),
                        "state": str(rec.get("state") or "waiting"),
                        "result": rec.get("payload") or rec.get("summary"),
                        "error": rec.get("drop_reason"),
                        "source": "inbox",
                    }
                )
    except Exception:
        logger.debug("ACP /results could not query session DB inbox", exc_info=True)

    if key:
        match = next((i for i in items if i["id"] == key), None)
        if match is None:
            text = f"No background result `{key}` for this conversation."
            card = build_command_card(
                "results",
                kind="list",
                title="Background results",
                summary=f"Not found: {key}",
                data={"items": [], "count": 0, "selectedId": key, "found": False},
            )
            return CommandOutcome(text=text, card=card)
        body = str(match.get("result") or "(pending)")
        text = f"{match['id']} — {match['title']}\nStatus: {match['state']}\n\n{body}"
        card = build_command_card(
            "results",
            kind="list",
            title=match["title"],
            summary=match["state"],
            data={"items": [match], "count": 1, "selectedId": key, "found": True},
        )
        return CommandOutcome(text=text, card=card)

    if not items:
        text = "No background results for this conversation."
    else:
        lines = ["Background results for this conversation:"]
        for rec in items[-20:]:
            lines.append(f"• {rec['id']} — {rec['title'][:80]} [{rec['state']}]")
        lines.append("Use /results <id> to view one.")
        text = "\n".join(lines)

    card = build_command_card(
        "results",
        kind="list",
        title="Background results",
        summary=f"{len(items)} result(s)" if items else "None",
        data={"items": items[-20:], "count": len(items)},
    )
    return CommandOutcome(text=text, card=card)


def _cmd_blueprint(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli.blueprint_cmd import handle_blueprint_command

    result = handle_blueprint_command(args, origin=None, surface="app")
    templates: list[dict[str, Any]] = []
    try:
        from cron.blueprint_catalog import CATALOG, blueprint_form_schema

        for bp in CATALOG or ():
            schema = {}
            try:
                schema = blueprint_form_schema(bp) or {}
            except Exception:
                schema = {}
            raw_fields = schema.get("fields") or getattr(bp, "slots", None) or []
            templates.append(
                {
                    "id": str(getattr(bp, "key", "") or getattr(bp, "slug", "") or ""),
                    "name": str(getattr(bp, "title", "") or getattr(bp, "name", "") or ""),
                    "description": str(getattr(bp, "description", "") or ""),
                    "schedule": str(getattr(bp, "default_schedule", "") or ""),
                    "fields": [
                        {
                            "name": str(getattr(s, "name", s) if not isinstance(s, dict) else s.get("name", "")),
                            "description": str(
                                getattr(s, "description", "") if not isinstance(s, dict) else s.get("description", "")
                            ),
                            "required": bool(
                                getattr(s, "required", False) if not isinstance(s, dict) else s.get("required", False)
                            ),
                        }
                        for s in raw_fields
                    ],
                }
            )
    except Exception:
        logger.debug("ACP /blueprint could not inspect catalog", exc_info=True)

    card = build_command_card(
        "blueprint",
        kind="list",
        title="Blueprints",
        summary=f"{len(templates)} template(s)" if templates else "Blueprints",
        data={"templates": templates, "count": len(templates), "seeded": bool(result.agent_seed)},
    )
    return CommandOutcome(text=result.text, card=card, follow_up_prompt=result.agent_seed)


def _cmd_bundles(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli.slash_exec import CommandContext, execute_command

    reply = execute_command("bundles", CommandContext(surface="app", args=args))
    bundles = list(reply.data.get("bundles") or [])
    items = [
        {
            "slug": str(b.get("slug") or ""),
            "name": str(b.get("name") or b.get("slug") or ""),
            "description": str(b.get("description") or ""),
            "skills": list(b.get("skills") or []),
        }
        for b in bundles
        if isinstance(b, dict)
    ]
    data: dict[str, Any] = {
        "bundles": items,
        "count": len(items),
        "dir": reply.data.get("dir"),
    }
    if "error" in reply.data:
        data["error"] = str(reply.data["error"])
    card = build_command_card(
        "bundles",
        kind="list",
        title="Skill bundles",
        summary=f"{len(items)} installed" if items else "None installed",
        data=data,
    )
    return CommandOutcome(text=reply.text, card=card)


_BUSY_MODES = (
    {"id": "queue", "label": "Queue", "description": "Queue messages for the next turn"},
    {"id": "steer", "label": "Steer", "description": "Inject guidance into the running turn"},
    {"id": "interrupt", "label": "Interrupt", "description": "Interrupt the running turn"},
)


def _cmd_busy(server: Any, args: str, state: Any) -> CommandOutcome:
    arg = args.strip().lower()
    valid = {m["id"] for m in _BUSY_MODES}
    current = str(getattr(state, "busy_mode", "") or "steer")
    if current not in valid:
        current = "steer"

    if not arg or arg == "status":
        desc = next(m["description"] for m in _BUSY_MODES if m["id"] == current)
        text = f"Busy input mode: {current}\n{desc}\nUsage: /busy <queue|steer|interrupt>"
    elif arg in valid:
        setattr(state, "busy_mode", arg)
        current = arg
        desc = next(m["description"] for m in _BUSY_MODES if m["id"] == current)
        try:
            server.session_manager.save_session(state.session_id)
        except Exception:
            pass
        text = f"Busy input mode set to: {current}\n{desc}"
    else:
        text = f"Unknown busy mode '{arg}'. Use: queue, steer, or interrupt."

    card = build_command_card(
        "busy",
        kind="picker",
        title="Busy input mode",
        summary=current,
        data={"current": current, "options": list(_BUSY_MODES)},
        actions=[
            {
                "id": f"busy:{m['id']}",
                "label": m["label"],
                "command": f"/busy {m['id']}",
                "selected": m["id"] == current,
            }
            for m in _BUSY_MODES
        ],
    )
    return CommandOutcome(text=text, card=card)


def _cmd_codex_runtime(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli import codex_runtime_switch as crs
    from clover_cli.config import load_config, save_config

    new_value, errors = crs.parse_args(args)
    if errors:
        text = "❌ " + "\n❌ ".join(errors)
        card = build_command_card(
            "codex-runtime",
            kind="picker",
            title="Codex runtime",
            summary="Invalid argument",
            data={"error": text, "options": [{"id": "auto", "label": "Default (auto)"}, {"id": "codex_app_server", "label": "Codex app server"}]},
        )
        return CommandOutcome(text=text, card=card)

    try:
        config = load_config()
    except Exception:
        config = {}

    status = crs.apply(
        config,
        new_value,
        persist_callback=(lambda cfg: save_config(cfg)) if new_value is not None else None,
    )
    current = status.new_value or crs.get_current_runtime(config)
    enabled = current == "codex_app_server"
    options = [
        {"id": "auto", "label": "Default (auto)", "description": "Clover default runtime"},
        {"id": "codex_app_server", "label": "Codex app server", "description": "Run via codex subprocess"},
    ]
    text = status.message or f"Codex runtime: {current}"
    card = build_command_card(
        "codex-runtime",
        kind="picker",
        title="Codex runtime",
        summary="On" if enabled else "Off",
        data={
            "current": current,
            "enabled": enabled,
            "requiresNewSession": bool(status.requires_new_session),
            "codexBinaryOk": bool(status.codex_binary_ok),
            "codexVersion": status.codex_version,
            "options": options,
        },
        actions=[
            {"id": "codex:off", "label": "Off (auto)", "command": "/codex-runtime off", "selected": not enabled},
            {"id": "codex:on", "label": "On (codex)", "command": "/codex-runtime on", "selected": enabled},
        ],
    )
    return CommandOutcome(text=text, card=card)


def _cmd_council(server: Any, args: str, state: Any) -> CommandOutcome:
    try:
        from gateway.council_progress import parse_council_args
    except Exception as exc:
        text = f"Council unavailable: {exc}"
        card = build_command_card(
            "council",
            kind="plain",
            title="Council",
            summary="Unavailable",
            data={"state": "unavailable", "seats": [], "verdict": None, "error": str(exc)},
        )
        return CommandOutcome(text=text, card=card)

    try:
        mode, question = parse_council_args(args)
    except ValueError as exc:
        text = str(exc)
        card = build_command_card(
            "council",
            kind="plain",
            title="Council",
            summary="Usage",
            data={"state": "usage", "seats": [], "verdict": None, "error": text},
        )
        return CommandOutcome(text=text, card=card)

    prompt = (
        f"Run a structured multi-perspective council review (mode: {mode}) on the following question. "
        "State each seat's view clearly, note disagreements, and finish with a clear verdict.\n\n"
        f"Question: {question}"
    )
    text = f"Starting council ({mode}): {question}"
    card = build_command_card(
        "council",
        kind="plain",
        title="Council",
        summary=f"{mode}: {question[:60]}",
        data={
            "mode": mode,
            "question": question,
            "seats": [],
            "state": "running",
            "verdict": None,
        },
    )
    return CommandOutcome(text=text, card=card, follow_up_prompt=prompt)


def _cmd_curator(server: Any, args: str, state: Any) -> CommandOutcome:
    from agent import curator
    from tools import skill_usage

    raw_state = curator.load_state() or {}
    enabled = bool(curator.is_enabled())
    paused = bool(raw_state.get("paused", False))
    status_label = (
        "enabled" if enabled and not paused else
        "paused" if paused else
        "disabled"
    )
    run_count = int(raw_state.get("run_count", 0) or 0)
    last_run_at = raw_state.get("last_run_at")
    last_summary = raw_state.get("last_run_summary") or ""
    try:
        archived = list(skill_usage.list_archived_skill_names() or [])
    except Exception:
        archived = []

    lines = [
        f"Curator: {status_label.upper()}",
        f"  Runs: {run_count}",
        f"  Last run: {last_run_at or '(never)'}",
    ]
    if last_summary:
        lines.append(f"  Last summary: {last_summary}")
    if archived:
        lines.append(f"  Archived skills ({len(archived)}): {', '.join(archived[:20])}")
    else:
        lines.append("  Archived skills: none")

    card = build_command_card(
        "curator",
        kind="list",
        title="Skill curator",
        summary=f"{status_label.upper()} · {len(archived)} archived",
        data={
            "status": status_label,
            "enabled": enabled,
            "paused": paused,
            "runCount": run_count,
            "lastRunAt": last_run_at,
            "lastRunSummary": last_summary,
            "archivedSkills": archived,
        },
    )
    return CommandOutcome(text="\n".join(lines), card=card)


def _cmd_debug(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli.debug import (
        _GATEWAY_PRIVACY_NOTICE,
        _best_effort_sweep_expired_pastes,
        _capture_dump,
        _schedule_auto_delete,
        collect_debug_report,
        upload_to_pastebin,
    )

    _best_effort_sweep_expired_pastes()
    dump_text = _capture_dump()
    report = collect_debug_report(log_lines=200, dump_text=dump_text)
    links: list[dict[str, str]] = []
    local_path: Optional[str] = None
    try:
        report_url = upload_to_pastebin(report)
        links.append({"label": "Report", "url": report_url})
        _schedule_auto_delete([report_url])
        lines = [_GATEWAY_PRIVACY_NOTICE, "", t("gateway.debug.header"), ""]
        for link in links:
            lines.append(f"`{link['label']}`  {link['url']}")
        lines.extend(["", t("gateway.debug.auto_delete"), t("gateway.debug.share_hint")])
        text = "\n".join(lines)
        uploaded = True
    except Exception as exc:
        uploaded = False
        try:
            from clover_constants import get_clover_home

            dest_dir = get_clover_home() / "pastes"
            dest_dir.mkdir(parents=True, exist_ok=True)
            timestamp = time.strftime("%Y%m%d_%H%M%S")
            out_path = dest_dir / f"debug_report_{timestamp}.txt"
            out_path.write_text(report, encoding="utf-8")
            local_path = str(out_path)
        except Exception:
            local_path = None
        detail = f"{exc}\nSaved locally to: {local_path}" if local_path else str(exc)
        text = t("gateway.debug.upload_failed", error=detail)

    card = build_command_card(
        "debug",
        kind="plain",
        title="Debug report",
        summary=f"{len(links)} link(s)" if uploaded else "Saved locally" if local_path else "Upload failed",
        data={"links": links, "localPath": local_path, "uploaded": uploaded},
    )
    return CommandOutcome(text=text, card=card)


def _cmd_diff(server: Any, args: str, state: Any) -> CommandOutcome:
    stat_only = False
    mode = "working"
    for tok in args.split():
        low = tok.lower()
        if low in ("--stat", "stat"):
            stat_only = True
        elif low in ("staged", "--staged", "cached", "--cached"):
            mode = "staged"
        elif low in ("all", "--all", "head"):
            mode = "all"
        elif low == "session":
            mode = "session"

    cwd = state.cwd or "."
    if mode == "session":
        from tools.checkpoint_manager import CheckpointManager

        mgr = CheckpointManager(enabled=True)
        result = mgr.session_diff(cwd)
    else:
        from tools.working_diff import collect_working_diff

        result = collect_working_diff(cwd, mode)

    if not result.get("success"):
        err = str(result.get("error") or "Could not generate diff")
        text = t("gateway.diff.failed", error=err)
        card = build_command_card(
            "diff",
            kind="list",
            title="Changes",
            summary="Diff unavailable",
            data={"mode": mode, "statOnly": stat_only, "files": [], "diff": "", "error": err},
        )
        return CommandOutcome(text=text, card=card)

    stat = str(result.get("stat") or "")
    diff = str(result.get("diff") or "")
    untracked = list(result.get("untracked") or [])
    empty = bool(result.get("empty") or (not stat and not diff and not untracked))
    files = parse_diff_files(stat=stat, diff=diff, untracked=untracked)

    if empty:
        text = t("gateway.diff.no_changes")
    else:
        parts: list[str] = []
        if stat:
            parts.append(f"```\n{stat}\n```")
        if untracked:
            parts.append("Untracked: " + ", ".join(untracked[:20]))
        if diff and not stat_only:
            clipped = diff if len(diff) <= 4000 else diff[:4000] + "\n… (truncated)"
            parts.append(f"```diff\n{clipped}\n```")
        text = "\n\n".join(parts)

    total_add = sum(f["additions"] for f in files)
    total_del = sum(f["deletions"] for f in files)
    card = build_command_card(
        "diff",
        kind="list",
        title="Changes",
        summary=f"{len(files)} file(s) (+{total_add} -{total_del})" if files else "No changes",
        data={
            "mode": mode,
            "statOnly": stat_only,
            "empty": empty,
            "files": files,
            "untracked": untracked,
            "additions": total_add,
            "deletions": total_del,
            "diff": "" if stat_only else diff[:20000],
        },
    )
    return CommandOutcome(text=text, card=card)


def _cmd_egress(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli.slash_exec import CommandContext, execute_command

    reply = execute_command("egress", CommandContext(surface="app", args=args))
    text = reply.text
    rows: list[dict[str, str]] = []
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            k = k.strip()
            v = v.strip()
            if k and v:
                rows.append({"label": k, "value": v})
    low = text.lower()
    proxy_state = "running" if ("running" in low and "not running" not in low) else ("disabled" if "disabled" in low else "stopped")
    card = build_command_card(
        "egress",
        kind="list",
        title="Egress proxy",
        summary=proxy_state,
        data={"proxyState": proxy_state, "rows": rows, "raw": text},
    )
    return CommandOutcome(text=text, card=card)


def _terminal_only_goal_word(lower: str) -> Optional[str]:
    """The /goal subcommand the terminal would run here but the app cannot.

    Same split as the terminal: a longer word ("waiting list") is a goal, and
    so is text after ``unwait``, which takes none.
    """
    word, _, rest = lower.partition(" ")
    if word in {"wait", "gate"} or (word == "unwait" and not rest):
        return word
    # The terminal also takes a line break after "draft".
    return "draft" if lower.split(None, 1)[:1] == ["draft"] else None


def _cmd_goal(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli.goals import GoalManager

    mgr = GoalManager(state.session_id)
    raw = args.strip()
    lower = raw.lower()
    follow_up: Optional[str] = None
    terminal_only = _terminal_only_goal_word(lower)
    reads_only = not raw or lower in {"status", "show"}
    if not reads_only and not terminal_only:
        # Turns queued for the goal as it was before this command.
        server._drop_goal_continuations(state)

    if reads_only:
        text = mgr.status_line()
    elif terminal_only:
        text = (
            f"/goal {terminal_only} is not available in the app. Nothing was changed.\n"
            "Here you can use /goal <text>, status, pause, resume, or clear."
        )
    elif lower == "pause":
        updated = mgr.pause()
        server._goal_sessions.discard(state.session_id)
        text = "Goal paused." if updated else "No active goal to pause."
    elif lower == "resume":
        updated = mgr.resume()
        if updated:
            server._goal_sessions.add(state.session_id)
            # Start work now. A running turn continues the goal when it ends.
            if not state.is_running:
                follow_up = mgr.next_continuation_prompt()
        text = mgr.status_line() if updated else "No paused goal to resume."
    elif lower in {"clear", "stop", "done"}:
        had_goal = mgr.has_goal()
        mgr.clear()
        server._goal_sessions.discard(state.session_id)
        text = "Goal cleared." if had_goal else "No active goal."
    else:
        mgr.set(raw)
        server._goal_sessions.add(state.session_id)
        text = mgr.status_line()
        follow_up = raw

    data = build_goal_data(mgr)
    card = build_command_card(
        "goal",
        kind="picker",
        title="Session goal",
        summary=data["goal"][:60] if data.get("goal") else "No active goal",
        data=data,
        actions=[
            {"id": "goal:pause", "label": "Pause", "command": "/goal pause"},
            {"id": "goal:resume", "label": "Resume", "command": "/goal resume"},
            {"id": "goal:clear", "label": "Clear", "command": "/goal clear", "style": "destructive"},
        ],
    )
    return CommandOutcome(text=text, card=card, follow_up_prompt=follow_up)


def _cmd_subgoal(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli.goals import GoalManager

    mgr = GoalManager(state.session_id)
    raw = args.strip()
    tokens = raw.split(maxsplit=1) if raw else []
    verb = tokens[0].lower() if tokens else ""
    rest = tokens[1].strip() if len(tokens) > 1 else ""

    if not raw or verb == "list":
        subgoals = list(getattr(mgr.state, "subgoals", None) or []) if mgr.state else []
        if not subgoals:
            text = "No subgoals set. Add one with /subgoal <criterion>."
        else:
            text = "\n".join(["Subgoals:", *[f"{i}. {g}" for i, g in enumerate(subgoals, 1)]])
    elif verb == "remove":
        if not rest:
            text = "Usage: /subgoal remove <n>"
        else:
            try:
                removed = mgr.remove_subgoal(int(rest.split()[0]))
                text = f"✓ Removed subgoal: {removed}"
            except (ValueError, IndexError, RuntimeError) as exc:
                text = f"/subgoal remove: {exc}"
    elif verb == "clear":
        try:
            count = mgr.clear_subgoals()
            text = f"✓ Cleared {count} subgoal{'s' if count != 1 else ''}." if count else "No subgoals to clear."
        except RuntimeError as exc:
            text = f"/subgoal clear: {exc}"
    else:
        try:
            added = mgr.add_subgoal(raw)
            text = f"✓ Added subgoal: {added}"
        except RuntimeError as exc:
            text = f"/subgoal: {exc}"

    subgoals = list(getattr(mgr.state, "subgoals", None) or []) if mgr.state else []
    criteria = [{"index": i, "text": g} for i, g in enumerate(subgoals, 1)]
    card = build_command_card(
        "subgoal",
        kind="list",
        title="Goal criteria",
        summary=f"{len(criteria)} criterion/criteria",
        data={
            "criteria": criteria,
            "count": len(criteria),
            "goalActive": bool(mgr.has_goal()),
        },
    )
    return CommandOutcome(text=text, card=card)


def _cmd_heartbeat(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli.heartbeat import (
        MIN_INTERVAL_SECONDS,
        HeartbeatManager,
        format_interval,
        parse_interval,
    )

    mgr = HeartbeatManager(state.session_id)
    raw = args.strip()
    lower = raw.lower()

    if not raw or lower == "status":
        text = mgr.status_line()
    elif lower == "pause":
        text = "Heartbeat paused." if mgr.pause() else "No active heartbeat to pause."
    elif lower == "resume":
        text = mgr.status_line() if mgr.resume() else "No paused heartbeat to resume."
    elif lower == "clear":
        text = "Heartbeat cleared." if mgr.clear() else "No heartbeat to clear."
    else:
        parts = raw.split(maxsplit=1)
        seconds = parse_interval(parts[0])
        if seconds is None or len(parts) < 2:
            text = "Usage: /heartbeat <interval> <prompt>  (or status / pause / resume / clear)"
        elif seconds < MIN_INTERVAL_SECONDS:
            text = f"Heartbeat interval must be at least {format_interval(MIN_INTERVAL_SECONDS)}."
        else:
            mgr.set(parts[1].strip(), seconds)
            text = mgr.status_line()

    data = build_heartbeat_data(mgr)
    card = build_command_card(
        "heartbeat",
        kind="picker",
        title="Heartbeat",
        summary=(
            f"Every {data['interval']}"
            if data.get("active") and data.get("interval")
            else data["state"].capitalize()
        ),
        data=data,
        actions=[
            {"id": "hb:pause", "label": "Pause", "command": "/heartbeat pause"},
            {"id": "hb:resume", "label": "Resume", "command": "/heartbeat resume"},
            {"id": "hb:clear", "label": "Clear", "command": "/heartbeat clear", "style": "destructive"},
        ],
    )
    return CommandOutcome(text=text, card=card)


def _cmd_loop(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli.loops import LoopManager, dispatch_loop_command

    mgr = LoopManager(state.session_id)
    res = dispatch_loop_command(mgr, args, route=None)
    text = str(res.get("output") or mgr.status_line())
    data = build_loop_data(mgr)
    card = build_command_card(
        "loop",
        kind="picker",
        title="Loop",
        summary=(
            f"Every {data['interval']}"
            if data.get("active") and data.get("interval")
            else data["state"].capitalize()
        ),
        data=data,
        actions=[
            {"id": "loop:pause", "label": "Pause", "command": "/loop pause"},
            {"id": "loop:resume", "label": "Resume", "command": "/loop resume"},
            {"id": "loop:clear", "label": "Clear", "command": "/loop clear", "style": "destructive"},
        ],
    )
    return CommandOutcome(text=text, card=card)


def _cmd_insights(server: Any, args: str, state: Any) -> CommandOutcome:
    norm = re.sub(r"[\u2012\u2013\u2014\u2015](days|source)", r"--\1", args.strip())
    days = 30
    source: Optional[str] = None
    if norm:
        parts = norm.split()
        i = 0
        while i < len(parts):
            if parts[i] == "--days" and i + 1 < len(parts):
                try:
                    days = int(parts[i + 1])
                except ValueError:
                    text = t("gateway.insights.invalid_days", value=parts[i + 1])
                    return CommandOutcome(
                        text=text,
                        card=build_command_card("insights", kind="gauge", title="Insights", summary="Invalid days", data={"error": text}),
                    )
                i += 2
            elif parts[i] == "--source" and i + 1 < len(parts):
                source = parts[i + 1]
                i += 2
            elif parts[i].isdigit():
                days = int(parts[i])
                i += 1
            else:
                i += 1

    from agent.insights import InsightsEngine

    db = server.session_manager._get_db()
    engine = InsightsEngine(db)
    report = engine.generate(days=days, source=source)
    text = engine.format_gateway(report)
    overview = report.get("overview") or {}
    models = list(report.get("models") or report.get("model_breakdown") or [])
    activity = report.get("activity") or {}
    by_day = activity.get("daily") or activity.get("by_day") or report.get("by_day") or []

    card = build_command_card(
        "insights",
        kind="gauge",
        title="Usage insights",
        summary=f"Last {days} days",
        data={
            "days": days,
            "source": source,
            "overview": overview,
            "byDay": by_day,
            "byModel": models,
        },
    )
    return CommandOutcome(text=text, card=card)


def _cmd_kanban(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli.kanban import run_slash

    text = run_slash(args.strip())
    boards: list[dict[str, Any]] = []
    tasks: list[dict[str, Any]] = []
    current_board = ""
    try:
        import clover_cli.kanban_db as kanban_db

        boards = list(kanban_db.list_boards(include_archived=False) or [])
        current_board = str(kanban_db.get_current_board() or "")
        conn = kanban_db.connect()
        try:
            raw_tasks = kanban_db.list_tasks(conn, include_archived=False, limit=50)
            for task in raw_tasks or []:
                tasks.append(
                    {
                        "id": str(getattr(task, "id", "")),
                        "title": str(getattr(task, "title", "")),
                        "state": str(getattr(task, "status", "")),
                        "assignee": getattr(task, "assignee", None),
                    }
                )
        finally:
            conn.close()
    except Exception:
        logger.debug("ACP /kanban structured read failed", exc_info=True)

    card = build_command_card(
        "kanban",
        kind="list",
        title="Kanban",
        summary=f"{len(tasks)} task(s)" if tasks else (current_board or "Boards"),
        data={
            "board": current_board,
            "boards": boards,
            "tasks": tasks,
            "count": len(tasks),
        },
    )
    return CommandOutcome(text=text, card=card)


def _cmd_memory(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli.config import atomic_config_write, get_config_path, read_user_config_raw
    from clover_cli.write_approval_commands import handle_pending_subcommand
    from tools import write_approval as wa

    tokens = args.split()
    gate_on = bool(wa.write_approval_enabled(wa.MEMORY))
    wants_toggle = bool(tokens) and tokens[0].lower() in {"approval", "mode"}
    if not gate_on and not wants_toggle and wa.pending_count(wa.MEMORY) == 0:
        text = (
            "Memory write approval is off (memory.write_approval). "
            "Enable it with /memory approval on, then review staged writes here with /memory pending."
        )
    else:
        config_path = get_config_path()

        def _set_approval(enabled: bool) -> None:
            raw = read_user_config_raw(config_path)
            raw.setdefault("memory", {})["write_approval"] = bool(enabled)
            atomic_config_write(config_path, raw)

        out = handle_pending_subcommand(wa.MEMORY, tokens, set_mode_fn=_set_approval)
        text = out if out is not None else (
            "Unknown /memory subcommand. Use: pending, approve <id>, reject <id>, diff <id>, approval <on|off>."
        )

    enabled, pending = extract_pending_write_items(wa.MEMORY)
    card = build_pending_writes_card(
        "memory",
        title="Memory changes",
        approval_enabled=enabled,
        pending=pending,
    )
    return CommandOutcome(text=text, card=card)


def _cmd_pause(server: Any, args: str, state: Any) -> CommandOutcome:
    from agent import estop

    raw = args.strip()
    if raw.lower() in {"off", "resume", "stop", "disengage"}:
        resumed = bool(estop.disengage())
        text = "▶️ Resumed — new work is accepted again." if resumed else "Clover wasn't paused."
        paused = False
        reason = None
    else:
        existing = estop.get_state()
        if existing is not None and not raw:
            reason = existing.get("reason")
            suffix = f" (reason: {reason})" if reason else ""
            text = f"⏸️ Clover is already paused{suffix}. Use `/pause off` to resume."
            paused = True
        else:
            estop.engage(reason=raw or None)
            reason = raw or None
            suffix = f" (reason: {raw})" if raw else ""
            text = (
                f"⏸️ Paused{suffix}. New cron/kanban/gateway work is on hold; "
                "in-flight work finishes normally. Use `/pause off` to resume."
            )
            paused = True

    card = build_command_card(
        "pause",
        kind="moment",
        title="Paused" if paused else "Resumed",
        summary=reason or ("New work on hold" if paused else "Accepting work"),
        data={"paused": paused, "reason": reason},
        actions=(
            [{"id": "pause:off", "label": "Resume", "command": "/pause off", "style": "primary"}]
            if paused
            else [{"id": "pause:on", "label": "Pause", "command": "/pause", "style": "destructive"}]
        ),
    )
    return CommandOutcome(text=text, card=card)


def _cmd_profile(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli.slash_exec import CommandContext, execute_command

    reply = execute_command("profile", CommandContext(surface="app", args=args))
    card = build_command_card(
        "profile",
        kind="plain",
        title="Profile",
        summary=str(reply.data.get("profile") or ""),
        data={"profile": reply.data.get("profile"), "home": reply.data.get("home")},
    )
    return CommandOutcome(text=reply.text, card=card)


def _cmd_whoami(server: Any, args: str, state: Any) -> CommandOutcome:
    commands = sorted(server._SLASH_COMMANDS.keys())
    text = (
        "Platform: acp\n"
        "Scope: DM (paired device)\n"
        "Access level: owner\n"
        f"Available commands: {len(commands)}"
    )
    card = build_command_card(
        "whoami",
        kind="plain",
        title="Access level",
        summary="owner",
        data={
            "platform": "acp",
            "scope": "dm",
            "accessLevel": "owner",
            "tier": "owner",
            "commandCount": len(commands),
        },
    )
    return CommandOutcome(text=text, card=card)


def _cmd_title(server: Any, args: str, state: Any) -> CommandOutcome:
    db = server.session_manager._get_db()
    new_title = args.strip()
    if not new_title:
        current = None
        if db is not None and hasattr(db, "get_session_title"):
            try:
                current = db.get_session_title(state.session_id)
            except Exception:
                current = None
        text = f"Session title: {current}" if current else "No session title set. Use /title <name>."
        card = build_command_card(
            "title",
            kind="plain",
            title="Session title",
            summary=current or "(untitled)",
            data={"sessionId": state.session_id, "title": current, "updated": False},
        )
        return CommandOutcome(text=text, card=card)

    ok = False
    if db is not None and hasattr(db, "set_session_title"):
        ok = bool(db.set_session_title(state.session_id, new_title))
    text = f"Session title set to: {new_title}" if ok else f"Could not save session title: {new_title}"
    card = build_command_card(
        "title",
        kind="plain",
        title="Session title",
        summary=new_title,
        data={"sessionId": state.session_id, "title": new_title, "updated": ok},
    )
    return CommandOutcome(text=text, card=card, session_info_changed=ok)


def _cmd_save(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli.session_export import (
        SAVE_USAGE,
        default_save_filename,
        normalize_save_format,
        render_session_for_save,
    )

    parts = args.split()
    redact = False
    if parts and parts[-1].lower() in ("redact", "--redact"):
        redact = True
        parts = parts[:-1]

    fmt_token = parts[0] if parts else "md"
    try:
        fmt = normalize_save_format(fmt_token)
    except ValueError as exc:
        text = f"{exc}\n\n{SAVE_USAGE}"
        card = build_command_card("save", kind="plain", title="Save session", summary="Invalid format", data={"error": str(exc)})
        return CommandOutcome(text=text, card=card)

    filename = os.path.basename(parts[1]) if len(parts) > 1 else default_save_filename(state.session_id, fmt)
    if not filename:
        filename = default_save_filename(state.session_id, fmt)

    export_data = None
    db = server.session_manager._get_db()
    if db is not None and hasattr(db, "export_session"):
        try:
            export_data = db.export_session(state.session_id)
        except Exception:
            export_data = None
    if not export_data:
        export_data = {
            "session_id": state.session_id,
            "model": state.model or getattr(state.agent, "model", ""),
            "messages": list(state.history or []),
        }
    if redact:
        from clover_cli.session_export_md import redact_session_data

        export_data = redact_session_data(export_data)

    rendered = render_session_for_save(export_data, fmt)
    from clover_constants import get_clover_home

    export_dir = get_clover_home() / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    out_path = export_dir / filename
    out_path.write_text(rendered, encoding="utf-8")
    mime_type = mimetypes.guess_type(filename)[0] or (
        "application/json" if fmt == "json" else "text/html" if fmt == "html" else "text/markdown"
    )
    size_bytes = out_path.stat().st_size
    attachment = {
        "filename": filename,
        "format": fmt,
        "mimeType": mime_type,
        "path": str(out_path),
        "uri": out_path.as_uri(),
        "sizeBytes": size_bytes,
        "redacted": redact,
    }
    text = f"Saved session to {filename} ({size_bytes:,} bytes): {out_path}"
    card = build_command_card(
        "save",
        kind="plain",
        title="Session exported",
        summary=f"{filename} ({size_bytes:,} bytes)",
        data={"attachment": attachment, **attachment},
    )
    return CommandOutcome(text=text, card=card)


def _load_checkpoint_settings() -> dict[str, Any]:
    """Load checkpoint enabled flag and configured limits with safe defaults."""
    import importlib

    defaults: dict[str, Any] = {
        "enabled": False,
        "max_snapshots": 20,
        "max_total_size_mb": 500,
        "max_file_size_mb": 10,
    }
    cfg: Any = {}
    try:
        config_mod = importlib.import_module("clover_cli.config")
        cfg_defaults = getattr(config_mod, "DEFAULT_CONFIG", None)
        if isinstance(cfg_defaults, dict) and isinstance(cfg_defaults.get("checkpoints"), dict):
            defaults.update(cfg_defaults["checkpoints"])
        load_fn = getattr(config_mod, "load_config", None)
        if callable(load_fn):
            cfg = load_fn()
    except Exception:
        cfg = {}

    cp_cfg = cfg.get("checkpoints") if isinstance(cfg, dict) else {}
    if isinstance(cp_cfg, bool):
        cp_cfg = {"enabled": cp_cfg}
    elif not isinstance(cp_cfg, dict):
        cp_cfg = {}

    return {
        "enabled": bool(cp_cfg.get("enabled", defaults["enabled"])),
        "max_snapshots": int(cp_cfg.get("max_snapshots", defaults["max_snapshots"])),
        "max_total_size_mb": int(cp_cfg.get("max_total_size_mb", defaults["max_total_size_mb"])),
        "max_file_size_mb": int(cp_cfg.get("max_file_size_mb", defaults["max_file_size_mb"])),
    }


def _format_path_summary(paths: list[str], limit: int = 10) -> str:
    shown = ", ".join(paths[:limit])
    more = f" (+{len(paths) - limit} more)" if len(paths) > limit else ""
    return shown + more


def _nested_repos_note(repos: list[str]) -> str:
    return (
        "Not restorable (nested git repos, checkpoints do not store them): "
        f"{_format_path_summary(repos)}"
    )


def _any_session_running_in_cwd(server: Any, state: Any) -> bool:
    if state.is_running:
        return True
    sm = getattr(server, "session_manager", None)
    if sm is None:
        return False
    sessions = getattr(sm, "_sessions", None)
    if not isinstance(sessions, dict):
        return False
    from pathlib import Path
    from acp_adapter.session import _normalize_cwd_for_compare

    target_cwd = Path(_normalize_cwd_for_compare(state.cwd or "."))
    lock = getattr(sm, "_lock", None)
    if lock is not None:
        with lock:
            active_sessions = list(sessions.values())
    else:
        active_sessions = list(sessions.values())
    for other in active_sessions:
        if getattr(other, "is_running", False):
            other_cwd = Path(_normalize_cwd_for_compare(getattr(other, "cwd", None) or "."))
            if (
                other_cwd == target_cwd
                or target_cwd in other_cwd.parents
                or other_cwd in target_cwd.parents
            ):
                return True
    return False


def _cmd_rollback(server: Any, args: str, state: Any) -> CommandOutcome:
    from tools.checkpoint_manager import CheckpointManager, format_checkpoint_list

    if _any_session_running_in_cwd(server, state):
        text = "Wait for the running turn to finish, or /stop it first."
        card = build_command_card(
            "rollback",
            kind="list",
            title="Checkpoints",
            summary="Busy",
            data={
                "status": "error",
                "error": text,
                "busy": True,
                "cwd": state.cwd or ".",
                "checkpoints": [],
                "restored": False,
            },
        )
        return CommandOutcome(text=text, card=card)

    cp_settings = _load_checkpoint_settings()
    enabled = cp_settings["enabled"]
    limits_data = {
        "maxSnapshots": cp_settings["max_snapshots"],
        "maxTotalSizeMb": cp_settings["max_total_size_mb"],
        "maxFileSizeMb": cp_settings["max_file_size_mb"],
    }

    if not enabled:
        text = t("gateway.rollback.not_enabled")
        card = build_command_card(
            "rollback",
            kind="list",
            title="Checkpoints",
            summary="Disabled",
            data={
                "status": "error",
                "enabled": False,
                "error": text,
                "cwd": state.cwd or ".",
                "checkpoints": [],
                "restored": False,
                "limits": limits_data,
            },
        )
        return CommandOutcome(text=text, card=card)

    mgr = CheckpointManager(
        enabled=True,
        max_snapshots=cp_settings["max_snapshots"],
        max_total_size_mb=cp_settings["max_total_size_mb"],
        max_file_size_mb=cp_settings["max_file_size_mb"],
    )
    cwd = state.cwd or "."
    restore_all = False
    confirmed = False
    arg_parts = []
    for tok in args.split():
        low = tok.lower()
        if low in ("--all", "--force"):
            restore_all = True
        elif low == "--confirm":
            confirmed = True
        else:
            arg_parts.append(tok)
    arg = " ".join(arg_parts).strip()

    checkpoints = mgr.list_checkpoints(cwd)
    cp_items = [
        {
            "id": str(cp.get("short_hash") or cp.get("hash") or ""),
            "hash": str(cp.get("hash") or ""),
            "time": str(cp.get("timestamp") or ""),
            "reason": str(cp.get("reason") or ""),
            "filesChanged": int(cp.get("files_changed") or 0),
        }
        for cp in checkpoints
    ]

    if not arg:
        text = format_checkpoint_list(checkpoints, cwd)
        card = build_command_card(
            "rollback",
            kind="list",
            title="Checkpoints",
            summary=f"{len(cp_items)} checkpoint(s)",
            data={
                "status": "list",
                "enabled": True,
                "cwd": cwd,
                "checkpoints": cp_items,
                "limits": limits_data,
            },
            actions=[
                {
                    "id": f"restore:{cp['id']}",
                    "label": f"Restore {cp['id']}",
                    "command": f"/rollback {cp['id']}",
                    "requiresConfirm": True,
                }
                for cp in cp_items[:5]
                if cp["id"]
            ] or None,
        )
        return CommandOutcome(text=text, card=card)

    if not checkpoints:
        text = t("gateway.rollback.none_found", cwd=cwd)
        card = build_command_card(
            "rollback",
            kind="list",
            title="Checkpoints",
            summary="None found",
            data={
                "status": "error",
                "enabled": True,
                "cwd": cwd,
                "checkpoints": [],
                "restored": False,
                "error": text,
                "limits": limits_data,
            },
        )
        return CommandOutcome(text=text, card=card)

    target_hash: Optional[str] = None
    target_cp: Optional[dict[str, Any]] = None
    # 1. Exact full/short hash match first so all-digit IDs (e.g. "98484625")
    # are never misinterpreted as 1-based list indices.
    for cp in checkpoints:
        full = str(cp.get("hash") or "")
        short = str(cp.get("short_hash") or "")
        if arg == full or (short and arg == short):
            target_cp = cp
            target_hash = full
            break
    # 2. Prefix match for >=4-char prefixes (still before integer indexing).
    if not target_hash and len(arg) >= 4:
        for cp in checkpoints:
            full = str(cp.get("hash") or "")
            if full and full.startswith(arg):
                target_cp = cp
                target_hash = full
                break
    # 3. 1-based list index.
    if not target_hash:
        try:
            idx = int(arg) - 1
            if 0 <= idx < len(checkpoints):
                target_cp = checkpoints[idx]
                target_hash = checkpoints[idx]["hash"]
        except ValueError:
            pass
    # 4. Short non-index hex prefix fallback (<4 chars).
    if not target_hash:
        for cp in checkpoints:
            full = str(cp.get("hash") or "")
            if full and full.startswith(arg):
                target_cp = cp
                target_hash = full
                break

    # 5. Still in the history but past the list limit (the safety backup of an
    # earlier rollback can push a checkpoint off the end of the list).
    if not target_hash and hasattr(mgr, "find_checkpoint"):
        target_cp = mgr.find_checkpoint(cwd, arg)
        target_hash = str(target_cp["hash"]) if target_cp else None

    if not target_hash:
        text = f"Checkpoint '{arg}' not found."
        card = build_command_card(
            "rollback",
            kind="list",
            title="Checkpoints",
            summary="Not found",
            data={
                "status": "error",
                "enabled": True,
                "cwd": cwd,
                "checkpoints": cp_items,
                "restored": False,
                "error": text,
                "limits": limits_data,
            },
        )
        return CommandOutcome(text=text, card=card)

    short_id = target_hash[:8]
    if not confirmed:
        confirm_cmd = (
            f"/rollback {short_id} --all --confirm"
            if restore_all
            else f"/rollback {short_id} --confirm"
        )
        ledger_empty = False
        preview_skipped: list[str] = []
        preview_restore: list[str] = []
        if not restore_all and hasattr(mgr, "safe_restore_plan"):
            try:
                plan = mgr.safe_restore_plan(cwd, target_hash)
                if isinstance(plan, dict) and plan.get("success"):
                    if plan.get("ledger_empty"):
                        ledger_empty = True
                    else:
                        preview_skipped = list(plan.get("skipped") or [])
                        preview_restore = list(plan.get("restore") or [])
            except Exception:
                logger.debug("ACP /rollback preview plan failed", exc_info=True)
        preview_nested: list[str] = []
        if hasattr(mgr, "nested_repos"):
            try:
                preview_nested = list(mgr.nested_repos(cwd))
            except Exception:
                logger.debug("ACP /rollback nested repo search failed", exc_info=True)
        if restore_all:
            scope = "full restore (will overwrite user edits)"
        elif ledger_empty:
            scope = (
                "full restore (no agent-edit ledger for this folder; "
                "a safety backup will be taken first)"
            )
        else:
            scope = "safe restore (preserves user-edited files)"
        lines = [
            f"Confirm restore to checkpoint {short_id} ({scope})?",
            "A pre-rollback snapshot will be taken before any files are changed.",
        ]
        if ledger_empty:
            lines.append(
                "Because there is no agent-edit ledger for this folder, "
                "tracked files will be overwritten with the checkpoint version "
                "(files over the size cap are preserved)."
            )
        elif preview_skipped:
            lines.append(
                f"Will preserve user-edited/untracked files: {_format_path_summary(preview_skipped)}"
            )
        if preview_nested:
            lines.append(_nested_repos_note(preview_nested))
        lines.append(f"Run `{confirm_cmd}` to proceed.")
        text = "\n".join(lines)
        preview_data: dict[str, Any] = {
            "status": "confirm",
            "requiresConfirm": True,
            "confirmed": False,
            "enabled": True,
            "cwd": cwd,
            "checkpoints": cp_items,
            "targetId": short_id,
            "targetHash": target_hash,
            "targetReason": str((target_cp or {}).get("reason") or ""),
            "restoreAll": restore_all,
            "restored": False,
            "limits": limits_data,
        }
        if ledger_empty:
            preview_data["ledgerEmpty"] = True
        if preview_restore or preview_skipped:
            preview_data["plannedRestore"] = preview_restore
            preview_data["skipped_user_edits"] = preview_skipped
        if preview_nested:
            preview_data["not_restorable"] = preview_nested
        card = build_command_card(
            "rollback",
            kind="list",
            title="Confirm restore",
            summary=f"Restore {short_id}?",
            data=preview_data,
            actions=[
                {
                    "id": f"confirm-restore:{short_id}",
                    "label": f"Confirm restore {short_id}",
                    "command": confirm_cmd,
                    "style": "destructive",
                    "requiresConfirm": True,
                },
                {
                    "id": "cancel-restore",
                    "label": "Cancel",
                    "command": "/rollback",
                },
            ],
        )
        return CommandOutcome(text=text, card=card)

    res = mgr.restore(cwd, target_hash, safe=not restore_all)
    ok = bool(res.get("success"))
    skipped_user_edits = list(res.get("skipped_user_edits") or [])
    skipped_oversize = list(res.get("skipped_oversize") or [])
    skipped_unbacked = list(res.get("skipped_unbacked") or [])
    failed_deletes = list(res.get("failed_deletes") or [])
    not_restorable = list(res.get("not_restorable") or [])
    # Never say "restored" when every file was kept or could not be brought back.
    nothing_restored = ok and res.get("restored_files") == []
    backup_failed = bool(res.get("backup_failed"))
    has_warnings = bool(
        skipped_user_edits or skipped_oversize or skipped_unbacked or failed_deletes or not_restorable
    )

    if ok:
        if not nothing_restored:
            lines = [f"Restored checkpoint {short_id}."]
        elif has_warnings:
            lines = [f"Nothing was restored from checkpoint {short_id}."]
        else:
            lines = [f"Nothing to restore: the files already match checkpoint {short_id}."]
        if skipped_user_edits:
            lines.append(f"Kept user-edited files: {_format_path_summary(skipped_user_edits)}")
        if skipped_oversize:
            lines.append(
                f"Kept oversize files (excluded from checkpoints): {_format_path_summary(skipped_oversize)}"
            )
        if skipped_unbacked:
            lines.append(
                f"Kept unbacked files (not in safety backup): {_format_path_summary(skipped_unbacked)}"
            )
        if failed_deletes:
            lines.append(f"Could not delete files: {_format_path_summary(failed_deletes)}")
        if not_restorable:
            lines.append(_nested_repos_note(not_restorable))
        text = "\n".join(lines)
        if nothing_restored:
            summary = "Nothing restored" if has_warnings else "Nothing to restore"
        else:
            summary = f"Restored {short_id} (with warnings)" if has_warnings else f"Restored {short_id}"
    else:
        text = f"Rollback failed: {res.get('error', 'unknown error')}"
        summary = "Backup failed — aborted" if backup_failed else "Restore failed"

    card_data: dict[str, Any] = {
        "status": "done" if ok else "error",
        "enabled": True,
        "cwd": cwd,
        "checkpoints": cp_items,
        "restored": ok and not nothing_restored,
        "restoredId": short_id if ok and not nothing_restored else None,
        "confirmed": True,
        "restoreAll": restore_all,
        "backupFailed": backup_failed,
        "skipped_user_edits": skipped_user_edits,
        "skipped_oversize": skipped_oversize,
        "failed_deletes": failed_deletes,
        "limits": limits_data,
        "result": res,
    }
    if skipped_unbacked:
        card_data["skipped_unbacked"] = skipped_unbacked
    if not_restorable:
        card_data["not_restorable"] = not_restorable
    if "restored_files" in res:
        card_data["restored_files"] = list(res.get("restored_files") or [])
    if not ok:
        card_data["error"] = str(res.get("error") or "unknown error")

    card = build_command_card(
        "rollback",
        kind="list",
        title="Checkpoints",
        summary=summary,
        data=card_data,
    )
    return CommandOutcome(text=text, card=card)


def _cmd_suggestions(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli.suggestions_cmd import handle_suggestions_command

    text = handle_suggestions_command(args, origin=None, surface="app")
    items: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    try:
        from cron import suggestions as store

        for raw in store.list_pending() or []:
            sid = str(raw.get("id") or "")
            title = str(raw.get("name") or raw.get("title") or (raw.get("job_spec") or {}).get("name") or "Suggestion")
            schedule = str(raw.get("schedule_display") or (raw.get("job_spec") or {}).get("schedule") or "")
            item_actions = []
            if sid:
                item_actions = [
                    {"id": f"accept:{sid}", "label": "Accept", "command": f"/suggestions accept {sid}", "style": "primary"},
                    {"id": f"dismiss:{sid}", "label": "Dismiss", "command": f"/suggestions dismiss {sid}", "style": "destructive"},
                ]
                actions.extend(item_actions)
            items.append(
                {
                    "id": sid,
                    "title": title,
                    "schedule": schedule,
                    "summary": str(raw.get("description") or raw.get("reason") or ""),
                    "actions": item_actions,
                }
            )
    except Exception:
        logger.debug("ACP /suggestions structured read failed", exc_info=True)

    card = build_command_card(
        "suggestions",
        kind="list",
        title="Suggestions",
        summary=f"{len(items)} pending" if items else "None pending",
        data={"items": items, "count": len(items)},
        actions=actions or None,
    )
    return CommandOutcome(text=text, card=card)


def _cmd_reload_mcp(server: Any, args: str, state: Any) -> CommandOutcome:
    try:
        from clover_cli.mcp_startup import ensure_mcp_discovery_before_agent_build

        ensure_mcp_discovery_before_agent_build()
    except Exception as exc:
        logger.debug("ACP /reload-mcp discovery refresh note: %s", exc)

    server._apply_session_mcp_toolsets(state, reason="reload-mcp")
    text = "Reloaded MCP servers and refreshed session tools."
    card = build_command_card(
        "reload-mcp",
        kind="plain",
        title="MCP reloaded",
        summary="Session tools refreshed",
        data={"reloaded": True},
    )
    return CommandOutcome(text=text, card=card)


def _cmd_refine(server: Any, args: str, state: Any) -> CommandOutcome:
    if state.is_running:
        text = "Agent is running — wait for the turn to finish, then /refine."
        return CommandOutcome(
            text=text,
            card=build_command_card("refine", kind="plain", title="Refine", summary="Busy", data={"state": "busy", "saved": None}),
        )
    if not state.history:
        text = "Nothing to refine yet — send a message first."
        return CommandOutcome(
            text=text,
            card=build_command_card("refine", kind="plain", title="Refine", summary="Empty", data={"state": "empty", "saved": None}),
        )
    focus = args.strip() or None
    snapshot = list(state.history)
    review_skills = "skill_manage" in (getattr(state.agent, "valid_tool_names", None) or set())
    try:
        if callable(getattr(state.agent, "_spawn_background_review", None)):
            state.agent._spawn_background_review(
                messages_snapshot=snapshot,
                review_memory=True,
                review_skills=review_skills,
                focus=focus,
            )
        else:
            from agent.background_review import spawn_background_review_thread

            result = spawn_background_review_thread(
                state.agent,
                snapshot,
                review_memory=True,
                review_skills=review_skills,
                focus=focus,
            )
            if isinstance(result, tuple) and callable(result[0]):
                threading.Thread(
                    target=result[0],
                    name=f"clover-acp-refine-{state.session_id[:8]}",
                    daemon=True,
                ).start()
        tail = f" (focus: {focus})" if focus else ""
        text = (
            f"⚗ Reviewing this conversation in the background{tail} — "
            "any memory/skill updates will be reported when done."
        )
        state_label = "started"
        saved = {"focus": focus, "reviewMemory": True, "reviewSkills": review_skills}
    except Exception as exc:
        text = f"/refine failed to start: {exc}"
        state_label = "error"
        saved = None

    card = build_command_card(
        "refine",
        kind="plain",
        title="Refine",
        summary=state_label.capitalize(),
        data={"state": state_label, "saved": saved},
    )
    return CommandOutcome(text=text, card=card)


def _cmd_review(server: Any, args: str, state: Any) -> CommandOutcome:
    if state.is_running:
        text = "Agent is running — wait for the turn to finish, then /review."
        return CommandOutcome(
            text=text,
            card=build_command_card("review", kind="plain", title="Review", summary="Busy", data={"state": "busy", "result": None}),
        )
    if not state.history:
        text = "Nothing to review yet — send a message first."
        return CommandOutcome(
            text=text,
            card=build_command_card("review", kind="plain", title="Review", summary="Empty", data={"state": "empty", "result": None}),
        )
    try:
        from agent.review_engine import format_dispatch_note, start_review

        result = start_review(state.agent, list(state.history), args.strip())
        text = format_dispatch_note(result)
        state_label = "running"
    except ValueError as exc:
        text = str(exc)
        result = None
        state_label = "error"
    except Exception as exc:
        text = f"/review failed to start: {exc}"
        result = None
        state_label = "error"

    card = build_command_card(
        "review",
        kind="plain",
        title="Independent review",
        summary=state_label.capitalize(),
        data={"state": state_label, "result": result},
    )
    return CommandOutcome(text=text, card=card)


def _cmd_plan(server: Any, args: str, state: Any) -> CommandOutcome:
    from agent.plan_prompt import build_plan_prompt

    task = args.strip()
    prompt = build_plan_prompt(task)
    plan_dir = Path(state.cwd or ".") / ".clover" / "plans"
    latest_plan = None
    if plan_dir.is_dir():
        plans = sorted(plan_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
        if plans:
            latest_plan = str(plans[0])
    text = "Entering plan mode — drafting a saved implementation plan." if task else "Entering plan mode — tell me what to plan."
    card = build_command_card(
        "plan",
        kind="plain",
        title="Plan mode",
        summary=task[:60] if task else "Planning only",
        data={"task": task, "planFile": latest_plan},
    )
    return CommandOutcome(text=text, card=card, follow_up_prompt=prompt)


def _cmd_learn(server: Any, args: str, state: Any) -> CommandOutcome:
    from agent.learn_prompt import build_learn_prompt

    req = args.strip()
    prompt = build_learn_prompt(req)
    text = "Learning a reusable skill from your request." if req else "Learning a reusable skill from this conversation."
    card = build_command_card(
        "learn",
        kind="plain",
        title="Learn skill",
        summary=req[:60] if req else "From conversation",
        data={"request": req},
    )
    return CommandOutcome(text=text, card=card, follow_up_prompt=prompt)


def _cmd_init(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli.init_command import build_init_prompt_for_cwd

    extra = args.strip()
    prompt = build_init_prompt_for_cwd(state.cwd or None, extra=extra)
    text = "Scanning the workspace to generate or update AGENTS.md."
    card = build_command_card(
        "init",
        kind="plain",
        title="Project init",
        summary="AGENTS.md",
        data={"cwd": state.cwd, "extra": extra},
    )
    return CommandOutcome(text=text, card=card, follow_up_prompt=prompt)


def _cmd_moa(server: Any, args: str, state: Any) -> CommandOutcome:
    from clover_cli.config import load_config
    from clover_cli.moa_config import build_moa_turn_prompt, moa_usage

    raw = args.strip()
    if not raw:
        text = moa_usage()
        card = build_command_card(
            "moa",
            kind="plain",
            title="Mixture of Agents",
            summary="Usage",
            data={"state": "usage", "prompt": None},
        )
        return CommandOutcome(text=text, card=card)

    try:
        cfg = load_config()
    except Exception:
        cfg = {}
    prompt = build_moa_turn_prompt(raw, config=cfg)
    text = f"Running Mixture of Agents for: {raw[:80]}"
    card = build_command_card(
        "moa",
        kind="plain",
        title="Mixture of Agents",
        summary=raw[:60],
        data={"state": "running", "prompt": raw},
    )
    return CommandOutcome(text=text, card=card, follow_up_prompt=prompt)


EXTRA_COMMAND_HANDLERS: dict[str, Callable[[Any, str, Any], CommandOutcome]] = {
    "agents": _cmd_agents,
    "bg": _cmd_bg,
    "blueprint": _cmd_blueprint,
    "bundles": _cmd_bundles,
    "busy": _cmd_busy,
    "codex-runtime": _cmd_codex_runtime,
    "council": _cmd_council,
    "curator": _cmd_curator,
    "debug": _cmd_debug,
    "diff": _cmd_diff,
    "egress": _cmd_egress,
    "goal": _cmd_goal,
    "heartbeat": _cmd_heartbeat,
    "init": _cmd_init,
    "insights": _cmd_insights,
    "kanban": _cmd_kanban,
    "learn": _cmd_learn,
    "loop": _cmd_loop,
    "memory": _cmd_memory,
    "moa": _cmd_moa,
    "pause": _cmd_pause,
    "plan": _cmd_plan,
    "profile": _cmd_profile,
    "refine": _cmd_refine,
    "reload-mcp": _cmd_reload_mcp,
    "results": _cmd_results,
    "review": _cmd_review,
    "rollback": _cmd_rollback,
    "save": _cmd_save,
    "subgoal": _cmd_subgoal,
    "suggestions": _cmd_suggestions,
    "title": _cmd_title,
    "whoami": _cmd_whoami,
}

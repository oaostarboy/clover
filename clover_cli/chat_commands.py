"""Chat slash-command cores shared by the messaging gateway and app chats.

The gateway (``gateway/slash_commands.py``) and the app chat server
(``acp_adapter/server.py``, run by the iPhone and desktop apps through the
host) both call these functions, so a command behaves and reads the same on
every chat surface. Each function takes plain inputs (home dir, args text,
callbacks) and returns text; who may run it is decided by the caller.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Optional

from agent.i18n import t

logger = logging.getLogger(__name__)

UPDATE_OUTPUT = ".update_output.txt"
UPDATE_EXIT_CODE = ".update_exit_code"
UPDATE_PROMPT = ".update_prompt.json"
UPDATE_RESPONSE = ".update_response"


# ---------------------------------------------------------------------------
# /update and /repair
# ---------------------------------------------------------------------------


async def update_precheck(args_text: str, action: str = "update") -> Optional[str]:
    """Run the read-only update pre-check. Returns a reply to send instead of
    updating (``/update check``, a managed install, or a blocked pre-check),
    or ``None`` when the update should go ahead."""
    if action != "update":
        return None
    from clover_cli.config import format_managed_message, is_managed

    if is_managed():
        return f"✗ {format_managed_message('update Clover')}"
    try:
        from clover_cli import update_preflight as _preflight

        check_only = _preflight.chat_check_requested(args_text)
        settings = _preflight.preflight_settings()
        if check_only or settings.get("enabled", True):
            report = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: _preflight.run_update_preflight(gateway_mode=True, settings=settings),
            )
            if check_only:
                return _preflight.format_chat_report(report)
            if report.blocked:
                logger.info("/update refused by pre-check: %s", ",".join(report.codes("block")))
                _preflight.record_block_receipt(report)
                return _preflight.format_chat_block(report)
            logger.info(
                "Update pre-check passed in %.1fs (warnings: %s)",
                report.duration_s,
                ",".join(report.codes("warn")) or "none",
            )
    except Exception as exc:
        # The pre-check can only stop an update with positive evidence.
        logger.warning("Update pre-check could not run: %s", exc)
    return None


def _resolve_clover_cmd() -> Optional[list[str]]:
    """The ``clover`` command as argv parts (PATH first, then this interpreter)."""
    clover_bin = shutil.which("clover")
    if clover_bin:
        return [clover_bin]
    try:
        import importlib.util

        if importlib.util.find_spec("clover_cli") is not None:
            return [sys.executable, "-m", "clover_cli.main"]
    except Exception:
        pass
    return None


def spawn_update(
    home: Path,
    action: str = "update",
    *,
    clover_cmd: Optional[list[str]] = None,
) -> Optional[str]:
    """Start ``clover <action> [--gateway]`` detached, writing its output and
    exit code under ``home``. Survives the restart the updater may trigger.
    Returns an error reply, or ``None`` once it is running."""
    from clover_cli.update_contract import drop_update_handoff_env

    clover_cmd = clover_cmd or _resolve_clover_cmd()
    if not clover_cmd:
        return t("gateway.update.clover_cmd_not_found")
    output_path = home / UPDATE_OUTPUT
    exit_code_path = home / UPDATE_EXIT_CODE
    exit_code_path.unlink(missing_ok=True)
    try:
        output_path.unlink(missing_ok=True)  # an earlier update's, shown as this one's until it starts
    except OSError:
        pass
    extra = ["--gateway"] if action == "update" else []
    # A process relaunched by an update's hand-off child inherits that child's
    # CLOVER_UPDATE_REEXEC; this updater is a fresh run.
    spawn_env = drop_update_handoff_env(dict(os.environ))

    if sys.platform == "win32":
        import textwrap
        from clover_cli._subprocess_compat import windows_detach_popen_kwargs

        # Run the updater as a module under this interpreter: the clover.exe
        # shim holds itself open and the update has to replace it.
        helper = textwrap.dedent(
            """
            import os, subprocess, sys
            output_path = sys.argv[1]
            exit_code_path = sys.argv[2]
            cmd = sys.argv[3:]
            hidden = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            env = dict(os.environ)
            env["PYTHONUNBUFFERED"] = "1"
            with open(output_path, "wb") as f:
                proc = subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT, env=env, creationflags=hidden)
                rc = proc.wait(timeout=3600)
            with open(exit_code_path, "w", encoding="utf-8") as f:
                f.write(str(rc))
            """
        ).strip()
        argv = [
            sys.executable, "-c", helper, str(output_path), str(exit_code_path),
            sys.executable, "-m", "clover_cli.main", action, *extra,
        ]
        # The update stops the desktop app's host, and with it every charm's job.
        from clover_cli.windows_app_pause import in_app_chat

        if in_app_chat():
            from clover_cli._subprocess_compat import spawn_outside_job

            if spawn_outside_job(argv, spawn_env):
                return None
            # Started below, the updater sees it can't outlive the app and says so.
        try:
            subprocess.Popen(
                argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=spawn_env, **windows_detach_popen_kwargs(), stdin=subprocess.DEVNULL,
            )
        except OSError:
            # A job that refuses CREATE_BREAKAWAY_FROM_JOB: the rest of the
            # detach still keeps the updater alive.
            from clover_cli._subprocess_compat import windows_detach_flags_without_breakaway

            subprocess.Popen(
                argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=spawn_env,
                creationflags=windows_detach_flags_without_breakaway(), stdin=subprocess.DEVNULL,
            )
        return None

    cmd_str = " ".join(shlex.quote(part) for part in clover_cmd)
    update_cmd = (
        f"PYTHONUNBUFFERED=1 {cmd_str} {action}"
        + (" --gateway" if extra else "")
        + f" > {shlex.quote(str(output_path))} 2>&1; "
        # `status` is read-only in zsh; keep the template zsh-safe.
        f"rc=$?; printf '%s' \"$rc\" > {shlex.quote(str(exit_code_path))}"
    )
    setsid_bin = shutil.which("setsid")
    argv = [setsid_bin, "bash", "-c", update_cmd] if setsid_bin else ["bash", "-c", update_cmd]
    # Under a Linux user unit, start in its own scope so a unit restart
    # (KillMode=mixed) cannot kill the updater.
    from clover_cli.update_contract import escape_gateway_cgroup

    argv, spawn_env = escape_gateway_cgroup(argv, spawn_env)
    subprocess.Popen(
        argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=spawn_env, start_new_session=True, stdin=subprocess.DEVNULL,
    )
    return None


# ---------------------------------------------------------------------------
# /personality
# ---------------------------------------------------------------------------

_UNCHANGED = object()


def personality_command(args: str, config: dict) -> tuple[str, Any]:
    """List or set the personality. Returns ``(reply, new_prompt)``; the
    caller applies ``new_prompt`` to its live agent unless it is
    :data:`PERSONALITY_UNCHANGED`."""
    from clover_cli.config import cfg_get
    from clover_cli.personality import (
        active_personality_name,
        available_personalities,
        describe_personality,
        persist_personality,
        prompt_text,
        resolve_personality,
    )

    args = (args or "").strip()
    personalities = available_personalities(config)
    if not args:
        current = active_personality_name(config)
        lines = [t("gateway.personality.header"), t("gateway.personality.none_option")]
        for name, prompt in personalities.items():
            marker = " ✓" if name == current else ""
            lines.append(t("gateway.personality.item", name=f"{name}{marker}",
                           preview=describe_personality(prompt)))
        lines.append(t("gateway.personality.usage"))
        return "\n".join(lines), _UNCHANGED
    try:
        name, new_prompt = resolve_personality(args, config)
    except ValueError:
        available = "`none`, " + ", ".join(f"`{n}`" for n in personalities)
        return t("gateway.personality.unknown", name=args.lower(), available=available), _UNCHANGED
    if not persist_personality(name):
        return t("gateway.personality.save_failed", error="config write failed"), _UNCHANGED
    if not name:
        return t("gateway.personality.cleared"), prompt_text(
            cfg_get(config, "agent", "system_prompt", default="")
        )
    return t("gateway.personality.set_to", name=name), new_prompt


PERSONALITY_UNCHANGED = _UNCHANGED


# ---------------------------------------------------------------------------
# /reload-skills
# ---------------------------------------------------------------------------


def reload_skills_report() -> tuple[str, Optional[str]]:
    """Rescan skills. Returns ``(reply, note)``; ``note`` (when skills were
    added or removed) is prepended once to the next user message."""
    from agent.skill_commands import reload_skills

    try:
        result = reload_skills()
    except Exception as exc:
        logger.warning("Skills reload failed: %s", exc)
        return t("gateway.reload_skills.failed", error=exc), None
    added = result.get("added", [])
    removed = result.get("removed", [])
    total = result.get("total", 0)

    def _fmt(item: dict) -> str:
        nm, desc = item.get("name", ""), item.get("description", "")
        if desc:
            return t("gateway.reload_skills.item_with_desc", name=nm, desc=desc)
        return t("gateway.reload_skills.item_no_desc", name=nm)

    lines = [t("gateway.reload_skills.header")]
    if not added and not removed:
        lines.append(t("gateway.reload_skills.no_new"))
        lines.append(t("gateway.reload_skills.total", count=total))
        return "\n".join(lines), None
    if added:
        lines.append(t("gateway.reload_skills.added_header"))
        lines.extend(_fmt(i) for i in added)
    if removed:
        lines.append(t("gateway.reload_skills.removed_header"))
        lines.extend(_fmt(i) for i in removed)
    lines.append(t("gateway.reload_skills.total", count=total))

    sections = ["[USER INITIATED SKILLS RELOAD:"]
    if added:
        sections += ["", "Added Skills:", *(_fmt(i) for i in added)]
    if removed:
        sections += ["", "Removed Skills:", *(_fmt(i) for i in removed)]
    sections += ["", "Use skills_list to see the updated catalog.]"]
    return "\n".join(lines), "\n".join(sections)


# ---------------------------------------------------------------------------
# /skills (pending skill-write review)
# ---------------------------------------------------------------------------


def skills_review(args_text: str, config_path: Path, on_mode_change: Callable[[], None] = lambda: None) -> str:
    """The chat ``/skills`` surface: review staged skill writes."""
    from clover_cli.config import atomic_config_write, read_user_config_raw
    from clover_cli.write_approval_commands import handle_pending_subcommand
    from tools import write_approval as wa

    args = (args_text or "").split()
    gate_on = wa.write_approval_enabled(wa.SKILLS)
    wants_toggle = bool(args) and args[0].lower() in {"approval", "mode"}
    if not gate_on and not wants_toggle and wa.pending_count(wa.SKILLS) == 0:
        return ("Skill write approval is off (skills.write_approval). "
                "Enable it with /skills approval on, then review staged "
                "writes here with /skills pending.")

    def _set_approval(enabled: bool):
        user_config = read_user_config_raw(config_path)
        user_config.setdefault("skills", {})["write_approval"] = bool(enabled)
        atomic_config_write(config_path, user_config)
        on_mode_change()

    out = handle_pending_subcommand(wa.SKILLS, args, set_mode_fn=_set_approval)
    if out is None:
        return ("Unknown /skills subcommand on this platform. Use: pending, "
                "approve <id>, reject <id>, diff <id>, approval <on|off>. "
                "(Search/install are CLI-only.)")
    if args and args[0].lower() == "diff" and len(out) > 3000:
        pending_id = args[1] if len(args) > 1 else "<id>"
        out = (out[:3000] + "\n… (truncated — full diff in "
               f"~/.clover/pending/skills/{pending_id}.json)")
    return out


# ---------------------------------------------------------------------------
# /cron (read-only list)
# ---------------------------------------------------------------------------


def cron_list_text() -> str:
    """Plain list of scheduled jobs (read-only)."""
    from cron.jobs import effective_job_state, list_jobs

    jobs = list_jobs(include_disabled=True)
    if not jobs:
        return "No scheduled jobs."
    lines = ["Scheduled jobs:"]
    for job in jobs:
        schedule = job.get("schedule_display") or (job.get("schedule") or {}).get("value", "?")
        state = effective_job_state(job)
        lines.append(f"• {job.get('name') or '(unnamed)'} [{state}] — {schedule}; next: {job.get('next_run_at') or '—'}")
    return "\n".join(lines)

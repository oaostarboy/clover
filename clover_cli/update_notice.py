"""How an ``/update`` typed in an app chat ended, told once, in that chat.

The update restarts the app, its host and the ``clover acp`` process that was
streaming the reply, so on every system that reply can stop half way. Before the
updater starts, the chat's session is written down here. Whoever is there when
the updater is gone says how it went: the reply itself when it lived, else the
next ``clover acp`` of the same chat, which the host asks to pick up the turn it
cut off (``acp_adapter/server.py``).

``clover update`` in a terminal writes no note, so no chat hears about it.
Messenger chats have their own (``.update_pending.json``, ``gateway/run.py``).
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

NOTE_NAME = ".update_chat.json"
# From the host's prompt to a chat whose turn its restart cut off (host/src/agent/bot/mod.rs, RESUME_PROMPT).
HOST_RESUME_MARK = "[Clover restarted on this computer and interrupted you mid-turn."
# The updater writes its exit code just after it is gone; a killed one never does.
EXIT_CODE_GRACE = 15.0
# Before its first line of output it may still be starting (a slow disk).
START_GRACE = 120.0
# After the updater, the restart watcher checks the gateways and may roll back.
VERIFY_MAX = 600.0

_ROOT = Path(__file__).resolve().parent.parent


def _version() -> str:
    try:
        import tomllib

        with open(_ROOT / "pyproject.toml", "rb") as f:
            return str(tomllib.load(f)["project"]["version"])
    except Exception:
        return ""


def _code() -> str:
    try:
        from acp_adapter.reload_watch import install_fingerprint

        return install_fingerprint(_ROOT)
    except Exception:
        return ""


# ── who asked ──────────────────────────────────────────────────────────────


def remember(home: Path, session_id: str) -> None:
    """Note the chat that asks, and what is installed now. Never raises."""
    note = {"session": session_id, "at": time.time(), "version": _version(), "code": _code()}
    _write(home, note)


def _write(home: Path, note: dict) -> None:
    path = home / NOTE_NAME
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(note), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("Could not note which chat asked for the update: %s", exc)


def owed(home: Path, session_id: str) -> Optional[dict]:
    """The note when this chat still has to hear how its update ended."""
    try:
        note = json.loads((home / NOTE_NAME).read_text(encoding="utf-8"))
        float(note["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return note if note.get("session") == session_id else None


def claim(home: Path, note: dict) -> bool:
    """Take the note away. True for exactly one caller, who then tells the chat."""
    if owed(home, note["session"]) != note:
        return False
    taken = home / f"{NOTE_NAME}.{os.getpid()}"
    try:
        os.rename(home / NOTE_NAME, taken)
    except OSError:
        return False
    taken.unlink(missing_ok=True)
    return True


def give_back(home: Path, note: dict) -> None:
    """The chat could not be told: the next one to look does it."""
    if not (home / NOTE_NAME).exists():
        _write(home, note)


# ── has it ended? ──────────────────────────────────────────────────────────


def updater_alive(home: Path) -> bool:
    """Whether the updater that holds this home's lock still runs, however long it
    takes. Unlike the lock itself this doesn't give up on a slow one, and a reused
    PID (started after the lock was taken) doesn't count."""
    from clover_cli.update_lock import MARKER_NAME, updater_process_alive

    try:
        pid, started = (home / MARKER_NAME).read_text(encoding="utf-8").split()[:2]
        import psutil

        if psutil.Process(int(pid)).create_time() <= float(started) + 2:
            return True
    except Exception:
        pass
    return updater_process_alive(home)


def already_running(home: Path) -> bool:
    """Another /update in this home is at work; its chat hears the result."""
    from clover_cli.update_lock import MARKER_NAME, read_live_update

    return read_live_update(path=home / MARKER_NAME) is not None


class Ending:
    """Watches one update until its result is final."""

    def __init__(self, home: Path):
        self.home = home
        self._gone_since: Optional[float] = None

    def _exit_file(self) -> Path:
        from clover_cli.chat_commands import UPDATE_EXIT_CODE

        return self.home / UPDATE_EXIT_CODE

    def _has_output(self) -> bool:
        from clover_cli.chat_commands import UPDATE_OUTPUT

        try:
            return (self.home / UPDATE_OUTPUT).stat().st_size > 0
        except OSError:
            return False

    def reached(self) -> bool:
        """Ask repeatedly. The exit code alone is not the end: the updater writes it
        before it restarts the gateways, and corrects it when that fails."""
        from clover_cli.update_restart_watcher import verification_expired, verification_pending

        if updater_alive(self.home):
            self._gone_since = None
            return False
        now = time.monotonic()
        if self._gone_since is None:
            self._gone_since = now
            return False
        gone = now - self._gone_since
        if not self._exit_file().exists() and gone < (EXIT_CODE_GRACE if self._has_output() else START_GRACE):
            return False
        return not verification_pending(self.home) or verification_expired(gone, VERIFY_MAX)


def ended_long_ago(home: Path, note: dict) -> bool:
    """One look, for a message that must not wait: the update is over for certain."""
    from clover_cli.update_restart_watcher import verification_expired, verification_pending

    if updater_alive(home) or time.time() - note["at"] < START_GRACE:
        return False
    return not verification_pending(home) or verification_expired(time.time() - note["at"], VERIFY_MAX)


# ── what to say ────────────────────────────────────────────────────────────


# The updater's own words for a gateway it could not bring back (update_cmd.py).
_GATEWAY_FAILED = ("Update incomplete", "Gateway restart failed")
_GATEWAY_WHY = "Clover's background service didn't restart. If a charm doesn't answer, restart this computer."
# Output of the build tools and tracebacks: never the reason, and full of paths.
_NOISE = re.compile(r"^✗ Build failed in |^error during build|^Build failed with |^npm (error|warn)|^at \S|^File \"|^Traceback|file://")
_PATH = re.compile(r"(?<![\w:/.])(?:~|[A-Za-z]:)?[/\\][\w.@+-]+[/\\]\S*")


def _gateway_failed(output: str) -> bool:
    return any(words in output for words in _GATEWAY_FAILED)


def _why(output: str) -> str:
    """The updater's own reason, without its progress lines, build errors and paths."""
    from tools.ansi_strip import strip_ansi

    if _gateway_failed(output):
        return _GATEWAY_WHY
    lines = [line.strip() for line in strip_ansi(output).splitlines()]
    lines = [line for line in lines if line and not line.startswith(("→", "✓", "(code:")) and not _NOISE.search(line)]
    at = max((i for i, line in enumerate(lines) if line.startswith("✗")), default=None)
    if at is None and "✗" in output:
        return ""  # only build errors: the last lines say nothing about the failure
    picked = lines[-3:] if at is None else lines[at:at + 6]
    return _PATH.sub("a file", "\n".join(picked)).removeprefix("✗").strip()[:700]


def result_text(home: Path, note: dict) -> str:
    """Updated to which version, or that it did not update and why."""
    from clover_cli.chat_commands import UPDATE_EXIT_CODE, UPDATE_OUTPUT
    from clover_cli.release_notes import is_rollback_outcome, read_this_runs_receipt
    from clover_cli.update_contract import parse_update_exit_code

    try:
        raw = (home / UPDATE_EXIT_CODE).read_text(encoding="utf-8")
        code = parse_update_exit_code(raw, home, (home / NOTE_NAME,))
    except OSError:
        code = None  # killed: nobody was left to write it
    try:
        output = (home / UPDATE_OUTPUT).read_bytes().decode("utf-8", errors="replace")
    except OSError:
        output = ""
    receipt = read_this_runs_receipt(home, note["at"]) or {}
    rolled_back = is_rollback_outcome(receipt.get("outcome"))
    version = _version()
    now = f"version {version}" if version else "the newest version"
    still = f" It is still version {version}." if version else ""
    changed = bool(note.get("code")) and _code() != note["code"]
    # Whatever started a killed updater may still write an exit code for it. An updater
    # that ended by itself said why, or finished its receipt.
    finished = receipt.get("outcome") not in (None, "", "running")
    killed = code is None or (code != 0 and not finished and "✗" not in output and not _gateway_failed(output))

    if output.startswith("The update didn't finish. ") and "gateway" in output and not rolled_back:
        return output.strip()
    if code == 0 and not rolled_back:
        if version and version != note.get("version"):
            return f"Clover is updated to {now}."
        if changed:
            return f"Clover is updated ({now})."
        return f"Clover is up to date ({now})."
    if rolled_back:
        why = str(receipt.get("user_message") or "The new version didn't start, so the old one was put back.")
    elif killed:
        why = "The update stopped before it finished. Send /update to try again."
    else:
        why = _why(output) or f"The updater ended with exit code {code}."
    if changed and not rolled_back:
        return f"Clover is now {now}, but the update didn't finish.\n{why}"
    return f"Clover didn't update.{still}\n{why}"

"""Windows: stop this install's own desktop app for an update, and bring it back.

The app's PC-side host runs one ``clover acp`` per charm from the install's venv,
and Windows lets nobody replace files that are in use. So the updater stops the
app, its host and those agents itself, and starts them again.

Only what is positively this install's is ever stopped:

* the app: programs inside the one app folder this install's swap receipt names;
* its agents: ``clover acp`` started by that app's host, and what they started.

Everything else (another install, a terminal the user opened, also one inside the
app, an unknown program) is left alone, and the updater keeps refusing on it.

Coming back does not depend on the updater living: a small separate process (this
same file, copied out of the install, stdlib only) waits for the updater to end and
starts what is still missing. ``app-paused.json`` holds what to start and who owns
the update; whoever finishes first removes it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterable, NamedTuple, Optional

logger = logging.getLogger(__name__)

STATE_NAME = "app-paused.json"
KEEPER_NAME = "windows_app_keeper.py"
APP_EXE = "clover.exe"
SUPERVISOR_EXE = "clover-hostw.exe"
HOST_EXE = "clover-host.exe"
# A live updater that hung: the user gets the app back anyway.
KEEPER_MAX_SECONDS = 3600.0
MSG_CANT_OUTLIVE = (
    "This update was started inside the Clover app, and Windows would end it when the app closes. "
    "Open Windows Terminal and type: clover update"
)

_CREATE_NO_WINDOW = 0x08000000
_DETACHED = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
_BREAKAWAY = 0x01000000


class Proc(NamedTuple):
    pid: int
    ppid: int
    created: float
    exe: str
    argv: tuple[str, ...]


# ── which programs are ours ────────────────────────────────────────────────


def _norm(path: str) -> str:
    return str(path).replace("/", "\\").rstrip("\\").lower()


def _under(exe: str, root: str | Path) -> bool:
    return bool(exe) and _norm(exe).startswith(_norm(str(root)) + "\\")


def _base(path: str) -> str:
    return _norm(path).rsplit("\\", 1)[-1]


def is_agent_argv(argv: Iterable[str]) -> bool:
    """``clover acp`` in each form Windows shows it: the launcher, the Python it
    runs, ``-m clover_cli.main acp``, and the ``cmd /c`` that may start it."""
    args = [str(a) for a in argv]
    for before, arg in zip(args, args[1:]):
        if arg == "acp" and (before == "clover_cli.main" or _base(before) in ("clover", "clover.exe")):
            return True
    if args and _base(args[0]) in ("cmd", "cmd.exe") and any(a.lower() == "/c" for a in args):
        return bool(re.search(r'(?:^|[\\/"\s])clover(?:\.exe)?"*\s+acp(?:["\s]|$)', " ".join(args), re.I))
    return False


def _parents(proc: Proc, by_pid: dict[int, Proc]) -> list[Proc]:
    """Its live ancestors, nearest first. A parent younger than its child is a
    reused PID, so the walk ends there."""
    chain: list[Proc] = []
    seen = {proc.pid}
    while True:
        up = by_pid.get(proc.ppid)
        if up is None or up.pid in seen or up.created > proc.created + 0.001:
            return chain
        chain.append(up)
        seen.add(up.pid)
        proc = up


def split_own(procs: Iterable[Proc], root: str | Path, me: int) -> tuple[list[Proc], list[Proc]]:
    """``(app, agents)``: the app's own programs, and the agents its host runs.

    The running updater and the helper that started it are never in the second
    list, although a /update typed in a chat makes them descendants of an agent.
    """
    by_pid = {p.pid: p for p in procs}
    app = [p for p in by_pid.values() if _under(p.exe, root)]
    app_pids = {p.pid for p in app}
    mine = {me}
    if me in by_pid:
        for up in _parents(by_pid[me], by_pid):
            if is_agent_argv(up.argv) or up.pid in app_pids:
                break
            mine.add(up.pid)
    agents = []
    for p in by_pid.values():
        if p.pid in app_pids or p.pid in mine:
            continue
        line = [p, *_parents(p, by_pid)]
        at = next((i for i, q in enumerate(line) if q.pid in app_pids), None)
        if at is not None and any(is_agent_argv(q.argv) for q in line[:at]):
            agents.append(p)
    return app, agents


def _snapshot() -> list[Proc]:
    import psutil

    out = []
    for p in psutil.process_iter(["pid", "ppid", "create_time", "exe", "cmdline"]):
        i = p.info
        out.append(Proc(int(i["pid"]), int(i.get("ppid") or 0), float(i.get("create_time") or 0),
                        i.get("exe") or "", tuple(i.get("cmdline") or ())))
    return out


def _is_windows() -> bool:
    from clover_cli import main as _main

    return bool(_main._is_windows())


def _context():
    from clover_cli import desktop_swap, main as _main

    return desktop_swap.context_from_install(_main.PROJECT_ROOT)


def own_app_root(ctx=None) -> Optional[Path]:
    """The app folder this install put there itself (its receipt says so), else None."""
    from clover_cli import desktop_swap

    ctx = ctx or _context()
    root = desktop_swap.install_root(ctx)
    exe = str((desktop_swap.read_receipt(ctx) or {}).get("exec") or "")
    return root if _under(exe, root) else None


def own_agent_pids() -> set[int]:
    """The agents of this install's running app. Empty when anything is unclear, so callers keep refusing."""
    try:
        if not _is_windows():
            return set()
        root = own_app_root()
        if root is None:
            return set()
        return {p.pid for p in split_own(_snapshot(), root, os.getpid())[1]}
    except Exception as exc:
        logger.debug("Could not identify the desktop app's agents: %s", exc)
        return set()


# ── can this updater outlive the app? ──────────────────────────────────────


def started_inside(procs: Iterable[Proc], root: str | Path, me: int) -> Optional[str]:
    """``"chat"`` or ``"terminal"`` when ``me`` runs below the app, else None."""
    by_pid = {p.pid: p for p in procs}
    if me not in by_pid:
        return None
    line = [by_pid[me], *_parents(by_pid[me], by_pid)]
    at = next((i for i, q in enumerate(line) if _under(q.exe, root)), None)
    if at is None:
        return None
    return "chat" if any(is_agent_argv(q.argv) for q in line[:at]) else "terminal"


def _started_here() -> Optional[str]:
    try:
        root = own_app_root() if _is_windows() else None
        return started_inside(_snapshot(), root, os.getpid()) if root is not None else None
    except Exception as exc:
        logger.debug("Could not read where this update was started: %s", exc)
        return None


def in_app_terminal() -> bool:
    """A terminal inside the app closes with it, and would take the update along."""
    return _started_here() == "terminal"


def in_app_chat() -> bool:
    """One of the app's own agents. The host holds it in a job that ends with the host, and
    detaching doesn't leave that job: the venv's python.exe adds a job of its own that does
    allow it, so Windows reports success. Its updater has to be started from outside."""
    return _started_here() == "chat"


# ── stop ───────────────────────────────────────────────────────────────────


def _state_path(ctx) -> Path:
    from clover_cli import desktop_swap

    return desktop_swap.state_dir(ctx) / STATE_NAME


def _write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, path)


def _read_state(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _mine(state: Optional[dict]) -> bool:
    """Whether this process owns the update. The venv's python.exe starts the real Python as
    its child, so what a hand-off recorded can be this process's parent."""
    return bool(state) and state.get("owner") in (os.getpid(), os.getppid())


def _owner_lives(state: dict) -> bool:
    created = _created(int(state.get("owner") or 0))
    return created is not None and created == state.get("owner_created")


def _kill(proc: Proc) -> None:
    """End exactly this process: a reused PID has another start time."""
    import psutil

    try:
        p = psutil.Process(proc.pid)
        if abs(p.create_time() - proc.created) < 0.01:
            p.kill()
    except psutil.Error:
        pass


def stop_for_update() -> Optional[str]:
    """Stop the app, its host and its agents. Returns why the update can't go on, or None.

    Raises nothing the caller has to undo: ``resume`` (or the keeper) starts
    whatever was stopped, also after a refusal here.
    """
    if not _is_windows():
        return None
    from clover_cli import desktop_swap

    try:
        ctx = _context()
        root = own_app_root(ctx)
        if root is None:
            return None
        procs = _snapshot()
        app, agents = split_own(procs, root, os.getpid())
    except Exception as exc:  # not clearly ours: stop nothing, the updater's own guards refuse
        logger.warning("Could not identify the desktop app: %s", exc)
        return None
    path = _state_path(ctx)
    # What an earlier stop saw: this update's (someone reopened the app), or that of an
    # updater that died together with its keeper. Either way the app is still owed.
    before = _read_state(path) or {}
    if not _mine(before) and _owner_lives(before):
        before = {}
    if not app and not agents and not before:
        return None
    if started_inside(procs, root, os.getpid()):
        return MSG_CANT_OUTLIVE

    names = {_base(p.exe) for p in app}
    host = None
    if names & {SUPERVISOR_EXE, HOST_EXE}:
        registered = desktop_swap._windows_run_value(desktop_swap.HOST_RUN_VALUE) or ""
        host = desktop_swap._split_command(registered) if registered else []
        if not host or not _under(host[0], root):
            running = next((p for p in app if _base(p.exe) == SUPERVISOR_EXE), None)
            args = list(running.argv[1:]) if running else ["serve", "--port", str(ctx.host_port)]
            host = [str(root / SUPERVISOR_EXE), *args]
    state = {
        "owner": os.getpid(), "owner_created": _created(os.getpid()), "at": time.time(),
        "root": str(root), "backup": str(desktop_swap.state_dir(ctx) / "backup"), "port": ctx.host_port,
        "host": host or before.get("host"),
        "app": str(root / "Clover.exe") if APP_EXE in names or before.get("app") else None,
    }
    print("→ Closing the Clover app for the update. It opens again by itself.", flush=True)
    _write_state(path, state)
    if not _mine(before):
        _start_keeper(path)
    desktop_swap.stop_processes_under(root, ctx)
    end = time.monotonic() + 20
    while True:
        left_app, left = split_own(_snapshot(), root, os.getpid())
        # The host's end closes its agents' jobs; this is for what that missed. An agent
        # whose host is gone has lost its line to the app, so the first list still counts.
        alive = {(p.pid, p.created) for p in _snapshot()}
        left = [*left, *(p for p in agents if (p.pid, p.created) in alive and p not in left)]
        if not left_app and not left:
            break
        if time.monotonic() >= end:
            return "The Clover app did not close, so the update did not start. Restart the computer, then update again."
        for p in left:
            _kill(p)
        if left_app:
            desktop_swap.stop_processes_under(root, ctx)
        time.sleep(0.5)
    print("  ✓ App closed", flush=True)
    return None


def app_env(ctx) -> dict[str, str]:
    """The environment the app and its host start with: the computer's, not that of
    the one charm whose chat (or whose Python) ran the update."""
    from clover_cli import desktop_swap

    own = _sign_in_env()
    if own:
        return own
    env = {k: v for k, v in ctx.env.items()
           if k.upper() not in ("CLOVER_UPDATE_REEXEC", "CLOVER_HOST_SERVICE", "ELECTRON_RUN_AS_NODE", "NODE_ENV",
                                "VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "PYTHONUNBUFFERED")}
    home = env.get("CLOVER_HOME")
    if home and desktop_swap._shared_home(Path(home)) != Path(home):
        env.pop("CLOVER_HOME")
    return env


def _start_keeper(state: Path) -> None:
    script = state.with_name(KEEPER_NAME)
    shutil.copy2(__file__, script)
    # The plain interpreter, not the venv's: the update replaces that one.
    python = getattr(sys, "_base_executable", None) or sys.executable
    # Through a starter that ends at once: whatever ends the updater's process tree
    # finds no line from it to the keeper.
    starter = "import subprocess,sys;subprocess.Popen(sys.argv[1:],creationflags=0x08000200)"
    _spawn([python, "-c", starter, python, str(script), str(state)], cwd=str(state.parent), flags=_CREATE_NO_WINDOW | 0x200)


def hand_off(pid: int) -> None:
    """The Windows hand-off child finishes the update, so it brings the app back. Never raises."""
    try:
        path = _state_path(_context())
        state = _read_state(path)
        if state and state.get("owner") == os.getpid():
            _write_state(path, {**state, "owner": int(pid), "owner_created": _created(int(pid))})
    except Exception as exc:
        logger.debug("Could not hand the paused app to %s: %s", pid, exc)


def resume() -> None:
    """Bring back what this updater stopped, however the update ended. Never raises."""
    try:
        if not _is_windows():
            return
        path = _state_path(_context())
        state = _read_state(path)
        if not _mine(state):
            return
        ok = bring_back(state)
        path.unlink(missing_ok=True)
        print("  ✓ The Clover app is running again" if ok else
              "  ⚠ The Clover app did not start again. Open Clover from the Start menu.", flush=True)
    except Exception as exc:  # the keeper still has the state file
        logger.warning("Could not start the desktop app again: %s", exc)


# ── bring back (also runs alone, as the keeper) ────────────────────────────


def _k32():
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_uint64)] * 4
    k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    return k


def _created(pid: int) -> Optional[int]:
    """The process's exact start time, or None when it is gone (or off Windows)."""
    if os.name != "nt":
        return None
    import ctypes

    k = _k32()
    h = k.OpenProcess(0x1000 | 0x00100000, False, pid)  # QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    if not h:
        return None
    try:
        if k.WaitForSingleObject(h, 0) == 0:
            return None
        t = [ctypes.c_uint64() for _ in range(4)]
        return int(t[0].value) if k.GetProcessTimes(h, *map(ctypes.byref, t)) else None
    finally:
        k.CloseHandle(h)


def _sign_in_env() -> Optional[dict[str, str]]:
    """The environment Windows gives a program this user starts, without anything the
    updater loaded (one charm's keys). None when Windows doesn't say, or off Windows."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    k, a, u = _k32(), ctypes.WinDLL("advapi32"), ctypes.WinDLL("userenv")
    k.GetCurrentProcess.restype = wintypes.HANDLE
    a.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    u.CreateEnvironmentBlock.argtypes = [ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.BOOL]
    u.DestroyEnvironmentBlock.argtypes = [ctypes.c_void_p]
    token, block = wintypes.HANDLE(), ctypes.c_void_p()
    if not a.OpenProcessToken(k.GetCurrentProcess(), 0x0002 | 0x0008, ctypes.byref(token)):  # DUPLICATE | QUERY
        return None
    try:
        if not u.CreateEnvironmentBlock(ctypes.byref(block), token, False):
            return None
        env, at = {}, block.value
        while line := ctypes.wstring_at(at):
            at += (len(line) + 1) * ctypes.sizeof(ctypes.c_wchar)
            name, _, value = line.partition("=")
            if name:
                env[name] = value
        u.DestroyEnvironmentBlock(block)
        return env if any(n.upper() == "SYSTEMROOT" for n in env) else None
    finally:
        k.CloseHandle(token)


def _running_exes() -> list[str]:
    import ctypes
    from ctypes import wintypes

    k, psapi = _k32(), ctypes.WinDLL("psapi")
    pids, used = (wintypes.DWORD * 8192)(), wintypes.DWORD()
    psapi.EnumProcesses(ctypes.byref(pids), ctypes.sizeof(pids), ctypes.byref(used))
    out = []
    for pid in pids[: used.value // ctypes.sizeof(wintypes.DWORD)]:
        h = k.OpenProcess(0x1000, False, pid) if pid else None
        if not h:
            continue
        buf, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
        if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            out.append(buf.value)
        k.CloseHandle(h)
    return out


def _spawn(argv: list[str], *, cwd: str, env: Optional[dict] = None, flags: int = _DETACHED) -> subprocess.Popen:
    """Start outside the caller's job object, so it isn't ended with the updater."""
    kw: dict[str, Any] = {"cwd": cwd, "env": env, "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                          "stderr": subprocess.DEVNULL, "close_fds": True}
    if os.name != "nt":
        return subprocess.Popen(argv, **kw)
    try:
        return subprocess.Popen(argv, creationflags=flags | _BREAKAWAY, **kw)
    except OSError:  # a job that forbids breaking away
        return subprocess.Popen(argv, creationflags=flags, **kw)


def _host_up(port: int) -> bool:
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/health", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def _put_folder_back(root: Path, backup: Path) -> None:
    """The updater died between moving the old app aside and the new one in."""
    if (root / "Clover.exe").is_file():
        return
    kept = sorted(p for p in backup.glob("*/previous/*") if (p / "Clover.exe").is_file())
    if kept:
        if root.exists():
            os.replace(root, root.with_name(f"{root.name}.broken-{int(time.time())}"))
        shutil.move(str(kept[-1]), str(root))


def bring_back(state: dict, *, tries: int = 3, wait: float = 40.0) -> bool:
    """Start the host and the app unless they already run. True once both do."""
    root = Path(state["root"])
    _put_folder_back(root, Path(state["backup"]))
    env = _sign_in_env()
    want = [(state["host"], SUPERVISOR_EXE)] if state.get("host") else []
    if state.get("app"):
        want.append(([state["app"]], APP_EXE))

    def missing() -> list:
        running = {_base(e) for e in _running_exes() if _under(e, root)}
        return [argv for argv, name in want if name not in running]

    for _ in range(tries):
        for argv in missing():
            try:
                _spawn(argv, cwd=str(root), env=env)
            except OSError as exc:
                logger.warning("Could not start %s: %s", argv[0], exc)
        end = time.monotonic() + wait
        while time.monotonic() < end:
            if (not state.get("host") or _host_up(state["port"])) and not missing():
                return True
            time.sleep(1)
    return False


def keep(path: Path, *, poll: float = 2.0) -> None:
    """The keeper: when the updater ended without bringing the app back, do it."""
    end = time.monotonic() + KEEPER_MAX_SECONDS
    while True:
        state = _read_state(path)
        if state is None:
            if not path.exists():
                return
        elif time.monotonic() >= end or _created(int(state["owner"])) != state.get("owner_created"):
            bring_back(state)
            if _read_state(path) == state:  # else a new update took over meanwhile
                path.unlink(missing_ok=True)
            return
        time.sleep(poll)


if __name__ == "__main__":
    keep(Path(sys.argv[1]))

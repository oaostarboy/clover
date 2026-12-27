"""Restart the gateway even when the updater dies.

WHY THIS EXISTS
---------------
``clover update`` stops a running gateway so it can swap the virtual
environment, then restarts it from an ``atexit`` handler. That handler runs on
a clean exit and on an unhandled exception. It does NOT run when the process
is killed by a signal, killed by the OS under memory pressure, or lost with
the machine.

Those are exactly the cases where the restart matters. Measured on this
codebase:

    updater finishes normally     restart runs
    updater crashes with an error restart runs
    updater killed (SIGTERM)      restart SKIPPED
    updater killed hard (SIGKILL) restart SKIPPED
    hard exit / power loss        restart SKIPPED

Reported from a Windows install on 2026-08-30: the updater stopped the
gateway, then vanished with no completion record. No gateway, no updater, no
supervisor. The assistant went silent and stayed silent until a human noticed.
It happened twice in one day, eleven hours apart, with byte-identical logs.

THE APPROACH
------------
Nothing inside the dying process can be trusted to clean up after it. So the
recovery lives in a SEPARATE process, started before the gateway is stopped.

The watcher polls a single file. While the updater lives, it refreshes that
file. If the file stops being refreshed and no gateway is running, the watcher
starts one and exits. If the updater finishes properly and restarts the
gateway itself, the watcher sees a healthy gateway and exits quietly.

The watcher is deliberately tiny and depends on nothing that an interrupted
update could have broken: no config parsing, no plugin loading, no network.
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
import traceback
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# How often the watcher looks at the beacon.
POLL_SECONDS = 5.0

# How long the beacon may go unrefreshed before the watcher treats the updater
# as dead. Generous: a slow dependency sync can stall the updater's main thread
# for a while, and a false positive would start a second gateway.
BEACON_STALE_SECONDS = 90.0

# An updater PROVEN alive (pid + create_time match) is only treated as hung
# after this long. Nothing refreshes the beacon mid-update, so the 90 s rule
# above applied to a live updater relaunched the gateway in the middle of a
# slow update (Windows runner, /update from chat, 2026-09-29): the gateway
# then held the venv during the dependency sync and was relaunched twice more.
HUNG_UPDATER_SECONDS = 2700.0

# The watcher gives up after this long no matter what, so a forgotten watcher
# cannot linger for days.
WATCHER_MAX_LIFETIME_SECONDS = 3600.0

BEACON_NAME = ".clover-update-heartbeat.json"

# Written by whoever relaunches gateways after an update (the one owner).
# Every other automatic relauncher -- this watcher, a respawn helper's
# ``gateway run --replace`` -- stands down while it is fresh, so a gateway the
# updater just started is never started twice or taken over (Windows,
# 2026-09-29: a second relaunch paused the fresh gateway 8 s after startup and
# nothing came back).
RELAUNCH_MARKER_NAME = ".clover-update-relaunch.json"

# How long a relaunch owns the gateway before other relaunchers may act.
# Covers a slow Windows cold start (imports + adapter connect); past this the
# watcher's real job resumes: nothing up means start one.
RELAUNCH_GRACE_SECONDS = 180.0

# Set on every automatic post-update respawn so ``gateway run --replace`` can
# tell a relaunch helper from a human asking for a takeover.
AUTORELAUNCH_ENV = "CLOVER_GATEWAY_AUTORELAUNCH"
ROLLBACK_MESSAGE = ("The update didn't start correctly, so I went back to the version "
                    "you had before. Nothing was lost. You can try again later.")


def _core_imports_healthy(root: Path, python: Path | None = None) -> bool:
    python = python or root / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        return False
    try:
        return subprocess.run(
            [str(python), "-c", "import clover_cli.main, gateway.run"], cwd=root,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
            stdin=subprocess.DEVNULL,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _beacon_pid(data: dict[str, Any]) -> int:
    """The beacon's ``updater_pid`` as an int; 0 (unknown) if it is malformed.

    A garbled value must read as "no known updater", never raise out of the
    watcher loop or the beacon-clearing path.
    """
    try:
        return int(data.get("updater_pid") or 0)
    except (TypeError, ValueError):
        logger.warning("Malformed updater_pid in update beacon: %r", data.get("updater_pid"))
        return 0


def _process_create_time(pid: int) -> float | None:
    try:
        import psutil  # type: ignore
        return float(psutil.Process(int(pid)).create_time())
    except Exception:
        return None


def _updater_identity_alive(data: dict[str, Any]) -> bool | None:
    """Is the exact updater process recorded in the beacon still running?

    True/False when the beacon recorded the updater's create_time and psutil
    can check it (a recycled PID reads as gone); None when that is unknown,
    so callers fall back to the legacy pid + staleness rule.
    """
    recorded = data.get("updater_create_time")
    pid = _beacon_pid(data)
    if not recorded or pid <= 0:
        return None
    try:
        import psutil  # type: ignore
    except Exception:
        return None
    try:
        return abs(float(psutil.Process(pid).create_time()) - float(recorded)) < 1.0
    except psutil.NoSuchProcess:
        return False
    except Exception:
        return None


def _gateway_identity() -> tuple[int, float] | None:
    """Reuse the process-table gateway signature to detect a restart loop."""
    try:
        import psutil  # type: ignore
        for proc in psutil.process_iter(["cmdline", "create_time"]):
            cmd = " ".join(proc.info.get("cmdline") or [])
            if "clover_cli.main" in cmd and " gateway" in f" {cmd}":
                return proc.pid, float(proc.info["create_time"])
    except Exception:
        pass
    return None


def _current_head(root: Path) -> str | None:
    try:
        result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root,
                                capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=10, stdin=subprocess.DEVNULL)
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _home_identity(target, expected_sha=None):
    """Resolve the worker from this home's PID file, including a replacement."""
    home = Path(target["home"])
    try:
        record = json.loads((home / "gateway.pid").read_text(encoding="utf-8"))
        pid = int(record["pid"] if isinstance(record, dict) else record)
    except (OSError, KeyError, TypeError, ValueError):
        return None
    if pid <= 0 or not _pid_alive(pid):
        return None
    created = _process_create_time(pid)
    if os.name == "nt" and isinstance(record, dict) and record.get("start_time") is not None:
        # gateway.status records Windows creation times in centiseconds.
        if created is not None and round(created * 100) != record["start_time"]:
            return None
    if pid == target["pid"] and target.get("create_time") is not None:
        if created is not None and created != target["create_time"]:
            return None
    if expected_sha:
        try:
            state = json.loads((home / "gateway_state.json").read_text(encoding="utf-8"))
            if state.get("code_sha") and state["code_sha"] != expected_sha:
                return None
        except (OSError, ValueError):
            pass
    return pid, created


def _restart_missing(data):
    restarted = False
    failures = []
    for target in data["gateways"]:
        if _home_identity(target):
            continue
        service = target.get("service")
        if not service and not target.get("argv"):
            continue
        try:
            _restart_from_beacon(dict(data, gateways=[], gateway_target=target, gateway_home=target["home"],
                                      gateway_argv=target.get("argv"), supervisor=None,
                                      windows_services=[service] if service else []))
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            if os.name != "nt":
                raise
            failures.append(str(exc))
            continue
        restarted = True
    if os.name == "nt" and (failures or not all(_running_worker(g) for g in data["gateways"])):
        raise RuntimeError("; ".join(failures) or "Gateway fleet incomplete")
    return restarted


def probe_gateway(root: Path, *, timeout: float = 90, stable_seconds: float = 20,
                  poll: float = POLL_SECONDS, home: Path | None = None,
                  python: Path | None = None, gateways=None) -> bool:
    """One bounded startup probe: imports and continuously live gateway."""
    deadline = time.monotonic() + timeout
    stable_since = None
    stable_identity = None
    expected_sha = _current_head(root) if home else None
    while True:
        if gateways:
            identity = tuple(_home_identity(g, expected_sha) for g in gateways)
            alive = all(identity) and (os.name != "nt" or all(i[1] is not None for i in identity))
        else:
            alive = _gateway_running()
        if not gateways and alive and home and expected_sha:
            try:
                status = json.loads((home / "gateway_state.json").read_text(encoding="utf-8"))
                if status.get("code_sha") and status["code_sha"] != expected_sha:
                    alive = False
            except (OSError, ValueError):
                pass  # Legacy gateways have no stamped status file.
        imports_ok = (_core_imports_healthy(root, python=python) if python is not None
                      else _core_imports_healthy(root)) if alive else False
        if alive and imports_ok:
            if not gateways:
                identity = _gateway_identity()
            if stable_since is None or (identity is not None and stable_identity != identity):
                stable_since = time.monotonic()
                stable_identity = identity
            if time.monotonic() - stable_since >= stable_seconds:
                return True
        else:
            stable_since = None
            stable_identity = None
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(max(poll, 0.01), max(0, deadline - time.monotonic())))


def _running_worker(target):
    identity = _home_identity(target)
    # An unreadable birth time blocks a duplicate launch but proves no restart.
    if not identity or (os.name == "nt" and identity[1] is None):
        return None
    try:
        state = json.loads((Path(target["home"]) / "gateway_state.json").read_text(encoding="utf-8"))
        if state.get("pid") == identity[0] and state.get("gateway_state") in ("running", "degraded"):
            return identity
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _start_windows_worker(home, argv, kwargs, *, target=None):
    # The venv launcher waits on the worker. Its PID is NOT gateway.pid.
    target = target or dict(home=home, pid=0)
    log = Path(home) / "logs/update-restart.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab", buffering=0) as errors:
        for attempt in range(3):
            child = None
            deadline = time.monotonic() + 90
            previous = None
            since = time.monotonic()
            while time.monotonic() < deadline:
                identity = _running_worker(target)
                if not identity and argv and child is None and not _home_identity(target):
                    try:
                        child = subprocess.Popen(argv, stderr=errors, stdout=subprocess.DEVNULL, **kwargs)
                    except OSError as exc:
                        errors.write(f"Launch failed: {exc}\n".encode())
                        time.sleep(1)
                        break
                    deadline = time.monotonic() + 90
                    continue
                if not identity and child is not None and child.poll() is not None:
                    errors.write(f"Attempt {attempt + 1}: launcher exited {child.poll()}\n".encode())
                    time.sleep(2)
                    break
                if identity != previous:
                    previous, since = identity, time.monotonic()
                if identity and time.monotonic() - since >= 10:
                    return
                time.sleep(1)
            else:
                # A live, slow launcher may still acquire this home. Never race it.
                errors.write(b"Timed out waiting for a stable gateway worker.\n")
                break
    raise RuntimeError(f"Gateway restart unconfirmed; see {log}")


def _windows_python(data):
    # The uv worker's executable can be the base Python. Never resolve the
    # launcher through a symlink, or trust a bare python.exe from a beacon.
    saved = Path(data.get("venv_python") or "")
    if (saved.is_absolute() and saved.parent.name.lower() == "scripts"
            and saved.name.lower() == "python.exe" and saved.is_file()
            and (saved.parent.parent / "pyvenv.cfg").is_file()):
        return saved
    if data.get("repo"):
        return Path(data["repo"]) / "venv/Scripts/python.exe"
    raise RuntimeError("No install venv in Windows restart beacon")


def _windows_spec(data, home, argv):
    python = _windows_python(data)
    repo = data.get("repo") or str(python.parent.parent.parent)
    return dict(argv=[str(python), *argv[1:]] if argv else [],
                cwd=str(home) if Path(home).is_dir() else repo,
                env=dict(CLOVER_HOME=str(home), VIRTUAL_ENV=str(python.parent.parent),
                         PYTHONPATH=repo, PYTHONIOENCODING="utf-8", CLOVER_GATEWAY_DETACHED="1"))


def _restart_from_beacon(data: dict[str, Any]) -> None:
    supervisor = data.get("supervisor")
    if supervisor in {"systemd", "launchd"}:
        root = Path(data["repo"])
        python = Path(data.get("venv_python") or
                      root / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
        if supervisor == "systemd":
            code = ("from clover_cli.update_cmd import _restart_systemd_gateway_units_best_effort as restart; "
                    "failed=[]; restart(failed); "
                    "assert not failed, f'Service restart failed: {failed}'")
        else:
            code = ("from clover_cli.update_cmd import _restart_macos_launchd_gateways as restart; "
                    "done=[]; failed=[]; restart(done, failed, 45.0); "
                    "assert not failed, f'Launchd restart failed: {failed}'")
        subprocess.run([str(python), "-c", code], cwd=root, check=True,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90, stdin=subprocess.DEVNULL)
        return
    services = data.get("windows_services") or []
    if services and os.name == "nt":
        root = Path(data["repo"])
        # Standalone copy (no clover_constants import): same derivation as
        # _restart_from_beacon above; this branch only runs on Windows.
        python = _windows_python(data)
        for name in services:
            subprocess.run(
                [str(python), "-c",
                 "import sys; from clover_cli.update_cmd import _restore_windows_gateway_service; "
                 "_restore_windows_gateway_service(sys.argv[1])", str(name)],
                cwd=root, check=True, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=70,
                stdin=subprocess.DEVNULL,
            )
        target = data.get("gateway_target")
        home = data.get("gateway_home") or beacon_path().parent
        return _start_windows_worker(home, None, {}, target=target)
    argv = data.get("gateway_argv") or []
    if not argv:
        raise RuntimeError("No saved gateway restart command")
    kwargs: dict[str, Any] = {
        "cwd": data.get("cwd") or None,
        "close_fds": True,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
                                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        kwargs["start_new_session"] = True
    kwargs["env"] = {**os.environ, AUTORELAUNCH_ENV: "1"}
    if data.get("gateway_home"):
        kwargs["env"]["CLOVER_HOME"] = data["gateway_home"]
    if os.name == "nt":
        home = data.get("gateway_home") or beacon_path().parent
        spec = _windows_spec(data, home, argv)
        argv = spec["argv"]
        kwargs["cwd"] = spec["cwd"]
        kwargs["env"].update(spec["env"])
        return _start_windows_worker(home, argv, kwargs, target=data.get("gateway_target"))
    subprocess.Popen(argv, **kwargs)


def _rollback_checkout(data: dict[str, Any], beacon: Path) -> None:
    """Reset only a validated saved commit, repair the existing venv, restore config."""
    root = Path(data["repo"])
    sha = data["pre_pull_sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Invalid saved pre-pull commit")
    if os.name == "nt":
        for service in data.get("windows_services") or []:
            subprocess.run(["sc", "stop", str(service)], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=10, stdin=subprocess.DEVNULL)
            deadline = time.monotonic() + 60
            while True:
                state = subprocess.run(["sc", "query", str(service)], capture_output=True,
                                       text=True, encoding="utf-8", errors="replace", timeout=10, stdin=subprocess.DEVNULL)
                if state.returncode == 0 and "STOPPED" in state.stdout:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"Windows gateway service did not stop: {service}")
                time.sleep(0.25)
    dirty = subprocess.run(["git", "--no-optional-locks", "status", "--porcelain"], cwd=root, check=True,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, stdin=subprocess.DEVNULL)
    parked = bool(dirty.stdout.strip())
    if parked:
        subprocess.run(["git", "stash", "push", "--include-untracked", "-m", "update-rollback-local-edits"],
                       cwd=root, check=True, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=60, stdin=subprocess.DEVNULL)
    subprocess.run(["git", "reset", "--hard", sha], cwd=root, check=True,
                   capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, stdin=subprocess.DEVNULL)
    if parked:
        reapplied = subprocess.run(["git", "stash", "apply", "stash@{0}"], cwd=root,
                                   capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=60, stdin=subprocess.DEVNULL)
        if reapplied.returncode == 0:
            subprocess.run(["git", "stash", "drop", "stash@{0}"], cwd=root, check=True,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, stdin=subprocess.DEVNULL)
        # Conflicts stay in the stash; never discard the user's edits.
    snapshot_id = data.get("pre_update_snapshot_id")
    home = beacon.parent
    if snapshot_id and Path(snapshot_id).name == snapshot_id:
        config = home / "state-snapshots" / snapshot_id / "config.yaml"
        if config.is_file():
            shutil.copy2(config, home / "config.yaml")
    python = Path(data.get("venv_python") or
                  root / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    if not python.is_file():
        venv_dir = python.parent.parent
        venv_arg = "venv" if venv_dir == root / "venv" else str(venv_dir)
        managed_uv = home / "bin" / ("uv.exe" if os.name == "nt" else "uv")
        uv = str(managed_uv) if managed_uv.is_file() else shutil.which("uv")
        if uv:
            create = [uv, "venv", venv_arg]
        else:
            bootstrap = next((exe for exe in (shutil.which("python3"), shutil.which("python"),
                                               str(sys.executable) if Path(sys.executable).is_file() else None)
                              if exe), None)
            if not bootstrap:
                raise RuntimeError("No Python interpreter available to recreate the managed venv")
            create = [bootstrap, "-m", "venv", venv_arg]
        subprocess.run(create, cwd=root, check=True, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=120, stdin=subprocess.DEVNULL)
    if not python.is_file():
        raise RuntimeError("Managed venv interpreter still missing after recreation")
    # Delegate to the same repair helper as `clover update` after the old
    # checkout is back in place. The watcher itself stays dependency-free.
    repair = ("from clover_cli.main import _install_python_dependencies_with_optional_fallback as install; "
              "import sys; install([sys.executable, '-m', 'pip'], group='all')")
    subprocess.run([str(python), "-c", repair], cwd=root, check=True,
                   capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300, stdin=subprocess.DEVNULL)


def publish_gateway_verdict(beacon: Path, outcome: str) -> None:
    """Use existing /update IPC so even restored OLD gateway code can reply."""
    home = beacon.parent
    if outcome == "healthy" or not any(
        (home / name).exists() for name in (".update_pending.json", ".update_pending.claimed.json")
    ):
        return
    message = (ROLLBACK_MESSAGE if outcome == "rolled-back" else
               "The update failed and automatic recovery couldn't confirm the gateway is healthy. Check the update log.")
    (home / ".update_output.txt").write_text(message, encoding="utf-8")
    # Code LAST: the original gateway treats its presence as completion.
    (home / ".update_exit_code").write_text("1", encoding="utf-8")


def verify_or_rollback(data: dict[str, Any], beacon: Path, *, timeout: float = 90,
                       stable_seconds: float = 20) -> str:
    root = Path(data["repo"])
    python = Path(data["venv_python"]) if data.get("venv_python") else None
    if probe_gateway(root, timeout=timeout, stable_seconds=stable_seconds,
                     home=beacon.parent, python=python, gateways=data.get("gateways")):
        return "healthy"
    if not _owns_beacon(beacon, data):
        return "update-finished"
    log_dir = beacon.parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = log_dir / "update-rollback.log"
    try:
        try:
            _rollback_checkout(data, beacon)
        except Exception:
            # The checkout may already be back at the saved commit even if
            # dependency repair failed. Try its gateway once; the second
            # health probe decides whether recovery actually succeeded.
            if _current_head(root) != data["pre_pull_sha"]:
                raise
            with log.open("a", encoding="utf-8") as handle:
                handle.write(traceback.format_exc())
        if data.get("gateways"):
            _restart_missing(data)
        else:
            _restart_from_beacon(data)
        restored = probe_gateway(root, timeout=timeout, stable_seconds=stable_seconds,
                                 home=beacon.parent, python=python, gateways=data.get("gateways"))
        outcome = "rolled-back" if restored else "rollback-unhealthy"
    except Exception as exc:
        logging.basicConfig(filename=str(log), level=logging.ERROR)
        logging.exception("Update rollback failed")
        with log.open("a", encoding="utf-8") as handle:
            handle.write(str(getattr(exc, "stdout", "") or "") + "\n")
            handle.write(str(getattr(exc, "stderr", "") or "") + "\n")
        outcome = "rollback-failed"
    if not _owns_beacon(beacon, data):
        return "update-finished"
    receipt = log_dir / "update_receipts" / "latest.json"
    try:
        record = json.loads(receipt.read_text(encoding="utf-8")) if receipt.is_file() else {}
        record.update(outcome=outcome, user_message=ROLLBACK_MESSAGE if outcome == "rolled-back" else
                      "The update failed and automatic recovery couldn't confirm the gateway is healthy. Check the update log.")
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text(json.dumps(record), encoding="utf-8")
    except OSError:
        logging.basicConfig(filename=str(log), level=logging.ERROR)
        logging.exception("Could not persist rollback result")
    print(ROLLBACK_MESSAGE if outcome == "rolled-back" else
          "The update failed and automatic recovery couldn't confirm the gateway is healthy. Check the update log.")
    publish_gateway_verdict(beacon, outcome)
    return outcome


def beacon_path(clover_home: Optional[Path] = None) -> Path:
    home = clover_home or Path(
        os.environ.get("CLOVER_HOME") or (Path.home() / ".clover")
    )
    return home / BEACON_NAME


def verification_expired(elapsed: float, limit: float) -> bool:
    # Allow serial recovery, but bound stale beacons after a kill or reboot.
    if os.name == "nt":
        limit = WATCHER_MAX_LIFETIME_SECONDS + 300
    return elapsed >= limit


def verification_pending(clover_home: Path) -> bool:
    """A finalized update receipt is provisional while restart probe runs."""
    try:
        data = json.loads(beacon_path(clover_home).read_text(encoding="utf-8"))
        return bool((data.get("pre_pull_sha") and data.get("repo"))
                    or (os.name == "nt" and (data.get("gateways") or data.get("gateway_argv"))))
    except (OSError, ValueError):
        return False


def write_beacon(argv: list[str], *, clover_home: Optional[Path] = None,
                 pre_pull_sha: str | None = None, repo: str | None = None,
                 pre_update_snapshot_id: str | None = None,
                 windows_services: list[str] | None = None,
                 gateways: list[dict] | None = None,
                 supervisor: str | None = None,
                 venv_python: str | None = None) -> Path:
    """Record how to restart the gateway, and that the updater is alive.

    ``argv`` is the command line of the gateway being stopped, captured before
    it is stopped. The watcher replays it verbatim.
    """
    path = beacon_path(clover_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Resume and rollback refresh the same beacon after the workers are gone.
    if gateways is None:
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(previous, dict) and _beacon_pid(previous) == os.getpid():
                gateways = previous.get("gateways")
                repo = repo or previous.get("repo")
        except (OSError, ValueError):
            pass
    payload = {
        "gateways": gateways or [],
        "updater_pid": os.getpid(),
        "updater_create_time": _process_create_time(os.getpid()),
        "refreshed_at": time.time(),
        "gateway_argv": list(argv),
        "cwd": os.getcwd(),
        "pre_pull_sha": pre_pull_sha,
        "repo": repo,
        "pre_update_snapshot_id": pre_update_snapshot_id,
        "windows_services": list(windows_services or []),
        "supervisor": supervisor,
        "venv_python": venv_python or (str(Path(sys.executable).absolute())
                                       if sys.prefix != sys.base_prefix else None),
    }
    if os.name == "nt":
        payload["repo"] = repo or str(Path(__file__).absolute().parents[1])
        payload["venv_python"] = str(_windows_python(payload))
        payload["gateway_home"] = str(path.parent)
        payload["gateways"] = [dict(g, **_windows_spec(payload, g["home"], g.get("argv")))
                               for g in payload["gateways"]]
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    tmp.replace(path)
    return path


def refresh_beacon(*, clover_home: Optional[Path] = None) -> None:
    """Tell the watcher the updater is still working. Never raises."""
    path = beacon_path(clover_home)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data["refreshed_at"] = time.time()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def mark_ready_for_probe(*, clover_home: Optional[Path] = None) -> bool:
    """CLI update is done; allow the independent watcher to probe before exit."""
    path = beacon_path(clover_home)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not (data.get("pre_pull_sha") and data.get("repo")):
            return False
        data["ready_for_probe"] = True
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)
        return True
    except (OSError, ValueError):
        return False


def wait_for_cli_verdict(*, clover_home: Optional[Path] = None,
                         timeout: float = 600) -> bool:
    """Print the final rollback result on the same CLI that ran update."""
    if not mark_ready_for_probe(clover_home=clover_home):
        return True  # No post-pull watcher was armed on this path.
    beacon = beacon_path(clover_home)
    deadline = time.monotonic() + timeout
    while beacon.exists() and time.monotonic() < deadline:
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    if beacon.exists():
        print("The update could not be verified. Check ~/.clover/logs/update-rollback.log.")
        return False
    try:
        receipt = beacon.parent / "logs" / "update_receipts" / "latest.json"
        record = json.loads(receipt.read_text(encoding="utf-8"))
        outcome = record.get("outcome")
        if outcome in {"rolled-back", "rollback-unhealthy", "rollback-failed"}:
            print(record.get("user_message") or "The update failed; check ~/.clover/logs/.")
            return False
    except (OSError, ValueError):
        print("The update outcome could not be verified. Check ~/.clover/logs/.")
        return False
    return True


def clear_beacon(*, clover_home: Optional[Path] = None) -> None:
    """The update finished. Stand the watcher down. Never raises."""
    try:
        path = beacon_path(clover_home)
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("gateways") or (data.get("pre_pull_sha") and data.get("repo")):
            # The separate watcher must survive normal updater exit as well:
            # the freshly restarted gateway can still crash after atexit.
            return
        owner = _beacon_pid(data)
        if owner and owner != os.getpid():
            # Handed off (Windows shim -> venv child): the child owns the
            # update now and clears the beacon when IT finishes.
            return
        path.unlink()
    except Exception:
        pass


def hand_off_beacon(child_pid: int, *, clover_home: Optional[Path] = None) -> bool:
    """Make ``child_pid`` the updater the watcher tracks. Never raises.

    The Windows shim hand-off finishes the update in a child process. The
    watcher must follow the child: tracking the exiting parent would make it
    act (probe, roll back, relaunch) while the child is still mid-install.
    """
    path = beacon_path(clover_home)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data["updater_pid"] = int(child_pid)
        created = _process_create_time(int(child_pid))
        data["updater_create_time"] = created
        # Windows' wall clock can lag GetProcessTimes within its clock tick.
        # We have already observed this exact child's birth; publishing a
        # refresh before that observation makes a valid owned handoff stale.
        # Keep the reader's birth/identity/source predicates unchanged.
        refreshed = time.time()
        data["refreshed_at"] = max(refreshed, created) if created is not None else refreshed
        data.pop("ready_for_probe", None)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)
        return True
    except Exception:
        return False


def relaunch_marker_path(clover_home: Optional[Path] = None) -> Path:
    return beacon_path(clover_home).parent / RELAUNCH_MARKER_NAME


def write_relaunch_marker(profiles: list[str] | None = None, *,
                          clover_home: Optional[Path] = None) -> None:
    """Claim the post-update relaunch for this process. Never raises."""
    try:
        created = None
        try:
            import psutil  # type: ignore
            created = float(psutil.Process(os.getpid()).create_time())
        except Exception:
            pass
        path = relaunch_marker_path(clover_home)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "pid": os.getpid(), "create_time": created, "at": time.time(),
            "profiles": list(profiles or []),
        }), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def recent_relaunch(*, clover_home: Optional[Path] = None,
                    grace: float = RELAUNCH_GRACE_SECONDS) -> Optional[dict[str, Any]]:
    """Return the relaunch marker while it still owns the relaunch, else None."""
    try:
        data = json.loads(relaunch_marker_path(clover_home).read_text(encoding="utf-8"))
        at = float(data.get("at") or 0.0)
    except Exception:
        return None
    age = time.time() - at
    if age < -5 or age > grace:  # a clock jump must not pin the claim forever
        return None
    return data


def is_fresh_post_update_gateway(pid: int, *, clover_home: Optional[Path] = None,
                                 grace: float = RELAUNCH_GRACE_SECONDS) -> bool:
    """True when ``pid`` is the gateway the updater's relaunch just started."""
    marker = recent_relaunch(clover_home=clover_home, grace=grace)
    if marker is None or pid <= 0:
        return False
    try:
        import psutil  # type: ignore
        created = float(psutil.Process(int(pid)).create_time())
    except Exception:
        return False
    # Slack for create_time rounding; a gateway older than the claim is the
    # pre-update process and stays fair game for a takeover.
    return created >= float(marker.get("at") or 0.0) - 2.0


def _relaunch_owned_elsewhere(beacon: Path) -> bool:
    """Another relauncher claimed this update's relaunch and may still be starting."""
    return recent_relaunch(clover_home=beacon.parent) is not None


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":  # pragma: no cover - exercised on Windows
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True, encoding="utf-8", timeout=10,
                stdin=subprocess.DEVNULL,
            ).stdout
            return str(pid) in out
        except Exception:
            return True  # unknown means "assume alive": never restart on a guess
    try:
        os.kill(pid, 0)  # windows-footgun: ok (POSIX only; nt returns above)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return True
    return True


def _gateway_running() -> bool:
    """Is a gateway process alive right now?

    Read from the process table rather than a status file: a status file is
    exactly the thing that goes stale when a process dies badly.
    """
    try:
        import psutil  # type: ignore
    except Exception:
        psutil = None  # type: ignore

    if psutil is not None:
        for proc in psutil.process_iter(["cmdline"]):
            try:
                cmd = " ".join(proc.info.get("cmdline") or [])
            except Exception:
                continue
            if "clover_cli.main" in cmd and " gateway" in f" {cmd}":
                return True
        return False

    # No psutil: fall back to the platform's own process listing.
    try:
        if os.name == "nt":  # pragma: no cover
            out = subprocess.run(
                ["wmic", "process", "get", "commandline"],
                capture_output=True, text=True, encoding="utf-8", timeout=20,
                stdin=subprocess.DEVNULL,
            ).stdout
        else:
            out = subprocess.run(
                ["ps", "-eo", "args"], capture_output=True, text=True, encoding="utf-8", timeout=20,
                stdin=subprocess.DEVNULL,
            ).stdout
    except Exception:
        return True  # cannot tell: assume healthy rather than start a second one
    for line in out.splitlines():
        if "clover_cli.main" in line and " gateway" in line:
            return True
    return False


def _owns_beacon(beacon, data):
    if os.name != "nt":
        return True
    try:
        current = json.loads(beacon.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(current, dict) and all(current.get(k) == data.get(k) for k in (
        "updater_pid", "updater_create_time", "refreshed_at"))


def _clear_owned(beacon, data):
    if _owns_beacon(beacon, data):
        beacon.unlink(missing_ok=True)


def _finish_restart(beacon, data, outcome):
    if not _owns_beacon(beacon, data):
        return "update-finished"
    home = beacon.parent
    if os.name == "nt" and any((home / name).exists() for name in (
            ".update_chat.json", ".update_pending.json", ".update_pending.claimed.json")):
        message = ("The update didn't finish. " + (
            "The gateway is running again. Send /update to try again." if outcome == "restarted" else
            "I couldn't confirm every gateway is running. Check logs/update-restart.log."))
        (home / ".update_output.txt").write_text(message, encoding="utf-8")
        (home / ".update_exit_code").write_text("1", encoding="utf-8")
    _clear_owned(beacon, data)
    return outcome


def _restart_failed(beacon, data):
    logs = beacon.parent / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    with (logs / "update-restart.log").open("a", encoding="utf-8") as handle:
        handle.write(traceback.format_exc())
    return _finish_restart(beacon, data, "restart-failed")


def _legacy_running(data):
    if os.name == "nt" and data.get("gateway_argv"):
        return bool(_running_worker(dict(home=data["gateway_home"], pid=0)))
    return _gateway_running()


def watch(beacon: Path, *, poll: float = POLL_SECONDS) -> str:
    """Watch one beacon. Returns what happened, for the log and the tests.

    Outcomes:
      "update-finished"  the updater cleared the beacon; nothing to do
      "gateway-healthy"  the updater died, but a gateway is running anyway
      "restarted"        the updater died and the watcher started the gateway
      "no-argv"          the updater died and left no restart command
      "expired"          nothing resolved within the lifetime ceiling
    """
    started = time.monotonic()
    stable_since = None
    previous = None
    data = None
    while True:
        if time.monotonic() - started > WATCHER_MAX_LIFETIME_SECONDS:
            if os.name == "nt" and data is not None:
                return _finish_restart(beacon, data, "expired")
            return "expired"

        try:
            data: dict[str, Any] = json.loads(beacon.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return "update-finished"
        except Exception:
            time.sleep(poll)
            continue

        if os.name == "nt":
            data.setdefault("gateway_home", str(beacon.parent))
            if data.get("repo"):
                data["venv_python"] = str(_windows_python(data))
        updater_pid = _beacon_pid(data)
        refreshed_at = float(data.get("refreshed_at") or 0.0)
        age = time.time() - refreshed_at

        updater_gone = not _pid_alive(updater_pid)
        identity = None if updater_gone else _updater_identity_alive(data)
        if identity is None:
            # Legacy beacon / no psutil: pid liveness, with staleness as the
            # guard against a recycled PID.
            beacon_stale = age > BEACON_STALE_SECONDS
        else:
            # The pid is live: its create_time says whether it is still OUR
            # updater (a recycled pid reads as gone).
            updater_gone = not identity
            beacon_stale = age > HUNG_UPDATER_SECONDS

        if updater_gone or data.get("ready_for_probe") or (beacon_stale and not data.get("pre_pull_sha")):
            targets = data.get("gateways")
            if targets and updater_gone:
                # A dying worker was still visible eight seconds after the kill.
                # Re-read the beacon every poll so cancellation and handoff win.
                identities = tuple(_home_identity(g) for g in targets)
                if previous != identities:
                    previous = identities
                    stable_since = time.monotonic()
                if time.monotonic() - stable_since < 10:
                    time.sleep(poll)
                    continue
                if not all(identities) or (os.name == "nt" and any(i[1] is None for i in identities)):
                    if _relaunch_owned_elsewhere(beacon):
                        time.sleep(poll)
                        continue
                    try:
                        restarted = _restart_missing(data)
                    except (OSError, RuntimeError, subprocess.SubprocessError):
                        if os.name != "nt":
                            raise
                        return _restart_failed(beacon, data)
                    if not _owns_beacon(beacon, data):
                        return "update-finished"
                    if not data.get("pre_pull_sha") or _current_head(Path(data["repo"])) == data["pre_pull_sha"]:
                        return _finish_restart(beacon, data, "restarted" if restarted else "no-argv")
                elif not data.get("pre_pull_sha"):
                    _clear_owned(beacon, data)
                    return "gateway-healthy"
            if data.get("pre_pull_sha") and data.get("repo"):
                try:
                    head = subprocess.run(
                        ["git", "rev-parse", "HEAD"], cwd=data["repo"],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                        stdin=subprocess.DEVNULL,
                    )
                    if head.returncode == 0 and head.stdout.strip() == data["pre_pull_sha"]:
                        if targets:
                            if not updater_gone:
                                time.sleep(poll)
                                continue
                            _clear_owned(beacon, data)
                            return "update-finished"
                        if not _legacy_running(data) and _relaunch_owned_elsewhere(beacon):
                            # The updater's own relaunch is still starting.
                            time.sleep(poll)
                            continue
                        if not _legacy_running(data) and (data.get("gateway_argv") or data.get("windows_services") or data.get("supervisor")):
                            try:
                                _restart_from_beacon(data)
                            except (OSError, RuntimeError, subprocess.SubprocessError):
                                if os.name != "nt":
                                    raise
                                return _restart_failed(beacon, data)
                            if os.name == "nt":
                                return _finish_restart(beacon, data, "restarted")
                        _clear_owned(beacon, data)
                        return "update-finished"
                    result = verify_or_rollback(data, beacon)
                    _clear_owned(beacon, data)
                    return result
                except Exception:
                    if not _owns_beacon(beacon, data):
                        return "update-finished"
                    logs = beacon.parent / "logs"
                    logs.mkdir(parents=True, exist_ok=True)
                    with (logs / "update-rollback.log").open("a", encoding="utf-8") as handle:
                        handle.write(traceback.format_exc())
                    receipt = logs / "update_receipts" / "latest.json"
                    receipt.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        record = json.loads(receipt.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        record = {}
                    record.update(outcome="rollback-failed", user_message=(
                        "The update failed and automatic recovery couldn't confirm the gateway is healthy. Check the update log."))
                    receipt.write_text(json.dumps(record), encoding="utf-8")
                    publish_gateway_verdict(beacon, "rollback-failed")
                    _clear_owned(beacon, data)
                    return "rollback-failed"
            # Give the updater's own atexit restart a moment to win the race.
            time.sleep(poll)
            if _legacy_running(data):
                if os.name == "nt":
                    _clear_owned(beacon, data)
                return "gateway-healthy"
            if _relaunch_owned_elsewhere(beacon):
                # One owner per relaunch: the updater already relaunched and
                # that gateway may still be importing. Wait it out; once the
                # claim expires with nothing up, fall through and restart.
                continue

            argv = list(data.get("gateway_argv") or [])
            if not argv:
                if os.name == "nt":
                    return _finish_restart(beacon, data, "no-argv")
                return "no-argv"

            try:
                _restart_from_beacon(data)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                if os.name != "nt":
                    raise
                return _restart_failed(beacon, data)
            return _finish_restart(beacon, data, "restarted")

        time.sleep(poll)


def main(argv: list[str]) -> int:  # pragma: no cover - process entry point
    if len(argv) < 2:
        return 2
    print(watch(Path(argv[1])))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv))

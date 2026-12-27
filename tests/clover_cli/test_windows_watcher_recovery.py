"""Exercise the standalone watcher with Windows launch semantics and fake time."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from clover_cli import update_restart_watcher as watcher


@pytest.fixture
def win(tmp_path, monkeypatch):
    repo = tmp_path / "checkout"
    python = repo / "venv/Scripts/python.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    (python.parent.parent / "pyvenv.cfg").touch()
    base = tmp_path / "uv/python.exe"
    base.parent.mkdir()
    base.touch()
    argv = [str(base), "-m", "clover_cli.main", "gateway", "run", "--replace"]
    clock = SimpleNamespace(now=0, launches=[], python=python, argv=argv, repo=repo,
                            home=tmp_path, beacon=tmp_path / watcher.BEACON_NAME)
    monkeypatch.setattr(watcher, "os", SimpleNamespace(**{**vars(os), "name": "nt"}))
    monkeypatch.setattr(watcher, "time", SimpleNamespace(
        monotonic=lambda: clock.now, time=lambda: clock.now,
        sleep=lambda seconds: setattr(clock, "now", clock.now + seconds)))
    monkeypatch.setattr(watcher, "_pid_alive", lambda pid: pid >= 100)
    monkeypatch.setattr(watcher, "_process_create_time", lambda pid: 42)
    monkeypatch.setattr(watcher, "_gateway_running", lambda: False)
    monkeypatch.setattr(watcher, "_relaunch_owned_elsewhere", lambda beacon: False)
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    clock.data = dict(repo=str(repo), gateway_argv=argv, venv_python=str(base), updater_pid=1)

    def launch(args, **kwargs):
        clock.launches.append((args, kwargs))
        running(Path(kwargs["env"]["CLOVER_HOME"]), 100 + len(clock.launches))
        return SimpleNamespace(poll=lambda: None)

    monkeypatch.setattr(watcher.subprocess, "Popen", launch)
    return clock


def running(home, pid):
    (home / "gateway.pid").write_text(str(pid))
    (home / "gateway_state.json").write_text(json.dumps(dict(pid=pid, gateway_state="running")))


def test_capture_rejects_base_python(win):
    target = dict(home=str(win.home), pid=2, argv=win.argv)
    path = watcher.write_beacon(win.argv, clover_home=win.home, gateways=[target],
                                repo=str(win.repo), venv_python=win.argv[0])
    saved = json.loads(path.read_text())
    assert saved["venv_python"] == str(win.python)
    assert saved["gateways"][0]["argv"] == [str(win.python), *win.argv[1:]]


@pytest.mark.parametrize("fleet", [True, False])
def test_restart_uses_install_and_correct_home(win, fleet):
    homes = [win.home]
    if fleet:
        named = win.home / "profiles/Nova"
        named.mkdir(parents=True)
        homes.append(named)
        win.data["gateways"] = [dict(home=str(h), pid=2, argv=win.argv) for h in homes]
    win.beacon.write_text(json.dumps(win.data))
    assert watcher.watch(win.beacon, poll=1) == "restarted"
    assert len(win.launches) == len(homes)
    for (args, kw), home in zip(win.launches, homes):
        assert args == [str(win.python), *win.argv[1:]]
        assert kw["cwd"] == kw["env"]["CLOVER_HOME"] == str(home)
        assert kw["env"]["VIRTUAL_ENV"] == str(win.python.parent.parent)
        assert kw["env"]["PYTHONPATH"].split(os.pathsep)[0] == str(win.repo)


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_posix_replays_original_command(win, monkeypatch, platform):
    monkeypatch.setattr(watcher.os, "name", "posix")
    monkeypatch.setattr(watcher.sys, "platform", platform)
    win.beacon.write_text(json.dumps(win.data))
    assert watcher.watch(win.beacon, poll=1) == "restarted"
    args, kw = win.launches[0]
    assert args == win.argv and kw["start_new_session"]
    assert "creationflags" not in kw and kw["cwd"] is None


@pytest.mark.parametrize("fleet", [True, False])
def test_exiting_child_retries_then_reports_failure(win, monkeypatch, fleet):
    def failed(args, **kw):
        win.launches.append(args)
        if "stderr" in kw:
            kw["stderr"].write(b"ModuleNotFoundError")
        return SimpleNamespace(poll=lambda: 1)

    monkeypatch.setattr(watcher.subprocess, "Popen", failed)
    if fleet:
        win.data["gateways"] = [dict(home=str(win.home), pid=2, argv=win.argv)]
    win.beacon.write_text(json.dumps(win.data))
    assert watcher.watch(win.beacon, poll=1) == "restart-failed"
    assert 1 < len(win.launches) <= 3
    assert "ModuleNotFoundError" in (win.home / "logs/update-restart.log").read_text()


@pytest.mark.parametrize("stuck", [True, False])
def test_waits_for_one_slow_child_and_stable_worker(win, monkeypatch, stuck):
    def launch(args, **kw):
        win.launches.append(args)
        return SimpleNamespace(poll=lambda: None)

    def advance(seconds):
        win.now += seconds
        if not stuck and win.now >= 30:
            running(win.home, 101 if win.now < 36 else 102)

    monkeypatch.setattr(watcher.subprocess, "Popen", launch)
    monkeypatch.setattr(watcher.time, "sleep", advance)
    win.beacon.write_text(json.dumps(win.data))
    outcome = watcher.watch(win.beacon, poll=1)
    assert outcome == ("restart-failed" if stuck else "restarted")
    assert len(win.launches) == 1 and 46 <= win.now < 150


@pytest.mark.parametrize("failed", [True, False])
def test_early_zero_cannot_hide_killed_update(win, monkeypatch, failed):
    from clover_cli import update_notice

    note = {"at": 1, "session_id": "chat"}
    (win.home / update_notice.NOTE_NAME).write_text(json.dumps(note))
    (win.home / ".update_exit_code").write_text("0")
    win.data["gateways"] = [dict(home=str(win.home), pid=2, argv=win.argv)]
    win.beacon.write_text(json.dumps(win.data))
    if failed:
        monkeypatch.setattr(watcher.subprocess, "Popen", lambda *a, **k: SimpleNamespace(poll=lambda: 1))
    assert watcher.verification_pending(win.home)
    watcher.watch(win.beacon, poll=1)
    assert not watcher.verification_pending(win.home)
    result = update_notice.result_text(win.home, note)
    assert "didn't finish" in result and "gateway" in result.lower()
    assert ("couldn't confirm" in result) == failed
    assert (win.home / ".update_exit_code").read_text() == "1"

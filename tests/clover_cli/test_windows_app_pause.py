"""Windows: the updater closes this install's own desktop app, and only that, then brings it back."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import clover_cli.main as cli_main
from clover_cli import update_preflight as pf
from clover_cli import windows_app_pause as wap
from clover_cli import working_charms as wc

ROOT = r"C:\Users\e\AppData\Local\Programs\Clover Desktop"
VENV = r"C:\Users\e\AppData\Local\clover\clover-c1\venv\Scripts"
PY, SHIM = VENV + r"\python.exe", VENV + r"\clover.exe"


def P(pid, ppid, exe, *argv, at=None):
    return wap.Proc(pid, ppid, float(pid if at is None else at), exe, (exe, *argv))


APP = [
    P(10, 1, ROOT + r"\Clover.exe"),
    P(20, 1, ROOT + r"\resources\clover-hostw.exe", "serve", "--port", "19222"),
    P(21, 20, ROOT + r"\resources\clover-host.exe", "serve", "--port", "19222"),
]
AGENT = [
    P(30, 21, r"C:\Windows\System32\cmd.exe", "/d", "/c", f'"{SHIM}" acp'),
    P(31, 30, SHIM, "acp"),
    P(32, 31, PY, SHIM, "acp"),
    P(33, 32, r"C:\node\node.exe", "server.js"),
]


def pids(procs):
    return sorted(p.pid for p in procs)


def test_the_app_and_its_agents_are_ours():
    app, agents = wap.split_own(APP + AGENT, ROOT, me=999)
    assert pids(app) == [10, 20, 21]
    assert pids(agents) == [30, 31, 32, 33]


@pytest.mark.parametrize("other", [
    pytest.param([P(50, 1, r"C:\Windows\explorer.exe"), P(51, 50, SHIM, "acp")], id="acp another program started"),
    pytest.param([P(50, 1, r"C:\Windows\cmd.exe"), P(51, 50, SHIM), P(52, 51, PY, SHIM)], id="terminal"),
    pytest.param([P(50, 21, r"C:\Windows\powershell.exe"), P(51, 50, SHIM)], id="terminal inside the app"),
    pytest.param([P(50, 1, PY, "-c", "import time")], id="unknown program from the venv"),
    pytest.param([P(50, 1, ROOT + r" Old\Clover.exe"), P(51, 50, SHIM, "acp")], id="another install"),
    pytest.param([P(51, 21, SHIM, "acp", at=5)], id="reused parent pid"),
])
def test_everything_else_is_left_alone(other):
    app, agents = wap.split_own(APP + AGENT + other, ROOT, me=999)
    assert not {p.pid for p in other} & {p.pid for p in [*app, *agents]}


def test_an_update_typed_in_a_chat_never_stops_itself():
    helper = P(40, 32, PY, "-c", "helper")
    updater = P(41, 40, PY, "-m", "clover_cli.main", "update", "--gateway")
    _, agents = wap.split_own([*APP, *AGENT, helper, updater], ROOT, me=41)
    assert pids(agents) == [30, 31, 32, 33]
    assert wap.started_inside([*APP, *AGENT, helper, updater], ROOT, 41) == "chat"


def test_a_terminal_inside_the_app_is_told_apart():
    shell, updater = P(40, 21, r"C:\Windows\powershell.exe"), P(41, 40, SHIM, "update")
    assert wap.started_inside([*APP, shell, updater], ROOT, 41) == "terminal"
    assert wap.started_inside([*APP, P(41, 1, SHIM, "update")], ROOT, 41) is None


@pytest.mark.parametrize("argv,ours", [
    ([SHIM, "acp"], True),
    ([PY, "-m", "clover_cli.main", "acp"], True),
    (["cmd.exe", "/c", f'""{SHIM}" acp"'], True),
    ([SHIM, "chat"], False),
    ([PY, "acp"], False),
    (["cmd.exe", "/c", "notclover acp"], False),
])
def test_agent_command_lines(argv, ours):
    assert wap.is_agent_argv(argv) is ours


def test_unclear_identity_owns_nothing():
    with patch.object(wap, "_is_windows", return_value=True), \
         patch.object(wap, "own_app_root", side_effect=RuntimeError("no receipt")):
        assert wap.own_agent_pids() == set()


@pytest.mark.parametrize("extra,codes", [
    ([], set()),
    ([(77, "clover.exe")], {"clover_exe_running", "venv_in_use"}),
])
def test_precheck_passes_own_agents_and_still_refuses_others(extra, codes):
    # Match the late imports in check_windows_locks after an update module purge.
    from clover_cli import main as cli_main, windows_app_pause as wap

    shims = [(31, "clover.exe"), *extra]
    holders = [(p, n, f"{n} x") for p, n in [(32, "python.exe"), *extra]]
    with patch.object(cli_main, "_is_windows", return_value=True), \
         patch.object(pf, "_LOCK_RECHECK_SECONDS", 0), \
         patch.object(pf, "_is_windows", return_value=True), \
         patch.object(wap, "own_agent_pids", return_value={30, 31, 32, 33}), \
         patch.object(wap, "in_app_terminal", return_value=False), \
         patch.object(cli_main, "_venv_scripts_dir", return_value="x"), \
         patch.object(cli_main, "_detect_concurrent_clover_instances", return_value=shims), \
         patch.object(cli_main, "_filter_non_gateway_concurrent_instances", side_effect=lambda m: m), \
         patch.object(cli_main, "_detect_venv_python_processes", return_value=holders), \
         patch.object(cli_main, "_ledger_reapable_backend_pids", return_value=[]), \
         patch.object(cli_main, "_orphaned_desktop_backend_pids", return_value=None), \
         patch.object(cli_main, "_ledger_manual_serve_holders", return_value=[]):
        assert {c.code for c in pf.check_windows_locks() if c.status == pf.BLOCK} == codes


@pytest.fixture
def paused(tmp_path):
    root = tmp_path / "Clover Desktop"
    root.mkdir()
    (root / "Clover.exe").write_text("app")
    return {"owner": 5, "owner_created": 111, "root": str(root), "backup": str(tmp_path / "backup"), "port": 1,
            "host": [str(root / "clover-hostw.exe"), "serve"], "app": str(root / "Clover.exe")}


def _bring_back(state, running):
    started = []

    def spawn(argv, **kw):
        started.append(argv[0])
        running.append(argv[0])

    with patch.object(wap, "_spawn", side_effect=spawn), patch.object(wap, "_host_up", return_value=True), \
         patch.object(wap, "_running_exes", side_effect=lambda: list(running)), patch.object(wap.time, "sleep"):
        return wap.bring_back(state), started


def test_only_what_is_missing_is_started(paused):
    assert _bring_back(paused, []) == (True, [paused["host"][0], paused["app"]])
    assert _bring_back(paused, [paused["host"][0], paused["app"]]) == (True, [])


def test_a_closed_window_stays_closed(paused):
    paused["app"] = None
    assert _bring_back(paused, []) == (True, [paused["host"][0]])


def test_a_crash_between_the_two_moves_gets_the_old_app_back(paused, tmp_path):
    root = tmp_path / "Clover Desktop"
    kept = tmp_path / "backup" / "20261226-1" / "previous" / "Clover Desktop"
    kept.parent.mkdir(parents=True)
    root.rename(kept)
    assert _bring_back(paused, [])[0]
    assert (root / "Clover.exe").read_text() == "app"


def test_the_keeper_acts_only_once_the_updater_is_gone(paused, tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps(paused))
    alive = iter([111, 111, None])
    calls = []
    with patch.object(wap, "_created", side_effect=lambda pid: next(alive)), patch.object(wap.time, "sleep"), \
         patch.object(wap, "bring_back", side_effect=lambda s: calls.append(s)):
        wap.keep(path)
    assert len(calls) == 1 and not path.exists()


def test_the_keeper_leaves_when_the_updater_brought_it_back(tmp_path):
    with patch.object(wap, "bring_back") as back:
        wap.keep(tmp_path / "gone.json")
    back.assert_not_called()


@pytest.mark.parametrize("owner,mine", [("pid", True), ("ppid", True), ("other", False)])
def test_a_hand_off_to_the_venv_launcher_reaches_the_real_updater(owner, mine):
    pid = {"pid": wap.os.getpid(), "ppid": wap.os.getppid(), "other": 1 << 30}[owner]
    assert wap._mine({"owner": pid}) is mine
    assert wap._mine(None) is False


@pytest.mark.parametrize("in_chat,outside_works,popens", [(True, True, 0), (True, False, 1), (False, True, 1)])
def test_an_update_from_the_apps_chat_starts_outside_the_app(tmp_path, in_chat, outside_works, popens):
    import importlib

    # As the code imports them: another test's module purge can leave the names above stale.
    chat_commands, now, compat = (importlib.import_module(f"clover_cli.{n}")
                                  for n in ("chat_commands", "windows_app_pause", "_subprocess_compat"))
    with patch.object(chat_commands.sys, "platform", "win32"), \
         patch.object(chat_commands, "_resolve_clover_cmd", return_value=["clover"]), \
         patch.object(now, "in_app_chat", return_value=in_chat), \
         patch.object(compat, "spawn_outside_job", return_value=outside_works) as outside, \
         patch.object(chat_commands.subprocess, "Popen") as popen:
        assert chat_commands.spawn_update(tmp_path) is None
    assert popen.call_count == popens
    assert outside.call_count == int(in_chat)


def test_an_updater_inside_the_app_closes_nothing(tmp_path):
    updater = P(41, 32, PY, "-m", "clover_cli.main", "update")
    with patch.object(wap, "_is_windows", return_value=True), patch.object(wap, "_context", return_value=None), \
         patch.object(wap, "_state_path", return_value=tmp_path / "s.json"), \
         patch.object(wap, "own_app_root", return_value=ROOT), patch.object(wap.os, "getpid", return_value=41), \
         patch.object(wap, "_snapshot", return_value=[*APP, *AGENT, updater]), \
         patch.object(wap, "_write_state") as write, patch.object(wap, "_kill") as kill:
        assert wap.stop_for_update() == wap.MSG_CANT_OUTLIVE
    write.assert_not_called()
    kill.assert_not_called()


@pytest.mark.parametrize("owner_lives,claimed", [(False, True), (True, False)])
def test_an_app_a_dead_updater_left_closed_is_still_owed(paused, tmp_path, owner_lives, claimed):
    path = tmp_path / "s.json"
    path.write_text(json.dumps(paused))
    with patch.object(wap, "_is_windows", return_value=True), \
         patch.object(wap, "_context", return_value=SimpleNamespace(host_port=1, env={})), \
         patch.object(wap, "own_app_root", return_value=wap.Path(paused["root"])), patch.object(wap, "_state_path", return_value=path), \
         patch.object(wap, "_snapshot", return_value=[]), patch.object(wap, "_owner_lives", return_value=owner_lives), \
         patch("clover_cli.desktop_swap.state_dir", return_value=tmp_path), \
         patch("clover_cli.desktop_swap.stop_processes_under", return_value=[]), \
         patch.object(wap, "_start_keeper") as keeper:
        assert wap.stop_for_update() is None
    now = json.loads(path.read_text())
    assert (now["owner"] == wap.os.getpid()) is claimed
    assert now["host"] == paused["host"] and now["app"]
    assert keeper.called is claimed


def test_the_app_does_not_inherit_one_charms_home(tmp_path):
    home = tmp_path / "clover"
    (home / "profiles" / "kiwi").mkdir(parents=True)
    (home / "config.yaml").write_text("")
    env = {"CLOVER_HOME": str(home / "profiles" / "kiwi"), "CLOVER_UPDATE_REEXEC": "1", "PATH": "p"}
    with patch("clover_cli.desktop_swap._shared_home", return_value=home):
        assert wap.app_env(SimpleNamespace(env=env)) == {"PATH": "p"}


# ── who is working ─────────────────────────────────────────────────────────


def _bot(id, name, **kw):
    return {"type": "bot", "bot": {"id": id, "name": name, "status": "idle", **kw}}


def test_working_charms_are_named_once():
    events = [
        _bot("a", "Kiwi", status="working"),
        _bot("b", "Nova", outside={"status": "needsInput"}),
        _bot("c", "Sage"),
        _bot("d", "Idle"),
        _bot("e", "Gone", status="working", deleted=True),
        _bot("g", "Team", kind="group", status="working"),
        {"type": "entry", "entry": {"id": 1, "botId": "c", "data": {"helperJob": {"state": "running"}}}},
        {"type": "entry", "entry": {"id": 2, "botId": "d", "data": {"helperJob": {"state": "running"}}}},
        {"type": "entry", "entry": {"id": 2, "botId": "d", "data": {"helperJob": {"state": "done"}}}},
        {"type": "entry", "entry": {"id": 3, "botId": "g",
                                    "data": {"author": "a", "helper": {"helpers": [{"state": "running"}]}}}},
    ]
    assert wc.names_from(events) == ["Kiwi", "Nova", "Sage"]


@pytest.mark.parametrize("answer,goes", [("y", True), ("", False), ("n", False)])
def test_the_terminal_asks_when_someone_works(answer, goes, capsys):
    tty = SimpleNamespace(isatty=lambda: True)
    with patch.object(wc, "working_charms", return_value=["Kiwi", "Nova"]), patch("builtins.input", return_value=answer), \
         patch.object(wc.sys, "stdin", tty), patch.object(wc.sys.stdout, "isatty", return_value=True, create=True):
        assert wc.confirm_update() is goes
    assert "Kiwi and Nova are working" in capsys.readouterr().out


def test_nobody_working_asks_nothing():
    with patch.object(wc, "working_charms", return_value=[]), patch("builtins.input", side_effect=AssertionError):
        assert wc.confirm_update() is True


@pytest.mark.parametrize("name", ["update_cmd.py", "update_restart_watcher.py", "update_restart_recovery.py"])
def test_the_updater_starts_no_python_without_a_console(name):
    """A venv python.exe started with DETACHED_PROCESS has no console, so the real
    interpreter it launches opens a visible one on the user's desktop."""
    from pathlib import Path

    source = (Path(wap.__file__).parent / name).read_text(encoding="utf-8")
    assert '"DETACHED_PROCESS"' not in source and "subprocess.DETACHED_PROCESS" not in source


@pytest.mark.parametrize("busy_looks,refused", [(1, False), (2, False), (99, True)])
def test_precheck_waits_for_a_short_helper_but_not_for_a_real_blocker(busy_looks, refused):
    looks = []

    def now(**_):
        looks.append(1)
        busy = len(looks) <= busy_looks
        return [pf.PreflightCheck("venv_in_use", pf.BLOCK, "x", "y") if busy else pf.PreflightCheck("windows_files_free", pf.OK, "x")]

    with patch.object(pf, "_windows_locks_now", side_effect=now), patch.object(pf, "_LOCK_RECHECK_SECONDS", 0):
        assert any(c.status == pf.BLOCK for c in pf.check_windows_locks()) is refused
    assert len(looks) == min(busy_looks + 1, 3)


@pytest.mark.parametrize("start", ["app", "host"])
@pytest.mark.parametrize("job_allows_breakaway", [True, False])
def test_the_swaps_own_starts_leave_the_updaters_job(tmp_path, start, job_allows_breakaway):
    """resume() keeps an app that already runs, so the swap's start must break away too."""
    from clover_cli import desktop_swap as ds

    root = tmp_path / "Clover Desktop"
    exe = root / "Clover.exe"
    ctx = ds.SwapContext.__new__(ds.SwapContext)
    ctx.platform_key, ctx.command_log, ctx.on_launch = "windows-x64", None, None
    ctx.registry_reader = lambda name: f'"{root / "clover-hostw.exe"}" serve'
    ctx.confirm_timeout, ctx.host_port = 0.0, 1
    seen = []

    def popen(argv, **kw):
        seen.append(kw["creationflags"])
        if kw["creationflags"] & wap._BREAKAWAY and not job_allows_breakaway:
            raise OSError("access denied")
        return MagicMock(**{"poll.return_value": None})

    # Only the modules under test see "Windows"; patching os.name globally breaks pathlib.
    with patch.object(wap, "os", SimpleNamespace(name="nt")), patch.object(ds.sys, "platform", "win32"), \
            patch.object(wap, "app_env", return_value={}), patch.object(ds, "_graphical_env", return_value={}), \
            patch.object(wap.subprocess, "Popen", popen):
        if start == "app":
            ds.launch_and_confirm(ctx, exe)
        else:
            assert ds.restart_registered_host(ctx, root) == "windows-run-key"
    base = 0x208 if start == "app" else 0x08000208
    assert seen == [base | wap._BREAKAWAY] + ([] if job_allows_breakaway else [base])

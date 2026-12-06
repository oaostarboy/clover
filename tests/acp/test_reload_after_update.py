"""acp exits cleanly (code 0) once the install on disk changes, never mid-turn."""

import asyncio
import logging

import acp
import pytest

from acp_adapter import entry


def _make_install(root, version):
    pkg = root / "clover_cli"
    pkg.mkdir(exist_ok=True)
    (pkg / "__init__.py").write_text(f'__version__ = "{version}"\n')


@pytest.fixture
def install(tmp_path, monkeypatch):
    _make_install(tmp_path, "2.1.15")
    monkeypatch.setattr(entry, "_setup_logging", lambda: None)
    monkeypatch.setattr(entry, "_load_env", lambda: None)
    monkeypatch.setenv("CLOVER_ACP_SKIP_CONFIGURED_MCP", "1")
    monkeypatch.setattr(entry, "_install_root", lambda: tmp_path)
    monkeypatch.setattr(entry, "RELOAD_CHECK_INTERVAL", 0.05)
    monkeypatch.setattr(entry, "RELOAD_EXIT_GRACE", 0.02)
    return tmp_path


def _run_main(monkeypatch, scenario):
    """Run entry.main with a fake server that stays up until cancelled."""
    result = {"exit": None, "stopped_by": None}

    async def fake_run_agent(agent, **kwargs):
        task = asyncio.ensure_future(scenario(agent))
        try:
            await asyncio.sleep(3)  # "server forever" (bounded for the test)
            result["stopped_by"] = "timeout"
        finally:
            task.cancel()

    monkeypatch.setattr(acp, "run_agent", fake_run_agent)
    try:
        entry.main([])
        result["exit"] = 0
    except SystemExit as exc:
        result["exit"] = exc.code
    return result


def test_exits_zero_when_version_changes_while_idle(install, monkeypatch):
    async def scenario(agent):
        await asyncio.sleep(0.1)
        _make_install(install, "2.1.17")

    res = _run_main(monkeypatch, scenario)
    assert res["exit"] in (0, None)
    assert res["stopped_by"] != "timeout"


def test_midturn_change_waits_for_turn_then_exits(install, monkeypatch):
    events = []

    async def scenario(agent):
        agent.turn_started()
        await asyncio.sleep(0.05)
        _make_install(install, "2.1.17")
        await asyncio.sleep(0.4)  # many intervals pass while the turn runs
        events.append("turn_done")
        agent.turn_finished()

    res = _run_main(monkeypatch, scenario)
    assert events == ["turn_done"], "process exited before the turn finished"
    assert res["stopped_by"] != "timeout"


def test_unchanged_version_keeps_running(install, monkeypatch):
    async def scenario(agent):
        await asyncio.sleep(0.3)

    res = _run_main(monkeypatch, scenario)
    assert res["stopped_by"] == "timeout"


def test_version_check_error_keeps_running(install, monkeypatch):
    def boom(root):
        raise OSError("disk went away")

    monkeypatch.setattr(entry, "install_fingerprint", boom, raising=False)
    from acp_adapter import reload_watch
    monkeypatch.setattr(reload_watch, "install_fingerprint", boom)

    async def scenario(agent):
        await asyncio.sleep(0.3)

    res = _run_main(monkeypatch, scenario)
    assert res["stopped_by"] == "timeout"


def test_fingerprint_changes_with_version(tmp_path):
    from acp_adapter.reload_watch import install_fingerprint

    _make_install(tmp_path, "2.1.15")
    a = install_fingerprint(tmp_path)
    _make_install(tmp_path, "2.1.17")
    assert install_fingerprint(tmp_path) != a

"""App chats (``clover acp``) get the gateway's useful / commands, through the
same shared code the gateway uses (clover_cli.chat_commands)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from acp_adapter.server import CloverACPAgent
from acp_adapter.session import SessionManager

ADDED = (
    "update", "repair", "pair", "connect", "status", "usage", "stop", "retry", "undo",
    "skills", "reload-skills", "personality", "reasoning", "proactive", "cron",
)


@pytest.fixture()
def manager():
    return SessionManager(agent_factory=lambda: MagicMock(name="MockAIAgent"))


@pytest.fixture()
def agent(manager):
    return CloverACPAgent(session_manager=manager)


def _state(manager):
    state = manager.create_session(cwd="/tmp")
    state.agent.model = "test-model"
    state.agent.provider = "openrouter"
    state.model = "test-model"
    return state


def test_added_commands_are_advertised_with_plain_descriptions(agent):
    names = {c.name: c.description for c in agent._available_commands()}
    for cmd in ADDED:
        assert cmd in names, cmd
        assert names[cmd]
    joined = " ".join(names.values()).lower()
    assert "t3" not in joined.split()
    # The host owns /fast and the app's New chat button; ACP must not claim them.
    assert "fast" not in names
    assert "new" not in names


def test_new_still_passes_through_to_the_model(agent, manager):
    assert agent._handle_slash_command("/new", _state(manager)) is None


@pytest.mark.parametrize("cmd", [c for c in ADDED if c not in ("update", "repair", "retry")])
def test_each_added_command_dispatches(agent, manager, cmd):
    state = _state(manager)
    with patch("clover_cli.phone_host.pair_reply", return_value="link"), \
         patch("agent.skill_commands.reload_skills", return_value={"added": [], "removed": [], "total": 3}), \
         patch("clover_cli.proactive.proactive_command", return_value="proactive text"), \
         patch("cron.jobs.list_jobs", return_value=[]):
        reply = agent._handle_slash_command(f"/{cmd}", state)
    assert isinstance(reply, str) and reply


def test_help_lists_added_commands(agent, manager):
    text = agent._handle_slash_command("/help", _state(manager))
    for cmd in ("update", "pair", "usage", "undo"):
        assert f"/{cmd}" in text


def test_pair_uses_phone_host_reply_without_owner_gate(agent, manager, tmp_path, monkeypatch):
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    seen = {}

    def fake_pair_reply(home, **kw):
        seen["home"] = home
        return "Open this on your iPhone: cloverapp://pair?code=ABC"

    with patch("clover_cli.phone_host.pair_reply", side_effect=fake_pair_reply):
        reply = agent._handle_slash_command("/pair", _state(manager))
    assert "cloverapp://pair?code=ABC" in reply
    assert str(seen["home"]) == str(tmp_path)


def test_stop_cancels_the_running_turn(agent, manager):
    state = _state(manager)
    import threading
    state.cancel_event = threading.Event()
    state.is_running = True
    with patch("acp_adapter.server.request_hard_interrupt") as hard:
        reply = agent._handle_slash_command("/stop", state)
    assert state.cancel_event.is_set()
    hard.assert_called_once()
    assert "stop" in reply.lower()


def test_undo_rewinds_history(agent, manager):
    state = _state(manager)
    state.history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "a2"},
    ]
    reply = agent._handle_slash_command("/undo", state)
    assert [m["content"] for m in state.history] == ["first", "a1"]
    assert "second" in reply


def test_update_check_uses_shared_preflight(agent, manager):
    state = _state(manager)
    report = SimpleNamespace(blocked=False)
    with patch("clover_cli.update_preflight.run_update_preflight", return_value=report) as run, \
         patch("clover_cli.update_preflight.format_chat_report", return_value="all good") as fmt:
        out = asyncio.run(_collect(agent, state, "/update check"))
    run.assert_called_once()
    fmt.assert_called_once_with(report)
    assert out == ["all good"]


def test_update_spawns_shared_updater_and_streams_output(agent, manager, tmp_path, monkeypatch):
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    state = _state(manager)
    spawned = {}

    def fake_spawn(home, action, **kw):
        spawned["home"], spawned["action"] = home, action
        (home / ".update_output.txt").write_text("Fetching...\nDone.\n", encoding="utf-8")
        (home / ".update_exit_code").write_text("0", encoding="utf-8")
        return None

    with patch("clover_cli.chat_commands.update_precheck", return_value=None), \
         patch("clover_cli.chat_commands.spawn_update", side_effect=fake_spawn):
        out = asyncio.run(_collect(agent, state, "/update", poll=0.01))
    assert spawned["action"] == "update"
    text = "".join(out)
    assert "Fetching..." in text and "Done." in text
    assert out[-1].startswith("Clover is up to date"), "the last thing said is how it ended"


def test_update_does_not_write_gateway_pending_marker(agent, manager, tmp_path, monkeypatch):
    """The gateway's pending marker names a messenger chat; ACP must not write one."""
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    from clover_cli import chat_commands

    with patch("clover_cli.chat_commands.subprocess.Popen") as popen, \
         patch("clover_cli.update_contract.escape_gateway_cgroup", side_effect=lambda a, e: (a, e)), \
         patch("clover_cli.chat_commands._resolve_clover_cmd", return_value=["/usr/bin/clover"]):
        err = chat_commands.spawn_update(tmp_path, "update")
    assert err is None
    argv = popen.call_args.args[0]
    assert ("update --gateway" in argv[-1]) or (argv[-2:] == ["update", "--gateway"])
    assert not (tmp_path / ".update_pending.json").exists()


async def _collect(agent, state, text, poll=0.01):
    out = []

    async def send(chunk):
        out.append(chunk)

    await agent._run_update_command(text, state, send, poll_interval=poll, timeout=5)
    return out

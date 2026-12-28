"""An /update from an app chat ends with one message in that chat, also when the update
restarted the ``clover acp`` process that was streaming the reply."""

import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from acp.schema import TextContentBlock

from acp_adapter.server import CloverACPAgent
from acp_adapter.session import SessionManager
from clover_cli import update_notice as un

RESUME = un.HOST_RESUME_MARK + " You've been resumed with your full conversation intact. Continue exactly where you left off.]"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    monkeypatch.setattr(un, "EXIT_CODE_GRACE", 0.05)
    monkeypatch.setattr(un, "START_GRACE", 0.1)
    installed = SimpleNamespace(version="2.3.1", code="2.3.1@old")
    monkeypatch.setattr(un, "_version", lambda: installed.version)
    monkeypatch.setattr(un, "_code", lambda: installed.code)
    follow = CloverACPAgent._follow_update

    async def quick(self, *args, **kw):
        await follow(self, *args, **{**kw, "poll_interval": 0.01, "timeout": 5})

    monkeypatch.setattr(CloverACPAgent, "_follow_update", quick)
    return SimpleNamespace(path=tmp_path, installed=installed)


class Chat:
    """One charm's chat, served by a fresh ``clover acp`` each time ``restart`` is called."""

    def __init__(self):
        self.manager = SessionManager(agent_factory=lambda: MagicMock(name="MockAIAgent"))
        self.said = []
        self.state = self.manager.create_session(cwd="/tmp")
        self.restart()

    def restart(self):
        self.agent = CloverACPAgent(session_manager=self.manager)
        self.agent._conn = MagicMock()

        async def session_update(session_id, update):
            self.said.append((session_id, update.content.text))

        self.agent._conn.session_update = session_update

    async def tell(self, text, session_id=None):
        """What the host sends. Returns True when the update result was the whole answer."""
        return await self.agent._tell_update_result(text, session_id or self.state.session_id)


@pytest.fixture()
def chat(home):
    return Chat()


def _finish(home, code, output="done\n", *, version=None, receipt=None):
    (home.path / ".update_output.txt").write_text(output, encoding="utf-8")
    if code is not None:
        (home.path / ".update_exit_code").write_text(str(code), encoding="utf-8")
    if version:
        home.installed.version, home.installed.code = version, version + "@new"
    if receipt:
        folder = home.path / "logs" / "update_receipts"
        folder.mkdir(parents=True, exist_ok=True)
        data = {"started_at": datetime.now(timezone.utc).isoformat(), **receipt}
        (folder / "latest.json").write_text(json.dumps(data), encoding="utf-8")


def _texts(chat):
    return [text for _, text in chat.said]


def test_the_resumed_chat_hears_the_new_version_once(home, chat):
    un.remember(home.path, chat.state.session_id)
    _finish(home, 0, version="2.3.2")
    chat.restart()
    assert asyncio.run(chat.tell(RESUME)) is True
    assert chat.said == [(chat.state.session_id, "Clover is updated to version 2.3.2.")]
    # A second look, by the same or yet another process, says nothing and lets the prompt go on.
    chat.restart()
    assert asyncio.run(chat.tell(RESUME)) is False
    assert len(chat.said) == 1


def test_the_hosts_prompt_goes_no_further_than_the_result(home, chat):
    un.remember(home.path, chat.state.session_id)
    _finish(home, 0, version="2.3.2")
    answer = asyncio.run(chat.agent.prompt([TextContentBlock(type="text", text=RESUME)], chat.state.session_id))
    assert answer.stop_reason == "end_turn"
    chat.state.agent.run_conversation.assert_not_called()
    assert _texts(chat) == ["Clover is updated to version 2.3.2."]


def test_a_failure_says_why(home, chat):
    un.remember(home.path, chat.state.session_id)
    _finish(home, 1, "→ Fetching updates...\n✗ Failed to fetch updates from origin.\n  no network\n  ✓ The Clover app is running again\n")
    asyncio.run(chat.tell(RESUME))
    assert _texts(chat) == ["Clover didn't update. It is still version 2.3.1.\nFailed to fetch updates from origin.\nno network"]


def test_a_killed_updater_is_reported_after_a_while(home, chat):
    un.remember(home.path, chat.state.session_id)
    _finish(home, None, "→ Closing the Clover app\n")
    asyncio.run(chat.tell(RESUME))
    assert _texts(chat) == ["Clover didn't update. It is still version 2.3.1.\nThe update stopped before it finished. Send /update to try again."]


def test_killed_after_the_new_code_was_there(home, chat):
    un.remember(home.path, chat.state.session_id)
    _finish(home, None, "→ Installing\n", version="2.3.2")
    asyncio.run(chat.tell(RESUME))
    assert _texts(chat)[0].startswith("Clover is now version 2.3.2, but the update didn't finish.")


def test_a_rollback_is_not_a_success(home, chat):
    un.remember(home.path, chat.state.session_id)
    _finish(home, 0, receipt={"outcome": "rolled-back", "user_message": "Put back."})
    asyncio.run(chat.tell(RESUME))
    assert _texts(chat) == ["Clover didn't update. It is still version 2.3.1.\nPut back."]


def test_nothing_new_to_install(home, chat):
    un.remember(home.path, chat.state.session_id)
    _finish(home, 0)
    asyncio.run(chat.tell(RESUME))
    assert _texts(chat) == ["Clover is up to date (version 2.3.1)."]


def test_it_waits_for_the_updater_even_when_the_exit_code_is_there(home, chat):
    """The updater writes 0 before it restarts the gateways, and 1 when that fails."""
    updater = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        (home.path / ".clover-update-in-progress").write_text(f"{updater.pid}\n{int(time.time()) + 1}\n")
        un.remember(home.path, chat.state.session_id)
        _finish(home, 0, version="2.3.2")

        async def scenario():
            telling = asyncio.create_task(chat.tell(RESUME))
            await asyncio.sleep(0.4)
            assert chat.said == []
            _finish(home, 1, "✗ A gateway did not come back.\n")
            updater.kill()
            updater.wait()
            await telling

        asyncio.run(scenario())
    finally:
        updater.kill()
        updater.wait()
    assert _texts(chat) == ["Clover is now version 2.3.2, but the update didn't finish.\nA gateway did not come back."]


def test_an_updater_slower_than_its_lock_still_counts_as_running(home):
    old = time.time() - 3600
    (home.path / ".clover-update-in-progress").write_text(f"{os.getpid()}\n{int(old)}\n")
    with patch("psutil.Process", return_value=SimpleNamespace(create_time=lambda: old - 1)):
        assert un.updater_alive(home.path)


def test_another_chat_and_a_terminal_update_stay_quiet(home, chat):
    other = chat.manager.create_session(cwd="/tmp")
    un.remember(home.path, chat.state.session_id)
    _finish(home, 0, version="2.3.2")
    assert asyncio.run(chat.tell(RESUME, other.session_id)) is False
    assert chat.said == []
    # `clover update` in a terminal: same files, no note.
    (home.path / un.NOTE_NAME).unlink()
    assert asyncio.run(chat.tell(RESUME)) is False
    assert chat.said == []


def test_without_a_resume_the_next_message_brings_it(home, chat):
    un.remember(home.path, chat.state.session_id)
    _finish(home, 0, version="2.3.2")
    time.sleep(0.15)
    assert asyncio.run(chat.tell("hello")) is False, "the message itself still gets its answer"
    assert asyncio.run(chat.tell("hello again")) is False
    assert _texts(chat) == ["Clover is updated to version 2.3.2.\n\n"]


def test_two_processes_tell_it_once(home, chat):
    un.remember(home.path, chat.state.session_id)
    note = un.owed(home.path, chat.state.session_id)
    assert [un.claim(home.path, note), un.claim(home.path, note)] == [True, False]


def test_a_chat_that_could_not_be_told_is_told_next_time(home, chat):
    un.remember(home.path, chat.state.session_id)
    _finish(home, 0, version="2.3.2")
    told = chat.agent._conn.session_update

    async def broken(*_):
        raise ConnectionError("gone")

    chat.agent._conn.session_update = broken
    with pytest.raises(ConnectionError):
        asyncio.run(chat.tell(RESUME))
    chat.agent._conn.session_update = told
    asyncio.run(chat.tell(RESUME))
    assert _texts(chat) == ["Clover is updated to version 2.3.2."]


def test_the_living_reply_ends_with_the_same_message_and_owes_nothing(home, chat):
    def fake_spawn(folder, action, **kw):
        _finish(home, 0, "Fetching...\n", version="2.3.2")

    async def scenario():
        out = []

        async def send(chunk):
            out.append(chunk)

        with patch("clover_cli.chat_commands.update_precheck", return_value=None), \
             patch("clover_cli.chat_commands.spawn_update", side_effect=fake_spawn):
            await chat.agent._run_update_command("/update", chat.state, send)
        return out

    out = asyncio.run(scenario())
    assert out[-1] == "Clover is updated to version 2.3.2."
    assert sum("version 2.3.2" in chunk for chunk in out) == 1
    assert un.owed(home.path, chat.state.session_id) is None


def test_an_update_that_never_started_owes_nothing(home, chat):
    async def scenario():
        out = []

        async def send(chunk):
            out.append(chunk)

        with patch("clover_cli.chat_commands.update_precheck", return_value=None), \
             patch("clover_cli.chat_commands.spawn_update", return_value="no clover command"):
            await chat.agent._run_update_command("/update", chat.state, send)
        return out

    assert asyncio.run(scenario()) == ["no clover command"]
    assert un.owed(home.path, chat.state.session_id) is None


@pytest.mark.parametrize("code", [1, 137])
def test_a_killed_updater_whose_starter_wrote_an_exit_code(home, chat, code):
    un.remember(home.path, chat.state.session_id)
    _finish(home, code, "☘ Updating Clover...\n◆ Pre-update snapshot: x\n→ Closing the Clover app\n")
    asyncio.run(chat.tell(RESUME))
    assert _texts(chat)[0].endswith("The update stopped before it finished. Send /update to try again.")


def test_a_second_update_leaves_the_first_ones_note_alone(home, chat):
    un.remember(home.path, chat.state.session_id)
    (home.path / ".clover-update-in-progress").write_text(f"{os.getpid()}\n{int(time.time())}\n")
    other, out = chat.manager.create_session(cwd="/tmp"), []

    async def send(chunk):
        out.append(chunk)

    with patch("clover_cli.chat_commands.update_precheck", return_value=None), \
         patch("clover_cli.chat_commands.spawn_update") as spawn:
        asyncio.run(chat.agent._run_update_command("/update", other, send))
    spawn.assert_not_called()
    assert out == ["Clover is already updating. The chat that started it gets the result."]
    assert un.owed(home.path, chat.state.session_id)


WEB_BUILD = (
    "✗ Build failed in 69ms\nerror during build:\nBuild failed with 1 error:\n"
    "    at error (file:///Users/me/engine/node_modules/rolldown/dist/error.mjs:164:24)\n"
    "npm error path /Users/me/engine/web\n  ⚠ Web UI build failed (clover web will not be available)\n"
)
GATEWAY_DOWN = (
    "✓ Update complete! (v2.3.2)\n  ⚠ Gateway restart failed: \n"
    "    The gateway may be DOWN on pre-update code. Recover manually: clover gateway restart\n"
    "⚠ Update incomplete — some units were not restarted:\n    - ai.clover.gateway\n"
)


@pytest.mark.parametrize("before", ["", WEB_BUILD])
def test_a_gateway_that_did_not_restart_is_the_reason(home, chat, before):
    """Its lines start with ⚠, and a harmless web build may have left the last ✗."""
    un.remember(home.path, chat.state.session_id)
    _finish(home, 1, before + GATEWAY_DOWN, version="2.3.2")
    asyncio.run(chat.tell(RESUME))
    assert _texts(chat) == ["Clover is now version 2.3.2, but the update didn't finish.\n" + un._GATEWAY_WHY]


def test_build_errors_and_paths_are_never_the_reason(home, chat):
    un.remember(home.path, chat.state.session_id)
    _finish(home, 1, "✗ Failed to fetch updates from origin.\n  see /Users/me/engine/log.txt\n" + WEB_BUILD)
    asyncio.run(chat.tell(RESUME))
    text = _texts(chat)[0]
    assert "Failed to fetch updates from origin." in text
    assert "/Users" not in text and "Build failed" not in text and "npm" not in text
    assert un._why("✓ Installed\n" + WEB_BUILD + "Installing pip\n") == ""
    assert un._why("✗ Cannot continue: C:\\Users\\me\\x.exe is locked\n") == "Cannot continue: a file is locked"

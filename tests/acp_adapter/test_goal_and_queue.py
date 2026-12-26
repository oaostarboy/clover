"""/goal and /queue in app chats, with the REAL goal manager and session store.

Only two things are fake: the agent's turn and the judge's model answer.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from types import SimpleNamespace

import pytest
import pytest_asyncio
from acp import AgentSideConnection, update_agent_message_text
from acp.schema import ClientCapabilities, TextContentBlock

from acp_adapter.server import CloverACPAgent
from acp_adapter.session import SessionManager
from clover_cli import goals
from clover_cli.goals import GOAL_CONTINUATION_PREFIX, GoalManager
from clover_state import SessionDB


class Agent:
    """Runs a turn without a model; ``during`` hooks into a turn by number."""

    model = "fake"
    provider = "fake"
    enabled_toolsets = ["clover-acp"]
    disabled_toolsets: list = []
    _cached_system_prompt = "sys"

    def __init__(self):
        self.runs = []
        self.during = {}
        self.extra = {}

    def interrupt(self, *_a, **_kw):
        pass

    def run_conversation(self, *, user_message, conversation_history, **_kw):
        self.runs.append(user_message)
        self.during.get(len(self.runs), lambda: None)()
        final = f"answer {len(self.runs)}"
        return {
            "final_response": final,
            "messages": [
                *(conversation_history or []),
                {"role": "user", "content": user_message},
                {"role": "assistant", "content": final},
            ],
            **self.extra,
        }


class Conn:
    def __init__(self):
        self.updates = []

    async def session_update(self, session_id=None, update=None, **_kw):
        self.updates.append(update)

    async def request_permission(self, *_a, **_kw):
        return SimpleNamespace(outcome="allow")

    def text(self):
        parts = [getattr(getattr(u, "content", None), "text", "") for u in self.updates]
        return "\n".join(p for p in parts if p)


class Judge:
    """Stands in for the judge's model call. ``during[n]`` runs inside check n."""

    def __init__(self):
        self.calls = []
        self.during = {}
        self.answers = {}
        self.errors = []

    def __call__(self, goal, response, *, subgoals=None, **_kw):
        self.calls.append(SimpleNamespace(goal=goal, response=response, subgoals=subgoals))
        n = len(self.calls)
        try:
            self.during.get(n, lambda: None)()
        except BaseException as exc:
            self.errors.append(exc)  # the engine logs and swallows it
            raise
        verdict = self.answers.get(n, "continue")
        return verdict, f"judge {n}", False, None, False


class Chat:
    def __init__(self, db, session_id=None):
        self.agent = Agent()
        self.manager = SessionManager(agent_factory=lambda **_kw: self.agent, db=db)
        self.server = CloverACPAgent(session_manager=self.manager)
        self.conn = Conn()
        self.server.on_connect(self.conn)
        self.id = session_id or self.manager.create_session(cwd="/tmp").session_id

    @property
    def state(self):
        return self.manager.get_session(self.id)

    @property
    def goal(self):
        return GoalManager(self.id)

    def slash(self, text):
        """A command sent while something else runs, as the event loop does it."""
        return self.server._execute_slash_command(text, self.state)

    async def send(self, text):
        return await asyncio.wait_for(
            self.server.prompt(
                prompt=[TextContentBlock(type="text", text=text)], session_id=self.id,
            ),
            timeout=30,
        )


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    goals._DB_CACHE.clear()
    store = SessionDB(tmp_path / "state.db")
    goals._DB_CACHE[str(tmp_path)] = store
    yield store
    goals._DB_CACHE.clear()
    store.close()


@pytest.fixture
def judge(monkeypatch):
    fake = Judge()
    monkeypatch.setattr(goals, "judge_goal", fake)
    yield fake
    assert fake.errors == []


@pytest.fixture
def chat(db, judge):
    return Chat(db)


def wait_until(done, seconds=10):
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def continuations(chat):
    return [r for r in chat.agent.runs if r.startswith(GOAL_CONTINUATION_PREFIX)]


# -- G1: the goal goes on by itself ------------------------------------------


@pytest.mark.asyncio
async def test_goal_continues_until_the_judge_says_done(chat, judge):
    judge.answers[3] = "done"
    await chat.send("/goal ship it")
    assert chat.agent.runs[0] == "ship it"
    assert len(chat.agent.runs) == 3
    assert len(continuations(chat)) == 2
    assert [c.response for c in judge.calls] == ["answer 1", "answer 2", "answer 3"]
    assert chat.goal.state.status == "done"
    assert chat.id not in chat.server._goal_sessions


@pytest.mark.asyncio
async def test_goal_stops_at_its_turn_limit(chat, monkeypatch):
    real = GoalManager.set
    monkeypatch.setattr(GoalManager, "set", lambda self, text: real(self, text, max_turns=5))
    await chat.send("/goal ship it")
    assert len(chat.agent.runs) == 5
    assert chat.goal.state.status == "paused"
    assert chat.goal.state.turns_used == 5


@pytest.mark.asyncio
async def test_failed_gate_output_reaches_the_next_turn(chat, judge):
    chat.agent.during[1] = lambda: chat.goal.add_gate("echo RED; exit 3", max_retries=1)
    await chat.send("/goal ship it")
    assert "quality gate failed" in chat.agent.runs[1]
    assert "RED" in chat.agent.runs[1]
    assert judge.calls == []
    assert chat.goal.state.status == "paused"


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["failed", "interrupted"])
async def test_a_turn_that_did_not_finish_is_not_checked(chat, judge, flag):
    chat.agent.extra = {flag: True}
    await chat.send("/goal ship it")
    assert judge.calls == []
    assert len(chat.agent.runs) == 1
    assert chat.goal.is_active()


# -- G3: commands sent while the check runs ----------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["continue", "done"])
async def test_pause_during_the_check_holds(chat, judge, verdict):
    judge.answers[1] = verdict
    judge.during[1] = lambda: chat.slash("/goal pause")
    await chat.send("/goal ship it")
    assert chat.goal.state.status == "paused"
    assert len(chat.agent.runs) == 1


@pytest.mark.asyncio
async def test_clear_during_the_check_holds(chat, judge):
    judge.during[1] = lambda: chat.slash("/goal clear")
    await chat.send("/goal ship it")
    assert not chat.goal.has_goal()
    assert len(chat.agent.runs) == 1


@pytest.mark.asyncio
async def test_subgoal_added_during_the_check_is_kept_and_used(chat, judge):
    judge.during[1] = lambda: chat.slash("/subgoal add tests")
    judge.answers.update({1: "done", 2: "done"})  # check 1 never saw the subgoal
    await chat.send("/goal ship it")
    assert chat.goal.state.subgoals == ["add tests"]
    assert "add tests" in chat.agent.runs[1]
    assert [c.subgoals for c in judge.calls] == [None, ["add tests"]]
    assert chat.goal.state.status == "done"


@pytest.mark.asyncio
async def test_new_goal_during_the_check_is_not_overwritten(chat, judge):
    judge.during[1] = lambda: chat.slash("/goal something else")
    judge.answers[1] = "done"
    await chat.send("/goal ship it")
    assert chat.goal.state.goal == "something else"
    assert chat.goal.is_active()
    assert len(chat.agent.runs) == 1


@pytest.mark.asyncio
async def test_pause_and_resume_during_the_check_starts_one_turn_only(chat, judge):
    loop = asyncio.get_running_loop()
    sent = []

    def pause_then_resume():
        chat.slash("/goal pause")
        sent.append(asyncio.run_coroutine_threadsafe(chat.send("/goal resume"), loop))
        wait_until(lambda: len(chat.agent.runs) >= 2)

    judge.during[1] = pause_then_resume
    judge.answers[2] = "done"
    await chat.send("/goal ship it")
    await asyncio.wrap_future(sent[0])
    assert len(chat.agent.runs) == 2
    assert chat.goal.state.status == "done"


@pytest.mark.asyncio
async def test_message_during_the_check_leaves_one_continuation(chat, judge, monkeypatch):
    """Check 1 ends after turn 2, but before check 2 has counted that turn."""
    loop = asyncio.get_running_loop()
    sent, checks, seen = [], [], {}
    evaluate = GoalManager.evaluate_after_turn

    def hold_second_check(self, *args, **kwargs):
        checks.append(1)
        if len(checks) == 2:
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline and len(chat.agent.runs) < 3:
                time.sleep(0.01)
            seen["runs"] = list(chat.agent.runs)
        return evaluate(self, *args, **kwargs)

    def user_writes():
        sent.append(asyncio.run_coroutine_threadsafe(chat.send("by the way"), loop))
        wait_until(lambda: len(checks) >= 2)

    monkeypatch.setattr(GoalManager, "evaluate_after_turn", hold_second_check)
    judge.during[1] = user_writes
    judge.answers[3] = "done"
    await chat.send("/goal ship it")
    await asyncio.wrap_future(sent[0])
    # Check 1 left the goal to the newer turn's own check.
    assert seen["runs"] == ["ship it", "by the way"]
    assert len(continuations(chat)) == 1
    assert chat.state.queued_prompts == []
    assert chat.goal.state.status == "done"


# -- G4: a saved goal after an engine restart --------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["load_session", "resume_session", "prompt"])
async def test_active_goal_survives_a_restart(db, judge, how):
    first = Chat(db)
    await first.send("hello")
    first.slash("/goal ship it")

    chat = Chat(db, session_id=first.id)
    if how != "prompt":
        await getattr(chat.server, how)(cwd="/tmp", session_id=chat.id)
    judge.answers[2] = "done"
    await chat.send("go on")
    assert len(judge.calls) == 2
    assert len(continuations(chat)) == 1
    assert chat.goal.state.status == "done"


@pytest.mark.asyncio
async def test_paused_goal_stays_paused_after_a_restart(db, judge):
    first = Chat(db)
    await first.send("hello")
    first.slash("/goal ship it")
    first.slash("/goal pause")

    chat = Chat(db, session_id=first.id)
    await chat.server.load_session(cwd="/tmp", session_id=chat.id)
    await chat.send("something else")
    assert judge.calls == []
    assert chat.goal.state.status == "paused"


# -- G5: resume starts work, Stop pauses -------------------------------------


@pytest.mark.asyncio
async def test_resume_starts_work_at_once(chat, judge):
    chat.slash("/goal ship it")
    chat.slash("/goal pause")
    judge.answers[1] = "done"
    await chat.send("/goal resume")
    assert len(continuations(chat)) == 1
    assert "ship it" in chat.agent.runs[0]
    assert chat.goal.state.status == "done"


@pytest.mark.asyncio
async def test_resume_during_a_turn_does_not_add_a_second_one(chat, judge):
    chat.slash("/goal ship it")
    chat.slash("/goal pause")
    outcomes = []
    chat.agent.during[1] = lambda: outcomes.append(chat.slash("/goal resume"))
    judge.answers[2] = "done"
    await chat.send("hello")
    assert outcomes[0].follow_up_prompt is None
    assert len(continuations(chat)) == 1


@pytest.mark.asyncio
async def test_stop_pauses_the_goal(chat, judge):
    loop = asyncio.get_running_loop()
    chat.agent.during[2] = lambda: asyncio.run_coroutine_threadsafe(
        chat.server.cancel(chat.id), loop,
    ).result(10)
    await chat.send("/goal ship it")
    assert len(chat.agent.runs) == 2
    assert chat.goal.state.status == "paused"

    # The next message is an ordinary one: no goal check, no old goal text.
    checks = len(judge.calls)
    await chat.send("hello")
    assert chat.agent.runs[2:] == ["hello"]
    assert len(judge.calls) == checks


@pytest.mark.asyncio
async def test_stop_during_the_check_pauses_the_goal(chat, judge):
    loop = asyncio.get_running_loop()
    judge.during[1] = lambda: asyncio.run_coroutine_threadsafe(
        chat.server.cancel(chat.id), loop,
    ).result(10)
    await chat.send("/goal ship it")
    assert len(chat.agent.runs) == 1
    assert chat.goal.state.status == "paused"


@pytest.mark.asyncio
async def test_stop_between_check_and_next_turn_holds(chat):
    """Stop arrives while the client is being told about the next goal turn."""
    send = chat.conn.session_update

    async def stop_on_continuation(session_id=None, update=None, **kw):
        await send(session_id, update, **kw)
        text = getattr(getattr(update, "content", None), "text", "") or ""
        if text.startswith(GOAL_CONTINUATION_PREFIX):
            await chat.server.cancel(chat.id)

    chat.conn.session_update = stop_on_continuation
    await chat.send("/goal ship it")
    assert len(chat.agent.runs) == 1
    assert chat.goal.state.status == "paused"


@pytest.mark.asyncio
async def test_typed_stop_pauses_the_goal_and_says_so(chat):
    chat.slash("/goal ship it")
    assert "Goal paused" in chat.slash("/stop").text
    assert chat.goal.state.status == "paused"
    assert "Goal" not in chat.slash("/stop").text


@pytest.mark.asyncio
async def test_pausing_a_goal_keeps_the_users_queued_prompts(chat):
    chat.slash("/goal ship it")
    state = chat.state
    state.queued_prompts[:] = ["mine", chat.goal.next_continuation_prompt()]
    chat.slash("/goal pause")
    assert state.queued_prompts == ["mine"]


# -- G16: nothing of a cleared goal is left ----------------------------------


@pytest.mark.asyncio
async def test_card_after_clear_has_no_goal(chat):
    chat.slash("/goal ship it")
    chat.slash("/subgoal add tests")
    chat.slash("/goal clear")
    for command in ("/goal status", "/goal pause", "/goal resume", "/goal"):
        out = chat.slash(command)
        assert "ship it" not in out.text
        assert out.follow_up_prompt is None
        assert out.card["summary"] == "No active goal"
        assert out.card["data"]["goal"] is None
        assert out.card["data"]["state"] == "none"
        assert out.card["data"]["subgoals"] == []
    assert chat.slash("/subgoal list").card["data"]["criteria"] == []


# -- G9: /queue --------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/queue", "/q"])
async def test_queue_on_an_idle_chat_starts_at_once(chat, command):
    await chat.send(f"{command} do this")
    assert chat.agent.runs == ["do this"]
    assert chat.state.queued_prompts == []
    assert "starts now" in chat.conn.text()
    assert "Queued" not in chat.conn.text()


@pytest.mark.asyncio
async def test_queue_during_a_turn_waits_for_it(chat):
    loop = asyncio.get_running_loop()
    chat.agent.during[1] = lambda: asyncio.run_coroutine_threadsafe(
        chat.send("/queue second"), loop,
    ).result(10)
    await chat.send("first")
    assert chat.agent.runs == ["first", "second"]
    assert "Queued for the next turn. (1 queued)" in chat.conn.text()


@pytest.mark.asyncio
async def test_queue_without_text_shows_usage(chat):
    await chat.send("/queue")
    assert chat.agent.runs == []
    assert "Usage: /queue" in chat.conn.text()


# -- The same words as in the terminal ---------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["stop", "done", "STOP", "Done", "  stop  ", "clear"])
async def test_stop_words_end_the_goal_and_start_nothing(chat, word):
    chat.slash("/goal ship it")
    state = chat.state
    state.queued_prompts[:] = ["mine", chat.goal.next_continuation_prompt()]
    out = chat.slash(f"/goal {word}")
    assert out.text == "Goal cleared."
    assert out.follow_up_prompt is None
    assert out.card["data"]["goal"] is None
    assert not chat.goal.has_goal()
    assert chat.id not in chat.server._goal_sessions
    assert state.queued_prompts == ["mine"]


@pytest.mark.asyncio
async def test_stop_word_sent_as_a_message_runs_no_turn(chat, judge):
    judge.answers[1] = "done"
    await chat.send("/goal ship it")
    await chat.send("/goal stop")
    assert chat.agent.runs == ["ship it"]


@pytest.mark.asyncio
async def test_stop_word_during_a_turn_ends_the_loop(chat, judge):
    chat.agent.during[1] = lambda: chat.slash("/goal stop")
    await chat.send("/goal ship it")
    assert chat.agent.runs == ["ship it"]
    assert judge.calls == []


@pytest.mark.asyncio
async def test_stop_word_also_drops_a_goal_that_waits_for_the_running_turn(chat, judge):
    loop = asyncio.get_running_loop()

    def set_then_stop():
        for text in ("/goal ship it", "/goal stop"):
            asyncio.run_coroutine_threadsafe(chat.send(text), loop).result(10)

    chat.agent.during[1] = set_then_stop
    await chat.send("hello")
    assert chat.agent.runs == ["hello"]


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["show", "SHOW"])
async def test_show_answers_like_status(chat, word):
    chat.slash("/goal ship it")
    state = chat.state
    state.queued_prompts[:] = [chat.goal.next_continuation_prompt()]
    out = chat.slash(f"/goal {word}")
    assert out.text == chat.slash("/goal status").text
    assert "ship it" in out.text
    assert out.follow_up_prompt is None
    assert len(state.queued_prompts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        "wait", "wait 123", "WAIT 123 the build", "unwait", "gate", "gate list",
        "gate add pytest -q", "gate rm 1", "gate clear", "draft", "Draft a new site", "draft\na site",
    ],
)
@pytest.mark.parametrize("with_goal", [True, False])
async def test_terminal_only_words_change_nothing(chat, args, with_goal):
    if with_goal:
        chat.slash("/goal ship it")
        chat.state.queued_prompts[:] = [chat.goal.next_continuation_prompt()]
    before = chat.goal.state.to_json() if with_goal else None
    out = chat.slash(f"/goal {args}")
    assert f"/goal {args.split()[0].lower()} is not available in the app" in out.text
    assert out.follow_up_prompt is None
    if with_goal:
        assert chat.goal.state.to_json() == before
        assert chat.id in chat.server._goal_sessions
        assert len(chat.state.queued_prompts) == 1
    else:
        assert not chat.goal.has_goal()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "stop the memory leak", "done means all tests pass", "show me the logs",
        "waiting list page", "unwait the queue", "gateway tests must pass",
        "drafting tool for letters",
    ],
)
async def test_sentences_that_start_like_a_command_are_goals(chat, text):
    out = chat.slash(f"/goal {text}")
    assert out.follow_up_prompt == text
    assert chat.goal.state.goal == text


# -- Stop in the first goal turn ---------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("cleared", [False, True])
async def test_stopped_first_goal_turn_does_not_come_back(chat, cleared):
    loop = asyncio.get_running_loop()

    def stop():
        if cleared:
            chat.slash("/goal clear")
        asyncio.run_coroutine_threadsafe(chat.server.cancel(chat.id), loop).result(10)

    chat.agent.during[1] = stop
    await chat.send("/goal ship it")
    await chat.send("hello")
    assert chat.agent.runs == ["ship it", "hello"]


@pytest.mark.asyncio
async def test_a_stopped_message_of_the_user_is_not_forgotten(chat):
    """Unlike a stopped goal turn. It is in the history, so it is not asked again."""
    loop = asyncio.get_running_loop()
    chat.slash("/goal ship it")
    chat.agent.during[1] = lambda: asyncio.run_coroutine_threadsafe(
        chat.server.cancel(chat.id), loop,
    ).result(10)
    await chat.send("look at a.txt")
    await chat.send("no, b.txt")
    assert chat.state.history[0]["content"] == "look at a.txt"
    assert "look at a.txt" not in chat.agent.runs[1]
    assert "stopped" in chat.agent.runs[1]
    assert chat.agent.runs[1].endswith("\n\nno, b.txt")


# -- The app hears how the goal ended ----------------------------------------


@pytest.mark.asyncio
async def test_app_is_told_once_that_the_goal_is_done(chat, judge):
    judge.answers[2] = "done"
    await chat.send("/goal ship it")
    assert chat.conn.text().count("Goal achieved: judge 2") == 1
    assert "Continuing toward goal (" not in chat.conn.text()


@pytest.mark.asyncio
async def test_app_is_told_that_the_turns_are_used_up(chat, monkeypatch):
    real = GoalManager.set
    monkeypatch.setattr(GoalManager, "set", lambda self, text: real(self, text, max_turns=2))
    await chat.send("/goal ship it")
    assert chat.conn.text().count("Goal paused — 2/2 turns used") == 1


@pytest.mark.asyncio
async def test_app_is_told_that_the_goal_is_parked(chat):
    chat.agent.during[1] = lambda: chat.goal.wait_for_seconds(600, reason="the build")
    await chat.send("/goal ship it")
    assert chat.conn.text().count("Goal on hold") == 1
    assert chat.goal.is_active()


@pytest.mark.asyncio
async def test_no_goal_ended_message_after_a_pause_during_the_check(chat, judge):
    judge.answers[1] = "done"
    judge.during[1] = lambda: chat.slash("/goal pause")
    await chat.send("/goal ship it")
    assert "Goal achieved" not in chat.conn.text()


# -- Shown as an entry of its own (G1) ---------------------------------------


class Host:
    """The Clover app's end of a REAL ACP connection.

    The app hides reply text (``agent_message_chunk``) once the charm answered
    with ``send_message`` or a reaction; ``command_card`` is an own entry.
    """

    def __init__(self):
        self.updates = []

    async def _serve(self, reader, writer):
        while line := await reader.readline():
            message = json.loads(line)
            if message.get("method") == "session/update":
                self.updates.append(message["params"])
        writer.close()

    async def connect(self, server, **capabilities):
        self._listener = await asyncio.start_server(self._serve, "127.0.0.1", 0, limit=2**20)
        port = self._listener.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        self._conn = AgentSideConnection(server, writer, reader)
        await server.initialize(
            protocol_version=1,
            client_capabilities=ClientCapabilities(field_meta={"clover": {"helperJobs": 1, **capabilities}}),
        )
        server._completion_watcher.cancel()

    async def settle(self):
        """Wait until everything the engine sent has arrived."""
        await self._conn.session_update("end", update_agent_message_text("end"))
        while not (self.updates and self.updates[-1]["sessionId"] == "end"):
            await asyncio.sleep(0.01)
        self.updates.pop()

    async def close(self):
        await self._conn.close()
        self._listener.close()

    def cards(self):
        return [u["update"] for u in self.updates if u["update"]["sessionUpdate"] == "command_card"]

    def reply_text(self):
        return "\n".join(
            u["update"]["content"].get("text", "")
            for u in self.updates if u["update"]["sessionUpdate"] == "agent_message_chunk"
        )


@pytest_asyncio.fixture
async def app(chat):
    host = Host()
    await host.connect(chat.server, commandCards=1)
    chat.host = host
    yield chat
    await host.close()


@pytest_asyncio.fixture
async def old_app(chat):
    """A host from before command cards: it drops them without a word."""
    host = Host()
    await host.connect(chat.server)
    chat.host = host
    yield chat
    await host.close()


async def notices(chat):
    await chat.host.settle()
    return [card["text"] for card in chat.host.cards()]


@pytest.mark.asyncio
async def test_done_is_an_own_card_and_not_reply_text(app, judge):
    judge.answers[2] = "done"
    await app.send("/goal ship it")
    assert await notices(app) == ["✓ Goal achieved: judge 2"]
    assert "Goal achieved" not in app.host.reply_text()
    assert app.host.updates[-1]["sessionId"] == app.id
    card = app.host.cards()[0]["commandCard"]
    assert card["command"] == "goal"
    assert card["data"]["goal"] == "ship it"
    assert card["data"]["state"] == "done"
    assert "actions" not in card


@pytest.mark.asyncio
async def test_out_of_turns_is_an_own_card(app, monkeypatch):
    real = GoalManager.set
    monkeypatch.setattr(GoalManager, "set", lambda self, text: real(self, text, max_turns=2))
    await app.send("/goal ship it")
    shown = await notices(app)
    assert len(shown) == 1
    assert "2/2 turns used" in shown[0]
    assert "2/2 turns used" not in app.host.reply_text()
    card = app.host.cards()[0]["commandCard"]
    assert card["data"]["state"] == "paused"
    assert [a["command"] for a in card["actions"]] == ["/goal resume", "/goal clear"]


@pytest.mark.asyncio
async def test_on_hold_is_an_own_card(app):
    app.agent.during[1] = lambda: app.goal.wait_for_seconds(600, reason="the build")
    await app.send("/goal ship it")
    shown = await notices(app)
    assert len(shown) == 1
    assert "the build" in shown[0]
    assert "the build" not in app.host.reply_text()


@pytest.mark.asyncio
async def test_no_card_while_the_goal_goes_on_or_after_a_pause(app, judge):
    judge.during[2] = lambda: app.slash("/goal pause")
    judge.answers[2] = "done"
    await app.send("/goal ship it")
    assert len(app.agent.runs) == 2
    assert await notices(app) == []


# -- On hold: nothing wakes the goal up in the app (G2) ----------------------


@pytest.mark.asyncio
async def test_on_hold_says_how_to_go_on(app):
    app.agent.during[1] = lambda: app.goal.wait_for_seconds(600, reason="the build")
    await app.send("/goal ship it")
    (text,) = await notices(app)
    assert "about 10 min" in text
    assert "does not start again by itself" in text
    assert "Write a message after that" in text
    assert "/goal resume" in text
    assert "parked" not in text


@pytest.mark.asyncio
async def test_on_hold_for_a_process_says_what_it_waits_for(app):
    app.agent.during[1] = lambda: app.goal.wait_on(os.getpid(), reason="the tests")
    await app.send("/goal ship it")
    (text,) = await notices(app)
    assert "until a background task ends" in text
    assert "the tests" in text
    assert str(os.getpid()) not in text


@pytest.mark.asyncio
async def test_on_hold_is_said_once_not_after_every_message(app):
    app.agent.during[1] = lambda: app.goal.wait_for_seconds(600, reason="the build")
    await app.send("/goal ship it")
    await app.send("how is it going?")
    await app.send("and now?")
    assert len(await notices(app)) == 1
    # A new wait is news again.
    app.goal.wait_for_seconds(1200, reason="the deploy")
    await app.send("hello")
    shown = await notices(app)
    assert len(shown) == 2
    assert "the deploy" in shown[1]


@pytest.mark.asyncio
async def test_both_ways_to_go_on_after_a_hold_work(app, judge):
    app.agent.during[1] = lambda: app.goal.wait_for_seconds(600, reason="the build")
    await app.send("/goal ship it")
    assert judge.calls == []
    judge.answers[1] = "done"
    await app.send("/goal resume")
    assert app.goal.state.status == "done"

    app.agent.during[3] = lambda: app.goal.wait_for_seconds(1, reason="a moment")
    await app.send("/goal ship more")
    await asyncio.sleep(1.1)
    judge.answers[2] = "done"
    await app.send("go on")
    assert app.goal.state.status == "done"
    assert (await notices(app))[-1] == "✓ Goal achieved: judge 2"


# -- A goal turn that failed -------------------------------------------------


def crash():
    raise RuntimeError("boom")


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["reported", "partial", "error", "raised", "executor", "check"])
async def test_a_failed_goal_turn_is_said(app, judge, monkeypatch, how):
    if how == "reported":
        app.agent.extra = {"failed": True}
    elif how in ("partial", "error"):
        app.agent.extra = {"failed": False, how: "broke off"}
    elif how == "raised":
        app.agent.during[1] = crash
    elif how == "executor":
        broken = SimpleNamespace(submit=lambda *_a, **_kw: crash())
        monkeypatch.setattr("acp_adapter.server._executor", broken)
    else:
        monkeypatch.setattr(GoalManager, "evaluate_after_turn", lambda *_a, **_kw: crash())
    await app.send("/goal ship it")
    (text,) = await notices(app)
    assert "Goal on hold" in text
    assert "failed" in text
    assert "Write a message or send /goal resume" in text
    assert app.host.cards()[0]["commandCard"]["title"] == "Goal on hold"
    assert len(app.agent.runs) == (0 if how == "executor" else 1)
    assert judge.calls == []
    assert app.goal.is_active()


@pytest.mark.asyncio
async def test_goal_goes_on_with_the_next_message_after_a_failed_turn(app, judge):
    app.agent.during[1] = crash
    judge.answers[2] = "done"
    await app.send("/goal ship it")
    await app.send("try again")
    assert len(app.agent.runs) == 3
    assert app.goal.state.status == "done"
    assert len(await notices(app)) == 2


@pytest.mark.asyncio
async def test_a_failed_turn_without_an_active_goal_says_nothing_about_goals(app):
    app.agent.extra = {"failed": True}
    await app.send("hello")
    app.slash("/goal ship it")
    app.slash("/goal pause")
    await app.send("hello")
    assert await notices(app) == []


@pytest.mark.asyncio
async def test_a_stopped_turn_that_also_failed_says_nothing_more(app):
    loop = asyncio.get_running_loop()
    app.agent.extra = {"failed": True}
    app.agent.during[1] = lambda: asyncio.run_coroutine_threadsafe(
        app.server.cancel(app.id), loop,
    ).result(10)
    await app.send("/goal ship it")
    assert await notices(app) == []
    assert app.goal.state.status == "paused"


# -- Stop between the goal card and the first turn (G3) ----------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/goal ship it", "/goal resume"])
async def test_stop_right_after_the_goal_card_holds(chat, judge, command):
    if command == "/goal resume":
        chat.slash("/goal ship it")
        chat.slash("/goal pause")
    send = chat.conn.session_update
    stopped = []

    async def stop_on_card(session_id=None, update=None, **kw):
        await send(session_id, update, **kw)
        meta = getattr(update, "field_meta", None) or {}
        if "commandCard" in meta.get("clover", {}) and not stopped:
            stopped.append(1)
            await chat.server.cancel(chat.id)

    chat.conn.session_update = stop_on_card
    await chat.send(command)
    assert stopped == [1]
    assert chat.agent.runs == []
    assert chat.goal.state.status == "paused"

    # The next message is an ordinary one, and /goal resume starts the work.
    await chat.send("hello")
    assert chat.agent.runs == ["hello"]
    judge.answers[1] = "done"
    await chat.send("/goal resume")
    assert len(chat.agent.runs) == 2
    assert chat.goal.state.status == "done"


# -- A host that does not know command cards ---------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["done", "out of turns", "on hold", "failed"])
async def test_an_old_host_gets_the_notice_as_reply_text(old_app, judge, monkeypatch, ending):
    app = old_app
    if ending == "done":
        judge.answers[1] = "done"
        said = "Goal achieved: judge 1"
    elif ending == "out of turns":
        real = GoalManager.set
        monkeypatch.setattr(GoalManager, "set", lambda self, text: real(self, text, max_turns=1))
        said = "1/1 turns used"
    elif ending == "on hold":
        app.agent.during[1] = lambda: app.goal.wait_for_seconds(600, reason="the build")
        said = "Goal on hold for about 10 min"
    else:
        app.agent.during[1] = crash
        said = "Goal on hold: the last turn failed."
    await app.send("/goal ship it")
    assert await notices(app) == []
    assert app.host.reply_text().count(said) == 1


@pytest.mark.parametrize(
    "clover, known",
    [
        ({"commandCards": 1}, True),
        ({"helperJobs": 1}, False),
        ({"helperJobs": 1, "commandCards": 0}, False),
        ({"command_cards": 1}, False),
        (None, False),
    ],
)
def test_only_the_command_cards_flag_counts(clover, known):
    from acp_adapter.completions import knows_command_cards

    assert knows_command_cards(ClientCapabilities(field_meta={"clover": clover})) is known
    assert knows_command_cards({"_meta": {"clover": clover}}) is known
    assert knows_command_cards(None) is False

"""Stop, and turns that break off: the next message must still be answered.

The agent, goal manager and session store are REAL. Only the model is fake: a
local HTTP server that speaks the chat completions protocol.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from acp.schema import TextContentBlock

from acp_adapter.server import CloverACPAgent
from acp_adapter.session import SessionManager
from agent.transports.codex_app_server_session import CodexAppServerSession
from clover_cli import goals
from clover_cli.goals import GoalManager
from clover_state import SessionDB
from run_agent import AIAgent
from tools import interrupt as tool_interrupt


class Model:
    """``asked`` has the user message of every turn that reached the model."""

    def __init__(self):
        self.asked = []
        self.conversation = []  # all messages of the latest request
        self.during = lambda: None
        self.command = None  # the next answer runs this in the terminal tool
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_GET(self):
                self.send_error(404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if "messages" not in body:
                    return self.send_error(404)
                model.asked.append(body["messages"][-1]["content"])
                model.conversation = body["messages"]
                model.during()
                text = f"answer {len(model.asked)}"
                message, finish = {"role": "assistant", "content": text}, "stop"
                if model.command:
                    call = {"name": "terminal", "arguments": json.dumps({"command": model.command})}
                    model.command = None
                    message["content"], finish = None, "tool_calls"
                    message["tool_calls"] = [{"index": 0, "id": "call_1", "type": "function", "function": call}]
                base = {"id": "x", "created": 1, "model": "fake"}
                usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
                if body.get("stream"):
                    chunk = {**base, "object": "chat.completion.chunk", "usage": usage, "choices": [
                        {"index": 0, "delta": message, "finish_reason": finish},
                    ]}
                    kind, out = "text/event-stream", f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"
                else:
                    reply = {**base, "object": "chat.completion", "usage": usage, "choices": [
                        {"index": 0, "message": message, "finish_reason": finish},
                    ]}
                    kind, out = "application/json", json.dumps(reply)
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", kind)
                    self.send_header("Content-Length", str(len(out.encode())))
                    self.end_headers()
                    self.wfile.write(out.encode())
                except OSError:
                    pass  # the engine hung up: a stopped turn

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.http.server_port}/v1"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


class Sessions(SessionManager):
    def __init__(self, db, url):
        super().__init__(db=db)
        self.url = url
        self.toolsets = []

    def _make_agent(self, *, session_id, cwd, **_kw):
        agent = AIAgent(
            api_key="test-key",
            base_url=self.url,
            provider="custom",
            model="fake",
            platform="acp",
            enabled_toolsets=self.toolsets,
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            session_id=session_id,
            session_db=self._get_db(),
        )
        agent.compression_enabled = False
        return agent


class Conn:
    """The app. ``on_update`` runs while an update is being sent."""

    def __init__(self):
        self.shown = []
        self.on_update = None

    async def session_update(self, session_id=None, update=None, **_kw):
        text = getattr(getattr(update, "content", None), "text", "") or ""
        self.shown.append(text)
        if self.on_update:
            await self.on_update(update, text)

    async def request_permission(self, *_a, **_kw):
        return SimpleNamespace(outcome="allow")


class Chat:
    def __init__(self, db, model):
        self.model = model
        self.manager = Sessions(db, model.url)
        self.server = CloverACPAgent(session_manager=self.manager)
        self.conn = Conn()
        self.server.on_connect(self.conn)
        self.state = self.manager.create_session(cwd="/tmp")
        self.id = self.state.session_id

    async def send(self, text):
        return await asyncio.wait_for(
            self.server.prompt(prompt=[TextContentBlock(type="text", text=text)], session_id=self.id),
            timeout=60,
        )

    def stop_from_thread(self, loop):
        asyncio.run_coroutine_threadsafe(self.server.cancel(self.id), loop).result(10)

    def stop_once(self, when):
        """Press Stop while the first update that matches is being sent."""
        self.stops = 0

        async def on_update(update, text):
            if not self.stops and when(update, text):
                self.stops += 1
                await self.server.cancel(self.id)

        self.conn.on_update = on_update

    def next_turn_returns(self, **result):
        """The next turn does not reach the model; the one after it is real again."""
        agent = self.state.agent

        def once(**_kwargs):
            del agent.run_conversation
            return {"messages": [], **result}

        agent.run_conversation = once

    async def stop_during_a_command(self, folder, text):
        self.manager.toolsets = ["terminal"]
        self.state = self.manager.create_session(cwd=str(folder))
        self.id = self.state.session_id
        started = folder / "started"
        self.model.command = f"touch '{started}'; sleep 45"
        turn = asyncio.create_task(self.send(text))
        deadline = time.monotonic() + 30
        while not started.exists():
            assert not turn.done() and time.monotonic() < deadline, self.conn.shown
            await asyncio.sleep(0.05)
        await self.server.cancel(self.id)
        return await turn

    async def stop_while_the_model_thinks(self, text):
        loop = asyncio.get_running_loop()
        release = threading.Event()

        def stop_then_hang():
            self.stop_from_thread(loop)
            release.wait(30)

        self.model.during = stop_then_hang
        try:
            return await self.send(text)
        finally:
            release.set()
            self.model.during = lambda: None

    async def hello_is_answered(self, *, with_stopped=None):
        """``with_stopped``: this stopped message comes along, as cancelled."""
        before = len(self.model.asked)
        response = await self.send("hello")
        (asked,) = self.model.asked[before:]
        if with_stopped is None:
            assert asked == "hello"
        else:
            assert_cancelled_then(asked, "hello")
            assert self.times_told(with_stopped) == 1
        # Text after a tool call starts with a paragraph break.
        assert f"answer {before + 1}" in [text.strip() for text in self.conn.shown]
        assert response.stop_reason == "end_turn"


    def times_told(self, text):
        """How often the model sees *text* from the user, history included."""
        said = [m["content"] for m in self.model.conversation if m["role"] == "user"]
        return sum(str(content).count(text) for content in said)


def assert_cancelled_then(asked, new):
    """The stopped request is marked as cancelled; *new* is the one to answer."""
    note, _, message = asked.rpartition("\n\n")
    assert message == new
    note = note.lower()
    assert "stopped" in note and "cancelled" in note
    assert "do not" in note and "unless" in note
    assert "commands" in note and "subagents" in note
    assert note.splitlines()[-1].endswith("answer the new message below.]")
    assert "correction/guidance" not in note


def is_card(update, _text):
    return "commandCard" in (getattr(update, "field_meta", None) or {}).get("clover", {})


@pytest.fixture
def chat(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("auxiliary:\n  title_generation:\n    enabled: false\n")
    goals._DB_CACHE.clear()
    store = SessionDB(tmp_path / "state.db")
    goals._DB_CACHE[str(tmp_path)] = store
    monkeypatch.setattr(goals, "judge_goal", lambda *_a, **_kw: ("continue", "more", False, None, False))
    model = Model()
    yield Chat(store, model)
    model.http.shutdown()
    model.http.server_close()
    goals._DB_CACHE.clear()
    store.close()


@pytest.mark.asyncio
async def test_the_real_agent_answers(chat):
    await chat.hello_is_answered()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    "/goal ship it", "/plan a shed", "/moa which one?", "/council which one?",
    "/learn this", "/init", "/queue do this",
])
async def test_stop_after_the_card_starts_nothing_and_loses_nothing(chat, command):
    chat.stop_once(lambda update, text: bool(text))
    await chat.send(command)
    assert chat.stops == 1
    assert chat.model.asked == []
    await chat.hello_is_answered()


@pytest.mark.asyncio
async def test_stop_after_the_blueprint_card(chat, monkeypatch):
    result = SimpleNamespace(text="Setting it up.", agent_seed="set up the blueprint")
    monkeypatch.setattr("clover_cli.blueprint_cmd.handle_blueprint_command", lambda *_a, **_kw: result)
    chat.stop_once(is_card)
    await chat.send("/blueprint morning-brief")
    assert chat.stops == 1
    assert chat.model.asked == []
    await chat.hello_is_answered()


@pytest.mark.asyncio
async def test_typed_stop_after_the_card_starts_nothing(chat):
    async def on_update(update, _text):
        if is_card(update, _text):
            chat.conn.on_update = None
            await chat.send("/stop")

    chat.conn.on_update = on_update
    await chat.send("/plan a shed")
    assert chat.model.asked == []
    await chat.hello_is_answered()


@pytest.mark.asyncio
async def test_an_old_stop_does_not_block_a_new_command(chat):
    await chat.server.cancel(chat.id)
    await chat.send("/plan a shed")
    assert len(chat.model.asked) == 1


@pytest.mark.asyncio
async def test_stop_during_the_goal_check(chat, monkeypatch):
    loop = asyncio.get_running_loop()

    def stop_in_check(*_a, **_kw):
        chat.stop_from_thread(loop)
        return "continue", "more", False, None, False

    monkeypatch.setattr(goals, "judge_goal", stop_in_check)
    await chat.send("/goal ship it")
    assert chat.model.asked == ["ship it"]
    assert GoalManager(chat.id).state.status == "paused"
    await chat.hello_is_answered()


@pytest.mark.asyncio
async def test_stop_while_a_queued_message_is_announced(chat):
    loop = asyncio.get_running_loop()

    def queue_one():
        chat.model.during = lambda: None
        asyncio.run_coroutine_threadsafe(chat.send("/queue second"), loop).result(10)

    chat.model.during = queue_one
    chat.stop_once(lambda _update, text: text == "second")
    await chat.send("first")
    assert chat.stops == 1
    assert chat.model.asked == ["first"]
    await chat.hello_is_answered(with_stopped="second")


@pytest.mark.asyncio
async def test_stop_while_the_retry_is_announced(chat):
    await chat.send("first")
    chat.stop_once(lambda _update, text: text == "first")
    await chat.send("/retry")
    assert chat.stops == 1
    assert chat.model.asked == ["first"]
    await chat.hello_is_answered(with_stopped="first")


@pytest.mark.asyncio
async def test_stop_in_a_running_turn_stops_it(chat):
    loop = asyncio.get_running_loop()
    release = threading.Event()

    def stop_then_hang():
        chat.stop_from_thread(loop)
        release.wait(30)

    chat.model.during = stop_then_hang
    started = time.monotonic()
    response = await chat.send("work")
    took = time.monotonic() - started
    release.set()
    assert response.stop_reason == "cancelled"
    assert took < 15
    assert "answer 1" not in chat.conn.shown

    chat.model.during = lambda: None
    await chat.send("go on")
    assert chat.model.asked[-1].endswith("go on")
    assert "answer 2" in chat.conn.shown


@pytest.mark.asyncio
async def test_stop_just_as_a_turn_starts_is_not_lost(chat):
    """The turn is marked as running, but the agent has not begun yet."""
    loop = asyncio.get_running_loop()
    agent = chat.state.agent
    real = agent.run_conversation

    def stop_first(**kwargs):
        del agent.run_conversation
        chat.stop_from_thread(loop)
        return real(**kwargs)

    agent.run_conversation = stop_first
    response = await chat.send("work")
    assert response.stop_reason == "cancelled"
    assert chat.model.asked == []


@pytest.mark.asyncio
async def test_stop_after_the_agent_ended_but_before_the_turn_is_idle(chat):
    chat.stop_once(lambda _update, text: text == "answer 1")
    real = chat.state.agent.run_conversation

    def not_streamed(**kwargs):
        chat.state.agent.stream_delta_callback = None
        return real(**kwargs)

    chat.state.agent.run_conversation = not_streamed
    await chat.send("first")
    assert chat.stops == 1
    await chat.send("hello")
    assert len(chat.model.asked) == 2
    assert "answer 2" in chat.conn.shown


@pytest.mark.asyncio
@pytest.mark.parametrize("other_stopped", [False, True])
async def test_idle_stop_leaves_the_other_chats_on_that_thread_alone(chat, other_stopped):
    """Worker threads are shared: the last turn's thread may now serve another chat."""
    thread = []
    real = chat.state.agent.run_conversation

    def note_thread(**kwargs):
        thread.append(threading.get_ident())
        return real(**kwargs)

    chat.state.agent.run_conversation = note_thread
    await chat.send("first")
    tool_interrupt.set_interrupt(other_stopped, thread[0])
    try:
        await chat.server.cancel(chat.id)
        assert (thread[0] in tool_interrupt._interrupted_threads) is other_stopped
    finally:
        tool_interrupt.set_interrupt(False, thread[0])


@pytest.mark.asyncio
async def test_idle_stop_leaves_no_stop_signal_in_codex(chat):
    codex = CodexAppServerSession(cwd="/tmp")
    chat.state.agent.api_mode = "codex_app_server"
    chat.state.agent._codex_session = codex
    await chat.server.cancel(chat.id)
    assert not codex._interrupt_event.is_set()


@pytest.mark.asyncio
async def test_a_steer_at_the_very_end_of_a_turn_is_kept(chat):
    real = chat.state.agent.run_conversation

    def late_steer(**kwargs):
        result = real(**kwargs)
        chat.server._execute_slash_command("/steer use blue", chat.state)
        return result

    chat.state.agent.run_conversation = late_steer
    await chat.send("first")
    assert chat.state.agent._pending_steer == "use blue"


@pytest.mark.asyncio
async def test_stop_while_a_command_runs(chat, tmp_path):
    started = time.monotonic()
    response = await chat.stop_during_a_command(tmp_path, "paint the shed")
    assert response.stop_reason == "cancelled"
    assert time.monotonic() - started < 40
    assert not chat.state.is_running
    await chat.hello_is_answered(with_stopped="paint the shed")


@pytest.mark.asyncio
@pytest.mark.parametrize("new, asked_for", [("hello", "hello"), ("/steer use blue", "use blue")])
async def test_a_stopped_request_is_background_for_the_next_message(chat, tmp_path, new, asked_for):
    """It is in the history already: say that it was stopped, do not ask it again."""
    await chat.stop_during_a_command(tmp_path, "paint the shed")
    await chat.send(new)
    assert_cancelled_then(chat.model.asked[-1], asked_for)
    assert "paint the shed" not in chat.model.asked[-1]
    assert chat.times_told("paint the shed") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("new", ["go on", "do it now"])
async def test_a_stopped_request_can_run_when_the_next_message_asks_for_it(chat, tmp_path, new):
    """The AI is told what was stopped, and nothing of the Stop holds the command back."""
    await chat.stop_during_a_command(tmp_path, "paint the shed")
    done = tmp_path / "done"
    chat.model.command = f"touch '{done}'"
    before = len(chat.model.asked)
    response = await chat.send(new)
    assert_cancelled_then(chat.model.asked[before], new)
    assert chat.times_told("paint the shed") == 1
    assert done.exists()
    assert response.stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_stop_before_any_reply_marks_the_request_as_stopped(chat):
    """The history then ends with the request, and joins it to the next message."""
    await chat.stop_while_the_model_thinks("paint the shed")
    await chat.send("hello")
    assert_cancelled_then(chat.model.asked[-1], "hello")
    assert chat.times_told("paint the shed") == 1


@pytest.mark.asyncio
async def test_two_stops_in_a_row_do_not_pile_up(chat, tmp_path):
    await chat.stop_during_a_command(tmp_path, "paint the shed")
    await chat.stop_while_the_model_thinks("mow the lawn")
    await chat.send("hello")
    assert_cancelled_then(chat.model.asked[-1], "hello")
    assert chat.times_told("paint the shed") == 1
    assert chat.times_told("mow the lawn") == 1


@pytest.mark.asyncio
async def test_two_stops_before_any_reply_do_not_pile_up(chat):
    """The history joins both requests to one message; the second is found in it."""
    await chat.stop_while_the_model_thinks("paint the shed")
    await chat.stop_while_the_model_thinks("mow the lawn")
    await chat.send("hello")
    assert_cancelled_then(chat.model.asked[-1], "hello")
    assert chat.times_told("paint the shed") == 1
    assert chat.times_told("mow the lawn") == 1


@pytest.mark.asyncio
async def test_stop_after_a_correction_in_the_turn_does_not_repeat_the_request(chat):
    """The correction is the last user message then, not the request itself."""
    loop = asyncio.get_running_loop()

    def correct():
        chat.model.during = lambda: chat.stop_from_thread(loop)
        asyncio.run_coroutine_threadsafe(chat.send("in blue"), loop).result(10)

    chat.model.during = correct
    response = await chat.send("paint the shed")
    assert response.stop_reason == "cancelled"
    chat.model.during = lambda: None
    await chat.send("hello")
    assert_cancelled_then(chat.model.asked[-1], "hello")
    assert chat.times_told("in blue") == 1
    assert chat.times_told("paint the shed") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["hello", "/steer use blue"])
async def test_a_stop_is_told_once(chat, tmp_path, first):
    await chat.stop_during_a_command(tmp_path, "paint the shed")
    await chat.send(first)
    assert chat.state.interrupted_prompt_text == ""
    await chat.send("and now?")
    assert chat.model.asked[-1] == "and now?"


@pytest.mark.asyncio
async def test_retry_after_a_stop_is_not_told_to_leave_it(chat, tmp_path):
    await chat.stop_during_a_command(tmp_path, "paint the shed")
    await chat.send("/retry")
    assert chat.model.asked[-1] == "paint the shed"
    assert chat.times_told("paint the shed") == 1


@pytest.mark.asyncio
async def test_a_stopped_turn_without_a_reply_ends_as_cancelled(chat):
    """After a Stop the agent's ``final_response`` is None, not an empty text."""
    chat.next_turn_returns(final_response=None, interrupted=True)
    real = chat.state.agent.run_conversation

    def stopped(**kwargs):
        chat.state.cancel_event.set()
        return real(**kwargs)

    chat.state.agent.run_conversation = stopped
    response = await chat.send("work")
    assert response.stop_reason == "cancelled"
    assert not chat.state.is_running
    await chat.hello_is_answered()


@pytest.mark.asyncio
async def test_an_error_before_the_agent_starts_does_not_leave_the_chat_busy(chat, monkeypatch):
    def broken(*_a, **_kw):
        raise RuntimeError("no callback")

    with monkeypatch.context() as patch:
        patch.setattr("acp_adapter.server.make_step_cb", broken)
        with pytest.raises(RuntimeError, match="no callback"):
            await chat.send("work")
    assert not chat.state.is_running
    await chat.hello_is_answered()


@pytest.mark.asyncio
async def test_an_error_after_the_agent_ended_does_not_leave_the_chat_busy(chat):
    """A message queued meanwhile is kept, and runs after the next one."""
    async def broken(_update, text):
        if text == "reply":
            chat.conn.on_update = None
            chat.state.queued_prompts.append("second")
            raise RuntimeError("cannot send")

    chat.conn.on_update = broken
    chat.next_turn_returns(final_response="reply")
    with pytest.raises(RuntimeError, match="cannot send"):
        await chat.send("work")
    assert not chat.state.is_running
    await chat.send("hello")
    assert chat.model.asked == ["hello", "second"]


@pytest.mark.asyncio
async def test_an_error_after_a_turn_leaves_the_next_running_turn_alone(chat, monkeypatch):
    """The first request breaks off late, while a newer turn already runs."""
    loop = asyncio.get_running_loop()
    release = threading.Event()
    running = asyncio.Event()
    newer = []

    def hang():
        loop.call_soon_threadsafe(running.set)
        release.wait(30)

    async def broken(_state):
        monkeypatch.undo()
        chat.model.during = hang
        newer.append(asyncio.create_task(chat.send("newer")))
        await asyncio.wait_for(running.wait(), 30)
        raise RuntimeError("no usage")

    monkeypatch.setattr(chat.server, "_send_usage_update", broken)
    try:
        with pytest.raises(RuntimeError, match="no usage"):
            await chat.send("first")
        assert chat.state.is_running
    finally:
        release.set()
    await newer[0]
    assert not chat.state.is_running


@pytest.mark.asyncio
async def test_a_dropped_request_stays_busy_until_its_agent_has_ended(chat):
    """Two turns must never share one agent, so the worker thread decides."""
    loop = asyncio.get_running_loop()
    release = threading.Event()
    running = asyncio.Event()

    def hang():
        loop.call_soon_threadsafe(running.set)
        release.wait(30)

    chat.model.during = hang
    turn = asyncio.create_task(chat.send("work"))
    try:
        await asyncio.wait_for(running.wait(), 30)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        assert chat.state.is_running
    finally:
        release.set()
    deadline = time.monotonic() + 30
    while chat.state.is_running and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    chat.model.during = lambda: None
    await chat.hello_is_answered()

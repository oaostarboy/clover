"""``_session/steering`` with the real agent and a fake model: a message joins the running turn once, or is handed back."""

import asyncio
import threading

import pytest
from acp.agent.router import build_agent_router

from tests.acp_adapter.test_stop_between_turns import chat  # noqa: F401 (fixture)


def _steer(chat, text, steer_id, **block):
    params = {
        "sessionId": chat.id,
        "prompt": [{"type": "text", "text": text, **block}],
        "_meta": {"steering": {"idleBehavior": "promptRequired"}, "clover": {"steerId": steer_id}},
    }
    return build_agent_router(chat.server, use_unstable_protocol=True)("_session/steering", params, False)


def _unread(response):
    return ((response.field_meta or {}).get("clover") or {}).get("unreadSteers")


def _seen(chat, text):
    return sum(str(m["content"]).count(text) for m in chat.model.conversation)


async def _while_the_model_thinks(chat, act):
    """The answer of a turn, with ``act`` run while its first model call is under way."""
    loop = asyncio.get_running_loop()
    first = threading.Event()

    def during():
        if not first.is_set():
            first.set()
            asyncio.run_coroutine_threadsafe(act(), loop).result(20)

    chat.model.during = during
    return await chat.send("do the work")


@pytest.mark.asyncio
async def test_initialize_says_it_can_steer(chat):
    reply = await chat.server.initialize(protocol_version=1)
    assert reply.field_meta["steering"] == {"supported": True}


@pytest.mark.asyncio
async def test_messages_join_the_next_step_in_order_and_once(chat, tmp_path):
    chat.manager.toolsets = ["terminal"]
    chat.state = chat.manager.create_session(cwd=str(tmp_path))
    chat.id = chat.state.session_id
    chat.model.command = "true"

    async def act():
        assert (await _steer(chat, "hold the email", "a"))["outcome"] == "injected"
        assert (await _steer(chat, "use the new draft", "b"))["outcome"] == "injected"

    response = await _while_the_model_thinks(chat, act)
    assert len(chat.model.asked) == 2, "one turn, two steps"
    assert "hold the email\nuse the new draft" in chat.model.asked[1]
    assert _seen(chat, "hold the email") == 1
    assert _unread(response) is None
    await chat.hello_is_answered()


@pytest.mark.asyncio
async def test_a_message_the_last_step_never_read_is_handed_back(chat):
    async def act():
        await _steer(chat, "zebra crossing", "a")
        await _steer(chat, "zebra crossing", "b")

    response = await _while_the_model_thinks(chat, act)
    assert _unread(response) == ["a", "b"]
    await chat.hello_is_answered()
    assert _seen(chat, "zebra crossing") == 0, "the client sends them, not the engine as well"


@pytest.mark.asyncio
async def test_one_that_lands_while_the_turn_winds_down_is_handed_back(chat):
    loop, clear = asyncio.get_running_loop(), chat.state.agent.clear_interrupt
    late = []

    def clear_then(*args, **kwargs):
        if not late:
            late.append(asyncio.run_coroutine_threadsafe(_steer(chat, "too late", "z"), loop).result(20))
        return clear(*args, **kwargs)

    chat.state.agent.clear_interrupt = clear_then
    response = await chat.send("do the work")
    assert late == [{"outcome": "injected"}]
    assert _unread(response) == ["z"]


@pytest.mark.asyncio
async def test_a_stop_drops_what_joined(chat):
    async def act():
        await _steer(chat, "never mind", "a")
        await chat.server.cancel(chat.id)
        assert (await _steer(chat, "after the stop", "b"))["outcome"] == "promptRequired"

    response = await _while_the_model_thinks(chat, act)
    assert response.stop_reason == "cancelled"
    assert _unread(response) is None
    assert chat.state.steers == []
    await chat.send("hello")
    assert _seen(chat, "never mind") == 0


@pytest.mark.asyncio
async def test_idle_commands_pictures_and_queue_mode_need_a_turn_of_their_own(chat):
    later = {"outcome": "promptRequired"}
    assert await _steer(chat, "hi", "a") == later

    async def act():
        assert await _steer(chat, "/compress", "a") == later
        assert await _steer(chat, "look", "a", type="image") == later
        chat.state.busy_mode = "queue"
        assert await _steer(chat, "hi", "a") == later

    assert _unread(await _while_the_model_thinks(chat, act)) is None

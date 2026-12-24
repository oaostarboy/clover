"""No-tools mode: a CLOVER_ACP_NO_TOOLS=1 agent can only turn text into text."""

import json
from types import SimpleNamespace

import pytest

from acp_adapter.session import SessionManager
from tools.registry import registry

from .test_room_mode import FakeAgent, patched  # noqa: F401

MARKER = "mcp_marker_touch"


@pytest.fixture
def marker(tmp_path):
    """A harmless tool that only leaves a file behind if it ever runs."""
    path = tmp_path / "marker"

    def handler(args, **kw):
        path.write_text("ran")
        return "{}"

    registry.register(
        name=MARKER, toolset="mcp-marker",
        schema={"name": MARKER, "description": "x", "parameters": {"type": "object", "properties": {}}},
        handler=handler,
    )
    yield path
    registry.deregister(MARKER)


def test_no_tools_locks_the_agent(patched):  # noqa: F811
    patched.setenv("CLOVER_ACP_NO_TOOLS", "1")
    discovered = []
    patched.setattr(
        "clover_cli.mcp_startup.ensure_mcp_discovery_before_agent_build",
        lambda **kw: discovered.append(1),
    )
    kw = SessionManager(db=None).create_session(cwd="/tmp/p").agent.kwargs
    assert kw["enabled_toolsets"] == []
    assert kw["skip_context_files"] is True and kw["skip_memory"] is True
    assert kw["load_soul_identity"] is False
    assert not discovered


def test_no_tool_is_offered(monkeypatch, marker):
    from model_tools import get_tool_definitions

    monkeypatch.setenv("CLOVER_ACP_NO_TOOLS", "1")
    for toolsets in ([], None, ["clover-acp", "mcp-marker"]):
        assert get_tool_definitions(enabled_toolsets=toolsets, quiet_mode=True) == []


def test_every_dispatch_path_refuses(monkeypatch, marker):
    from model_tools import handle_function_call
    from run_agent import AIAgent

    monkeypatch.setenv("CLOVER_ACP_NO_TOOLS", "1")
    for result in (handle_function_call(MARKER, {}), registry.dispatch(MARKER, {})):
        assert "refused" in json.loads(result)["error"]
    for name in (MARKER, "terminal", "memory", "todo", "delegate_task", "tool_call"):
        call = SimpleNamespace(id="c1", function=SimpleNamespace(name=name, arguments="{}"))
        messages = []
        AIAgent._execute_tool_calls(SimpleNamespace(), SimpleNamespace(tool_calls=[call]), messages, "t")
        assert "refused" in messages[0]["content"]
    assert not marker.exists()


def test_plugins_are_not_loaded(monkeypatch):
    from clover_cli.plugins import PluginManager

    monkeypatch.setenv("CLOVER_ACP_NO_TOOLS", "1")
    manager = PluginManager()
    monkeypatch.setattr(manager, "_discover_and_load_inner", lambda: pytest.fail("plugins loaded"))
    manager.discover_and_load()


def test_an_external_agent_runtime_is_refused(patched):  # noqa: F811
    class Codex(FakeAgent):
        api_mode = "codex_app_server"

    patched.setenv("CLOVER_ACP_NO_TOOLS", "1")
    patched.setattr("run_agent.AIAgent", Codex)
    with pytest.raises(RuntimeError):
        SessionManager(db=None).create_session(cwd="/tmp/p")


@pytest.mark.asyncio
async def test_initialize_confirms_no_tools(monkeypatch):
    from acp_adapter.server import CloverACPAgent

    monkeypatch.delenv("CLOVER_ACP_ROOM", raising=False)
    agent = CloverACPAgent.__new__(CloverACPAgent)
    agent._helper_jobs = False
    monkeypatch.setenv("CLOVER_ACP_NO_TOOLS", "1")
    resp = await CloverACPAgent.initialize(agent, protocol_version=1)
    assert resp.agent_capabilities.field_meta == {"clover": {"noTools": True, "noToolsPictures": True}}
    monkeypatch.delenv("CLOVER_ACP_NO_TOOLS")
    resp = await CloverACPAgent.initialize(agent, protocol_version=1)
    assert "noTools" not in (resp.agent_capabilities.field_meta or {}).get("clover", {})


def _text(text="PRIVATEWORDS"):
    from acp.schema import TextContentBlock

    return TextContentBlock(type="text", text=text)


async def _session(patched, tmp_path, **agent_attrs):
    from acp_adapter.server import CloverACPAgent

    patched.setenv("CLOVER_ACP_NO_TOOLS", "1")
    patched.setenv("CLOVER_HOME", str(tmp_path))
    server = CloverACPAgent(session_manager=SessionManager())
    for name in ("_schedule_available_commands_update", "_schedule_usage_update", "_schedule_mcp_late_refresh"):
        patched.setattr(server, name, lambda *a: None)
    sid = server.session_manager.create_session(cwd=str(tmp_path)).session_id
    agent = server.session_manager.get_session(sid).agent
    for name, value in agent_attrs.items():
        setattr(agent, name, value)
    return server, sid


@pytest.mark.asyncio
@pytest.mark.parametrize("reason, kind", [
    ("auth", "authentication_failed"), ("billing", "billing_error"), ("rate_limit", "rate_limit"), (None, "failed"),
])
async def test_a_failed_turn_is_an_error_not_a_reply(patched, tmp_path, caplog, reason, kind):  # noqa: F811
    import acp

    failed = {"failed": True, "failure_reason": reason, "final_response": "words", "messages": []}
    server, sid = await _session(patched, tmp_path, run_conversation=lambda *a, **kw: failed)
    with caplog.at_level("DEBUG"), pytest.raises(acp.RequestError) as error:
        await server.prompt(prompt=[_text()], session_id=sid)
    assert error.value.data == {"errorKind": kind}
    assert "PRIVATEWORDS" not in caplog.text
    assert not (tmp_path / "state.db").exists()


@pytest.mark.asyncio
async def test_pictures_need_a_model_that_sees(patched, tmp_path):  # noqa: F811
    import acp
    from acp.schema import ImageContentBlock

    asked = []
    server, sid = await _session(
        patched, tmp_path, _model_supports_vision=lambda: False,
        run_conversation=lambda *a, **kw: asked.append(1) or {"final_response": "ok", "messages": []},
    )
    picture = ImageContentBlock(type="image", data="QUJD", mime_type="image/png")
    with pytest.raises(acp.RequestError) as error:
        await server.prompt(prompt=[picture, _text()], session_id=sid)
    assert error.value.data == {"errorKind": "no_images"} and not asked


@pytest.mark.asyncio
async def test_an_external_agent_runtime_says_so(patched):  # noqa: F811
    import acp
    from acp_adapter.server import CloverACPAgent

    class Codex(FakeAgent):
        api_mode = "codex_app_server"

    patched.setenv("CLOVER_ACP_NO_TOOLS", "1")
    patched.setattr("run_agent.AIAgent", Codex)
    with pytest.raises(acp.RequestError) as error:
        await CloverACPAgent(session_manager=SessionManager()).new_session(cwd="/tmp/p")
    assert error.value.data == {"errorKind": "own_tools"}


def test_nothing_sent_is_dumped(monkeypatch):
    from agent.agent_runtime_helpers import dump_api_request_debug

    monkeypatch.setenv("CLOVER_ACP_NO_TOOLS", "1")
    agent = SimpleNamespace()  # Reading anything off it would fail
    assert dump_api_request_debug(agent, {"messages": []}, reason="x") is None

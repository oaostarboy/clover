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
    assert resp.agent_capabilities.field_meta == {"clover": {"noTools": True}}
    monkeypatch.delenv("CLOVER_ACP_NO_TOOLS")
    resp = await CloverACPAgent.initialize(agent, protocol_version=1)
    assert "noTools" not in (resp.agent_capabilities.field_meta or {}).get("clover", {})

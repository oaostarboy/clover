"""Collab room mode: a CLOVER_ACP_ROOM=1 agent sees only the room's MCP tools."""

from types import SimpleNamespace

import pytest

from acp_adapter.session import SessionManager


class FakeAgent:
    model = "fake-model"

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.enabled_toolsets = kwargs.get("enabled_toolsets")
        self.disabled_toolsets = None


@pytest.fixture
def patched(monkeypatch):
    cfg = {
        "model": {"default": "fake-model", "provider": "fake-provider"},
        "mcp_servers": {"user-github": {"command": "x"}},
    }
    monkeypatch.setattr("run_agent.AIAgent", FakeAgent)
    monkeypatch.setattr("clover_cli.config.load_config", lambda: cfg)
    monkeypatch.setattr(
        "clover_cli.runtime_provider.resolve_runtime_provider",
        lambda requested=None: {"provider": "user-provider", "api_mode": "chat", "base_url": "u", "api_key": "k"},
    )
    monkeypatch.setattr("acp_adapter.session._register_task_cwd", lambda task_id, cwd: None)
    monkeypatch.setattr(
        "clover_cli.mcp_startup.ensure_mcp_discovery_before_agent_build", lambda **kw: None
    )
    return monkeypatch


def test_room_mode_locks_toolsets_and_context(patched):
    patched.setenv("CLOVER_ACP_ROOM", "1")
    agent = SessionManager(db=None).create_session(cwd="/tmp/p").agent
    kw = agent.kwargs
    assert kw["enabled_toolsets"] == ["clover-room"]
    assert kw["skip_context_files"] is True
    assert kw["skip_memory"] is True
    assert kw["load_soul_identity"] is False
    # The user's own AI stays: provider/login untouched.
    assert kw["provider"] == "user-provider"


def test_normal_mode_unchanged(patched):
    patched.delenv("CLOVER_ACP_ROOM", raising=False)
    kw = SessionManager(db=None).create_session(cwd="/tmp/p").agent.kwargs
    assert kw["enabled_toolsets"] == ["clover-acp", "mcp-user-github"]
    assert "skip_memory" not in kw and "skip_context_files" not in kw


def test_room_tool_surface_is_collab_only(patched):
    """Resolved tool list in room mode == only the collab MCP server's tools."""
    from tools.registry import registry
    from model_tools import get_tool_definitions

    def handler(args, **kw):
        return "{}"

    names = ["mcp_collab_claim_files", "mcp_collab_write_file"]
    for n in names:
        registry.register(
            name=n, toolset="mcp-collab",
            schema={"name": n, "description": "x", "parameters": {"type": "object", "properties": {}}},
            handler=handler,
        )
    try:
        from acp_adapter.session import _expand_acp_enabled_toolsets

        ts = _expand_acp_enabled_toolsets(["clover-room"], mcp_server_names=["collab"])
        tools = get_tool_definitions(
            enabled_toolsets=ts, quiet_mode=True, skip_tool_search_assembly=True
        )
        got = sorted(t["function"]["name"] for t in tools)
        assert got == sorted(names)
        for banned in ("memory", "terminal", "web_search", "skills_list", "session_search", "write_file"):
            assert banned not in got
    finally:
        for n in names:
            try:
                registry.deregister(n)
            except Exception:
                pass


@pytest.mark.asyncio
async def test_room_mode_names_its_folder_in_initialize(monkeypatch, tmp_path):
    """The host runs a room charm only when the engine confirms room mode by naming its folder."""
    from acp_adapter.server import CloverACPAgent

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLOVER_ACP_ROOM", "1")
    agent = CloverACPAgent.__new__(CloverACPAgent)
    agent._helper_jobs = False
    resp = await CloverACPAgent.initialize(agent, protocol_version=1)
    assert resp.agent_capabilities.field_meta == {"clover": {"room": str(tmp_path)}}

    monkeypatch.delenv("CLOVER_ACP_ROOM")
    resp = await CloverACPAgent.initialize(agent, protocol_version=1)
    meta = resp.agent_capabilities.field_meta or {}
    assert "room" not in meta.get("clover", {})

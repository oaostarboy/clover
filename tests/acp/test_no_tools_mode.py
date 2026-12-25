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
    assert resp.agent_capabilities.field_meta == {"clover": {"noTools": True, "noToolsPictures": True, "noToolsRules": True}}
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
    ("auth", "authentication_failed"), ("no_images", "no_images"), ("billing", "billing_error"), ("rate_limit", "rate_limit"), (None, "failed"),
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


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [{"partial": True}, {"error": "x"}, {"completed": False},
                                    {"completed": False, "interrupted": True}])
async def test_a_cut_off_turn_is_an_error_not_a_reply(patched, tmp_path, broken):  # noqa: F811
    import acp

    cut = {"final_response": "Response truncated", "messages": [], **broken}
    server, sid = await _session(patched, tmp_path, run_conversation=lambda *a, **kw: cut)
    with pytest.raises(acp.RequestError) as error:
        await server.prompt(prompt=[_text()], session_id=sid)
    assert error.value.data == {"errorKind": "failed"}


@pytest.mark.asyncio
async def test_a_picture_without_data_is_not_left_out(patched, tmp_path):  # noqa: F811
    import acp
    from acp.schema import ImageContentBlock

    server, sid = await _session(
        patched, tmp_path, _model_supports_vision=lambda: True, run_conversation=lambda *a, **kw: pytest.fail("asked"),
    )
    with pytest.raises(acp.RequestError) as error:
        await server.prompt(prompt=[ImageContentBlock(type="image", data="", mime_type="image/png"), _text()], session_id=sid)
    assert error.value.data == {"errorKind": "no_images"}


@pytest.mark.asyncio
async def test_rules_are_kept_apart_from_the_prompt(patched, tmp_path):  # noqa: F811
    server, _ = await _session(patched, tmp_path)
    server._conn = None
    patched.setattr(server, "_build_model_state", lambda state: None)
    patched.setattr(server, "_session_modes", lambda state: None)
    rules = {"clover": {"systemPrompt": "Choose the next click."}}  # what the router passes of ``_meta``
    sid = (await server.new_session(cwd=str(tmp_path), **rules)).session_id
    state = server.session_manager.get_session(sid)
    assert state.agent.ephemeral_system_prompt == "Choose the next click."
    patched.setattr(server, "_resolve_model_selection", lambda model, current: (current, model))
    patched.setattr(server, "_apply_session_mcp_toolsets", lambda *a, **kw: None)
    await server.set_session_model("another", sid)
    assert state.agent.ephemeral_system_prompt == "Choose the next click."
    patched.delenv("CLOVER_ACP_NO_TOOLS")
    sid = (await server.new_session(cwd=str(tmp_path), **rules)).session_id
    agent = server.session_manager.get_session(sid).agent
    assert not getattr(agent, "ephemeral_system_prompt", None), "a normal chat takes no rules this way"


def test_any_external_process_provider_is_refused(patched):  # noqa: F811
    from tools.no_tools import OwnToolsError

    class Plugin(FakeAgent):
        provider = "some-plugin-cli"

    patched.setattr("run_agent.AIAgent", Plugin)
    patched.setattr(
        "clover_cli.auth_external_process.plugin_process_profile",
        lambda name: SimpleNamespace() if name == "some-plugin-cli" else None,
    )
    patched.delenv("CLOVER_ACP_NO_TOOLS", raising=False)
    SessionManager(db=None).create_session(cwd="/tmp/p")
    patched.setenv("CLOVER_ACP_NO_TOOLS", "1")
    with pytest.raises(OwnToolsError):
        SessionManager(db=None).create_session(cwd="/tmp/p")


def _unusable():
    from clover_cli.auth import CODEX_RATE_LIMITED_CODE, AuthError

    return [
        (AuthError("no login", code="missing_credentials"), "authentication_failed"),
        (AuthError("quota", code=CODEX_RATE_LIMITED_CODE), "rate_limit"),
        (AuthError("Unknown provider 'opnai'", code="invalid_provider"), "failed"),
        (ValueError("provider 'openai' is disabled in config"), "failed"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("problem, kind", _unusable())
async def test_a_provider_that_cannot_be_used_is_not_swapped_for_another(patched, problem, kind):  # noqa: F811
    import acp
    from acp_adapter.server import CloverACPAgent

    def unusable(requested=None):
        raise problem

    patched.setattr("clover_cli.runtime_provider.resolve_runtime_provider", unusable)
    patched.delenv("CLOVER_ACP_NO_TOOLS", raising=False)
    SessionManager(db=None).create_session(cwd="/tmp/p")
    patched.setenv("CLOVER_ACP_NO_TOOLS", "1")
    with pytest.raises(acp.RequestError) as error:
        await CloverACPAgent(session_manager=SessionManager()).new_session(cwd="/tmp/p")
    assert error.value.data == {"errorKind": kind}


@pytest.mark.asyncio
async def test_an_agent_that_cannot_be_built_says_failed(patched):  # noqa: F811
    """The host tries an error without a kind again with tools, as it may come from an older engine."""
    import acp
    from acp_adapter.server import CloverACPAgent

    def broken(**kw):
        raise RuntimeError("no client")

    patched.setattr("run_agent.AIAgent", broken)
    patched.setenv("CLOVER_ACP_NO_TOOLS", "1")
    with pytest.raises(acp.RequestError) as error:
        await CloverACPAgent(session_manager=SessionManager()).new_session(cwd="/tmp/p")
    assert error.value.data == {"errorKind": "failed"}


def test_nothing_is_printed_or_traced(patched, tmp_path):  # noqa: F811
    from agent import moa_trace

    patched.setenv("CLOVER_HOME", str(tmp_path))
    patched.setattr("clover_cli.config.load_config", lambda: {"moa": {"save_traces": True}})
    turn = dict(
        session_id="s", preset_name="p", reference_outputs=[], aggregator_label="a", aggregator_model="m",
        aggregator_provider="p", aggregator_temperature=None, aggregator_output="x", aggregator_streamed=False,
        aggregator_input_messages=[{"role": "user", "content": "PRIVATEWORDS"}],
    )
    patched.setenv("CLOVER_ACP_NO_TOOLS", "1")
    assert SessionManager(db=None).create_session(cwd="/tmp/p").agent.suppress_status_output is True
    moa_trace.save_moa_turn(**turn)
    assert not list(tmp_path.rglob("*.jsonl"))
    patched.delenv("CLOVER_ACP_NO_TOOLS")
    moa_trace.save_moa_turn(**turn)
    assert list(tmp_path.rglob("*.jsonl"))


def test_a_providers_words_are_not_kept_with_its_login(monkeypatch):
    from agent.credential_pool import _normalize_error_context

    context = {"reason": "rate_limit", "message": "near PRIVATEWORDS"}
    assert _normalize_error_context(context)["message"] == "near PRIVATEWORDS"
    monkeypatch.setenv("CLOVER_ACP_NO_TOOLS", "1")
    kept = _normalize_error_context(context)
    assert "message" not in kept and kept["reason"] == "rate_limit"

"""ACP ``_clover/stop_helper``: stop one running background helper of a session."""

import asyncio
from types import SimpleNamespace

import acp
import pytest
from acp.agent.router import build_agent_router

from acp_adapter.events import build_helper_meta
from acp_adapter.server import CloverACPAgent
from tools import delegate_tool


class _Helper:
    def __init__(self):
        self.interrupted = False

    def interrupt(self, *args, **kwargs):
        self.interrupted = True


@pytest.fixture
def agent(monkeypatch):
    monkeypatch.setattr(delegate_tool, "_active_subagents", {})
    server = CloverACPAgent(session_manager=SimpleNamespace(_sessions={
        "s1": SimpleNamespace(agent=SimpleNamespace(session_id="s1")),
        "s2": SimpleNamespace(agent=SimpleNamespace(session_id="s2")),
    }))
    return server


def _spawn(subagent_id, owner, **extra):
    child = _Helper()
    delegate_tool._register_subagent(
        {"subagent_id": subagent_id, "agent": child, "owner_agent_session_id": owner, **extra}
    )
    return child


def _request(server, method, params):
    router = build_agent_router(server, use_unstable_protocol=True)
    return asyncio.run(router(method, params, False))


def _stop(server, session_id, subagent_id):
    return _request(server, "_clover/stop_helper", {"sessionId": session_id, "subagentId": subagent_id})


def test_stops_only_the_named_helper(agent):
    one, two = _spawn("sa-0", "s1"), _spawn("sa-1", "s1")
    assert _stop(agent, "s1", "sa-0") == {"stopped": True}
    assert one.interrupted and not two.interrupted


def test_refuses_another_sessions_helper(agent):
    child = _spawn("sa-0", "s1")
    assert _stop(agent, "s2", "sa-0") == {"stopped": False}
    assert _stop(agent, "nope", "sa-0") == {"stopped": False}
    assert not child.interrupted


def test_unknown_and_finished_helpers_are_not_stopped(agent):
    done = _spawn("sa-0", "s1", outcome="done")
    assert _stop(agent, "s1", "sa-0") == {"stopped": False}
    assert _stop(agent, "s1", "sa-9") == {"stopped": False}
    assert not done.interrupted


def test_other_extension_requests_stay_unknown(agent):
    with pytest.raises(acp.RequestError) as error:
        _request(agent, "_clover/other", {})
    assert error.value.code == -32601


@pytest.mark.parametrize("helper_jobs", [True, False])
def test_initialize_advertises_stop_with_helper_jobs(agent, monkeypatch, helper_jobs):
    monkeypatch.setattr(agent, "_start_completion_watcher", lambda: None)
    caps = SimpleNamespace(field_meta={"clover": {"helperJobs": 1}} if helper_jobs else None)
    reply = asyncio.run(agent.initialize(protocol_version=1, client_capabilities=caps))
    meta = reply.agent_capabilities.field_meta
    assert meta == ({"clover": {"helperJobs": 1, "stopHelper": 1}} if helper_jobs else None)


def test_an_interrupted_helper_reports_stopped():
    meta = build_helper_meta("subagent.complete", None, "partial text", {"status": "interrupted", "subagent_id": "sa-0"})
    assert (meta["event"], meta["text"], meta["subagentId"]) == ("failed", "Stopped", "sa-0")

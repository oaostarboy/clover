"""action='steer' may rename the running job: its card title and checklist follow."""

import asyncio
import json
import weakref
from unittest.mock import patch

import pytest

from agent import ack_checklist as ac
from agent.delegation_activity import derive_task_title
from tools import delegate_tool as dt
from tools.delegate_tool import DELEGATE_TASK_SCHEMA, _register_subagent, delegate_task
from tools.todo_tool import TodoStore

SID = "sa-0-retitle1"
DID = "deleg_retitle"


class _Parent:
    session_id = "root"


class _Child:
    """A live helper: real todo store, real progress-callback builder."""

    def __init__(self, parent, relay):
        self._delegate_parent_ref = weakref.ref(parent)
        self.steered = []
        self.accept = True
        self._todo_store = TodoStore()
        self._todo_store.write([
            {"id": "s1", "content": "Pick the apps", "status": "completed"},
            {"id": "s2", "content": "Read the plans of 5 apps", "status": "in_progress"},
            {"id": "s3", "content": "Check the prices", "status": "pending"},
        ])
        self._progress_identity_ref = {"delegation_id": DID, "title": "Compare 5 AI apps' paid plans"}
        holder = type("P", (), {"tool_progress_callback": staticmethod(relay), "_delegate_spinner": None})()
        self.tool_progress_callback = dt._build_child_progress_callback(
            0, "Compare the apps", holder, subagent_id=SID, session_ref=self._progress_identity_ref)

    def steer(self, text):
        if self.accept:
            self.steered.append(text)
        return self.accept


@pytest.fixture
def job():
    parent, events = _Parent(), []
    child = _Child(parent, lambda et, name=None, preview=None, args=None, **kw: events.append((et, kw)))
    _register_subagent({"subagent_id": SID, "agent": child, "goal": "Compare the apps", "delegation_id": DID,
                        "owner_agent_session_id": "root"})
    yield parent, child, events
    dt._active_subagents.pop(SID, None)


def _steer(parent, **kw):
    return json.loads(delegate_task(action="steer", subagent_id=SID, message="Only 3 apps.",
                                    parent_agent=parent, **kw))


STEPS = ["Pick the apps", "Read the plans of 3 apps", "Check the prices"]


def test_title_and_steps_update_the_record_and_emit_one_event(job):
    parent, child, events = job
    out = _steer(parent, title="Compare 3 AI apps' paid plans", steps=STEPS)
    assert out["status"] == "queued"
    assert dt._active_subagents[SID]["title"] == "Compare 3 AI apps' paid plans"
    assert child._progress_identity_ref["title"] == "Compare 3 AI apps' paid plans"
    assert [e for e, _ in events] == ["subagent.todo"]
    kw = events[0][1]
    assert kw["title"] == "Compare 3 AI apps' paid plans"
    assert [(t["content"], t["status"]) for t in kw["todos"]] == [
        ("Pick the apps", "completed"), ("Read the plans of 3 apps", "in_progress"),
        ("Check the prices", "pending")]
    assert [t["content"] for t in child._todo_store.read()] == STEPS
    # The helper is told which list it now has, so its next tick lands on it.
    assert child.steered[0].startswith("Only 3 apps.")
    assert "Read the plans of 3 apps" in child.steered[0]


def test_a_finished_step_that_changed_is_no_longer_ticked(job):
    parent, child, _ = job
    _steer(parent, steps=["Pick 3 apps", "Check the prices"])
    assert [(t["content"], t["status"]) for t in child._todo_store.read()] == [
        ("Pick 3 apps", "in_progress"), ("Check the prices", "pending")]


def test_without_title_or_steps_nothing_changes(job):
    parent, child, events = job
    before = child._todo_store.read()
    assert _steer(parent)["status"] == "queued"
    assert events == [] and child._todo_store.read() == before
    assert child.steered == ["Only 3 apps."]
    assert child._progress_identity_ref["title"] == "Compare 5 AI apps' paid plans"


@pytest.mark.parametrize("refusal", ["child", "closed", "finished"])
def test_a_refused_steer_changes_nothing(job, refusal):
    parent, child, events = job
    before = child._todo_store.read()
    if refusal == "child":
        child.accept = False
    elif refusal == "closed":
        dt._close_subagent_steering(SID, child)
    else:
        dt._active_subagents.pop(SID)
    out = _steer(parent, title="Compare 3 AI apps", steps=STEPS)
    assert "error" in out
    assert events == [] and child._todo_store.read() == before
    assert child._progress_identity_ref["title"] == "Compare 5 AI apps' paid plans"


def test_limits_are_the_spawn_limits(job):
    parent, child, events = job
    long_title = "Compare the paid plans of every artificial intelligence app " * 4
    _steer(parent, title=long_title, steps=["Read plan number %d %s" % (i, "word " * 30) for i in range(9)])
    assert events[0][1]["title"] == derive_task_title("Compare the apps", long_title, short=True)
    rows = child._todo_store.read()
    assert len(rows) == ac.MAX_STEPS
    assert all(len(t["content"]) <= ac.MAX_STEP_CHARS for t in rows)


def test_the_event_is_not_held_back_by_the_todo_throttle(job):
    parent, child, events = job
    child.tool_progress_callback("tool.completed", "todo", result=json.dumps({"todos": child._todo_store.read()}))
    events.clear()
    _steer(parent, title="Compare 3 AI apps")
    assert [e for e, _ in events] == ["subagent.todo"]
    assert "todos" not in events[0][1]


def test_the_chat_card_is_renamed_in_place(job):
    parent, _, _ = job
    with patch.object(ac, "unified", return_value=True):
        card = ac.open_dispatch_card(DID, ["Compare the apps"], titles=["Compare 5 AI apps' paid plans"],
                                     steps=["Pick the apps", "Read the plans of 5 apps", "Check the prices"])
        try:
            _steer(parent, title="Compare 3 AI apps' paid plans", steps=STEPS)
            checklist = card.parts[0].checklist
            assert "Compare 3 AI apps' paid plans" in checklist.header
            assert [row[0] for row in checklist.steps] == STEPS
        finally:
            ac.abandon(DID)


def test_the_restart_record_keeps_the_new_title(job, tmp_path, monkeypatch):
    from tools import delegation_inflight as inflight

    parent, _, _ = job
    path = tmp_path / "record.json"
    path.write_text(json.dumps({"tasks": [{"goal": "Compare the apps", "title": "Compare 5 AI apps"}],
                                "card_work": "Comparing 5 apps"}))
    monkeypatch.setattr(inflight, "record_path", lambda _did: path)
    _steer(parent, title="Compare 3 AI apps", steps=STEPS)
    data = json.loads(path.read_text())
    assert data["tasks"][0]["title"] == "Compare 3 AI apps"
    assert data["tasks"][0]["steps"] == STEPS
    assert [t["content"] for t in data["tasks"][0]["checklist"]] == STEPS
    assert data["card_work"] == "Compare 3 AI apps"


def test_the_acp_update_reaches_the_card_of_the_original_dispatch(job):
    from acp_adapter.events import build_helper_meta

    parent, _, events = job
    _steer(parent, title="Compare 3 AI apps", steps=STEPS)
    event, kw = events[0]
    meta = build_helper_meta(event, None, None, kw)
    assert meta["event"] == "step" and meta["delegationId"] == DID
    assert meta["title"] == "Compare 3 AI apps"
    assert [t["content"] for t in meta["todos"]] == STEPS
    assert "text" not in meta and "toolName" not in meta


def test_the_lead_is_offered_title_and_steps():
    props = DELEGATE_TASK_SCHEMA["parameters"]["properties"]
    assert {"title", "steps"} <= set(props)
    assert "title" in props["action"]["description"]

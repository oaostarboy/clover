"""Helper plan contract: planned ``steps`` and live ``todos`` reach the host's jobs card."""

import json
import types

import tools.delegate_tool as dt
from acp_adapter.events import build_helper_meta


def _todo_result(*items):
    return json.dumps({"todos": [{"id": str(i), "content": c, "status": s} for i, (c, s) in enumerate(items)]})


def _cb(seen, **ref):
    parent = types.SimpleNamespace(tool_progress_callback=lambda et, name, pv, args, **kw: seen.append((et, kw)))
    return dt._build_child_progress_callback(0, "Fix the send glitch", parent, task_count=1, session_ref=ref)


def test_start_meta_carries_title_and_steps():
    meta = build_helper_meta("subagent.start", None, "goal",
                             {"title": "Fix send", "steps": ["Rebuild", " ", "Report", 3]})
    assert meta["event"] == "start" and meta["title"] == "Fix send"
    assert meta["steps"] == ["Rebuild", "Report"]


def test_todo_meta_carries_host_statuses():
    meta = build_helper_meta("subagent.todo", None, None, {"todos": [
        {"id": "1", "content": "A", "status": "completed"},
        {"id": "2", "content": "B", "status": "in_progress"},
        {"id": "3", "content": "C", "status": "canceled"},
        {"id": "4", "content": "D", "status": "weird"},
        {"id": "5", "content": "", "status": "pending"},
    ]})
    assert meta["event"] == "step"
    assert meta["todos"] == [
        {"content": "A", "status": "completed"}, {"content": "B", "status": "in_progress"},
        {"content": "C", "status": "cancelled"}, {"content": "D", "status": "pending"},
    ]
    assert "steps" not in build_helper_meta("subagent.tool", "terminal", "ls", {})


def test_delegate_start_forwards_planned_steps():
    seen = []
    cb = _cb(seen, title="Fix send", steps=["Rebuild", "Report"])
    cb("subagent.start", preview="x")
    start = [kw for et, kw in seen if et == "subagent.start"][0]
    assert start["steps"] == ["Rebuild", "Report"] and start["title"] == "Fix send"


def test_todo_changes_are_forwarded_and_throttled(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(dt.time, "monotonic", lambda: clock[0])
    seen = []
    cb = _cb(seen, title="Fix send")
    cb("tool.completed", "todo", None, None, result=_todo_result(("A", "in_progress"), ("B", "pending")))
    clock[0] += 0.3
    cb("tool.completed", "todo", None, None, result=_todo_result(("A", "completed"), ("B", "in_progress")))
    todos = [kw["todos"] for et, kw in seen if et == "subagent.todo"]
    assert len(todos) == 1, "second change within 1 s is held back"
    assert todos[0][0]["status"] == "in_progress"
    # The held-back list rides on the helper's next event, never lost.
    clock[0] += 0.2
    cb("subagent.complete", preview="done", status="ok")
    done = [kw for et, kw in seen if et == "subagent.complete"][0]
    assert [t["status"] for t in done["todos"]] == ["completed", "in_progress"]
    clock[0] += 1.5
    cb("tool.completed", "todo", None, None, result=_todo_result(("A", "completed"), ("B", "completed")))
    assert len([1 for et, _ in seen if et == "subagent.todo"]) == 2
    meta = build_helper_meta("subagent.todo", None, None, [kw for et, kw in seen if et == "subagent.todo"][-1])
    assert meta["todos"] == [{"content": "A", "status": "completed"}, {"content": "B", "status": "completed"}]

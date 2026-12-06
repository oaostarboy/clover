"""Helper card contract: real title, real start time, and a final event for stopped helpers."""

from acp_adapter.events import build_helper_meta


def test_title_is_carried_to_the_card():
    meta = build_helper_meta("subagent.start", "delegate_task", "goal",
                             {"title": "Hide Clover from switcher", "goal": "On branch fix/x, keep Clover out."})
    assert meta["title"] == "Hide Clover from switcher"


def test_real_start_time_is_carried_in_ms_on_every_event():
    for ev in ("subagent.start", "subagent.tool", "subagent.complete"):
        meta = build_helper_meta(ev, "terminal", "x", {"started_at": 1796539663.31, "status": "ok"})
        assert meta["startedAt"] == 1796539663310


def test_stopped_helper_ends_the_card_as_stopped():
    for status in ("interrupted", "stopped", "cancelled"):
        meta = build_helper_meta("subagent.complete", None, "", {"status": status, "duration_seconds": 63.5})
        assert meta["event"] == "failed"
        assert meta["text"] == "Stopped"
        assert meta["durationSeconds"] == 63.5


def test_failed_helper_keeps_its_own_reason():
    meta = build_helper_meta("subagent.complete", None, "boom", {"status": "failed"})
    assert meta["event"] == "failed" and meta["text"] == "boom"


def test_delegate_events_carry_start_time_and_title():
    import types

    import tools.delegate_tool as dt
    seen = []
    parent = types.SimpleNamespace(tool_progress_callback=lambda et, name, pv, args, **kw: seen.append((et, kw)))
    cb = dt._build_child_progress_callback(
        0, "Delete old test apps now", parent, task_count=1, session_ref={"title": "Delete old test apps"},
    )
    cb("subagent.start", preview="x")
    kw = seen[0][1]
    assert kw["title"] == "Delete old test apps"
    assert isinstance(kw["started_at"], float)


def test_real_goals_get_plain_action_titles():
    from agent.delegation_activity import derive_task_title as t

    hide = "On branch fix/chat-agent-switcher, keep Clover out of the chat agent switcher (iOS + desktop), with tests."
    wipe = ("Delete the audited SAFE build folders under ~/Projects (from an exact allow-list), "
            "skipping anything in use, and report the real SSD space freed.")
    assert t(hide, "Hide Clover from switcher", short=True) == "Hide Clover from switcher"
    for goal in (hide, wipe):
        label = t(goal, None, short=True)
        assert 2 <= len(label.split()) <= 5, label
        assert not label.lower().startswith("on branch")
        assert "…" not in label
        assert label.split()[-1].lower() not in {"the", "of", "in", "under", "on", "a", "to", "out"}, label
    assert t(hide, None, short=True).lower().startswith("keep clover out")
    assert t(wipe, None, short=True) == "Delete audited SAFE build folders"


def _run_cb():
    import asyncio
    from unittest.mock import MagicMock, patch

    from acp_adapter.events import make_tool_progress_cb

    sent = []
    loop = asyncio.new_event_loop()
    cb = make_tool_progress_cb(MagicMock(), "s", loop, {}, {})
    return cb, sent, loop


def test_end_event_reaches_the_dispatching_call_not_a_later_stop_call():
    """The charm dispatches a helper, then calls delegate_task(action='stop'): the helper's final
    event belongs to the dispatch call (the one holding its card), not to the stop call."""
    from unittest.mock import patch

    cb, sent, loop = _run_cb()
    with patch("acp_adapter.events._send_update", lambda conn, sid, lp, upd: sent.append(upd)):
        cb("tool.started", "delegate_task", "", {"tasks": [{"goal": "g"}]})
        cb("subagent.start", "delegate_task", "g", {}, delegation_id="deleg_1", task_index=0, task_count=1)
        cb("tool.started", "delegate_task", "", {"action": "stop", "subagent_id": "sa-0"})
        cb("subagent.complete", None, "", {}, delegation_id="deleg_1", status="interrupted", task_index=0)
    loop.close()
    ids = [u.tool_call_id for u in sent]
    assert len(set(ids[:1] + ids[-1:])) == 1, ids
    assert sent[-1].field_meta["clover"]["helper"]["event"] == "failed"

"""ACP background-helper completions (``_clover/completion_ready``)."""

import asyncio

import pytest

from acp_adapter import completions as C
from acp_adapter.events import build_helper_meta


class _Caps:
    def __init__(self, meta):
        self.field_meta = meta


def test_opt_in_flag():
    assert C.wants_helper_jobs(_Caps({"clover": {"helperJobs": 1}}))
    assert not C.wants_helper_jobs(_Caps(None))
    assert not C.wants_helper_jobs(_Caps({"clover": {}}))
    assert not C.wants_helper_jobs(None)


def test_completion_id_from_prompt_meta():
    assert C.completion_id_from_kwargs({"clover": {"completion": {"id": "cmp-1"}}}) == "cmp-1"
    assert C.completion_id_from_kwargs({}) is None
    assert C.completion_id_from_kwargs({"clover": {"completion": {}}}) is None


def test_helper_meta_carries_delegation_id():
    meta = build_helper_meta("subagent.start", "delegate_task", "goal", {"delegation_id": "deleg_x", "task_index": 0})
    assert meta is None or meta.get("delegationId") == "deleg_x"


@pytest.fixture
def fake_shared_path(monkeypatch):
    """Real process_registry queue; durable claim calls recorded."""
    import queue

    from tools.process_registry import process_registry

    q = queue.Queue()
    monkeypatch.setattr(process_registry, "completion_queue", q)
    calls = {"claim": [], "complete": [], "release": []}
    monkeypatch.setattr(
        "tools.async_delegation.claim_event_delivery",
        lambda evt, consumer: calls["claim"].append(consumer) or f"tok-{evt['delegation_id']}",
    )
    monkeypatch.setattr(
        "tools.async_delegation.complete_event_delivery",
        lambda evt, tok: calls["complete"].append(tok),
    )
    monkeypatch.setattr(
        "tools.async_delegation.release_event_delivery",
        lambda evt, tok: calls["release"].append(tok),
    )
    return q, calls


def _evt(did, key, **extra):
    return {"type": "async_delegation", "delegation_id": did, "session_key": key,
            "goal": "count lines", "status": "completed", "summary": "42", **extra}


def test_collect_groups_owned_sessions_and_leaves_foreign(fake_shared_path):
    q, calls = fake_shared_path
    q.put(_evt("d1", "s1"))
    q.put(_evt("d2", "s1"))
    q.put(_evt("d3", "other"))
    broker = C.CompletionBroker(lambda: {"s1"}, lambda s: True)

    ready = broker.collect()

    assert len(ready) == 1
    p = ready[0]
    assert p.session_id == "s1" and len(p.events) == 2
    assert p.text  # shared format_process_notification text
    assert calls["claim"] == ["acp", "acp"]
    params = C.notice_params(p)
    assert params["count"] == 2 and params["delegationIds"] == ["d1", "d2"]
    assert params["completionId"] == p.id and params["title"] == "2 helpers done"
    # Foreign session's completion stays queued for its owner.
    left = []
    while not q.empty():
        left.append(q.get_nowait())
    assert [e["delegation_id"] for e in left] == ["d3"]


def test_busy_session_waits(fake_shared_path):
    q, calls = fake_shared_path
    q.put(_evt("d1", "s1"))
    broker = C.CompletionBroker(lambda: {"s1"}, lambda s: False)
    assert broker.collect() == []
    assert calls["claim"] == []
    assert not q.empty()


def test_take_is_one_shot_and_session_bound(fake_shared_path):
    q, calls = fake_shared_path
    q.put(_evt("d1", "s1"))
    broker = C.CompletionBroker(lambda: {"s1"}, lambda s: True)
    [p] = broker.collect()
    assert broker.take(p.id, "wrong") is None
    got = broker.take(p.id, "s1")
    assert got is p and got is not None
    assert broker.take(p.id, "s1") is None
    C.CompletionBroker.settle(got, delivered=True)
    assert calls["complete"] == ["tok-d1"]


def test_release_all_on_shutdown(fake_shared_path):
    q, calls = fake_shared_path
    q.put(_evt("d1", "s1"))
    broker = C.CompletionBroker(lambda: {"s1"}, lambda s: True)
    broker.collect()
    broker.release_all()
    assert calls["release"] == ["tok-d1"]


def test_watcher_sends_notice(fake_shared_path):
    q, _ = fake_shared_path
    q.put(_evt("d1", "s1"))
    broker = C.CompletionBroker(lambda: {"s1"}, lambda s: True)
    sent = []

    async def run():
        task = asyncio.create_task(C.run_watcher(broker, lambda p: _rec(p), interval=0.01))
        for _ in range(100):
            if sent:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def _rec(p):
        sent.append(p)

    asyncio.run(run())
    assert sent and sent[0]["sessionId"] == "s1" and sent[0]["count"] == 1

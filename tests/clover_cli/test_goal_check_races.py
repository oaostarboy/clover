"""Changes the user makes while ``evaluate_after_turn`` runs must survive.

Real GoalManager and SessionDB; only the judge's model answer is fake.
"""

import pytest

from clover_cli import goals
from clover_cli.goals import GoalManager
from clover_state import SessionDB

SID = "s1"


@pytest.fixture
def mgr(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    goals._DB_CACHE.clear()
    store = SessionDB(tmp_path / "state.db")
    goals._DB_CACHE[str(tmp_path)] = store
    m = GoalManager(SID)
    m.set("ship it")
    yield m
    goals._DB_CACHE.clear()
    store.close()


def check(monkeypatch, mgr, change=lambda other: None, verdict="continue", wait=None):
    """Run a check; *change* gets a second manager while the judge runs."""

    def judge(*_a, **_kw):
        change(GoalManager(SID))
        return verdict, "why", False, wait, False

    monkeypatch.setattr(goals, "judge_goal", judge)
    return mgr.evaluate_after_turn("answer")


@pytest.mark.parametrize("verdict", ["continue", "done", "wait"])
@pytest.mark.parametrize("change", ["pause", "clear"])
def test_pause_or_clear_wins(monkeypatch, mgr, change, verdict):
    decision = check(
        monkeypatch, mgr, lambda m: getattr(m, change)(), verdict,
        {"seconds": 60} if verdict == "wait" else None,
    )
    assert decision["should_continue"] is False
    assert decision["continuation_prompt"] is None
    assert decision["message"] == ""
    now = GoalManager(SID).state
    assert now.status == "paused" if change == "pause" else now is None
    assert not mgr.is_active()


def test_edits_are_kept_together_with_the_turn_count(monkeypatch, mgr):
    mgr.add_subgoal("old")

    def edit(m):
        m.remove_subgoal(1)
        m.add_subgoal("new")
        m.add_gate("true")

    decision = check(monkeypatch, mgr, edit)
    assert decision["should_continue"] is True
    assert "new" in decision["continuation_prompt"]
    assert "old" not in decision["continuation_prompt"]
    now = GoalManager(SID).state
    assert now.subgoals == ["new"]
    assert [g.command for g in now.gates] == ["true"]
    assert (now.turns_used, now.last_verdict) == (1, "continue")


def test_wait_set_during_the_check_parks_the_goal(monkeypatch, mgr):
    decision = check(monkeypatch, mgr, lambda m: m.wait_for_seconds(60, "deploy"))
    assert decision["should_continue"] is False
    assert decision["verdict"] == "waiting"
    assert GoalManager(SID).is_waiting()


def test_same_goal_text_set_again_is_a_new_goal(monkeypatch, mgr):
    decision = check(monkeypatch, mgr, lambda m: m.set("ship it"), "done")
    assert decision["verdict"] == "inactive"
    assert GoalManager(SID).is_active()
    assert GoalManager(SID).state.turns_used == 0


def test_pause_while_a_gate_runs_wins(monkeypatch, mgr):
    mgr.add_gate("true")

    def gate(*_a, **_kw):
        GoalManager(SID).pause()
        return False, 1, "red"

    monkeypatch.setattr(goals, "run_gate", gate)
    decision = check(monkeypatch, mgr)
    assert decision["should_continue"] is False
    assert GoalManager(SID).state.status == "paused"


def test_gate_removed_while_it_runs_stays_removed(monkeypatch, mgr):
    mgr.add_gate("false")

    def gate(*_a, **_kw):
        GoalManager(SID).remove_gate(1)
        return False, 1, "red"

    monkeypatch.setattr(goals, "run_gate", gate)
    assert check(monkeypatch, mgr, verdict="done")["verdict"] == "done"
    assert GoalManager(SID).state.gates == []


def test_check_still_works_when_nothing_can_be_stored(monkeypatch, mgr):
    monkeypatch.setattr(goals, "_get_session_db", lambda: None)
    m = GoalManager("no-db")
    m.set("ship it")
    monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: ("done", "ok", False, None, False))
    assert m.evaluate_after_turn("answer")["verdict"] == "done"

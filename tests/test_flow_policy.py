from datetime import datetime, timezone

from cron.flow_policy import feedback, select

NOW = datetime(2027, 1, 1, 15, tzinfo=timezone.utc).timestamp()
SETTINGS = {"enabled": True, "timezone": "UTC", "min_gap_minutes": 0}


def candidate(id="a", revision="1", kind="mail", **facts):
    return dict(id=id, thread=id, revision=revision, kind=kind, facts=facts,
                summary="Useful update", source_ids=["verified-source"])


def test_explicit_opt_in_and_quiet_refresh(tmp_path):
    db = tmp_path / "policy.db"
    assert select(db, "scope", [candidate()], NOW, {}) == []
    assert not db.exists()
    assert select(db, "scope", [candidate(quiet_refresh=True)], NOW, SETTINGS) == []
    assert select(db, "scope", [candidate()], NOW, SETTINGS) == [candidate()]


def test_feedback_and_revision(tmp_path):
    db = tmp_path / "policy.db"
    old = candidate()
    new = candidate(revision="2")
    feedback(db, "scope", old, "shown", NOW)
    feedback(db, "scope", old, "later", NOW + 1)
    assert select(db, "scope", [old], NOW + 2, SETTINGS) == []
    assert select(db, "scope", [new], NOW + 2, SETTINGS) == [new]
    assert select(db, "scope", [old], NOW + 86402, SETTINGS) == [old]
    feedback(db, "scope", new, "shown", NOW + 3)
    feedback(db, "scope", new, "never", NOW + 4)
    latest = candidate(revision="3")
    assert select(db, "scope", [latest], NOW + 5, SETTINGS) == []
    assert select(db, "other", [latest], NOW + 5, SETTINGS) == [latest]


def test_ack_only_cap_and_replay(tmp_path):
    db = tmp_path / "policy.db"
    cfg = dict(SETTINGS, max_per_day=1)
    first, second = candidate(), candidate("b")
    assert select(db, "scope", [first, second], NOW, cfg) == [first]
    assert select(db, "scope", [first, second], NOW, cfg) == [first]
    feedback(db, "scope", first, "shown", NOW)
    feedback(db, "scope", first, "shown", NOW + 86400)
    assert select(db, "scope", [first, second], NOW + 1, cfg) == []
    assert select(db, "scope", [first, second], NOW + 86400, cfg) == [second]


def test_quiet_hours_and_pause_override_urgency(tmp_path):
    db = tmp_path / "policy.db"
    urgent = dict(candidate(), deadline=NOW + 60)
    overnight = dict(SETTINGS, timezone="America/New_York",
                     active_hours={"start": "20:00", "end": "08:00"})
    assert select(db, "scope", [urgent], NOW, overnight) == []
    assert select(db, "scope", [urgent], NOW + 15 * 3600, overnight) == [urgent]
    paused = dict(SETTINGS, paused_until="2027-01-01T16:00:00+00:00")
    assert select(db, "scope", [urgent], NOW, paused) == []
    assert select(db, "scope", [urgent], NOW + 3600, paused) == [urgent]


def test_feedback_ranks_only_eligible_candidates(tmp_path):
    db = tmp_path / "policy.db"
    seen = candidate("c", kind="job")
    feedback(db, "scope", seen, "shown", NOW)
    feedback(db, "scope", seen, "accepted", NOW + 1)
    mail, job = candidate(), candidate("b", kind="job")
    assert select(db, "scope", [mail, job], NOW + 2, SETTINGS) == [job]
    assert select(db, "scope", [mail, job], NOW + 2, {"enabled": False}) == []
    assert select(db, "scope", [mail, dict(job, source_ids=[])], NOW + 2, SETTINGS) == [mail]


def test_controls_with_effective_policy():
    from clover_cli.proactive import ProactiveDraft
    from clover_cli.proactive_checkin import followthrough_settings

    draft = ProactiveDraft({}, {})
    assert followthrough_settings(draft.root) == {"enabled": False}
    assert "view followthrough" in {choice["value"] for choice in draft.choices()}
    draft.set("followthrough", "on")
    assert followthrough_settings(draft.root) == {"enabled": True}
    assert followthrough_settings(dict(draft.root, enabled=False)) == {"enabled": False}
    assert followthrough_settings(dict(draft.root, checkin={"enabled": False})) == {"enabled": False}

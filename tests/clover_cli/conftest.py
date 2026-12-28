"""Fixtures shared across clover_cli kanban tests."""

from __future__ import annotations

import pytest


@pytest.fixture
def all_assignees_spawnable(monkeypatch):
    """Pretend every assignee maps to a real Clover profile.

    Most dispatcher tests use synthetic assignees ("alice", "bob") that
    don't correspond to actual profile directories on disk. Without this
    patch, the dispatcher's profile-exists guard (PR #20105) routes
    those tasks into ``skipped_nonspawnable`` instead of spawning, which
    would break tests that assert spawn behavior.
    """
    from clover_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name: True)


@pytest.fixture(autouse=True)
def _suppress_concurrent_clover_gate(request, monkeypatch):
    """Default ``_detect_concurrent_clover_instances`` to ``[]`` for every test.

    The Windows update path now refuses to proceed when another
    ``clover.exe`` is detected (issue #26670). On a developer's Windows
    machine running the test suite via ``clover`` itself, this would
    flag the running agent as a concurrent instance and abort every
    ``cmd_update`` test. Tests that want to exercise the gate explicitly
    re-patch ``_detect_concurrent_clover_instances`` with their own
    return value — autouse here gives a clean default without touching
    the rest of the suite.

    Tests that need to call the REAL function (e.g. unit tests for the
    helper itself) opt out with ``@pytest.mark.real_concurrent_gate``.
    """
    if request.node.get_closest_marker("real_concurrent_gate"):
        return
    try:
        from clover_cli import main as _cli_main
    except Exception:
        return
    # raising=False: under pytest's per-test spawn isolation, a concurrent
    # xdist worker importing a module that transitively touches clover_cli.main
    # can briefly expose a partially-initialized module object here — one where
    # _detect_concurrent_clover_instances isn't defined yet. A bare setattr
    # would raise AttributeError and error the (unrelated) test. The attribute
    # always exists once main.py finishes importing, so a no-op when it's
    # transiently absent is the correct, race-free default.
    monkeypatch.setattr(
        _cli_main,
        "_detect_concurrent_clover_instances",
        lambda *_a, **_k: [],
        raising=False,
    )


@pytest.fixture(autouse=True)
def _nobody_is_working(monkeypatch):
    """``clover update`` asks the desktop app's host who is working; never the developer's real one."""
    import importlib

    # Not the package attribute: the updater's own module purge can leave that one stale.
    module = importlib.import_module("clover_cli.working_charms")
    monkeypatch.setattr(module, "working_charms", lambda: [])


@pytest.fixture(autouse=True)
def _no_real_fresh_cleanup_child(request, monkeypatch):
    """Never spawn the real fresh-process cleanup from unrelated update tests.

    The child would scan the REAL process table. Default it to "failed" so the
    pre-existing in-process path (which each test already mocks) is used.
    Tests in test_update_fresh_cleanup.py opt out via ``real_fresh_cleanup``.
    """
    if request.node.get_closest_marker("real_fresh_cleanup"):
        return
    from clover_cli import update_fresh_cleanup

    monkeypatch.setattr(
        update_fresh_cleanup, "run_in_fresh_process", lambda *a, **k: None
    )

"""Tests for the post-pull HEAD-movement gate in ``clover update``.

Issue #79678: a detached/pinned checkout can report "N new commit(s)"
against origin, run the ff-only merge successfully, and still sit on the
old commit afterward (the branch-switch step re-detaches to the raw SHA).
Before this guard ``clover update`` printed "✓ Code updated!" and
reinstalled deps + rebuilt the desktop app against the stale tree — no
error, no warning. The gate compares the pre-pull and post-pull HEAD SHA
and fails loudly when the update was a no-op.
"""

from types import SimpleNamespace

import pytest

from clover_cli import main as clover_main


def _make_head_moved_side_effect(pre_sha="abc123", post_sha="def456"):
    """Simulate git commands where HEAD advances from pre_sha to post_sha."""
    calls = {"n": 0}

    def side_effect(cmd, **kwargs):
        joined = " ".join(str(c) for c in cmd)

        # git rev-parse --abbrev-ref HEAD  (get current branch)
        if "rev-parse" in joined and "--abbrev-ref" in joined:
            return SimpleNamespace(returncode=0, stdout="main\n", stderr="")

        # git rev-list HEAD..origin/main --count  (behind count)
        if "rev-list" in joined:
            return SimpleNamespace(returncode=0, stdout="3\n", stderr="")

        # git rev-parse HEAD  — first call (pre-pull) returns pre_sha,
        # subsequent calls (post-pull) return post_sha.
        if joined.endswith("rev-parse HEAD"):
            if calls["n"] == 0:
                calls["n"] += 1
                return SimpleNamespace(returncode=0, stdout=f"{pre_sha}\n", stderr="")
            return SimpleNamespace(returncode=0, stdout=f"{post_sha}\n", stderr="")

        # Everything else (merge, checkout, etc.) succeeds quietly.
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return side_effect


def _make_head_pinned_side_effect(sha="abc123"):
    """Simulate a detached checkout pinned to ``sha``: HEAD never moves."""

    def side_effect(cmd, **kwargs):
        joined = " ".join(str(c) for c in cmd)

        if "rev-parse" in joined and "--abbrev-ref" in joined:
            return SimpleNamespace(returncode=0, stdout="HEAD\n", stderr="")

        if "rev-list" in joined:
            return SimpleNamespace(returncode=0, stdout="3\n", stderr="")

        if joined.endswith("rev-parse HEAD"):
            return SimpleNamespace(returncode=0, stdout=f"{sha}\n", stderr="")

        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return side_effect


def _patch_update_deps(monkeypatch, tmp_path, run_side_effect):
    """Patch the clover_cli.main helpers ``_cmd_update_impl`` touches.

    ``_m()`` in update_cmd.py lazily returns clover_cli.main, so patching
    attributes on that module is the canonical test surface (matches
    tests/clover_cli/test_cmd_update.py).
    """
    monkeypatch.setattr(clover_main.subprocess, "run", run_side_effect)
    monkeypatch.setattr(clover_main, "PROJECT_ROOT", tmp_path)
    (tmp_path / ".git").mkdir()  # pass the "is a git repo" gate
    monkeypatch.setattr(
        clover_main, "_resolve_update_branch", lambda args: "main"
    )
    monkeypatch.setattr(clover_main, "_is_windows", lambda: False)
    monkeypatch.setattr(
        clover_main, "_get_origin_url",
        lambda *a, **k: "",
    )
    monkeypatch.setattr(clover_main, "_is_fork", lambda *a, **k: False)
    monkeypatch.setattr(
        clover_main, "_stash_local_changes_if_needed", lambda *a, **k: None
    )
    monkeypatch.setattr(clover_main, "_clear_bytecode_cache", lambda *a, **k: 0)
    # Git is simulated: no source changed and no module should be refreshed.
    # A real purge evicts the gateway discovery stubs below, exposing the
    # restart/fleet phases to the host. The real purge has its own tests.
    monkeypatch.setattr(clover_main, "_purge_stale_clover_modules", lambda: None)
    monkeypatch.setattr(
        clover_main, "_record_bytecode_fingerprint", lambda *a, **k: None
    )
    monkeypatch.setattr(
        clover_main, "_run_pre_update_backup", lambda *a, **k: None
    )
    monkeypatch.setattr(
        clover_main, "_pause_windows_gateways_for_update", lambda: None
    )
    monkeypatch.setattr(
        clover_main, "_resume_windows_gateways_after_update", lambda *a, **k: None
    )
    # Short-circuit the long tail: dependency install + desktop build.
    monkeypatch.setattr(clover_main, "_write_update_incomplete_marker", lambda: None)
    monkeypatch.setattr(clover_main, "_clear_update_incomplete_marker", lambda: None)
    # Gateway restart path (called after a successful update).
    monkeypatch.setattr(clover_main, "_finish_dashboard_update_cleanup", lambda *a: None)
    # Keep the (now surfaced — #78574) gateway auto-restart phase away from
    # this machine's real gateways: discovery returns nothing, systemd is
    # unsupported, so the phase is a clean no-op for both snapshots.
    import clover_cli.gateway as clover_gateway

    monkeypatch.setattr(
        clover_gateway, "find_gateway_pids",
        lambda exclude_pids=None, all_profiles=False: []
    )
    monkeypatch.setattr(
        clover_gateway, "supports_systemd_services", lambda: False
    )
    monkeypatch.setattr(
        clover_gateway, "find_profile_gateway_processes", lambda *a, **k: []
    )


def test_windows_handoff_preserves_only_launching_shell(monkeypatch, tmp_path):
    import sys
    import psutil

    scripts = tmp_path / "venv" / "Scripts"
    scripts.mkdir(parents=True)
    monkeypatch.setattr(clover_main, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(clover_main, "_is_windows", lambda: True)
    monkeypatch.setattr(clover_main, "_venv_scripts_dir", lambda: scripts)
    shim = str(scripts / "clover.exe")
    monkeypatch.setattr(sys, "argv", [shim, "update"])
    (scripts / "python.exe").touch()
    shell = SimpleNamespace(pid=5336, name=lambda: "cmd.exe", create_time=lambda: 123.5)
    parents = [shell]
    monkeypatch.setattr(psutil, "Process", lambda *a: SimpleNamespace(parents=lambda: parents))
    children = []
    monkeypatch.setattr(clover_main.subprocess, "Popen", lambda cmd, **kw: children.append(kw))
    assert clover_main._reexec_dependency_sync_off_windows_shim()
    parents.clear()  # the shim has exited; psutil no longer sees the shell
    for key, value in children[0]["env"].items():
        if key.startswith("CLOVER_UPDATE_"):
            monkeypatch.setenv(key, value)
    def processes(attrs):
        return [SimpleNamespace(info=dict(pid=pid, exe="cmd.exe", name="cmd.exe",
                                          cmdline=["cmd", "/k", shim, "update"], create_time=birth))
                for pid, birth in [(5336, 123.5), (5337, 123.5)]]
    monkeypatch.setattr(psutil, "process_iter", processes)
    assert [h[0] for h in clover_main._detect_venv_python_processes()] == [5337]


@pytest.mark.parametrize("case", ["handoff", "before_pull", "after_pull", "before_install", "branch_stash"])
def test_windows_holder_transaction(case, monkeypatch, tmp_path, capsys):
    from clover_cli import windows_app_pause, managed_uv

    events = []
    git = _make_head_moved_side_effect()

    def run(cmd, **kwargs):
        if case == "branch_stash":
            if "--abbrev-ref" in cmd and "main" not in events:
                return SimpleNamespace(returncode=0, stdout="feature", stderr="")
            if "checkout" in cmd:
                events.append(cmd[-1])
        if "fetch" in cmd:
            events.append("fetch")
        if "merge" in cmd:
            events.append("pull")
        if "reset" in cmd:
            events.append(tuple(cmd[-3:]))
        return git(cmd, **kwargs)

    def holders():
        trigger = "fetch" if case == "before_pull" else "pull"
        if case in {"before_install", "branch_stash"}:
            trigger = "uv_ready"
        if case != "handoff" and trigger in events:
            return [(5337, "python.exe", "python -m clover_cli.main chat")]
        return []

    _patch_update_deps(monkeypatch, tmp_path, run)
    if case == "branch_stash":
        monkeypatch.setattr(clover_main, "_assess_parked_branch_switch", lambda *a: (True, ""))
        monkeypatch.setattr(clover_main, "_stash_local_changes_if_needed", lambda *a: "saved")
        monkeypatch.setattr(clover_main, "_restore_stashed_changes",
                            lambda git, cwd, ref, **kw: events.append(ref))
    monkeypatch.setattr(clover_main, "_is_windows", lambda: True)
    monkeypatch.setattr(windows_app_pause, "stop_for_update", lambda: None)
    monkeypatch.setattr(clover_main, "_detect_concurrent_clover_instances", lambda *a: [])
    monkeypatch.setattr(clover_main, "_detect_venv_python_processes", holders)
    monkeypatch.setattr(clover_main, "_detect_self_loaded_native_modules", lambda: [])
    monkeypatch.setattr(clover_main, "_windows_shim_in_process_chain", lambda: tmp_path / "clover.exe" if case == "handoff" else None)
    monkeypatch.setattr(clover_main, "_reexec_dependency_sync_off_windows_shim", lambda **kw: case == "handoff")
    monkeypatch.setattr(managed_uv, "update_managed_uv", lambda **kw: None)
    monkeypatch.setattr(managed_uv, "ensure_uv", lambda: events.append("uv_ready") or "uv")
    monkeypatch.setattr(clover_main, "_verify_core_dependencies_installed", lambda *a, **kw: pytest.fail("reached install"))
    monkeypatch.setattr(clover_main, "_install_python_dependencies_with_optional_fallback", lambda *a, **kw: pytest.fail("reached install"))
    with pytest.raises(SystemExit) as exit_info:
        clover_main._cmd_update_impl(SimpleNamespace(branch=None, yes=True), gateway_mode=False)
    assert exit_info.value.code == (0 if case == "handoff" else 2)
    assert "fetch" in events
    if case == "branch_stash":
        assert events[-3:] == [("reset", "--keep", "abc123"), "feature", "saved"]
        assert events.count("saved") == 1
    elif case in {"after_pull", "before_install"}:
        assert "pull" in events
        assert events[-1] == ("reset", "--keep", "abc123")
        assert "restored" in capsys.readouterr().out.lower()
    else:
        assert "pull" not in events


def test_mocked_update_retains_gateway_discovery(monkeypatch, tmp_path):
    """A simulated pull must retain the fixture's no-live-gateway boundary."""
    import sys
    import clover_cli.gateway as gateway

    _patch_update_deps(monkeypatch, tmp_path, _make_head_moved_side_effect())
    discovery = gateway.find_gateway_pids
    clover_main._purge_stale_clover_modules()
    assert sys.modules.get("clover_cli.gateway") is gateway, (
        "a mocked HEAD change must not discard the patched gateway module"
    )
    assert gateway.find_gateway_pids is discovery
    assert discovery(exclude_pids=set(), all_profiles=True) == []


@pytest.mark.parametrize("case", ["healthy", "install", "imports", "gateway"])
def test_windows_incoming_receipt(case, monkeypatch, tmp_path):
    import os
    import subprocess
    from clover_cli import update_cmd, update_receipt as receipt, windows_app_pause

    # The continuation normally exits the entire process after writing its receipt.
    monkeypatch.setattr(os, "_exit", lambda code: None)

    _patch_update_deps(monkeypatch, tmp_path, _make_head_moved_side_effect())
    monkeypatch.setenv(clover_main._UPDATE_REEXEC_ENV, "1")
    monkeypatch.setattr(clover_main, "_is_windows", lambda: True)
    monkeypatch.setattr(windows_app_pause, "stop_for_update", lambda: None)
    monkeypatch.setattr(clover_main, "_detect_venv_python_processes", lambda: [])
    monkeypatch.setattr(update_cmd, "_editable_install_is_current", lambda *a, **kw: False)
    monkeypatch.setattr(update_cmd, "_venv_core_imports_healthy", lambda: (case != "imports", ""))
    monkeypatch.setattr(update_cmd, "_validate_critical_modules_import", lambda *a: (True, "", ""))
    monkeypatch.setattr(clover_main, "_refresh_active_lazy_features", lambda *a, **kw: True)
    events = []
    token = {"resume_needed": True}
    monkeypatch.setattr(clover_main, "_adopt_handed_off_gateway_resume", lambda _: (token, True))
    begin = receipt.begin_update_receipt

    def adopt():
        begin()
        receipt._current.data["windows_dependency_handoff"] = {"state": "adopted", "resume_expected": True}

    def install(*args, **kwargs):
        events.append("install")
        if case == "install":
            raise subprocess.CalledProcessError(1, ["pip", "install"])

    def resume(value):
        events.append("resume")
        value["resume_needed"] = case == "gateway"

    monkeypatch.setattr(receipt, "begin_update_receipt", adopt)
    monkeypatch.setattr(clover_main, "_install_python_dependencies_with_optional_fallback", install)
    monkeypatch.setattr(clover_main, "_resume_windows_gateways_after_update", resume)
    try:
        clover_main.cmd_update(SimpleNamespace(branch=None, yes=True, force=False, force_venv=False))
    except SystemExit as exc:
        assert case != "healthy" and exc.code != 0
    assert events[0] == "install"
    result = receipt.read_latest_receipt()
    assert (result["outcome"] == "success") == (case == "healthy")
    if case != "install":
        assert "resume" in events
        assert result["windows_dependency_handoff"]["state"] == ("completed" if case == "healthy" else "incomplete")


def test_update_success_when_head_moves(monkeypatch, tmp_path, capsys):
    """When the pull advances HEAD, the update proceeds normally."""
    args = SimpleNamespace(branch=None, yes=False, force=False, force_venv=False)
    _patch_update_deps(monkeypatch, tmp_path, _make_head_moved_side_effect())

    clover_main.cmd_update(args)  # completes normally (no SystemExit)

    out = capsys.readouterr().out
    assert "✓ Code updated!" in out
    assert "Code did not move" not in out


def test_update_fails_loudly_when_head_pinned(monkeypatch, tmp_path, capsys):
    """A detached/pinned HEAD that never moves must fail loudly, not print
    '✓ Code updated!' against the stale tree."""
    args = SimpleNamespace(branch=None, yes=False, force=False, force_venv=False)
    _patch_update_deps(monkeypatch, tmp_path, _make_head_pinned_side_effect())

    with pytest.raises(SystemExit) as exc_info:
        clover_main.cmd_update(args)

    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "Code did not move" in out
    assert "✓ Code updated!" not in out
    assert "checkout main" in out

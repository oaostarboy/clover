"""Tests for tools/checkpoint_manager.py — CheckpointManager (v2 single-store)."""

import argparse
import json
import logging
import os
import shutil
import subprocess
import time
import zlib
import pytest
from pathlib import Path
from unittest.mock import patch

from tools.checkpoint_manager import (
    CheckpointManager,
    _shadow_repo_path,
    _init_store,
    _run_git,
    _git_env,
    _project_hash,
    _store_path,
    _ref_name,
    _project_meta_path,
    _touch_project,
    prune_checkpoints,
    maybe_auto_prune_checkpoints,
    store_status,
    clear_all,
    clear_legacy,
    nothing_restored,
)


# =========================================================================
# Fixtures
# =========================================================================

@pytest.fixture()
def work_dir(tmp_path):
    d = tmp_path / "project"
    d.mkdir()
    (d / "main.py").write_text("print('hello')\n")
    (d / "README.md").write_text("# Project\n")
    return d


@pytest.fixture()
def checkpoint_base(tmp_path):
    """Isolated checkpoint base — never writes to ~/.clover/."""
    return tmp_path / "checkpoints"


@pytest.fixture()
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("HOMEDRIVE", raising=False)
    monkeypatch.delenv("HOMEPATH", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


@pytest.fixture()
def mgr(work_dir, checkpoint_base, monkeypatch):
    monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", checkpoint_base)
    return CheckpointManager(enabled=True, max_snapshots=50)


@pytest.fixture()
def disabled_mgr(checkpoint_base, monkeypatch):
    monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", checkpoint_base)
    return CheckpointManager(enabled=False)


# =========================================================================
# Store path + project hash
# =========================================================================

class TestStorePath:
    def test_store_is_single_shared_path(self, work_dir, checkpoint_base, monkeypatch):
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", checkpoint_base)
        # All projects resolve to the same store.
        p1 = _shadow_repo_path(str(work_dir))
        p2 = _shadow_repo_path(str(work_dir.parent / "other"))
        assert p1 == p2 == _store_path(checkpoint_base)

    def test_project_hash_identifies_dir_and_expands_tilde(self, fake_home):
        project = fake_home / "project"
        project.mkdir()
        assert _project_hash(str(project)) == _project_hash(str(project))
        assert _project_hash(str(project)) != _project_hash(str(fake_home / "other"))
        # ~/project and its expanded form are the same project.
        assert _project_hash(f"~/{project.name}") == _project_hash(str(project))


# =========================================================================
# Store init + legacy migration
# =========================================================================

class TestStoreInit:
    def test_creates_git_store(self, work_dir, checkpoint_base, monkeypatch):
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", checkpoint_base)
        store = _store_path(checkpoint_base)
        err = _init_store(store, str(work_dir))
        assert err is None
        assert (store / "HEAD").exists()
        assert (store / "objects").exists()
        assert (store / "info" / "exclude").exists()
        assert "node_modules/" in (store / "info" / "exclude").read_text()
        # The project dir itself never becomes a git repo.
        assert not (work_dir / ".git").exists()
        # Idempotent.
        assert _init_store(store, str(work_dir)) is None

    def test_legacy_migration_archives_prev2_repos(
        self, checkpoint_base, work_dir,
    ):
        """Pre-v2 per-project shadow repos get moved into legacy-<ts>/."""
        base = checkpoint_base
        base.mkdir(parents=True)
        # Simulate a pre-v2 repo directly under base
        fake_repo = base / "deadbeefcafebabe"
        fake_repo.mkdir()
        (fake_repo / "HEAD").write_text("ref: refs/heads/main\n")
        (fake_repo / "CLOVER_WORKDIR").write_text(str(work_dir) + "\n")
        (fake_repo / "objects").mkdir()

        # Init store — should migrate the fake pre-v2 repo
        store = _store_path(base)
        err = _init_store(store, str(work_dir))
        assert err is None

        assert not fake_repo.exists()
        legacies = [p for p in base.iterdir() if p.name.startswith("legacy-")]
        assert len(legacies) == 1
        assert (legacies[0] / fake_repo.name).exists()
        assert (legacies[0] / fake_repo.name / "HEAD").exists()


# =========================================================================
# CheckpointManager — disabled
# =========================================================================

class TestDisabledManager:
    def test_disabled_manager_is_inert(self, disabled_mgr, work_dir):
        disabled_mgr.new_turn()
        assert disabled_mgr.ensure_checkpoint(str(work_dir)) is False


# =========================================================================
# CheckpointManager — taking checkpoints
# =========================================================================

class TestTakeCheckpoint:
    def test_first_checkpoint_dedups_and_skips_unsafe_dirs(self, mgr, work_dir):
        assert mgr.ensure_checkpoint(str(work_dir), "first") is True
        assert mgr.ensure_checkpoint(str(work_dir), "second") is False  # dedup'd
        # Never snapshot the filesystem root or the user's home.
        assert mgr.ensure_checkpoint("/", "root") is False
        assert mgr.ensure_checkpoint(str(Path.home()), "home") is False

    def test_new_turn_resets_dedup_but_needs_changes(self, mgr, work_dir):
        assert mgr.ensure_checkpoint(str(work_dir), "turn 1") is True
        mgr.new_turn()
        # Nothing changed on disk → no commit.
        assert mgr.ensure_checkpoint(str(work_dir), "no changes") is False
        mgr.new_turn()
        (work_dir / "main.py").write_text("print('modified')\n")
        assert mgr.ensure_checkpoint(str(work_dir), "turn 2") is True


# =========================================================================
# CheckpointManager — listing
# =========================================================================

class TestListCheckpoints:
    def test_list_reports_newest_first(self, mgr, work_dir):
        assert mgr.list_checkpoints(str(work_dir)) == []

        mgr.ensure_checkpoint(str(work_dir), "first")
        result = mgr.list_checkpoints(str(work_dir))
        assert len(result) == 1
        assert result[0]["reason"] == "first"
        assert "hash" in result[0]
        assert "short_hash" in result[0]
        assert "timestamp" in result[0]

        mgr.new_turn()
        (work_dir / "main.py").write_text("v2\n")
        mgr.ensure_checkpoint(str(work_dir), "second")
        mgr.new_turn()
        (work_dir / "main.py").write_text("v3\n")
        mgr.ensure_checkpoint(str(work_dir), "third")

        result = mgr.list_checkpoints(str(work_dir))
        assert len(result) == 3
        assert result[0]["reason"] == "third"
        assert result[2]["reason"] == "first"

    def test_projects_share_one_store_but_list_separately(
        self, mgr, checkpoint_base, tmp_path,
    ):
        """Two projects commit to the SAME shared store, isolated per project."""
        a = tmp_path / "proj-a"
        a.mkdir()
        (a / "f.py").write_text("a\n")
        b = tmp_path / "proj-b"
        b.mkdir()
        (b / "g.py").write_text("b\n")

        assert mgr.ensure_checkpoint(str(a), "A-1") is True
        mgr.new_turn()
        assert mgr.ensure_checkpoint(str(b), "B-1") is True

        # Exactly one store dir + two project metas.
        assert (checkpoint_base / "store" / "HEAD").exists()
        projects = checkpoint_base / "store" / "projects"
        assert (projects / f"{_project_hash(str(a))}.json").exists()
        assert (projects / f"{_project_hash(str(b))}.json").exists()

        # Listing one project doesn't leak the other's checkpoints.
        assert [c["reason"] for c in mgr.list_checkpoints(str(a))] == ["A-1"]
        assert [c["reason"] for c in mgr.list_checkpoints(str(b))] == ["B-1"]


# =========================================================================
# Pruning: max_snapshots actually enforced (v2 fix)
# =========================================================================

class TestRealPruning:
    def test_max_snapshots_trims_history(self, work_dir, checkpoint_base, monkeypatch):
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", checkpoint_base)
        # Tiny cap to test enforcement.
        m = CheckpointManager(enabled=True, max_snapshots=3)

        for i in range(6):
            (work_dir / "main.py").write_text(f"v{i}\n")
            m.new_turn()
            m.ensure_checkpoint(str(work_dir), f"step-{i}")

        cps = m.list_checkpoints(str(work_dir))
        assert len(cps) == 3
        reasons = [c["reason"] for c in cps]
        # Newest first — step-5, step-4, step-3
        assert reasons[0] == "step-5"
        assert reasons[-1] == "step-3"

    def test_max_file_size_mb_skips_large_files(
        self, tmp_path, checkpoint_base, monkeypatch,
    ):
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", checkpoint_base)
        wd = tmp_path / "proj"
        wd.mkdir()
        (wd / "small.py").write_text("tiny\n")
        big = wd / "weights.bin"
        big.write_bytes(b"\0" * (2 * 1024 * 1024))  # 2 MB

        m = CheckpointManager(enabled=True, max_snapshots=5, max_file_size_mb=1)
        assert m.ensure_checkpoint(str(wd), "initial") is True

        store = _store_path(checkpoint_base)
        ok, files, _ = _run_git(
            ["ls-tree", "-r", "--name-only", _ref_name(_project_hash(str(wd)))],
            store, str(wd),
        )
        assert ok
        names = set(files.splitlines())
        assert "small.py" in names
        assert "weights.bin" not in names  # filtered by size cap


# =========================================================================
# CheckpointManager — restoring
# =========================================================================

class TestRestore:
    def test_restore_unknown_hash_fails(self, mgr, work_dir):
        assert mgr.restore(str(work_dir), "abc123")["success"] is False  # no checkpoints
        mgr.ensure_checkpoint(str(work_dir), "initial")
        assert mgr.restore(str(work_dir), "deadbeef1234")["success"] is False

    def test_tilde_path_supports_diff_and_restore_flow(
        self, checkpoint_base, fake_home, monkeypatch,
    ):
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", checkpoint_base)
        m = CheckpointManager(enabled=True, max_snapshots=50)
        project = fake_home / "project"
        project.mkdir()
        file_path = project / "main.py"
        file_path.write_text("original\n")

        tilde = f"~/{project.name}"
        assert m.ensure_checkpoint(tilde, "initial") is True
        m.new_turn()

        file_path.write_text("changed\n")
        cps = m.list_checkpoints(str(project))
        assert len(cps) == 1
        diff_result = m.diff(tilde, cps[0]["hash"])
        assert diff_result["success"] is True
        assert "main.py" in diff_result["diff"]

        restore_result = m.restore(tilde, cps[0]["hash"])
        assert restore_result["success"] is True
        assert file_path.read_text() == "original\n"


class TestSafeRestore:
    """Safe restore: preserve user hand-edits, revert only Clover-authored changes.

    Inspired by Copilot CLI's /rewind, which "restores only the files Copilot
    changed, skipping any file whose contents no longer match what Copilot
    last wrote".
    """

    def _checkpoint(self, mgr, work_dir):
        assert mgr.ensure_checkpoint(str(work_dir), "initial") is True
        mgr.new_turn()
        cps = mgr.list_checkpoints(str(work_dir))
        assert cps
        return cps[0]["hash"]

    def test_safe_restore_skips_user_edited_file(self, mgr, work_dir):
        base = self._checkpoint(mgr, work_dir)

        # Clover writes main.py and records it in the ledger.
        (work_dir / "main.py").write_text("agent version\n")
        mgr.record_agent_write(str(work_dir / "main.py"))

        # The user then hand-edits README.md (Clover never wrote it).
        (work_dir / "README.md").write_text("user hand edit\n")

        result = mgr.restore(str(work_dir), base, safe=True)
        assert result["success"] is True
        # Clover-authored change reverted...
        assert (work_dir / "main.py").read_text() == "print('hello')\n"
        # ...user's hand edit preserved.
        assert (work_dir / "README.md").read_text() == "user hand edit\n"
        assert "README.md" in result["skipped_user_edits"]
        assert "main.py" in result["restored_files"]

    def test_safe_restore_skips_file_user_edited_after_agent(self, mgr, work_dir):
        base = self._checkpoint(mgr, work_dir)

        # Clover writes the file, then the user modifies it afterwards.
        (work_dir / "main.py").write_text("agent version\n")
        mgr.record_agent_write(str(work_dir / "main.py"))
        (work_dir / "main.py").write_text("user tweaked the agent's file\n")

        result = mgr.restore(str(work_dir), base, safe=True)
        assert result["success"] is True
        # Content no longer matches what Clover last wrote → preserved.
        assert (work_dir / "main.py").read_text() == "user tweaked the agent's file\n"
        assert "main.py" in result["skipped_user_edits"]

    def test_safe_restore_restores_agent_deleted_file(self, mgr, work_dir):
        base = self._checkpoint(mgr, work_dir)

        (work_dir / "main.py").write_text("agent version\n")
        mgr.record_agent_write(str(work_dir / "main.py"))
        (work_dir / "main.py").unlink()

        result = mgr.restore(str(work_dir), base, safe=True)
        assert result["success"] is True
        assert (work_dir / "main.py").read_text() == "print('hello')\n"

    def test_safe_restore_falls_back_to_full_when_no_ledger(self, mgr, work_dir):
        """Empty ledger (pre-existing stores) → classic full restore."""
        base = self._checkpoint(mgr, work_dir)
        (work_dir / "main.py").write_text("changed without ledger\n")

        result = mgr.restore(str(work_dir), base, safe=True)
        assert result["success"] is True
        assert (work_dir / "main.py").read_text() == "print('hello')\n"
        # Fallback path: no per-file classification in the result.
        assert "skipped_user_edits" not in result

    def test_safe_restore_removes_agent_created_file_keeps_user_edit(self, mgr, work_dir):
        base = self._checkpoint(mgr, work_dir)

        # Clover creates a brand-new file after the checkpoint...
        (work_dir / "agent.txt").write_text("agent file\n")
        mgr.record_agent_write(str(work_dir / "agent.txt"))
        # ...and the user hand-edits an existing one.
        (work_dir / "README.md").write_text("user edit\n")

        result = mgr.restore(str(work_dir), base, safe=True)
        assert result["success"] is True
        # User edit preserved; Clover-created file removed (not in checkpoint).
        assert (work_dir / "README.md").read_text() == "user edit\n"
        assert not (work_dir / "agent.txt").exists()
        assert "README.md" in result["skipped_user_edits"]
        assert "agent.txt" in result["restored_files"]

    # -- size-capped files -------------------------------------------------
    #
    # ``max_file_size_mb`` keeps generated assets out of a checkpoint
    # (test_max_file_size_mb_skips_large_files). Safe restore then sees such a
    # file as "changed since the checkpoint and absent from it" — the same
    # shape as a file Clover created — and the delete branch treats absence as
    # proof of authorship. For a capped file that is wrong: no checkpoint holds
    # a copy, so deleting it destroys the only one.

    @staticmethod
    def _capped_mgr(checkpoint_base, monkeypatch, cap_mb=1):
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", checkpoint_base)
        return CheckpointManager(enabled=True, max_snapshots=50, max_file_size_mb=cap_mb)

    def test_safe_restore_keeps_an_oversize_file_the_cap_excluded(
        self, work_dir, checkpoint_base, monkeypatch,
    ):
        """The file is in no checkpoint, so deleting it is unrecoverable."""
        m = self._capped_mgr(checkpoint_base, monkeypatch)
        corpus = work_dir / "corpus.jsonl"
        corpus.write_bytes(b"original\n" + b"x" * (2 * 1024 * 1024))
        base = self._checkpoint(m, work_dir)

        corpus.write_bytes(b"agent appended\n" + b"y" * (2 * 1024 * 1024))
        m.record_agent_write(str(corpus))

        result = m.restore(str(work_dir), base, safe=True)

        assert result["success"] is True
        assert corpus.exists(), "safe restore deleted a file no checkpoint holds"
        assert corpus.read_bytes().startswith(b"agent appended")
        assert "corpus.jsonl" in result.get("skipped_oversize", [])

    def test_safe_restore_does_not_report_a_kept_file_as_restored(
        self, work_dir, checkpoint_base, monkeypatch,
    ):
        """Misreporting is what made the loss silent — the user was told
        "Restored" for a path that had just been unlinked."""
        m = self._capped_mgr(checkpoint_base, monkeypatch)
        corpus = work_dir / "corpus.jsonl"
        corpus.write_bytes(b"o" * (2 * 1024 * 1024))
        base = self._checkpoint(m, work_dir)

        corpus.write_bytes(b"a" * (2 * 1024 * 1024))
        m.record_agent_write(str(corpus))
        (work_dir / "main.py").write_text("agent version\n")
        m.record_agent_write(str(work_dir / "main.py"))

        result = m.restore(str(work_dir), base, safe=True)

        assert result["restored_files"] == ["main.py"]
        assert (work_dir / "main.py").read_text() == "print('hello')\n"

    def test_safe_restore_preserves_agent_file_that_grew_past_the_cap(
        self, work_dir, checkpoint_base, monkeypatch,
    ):
        """Universal invariant (N1): no backup of the current bytes -> never overwrite.

        Even when the agent wrote the bloated file (it is in the ledger) and
        an older small version exists in the target checkpoint, the pre-rollback
        backup drops the oversize file. Overwriting it would permanently destroy
        the current bytes with no safety copy, so safe restore must preserve it
        and report it in ``skipped_oversize``.
        """
        m = self._capped_mgr(checkpoint_base, monkeypatch)
        grew = work_dir / "grew.txt"
        grew.write_text("precious original\n")
        base = self._checkpoint(m, work_dir)

        bloated = b"agent bloated it\n" + b"b" * (2 * 1024 * 1024)
        grew.write_bytes(bloated)
        m.record_agent_write(str(grew))

        result = m.restore(str(work_dir), base, safe=True)

        assert result["success"] is True
        assert grew.read_bytes() == bloated
        assert "grew.txt" not in result["restored_files"]
        assert "grew.txt" in result.get("skipped_oversize", [])

    def test_the_cap_boundary_is_the_same_on_both_sides_of_the_round_trip(
        self, work_dir, checkpoint_base, monkeypatch,
    ):
        """One threshold, checked from both ends.

        The checkpoint decides what to store and safe restore decides what may
        be deleted, and the safety of the pair rests on the two agreeing. A file
        at exactly the cap is stored (the test is strictly greater-than), so it
        must revert; one byte more is excluded, so it must be kept. Were the
        checkpoint side to drift to ``>=`` while restore kept ``>``, the at-cap
        file would be stored nowhere and recognised as capped nowhere — the
        exact gap that deletes it — and this fails.
        """
        cap = 1024 * 1024
        m = self._capped_mgr(checkpoint_base, monkeypatch, cap_mb=1)

        at_cap = work_dir / "at_cap.bin"
        over_cap = work_dir / "over_cap.bin"
        at_cap.write_bytes(b"o" * cap)
        over_cap.write_bytes(b"o" * (cap + 1))
        base = self._checkpoint(m, work_dir)

        at_cap.write_bytes(b"a" * cap)
        over_cap.write_bytes(b"a" * (cap + 1))
        m.record_agent_write(str(at_cap))
        m.record_agent_write(str(over_cap))

        result = m.restore(str(work_dir), base, safe=True)

        assert result["success"] is True
        # Stored, therefore recoverable, therefore reverted.
        assert at_cap.read_bytes() == b"o" * cap
        assert "at_cap.bin" in result["restored_files"]
        assert "at_cap.bin" not in result.get("skipped_oversize", [])
        # Never stored, therefore unrecoverable, therefore left alone.
        assert over_cap.read_bytes() == b"a" * (cap + 1)
        assert "over_cap.bin" in result.get("skipped_oversize", [])
        assert "over_cap.bin" not in result["restored_files"]

    def test_safe_restore_still_deletes_a_small_agent_created_file(
        self, work_dir, checkpoint_base, monkeypatch,
    ):
        """The delete branch keeps working for the case it was written for."""
        m = self._capped_mgr(checkpoint_base, monkeypatch)
        base = self._checkpoint(m, work_dir)

        scratch = work_dir / "scratch.txt"
        scratch.write_text("agent scratch\n")
        m.record_agent_write(str(scratch))

        result = m.restore(str(work_dir), base, safe=True)

        assert not scratch.exists()
        assert "scratch.txt" in result["restored_files"]
        assert result["skipped_oversize"] == []
        assert "failed_deletes" not in result

    def test_safe_restore_does_not_report_a_failed_delete_as_restored(
        self, mgr, work_dir, monkeypatch,
    ):
        """A delete_target whose unlink fails stays on disk — reporting it in
        restored_files is the same silent misreport the oversize fix closed."""
        base = self._checkpoint(mgr, work_dir)

        stubborn = work_dir / "stubborn.txt"
        stubborn.write_text("agent scratch\n")
        mgr.record_agent_write(str(stubborn))

        import pathlib

        real_unlink = pathlib.Path.unlink

        def failing_unlink(self, *args, **kwargs):
            if self.name == "stubborn.txt":
                raise OSError(13, "Permission denied")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(pathlib.Path, "unlink", failing_unlink)
        result = mgr.restore(str(work_dir), base, safe=True)

        assert result["success"] is True
        assert stubborn.exists()
        assert "stubborn.txt" not in result["restored_files"]
        assert result["failed_deletes"] == ["stubborn.txt"]

    def test_unsafe_restore_overwrites_everything(self, mgr, work_dir):
        base = self._checkpoint(mgr, work_dir)
        (work_dir / "main.py").write_text("agent version\n")
        mgr.record_agent_write(str(work_dir / "main.py"))
        (work_dir / "README.md").write_text("user hand edit\n")

        result = mgr.restore(str(work_dir), base, safe=False)
        assert result["success"] is True
        assert (work_dir / "main.py").read_text() == "print('hello')\n"
        assert (work_dir / "README.md").read_text() == "# Project\n"

    def test_record_agent_write_disabled_manager_noop(self, checkpoint_base, work_dir, monkeypatch):
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", checkpoint_base)
        m = CheckpointManager(enabled=False)
        m.record_agent_write(str(work_dir / "main.py"))  # must not raise
        assert not (checkpoint_base / "store").exists()


# =========================================================================
# CheckpointManager — working dir resolution
# =========================================================================

class TestWorkingDirResolution:
    def test_resolves_project_root_markers(self, tmp_path, fake_home):
        m = CheckpointManager(enabled=True)

        git_proj = tmp_path / "myproject"
        (git_proj / "src").mkdir(parents=True)
        (git_proj / ".git").mkdir()
        (git_proj / "src" / "main.py").write_text("x\n")
        assert m.get_working_dir_for_path(
            str(git_proj / "src" / "main.py")
        ) == str(git_proj)

        # pyproject.toml marker, reached through a ~ path.
        py_proj = fake_home / "pyproj"
        (py_proj / "src").mkdir(parents=True)
        (py_proj / "pyproject.toml").write_text("[project]\n")
        (py_proj / "src" / "file.py").write_text("x\n")
        assert m.get_working_dir_for_path(
            f"~/{py_proj.name}/src/file.py"
        ) == str(py_proj)

    def test_falls_back_to_parent(self, tmp_path, monkeypatch):
        m = CheckpointManager(enabled=True)
        filepath = tmp_path / "random" / "file.py"
        filepath.parent.mkdir(parents=True)
        filepath.write_text("x\n")

        import pathlib as _pl
        _real_exists = _pl.Path.exists

        def _guarded_exists(self):
            s = str(self)
            stop = str(tmp_path)
            if not s.startswith(stop) and any(
                s.endswith("/" + m) or s == "/" + m
                for m in (".git", "pyproject.toml", "package.json",
                          "Cargo.toml", "go.mod", "Makefile", "pom.xml",
                          ".hg", "Gemfile")
            ):
                return False
            return _real_exists(self)

        monkeypatch.setattr(_pl.Path, "exists", _guarded_exists)
        assert m.get_working_dir_for_path(str(filepath)) == str(filepath.parent)


# =========================================================================
# Git env isolation
# =========================================================================

class TestGitEnvIsolation:
    def test_env_pins_store_worktree_and_ignores_ambient_git_state(
        self, fake_home, tmp_path, monkeypatch,
    ):
        store = tmp_path / "store"
        work = tmp_path / "work"

        monkeypatch.setenv("GIT_INDEX_FILE", "/some/index")
        env = _git_env(store, str(work))
        assert env["GIT_DIR"] == str(store)
        assert env["GIT_WORK_TREE"] == str(work.resolve())
        # An ambient index must never leak in.
        assert "GIT_INDEX_FILE" not in env
        # Global/system git config is neutralised (no user hooks, no gpgsign).
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert env["GIT_CONFIG_SYSTEM"] == os.devnull
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"

        env = _git_env(
            store, str(work), index_file=store / "indexes" / "abc",
        )
        assert env["GIT_INDEX_FILE"].endswith("indexes/abc")

        # ~ in the work tree is expanded.
        tilde_work = fake_home / "work"
        tilde_work.mkdir()
        env = _git_env(store, f"~/{tilde_work.name}")
        assert env["GIT_WORK_TREE"] == str(tilde_work.resolve())


# =========================================================================
# Error resilience
# =========================================================================

class TestErrorResilience:
    def test_run_git_allows_expected_nonzero_without_error_log(
        self, tmp_path, caplog,
    ):
        work = tmp_path / "work"
        work.mkdir()
        completed = subprocess.CompletedProcess(
            args=["git", "diff", "--cached", "--quiet"],
            returncode=1, stdout="", stderr="",
        )
        with patch("tools.checkpoint_manager.subprocess.run", return_value=completed):
            with caplog.at_level(logging.ERROR, logger="tools.checkpoint_manager"):
                ok, stdout, stderr = _run_git(
                    ["diff", "--cached", "--quiet"],
                    tmp_path / "store", str(work),
                    allowed_returncodes={1},
                )
        assert ok is False
        assert stdout == ""
        assert not caplog.records


    def test_checkpoint_failures_never_raise(self, mgr, work_dir, monkeypatch):
        def broken_run_git(*args, **kwargs):
            raise OSError("git exploded")
        monkeypatch.setattr("tools.checkpoint_manager._run_git", broken_run_git)
        assert mgr.ensure_checkpoint(str(work_dir), "test") is False

        # ...and when git isn't installed at all.
        monkeypatch.setattr("shutil.which", lambda x: None)
        mgr._git_available = None
        assert mgr.ensure_checkpoint(str(work_dir), "test") is False


class TestTouchProjectMalformedMeta:
    """_touch_project must not raise when the project metadata file is corrupted.

    The try/except in _touch_project only catches ``(OSError, ValueError)``.
    When ``json.load`` succeeds but returns a non-dict (e.g. a list ``[]``,
    ``null``, or a scalar), the subsequent ``meta["workdir"] = ...`` raises
    ``TypeError: list indices must be integers…``.  This TypeError propagates
    uncaught out of ``_touch_project`` and up through ``_take`` into
    ``ensure_checkpoint``, where it is swallowed by the broad ``except
    Exception`` safety net — but the effect is that the checkpoint is silently
    skipped for the entire session.

    Fix: add ``if not isinstance(meta, dict): meta = {}`` after parsing,
    mirroring the same guard already present in ``_list_projects``.
    """

    def test_non_dict_meta_does_not_raise(self, tmp_path):
        store = tmp_path / "store"
        workdir = str(tmp_path / "project")
        _init_store(store, workdir)

        dir_hash = _project_hash(workdir)
        meta_path = _project_meta_path(store, dir_hash)
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text("[]", encoding="utf-8")

        # Must not raise TypeError
        _touch_project(store, workdir)

        # Metadata file should now be a valid dict with last_touch updated
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        assert "last_touch" in data
        assert "workdir" in data


# =========================================================================
# Security / input validation
# =========================================================================

class TestSecurity:
    def test_restore_rejects_argument_injection(self, mgr, work_dir):
        mgr.ensure_checkpoint(str(work_dir), "initial")
        result = mgr.restore(str(work_dir), "--patch")
        assert result["success"] is False
        assert "Invalid commit hash" in result["error"]
        assert "must not start with '-'" in result["error"]

        result = mgr.restore(str(work_dir), "-p")
        assert result["success"] is False
        assert "Invalid commit hash" in result["error"]

    def test_restore_rejects_invalid_hex_chars(self, mgr, work_dir):
        mgr.ensure_checkpoint(str(work_dir), "initial")
        result = mgr.restore(str(work_dir), "abc; rm -rf /")
        assert result["success"] is False
        assert "expected 4-64 hex characters" in result["error"]

        result = mgr.diff(str(work_dir), "abc&def")
        assert result["success"] is False
        assert "expected 4-64 hex characters" in result["error"]

    def test_restore_file_path_confined_to_working_dir(self, mgr, work_dir):
        mgr.ensure_checkpoint(str(work_dir), "initial")
        cps = mgr.list_checkpoints(str(work_dir))
        target_hash = cps[0]["hash"]

        result = mgr.restore(str(work_dir), target_hash, file_path="/etc/passwd")
        assert result["success"] is False
        assert "got absolute path" in result["error"]

        result = mgr.restore(str(work_dir), target_hash, file_path="../outside_file.txt")
        assert result["success"] is False
        assert "escapes the working directory" in result["error"]

        # Relative paths inside the working dir are accepted, nested included.
        result = mgr.restore(str(work_dir), target_hash, file_path="main.py")
        assert result["success"] is True

        (work_dir / "subdir").mkdir()
        (work_dir / "subdir" / "test.txt").write_text("hello")
        mgr.new_turn()
        mgr.ensure_checkpoint(str(work_dir), "second")
        cps = mgr.list_checkpoints(str(work_dir))
        result = mgr.restore(str(work_dir), cps[0]["hash"], file_path="subdir/test.txt")
        assert result["success"] is True


# =========================================================================
# GPG / global git config isolation
# =========================================================================

class TestGpgIsolation:
    def test_init_disables_commit_and_tag_signing(
        self, work_dir, checkpoint_base, monkeypatch,
    ):
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", checkpoint_base)
        store = _store_path(checkpoint_base)
        _init_store(store, str(work_dir))
        for key in ("commit.gpgsign", "tag.gpgSign"):
            result = subprocess.run(
                ["git", "config", "--file", str(store / "config"), "--get", key],
                capture_output=True, text=True,
            )
            assert result.stdout.strip() == "false", key

    def test_checkpoint_works_with_global_gpgsign_and_broken_gpg(
        self, work_dir, checkpoint_base, monkeypatch, tmp_path,
    ):
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", checkpoint_base)
        fake_home = tmp_path / "fake_home"
        fake_home.mkdir()
        (fake_home / ".gitconfig").write_text(
            "[user]\n    email = real@user.com\n    name = Real User\n"
            "[commit]\n    gpgsign = true\n"
            "[tag]\n    gpgSign = true\n"
            "[gpg]\n    program = /nonexistent/fake-gpg-binary\n"
        )
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.delenv("GPG_TTY", raising=False)
        monkeypatch.delenv("DISPLAY", raising=False)

        m = CheckpointManager(enabled=True)
        assert m.ensure_checkpoint(str(work_dir), reason="with-global-gpgsign") is True
        assert len(m.list_checkpoints(str(work_dir))) == 1


# =========================================================================
# prune_checkpoints + maybe_auto_prune_checkpoints
# =========================================================================

def _seed_legacy_repo(base: Path, name: str, workdir: Path, mtime: float = None) -> Path:
    """Create a minimal pre-v2 shadow repo directly under base."""
    shadow = base / name
    shadow.mkdir(parents=True)
    (shadow / "HEAD").write_text("ref: refs/heads/main\n")
    (shadow / "CLOVER_WORKDIR").write_text(str(workdir) + "\n")
    (shadow / "info").mkdir()
    (shadow / "info" / "exclude").write_text("node_modules/\n")
    if mtime is not None:
        for p in shadow.rglob("*"):
            os.utime(p, (mtime, mtime))
        os.utime(shadow, (mtime, mtime))
    return shadow


class TestPruneCheckpointsLegacy:
    """Backwards-compat: prune still handles pre-v2 per-project shadow repos."""

    def test_deletes_orphan_when_workdir_missing(self, tmp_path):
        base = tmp_path / "checkpoints"
        alive_work = tmp_path / "alive"
        alive_work.mkdir()
        alive_repo = _seed_legacy_repo(base, "aaaa" * 4, alive_work)
        orphan_repo = _seed_legacy_repo(base, "bbbb" * 4, tmp_path / "was-deleted")

        result = prune_checkpoints(retention_days=0, checkpoint_base=base)

        assert result["scanned"] == 2
        assert result["deleted_orphan"] == 1
        assert result["deleted_stale"] == 0
        assert alive_repo.exists()
        assert not orphan_repo.exists()


    def test_noop_cases_delete_nothing(self, tmp_path):
        # Missing base.
        result = prune_checkpoints(checkpoint_base=tmp_path / "does-not-exist")
        assert result["scanned"] == 0
        assert result["deleted_orphan"] == 0

        base = tmp_path / "checkpoints"
        orphan = _seed_legacy_repo(base, "ffff" * 4, tmp_path / "gone")
        (base / "garbage-dir").mkdir()
        (base / "garbage-dir" / "random.txt").write_text("hi")

        # delete_orphans=False keeps orphans; non-shadow dirs aren't even scanned.
        result = prune_checkpoints(
            retention_days=0, delete_orphans=False, checkpoint_base=base,
        )
        assert result["scanned"] == 1
        assert result["deleted_orphan"] == 0
        assert orphan.exists()
        assert (base / "garbage-dir").exists()


class TestPruneCheckpointsV2:
    """v2 pruning walks the shared store's projects/ metadata."""

    def test_deletes_orphan_project_entry(self, tmp_path, monkeypatch):
        base = tmp_path / "checkpoints"
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", base)

        alive = tmp_path / "alive"
        alive.mkdir()
        (alive / "f").write_text("a")
        gone = tmp_path / "was-gone"
        gone.mkdir()
        (gone / "g").write_text("b")

        m = CheckpointManager(enabled=True)
        assert m.ensure_checkpoint(str(alive), "alive") is True
        m.new_turn()
        assert m.ensure_checkpoint(str(gone), "gone") is True

        # Simulate deletion of "gone"
        shutil.rmtree(gone)

        result = prune_checkpoints(retention_days=0, checkpoint_base=base)

        assert result["deleted_orphan"] >= 1
        # Alive project survives
        alive_hash = _project_hash(str(alive))
        assert (base / "store" / "projects" / f"{alive_hash}.json").exists()
        # Gone project metadata wiped
        gone_hash = _project_hash(str(gone))
        assert not (base / "store" / "projects" / f"{gone_hash}.json").exists()

    def test_retention_prunes_stale_projects_and_legacy_archives(
        self, tmp_path, monkeypatch,
    ):
        base = tmp_path / "checkpoints"
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", base)

        fresh = tmp_path / "fresh"
        fresh.mkdir()
        (fresh / "f").write_text("f")
        stale = tmp_path / "stale"
        stale.mkdir()
        (stale / "s").write_text("s")

        m = CheckpointManager(enabled=True)
        m.ensure_checkpoint(str(fresh), "fresh")
        m.new_turn()
        m.ensure_checkpoint(str(stale), "stale")

        # Backdate stale's last_touch to 60 days ago
        stale_hash = _project_hash(str(stale))
        meta_path = base / "store" / "projects" / f"{stale_hash}.json"
        meta = json.loads(meta_path.read_text())
        meta["last_touch"] = time.time() - 60 * 86400
        meta_path.write_text(json.dumps(meta))

        # A legacy-<ts>/ archive older than retention is wiped too.
        old_legacy = base / "legacy-20200101-000000"
        old_legacy.mkdir()
        (old_legacy / "junk").write_bytes(b"x" * 1000)
        old = time.time() - 60 * 86400
        for p in old_legacy.rglob("*"):
            os.utime(p, (old, old))
        os.utime(old_legacy, (old, old))

        result = prune_checkpoints(
            retention_days=30, delete_orphans=False, checkpoint_base=base,
        )

        assert result["deleted_stale"] >= 2
        fresh_hash = _project_hash(str(fresh))
        assert (base / "store" / "projects" / f"{fresh_hash}.json").exists()
        assert not meta_path.exists()
        assert not old_legacy.exists()


class TestPruneCheckpointsOrphanAllowlist:
    """P1 fix on PR #69141: the confirmation preview must bind to exactly
    what gets deleted. A project that only becomes orphaned *after* the
    preview was built (e.g. its workdir vanishes while a human is answering
    the y/N prompt) must survive a rescan-based prune unless its identity
    was in the previewed/approved set.
    """

    def test_v2_allowlist_restricts_deletion_to_approved_hash(self, tmp_path, monkeypatch):
        base = tmp_path / "checkpoints"
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", base)

        previewed = tmp_path / "previewed-gone"
        previewed.mkdir()
        (previewed / "f").write_text("a")
        newly_gone = tmp_path / "newly-gone"
        newly_gone.mkdir()
        (newly_gone / "f").write_text("b")

        m = CheckpointManager(enabled=True)
        assert m.ensure_checkpoint(str(previewed), "previewed") is True
        m.new_turn()
        assert m.ensure_checkpoint(str(newly_gone), "newly-gone") is True

        shutil.rmtree(previewed)
        shutil.rmtree(newly_gone)

        previewed_hash = _project_hash(str(previewed))
        newly_gone_hash = _project_hash(str(newly_gone))

        result = prune_checkpoints(
            retention_days=0, checkpoint_base=base,
            orphan_allowlist={previewed_hash},
        )

        assert result["deleted_orphan"] == 1
        assert not (base / "store" / "projects" / f"{previewed_hash}.json").exists()
        # Not in the allowlist -> survives this prune even though it is orphaned.
        assert (base / "store" / "projects" / f"{newly_gone_hash}.json").exists()

    def test_pre_v2_allowlist_restricts_deletion_to_approved_path(self, tmp_path):
        base = tmp_path / "checkpoints"
        previewed_repo = _seed_legacy_repo(base, "aaaa" * 4, tmp_path / "previewed-gone")
        newly_gone_repo = _seed_legacy_repo(base, "bbbb" * 4, tmp_path / "newly-gone")

        result = prune_checkpoints(
            retention_days=0, checkpoint_base=base,
            orphan_allowlist={str(previewed_repo)},
        )

        assert result["deleted_orphan"] == 1
        assert not previewed_repo.exists()
        assert newly_gone_repo.exists()

    def test_end_to_end_timing_change_during_confirmation_prompt(self, tmp_path, monkeypatch):
        """Reproduces the exact PR #69141 review scenario end-to-end through
        `clover checkpoints prune`: the preview shows one pre-v2 orphan; a
        second project's workdir is removed by the input() callback while
        the human is "answering" the prompt. Only the previewed orphan may
        be deleted.
        """
        import clover_cli.checkpoints as checkpoints_cli

        base = tmp_path / "checkpoints"
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", base)

        previewed_work = tmp_path / "was-deleted-before-preview"
        still_alive_work = tmp_path / "still-alive-during-preview"
        still_alive_work.mkdir()
        _seed_legacy_repo(base, "eeee" * 4, previewed_work)
        second_repo = _seed_legacy_repo(base, "ffff" * 4, still_alive_work)

        def _confirm_and_go_stale(_prompt):
            # Simulate the workdir disappearing after the preview was shown
            # but before the human's answer is processed.
            shutil.rmtree(still_alive_work)
            return "y"

        monkeypatch.setattr("builtins.input", _confirm_and_go_stale)

        args = argparse.Namespace(
            retention_days=0, max_size_mb=0, keep_orphans=False, force=False,
        )
        rc = checkpoints_cli.cmd_prune(args)

        assert rc == 0
        # The orphan shown in the preview is gone.
        assert not (base / ("eeee" * 4)).exists()
        # The one that only went orphan mid-confirmation must survive.
        assert second_repo.exists()


class TestMaybeAutoPruneCheckpoints:
    def test_prunes_once_then_skips_within_interval(self, tmp_path):
        base = tmp_path / "checkpoints"
        base.mkdir()
        # A corrupt marker is treated as "no prior run".
        (base / ".last_prune").write_text("not-a-timestamp")
        _seed_legacy_repo(base, "0000" * 4, tmp_path / "gone")

        out = maybe_auto_prune_checkpoints(
            checkpoint_base=base, min_interval_hours=24,
        )
        assert out["skipped"] is False
        assert out["result"]["deleted_orphan"] == 1
        assert (base / ".last_prune").exists()

        _seed_legacy_repo(base, "2222" * 4, tmp_path / "also-gone")
        second = maybe_auto_prune_checkpoints(
            checkpoint_base=base, min_interval_hours=24,
        )
        assert second["skipped"] is True
        assert (base / ("2222" * 4)).exists()


# =========================================================================
# store_status / clear_all / clear_legacy
# =========================================================================

class TestStoreStatus:
    def test_reports_projects_and_legacy(self, tmp_path, monkeypatch, work_dir):
        base = tmp_path / "checkpoints"
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", base)

        m = CheckpointManager(enabled=True)
        m.ensure_checkpoint(str(work_dir), "initial")

        # Add a legacy archive dir manually
        legacy = base / "legacy-20200101-000000"
        legacy.mkdir()
        (legacy / "junk").write_bytes(b"x" * 100)

        info = store_status()
        assert info["project_count"] == 1
        assert info["projects"][0]["workdir"] == str(work_dir.resolve())
        assert info["projects"][0]["commits"] >= 1
        assert info["projects"][0]["exists"] is True
        assert len(info["legacy_archives"]) == 1
        assert info["legacy_archives"][0]["size_bytes"] >= 100


class TestClearFunctions:
    def test_clear_all_wipes_base_then_is_a_noop(self, tmp_path, monkeypatch, work_dir):
        base = tmp_path / "checkpoints"
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", base)
        m = CheckpointManager(enabled=True)
        m.ensure_checkpoint(str(work_dir), "initial")
        assert base.exists()

        result = clear_all()
        assert result["deleted"] is True
        assert result["bytes_freed"] > 0
        assert not base.exists()

        # Second call on a now-missing base is a no-op, not an error.
        result = clear_all()
        assert result["deleted"] is False
        assert result["bytes_freed"] == 0

    def test_clear_legacy_only_removes_legacy_dirs(
        self, tmp_path, monkeypatch, work_dir,
    ):
        base = tmp_path / "checkpoints"
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", base)
        m = CheckpointManager(enabled=True)
        m.ensure_checkpoint(str(work_dir), "initial")

        legacy = base / "legacy-20200101-000000"
        legacy.mkdir()
        (legacy / "junk").write_bytes(b"x" * 1000)

        result = clear_legacy()
        assert result["deleted"] == 1
        assert result["bytes_freed"] >= 1000
        assert not legacy.exists()
        # Store preserved
        assert (base / "store" / "HEAD").exists()


# =========================================================================
# Orphan pruning must not act on an unreachable volume
# =========================================================================

class TestOrphanPruneRequiresObservableDeletion:
    """A missing workdir is ambiguous: deleted, or just not mounted right now.

    Orphan pruning deletes a project's whole checkpoint history and runs
    unattended at startup (``maybe_auto_prune_checkpoints`` from the CLI and
    the gateway), so it must only fire when the deletion is something we
    actually observed — the parent directory present, the project gone. An
    unplugged drive, a share behind a downed VPN, or a bind-mount absent from
    this container must not cost the user their restore points.
    """

    def _project_with_history(self, work_dir, checkpoint_base, monkeypatch):
        monkeypatch.setattr(
            "tools.checkpoint_manager.CHECKPOINT_BASE", checkpoint_base
        )
        m = CheckpointManager(enabled=True, max_snapshots=10)
        m.ensure_checkpoint(str(work_dir), "initial")
        return m

    def _history_survives(self, checkpoint_base, work_dir):
        store = _store_path(checkpoint_base)
        return _project_meta_path(
            store, _project_hash(str(work_dir))
        ).exists()

    def test_absent_workdir_without_deletion_evidence_keeps_history(
        self, tmp_path, checkpoint_base, monkeypatch,
    ):
        """Two unmount shapes, both ambiguous → both keep their history.

        1. The whole mount disappears (parent missing too).
        2. The mount point outlives the volume as an empty dir — the classic
           static layout (fstab entry, container bind-mount) does not remove
           the mount point on unmount, and an empty parent looks exactly the
           same whether the volume was detached or the project deleted.
        """
        vanished_mount = tmp_path / "mnt-a"
        vanished = vanished_mount / "work" / "proj"
        vanished.mkdir(parents=True)
        (vanished / "main.py").write_text("print('x')\n")
        self._project_with_history(vanished, checkpoint_base, monkeypatch)

        mount_point = tmp_path / "mnt-b" / "volume"
        unmounted = mount_point / "proj"
        unmounted.mkdir(parents=True)
        (unmounted / "main.py").write_text("print('y')\n")
        self._project_with_history(unmounted, checkpoint_base, monkeypatch)

        shutil.rmtree(vanished_mount)
        shutil.rmtree(unmounted)
        assert not vanished.exists()
        assert mount_point.is_dir() and not any(mount_point.iterdir())

        prune_checkpoints(
            retention_days=0, delete_orphans=True, checkpoint_base=checkpoint_base,
        )

        assert self._history_survives(checkpoint_base, vanished), (
            "checkpoint history was deleted for a project whose volume was "
            "merely unmounted"
        )
        assert self._history_survives(checkpoint_base, unmounted), (
            "checkpoint history was deleted for a project whose mount point "
            "merely survived the unmount as an empty directory"
        )


    def test_populated_underlay_mountpoint_keeps_its_checkpoints(
        self, tmp_path, checkpoint_base, monkeypatch,
    ):
        """A detached volume exposing a populated underlay dir → keep history.

        An entry in the parent does not prove the project volume is attached.
        Unmounting swaps which directory is visible at the mount point's
        path: the mounted filesystem's root gives way to the *underlying*
        directory, whose own files (a ``.keep`` placeholder, sibling mount
        points) become visible. Those entries were never next to the project,
        so they must not corroborate an orphan classification — yet a naive
        "parent has any entry" guard treats them as proof of deletion.

        Simulate the detach faithfully: the directory visible at
        ``mnt/volume`` after the unmount is a *different* directory (new
        inode — the underlay) carrying a ``.keep`` placeholder.
        """
        mount_point = tmp_path / "mnt" / "volume"
        work_dir = mount_point / "project"
        work_dir.mkdir(parents=True)
        (work_dir / "main.py").write_text("print('x')\n")
        self._project_with_history(work_dir, checkpoint_base, monkeypatch)

        # Detach: the directory that was mounted at the path (with the
        # project on it) stops being visible there; the underlay directory —
        # same path, different directory, its own contents — shows through,
        # exposing a placeholder. Renaming (rather than deleting) the mounted
        # directory keeps its inode alive, so the underlay directory is
        # guaranteed a distinct identity, exactly as in a real unmount.
        mount_point.rename(tmp_path / "detached-volume")
        mount_point.mkdir()
        (mount_point / ".keep").write_text("")
        assert not work_dir.exists()
        assert any(mount_point.iterdir())

        result = prune_checkpoints(
            retention_days=0, delete_orphans=True, checkpoint_base=checkpoint_base,
        )

        assert result["deleted_orphan"] == 0
        assert self._history_survives(checkpoint_base, work_dir), (
            "checkpoint history was deleted because underlay entries exposed "
            "by an unmount were mistaken for attachment evidence"
        )

    def test_recorded_parent_identity_survives_probe_failure_on_touch(
        self, tmp_path, checkpoint_base, monkeypatch,
    ):
        """A later failed evidence probe must not erase recorded identity."""
        from tools.checkpoint_manager import _register_project

        parent = tmp_path / "projects"
        work_dir = parent / "proj"
        work_dir.mkdir(parents=True)
        (work_dir / "main.py").write_text("print('x')\n")
        self._project_with_history(work_dir, checkpoint_base, monkeypatch)

        store = _store_path(checkpoint_base)
        meta_path = _project_meta_path(store, _project_hash(str(work_dir)))
        before = json.loads(meta_path.read_text())
        assert "workdir_parent_dev" in before
        assert "workdir_parent_ino" in before

        # Re-register while the evidence probe fails (e.g. transient I/O
        # error): the previously recorded identity must be preserved.
        monkeypatch.setattr(
            "tools.checkpoint_manager._volume_evidence", lambda _wd: {},
        )
        _register_project(store, str(work_dir))

        after = json.loads(meta_path.read_text())
        assert after["workdir_parent_dev"] == before["workdir_parent_dev"]
        assert after["workdir_parent_ino"] == before["workdir_parent_ino"]


# =========================================================================
# session_diff — cumulative "what changed" view that powers /diff session
# =========================================================================

class TestSessionDiff:
    def test_empty_when_nothing_changed(self, mgr, work_dir):
        """No checkpoints, and a checkpoint with no later edits, both report empty."""
        result = mgr.session_diff(str(work_dir))
        assert result["success"] is True
        assert result.get("empty") is True
        assert result["diff"] == ""

        mgr.ensure_checkpoint(str(work_dir), "baseline")
        result = mgr.session_diff(str(work_dir))
        assert result["success"] is True
        assert result.get("empty") is True
        assert result["diff"] == ""


    def test_includes_newly_added_files(self, mgr, work_dir):
        mgr.ensure_checkpoint(str(work_dir), "baseline")
        (work_dir / "feature.py").write_text("x = 1\n")

        result = mgr.session_diff(str(work_dir))
        assert result["success"] is True
        assert "feature.py" in result["diff"]
        assert "+x = 1" in result["diff"]


# =========================================================================
# No-backup, no-restore safety guarantee
# =========================================================================

class TestRestoreBackupSafety:
    def test_aborts_restore_when_backup_skipped_due_to_max_files(self, mgr, work_dir, monkeypatch):
        import tools.checkpoint_manager as cm

        target = work_dir / "a.txt"
        target.write_text("v1")
        assert mgr.ensure_checkpoint(str(work_dir), "one") is True
        cps = mgr.list_checkpoints(str(work_dir))
        assert len(cps) == 1

        target.write_text("MY NEW WORK")
        monkeypatch.setattr(cm, "_MAX_FILES", 0)
        result = mgr.restore(str(work_dir), cps[0]["hash"])

        assert result["success"] is False
        assert result.get("backup_failed") is True
        assert target.read_text() == "MY NEW WORK"
        assert len(mgr.list_checkpoints(str(work_dir))) == 1

    def test_aborts_restore_when_backup_git_add_fails(self, mgr, work_dir, monkeypatch):
        import tools.checkpoint_manager as cm

        target = work_dir / "a.txt"
        target.write_text("v1")
        assert mgr.ensure_checkpoint(str(work_dir), "one") is True
        cps = mgr.list_checkpoints(str(work_dir))

        target.write_text("MY NEW WORK")
        real_run_git = cm._run_git

        def fail_add(args, *a, **kw):
            if args and args[0] == "add":
                return False, "", "simulated git add failure"
            return real_run_git(args, *a, **kw)

        monkeypatch.setattr(cm, "_run_git", fail_add)
        result = mgr.restore(str(work_dir), cps[0]["hash"])

        assert result["success"] is False
        assert result.get("backup_failed") is True
        assert "git add failed" in result["error"]
        assert target.read_text() == "MY NEW WORK"

    def test_restore_proceeds_when_nothing_changed_since_checkpoint(self, mgr, work_dir):
        target = work_dir / "a.txt"
        target.write_text("v1")
        assert mgr._take(str(work_dir), "one") is True
        first = mgr.list_checkpoints(str(work_dir))[0]["hash"]

        target.write_text("v2")
        assert mgr._take(str(work_dir), "two") is True

        # Nothing changed since checkpoint "two" -> _take_detailed returns "unchanged".
        snap = mgr._take_detailed(str(work_dir), "noop check")
        assert snap["status"] == "unchanged"

        # Restore back to "one" must still succeed without requiring a duplicate backup commit.
        result = mgr.restore(str(work_dir), first)
        assert result["success"] is True
        assert target.read_text() == "v1"

    def test_aborts_restore_when_backup_raises(self, mgr, work_dir, monkeypatch):
        target = work_dir / "a.txt"
        target.write_text("v1")
        assert mgr.ensure_checkpoint(str(work_dir), "one") is True
        cps = mgr.list_checkpoints(str(work_dir))

        target.write_text("MY NEW WORK")

        def boom(*_args, **_kwargs):
            raise RuntimeError("disk full")

        monkeypatch.setattr(mgr, "_take_detailed", boom)
        result = mgr.restore(str(work_dir), cps[0]["hash"])

        assert result["success"] is False
        assert result.get("backup_failed") is True
        assert "disk full" in result["error"]
        assert target.read_text() == "MY NEW WORK"

    def test_restore_with_full_history_does_not_prune_target_or_delete_files(
        self, work_dir,
    ):
        (work_dir / "Makefile").write_text("m")
        m = CheckpointManager(enabled=True, max_snapshots=3)
        target_file = work_dir / "a.txt"
        for i in (1, 2, 3):
            target_file.write_text(f"v{i}")
            assert m._take(str(work_dir), f"s{i}") is True

        target_file.write_text("agent latest")
        m.record_agent_write(str(target_file))
        cps_before = m.list_checkpoints(str(work_dir))
        assert len(cps_before) == 3

        # Restore middle checkpoint (safe=True) with history already at max_snapshots.
        middle_hash = cps_before[1]["hash"]
        res = m.restore(str(work_dir), middle_hash, safe=True)
        assert res["success"] is True
        assert res["restored_files"] == ["a.txt"]
        assert target_file.exists()
        assert target_file.read_text() == "v2"

        # Pre-rollback backup checkpoint must also be restorable cleanly.
        backup_hash = m.list_checkpoints(str(work_dir))[0]["hash"]
        res_undo = m.restore(str(work_dir), backup_hash)
        assert res_undo["success"] is True
        assert target_file.read_text() == "agent latest"

        # Full restore (--all / safe=False) of oldest checkpoint also succeeds.
        cps_now = m.list_checkpoints(str(work_dir))
        oldest_hash = cps_now[-1]["hash"]
        res_all = m.restore(str(work_dir), oldest_hash, safe=False)
        assert res_all["success"] is True
        assert target_file.exists()

    def test_restore_aborts_if_target_tree_unreadable_after_backup(
        self, mgr, work_dir, monkeypatch,
    ):
        import tools.checkpoint_manager as cm

        (work_dir / "Makefile").write_text("m")
        target = work_dir / "a.txt"
        target.write_text("v1")
        assert mgr._take(str(work_dir), "one") is True
        cp_hash = mgr.list_checkpoints(str(work_dir))[0]["hash"]

        new_file = work_dir / "created.txt"
        new_file.write_text("agent created")
        mgr.record_agent_write(str(new_file))
        target.write_text("agent edited")
        mgr.record_agent_write(str(target))

        real_run_git = cm._run_git

        def fail_target_tree(args, *a, **kw):
            if args == ["cat-file", "-e", f"{cp_hash}^{{tree}}"]:
                return False, "", "fatal: not a valid object name"
            return real_run_git(args, *a, **kw)

        monkeypatch.setattr(cm, "_run_git", fail_target_tree)
        res = mgr.restore(str(work_dir), cp_hash, safe=True)

        assert res["success"] is False
        assert "unreadable" in res["error"].lower()
        assert target.read_text() == "agent edited"
        assert new_file.exists()
        assert new_file.read_text() == "agent created"

    @pytest.mark.parametrize("safe_mode", [True, False])
    def test_restore_preserves_file_that_grew_past_size_cap(self, work_dir, safe_mode):
        (work_dir / "Makefile").write_text("m")
        data = work_dir / "data.csv"
        small = work_dir / "small.txt"
        data.write_text("old")
        small.write_text("s1")

        m = CheckpointManager(enabled=True, max_file_size_mb=1)
        assert m._take(str(work_dir), "one") is True
        cp_hash = m.list_checkpoints(str(work_dir))[0]["hash"]

        big_content = "USER WORK " + "x" * 2_000_000
        data.write_text(big_content)
        small.write_text("s2")

        res = m.restore(str(work_dir), cp_hash, safe=safe_mode)
        assert res["success"] is True
        assert "data.csv" in (res.get("skipped_oversize") or [])
        assert data.read_text() == big_content
        assert small.read_text() == "s1"

    def test_single_file_restore_preserves_file_that_grew_past_size_cap(self, work_dir):
        (work_dir / "Makefile").write_text("m")
        data = work_dir / "data.csv"
        data.write_text("old")

        m = CheckpointManager(enabled=True, max_file_size_mb=1)
        assert m._take(str(work_dir), "one") is True
        cp_hash = m.list_checkpoints(str(work_dir))[0]["hash"]

        big_content = "USER WORK " + "x" * 2_000_000
        data.write_text(big_content)

        res = m.restore(str(work_dir), cp_hash, file_path="data.csv")
        assert res["success"] is True
        assert "data.csv" in (res.get("skipped_oversize") or [])
        assert data.read_text() == big_content

    @pytest.mark.parametrize("safe_mode", [True, False])
    @pytest.mark.parametrize("cap_mb", [1, 0])
    def test_restore_preserves_gitignored_untracked_file_without_backup(
        self, work_dir, safe_mode, cap_mb,
    ):
        """Regression for N2: a file in an earlier checkpoint later untracked +
        gitignored is absent from the pre-rollback backup and must never be
        overwritten in either safe mode or --all (even with size cap disabled)."""
        (work_dir / "Makefile").write_text("m")
        a = work_dir / "a.txt"
        notes = work_dir / "notes.txt"
        a.write_text("v1")
        notes.write_text("old notes")

        m = CheckpointManager(enabled=True, max_file_size_mb=cap_mb)
        assert m._take(str(work_dir), "one") is True
        cp_one = m.list_checkpoints(str(work_dir))[0]["hash"]

        notes.unlink()
        (work_dir / ".gitignore").write_text("notes.txt\n")
        assert m._take(str(work_dir), "two") is True

        notes.write_text("USER NEW NOTES")
        m.record_agent_write(str(notes))
        a.write_text("agent a")
        m.record_agent_write(str(a))

        res = m.restore(str(work_dir), cp_one, safe=safe_mode)
        assert res["success"] is True
        assert notes.read_text() == "USER NEW NOTES"
        assert "notes.txt" in (res.get("skipped_unbacked") or [])
        assert "notes.txt" not in (res.get("restored_files") or [])
        assert a.read_text() == "v1"

    def test_restore_literal_pathspecs_for_bracket_filenames(self, work_dir):
        """Regression for N3: ``d[1].txt`` must never glob-match ``d1.txt``."""
        (work_dir / "Makefile").write_text("m")
        bracket = work_dir / "d[1].txt"
        plain = work_dir / "d1.txt"
        bracket.write_text("bracket v1")
        plain.write_text("plain v1")

        m = CheckpointManager(enabled=True, max_file_size_mb=1)
        assert m._take(str(work_dir), "one") is True
        cp_one = m.list_checkpoints(str(work_dir))[0]["hash"]

        # Safe mode: user hand-edited d1.txt, agent edited d[1].txt.
        bracket.write_text("bracket agent")
        m.record_agent_write(str(bracket))
        plain.write_text("plain agent")
        m.record_agent_write(str(plain))
        plain.write_text("MY HAND EDIT")

        res_safe = m.restore(str(work_dir), cp_one, safe=True)
        assert res_safe["success"] is True
        assert bracket.read_text() == "bracket v1"
        assert plain.read_text() == "MY HAND EDIT"
        assert "d1.txt" in (res_safe.get("skipped_user_edits") or [])

        # Full (--all) mode with oversize d1.txt.
        big = "BIG " + "x" * 2_000_000
        bracket.write_text("bracket v2")
        plain.write_text(big)

        res_all = m.restore(str(work_dir), cp_one, safe=False)
        assert res_all["success"] is True
        assert bracket.read_text() == "bracket v1"
        assert plain.read_text() == big
        assert "d1.txt" in (res_all.get("skipped_oversize") or [])

    def test_restore_aborts_on_missing_target_blob_without_deleting(self, work_dir):
        """Regression for N5: a missing blob object in the target checkpoint
        must abort cleanly instead of deleting the file and reporting success."""
        import tools.checkpoint_manager as cm

        (work_dir / "Makefile").write_text("m")
        a = work_dir / "a.txt"
        a.write_text("ORIGINAL")

        m = CheckpointManager(enabled=True, max_file_size_mb=1)
        assert m._take(str(work_dir), "one") is True
        cp_one = m.list_checkpoints(str(work_dir))[0]["hash"]

        new_file = work_dir / "new.txt"
        new_file.write_text("agent new")
        m.record_agent_write(str(new_file))
        a.write_text("agent latest")
        m.record_agent_write(str(a))

        store = cm._store_path(cm.CHECKPOINT_BASE)
        ok, sha, _ = cm._run_git(["rev-parse", f"{cp_one}:a.txt"], store, str(work_dir))
        assert ok and sha
        blob_path = store / "objects" / sha[:2] / sha[2:]
        blob_path.chmod(0o600)
        blob_path.unlink()

        res = m.restore(str(work_dir), cp_one, safe=True)
        assert res["success"] is False
        assert "missing object" in res["error"].lower()
        assert a.exists() and a.read_text() == "agent latest"
        assert new_file.exists() and new_file.read_text() == "agent new"

    def test_single_file_restore_preserves_unbacked_gitignored_file(self, work_dir):
        (work_dir / "Makefile").write_text("m")
        notes = work_dir / "notes.txt"
        notes.write_text("old notes")

        m = CheckpointManager(enabled=True, max_file_size_mb=1)
        assert m._take(str(work_dir), "one") is True
        cp_one = m.list_checkpoints(str(work_dir))[0]["hash"]

        notes.unlink()
        (work_dir / ".gitignore").write_text("notes.txt\n")
        assert m._take(str(work_dir), "two") is True

        notes.write_text("USER NEW NOTES")
        res = m.restore(str(work_dir), cp_one, file_path="notes.txt")
        assert res["success"] is True
        assert notes.read_text() == "USER NEW NOTES"
        assert "notes.txt" in (res.get("skipped_unbacked") or [])
        assert res.get("restored_files") == []


# =========================================================================
# Nothing may be deleted or overwritten unless the backup provably holds it
# =========================================================================

BIG = "USER WORK " + "x" * 2_000_000
MODES = ["safe", "all", "single"]


@pytest.fixture()
def cap_mgr(checkpoint_base, monkeypatch):
    monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", checkpoint_base)
    return CheckpointManager(enabled=True, max_file_size_mb=1)


def _snap(m, d, reason="one"):
    assert m._take(str(d), reason) is True
    return m.list_checkpoints(str(d))[0]["hash"]


def _restore(m, d, commit, mode, single):
    if mode == "single":
        return m.restore(str(d), commit, file_path=single)
    return m.restore(str(d), commit, safe=(mode == "safe"))


def _nested_repo(path):
    path.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=path, env=env, check=True, capture_output=True,
        )

    git("init", "-q")
    (path / "a").write_text("committed")
    git("add", "a")
    git("commit", "-qm", "c")
    (path / "a").write_text("UNCOMMITTED")
    (path / "b").write_text("UNTRACKED")


class TestRestoreOnlyTouchesBackedUpFiles:
    # -- B1: a file stands where the checkpoint has a folder ----------------

    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("kind", ["ignored", "oversize"])
    def test_unbacked_file_where_checkpoint_has_folder_is_kept(
        self, cap_mgr, work_dir, mode, kind,
    ):
        (work_dir / "d" / "sub").mkdir(parents=True)
        (work_dir / "d" / "sub" / "f").write_text("old f")
        base = _snap(cap_mgr, work_dir)
        shutil.rmtree(work_dir / "d")
        blocker = work_dir / "d"
        content = BIG if kind == "oversize" else "USER"
        blocker.write_text(content)
        if kind == "ignored":
            (work_dir / ".gitignore").write_text("/d\n")
        (work_dir / "main.py").write_text("changed")

        res = _restore(cap_mgr, work_dir, base, mode, "d/sub/f")

        assert res["success"] is True
        assert blocker.is_file() and blocker.read_text() == content
        key = "skipped_oversize" if kind == "oversize" else "skipped_unbacked"
        assert res.get(key) == ["d"]
        assert "d/sub/f" not in (res.get("restored_files") or [])
        if mode != "single":
            assert (work_dir / "main.py").read_text() == "print('hello')\n"

    def test_backed_up_file_where_checkpoint_has_folder_is_replaced(self, cap_mgr, work_dir):
        (work_dir / "d").mkdir()
        (work_dir / "d" / "f").write_text("old f")
        base = _snap(cap_mgr, work_dir)
        shutil.rmtree(work_dir / "d")
        (work_dir / "d").write_text("small")

        assert cap_mgr.restore(str(work_dir), base)["success"] is True
        assert (work_dir / "d" / "f").read_text() == "old f"
        backup = cap_mgr.list_checkpoints(str(work_dir))[0]["hash"]
        assert cap_mgr.restore(str(work_dir), backup)["success"] is True
        assert (work_dir / "d").read_text() == "small"

    def test_ignored_symlink_where_checkpoint_has_folder_is_kept(
        self, cap_mgr, work_dir, tmp_path,
    ):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "f").write_text("OUTSIDE")
        (work_dir / "d").mkdir()
        (work_dir / "d" / "f").write_text("old f")
        base = _snap(cap_mgr, work_dir)
        shutil.rmtree(work_dir / "d")
        (work_dir / "d").symlink_to(outside)
        (work_dir / ".gitignore").write_text("/d\n")

        res = cap_mgr.restore(str(work_dir), base)
        assert (work_dir / "d").is_symlink()
        assert (outside / "f").read_text() == "OUTSIDE"
        assert res["skipped_unbacked"] == ["d"]

    # -- B2: a folder stands where the checkpoint has a file ----------------

    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("depth", ["x", "x/deep"])
    def test_nested_repo_where_checkpoint_has_file_is_kept(
        self, cap_mgr, work_dir, mode, depth,
    ):
        (work_dir / "x").write_text("old x")
        base = _snap(cap_mgr, work_dir)
        (work_dir / "x").unlink()
        repo = work_dir / depth
        repo.parent.mkdir(exist_ok=True)
        _nested_repo(repo)
        (work_dir / "main.py").write_text("changed")

        res = _restore(cap_mgr, work_dir, base, mode, "x")

        assert res["success"] is True
        assert (repo / "a").read_text() == "UNCOMMITTED"
        assert (repo / "b").read_text() == "UNTRACKED"
        assert (repo / ".git" / "HEAD").exists()
        assert res["skipped_unbacked"] == ["x"]
        if mode != "single":
            assert (work_dir / "main.py").read_text() == "print('hello')\n"

    @pytest.mark.parametrize(
        "name,content", [(".env", "SECRET"), ("big.csv", BIG)], ids=["ignored", "oversize"],
    )
    def test_folder_with_one_unbacked_file_is_kept(self, cap_mgr, work_dir, name, content):
        (work_dir / "x").write_text("old x")
        base = _snap(cap_mgr, work_dir)
        (work_dir / "x").unlink()
        (work_dir / "x").mkdir()
        (work_dir / "x" / "ok").write_text("ok")
        (work_dir / "x" / name).write_text(content)

        res = cap_mgr.restore(str(work_dir), base)
        assert (work_dir / "x" / name).read_text() == content
        assert (work_dir / "x" / "ok").read_text() == "ok"
        assert "x" in res.get("skipped_unbacked", []) + res.get("skipped_oversize", [])

    def test_backed_up_folder_where_checkpoint_has_file_is_replaced(self, cap_mgr, work_dir):
        (work_dir / "x").write_text("old x")
        base = _snap(cap_mgr, work_dir)
        (work_dir / "x").unlink()
        (work_dir / "x" / "y").mkdir(parents=True)
        (work_dir / "x" / "y" / "f").write_text("small")

        assert "skipped_unbacked" not in cap_mgr.restore(str(work_dir), base)
        assert (work_dir / "x").read_text() == "old x"
        backup = cap_mgr.list_checkpoints(str(work_dir))[0]["hash"]
        assert cap_mgr.restore(str(work_dir), backup)["success"] is True
        assert (work_dir / "x" / "y" / "f").read_text() == "small"

    @pytest.mark.parametrize("mode", MODES)
    def test_deleted_nested_repo_is_reported_as_not_restorable(self, cap_mgr, work_dir, mode):
        _nested_repo(work_dir / "sub")
        base = _snap(cap_mgr, work_dir)
        shutil.rmtree(work_dir / "sub")
        (work_dir / "main.py").write_text("changed")
        cap_mgr.record_agent_write(str(work_dir / "main.py"))
        res = _restore(cap_mgr, work_dir, base, mode, "sub")
        assert res["success"] is True
        assert res["not_restorable"] == ["sub"]
        assert res["restored_files"] == ([] if mode == "single" else ["main.py"])
        # It is gone, so it was not "kept".
        assert "skipped_unbacked" not in res
        assert not res.get("skipped_user_edits")

    def test_only_a_deleted_nested_repo_changed(self, cap_mgr, work_dir):
        _nested_repo(work_dir / "sub")
        cap_mgr.record_agent_write(str(work_dir / "main.py"))
        base = _snap(cap_mgr, work_dir)
        shutil.rmtree(work_dir / "sub")
        res = cap_mgr.restore(str(work_dir), base, safe=True)
        assert res["not_restorable"] == ["sub"]
        assert res["skipped_user_edits"] == []
        assert nothing_restored(res)

    # -- Nested repos that exist are never covered --------------------------

    @pytest.mark.parametrize("mode", ["safe", "all"])
    def test_uncommitted_change_in_nested_repo_is_named(self, cap_mgr, work_dir, mode):
        _nested_repo(work_dir / "sub")
        cap_mgr.record_agent_write(str(work_dir / "main.py"))
        base = _snap(cap_mgr, work_dir)
        (work_dir / "sub" / "a").write_text("CHARM EDIT")
        res = _restore(cap_mgr, work_dir, base, mode, "")
        assert res["success"] is True
        assert res["not_restorable"] == ["sub"]
        assert nothing_restored(res)
        assert (work_dir / "sub" / "a").read_text() == "CHARM EDIT"
        assert (work_dir / "sub" / "b").read_text() == "UNTRACKED"

    @pytest.mark.parametrize("mode", ["safe", "all"])
    def test_nested_repo_is_named_next_to_a_real_restore(self, cap_mgr, work_dir, mode):
        _nested_repo(work_dir / "sub")
        base = _snap(cap_mgr, work_dir)
        (work_dir / "main.py").write_text("changed")
        cap_mgr.record_agent_write(str(work_dir / "main.py"))
        res = _restore(cap_mgr, work_dir, base, mode, "")
        assert res["not_restorable"] == ["sub"]
        assert res["restored_files"] == ["main.py"]

    def test_nested_repo_on_another_commit_is_named_once(self, cap_mgr, work_dir):
        _nested_repo(work_dir / "sub")
        base = _snap(cap_mgr, work_dir)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "2"],
            cwd=work_dir / "sub", check=True, capture_output=True,
        )
        for safe in (False, True):
            res = cap_mgr.restore(str(work_dir), base, safe=safe)
            assert res["not_restorable"] == ["sub"]

    @pytest.mark.parametrize(
        "single,named", [("main.py", []), ("sub", ["sub"]), (".", ["sub"])],
    )
    def test_single_file_restore_names_only_the_repo_it_touches(
        self, cap_mgr, work_dir, single, named,
    ):
        _nested_repo(work_dir / "sub")
        base = _snap(cap_mgr, work_dir)
        (work_dir / "main.py").write_text("changed")
        res = cap_mgr.restore(str(work_dir), base, file_path=single)
        assert res["success"] is True
        assert res.get("not_restorable", []) == named

    def test_all_kinds_of_nested_repos_are_found(self, cap_mgr, work_dir, tmp_path):
        """New since the checkpoint, ignored, deep, and a worktree (.git file)."""
        base = _snap(cap_mgr, work_dir)
        (work_dir / "deep").mkdir()
        _nested_repo(work_dir / "deep" / "new")
        (work_dir / "build").mkdir()
        _nested_repo(work_dir / "build" / "ignored")
        subprocess.run(
            ["git", "worktree", "add", "-q", str(work_dir / "tree")],
            cwd=work_dir / "deep" / "new", check=True, capture_output=True,
        )
        outside = tmp_path / "outside"
        _nested_repo(outside)
        (work_dir / "link").symlink_to(outside)
        (work_dir / "plain").mkdir()
        (work_dir / "plain" / ".git").mkdir()  # not a repo: git stores its files
        found = ["build/ignored", "deep/new", "tree"]
        assert cap_mgr.nested_repos(str(work_dir)) == found
        assert cap_mgr.restore(str(work_dir), base)["not_restorable"] == found

    @pytest.mark.parametrize("mode", MODES)
    def test_folder_that_became_a_repo_is_not_written_or_emptied(
        self, cap_mgr, work_dir, mode,
    ):
        """The checkpoint holds its files, but they belong to the repo now."""
        sub = work_dir / "sub"
        sub.mkdir()
        (sub / "a").write_text("old a")
        (sub / "gone").write_text("old gone")
        base = _snap(cap_mgr, work_dir)
        shutil.rmtree(sub)
        _nested_repo(sub)
        for name in ("a", "b", "gone"):
            cap_mgr.record_agent_write(str(sub / name))
        before = {p: p.read_bytes() for p in sub.rglob("*") if p.is_file()}

        res = _restore(cap_mgr, work_dir, base, mode, "sub/a")

        assert {p: p.read_bytes() for p in sub.rglob("*") if p.is_file()} == before
        assert res["success"] is True
        assert res["not_restorable"] == ["sub"]
        assert nothing_restored(res)

    def test_files_of_a_new_repo_are_not_deleted(self, cap_mgr, work_dir):
        """Checkpointed after *base* as plain files, then turned into a repo."""
        base = _snap(cap_mgr, work_dir)
        sub = work_dir / "sub"
        _nested_repo(sub)
        shutil.move(sub / ".git", work_dir.parent / "saved.git")
        cap_mgr.record_agent_write(str(sub / "a"))
        cap_mgr.record_agent_write(str(sub / "b"))
        _snap(cap_mgr, work_dir, "two")
        shutil.move(work_dir.parent / "saved.git", sub / ".git")

        res = cap_mgr.restore(str(work_dir), base, safe=True)
        assert (sub / "a").read_text() == "UNCOMMITTED"
        assert (sub / "b").read_text() == "UNTRACKED"
        assert res["not_restorable"] == ["sub"]

    def test_repo_without_a_commit_does_not_hide_other_changes(self, cap_mgr, work_dir):
        """git cannot read such a repo, so "nothing to restore" would be a guess."""
        cap_mgr.record_agent_write(str(work_dir / "main.py"))
        base = _snap(cap_mgr, work_dir)
        (work_dir / "main.py").write_text("changed")
        cap_mgr.record_agent_write(str(work_dir / "main.py"))
        (work_dir / "sub").mkdir()
        subprocess.run(["git", "init", "-q"], cwd=work_dir / "sub", check=True)
        res = cap_mgr.restore(str(work_dir), base, safe=True)
        if res["success"]:
            assert (work_dir / "main.py").read_text() == "print('hello')\n"
        else:
            assert "sub" in res["error"]
            assert (work_dir / "main.py").read_text() == "changed"

    def test_restore_checks_each_small_group_right_before_writing_it(
        self, cap_mgr, work_dir, monkeypatch,
    ):
        """A save made while an earlier group is written must be kept."""
        import tools.checkpoint_manager as cm

        names = [f"f{i:02}.txt" for i in range(cm._RESTORE_GROUP_FILES * 2 + 5)]
        for name in names:
            (work_dir / name).write_text("v1")
        base = _snap(cap_mgr, work_dir)
        for name in names:
            (work_dir / name).write_text("v2")

        real, groups = cm._run_git, []

        def edit_during_first_write(args, *a, **kw):
            if args[0] == "checkout":
                groups.append(args[3:])
                if len(groups) == 1:
                    (work_dir / names[-1]).write_text("LATE EDIT")
            return real(args, *a, **kw)

        monkeypatch.setattr(cm, "_run_git", edit_during_first_write)
        res = cap_mgr.restore(str(work_dir), base)
        assert len(groups) == 3
        assert (work_dir / names[-1]).read_text() == "LATE EDIT"
        assert res["skipped_unbacked"] == [names[-1]]
        assert all((work_dir / n).read_text() == "v1" for n in names[:-1])

    @pytest.mark.parametrize("big", ["on disk", "in checkpoint"])
    def test_large_files_are_restored_in_separate_groups(
        self, cap_mgr, work_dir, monkeypatch, big,
    ):
        import tools.checkpoint_manager as cm

        monkeypatch.setattr(cm, "_RESTORE_GROUP_BYTES", 1000)
        old, new = (("s", "L" * 900) if big == "on disk" else ("L" * 900, "s"))
        for name in "abc":
            (work_dir / name).write_text(old)
        base = _snap(cap_mgr, work_dir)
        for name in "abc":
            (work_dir / name).write_text(new)
        real, groups = cm._run_git, []

        def record(args, *a, **kw):
            if args[0] == "checkout":
                groups.append(args[3:])
            return real(args, *a, **kw)

        monkeypatch.setattr(cm, "_run_git", record)
        assert cap_mgr.restore(str(work_dir), base)["success"] is True
        assert groups == [["a"], ["b"], ["c"]]
        assert [(work_dir / n).read_text() for n in "abc"] == [old] * 3

    def test_checkpointed_nested_repo_replaced_by_file(self, cap_mgr, work_dir):
        """A checkpoint holds no content for a nested repo, so it has nothing
        to put back and must not clear the way for it."""
        _nested_repo(work_dir / "sub")
        base = _snap(cap_mgr, work_dir)
        shutil.rmtree(work_dir / "sub")
        (work_dir / "sub").write_text("NOW A FILE")
        (work_dir / "main.py").write_text("changed")

        assert cap_mgr.restore(str(work_dir), base)["success"] is True
        assert (work_dir / "sub").read_text() == "NOW A FILE"
        assert (work_dir / "main.py").read_text() == "print('hello')\n"

    def test_git_init_inside_checkpointed_folder_stays_recoverable(self, cap_mgr, work_dir):
        (work_dir / "sub").mkdir()
        (work_dir / "sub" / "a").write_text("v1")
        base = _snap(cap_mgr, work_dir)
        shutil.rmtree(work_dir / "sub")
        _nested_repo(work_dir / "sub")

        res = cap_mgr.restore(str(work_dir), base)
        assert res["success"] is True
        assert (work_dir / "sub" / "b").read_text() == "UNTRACKED"
        assert (work_dir / "sub" / ".git" / "HEAD").exists()
        if (work_dir / "sub" / "a").read_text() != "UNCOMMITTED":
            backup = cap_mgr.list_checkpoints(str(work_dir))[0]["hash"]
            cap_mgr.restore(str(work_dir), backup, file_path="sub/a")
            assert (work_dir / "sub" / "a").read_text() == "UNCOMMITTED"

    # -- proof is by content, not by name ------------------------------------

    @pytest.mark.parametrize("mode", MODES)
    def test_edit_made_after_the_backup_is_kept(self, cap_mgr, work_dir, monkeypatch, mode):
        target = work_dir / "main.py"
        base = _snap(cap_mgr, work_dir)
        target.write_text("before backup")
        real = cap_mgr._take_detailed

        def take_then_edit(*a, **kw):
            out = real(*a, **kw)
            target.write_text("SAVED AFTER BACKUP")
            return out

        monkeypatch.setattr(cap_mgr, "_take_detailed", take_then_edit)
        res = _restore(cap_mgr, work_dir, base, mode, "main.py")
        assert target.read_text() == "SAVED AFTER BACKUP"
        assert res["skipped_unbacked"] == ["main.py"]

    def test_file_whose_backup_object_is_missing_is_kept(self, cap_mgr, work_dir):
        import tools.checkpoint_manager as cm

        base = _snap(cap_mgr, work_dir)
        (work_dir / "main.py").write_text("ONLY COPY")
        tip = _snap(cap_mgr, work_dir, "two")
        store = cm._store_path(cm.CHECKPOINT_BASE)
        _, oid, _ = cm._run_git(["rev-parse", f"{tip}:main.py"], store, str(work_dir))
        blob = store / "objects" / oid[:2] / oid[2:]
        blob.chmod(0o600)
        blob.unlink()

        cap_mgr.restore(str(work_dir), base)
        if (work_dir / "main.py").read_text() != "ONLY COPY":
            assert cm._run_git(["cat-file", "-e", oid], store, str(work_dir))[0]

    @pytest.mark.parametrize("damage", ["truncated", "zeroed-tail", "other-content"])
    def test_file_whose_backup_object_is_damaged_is_kept(self, cap_mgr, work_dir, damage):
        """An object that exists but cannot be read back is not a backup."""
        import tools.checkpoint_manager as cm

        victim, fine = work_dir / "main.py", work_dir / "z.txt"
        fine.write_text("z1")
        base = _snap(cap_mgr, work_dir)
        content = os.urandom(4000).hex()
        victim.write_text(content)
        fine.write_text("z2")
        tip = _snap(cap_mgr, work_dir, "two")
        store = cm._store_path(cm.CHECKPOINT_BASE)
        _, oid, _ = cm._run_git(["rev-parse", f"{tip}:main.py"], store, str(work_dir))
        blob = store / "objects" / oid[:2] / oid[2:]
        blob.chmod(0o600)
        raw = blob.read_bytes()
        blob.write_bytes({
            "truncated": raw[:len(raw) // 2],
            "zeroed-tail": raw[:-20] + bytes(20),
            "other-content": zlib.compress(b"blob %d\0" % len(content) + b"z" * len(content)),
        }[damage])

        res = cap_mgr.restore(str(work_dir), base)
        assert victim.read_text() == content
        assert res["skipped_unbacked"] == ["main.py"]
        assert fine.read_text() == "z1"  # one bad object does not block the rest

    def test_damaged_target_object_changes_nothing(self, cap_mgr, work_dir):
        import tools.checkpoint_manager as cm

        base = _snap(cap_mgr, work_dir)
        (work_dir / "main.py").write_text("agent")
        cap_mgr.record_agent_write(str(work_dir / "main.py"))
        (work_dir / "new.txt").write_text("agent new")
        cap_mgr.record_agent_write(str(work_dir / "new.txt"))
        store = cm._store_path(cm.CHECKPOINT_BASE)
        _, oid, _ = cm._run_git(["rev-parse", f"{base}:main.py"], store, str(work_dir))
        blob = store / "objects" / oid[:2] / oid[2:]
        blob.chmod(0o600)
        blob.write_bytes(blob.read_bytes()[:10])

        res = cap_mgr.restore(str(work_dir), base, safe=True)
        assert res["success"] is False
        assert (work_dir / "main.py").read_text() == "agent"
        assert (work_dir / "new.txt").read_text() == "agent new"

    @pytest.mark.parametrize("mode", [*MODES, "delete"])
    def test_edit_made_after_the_plan_is_kept(self, cap_mgr, work_dir, monkeypatch, mode):
        """The plan reads the whole store; files saved meanwhile must survive."""
        import tools.checkpoint_manager as cm

        base = _snap(cap_mgr, work_dir)
        target = work_dir / ("new.py" if mode == "delete" else "main.py")
        target.write_text("agent")
        cap_mgr.record_agent_write(str(target))
        real, calls = cm._intact_blobs, []

        def verify_then_edit(*a, **kw):
            out = real(*a, **kw)
            calls.append(1)
            if len(calls) == 2:  # the last step before files are changed
                target.write_text("LATE EDIT")
            return out

        monkeypatch.setattr(cm, "_intact_blobs", verify_then_edit)
        res = _restore(cap_mgr, work_dir, base, "safe" if mode == "delete" else mode, "main.py")
        assert len(calls) == 2
        assert target.read_text() == "LATE EDIT"
        assert res["skipped_unbacked"] == [target.name]
        assert res["restored_files"] == []

    def test_backup_is_byte_exact_despite_gitattributes(self, cap_mgr, work_dir):
        (work_dir / ".gitattributes").write_text("*.dat text\n")
        data = work_dir / "a.dat"
        data.write_bytes(b"old\n")
        base = _snap(cap_mgr, work_dir)
        mixed = b"one\r\ntwo\nthree\r\n"
        data.write_bytes(mixed)

        assert cap_mgr.restore(str(work_dir), base)["success"] is True
        assert data.read_bytes() == b"old\n"
        backup = cap_mgr.list_checkpoints(str(work_dir))[0]["hash"]
        assert cap_mgr.restore(str(work_dir), backup)["success"] is True
        assert data.read_bytes() == mixed

    # -- odd names ------------------------------------------------------------

    @pytest.mark.skipif(os.name == "nt", reason="POSIX byte file names")
    def test_oversize_file_with_non_utf8_name_is_kept(self, cap_mgr, work_dir):
        odd = os.path.join(os.fsencode(work_dir), b"caf\xe9.csv")
        try:
            with open(odd, "wb") as fh:
                fh.write(b"old")
        except OSError:
            pytest.skip("filesystem requires UTF-8 names")
        base = _snap(cap_mgr, work_dir)
        with open(odd, "wb") as fh:
            fh.write(BIG.encode())
        (work_dir / "main.py").write_text("changed")

        res = cap_mgr.restore(str(work_dir), base)
        assert res["success"] is True
        with open(odd, "rb") as fh:
            assert fh.read() == BIG.encode()
        assert (work_dir / "main.py").read_text() == "print('hello')\n"
        json.dumps(res, ensure_ascii=False).encode("utf-8")
        assert res["skipped_oversize"] == ["caf\ufffd.csv"]

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
    def test_fifo_where_checkpoint_has_file_is_kept_without_hanging(self, cap_mgr, work_dir):
        """Git cannot store a FIFO, so the backup fails and nothing is touched."""
        base = _snap(cap_mgr, work_dir)
        (work_dir / "main.py").unlink()
        os.mkfifo(work_dir / "main.py")
        res = cap_mgr.restore(str(work_dir), base)
        assert res["backup_failed"] is True
        assert (work_dir / "main.py").is_fifo()


class TestSafeRestorePlanNamesAndLedgers:
    # -- B3 -------------------------------------------------------------------

    @pytest.mark.skipif(os.name == "nt", reason="names not allowed on Windows")
    @pytest.mark.parametrize("name", [
        "\u00e9.txt", 'q".txt', "back\\slash.txt", "new\nline.txt", "tail ", " lead", "tab\t.txt",
    ])
    def test_safe_restore_handles_odd_names(self, mgr, work_dir, name):
        f = work_dir / name
        f.write_text("v1")
        base = _snap(mgr, work_dir)
        f.write_text("v2")
        mgr.record_agent_write(str(f))

        res = mgr.restore(str(work_dir), base, safe=True)
        assert res["restored_files"] == [name]
        assert res["skipped_user_edits"] == []
        assert f.read_text() == "v1"

    @pytest.mark.skipif(os.name == "nt", reason="backslash is a separator")
    def test_backslash_name_never_hits_the_slash_path(self, mgr, work_dir):
        odd, plain = work_dir / "a\\b", work_dir / "a" / "b"
        plain.parent.mkdir()
        odd.write_text("odd v1")
        plain.write_text("plain v1")
        base = _snap(mgr, work_dir)
        odd.write_text("odd v2")
        mgr.record_agent_write(str(odd))
        plain.write_text("HAND EDIT")

        mgr.restore(str(work_dir), base, safe=True)
        assert odd.read_text() == "odd v1"
        assert plain.read_text() == "HAND EDIT"

    def test_safe_restore_brings_back_a_renamed_file(self, mgr, work_dir):
        old, new = work_dir / "main.py", work_dir / "renamed.py"
        base = _snap(mgr, work_dir)
        mgr.record_agent_write(str(old))
        old.rename(new)
        mgr.record_agent_write(str(new))

        mgr.restore(str(work_dir), base, safe=True)
        assert old.read_text() == "print('hello')\n"
        assert not new.exists()

    # -- B4 -------------------------------------------------------------------

    @pytest.mark.parametrize("chat", ["subfolder", "parent"])
    def test_ledger_of_enclosing_or_nested_project_is_used(self, mgr, tmp_path, chat):
        root = tmp_path / "proj"
        sub = root / "sub"
        sub.mkdir(parents=True)
        ((root if chat == "subfolder" else sub) / "Makefile").write_text("m")
        agent, user = sub / "agent.txt", sub / "user.txt"
        agent.write_text("a1")
        user.write_text("u1")
        cwd = sub if chat == "subfolder" else root
        base = _snap(mgr, cwd)
        agent.write_text("a2")
        mgr.record_agent_write(str(agent))
        user.write_text("HAND EDIT")

        res = mgr.restore(str(cwd), base, safe=True)
        assert agent.read_text() == "a1"
        assert user.read_text() == "HAND EDIT"
        prefix = "" if chat == "subfolder" else "sub/"
        assert res["skipped_user_edits"] == [prefix + "user.txt"]

    def test_subfolder_without_agent_edits_keeps_hand_edits(self, mgr, tmp_path):
        root = tmp_path / "proj"
        sub = root / "sub"
        sub.mkdir(parents=True)
        (root / "Makefile").write_text("m")
        (sub / "user.txt").write_text("u1")
        base = _snap(mgr, sub)
        mgr.record_agent_write(str(root / "Makefile"))
        (sub / "user.txt").write_text("HAND EDIT")

        mgr.restore(str(sub), base, safe=True)
        assert (sub / "user.txt").read_text() == "HAND EDIT"

    # -- safe mode must not clear a user's file out of an agent file's way ----

    def test_safe_restore_keeps_user_file_in_the_way_of_agent_folder(self, mgr, work_dir):
        (work_dir / "d").mkdir()
        f = work_dir / "d" / "f"
        f.write_text("v1")
        base = _snap(mgr, work_dir)
        mgr.record_agent_write(str(f))
        shutil.rmtree(work_dir / "d")
        (work_dir / "d").write_text("USER FILE")

        res = mgr.restore(str(work_dir), base, safe=True)
        assert (work_dir / "d").read_text() == "USER FILE"
        assert "d" in res["skipped_user_edits"]

    def test_safe_restore_keeps_user_folder_in_the_way_of_agent_file(self, mgr, work_dir):
        x = work_dir / "x"
        x.write_text("v1")
        base = _snap(mgr, work_dir)
        mgr.record_agent_write(str(x))
        x.unlink()
        x.mkdir()
        (x / "mine").write_text("USER FILE")

        res = mgr.restore(str(work_dir), base, safe=True)
        assert (x / "mine").read_text() == "USER FILE"
        assert "x/mine" in res["skipped_user_edits"]

    # -- N6 / N7 ----------------------------------------------------------------

    @pytest.mark.skipif(
        os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        reason="needs enforced POSIX permissions",
    )
    def test_partial_restore_says_what_changed(self, mgr, work_dir):
        ro = work_dir / "ro"
        ro.mkdir()
        (ro / "a.txt").write_text("v1")
        base = _snap(mgr, work_dir)
        for path, text in [(ro / "a.txt", "agent"), (work_dir / "main.py", "agent"),
                           (work_dir / "new.txt", "agent new")]:
            path.write_text(text)
            mgr.record_agent_write(str(path))
        ro.chmod(0o555)
        try:
            res = mgr.restore(str(work_dir), base, safe=True)
        finally:
            ro.chmod(0o755)

        assert res["success"] is False
        assert res["partial"] is True
        assert res["removed_files"] == ["new.txt"]
        assert res["restored_files"] == ["main.py"]
        assert res["not_restored"] == ["ro/a.txt"]
        backup = mgr.list_checkpoints(str(work_dir))[0]["hash"]
        for part in ("new.txt", "main.py", "ro/a.txt", backup[:8]):
            assert part in res["error"]

    def test_find_checkpoint_sees_one_pushed_past_the_list_by_the_backup(
        self, work_dir, checkpoint_base, monkeypatch,
    ):
        monkeypatch.setattr("tools.checkpoint_manager.CHECKPOINT_BASE", checkpoint_base)
        m = CheckpointManager(enabled=True, max_snapshots=3)
        for i in range(3):
            (work_dir / "main.py").write_text(f"v{i}")
            _snap(m, work_dir, f"s{i}")
        oldest = m.list_checkpoints(str(work_dir))[-1]["hash"]
        (work_dir / "main.py").write_text("latest")
        assert m.restore(str(work_dir), oldest)["success"] is True
        assert oldest not in [c["hash"] for c in m.list_checkpoints(str(work_dir))]

        found = m.find_checkpoint(str(work_dir), oldest[:7])
        assert found and found["hash"] == oldest and found["reason"] == "s0"
        assert m.find_checkpoint(str(work_dir), "--all") is None
        assert m.find_checkpoint(str(work_dir), "0" * 40) is None

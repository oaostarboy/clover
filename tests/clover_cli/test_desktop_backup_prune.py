"""Old desktop-app backups are deleted automatically after N days.

Everything runs inside temp dirs (a temp CLOVER_HOME); nothing touches a real
home. Covers the prune itself, its safety rules and the rollback message.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from clover_cli import desktop_swap as ds

DAY = 86400


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    clover_home = home / ".clover"
    install_dir = clover_home / "clover-c1"
    install_dir.mkdir(parents=True)
    monkeypatch.setattr(ds, "_sleep", lambda s: None)

    def ctx(**kw):
        return ds.SwapContext(platform_key="linux-x64", home=home, clover_home=clover_home,
                              install_dir=install_dir, **kw)

    def backup(age_days, name=None, files=("previous/app/clover",)):
        stamp = name or time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() - age_days * DAY))
        d = clover_home / "desktop" / "backup" / stamp
        for f in files:
            (d / f).parent.mkdir(parents=True, exist_ok=True)
            (d / f).write_text("x")
        return d

    return type("E", (), dict(home=home, clover_home=clover_home, ctx=ctx, backup=backup,
                              tmp=tmp_path))


def test_old_backup_is_deleted(env):
    old = env.backup(8)
    r = ds.prune_desktop_backups(env.ctx())
    assert not old.exists()
    assert [p.name for p in r.removed] == [old.name]


def test_new_backup_is_kept(env):
    new = env.backup(2)
    ds.prune_desktop_backups(env.ctx())
    assert new.exists()


def test_days_zero_keeps_everything(env):
    old = env.backup(400)
    ds.prune_desktop_backups(env.ctx(desktop_backup_days=0))
    assert old.exists()


def test_default_is_seven_days(env):
    assert env.ctx().desktop_backup_days == 7
    assert ds.desktop_backup_days({}) == 7
    assert ds.desktop_backup_days({"updates": {"desktop_backup_days": 3}}) == 3
    assert ds.desktop_backup_days({"updates": {"desktop_backup_days": 0}}) == 0
    assert ds.desktop_backup_days({"updates": {"desktop_backup_days": "junk"}}) == 7
    assert ds.desktop_backup_days({"updates": {"desktop_backup_days": -2}}) == 7


def test_age_comes_from_the_recorded_stamp_not_file_mtime(env):
    # Old by its own stamp, but every file was touched just now.
    old = env.backup(30)
    # New by its own stamp, but every file looks ancient on disk.
    new = env.backup(1)
    for f in new.rglob("*"):
        os.utime(f, (time.time() - 90 * DAY,) * 2)
    os.utime(new, (time.time() - 90 * DAY,) * 2)
    ds.prune_desktop_backups(env.ctx())
    assert not old.exists()
    assert new.exists()


def test_folder_with_unreadable_stamp_is_kept(env):
    odd = env.backup(0, name="not-a-stamp")
    os.utime(odd, (time.time() - 90 * DAY,) * 2)
    ds.prune_desktop_backups(env.ctx())
    assert odd.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
def test_symlink_pointing_outside_is_not_followed(env):
    outside = env.tmp / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep")
    root = env.clover_home / "desktop" / "backup"
    root.mkdir(parents=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() - 30 * DAY))
    (root / stamp).symlink_to(outside, target_is_directory=True)
    # An old real backup that contains a link out must not delete the target.
    old = env.backup(31)
    (old / "previous" / "link").symlink_to(outside, target_is_directory=True)
    ds.prune_desktop_backups(env.ctx())
    assert (outside / "precious.txt").read_text() == "keep"
    assert (root / stamp).is_symlink()  # the top-level link itself is left alone
    assert not old.exists()


def test_path_outside_the_backup_root_is_never_deleted(env):
    sibling = env.clover_home / "desktop" / "20000101-000000"  # not under backup/
    sibling.mkdir(parents=True)
    (sibling / "f").write_text("x")
    data = env.home / ".config" / "Clover"
    data.mkdir(parents=True)
    (data / "settings.json").write_text("{}")
    env.backup(40)
    # A receipt pointing the active install into the backup area is refused too.
    ds.prune_desktop_backups(env.ctx())
    assert (sibling / "f").exists()
    assert (data / "settings.json").exists()
    assert ds._prune_target_allowed(env.ctx(), env.tmp) is False
    assert ds._prune_target_allowed(env.ctx(), env.clover_home / "desktop" / "backup") is False


def test_active_install_inside_a_backup_folder_is_never_deleted(env):
    old = env.backup(40)
    active = old / "previous" / "app"
    active.mkdir(parents=True, exist_ok=True)
    receipt = ds.receipt_path(env.ctx())
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(json.dumps({"root": str(active), "exec": str(active / "clover")}))
    r = ds.prune_desktop_backups(env.ctx())
    assert old.exists()
    assert r.removed == []


def test_swap_in_progress_keeps_everything(env):
    old = env.backup(40)
    marker = ds.state_dir(env.ctx()) / ds.IN_PROGRESS_NAME
    marker.write_text("swap")
    ds.prune_desktop_backups(env.ctx())
    assert old.exists()


def test_receipt_saying_in_progress_or_rolling_back_keeps_everything(env):
    old = env.backup(40)
    for status in ("in_progress", "rolling_back"):
        ds.receipt_path(env.ctx()).write_text(json.dumps({"status": status, "root": "/nope"}))
        ds.prune_desktop_backups(env.ctx())
        assert old.exists(), status


def test_locked_windows_file_retries_then_logs_and_keeps_going(env, caplog):
    stuck = env.backup(40)
    other = env.backup(41)
    calls = []

    def remover(path):
        calls.append(path.name)
        if path.name == stuck.name:
            raise PermissionError("in use")  # a locked file, as on Windows
        ds._rmtree_writable(path)

    import logging
    with caplog.at_level(logging.WARNING):
        r = ds.prune_desktop_backups(env.ctx(tree_remover=remover))
    assert stuck.exists()  # left in place, no crash
    assert calls.count(stuck.name) > 1  # it retried first
    assert [p.name for p in r.failed] == [stuck.name]
    assert [p.name for p in r.removed] == [other.name]
    assert not other.exists()
    assert any(stuck.name in m for m in caplog.messages)


def test_rollback_after_prune_says_the_backup_was_removed(env):
    # A finished swap whose old app moved into backup/<stamp>/previous.
    old = env.backup(10)
    new_root = env.home / "app"
    new_root.mkdir()
    (new_root / "clover-desktop").write_text("x")
    receipt = ds.receipt_path(env.ctx())
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(json.dumps({
        "root": str(new_root), "exec": str(new_root / "clover-desktop"), "platform": "linux-x64",
        "previous": str(old / "previous" / "app"), "launchers": [], "replaced_launchers": [],
        "removed": [],
    }))
    ds.prune_desktop_backups(env.ctx(desktop_backup_days=7))
    assert not old.exists()
    r = ds.rollback(env.ctx(desktop_backup_days=7))
    assert r.status == "backup_removed"
    assert "removed" in r.message and "7 days" in r.message
    assert new_root.exists()  # the app they have now is untouched
    assert receipt.exists()


def test_housekeeping_entry_point_reads_the_setting_and_prunes(env):
    old = env.backup(5)
    ds.prune_desktop_backups_quietly(env.clover_home / "clover-c1", clover_home=env.clover_home,
                                     config={"updates": {"desktop_backup_days": 3}})
    assert not old.exists()
    keep = env.backup(5)
    ds.prune_desktop_backups_quietly(env.clover_home / "clover-c1", clover_home=env.clover_home,
                                     config={"updates": {"desktop_backup_days": 0}})
    assert keep.exists()

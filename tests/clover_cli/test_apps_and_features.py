"""The Windows Apps & features (Uninstall) entry the desktop swap keeps: written on install and refreshed on every
update, removed on rollback, never written for an install that failed or on another OS.

Uses the swap's own fixtures (fake release server, fake package) from test_desktop_swap.
"""

from __future__ import annotations

import hashlib
import sys

import pytest

from clover_cli import desktop_swap as ds
from tests.clover_cli.test_desktop_swap import (  # noqa: F401  (fixtures + helpers)
    DEAD_APP,
    VERSION,
    _tarball,
    _win,
    env,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX fake packages")


class Registry:
    """What the swap wrote under HKCU\\...\\Uninstall\\CloverDesktop, through the swap's registry seams."""

    def __init__(self) -> None:
        self.values: dict = {}

    def writer(self, values: dict) -> None:
        self.values = dict(values)

    def deleter(self) -> None:
        self.values = {}

    def reader(self):
        return dict(self.values) if self.values else None


def _ctx(env, monkeypatch, registry: Registry, **kw):
    ctx, old_exe, start, desk, new_root = _win(env, monkeypatch, **kw)

    def make():
        base = ctx()
        return ds.SwapContext(**{**base.__dict__, "uninstall_writer": registry.writer, "uninstall_deleter": registry.deleter,
                                   "uninstall_reader": registry.reader})

    return make, new_root


def test_windows_swap_writes_the_apps_and_features_entry(env, monkeypatch):
    registry = Registry()
    make, new_root = _ctx(env, monkeypatch, registry)
    assert ds.swap_desktop(make()).status == "installed"
    exe = new_root / "clover-desktop"
    v = registry.values
    assert v["DisplayName"] == "Clover"
    assert v["DisplayVersion"] == VERSION.split("-")[0]
    assert v["Publisher"] == "Clover"
    assert v["InstallLocation"] == str(new_root)
    assert v["DisplayIcon"] == f"{exe},0"
    # What Apps & features runs: the app itself in uninstall mode, quoted for a path with spaces.
    assert v["UninstallString"] == f'"{exe}" --uninstall'
    assert v["NoModify"] == 1 and v["NoRepair"] == 1
    ds.stop_launched(env.launched)


def test_windows_up_to_date_puts_back_a_missing_entry(env, monkeypatch):
    registry = Registry()
    make, _ = _ctx(env, monkeypatch, registry)
    assert ds.swap_desktop(make()).status == "installed"
    registry.values = {}  # an install from before the entry existed, or one security software removed
    assert ds.swap_desktop(make()).status == "up_to_date"
    assert registry.values["UninstallString"].endswith("--uninstall")
    ds.stop_launched(env.launched)


def test_windows_rollback_removes_the_entry(env, monkeypatch):
    registry = Registry()
    make, _ = _ctx(env, monkeypatch, registry)
    assert ds.swap_desktop(make()).status == "installed"
    ds.stop_launched(env.launched)
    assert ds.rollback(make()).status == "rolled_back"
    assert registry.values == {}, "the program is gone, so is its entry"


def test_windows_failed_start_leaves_no_entry(env, monkeypatch):
    registry = Registry()
    env.rel.package = _tarball(DEAD_APP.format(version=VERSION))
    for a in env.rel.manifest_obj["assets"].values():
        a["sha256"] = hashlib.sha256(env.rel.package).hexdigest()
        a["size"] = len(env.rel.package)
    env.rel.resign()
    make, _ = _ctx(env, monkeypatch, registry)
    assert ds.swap_desktop(make()).status == "kept_old"
    assert registry.values == {}


def test_linux_swap_writes_no_registry_entry(env):
    registry = Registry()
    ctx = env.ctx(uninstall_writer=registry.writer, uninstall_deleter=registry.deleter)
    assert ds.swap_desktop(ctx).status == "installed"
    assert registry.values == {}


OLD_ENTRY = {"DisplayName": "Clover", "DisplayVersion": "2.1.19", "Publisher": "Clover",
             "InstallLocation": "C:\\old", "UninstallString": '"C:\\old\\clover-desktop.exe" --uninstall',
             "NoModify": 1, "NoRepair": 1}


def test_windows_rollback_puts_back_the_old_apps_and_features_entry(env, monkeypatch):
    registry = Registry()
    registry.values = dict(OLD_ENTRY)  # the old app had its own entry
    make, _ = _ctx(env, monkeypatch, registry)
    assert ds.swap_desktop(make()).status == "installed"
    assert registry.values["DisplayVersion"] == VERSION.split("-")[0]
    ds.stop_launched(env.launched)
    assert ds.rollback(make()).status == "rolled_back"
    assert registry.values == OLD_ENTRY

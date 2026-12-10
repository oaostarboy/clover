"""profiles/default is the root itself (no such folder in the normal layout)."""

from __future__ import annotations

import clover_constants as cc


def _fresh(monkeypatch, home):
    monkeypatch.setenv("CLOVER_HOME", str(home))
    monkeypatch.setattr(cc, "_default_clover_root_memo", None, raising=False)


def test_profiles_default_maps_to_the_root(tmp_path, monkeypatch):
    _fresh(monkeypatch, tmp_path)
    got = cc.resolve_default_profile_alias(str(tmp_path / "profiles" / "default"))
    assert got.replace("\\", "/") == str(tmp_path).replace("\\", "/")
    sub = cc.resolve_default_profile_alias(str(tmp_path / "profiles" / "default" / "skills"))
    assert sub.replace("\\", "/") == str(tmp_path / "skills").replace("\\", "/")
    # Windows-style separators and forward-slash drive paths work the same way.
    assert cc.resolve_default_profile_alias(
        (str(tmp_path) + "/profiles/default").replace("/", "\\")
    ).replace("\\", "/") == str(tmp_path).replace("\\", "/")


def test_a_real_profiles_default_folder_wins(tmp_path, monkeypatch):
    _fresh(monkeypatch, tmp_path)
    (tmp_path / "profiles" / "default").mkdir(parents=True)
    p = str(tmp_path / "profiles" / "default")
    assert cc.resolve_default_profile_alias(p) == p


def test_other_paths_and_profiles_are_untouched(tmp_path, monkeypatch):
    _fresh(monkeypatch, tmp_path)
    for p in (str(tmp_path / "profiles" / "coder"), str(tmp_path / "skills"),
              "/elsewhere/profiles/default", "", "relative/path"):
        assert cc.resolve_default_profile_alias(p) == p


def test_file_search_on_profiles_default_finds_the_root(tmp_path, monkeypatch):
    _fresh(monkeypatch, tmp_path)
    (tmp_path / "notes.txt").write_text("hello clover")
    from tools.file_operations import ShellFileOperations

    ops = ShellFileOperations.__new__(ShellFileOperations)
    assert ops._expand_path(str(tmp_path / "profiles" / "default")).replace("\\", "/") == \
        str(tmp_path).replace("\\", "/")

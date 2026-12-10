"""On Windows an installed Chrome/Edge counts as a browser (it is never on PATH)."""

from __future__ import annotations

import sys

import tools.browser_tool as bt


def _fake_windows(monkeypatch, tmp_path):
    exe = tmp_path / "Google" / "Chrome" / "Application" / "chrome.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("x")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path))
    monkeypatch.delenv("PROGRAMFILES(X86)", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    return exe


def test_windows_chrome_install_is_found(monkeypatch, tmp_path):
    exe = _fake_windows(monkeypatch, tmp_path)
    assert bt._windows_system_browser() == str(exe)


def test_chromium_installed_true_with_only_windows_chrome(monkeypatch, tmp_path):
    _fake_windows(monkeypatch, tmp_path)
    monkeypatch.delenv("AGENT_BROWSER_EXECUTABLE_PATH", raising=False)
    monkeypatch.setattr(bt, "_cached_chromium_installed", None)
    monkeypatch.setattr(bt.shutil, "which", lambda *a, **k: None)
    monkeypatch.setattr(bt, "_chromium_search_roots", lambda: [])
    assert bt._chromium_installed() is True


def test_agent_browser_is_pointed_at_the_windows_chrome(monkeypatch, tmp_path):
    exe = _fake_windows(monkeypatch, tmp_path)
    monkeypatch.delenv("AGENT_BROWSER_EXECUTABLE_PATH", raising=False)
    assert bt._build_browser_env().get("AGENT_BROWSER_EXECUTABLE_PATH") == str(exe)


def test_not_windows_means_no_system_browser_lookup(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert bt._windows_system_browser() is None

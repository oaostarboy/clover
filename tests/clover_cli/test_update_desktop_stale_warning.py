"""A failed Desktop pack must not look like a successful update.

#88251: ``clover update`` treated a failed desktop pack as non-fatal, printed
an early warning, then still ended with ``✓ Update complete!``. The Python
side moved on; the Electron app stayed on the previous build.

``_rebuild_desktop_after_update`` returns False only when a rebuild was
attempted and failed. The final banner then prints ``⚠ Update partially
complete`` instead of the success line, and gateway mode writes ``1`` to
``.update_exit_code``.
"""

import pytest

from clover_cli import update_cmd
from clover_cli.update_cmd import (
    _print_update_summary,
    _rebuild_desktop_after_update,
    _write_gateway_update_exit_code,
)


class _Result:
    def __init__(self, returncode: int, stdout: str = ""):
        self.returncode = returncode
        self.stdout = stdout


@pytest.fixture()
def desktop_env(tmp_path, monkeypatch):
    """A desktop dir that looks installed and a faked CLI main module."""
    desktop_dir = tmp_path / "apps" / "desktop"
    desktop_dir.mkdir(parents=True)
    (desktop_dir / "package.json").write_text("{}", encoding="utf-8")

    calls = {"builds": 0, "build_needed": True}

    class _FakeMain:
        PROJECT_ROOT = tmp_path

        @staticmethod
        def _resolve_node_runtime_npm():
            return "/fake/npm"

        @staticmethod
        def _desktop_build_needed(*_a, **_kw):
            return calls["build_needed"]

        @staticmethod
        def _run_logged_subprocess(cmd, cwd=None, env=None):
            calls["builds"] += 1
            return _Result(1, stdout="Error: [stage-native-deps] boom")

    monkeypatch.setattr(update_cmd, "_m", lambda: _FakeMain)
    monkeypatch.setattr(
        "clover_constants.with_clover_node_path", lambda: {}, raising=False
    )
    monkeypatch.setattr(
        "clover_constants.display_clover_home", lambda: str(tmp_path), raising=False
    )
    return desktop_dir, calls


def _run(desktop_dir):
    return _rebuild_desktop_after_update(
        desktop_dir, had_desktop_app_before_update=True
    )


def _fake_swap(monkeypatch, status, message):
    from clover_cli import desktop_swap

    seen = []
    monkeypatch.setattr(desktop_swap, "context_from_install", lambda root, **k: root)
    monkeypatch.setattr(
        desktop_swap,
        "swap_desktop",
        lambda ctx: seen.append(ctx) or desktop_swap.SwapResult(status, message),
    )
    return seen


def test_update_never_compiles_desktop_on_the_users_machine(desktop_env, monkeypatch, capsys):
    """The old Electron build step is replaced by the prebuilt swap."""
    desktop_dir, calls = desktop_env
    seen = _fake_swap(monkeypatch, "installed", "The new Clover desktop app is installed and open.")
    assert _run(desktop_dir) is True
    assert calls["builds"] == 0 and len(seen) == 1
    assert "installed and open" in capsys.readouterr().out


def test_kept_old_app_never_fails_the_update(desktop_env, monkeypatch, capsys):
    desktop_dir, calls = desktop_env
    _fake_swap(monkeypatch, "kept_old", "Your desktop app stays as it is for now.")
    assert _run(desktop_dir) is True
    out = capsys.readouterr().out
    assert "stays as it is" in out and "Traceback" not in out
    assert calls["builds"] == 0


def test_up_to_date_desktop_returns_true_without_spawning(desktop_env, monkeypatch):
    desktop_dir, calls = desktop_env
    calls["build_needed"] = False
    _fake_swap(monkeypatch, "up_to_date", "The Clover desktop app is up to date.")
    assert _run(desktop_dir) is True
    assert calls["builds"] == 0


def test_desktop_never_installed_returns_true(tmp_path, monkeypatch):
    spawned = []
    monkeypatch.setattr(update_cmd, "_should_auto_build_desktop_on_update", lambda: False)
    monkeypatch.setattr(
        update_cmd,
        "_m",
        lambda: type(
            "_M",
            (),
            {
                "PROJECT_ROOT": tmp_path,
                "_resolve_node_runtime_npm": staticmethod(lambda: "/fake/npm"),
                "_run_logged_subprocess": staticmethod(
                    lambda *a, **k: spawned.append(1) or _Result(0)
                ),
            },
        ),
    )
    missing = tmp_path / "apps" / "desktop"
    missing.mkdir(parents=True)
    assert _run(missing) is True
    assert spawned == []


def test_summary_omits_success_banner_when_desktop_rebuild_failed(capsys):
    _print_update_summary(
        node_failures=[],
        desktop_build_ok=False,
        pre_update_version="0.20.1",
    )
    out = capsys.readouterr().out
    assert "Update complete" not in out
    assert "partially complete" in out
    assert "desktop app was not rebuilt" in out
    assert "clover desktop" in out


def test_summary_keeps_success_banner_when_desktop_ok(capsys, monkeypatch):
    monkeypatch.setattr(
        update_cmd, "_update_complete_message", lambda _v: "✓ Update complete! (v0.20.2)"
    )
    monkeypatch.setattr(update_cmd, "_branch_head_suffix", lambda *a, **k: "")
    _print_update_summary(
        node_failures=[],
        desktop_build_ok=True,
        pre_update_version="0.20.1",
    )
    out = capsys.readouterr().out
    assert "✓ Update complete!" in out
    assert "partially complete" not in out


def test_summary_combines_node_and_desktop_failures(capsys):
    _print_update_summary(
        node_failures=["dashboard"],
        desktop_build_ok=False,
        pre_update_version="0.20.1",
    )
    out = capsys.readouterr().out
    assert "Update complete" not in out
    assert "dashboard" in out
    assert "desktop app was not rebuilt" in out


def test_gateway_exit_code_file_tracks_desktop_rebuild(tmp_path, monkeypatch):
    monkeypatch.setattr(update_cmd, "get_clover_home", lambda: tmp_path)
    _write_gateway_update_exit_code(True)
    assert (tmp_path / ".update_exit_code").read_text(encoding="utf-8") == "0"
    _write_gateway_update_exit_code(False)
    assert (tmp_path / ".update_exit_code").read_text(encoding="utf-8") == "1"

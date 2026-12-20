"""Behaviour contract for the prebuilt desktop swap (clover update → new app).

Every test runs against a fake release server on 127.0.0.1 and fake packages,
inside temp dirs. Run broad only via scripts/run_contained_tests.sh, which
makes the real home read-only; test_containment_* proves that first.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import os
import plistlib
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

import pytest

from clover_cli import desktop_swap as ds

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX fake packages")

ed25519 = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
from cryptography.hazmat.primitives import serialization  # noqa: E402

VERSION = "2.1.16-rc.1"
REPO = "oaostarboy/clover"
TOKEN = "tok-123"


# ── containment ────────────────────────────────────────────────────────────

def test_containment_real_home_is_read_only():
    real = os.environ.get("REAL_HOME")
    if not real:
        pytest.skip("not running under scripts/run_contained_tests.sh")
    assert Path.home() != Path(real)
    with pytest.raises(OSError):
        (Path(real) / ".clover" / "contained-write-probe").write_text("x")
    assert not (Path(real) / ".clover" / "contained-write-probe").exists()


# ── fixtures ───────────────────────────────────────────────────────────────

def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


GOOD_APP = r"""#!/bin/sh
if [ "$1" = "--version" ]; then echo "{version}"; exit 0; fi
ud="${{XDG_CONFIG_HOME:-$HOME/.config}}/Clover Desktop"
mkdir -p "$ud"
exec python3 - "$ud" <<'PY'
import http.server, json, os, sys, time, datetime
ud = sys.argv[1]
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.send_response(401); self.end_headers()
    def log_message(self, *a): pass
srv = http.server.HTTPServer(("127.0.0.1", int(os.environ["CLOVER_TEST_HOST_PORT"])), H)
json.dump({{"version": "{version}", "pid": os.getpid(), "windowShown": True,
           "at": datetime.datetime.now(datetime.timezone.utc).isoformat()}},
          open(os.path.join(ud, "last-launch.json"), "w"))
srv.serve_forever()
PY
"""

DEAD_APP = """#!/bin/sh
if [ "$1" = "--version" ]; then echo "{version}"; exit 0; fi
exit 3
"""


def _tarball(script: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data, mode in [
            ("clover-desktop/clover-desktop", script.encode(), 0o755),
            ("clover-desktop/resources/clover.png", b"png", 0o644),
        ]:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = mode
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


class Release:
    """Fake GitHub release API serving a signed manifest + one package."""

    def __init__(self, tmp: Path, *, app_script: str = GOOD_APP, version: str = VERSION):
        self.key = ed25519.Ed25519PrivateKey.generate()
        raw = self.key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        self.public_b64 = base64.b64encode(raw).decode()
        self.version = version
        self.package = _tarball(app_script.format(version=version))
        self.asset_name = f"clover-desktop-{version}-linux-x64.tar.gz"
        self.manifest_obj = {
            "schema": 1,
            "version": version,
            "appId": "ca.cloverai.clover",
            "environment": "main",
            "hostPort": 19222,
            "assets": {
                "linux-x64": {
                    "name": self.asset_name,
                    "sha256": hashlib.sha256(self.package).hexdigest(),
                    "size": len(self.package),
                    "exec": "clover-desktop/clover-desktop",
                }
            },
        }
        self.resign()
        self.requests: list[tuple[str, str | None]] = []
        # candidate_only: the package lives on a prerelease that is NOT
        # "latest" (latest = a release without desktop assets).
        self.candidate_only = False
        self.require_auth = True
        self.port = _free_port()
        rel = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                auth = self.headers.get("Authorization")
                rel.requests.append((self.path, auth))
                if rel.require_auth and auth != f"Bearer {TOKEN}":
                    self.send_response(404)
                    self.end_headers()
                    return
                names = {
                    1: "desktop-manifest.json",
                    2: "desktop-manifest.json.sig",
                    3: rel.asset_name,
                }
                candidate = {
                    "tag_name": f"v{rel.version}",
                    "prerelease": True,
                    "assets": [
                        {"id": i, "name": n,
                         "url": f"http://127.0.0.1:{rel.port}/repos/{REPO}/releases/assets/{i}"}
                        for i, n in names.items()
                    ],
                }
                stable = {"tag_name": "v2.1.15", "prerelease": False, "assets": []}
                if self.path == f"/repos/{REPO}/releases/latest":
                    body = json.dumps(stable if rel.candidate_only else candidate).encode()
                elif self.path.startswith(f"/repos/{REPO}/releases?"):
                    body = json.dumps([candidate, stable]).encode()
                elif self.path.startswith(f"/repos/{REPO}/releases/assets/"):
                    i = int(self.path.rsplit("/", 1)[1])
                    body = {1: rel.manifest, 2: rel.sig, 3: rel.package}[i]
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def resign(self):
        self.manifest = json.dumps(self.manifest_obj, indent=2).encode()
        self.sig = base64.b64encode(self.key.sign(self.manifest)) + b"\n"

    def close(self):
        self.server.shutdown()


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("DISPLAY", ":99")  # fake apps need no real display
    monkeypatch.delenv("INVOCATION_ID", raising=False)  # not under systemd here
    host_port = _free_port()
    monkeypatch.setenv("CLOVER_TEST_HOST_PORT", str(host_port))
    clover_home = home / ".clover"
    install_dir = clover_home / "clover-c1"
    (install_dir / "apps" / "desktop").mkdir(parents=True)
    rel = Release(tmp_path)
    launched: list = []

    # No test here may reach the machine's real systemctl/launchctl: they get a
    # fake service manager that serves the unit file from the temp home.
    real_run = ds._run

    def fake_run(ctx, args, **kw):
        if args and args[0] in ("systemctl", "launchctl"):
            if ctx.command_log is not None:
                ctx.command_log.append(list(args))
            out = ""
            if args[:3] == ["systemctl", "--user", "cat"]:
                unit = home / ".config" / "systemd" / "user" / args[3]
                if not unit.is_file():
                    return subprocess.CompletedProcess(args, 1, "", "not found")
                out = unit.read_text(encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, out, "")
        return real_run(ctx, args, **kw)

    monkeypatch.setattr(ds, "_run", fake_run)

    def make_ctx(release=rel, token=TOKEN, **kw):
        base = dict(
            platform_key="linux-x64",
            home=home,
            clover_home=clover_home,
            install_dir=install_dir,
            api_base=f"http://127.0.0.1:{release.port}",
            repo=REPO,
            public_key_b64=release.public_b64,
            token_provider=lambda: token,
            host_port=host_port,
            confirm_timeout=15.0,
            min_alive=1.0,
            on_launch=launched.append,
        )
        base.update(kw)
        return ds.SwapContext(**base)

    yield type("E", (), dict(home=home, clover_home=clover_home, install_dir=install_dir,
                             rel=rel, ctx=make_ctx, launched=launched, tmp=tmp_path))
    ds.stop_launched(launched)
    rel.close()


def _old_linux_app(e):
    rel_dir = e.install_dir / "apps" / "desktop" / "release" / "linux-unpacked"
    rel_dir.mkdir(parents=True)
    (rel_dir / "clover").write_text("#!/bin/sh\n")
    nm = e.install_dir / "apps" / "desktop" / "node_modules"
    nm.mkdir()
    (nm / "x").write_text("x")
    entry = e.home / ".local" / "share" / "applications" / "clover.desktop"
    entry.parent.mkdir(parents=True)
    entry.write_text(
        "[Desktop Entry]\nType=Application\nName=Clover\nExec=clover desktop\n"
        "StartupWMClass=Clover\n"
    )
    old_data = e.home / ".config" / "Clover"
    old_data.mkdir()
    (old_data / "settings.json").write_text("{}")
    return rel_dir, nm, entry, old_data


def _new_root(e):
    return e.home / ".local" / "share" / "clover-desktop" / "app"


# ── cases ──────────────────────────────────────────────────────────────────

def test_fresh_install_launches_and_writes_receipt(env):
    r = ds.swap_desktop(env.ctx())
    assert r.status == "installed", r.message
    root = _new_root(env)
    assert (root / "clover-desktop").is_file()
    entry = env.home / ".local/share/applications/ca.cloverai.clover.desktop"
    text = entry.read_text()
    assert f"Exec={root / 'clover-desktop'} %U" in text
    assert "StartupWMClass=Clover" in text
    receipt = json.loads((env.clover_home / "desktop" / "swap-receipt.json").read_text())
    assert receipt["version"] == VERSION
    assert receipt["removed"] == []


def test_not_enough_disk_space_keeps_old_and_says_how_much(env, monkeypatch):
    rel_dir, nm, entry, old_data = _old_linux_app(env)
    real = ds.shutil.disk_usage
    monkeypatch.setattr(ds.shutil, "disk_usage",
                        lambda p: real(p)._replace(free=50 * 1024 * 1024))
    r = ds.swap_desktop(env.ctx())
    assert r.status == "kept_old" and "MB more free disk space" in r.message, r.message
    assert rel_dir.exists() and entry.exists()  # old app untouched
    assert not _new_root(env).exists()
    assert not list(_new_root(env).parent.glob(".clover-desktop-*")) if _new_root(env).parent.exists() else True


def test_space_check_never_blocks_when_unmeasurable(monkeypatch, tmp_path):
    def boom(p):
        raise OSError("no statvfs")
    monkeypatch.setattr(ds.shutil, "disk_usage", boom)
    assert ds._space_short_mb(tmp_path, {"size": 10}) == 0


def test_upgrade_removes_old_app_only_after_confirm(env):
    rel_dir, nm, entry, old_data = _old_linux_app(env)
    r = ds.swap_desktop(env.ctx())
    assert r.status == "installed", r.message
    assert not rel_dir.exists() and not entry.exists() and not nm.exists()
    # Old data left on disk; source tree and CLOVER_HOME untouched.
    assert (old_data / "settings.json").exists()
    assert (env.install_dir / "apps" / "desktop").is_dir()
    receipt = json.loads((env.clover_home / "desktop" / "swap-receipt.json").read_text())
    kinds = {x["id"] for x in receipt["removed"]}
    assert kinds == {"linux-launcher:clover.desktop", "old-build:apps/desktop/release"}
    for x in receipt["removed"]:
        assert Path(x["backup"]).exists()
    assert receipt["reclaimed"] == [str(nm)]


def test_new_app_fails_to_start_keeps_old(env):
    bad = Release(env.tmp, app_script=DEAD_APP)
    try:
        rel_dir, nm, entry, _ = _old_linux_app(env)
        r = ds.swap_desktop(env.ctx(release=bad))
        assert r.status == "kept_old"
        assert r.message.count(".") <= 2 and "\n" not in r.message
        assert rel_dir.exists() and entry.exists() and nm.exists()
        assert not _new_root(env).exists()
        assert not (env.home / ".local/share/applications/ca.cloverai.clover.desktop").exists()
    finally:
        bad.close()


def test_no_credential_private_release_keeps_old(env):
    """Private repo, no sign-in: the release is invisible (404), old app stays, plain message."""
    rel_dir, _, entry, _ = _old_linux_app(env)
    r = ds.swap_desktop(env.ctx(token=None))
    assert r.status == "kept_old"
    assert r.message == ds.MSG_NO_CREDENTIAL
    assert "\n" not in r.message
    assert rel_dir.exists() and entry.exists()
    assert all(auth is None for _, auth in env.rel.requests)  # never sent a made-up sign-in


def test_no_credential_public_release_installs(env):
    """Public repo: a computer with no GitHub sign-in still gets the new desktop app (Windows)."""
    env.rel.require_auth = False
    _old_linux_app(env)
    r = ds.swap_desktop(env.ctx(token=None))
    assert r.status == "installed", (r.status, r.message, r.detail)
    assert env.rel.requests and all(auth is None for _, auth in env.rel.requests)


def test_corrupted_package_refused(env):
    rel_dir, _, entry, _ = _old_linux_app(env)
    env.rel.package = env.rel.package[:-10] + b"0123456789"
    r = ds.swap_desktop(env.ctx())
    assert r.status == "kept_old" and rel_dir.exists() and entry.exists()
    assert not _new_root(env).exists()


def test_bad_signature_refused(env):
    rel_dir, _, _, _ = _old_linux_app(env)
    other = ed25519.Ed25519PrivateKey.generate()
    env.rel.sig = base64.b64encode(other.sign(env.rel.manifest))
    r = ds.swap_desktop(env.ctx())
    assert r.status == "kept_old" and rel_dir.exists()


def test_wrong_environment_refused(env):
    env.rel.manifest_obj["environment"] = "dev"
    env.rel.resign()
    r = ds.swap_desktop(env.ctx())
    assert r.status == "kept_old"


def test_missing_os_asset_keeps_old(env):
    env.rel.manifest_obj["assets"].pop("linux-x64")
    env.rel.resign()
    _old_linux_app(env)
    r = ds.swap_desktop(env.ctx())
    assert r.status == "kept_old"


def test_run_twice_is_noop(env):
    _old_linux_app(env)
    assert ds.swap_desktop(env.ctx()).status == "installed"
    n = len(env.rel.requests)
    receipt = (env.clover_home / "desktop" / "swap-receipt.json").read_text()
    r = ds.swap_desktop(env.ctx())
    assert r.status == "up_to_date"
    assert (env.clover_home / "desktop" / "swap-receipt.json").read_text() == receipt
    # only the manifest is fetched, never the package again
    assert not any(p.endswith("/assets/3") for p, _ in env.rel.requests[n:])


def test_rollback_restores_old_app(env):
    rel_dir, nm, entry, _ = _old_linux_app(env)
    entry_text = entry.read_text()
    assert ds.swap_desktop(env.ctx()).status == "installed"
    ds.stop_launched(env.launched)
    r = ds.rollback(env.ctx())
    assert r.status == "rolled_back", r.message
    assert (rel_dir / "clover").exists()
    assert entry.read_text() == entry_text
    assert not _new_root(env).exists()
    assert not (env.home / ".local/share/applications/ca.cloverai.clover.desktop").exists()
    assert ds.rollback(env.ctx()).status == "nothing_to_roll_back"


def test_rollback_restores_a_launcher_it_overwrote_even_if_not_recognised(env):
    """Windows 11 VM, 2026-12-04: the Start-menu Clover.lnk was not recognised
    as the old app's, the swap overwrote it in place, and rollback deleted it.
    Same class on Linux: an existing launcher at the new launcher's path."""
    entry = env.home / ".local/share/applications/ca.cloverai.clover.desktop"
    entry.parent.mkdir(parents=True)
    before = "[Desktop Entry]\nName=Clover\nExec=/opt/someone/else %U\n"
    entry.write_text(before, encoding="utf-8")
    assert ds.swap_desktop(env.ctx()).status == "installed"
    assert entry.read_text(encoding="utf-8") != before
    ds.stop_launched(env.launched)
    assert ds.rollback(env.ctx()).status == "rolled_back"
    assert entry.read_text(encoding="utf-8") == before


def test_rollback_removes_a_launcher_that_did_not_exist_before(env):
    entry = env.home / ".local/share/applications/ca.cloverai.clover.desktop"
    assert ds.swap_desktop(env.ctx()).status == "installed"
    assert entry.exists()
    ds.stop_launched(env.launched)
    assert ds.rollback(env.ctx()).status == "rolled_back"
    assert not entry.exists()


def test_windows_start_and_desktop_shortcuts_are_backed_up_before_overwrite(env, tmp_path):
    ctx = env.ctx(platform_key="windows-x64", appdata=tmp_path / "Roaming")
    start = tmp_path / "Roaming/Microsoft/Windows/Start Menu/Programs/Clover.lnk"
    desk = env.home / "Desktop" / "Clover.lnk"
    removed = [{"id": "windows-shortcut:Clover.lnk:Desktop", "path": str(desk), "backup": "x"}]
    places = ds.launcher_places(ctx, removed)
    assert set(places) == {start, desk}
    start.parent.mkdir(parents=True)
    start.write_bytes(b"old start lnk")
    saved = ds.backup_launchers(places, tmp_path / "bk")
    assert [s["path"] for s in saved] == [str(start)]
    assert Path(saved[0]["backup"]).read_bytes() == b"old start lnk"


def test_lnk_target_read_retries_an_empty_or_timed_out_answer(monkeypatch):
    import subprocess as sp
    calls = []

    def fake(script, env_extra, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise sp.TimeoutExpired("powershell", 30)
        if len(calls) == 2:
            return sp.CompletedProcess([], 0, stdout="", stderr="")
        return sp.CompletedProcess([], 0, stdout="C:\\old\\Clover.exe", stderr="")

    monkeypatch.setattr(ds, "_powershell", fake)
    monkeypatch.setattr(ds.time, "sleep", lambda s: None)
    assert ds._windows_lnk_target(Path("Clover.lnk")) == "C:\\old\\Clover.exe"
    assert len(calls) == 3


def test_credential_helper_with_no_output_means_no_sign_in(monkeypatch):
    import subprocess as sp
    seen = []

    def fake_run(args, **kw):
        seen.append(kw.get("env", {}))
        return sp.CompletedProcess(args, 0, stdout=None, stderr=None)

    monkeypatch.setattr(ds.subprocess, "run", fake_run)
    monkeypatch.setattr(ds.shutil, "which", lambda n: "/usr/bin/gh")
    assert ds.git_credential_token({}) is None
    assert all(e.get("GIT_TERMINAL_PROMPT") == "0" and e.get("GCM_INTERACTIVE") == "never" for e in seen)


def test_unrelated_launcher_with_same_name_is_not_removed(env):
    entry = env.home / ".local/share/applications/clover.desktop"
    entry.parent.mkdir(parents=True)
    entry.write_text("[Desktop Entry]\nName=Clover Something Else\nExec=/opt/other/clover\n")
    assert ds.swap_desktop(env.ctx()).status == "installed"
    assert entry.exists()


def test_swap_never_touches_gateway_or_clover_home(env):
    (env.clover_home / "config.yaml").write_text("model: x\n")
    (env.clover_home / "gateway.pid").write_text("1")
    calls: list = []
    r = ds.swap_desktop(env.ctx(command_log=calls))
    assert r.status == "installed"
    assert (env.clover_home / "config.yaml").read_text() == "model: x\n"
    assert (env.clover_home / "gateway.pid").read_text() == "1"
    assert not any("gateway" in " ".join(map(str, c)) for c in calls)
    touched = {p.name for p in env.clover_home.iterdir()}
    assert touched == {"config.yaml", "gateway.pid", "clover-c1", "desktop"}


# ── Clover Fork.app (bundle id ca.cloverai.desktop) is never touched ───────

FORK_ID = "ca.cloverai.desktop"  # the owner's own earlier app, NOT ours and NOT the old one


def _mac_app(p, bid):
    (p / "Contents" / "MacOS").mkdir(parents=True)
    (p / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": bid}))
    (p / "Contents" / "MacOS" / "Clover").write_text("fork-binary")
    return p


def _snapshot(root):
    return {str(f.relative_to(root)): f.read_bytes() for f in sorted(root.rglob("*")) if f.is_file()}


def test_new_app_id_is_not_the_clover_fork_id():
    assert ds.APP_ID == "ca.cloverai.clover"
    assert FORK_ID not in (ds.APP_ID, ds.OLD_APP_ID)
    assert ds.LINUX_LAUNCHER == "ca.cloverai.clover.desktop"
    assert ds.HOST_LAUNCH_AGENT == "ca.cloverai.clover.host"


def test_clover_fork_is_an_old_app_to_retire_but_never_ours(tmp_path):
    sys_apps = tmp_path / "Applications"
    home = tmp_path / "home"
    forks = [_mac_app(sys_apps / "Clover Fork.app", FORK_ID),
             _mac_app(home / "Applications" / "Clover Fork.app", FORK_ID)]
    ours = _mac_app(sys_apps / "Clover.app", ds.APP_ID)
    other = _mac_app(sys_apps / "Clover Other.app", "com.example.notclover")
    found = ds.old_app_identifiers("macos-universal", home=home, install_dir=tmp_path / "i",
                                   system_applications=sys_apps)
    paths = {f.path for f in found}
    assert set(forks) <= paths
    assert ours not in paths and other not in paths
    for f in forks:
        assert not ds.is_our_app(f)


def _fork_env(env, tmp_path, monkeypatch):
    """The swap fixture ships a Linux package, so the Mac old-app finder is
    pointed at a real Clover Fork.app bundle to drive the real swap path."""
    sys_apps = tmp_path / "Applications"
    fork = _mac_app(sys_apps / "Clover Fork.app", FORK_ID)
    (fork / "Contents" / "MacOS" / "helper").write_text("h")
    real = ds.old_app_identifiers

    def finder(*a, **k):
        return [*real(*a, **k),
                *real("macos-universal", home=env.home, install_dir=tmp_path / "i",
                      system_applications=sys_apps)]
    monkeypatch.setattr(ds, "old_app_identifiers", finder)
    return sys_apps, fork


def test_swap_quits_and_moves_clover_fork_and_rollback_restores_it(env, tmp_path, monkeypatch):
    sys_apps, fork = _fork_env(env, tmp_path, monkeypatch)
    before = _snapshot(fork)
    alive = {5001: str(fork / "Contents" / "MacOS" / "Clover"),
             5002: str(fork / "Contents" / "MacOS" / "helper"),
             5999: "/Applications/Other.app/Contents/MacOS/Other"}
    killed: list = []

    def killer(pid, force):
        killed.append(pid)
        alive.pop(pid, None)

    ctx = env.ctx(process_lister=lambda: list(alive.items()), process_killer=killer)
    r = ds.swap_desktop(ctx)
    assert r.status == "installed", (r.message, r.detail)
    assert not fork.exists()
    assert {5001, 5002} <= set(killed) and 5999 in alive and 5999 not in killed
    rec = ds.read_receipt(ctx)
    assert any(x["path"] == str(fork) for x in rec["removed"])
    ds.stop_launched(env.launched)
    rb = ds.rollback(ctx)
    assert rb.status == "rolled_back"
    assert _snapshot(fork) == before


def test_old_app_that_cannot_be_quit_is_reported_with_its_path(env, tmp_path, monkeypatch):
    sys_apps, fork = _fork_env(env, tmp_path, monkeypatch)
    stuck = {5001: str(fork / "Contents" / "MacOS" / "Clover")}
    ctx = env.ctx(process_lister=lambda: list(stuck.items()),
                  process_killer=lambda pid, force: None, cleanup_timeout=1.0)
    r = ds.swap_desktop(ctx)
    assert str(fork) in r.detail and "could not be quit" in r.detail
    assert str(fork) in r.message  # never a bare success


# ── other OS identifier rules (pure, no launch) ────────────────────────────

def test_macos_old_app_matched_by_bundle_id(tmp_path):
    def app(p, bid):
        (p / "Contents").mkdir(parents=True)
        (p / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": bid}))
        return p
    sys_apps = tmp_path / "Applications"
    home = tmp_path / "home"
    old = app(sys_apps / "Clover.app", "com.cloverc1.clover")
    fork = app(sys_apps / "Clover Fork.app", "ca.cloverai.desktop")
    other = app(home / "Applications" / "Clover.app", "com.example.notclover")
    found = ds.old_app_identifiers("macos-universal", home=home, install_dir=tmp_path / "i",
                                   system_applications=sys_apps)
    paths = {f.path for f in found}
    assert old in paths and other not in paths
    assert fork in paths  # old builds are retired too


def test_windows_old_shortcuts_matched_by_target(tmp_path):
    home = tmp_path / "home"
    install_dir = tmp_path / "AppData/Local/clover/clover-c1"
    appdata = home / "AppData/Roaming"
    start = appdata / "Microsoft/Windows/Start Menu/Programs/Clover.lnk"
    desk = home / "Desktop/Clover.lnk"
    for p in (start, desk):
        p.parent.mkdir(parents=True)
        p.write_bytes(b"lnk")
    old_exe = install_dir / "apps/desktop/release/win-unpacked/Clover.exe"
    targets = {start: str(old_exe), desk: r"C:\Somewhere\Else.exe"}
    found = ds.old_app_identifiers("windows-x64", home=home, install_dir=install_dir,
                                   appdata=appdata, lnk_target=lambda p: targets[p])
    paths = {f.path for f in found}
    assert start in paths and desk not in paths


# ── `clover desktop` routing (real CLI parser) ─────────────────────────────

def _parse(argv):
    import argparse
    from clover_cli.subcommands.gui import build_gui_parser
    p = argparse.ArgumentParser()
    sp = p.add_subparsers()
    build_gui_parser(sp, cmd_gui=lambda a: None)
    return p.parse_args(argv)


def test_clover_desktop_rollback_routes_to_receipt(env, monkeypatch, capsys):
    from clover_cli import main as hm
    _old_linux_app(env)
    assert ds.swap_desktop(env.ctx()).status == "installed"
    ds.stop_launched(env.launched)
    monkeypatch.setattr(ds, "context_from_install", lambda root, **k: env.ctx())
    hm.cmd_gui(_parse(["desktop", "--rollback"]))
    assert "previous desktop app is back" in capsys.readouterr().out
    assert (env.install_dir / "apps/desktop/release/linux-unpacked/clover").exists()


def test_clover_desktop_build_only_installs_prebuilt_never_compiles(env, monkeypatch):
    from clover_cli import main as hm
    monkeypatch.setattr(ds, "context_from_install", lambda root, **k: env.ctx())
    monkeypatch.setattr(hm, "_run_logged_subprocess",
                        lambda *a, **k: pytest.fail("must not compile Electron"), raising=False)
    hm.cmd_gui(_parse(["desktop", "--build-only"]))
    assert (_new_root(env) / "clover-desktop").exists()


# ── release candidate tag (config.yaml updates.desktop_release) ───────────

def test_default_config_installs_latest():
    from clover_cli.config_defaults import DEFAULT_CONFIG

    assert ds.update_settings(DEFAULT_CONFIG) == (None, None)


def test_default_skips_a_candidate_that_is_not_latest(env):
    env.rel.candidate_only = True
    r = ds.swap_desktop(env.ctx())
    assert r.status == "kept_old"
    assert not _new_root(env).exists()


def test_config_tag_installs_the_candidate(env, monkeypatch):
    env.rel.candidate_only = True
    cfg = {"updates": {"desktop_release": f"v{VERSION}"}}
    ctx = ds.context_from_install(env.install_dir, clover_home=env.clover_home, config=cfg)
    assert ctx.release_tag == f"v{VERSION}"
    live = env.ctx(release_tag=ctx.release_tag)
    r = ds.swap_desktop(live)
    assert r.status == "installed", (r.message, r.detail)
    paths = [p for p, _ in env.rel.requests]
    assert not any(p.endswith("/releases/latest") for p in paths)
    assert json.loads(ds.receipt_path(live).read_text())["version"] == VERSION


def test_unknown_tag_keeps_old_app(env):
    rel_dir, *_ = _old_linux_app(env)
    r = ds.swap_desktop(env.ctx(release_tag="v9.9.9-rc.9"))
    assert r.status == "kept_old"
    assert r.message == ds.MSG_DOWNLOAD
    assert rel_dir.exists()


def test_flag_beats_config_tag(env):
    cfg = {"updates": {"desktop_release": "v1-from-config"}}
    ctx = ds.context_from_install(env.install_dir, clover_home=env.clover_home,
                                  release_tag="v2-from-flag", config=cfg)
    assert ctx.release_tag == "v2-from-flag"


def test_test_feed_gets_no_github_sign_in_and_still_needs_our_signature(env):
    env.rel.require_auth = False
    cfg = {"updates": {"desktop_feed_url": f"http://127.0.0.1:{env.rel.port}/"}}
    ctx = ds.context_from_install(env.install_dir, clover_home=env.clover_home, config=cfg)
    assert ctx.api_base == f"http://127.0.0.1:{env.rel.port}"
    calls = []
    live = env.ctx(token_provider=None)
    live.token_provider = None
    import clover_cli.desktop_swap as mod
    orig = mod.git_credential_token
    mod.git_credential_token = lambda *a, **k: calls.append(1) or TOKEN
    try:
        r = ds.swap_desktop(live)
        assert r.status == "installed", (r.message, r.detail)
        assert calls == []  # no credential lookup for a non-GitHub feed
        assert all(auth is None for _, auth in env.rel.requests)
        # A feed can't swap in other code: a key mismatch is refused.
        other = ed25519.Ed25519PrivateKey.generate().public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        ds.stop_launched(env.launched)
        ds.rollback(live)
        bad = env.ctx(token_provider=None, public_key_b64=base64.b64encode(other).decode())
        bad.token_provider = None
        assert ds.swap_desktop(bad).message == ds.MSG_VERIFY
    finally:
        mod.git_credential_token = orig


def test_clover_update_passes_the_config_tag(env, monkeypatch):
    """`clover update` (and chat /update) builds its swap context from
    config.yaml, so the candidate tag reaches the downloader."""
    from clover_cli import update_cmd

    seen = {}

    def fake_swap(ctx):
        seen["tag"] = ctx.release_tag
        return ds.SwapResult("up_to_date", ds.MSG_UP_TO_DATE)

    monkeypatch.setattr(ds, "swap_desktop", fake_swap)
    monkeypatch.setattr(ds, "update_settings", lambda config=None: ("v2.1.16-rc.1", None))
    assert update_cmd._swap_to_prebuilt_desktop() is True
    assert seen["tag"] == "v2.1.16-rc.1"


def test_executable_name_comes_from_the_manifest(env):
    """Packaging may rename the app binary; the swap launches and links
    whatever the manifest's ``exec`` names, never a hard-coded name."""
    rel = env.rel
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data, mode in [
            ("clover-desktop/Clover-Renamed", GOOD_APP.format(version=VERSION).encode(), 0o755),
            ("clover-desktop/resources/clover.png", b"png", 0o644),
        ]:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = mode
            tf.addfile(ti, io.BytesIO(data))
    rel.package = buf.getvalue()
    a = rel.manifest_obj["assets"]["linux-x64"]
    a.update(sha256=hashlib.sha256(rel.package).hexdigest(), size=len(rel.package),
             exec="clover-desktop/Clover-Renamed")
    rel.resign()
    r = ds.swap_desktop(env.ctx())
    assert r.status == "installed", (r.message, r.detail)
    exe = _new_root(env) / "Clover-Renamed"
    rec = json.loads(ds.receipt_path(env.ctx()).read_text())
    assert rec["exec"] == str(exe)
    entry = (env.home / ".local/share/applications/ca.cloverai.clover.desktop").read_text()
    assert f"Exec={exe} %U" in entry
    assert ds.swap_desktop(env.ctx()).status == "up_to_date"


def test_released_updater_cannot_put_the_old_launchers_back(env, monkeypatch):
    """The updater users run today (5a52b0f6) reloads linux_desktop_entry /
    desktop_app_entry from the pulled code and calls them after the desktop
    step. Once the prebuilt app is installed they must write nothing."""
    import importlib

    from clover_cli import desktop_app_entry, linux_desktop_entry

    monkeypatch.setenv("CLOVER_HOME", str(env.clover_home))
    _old_linux_app(env)
    assert ds.swap_desktop(env.ctx()).status == "installed"
    old_entry = env.home / ".local/share/applications/clover.desktop"
    assert not old_entry.exists()
    importlib.reload(linux_desktop_entry)
    importlib.reload(desktop_app_entry)
    monkeypatch.setattr(linux_desktop_entry, "is_supported", lambda: True)
    assert linux_desktop_entry.install_desktop_entry(env.install_dir) is None
    assert not old_entry.exists()
    assert desktop_app_entry.install_windows_desktop_entry(
        env.install_dir / "apps/desktop", custom_shortcut_paths=[env.tmp / "Clover.lnk"]) == []
    assert desktop_app_entry.install_macos_desktop_entry(
        env.install_dir / "apps/desktop", preferred_dest=env.tmp / "Applications") is None
    assert not (env.tmp / "Clover.lnk").exists() and not (env.tmp / "Applications").exists()


def test_release_without_desktop_assets_says_not_shipped(env):
    """Core can ship (merge to main) before the packages are attached to the
    latest release: users keep the old app and hear 'no new app yet'."""
    env.rel.candidate_only = True  # latest = v2.1.15 with no assets
    rel_dir, *_ = _old_linux_app(env)
    r = ds.swap_desktop(env.ctx())
    assert r.status == "kept_old" and r.message == ds.MSG_NOT_SHIPPED
    assert rel_dir.exists()


def test_launcher_failure_after_confirm_still_writes_receipt_and_rolls_back(env, monkeypatch):
    """Windows 11 VM, 2026-12-04: the shortcut writer raised AFTER the old app
    was moved aside, so no receipt was written and the old app was stranded."""
    rel_dir, _, entry, _ = _old_linux_app(env)

    def boom(*a, **k):
        raise OSError("shortcut writer failed")

    monkeypatch.setattr(ds, "_write_launchers", boom)
    r = ds.swap_desktop(env.ctx())
    assert r.status == "installed"
    rec = json.loads(ds.receipt_path(env.ctx()).read_text())
    assert any("launchers" in e for e in rec["errors"])
    assert {x["id"] for x in rec["removed"]} >= {"old-build:apps/desktop/release"}
    ds.stop_launched(env.launched)
    assert ds.rollback(env.ctx()).status == "rolled_back"
    assert (rel_dir / "clover").exists() and entry.exists()


def test_reinstall_restarts_the_registered_host_inside_root_only(env, tmp_path):
    """The app starts its PC-side service only when none is registered. When
    the swap replaces an earlier install, it restarts the registered one —
    and never a registration that points outside the install root."""
    root = _new_root(env)
    marker = tmp_path / "host-started"
    script = root / "resources" / "host.sh"
    script.parent.mkdir(parents=True)
    script.write_text(f"#!/bin/sh\necho started > {marker}\n")
    script.chmod(0o755)
    win = env.ctx(platform_key="windows-x64", registry_reader=lambda name: f'"{script}" serve --port 19222')
    assert ds.restart_registered_host(win, root) == "windows-run-key"
    for _ in range(50):
        if marker.exists():
            break
        time.sleep(0.05)
    assert marker.exists()
    elsewhere = env.ctx(platform_key="windows-x64",
                        registry_reader=lambda name: '"C:\\\\Other\\\\clover-hostw.exe" serve')
    assert ds.restart_registered_host(elsewhere, root) is None
    assert ds.restart_registered_host(env.ctx(platform_key="windows-x64",
                                              registry_reader=lambda n: None), root) is None


def test_rollback_drops_the_login_entry_only_when_it_points_into_the_app(env):
    root = _new_root(env)
    deleted = []
    ctx = env.ctx(platform_key="windows-x64",
                  registry_reader=lambda n: f'"{root}\\\\resources\\\\clover-hostw.exe" serve --port 19222',
                  registry_deleter=deleted.append)
    assert ds.forget_registered_host(ctx, root) is True and deleted == ["CloverDesktopHost"]
    other = env.ctx(platform_key="windows-x64", registry_reader=lambda n: '"C:\\\\Else\\\\h.exe" serve',
                    registry_deleter=deleted.append)
    assert ds.forget_registered_host(other, root) is False and deleted == ["CloverDesktopHost"]
    assert ds.forget_registered_host(env.ctx(), root) is False  # linux: nothing to do here


def test_rollback_unregisters_the_linux_service_only_when_it_points_into_the_app(env):
    root = _new_root(env)
    unit = env.home / ".config/systemd/user/clover-desktop-host.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(f"[Service]\nExecStart={root}/resources/clover-host/clover-host serve --port 19222\n")
    log: list = []
    ctx = env.ctx(command_log=log, env={"XDG_CONFIG_HOME": str(env.home / ".config")})
    assert ds.forget_registered_host(ctx, root) is True
    assert not unit.exists()
    assert ["systemctl", "--user", "disable", "--now", "clover-desktop-host.service"] in log
    unit.write_text("[Service]\nExecStart=/opt/other/clover-host serve\n")
    assert ds.forget_registered_host(ctx, root) is False and unit.exists()


# ── Windows Start-menu shortcut vs rollback (Windows 11 VM, rc2 W5, 3/3) ────
# A .lnk is modelled as a text file holding its target; ctx.lnk_reader /
# ctx.lnk_writer are the seam (no COM on Linux), like old_app_identifiers'
# lnk_target.

def _fake_lnk_read(p):
    try:
        return Path(p).read_text(encoding="utf-8") or None
    except OSError:
        return None


def _fake_lnk_write(exe, places):
    for p in places:
        Path(p).parent.mkdir(parents=True, exist_ok=True)
        Path(p).write_text(str(exe), encoding="utf-8")


def _win(env, monkeypatch, *, start_lnk=True, rewrite_on_launch=True):
    """An old Windows install (release\\win-unpacked\\Clover.exe + Desktop and,
    optionally, Start-menu Clover.lnk on it) and a ctx whose fake new app
    rewrites the Start-menu shortcut to itself when it starts, as Electron's
    toast shortcut does."""
    roaming, local = env.tmp / "Roaming", env.tmp / "Local"
    real_unpack = ds._unpack  # the fake app is a tarball with a runnable script
    monkeypatch.setattr(ds, "_unpack", lambda c, a, st, top=None: real_unpack(
        ds.SwapContext(**{**c.__dict__, "platform_key": "linux-x64"}), a, st, top))
    env.rel.manifest_obj["assets"]["windows-x64"] = dict(env.rel.manifest_obj["assets"]["linux-x64"])
    env.rel.resign()
    old_exe = env.install_dir / "apps/desktop/release/win-unpacked/Clover.exe"
    old_exe.parent.mkdir(parents=True)
    old_exe.write_text("old")
    start = roaming / "Microsoft/Windows/Start Menu/Programs/Clover.lnk"
    desk = env.home / "Desktop/Clover.lnk"
    for p in ([start, desk] if start_lnk else [desk]):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(old_exe), encoding="utf-8")
    new_root = local / "Programs/Clover Desktop"

    def on_launch(proc):
        env.launched.append(proc)
        if rewrite_on_launch:
            _fake_lnk_write(new_root / "clover-desktop", [start])

    e = dict(env.ctx().env)
    e["XDG_CONFIG_HOME"] = str(roaming)  # fake app writes last-launch.json under %APPDATA%
    ctx = lambda: env.ctx(platform_key="windows-x64", appdata=roaming, local_appdata=local, env=e,
                          lnk_reader=_fake_lnk_read, lnk_writer=_fake_lnk_write, on_launch=on_launch,
                          registry_reader=lambda n: None, registry_deleter=lambda n: None)
    return ctx, old_exe, start, desk, new_root


def test_windows_start_shortcut_rewritten_by_new_app_at_launch_is_old_again_after_rollback(env, monkeypatch):
    ctx, old_exe, start, desk, new_root = _win(env, monkeypatch)
    r = ds.swap_desktop(ctx())
    assert r.status == "installed", (r.message, r.detail)
    rec = ds.read_receipt(ctx())
    assert {x["path"] for x in rec["removed"] if x["id"].startswith("windows-shortcut:")} == {str(start), str(desk)}
    ds.stop_launched(env.launched)
    assert ds.rollback(ctx()).status == "rolled_back"
    assert start.read_text() == str(old_exe) and desk.read_text() == str(old_exe)
    assert old_exe.exists() and not new_root.exists()


def test_windows_start_shortcut_rewritten_later_is_old_again_after_rollback(env, monkeypatch):
    ctx, old_exe, start, desk, new_root = _win(env, monkeypatch, rewrite_on_launch=False)
    assert ds.swap_desktop(ctx()).status == "installed"
    # ~27 s later (fresh-install timing) the app writes its toast shortcut again.
    _fake_lnk_write(new_root / "clover-desktop", [start])
    ds.stop_launched(env.launched)
    assert ds.rollback(ctx()).status == "rolled_back"
    assert start.read_text() == str(old_exe)


def test_windows_rollback_never_leaves_a_shortcut_on_a_missing_app(env, monkeypatch):
    """Even if the backup copy itself is already the new app's (old order),
    rollback repairs the shortcut to the old exe it recorded."""
    ctx, old_exe, start, desk, new_root = _win(env, monkeypatch)
    assert ds.swap_desktop(ctx()).status == "installed"
    rec = ds.read_receipt(ctx())
    for r in rec["replaced_launchers"]:
        Path(r["backup"]).write_text(str(new_root / "clover-desktop"))
    ds.stop_launched(env.launched)
    ds.rollback(ctx())
    for p in (start, desk):
        assert not p.exists() or Path(p.read_text()).exists()
    assert start.read_text() == str(old_exe)


def test_windows_failed_start_changes_nothing_and_leaves_no_backups(env, monkeypatch):
    env.rel.package = _tarball(DEAD_APP.format(version=VERSION))
    for a in env.rel.manifest_obj["assets"].values():
        a["sha256"] = hashlib.sha256(env.rel.package).hexdigest()
        a["size"] = len(env.rel.package)
    env.rel.resign()
    ctx, old_exe, start, desk, new_root = _win(env, monkeypatch)
    r = ds.swap_desktop(ctx())
    assert r.status == "kept_old" and r.detail.startswith("exited"), (r.message, r.detail)
    assert start.read_text() == str(old_exe) and desk.read_text() == str(old_exe)
    assert old_exe.exists() and not new_root.exists()
    assert ds.read_receipt(ctx()) is None
    assert not (env.clover_home / "desktop/backup").exists() or not any(
        (env.clover_home / "desktop/backup").rglob("*"))
    assert ds.rollback(ctx()).status == "nothing_to_roll_back"


def test_windows_no_start_shortcut_before_means_none_after_rollback(env, monkeypatch):
    ctx, old_exe, start, desk, new_root = _win(env, monkeypatch, start_lnk=False)
    assert ds.swap_desktop(ctx()).status == "installed"
    assert start.exists()
    ds.stop_launched(env.launched)
    assert ds.rollback(ctx()).status == "rolled_back"
    assert not start.exists()
    assert desk.read_text() == str(old_exe)


# ── failed start: the new app's own launch registrations are undone ─────────
# rc3 VM W5-fail: the new app registers its PC-side service at launch (HKCU
# Run CloverDesktopHost -> <new root>\resources\clover-hostw.exe) and may make
# ~/.clover-desktop. A failed start removed the app but left both behind.

class _FakeRunKey:
    """HKCU ...\\Run as a dict; reader/writer/deleter seams."""

    def __init__(self, initial=None):
        self.values = dict(initial or {})

    def read(self, name):
        return self.values.get(name)

    def write(self, name, value):
        self.values[name] = value

    def delete(self, name):
        self.values.pop(name, None)


def _failing_win(env, monkeypatch, run_key, *, make_data=True):
    """Windows ctx whose fake new app registers its host and makes its data
    folder at launch, then never shows a window (so the start is not confirmed)."""
    ctx, old_exe, start, desk, new_root = _win(env, monkeypatch)
    data = env.home / ".clover-desktop"

    def on_launch(proc):
        env.launched.append(proc)
        _fake_lnk_write(new_root / "clover-desktop", [start])
        run_key.write("CloverDesktopHost",
                      f'"{new_root}\\resources\\clover-hostw.exe" serve --port 19222')
        if make_data:
            data.mkdir(exist_ok=True)

    env.rel.package = _tarball(DEAD_APP.format(version=VERSION))
    for a in env.rel.manifest_obj["assets"].values():
        a["sha256"] = hashlib.sha256(env.rel.package).hexdigest()
        a["size"] = len(env.rel.package)
    env.rel.resign()
    base = ctx

    def mk():
        c = base()
        c.on_launch = on_launch
        c.registry_reader, c.registry_writer, c.registry_deleter = run_key.read, run_key.write, run_key.delete
        return c
    return mk, old_exe, start, desk, new_root, data


def test_windows_failed_start_removes_the_host_entry_the_new_app_registered(env, monkeypatch):
    run_key = _FakeRunKey({"OneDrive": "onedrive.exe"})
    ctx, old_exe, start, desk, new_root, data = _failing_win(env, monkeypatch, run_key)
    r = ds.swap_desktop(ctx())
    assert r.status == "kept_old" and r.detail.startswith("exited"), (r.message, r.detail)
    assert run_key.values == {"OneDrive": "onedrive.exe"}
    assert not data.exists()  # made by the failed launch and empty
    assert start.read_text() == str(old_exe) and desk.read_text() == str(old_exe)
    assert old_exe.exists() and not new_root.exists()
    assert ds.read_receipt(ctx()) is None
    assert ds.rollback(ctx()).status == "nothing_to_roll_back"


def test_windows_failed_start_leaves_a_host_entry_that_existed_before_exactly_as_it_was(env, monkeypatch):
    before = '"C:\\Elsewhere\\clover-hostw.exe" serve --port 19222'
    run_key = _FakeRunKey({"CloverDesktopHost": before})
    ctx, old_exe, start, desk, new_root, data = _failing_win(env, monkeypatch, run_key)
    data.mkdir()
    (data / "host.db").write_text("user data")
    r = ds.swap_desktop(ctx())
    assert r.status == "kept_old" and r.detail.startswith("exited"), r.detail
    assert run_key.values == {"CloverDesktopHost": before}
    assert (data / "host.db").read_text() == "user data"


def test_windows_failed_start_removes_the_host_data_the_failed_launch_created(env, monkeypatch):
    """Win11 VM vm2: the new app's host writes clover.db, identity.json, token and
    a default bot workspace into ~/.clover-desktop within seconds of launch. All of
    it is the failed launch's own output, so it goes with the app."""
    run_key = _FakeRunKey()
    ctx, old_exe, start, desk, new_root, data = _failing_win(env, monkeypatch, run_key)
    real = ctx

    def mk():
        c = real()
        inner = c.on_launch

        def on_launch(proc):
            inner(proc)
            (data / "bots/b1/workspace").mkdir(parents=True)
            (data / "bots/b1/workspace/.gitignore").write_text("x")
            (data / "clover.db").write_text("db")
            (data / "token").write_text("t")
        c.on_launch = on_launch
        return c
    r = ds.swap_desktop(mk())
    assert r.status == "kept_old" and r.detail.startswith("exited"), r.detail
    assert not data.exists()
    assert "CloverDesktopHost" not in run_key.values


def test_windows_failed_start_removes_read_only_git_objects_too(env, monkeypatch):
    """Win11 VM vm2 attempt 3: git leaves its object files read-only, and a plain
    rmtree stops there on Windows, leaving ~/.clover-desktop/bots/.../.git behind.
    Modelled on Linux with read-only folders (what blocks a delete here)."""
    run_key = _FakeRunKey()
    ctx, old_exe, start, desk, new_root, data = _failing_win(env, monkeypatch, run_key)
    real = ctx

    def mk():
        c = real()
        inner = c.on_launch

        def on_launch(proc):
            inner(proc)
            obj = data / "bots/b1/workspace/.git/objects/8a"
            obj.mkdir(parents=True)
            (obj / "1e83").write_text("blob")
            os.chmod(obj / "1e83", 0o444)
            os.chmod(obj, 0o555)
        c.on_launch = on_launch
        return c
    try:
        r = ds.swap_desktop(mk())
        assert r.status == "kept_old" and r.detail.startswith("exited"), r.detail
        assert not data.exists(), r.detail
    finally:
        for d, _, _ in os.walk(data):
            os.chmod(d, 0o755)


def test_read_only_tree_removal_works_on_the_python_3_11_path(tmp_path, monkeypatch):
    """Windows installs run Python 3.11 (no rmtree onexc): cover that branch."""
    monkeypatch.setattr(ds.sys, "version_info", (3, 11, 16))
    real = shutil.rmtree

    def no_onexc(path, ignore_errors=False, onerror=None, **kw):
        assert "onexc" not in kw
        return real(path, ignore_errors=ignore_errors, onerror=onerror)
    monkeypatch.setattr(ds.shutil, "rmtree", no_onexc)
    obj = tmp_path / "d/.git/objects/8a"
    obj.mkdir(parents=True)
    (obj / "x").write_text("blob")
    os.chmod(obj / "x", 0o444)
    os.chmod(obj, 0o555)
    try:
        ds._rmtree_writable(tmp_path / "d")
        assert not (tmp_path / "d").exists()
    finally:
        if obj.exists():
            os.chmod(obj, 0o755)


def test_windows_failed_start_keeps_a_new_data_folder_holding_anything_older_than_the_launch(env, monkeypatch):
    """In doubt (a file in it predates the launch, e.g. put back by a sync tool), leave it."""
    run_key = _FakeRunKey()
    ctx, old_exe, start, desk, new_root, data = _failing_win(env, monkeypatch, run_key)
    real = ctx

    def mk():
        c = real()
        inner = c.on_launch

        def on_launch(proc):
            inner(proc)
            f = data / "keys.json"
            f.write_text("{}")
            os.utime(f, (time.time() - 3600, time.time() - 3600))
        c.on_launch = on_launch
        return c
    r = ds.swap_desktop(mk())
    assert r.status == "kept_old" and r.detail.startswith("exited"), r.detail
    assert (data / "keys.json").exists()
    assert "kept" in r.detail
    assert "CloverDesktopHost" not in run_key.values


def test_windows_failed_start_removes_the_new_app_window_data_it_created(env, monkeypatch):
    """Same rule for the new app's own user-data folder (%APPDATA%\\Clover Desktop);
    the OLD app's data (%APPDATA%\\Clover) is never touched."""
    run_key = _FakeRunKey()
    ctx, old_exe, start, desk, new_root, data = _failing_win(env, monkeypatch, run_key)
    ud = env.tmp / "Roaming" / "Clover Desktop"
    old_ud = env.tmp / "Roaming" / "Clover"
    old_ud.mkdir(parents=True)
    (old_ud / "settings.json").write_text("{}")
    real = ctx

    def mk():
        c = real()
        inner = c.on_launch

        def on_launch(proc):
            inner(proc)
            (ud / "Local Storage").mkdir(parents=True)
            (ud / "Preferences").write_text("{}")
        c.on_launch = on_launch
        return c
    assert not ud.exists()
    r = ds.swap_desktop(mk())
    assert r.status == "kept_old" and r.detail.startswith("exited"), r.detail
    assert not ud.exists()
    assert (old_ud / "settings.json").read_text() == "{}"


def test_linux_failed_start_removes_the_user_service_the_new_app_registered(env, monkeypatch):
    ran: list = []  # never the real user systemd
    monkeypatch.setattr(ds, "_run", lambda ctx, args, **kw: ran.append(list(args)) or subprocess.CompletedProcess(args, 0, "", ""))
    unit = env.home / ".config/systemd/user/clover-desktop-host.service"
    root = _new_root(env)
    app = DEAD_APP.replace(
        "exit 3",
        f'mkdir -p "{unit.parent}" && printf "[Service]\\nExecStart={root}/resources/clover-host serve\\n" > "{unit}"\nexit 3')
    bad = Release(env.tmp, app_script=app)
    try:
        rel_dir, nm, entry, _ = _old_linux_app(env)
        log: list = []
        r = ds.swap_desktop(env.ctx(release=bad, command_log=log))
        assert r.status == "kept_old" and r.detail.startswith("exited"), r.detail
        assert not unit.exists()
        assert ["systemctl", "--user", "disable", "--now", "clover-desktop-host.service"] in ran
        assert rel_dir.exists() and entry.exists()
    finally:
        bad.close()


def test_linux_failed_start_leaves_a_user_service_that_existed_before(env, monkeypatch):
    ran: list = []  # never the real user systemd
    monkeypatch.setattr(ds, "_run", lambda ctx, args, **kw: ran.append(list(args)) or subprocess.CompletedProcess(args, 0, "", ""))
    unit = env.home / ".config/systemd/user/clover-desktop-host.service"
    unit.parent.mkdir(parents=True)
    before = "[Service]\nExecStart=/opt/other/clover-host serve\n"
    unit.write_text(before)
    root = _new_root(env)
    app = DEAD_APP.replace(
        "exit 3", f'printf "[Service]\\nExecStart={root}/resources/clover-host serve\\n" > "{unit}"\nexit 3')
    bad = Release(env.tmp, app_script=app)
    try:
        _old_linux_app(env)
        r = ds.swap_desktop(env.ctx(release=bad, command_log=[]))
        assert r.status == "kept_old" and r.detail.startswith("exited"), r.detail
        assert unit.read_text() == before
    finally:
        bad.close()


# ── failed start: cleanup waits for the new app's processes, retries, verifies ─
# final-2.1.16 Win11 VM W5-fail (1 of 3): Programs\Clover Desktop\Clover.exe and
# %APPDATA%\Clover Desktop stayed. The main Clover process outlived its children
# by ~2 s; the single stop pass never re-checked, and the deletes ignored errors,
# yet the message still said nothing was changed.

class _FakeProcs:
    """Process table seam: {pid: exe}. A pid in ``stubborn`` ignores the first
    ``stubborn[pid]`` stop calls. ``late`` pids appear after N scans. While any
    process with an exe under ``holds`` is alive, deleting there fails (Windows lock)."""

    def __init__(self, procs, stubborn=None, late=None):
        self.procs = dict(procs)
        self.stubborn = dict(stubborn or {})
        self.late = dict(late or {})  # pid -> (scan number, exe)
        self.scans = 0
        self.killed: list = []

    def list(self):
        self.scans += 1
        for pid, (n, exe) in list(self.late.items()):
            if self.scans >= n:
                self.procs[pid] = exe
                del self.late[pid]
        return list(self.procs.items())

    def kill(self, pid, force):
        self.killed.append((pid, force))
        if self.stubborn.get(pid, 0) > 0:
            self.stubborn[pid] -= 1
            return
        self.procs.pop(pid, None)


def _locking_remover(procs, root_of):
    real = ds._rmtree_writable

    def rm(path):
        r = str(root_of())
        if any(str(exe).startswith(r) for exe in procs.procs.values()):
            raise PermissionError(13, "in use by another process", str(path))
        real(path)
    return rm


def _failing_with_procs(env, monkeypatch, procs, **seams):
    run_key = _FakeRunKey()
    ctx, old_exe, start, desk, new_root, data = _failing_win(env, monkeypatch, run_key)
    ud = env.tmp / "Roaming" / "Clover Desktop"
    monkeypatch.setattr(ds, "_sleep", lambda s: None)
    real = ctx

    def mk():
        c = real()
        inner = c.on_launch

        def on_launch(proc):
            inner(proc)
            (ud / "Session Storage").mkdir(parents=True, exist_ok=True)
            (ud / "DIPS").write_text("x")
            procs.procs.setdefault(4242, str(new_root / "Clover.exe"))
        c.on_launch = on_launch
        c.process_lister = procs.list
        c.process_killer = procs.kill
        for k, v in seams.items():
            setattr(c, k, v)
        return c
    return mk, old_exe, new_root, data, ud, run_key


def test_windows_failed_start_rescans_until_a_surviving_process_is_gone_then_folders_are_gone(env, monkeypatch):
    """(a) the main process ignores the first stop and a helper appears late:
    the re-scan catches both, and only then do the folders go."""
    procs = _FakeProcs({}, stubborn={4242: 2}, late={})
    holder = {}
    mk, old_exe, new_root, data, ud, run_key = _failing_with_procs(
        env, monkeypatch, procs, tree_remover=_locking_remover(procs, lambda: holder["root"]))
    holder["root"] = None
    c = mk()
    holder["root"] = ds.install_root(c)
    procs.late = {4343: (3, str(holder["root"] / "resources" / "clover-hostw.exe"))}
    r = ds.swap_desktop(c)
    assert r.status == "kept_old" and r.detail.startswith("exited"), (r.message, r.detail)
    assert procs.procs == {}
    assert {pid for pid, _ in procs.killed} == {4242, 4343}
    assert not new_root.exists() and not ud.exists() and not data.exists(), r.detail
    assert r.message == ds.MSG_START
    assert old_exe.exists()


def test_windows_failed_start_delete_that_fails_twice_then_succeeds_leaves_nothing(env, monkeypatch):
    """(b) Windows releases handles a moment after exit: retry the delete."""
    procs = _FakeProcs({})
    fails: dict = {}
    real = ds._rmtree_writable

    def flaky(path):
        fails[str(path)] = fails.get(str(path), 0) + 1
        if fails[str(path)] <= 2:
            raise PermissionError(13, "in use", str(path))
        real(path)
    mk, old_exe, new_root, data, ud, run_key = _failing_with_procs(env, monkeypatch, procs, tree_remover=flaky)
    r = ds.swap_desktop(mk())
    assert r.status == "kept_old", r.detail
    assert not new_root.exists() and not ud.exists() and not data.exists(), r.detail
    assert r.message == ds.MSG_START
    assert max(fails.values()) == 3


def test_windows_failed_start_that_cannot_delete_says_so_and_names_the_path(env, monkeypatch):
    """(c) never claim 'nothing was changed' over a folder that stayed."""
    procs = _FakeProcs({})
    real = ds._rmtree_writable
    mk, old_exe, new_root, data, ud, run_key = _failing_with_procs(env, monkeypatch, procs)
    root_holder = {}

    def stuck(path):
        if Path(path) == root_holder["root"]:
            raise PermissionError(13, "in use", str(path))
        real(path)
    c = mk()
    root_holder["root"] = ds.install_root(c)
    c.tree_remover = stuck
    r = ds.swap_desktop(c)
    assert r.status == "kept_old"
    assert r.message != ds.MSG_START and "nothing was changed" not in r.message
    assert str(root_holder["root"]) in r.message or str(root_holder["root"]) in r.detail
    assert "could not" in r.message.lower()
    assert old_exe.exists() and not ud.exists()


def test_without_psutil_the_windows_fallback_lists_by_exact_path_under_root(monkeypatch, tmp_path):
    """(d) no psutil: PowerShell/CIM listing, filtered to exe paths under root;
    taskkill by PID (never by image name, never /T)."""
    import builtins
    real_import = builtins.__import__

    def no_psutil(name, *a, **kw):
        if name == "psutil":
            raise ImportError("no psutil")
        return real_import(name, *a, **kw)
    monkeypatch.setattr(builtins, "__import__", no_psutil)
    root = Path("C:/Users/u/AppData/Local/Programs/Clover Desktop")
    listing = json.dumps([
        {"ProcessId": 11, "ExecutablePath": str(root / "Clover.exe")},
        {"ProcessId": 12, "ExecutablePath": str(root / "resources" / "clover-hostw.exe").upper()},
        {"ProcessId": 13, "ExecutablePath": "C:/Users/u/.clover/clover-c1/apps/desktop/release/win-unpacked/Clover.exe"},
        {"ProcessId": 14, "ExecutablePath": str(root) + " Old/Clover.exe"},
        {"ProcessId": 15, "ExecutablePath": None},
    ])
    ran: list = []

    def fake_run(args, **kw):
        ran.append(list(args))
        return subprocess.CompletedProcess(args, 0, listing if args[0].lower().startswith("powershell") else "", "")
    monkeypatch.setattr(ds.subprocess, "run", fake_run)
    monkeypatch.setattr(ds.sys, "platform", "win32")
    found = ds._default_process_lister(root)
    assert sorted(pid for pid, _ in found) == [11, 12]
    ds._default_process_killer(12, True)
    kill = [a for a in ran if a and a[0].lower() == "taskkill"]
    assert kill == [["taskkill", "/PID", "12", "/F"]]
    assert all("/IM" not in a and "/T" not in a for a in kill)


def test_stop_never_touches_a_process_outside_the_new_root(tmp_path, monkeypatch):
    """(e) the old app's Clover.exe (and any other app) is never stopped."""
    monkeypatch.setattr(ds, "_sleep", lambda s: None)
    root = tmp_path / "Programs" / "Clover Desktop"
    root.mkdir(parents=True)
    old = str(tmp_path / ".clover/clover-c1/apps/desktop/release/win-unpacked/Clover.exe")
    procs = _FakeProcs({1: old, 2: str(root / "Clover.exe"), 3: str(root) + " Old/Clover.exe"})
    ctx = type("C", (), dict(process_lister=procs.list, process_killer=procs.kill, cleanup_timeout=30.0))()
    left = ds.stop_processes_under(root, ctx)
    assert left == []
    assert {pid for pid, _ in procs.killed} == {2}
    assert 1 in procs.procs and 3 in procs.procs


def test_upgrade_stops_the_old_app_still_running_from_its_folder(env):
    """A successful update must not leave the old app (or its helper processes)
    running: it would keep its tray icon and compete with the new app."""
    rel_dir, nm, entry, old_data = _old_linux_app(env)
    alive = {4101: str(rel_dir / "clover"), 4102: str(rel_dir / "resources" / "helper"),
             4999: "/usr/bin/unrelated"}
    killed: list = []

    def killer(pid, force):
        killed.append(pid)
        alive.pop(pid, None)

    r = ds.swap_desktop(env.ctx(process_lister=lambda: list(alive.items()), process_killer=killer))
    assert r.status == "installed", r.message
    assert {4101, 4102} <= set(killed)      # old app and its helper were stopped
    assert 4999 in alive and 4999 not in killed  # never an unrelated process
    assert not rel_dir.exists()


def test_failed_start_does_not_stop_the_old_app(env):
    bad = Release(env.tmp, app_script=DEAD_APP)
    try:
        rel_dir, nm, entry, old_data = _old_linux_app(env)
        alive = {4101: str(rel_dir / "clover")}
        killed: list = []
        r = ds.swap_desktop(env.ctx(release=bad, process_lister=lambda: list(alive.items()),
                                    process_killer=lambda pid, force: killed.append(pid)))
        assert r.status == "kept_old"
        assert 4101 not in killed and rel_dir.exists()
    finally:
        bad.close()


def test_update_runs_desktop_step_fresh_when_pull_changed_desktop_swap(env, monkeypatch, capsys):
    """If the pull replaced desktop_swap.py, the running updater holds the old
    module; the step must run in a fresh interpreter, not in-process."""
    from clover_cli import update_cmd

    calls = {"inproc": 0, "argv": None}

    def boom(ctx):
        calls["inproc"] += 1
        return ds.SwapResult("up_to_date", ds.MSG_UP_TO_DATE)

    monkeypatch.setattr(ds, "swap_desktop", boom)
    monkeypatch.setattr(ds, "LOADED_SOURCE_HASH", "stale-hash")

    class FakeProc:
        stdout = iter(["  ✓ fresh output\n"])
        def wait(self):
            return 0

    def fake_popen(argv, **kw):
        calls["argv"] = argv
        return FakeProc()

    import subprocess
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    assert update_cmd._rebuild_desktop_after_update(
        update_cmd._m().PROJECT_ROOT / "apps" / "desktop",
        had_desktop_app_before_update=True,
    ) is True
    assert calls["inproc"] == 0
    assert calls["argv"][1:4] == ["-m", "clover_cli.desktop_swap", "--from-update"]
    assert "fresh output" in capsys.readouterr().out


def test_update_stays_in_process_when_desktop_swap_unchanged(env, monkeypatch):
    from clover_cli import update_cmd

    seen = []
    monkeypatch.setattr(ds, "swap_desktop", lambda ctx: seen.append(1) or ds.SwapResult("up_to_date", ds.MSG_UP_TO_DATE))
    assert update_cmd._rebuild_desktop_after_update(
        update_cmd._m().PROJECT_ROOT / "apps" / "desktop",
        had_desktop_app_before_update=True,
    ) is True
    assert seen == [1]


# ── macOS: the app lives in /Applications, not only ~/Applications ─────────

def _mac_layout(env, tmp_path, *, where="system", bid=None):
    sys_apps = tmp_path / "fake-Applications"
    sys_apps.mkdir(exist_ok=True)
    (env.home / "Applications").mkdir(exist_ok=True)
    folder = sys_apps if where == "system" else env.home / "Applications"
    old = _mac_app(folder / "Clover.app", bid or ds.APP_ID)
    (old / "Contents" / "MacOS" / "Clover").write_text("old-2.1.17")
    top = _mac_app(tmp_path / "x" / "Clover.app", ds.APP_ID)
    (top / "Contents" / "MacOS" / "Clover").write_text("new-2.1.18")
    entry = {"exec": "Clover.app/Contents/MacOS/Clover", "sha256": "0" * 64}
    ctx = env.ctx(platform_key="macos-universal", system_applications=sys_apps)
    return sys_apps, old, top, entry, ctx


def test_macos_install_root_is_where_the_app_really_is(env, tmp_path):
    sys_apps, old, top, entry, ctx = _mac_layout(env, tmp_path)
    assert ds.install_root(ctx) == sys_apps / "Clover.app"
    home_app = _mac_app(env.home / "Applications" / "Clover.app", ds.APP_ID)
    assert ds.install_root(ctx) == sys_apps / "Clover.app"  # /Applications wins
    shutil.rmtree(old)
    assert ds.install_root(ctx) == home_app


def test_macos_install_root_defaults_to_writable_system_folder_else_home(env, tmp_path):
    sys_apps = tmp_path / "fake-Applications"
    sys_apps.mkdir()
    ctx = env.ctx(platform_key="macos-universal", system_applications=sys_apps)
    assert ds.install_root(ctx) == sys_apps / "Clover.app"
    sys_apps.chmod(0o555)
    try:
        if not os.access(sys_apps, os.W_OK):
            assert ds.install_root(ctx) == env.home / "Applications" / "Clover.app"
    finally:
        sys_apps.chmod(0o755)


def test_macos_swap_quits_running_old_app_in_applications_and_replaces_in_place(env, tmp_path, monkeypatch):
    sys_apps, old, top, entry, ctx = _mac_layout(env, tmp_path)
    root = sys_apps / "Clover.app"
    alive = {7001: str(root / "Contents" / "MacOS" / "Clover"),
             7002: str(root / "Contents" / "Frameworks" / "Helper")}
    killed: list = []

    def killer(pid, force):
        killed.append(pid)
        alive.pop(pid, None)
    ctx.process_lister = lambda: list(alive.items())
    ctx.process_killer = killer
    seen = {}

    def fake_launch(c, exe):
        seen["old_running_at_launch"] = bool(alive)  # single-instance lock needs this False
        seen["exe"] = exe
        return True, "up"
    monkeypatch.setattr(ds, "launch_and_confirm", fake_launch)
    r = ds._install_confirm_remove(ctx, top, root, "2.1.18", entry)
    assert r.status == "installed", (r.message, r.detail)
    assert {7001, 7002} <= set(killed)
    assert seen["old_running_at_launch"] is False
    assert seen["exe"] == root / "Contents" / "MacOS" / "Clover"
    assert (root / "Contents" / "MacOS" / "Clover").read_text() == "new-2.1.18"
    assert not (env.home / "Applications" / "Clover.app").exists()


def test_macos_swap_failed_start_restores_old_app_in_applications(env, tmp_path, monkeypatch):
    sys_apps, old, top, entry, ctx = _mac_layout(env, tmp_path)
    root = sys_apps / "Clover.app"
    alive = {7001: str(root / "Contents" / "MacOS" / "Clover")}
    ctx.process_lister = lambda: list(alive.items())
    ctx.process_killer = lambda pid, force: alive.pop(pid, None)
    monkeypatch.setattr(ds, "launch_and_confirm", lambda c, exe: (False, "exited with code 0"))
    r = ds._install_confirm_remove(ctx, top, root, "2.1.18", entry)
    assert r.status == "kept_old"
    assert (root / "Contents" / "MacOS" / "Clover").read_text() == "old-2.1.17"
    assert not (env.home / "Applications" / "Clover.app").exists()


def test_default_lister_ignores_zombies(tmp_path, monkeypatch):
    """A dead child its parent has not waited on is a zombie: psutil can still
    report its exe path, but nothing is running. It must not count as 'still
    running' (rollback then wrongly says 'some parts could not be restored')."""
    import psutil
    root = tmp_path / "app"
    exe = str(root / "clover-desktop")

    class P:
        def __init__(self, pid, status):
            self.pid, self.info = pid, {"exe": exe, "status": status}

    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: [P(1, psutil.STATUS_ZOMBIE), P(2, psutil.STATUS_SLEEPING)])
    assert [pid for pid, _ in ds._default_process_lister(root)] == [2]


def test_failure_messages_say_what_to_do_next():
    """Every 'stays as it is' message must end with a next step the owner can take."""
    for msg in (ds.MSG_NO_CREDENTIAL, ds.MSG_START, ds.MSG_NO_DISPLAY, ds.MSG_DOWNLOAD):
        low = msg.lower()
        assert "/update" in msg or "ask" in low or "contact" in low, msg
    assert "github" not in ds.MSG_NO_CREDENTIAL.lower()
    assert "close the clover app" in ds.MSG_START.lower()


def test_credential_lookup_disables_every_helper_so_no_window_can_open(monkeypatch):
    """Git for Windows' 'Select a credential helper' window blocked `clover update` for
    ~10 minutes. The release repo is public, so the lookup runs git with every helper
    and askpass switched off (`-c credential.helper=` empty, `-c core.askPass=`)."""
    import subprocess as sp
    cmds = []

    def fake_run(args, **kw):
        cmds.append(list(args))
        return sp.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(ds.subprocess, "run", fake_run)
    monkeypatch.setattr(ds.shutil, "which", lambda n: None)
    assert ds.git_credential_token({}) is None
    git_cmds = [c for c in cmds if c and c[0] == "git"]
    assert git_cmds, "git credential fill was not run"
    for c in git_cmds:
        i = c.index("credential")
        assert "credential.helper=" in c[:i] and "-c" in c[:i]
        assert "core.askPass=" in c[:i]


# ── safety: tests never reach the real service manager ─────────────────────

def test_guard_blocks_real_service_managers(request):
    request.getfixturevalue("_no_real_service_manager")
    for prog in ("systemctl", "launchctl", "sc.exe", "schtasks", "reg"):
        with pytest.raises(RuntimeError, match="real"):
            subprocess.run([prog, "--user", "disable", "--now", "x.service"], capture_output=True)
        with pytest.raises(RuntimeError, match="real"):
            subprocess.Popen(f"/usr/bin/{prog} x", shell=False)


def test_rollback_of_a_test_install_never_touches_the_users_own_unit(env):
    """A unit that merely MENTIONS the removed root (not its ExecStart), or whose
    ExecStart is elsewhere, is never stopped, disabled or deleted."""
    root = _new_root(env)
    unit = env.home / ".config/systemd/user/clover-desktop-host.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(f"[Unit]\nDescription=copy of {root}\n[Service]\n"
                    "ExecStart=/home/me/.local/share/clover-desktop/app/resources/clover-host/clover-host serve\n")
    log: list = []
    ctx = env.ctx(command_log=log, env={"XDG_CONFIG_HOME": str(env.home / ".config")})
    assert ds.forget_registered_host(ctx, root) is False
    assert unit.exists() and not any("disable" in c or "stop" in c for c in log)


def test_forget_leaves_unit_alone_when_the_live_manager_runs_another_one(env, monkeypatch):
    root = _new_root(env)
    unit = env.home / ".config/systemd/user/clover-desktop-host.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(f"[Service]\nExecStart={root}/clover-host serve\n")
    log: list = []
    monkeypatch.setattr(ds, "_run", lambda ctx, args, **kw: (log.append(list(args)) or
        subprocess.CompletedProcess(args, 0, "[Service]\nExecStart=/opt/real/clover-host serve\n", "")))
    ctx = env.ctx(command_log=None)
    assert ds.forget_registered_host(ctx, root) is False
    assert unit.exists() and ["systemctl", "--user", "disable", "--now", "clover-desktop-host.service"] not in log

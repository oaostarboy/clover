"""Behaviour contract for pairing a phone from a headless computer (clover phone setup, /pair)."""

from __future__ import annotations

import hashlib
import http.server
import json
import socket
import subprocess
import threading
import types
from pathlib import Path

import pytest

from clover_cli import phone_host as ph


# ── arch detection ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("system,machine,want", [
    ("linux", "x86_64", "clover-host-linux-x64"),
    ("linux", "AMD64", "clover-host-linux-x64"),
    ("linux", "aarch64", "clover-host-linux-arm64"),
    ("linux", "arm64", "clover-host-linux-arm64"),
    ("linux", "armv7l", None),
    ("darwin", "arm64", None),
    ("win32", "AMD64", None),
])
def test_host_asset_name(system, machine, want):
    assert ph.host_asset_name(system, machine) == want


# ── service file ───────────────────────────────────────────────────────────

def test_unit_runs_host_on_port_with_clover_home(tmp_path):
    unit = ph.render_unit(tmp_path / "bin" / "clover-host", tmp_path / "home", 19222)
    assert f'ExecStart="{tmp_path}/bin/clover-host" serve --port 19222' in unit
    assert f'Environment="CLOVER_HOME={tmp_path}/home"' in unit
    assert "Restart=on-failure" in unit
    assert "WantedBy=default.target" in unit


def test_paths_follow_xdg(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "d"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "c"))
    p = ph.HostPaths(home=tmp_path)
    assert p.binary == tmp_path / "d" / "clover-host" / "clover-host"
    assert p.unit == tmp_path / "c" / "systemd" / "user" / "clover-host.service"


# ── download + verify against a fake release ───────────────────────────────

BIN = b"\x7fELF fake host"


def _serve(assets: dict, digest: dict | None = None):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    base = f"http://127.0.0.1:{port}"
    rel = {"tag_name": "v9.9.9", "assets": [
        {"name": n, "url": f"{base}/a/{n}", "size": len(b), **({"digest": digest[n]} if digest and n in digest else {})}
        for n, b in assets.items()]}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path.endswith("/releases/latest"):
                body = json.dumps(rel).encode()
            elif self.path.startswith("/a/"):
                body = assets[self.path[3:]]
            else:
                self.send_response(404); self.end_headers(); return
            self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, base


def test_download_verifies_against_sha256sums(tmp_path):
    sha = hashlib.sha256(BIN).hexdigest()
    srv, base = _serve({"clover-host-linux-arm64": BIN,
                        ph.SUMS_ASSET: f"{sha}  clover-host-linux-arm64\n".encode()})
    try:
        dest = tmp_path / "clover-host"
        got = ph.download_host("clover-host-linux-arm64", dest, api_base=base, token_provider=lambda: "")
        assert got == sha and dest.read_bytes() == BIN and dest.stat().st_mode & 0o111
    finally:
        srv.shutdown()


def test_download_refuses_a_mismatch_and_keeps_old_binary(tmp_path):
    srv, base = _serve({"clover-host-linux-x64": BIN, ph.SUMS_ASSET: ("0" * 64 + "  clover-host-linux-x64\n").encode()})
    try:
        dest = tmp_path / "clover-host"
        dest.write_bytes(b"old")
        with pytest.raises(ValueError):
            ph.download_host("clover-host-linux-x64", dest, api_base=base, token_provider=lambda: "")
        assert dest.read_bytes() == b"old"
        assert not list(tmp_path.glob(".clover-host-*"))
    finally:
        srv.shutdown()


def test_download_uses_github_digest_without_sums(tmp_path):
    sha = hashlib.sha256(BIN).hexdigest()
    srv, base = _serve({"clover-host-linux-x64": BIN}, {"clover-host-linux-x64": f"sha256:{sha}"})
    try:
        assert ph.download_host("clover-host-linux-x64", tmp_path / "h", api_base=base,
                                token_provider=lambda: "") == sha
    finally:
        srv.shutdown()


def test_sums_and_digest_must_agree():
    assert ph.expected_sha256({"name": "x", "digest": "sha256:" + "a" * 64}, {"x": "b" * 64}) is None
    assert ph.expected_sha256({"name": "x"}, {}) is None


# ── /pair reply ────────────────────────────────────────────────────────────

INFO = {"link": "clover://pair?v=3&code=abc", "shortCode": "QRTX-4821", "expiresAt": 1_000_000 * 1000 + 600_000}


def test_pair_reply_text_is_plain_and_tappable():
    text = ph.pair_reply_text("Oracle", INFO, now=1_000_000)
    assert text.startswith("Tap this on your iPhone to add Oracle to the Clover app. Works for 10 minutes.")
    assert "\nclover://pair?v=3&code=abc" in text
    assert "QRTX-4821" in text
    for word in ("codync", "fork", "hermes", "t3"):
        assert word not in text.lower().replace("clover://", "")


def test_pair_reply_without_host_gives_setup_command(tmp_path):
    out = ph.pair_reply(tmp_path, paths=ph.HostPaths(home=tmp_path), answers=lambda p: False, can_setup=lambda: False)
    assert "clover phone setup" in out


def test_pair_reply_runs_host_pair_json(tmp_path, monkeypatch):
    monkeypatch.setattr(ph.shutil, "which", lambda n: None)
    paths = ph.HostPaths(home=tmp_path)
    paths.binary.parent.mkdir(parents=True)
    paths.binary.write_text("#!/bin/sh\n"); paths.binary.chmod(0o755)
    (tmp_path / "SOUL.md").write_text("# Oracle\n\nI help.\n")
    monkeypatch.setattr(ph, "_host_charm_name", lambda call=None: None)
    seen, approved = [], []

    def run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"pairingUrl": INFO["link"], "expiresAt": INFO["expiresAt"],
                                                               "shortCode": None}) + "\n", "")
    out = ph.pair_reply(tmp_path, paths=paths, run=run, answers=lambda p: True, approver=approved.append)
    assert seen[0][1:3] == ["pair", "--json"]
    assert "add Oracle to the Clover app" in out and INFO["link"] in out
    assert approved and approved[0]["link"] == INFO["link"]


def test_pairing_info_sends_the_clover_link_not_the_legacy_one(tmp_path):
    """The host emits both; the owner must get the Clover link (cloverapp://), never the old-scheme one."""
    out = json.dumps({"pairingUrl": "cloverapp://pair?v=3&code=new", "legacyPairingUrl": "legacy://pair?v=3&code=old",
                      "expiresAt": 1})

    def fake_run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, out + "\n", "")

    info = ph.pairing_info(tmp_path / "clover-host", run=fake_run)
    assert info["link"] == "cloverapp://pair?v=3&code=new"


def test_pairing_info_falls_back_to_legacy_only_when_no_clover_link(tmp_path):
    out = json.dumps({"legacyPairingUrl": "legacy://pair?v=3&code=old", "expiresAt": 1})

    def fake_run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, out + "\n", "")

    assert ph.pairing_info(tmp_path / "clover-host", run=fake_run)["link"] == "legacy://pair?v=3&code=old"


def test_charm_name_fallback(tmp_path):
    assert ph.charm_name(tmp_path, ask_host=False) == "your assistant"
    (tmp_path / "SOUL.md").write_text("- **Name:** Tentacle One — helper\n")
    assert ph.charm_name(tmp_path, ask_host=False) == "Tentacle One"


def test_charm_name_skips_file_headings_and_prefers_host(tmp_path):
    (tmp_path / "SOUL.md").write_text("# SOUL.md\n\nName: Oracle\n")
    assert ph.charm_name(tmp_path, ask_host=False) == "Oracle"
    assert ph.charm_name(tmp_path, call=lambda m, **k: {"bots": [{"name": "Iris"}]}) == "Iris"
    assert ph.charm_name(tmp_path, call=lambda m, **k: {"bots": [{"name": "A"}, {"name": "B"}]}) == "Oracle"


# ── headless approval ──────────────────────────────────────────────────────

def test_decision_joins_when_it_can_else_phone_only():
    assert ph.decision_for({"requestId": "r", "canJoin": True, "phoneOnly": True}) == \
        {"requestId": "r", "approve": True, "join": True}
    assert ph.decision_for({"requestId": "r", "canJoin": False, "phoneOnly": True}) == \
        {"requestId": "r", "approve": True, "join": False}


def test_approver_stops_once_code_is_used():
    calls, state = [], {"open": True}

    def call(method, body=None):
        calls.append(method)
        if method == "pairingRequests":
            return {"requests": [{"requestId": "r1", "canJoin": False, "phoneOnly": True}]} if state["open"] else {}
        if method == "decidePairing":
            state["open"] = False
            return {}
        return {"open": state["open"]}
    n = ph.approve_while_open("abc", 10**15, call=call, sleep=lambda s: None)
    assert n == 1 and calls.count("decidePairing") == 1


def test_approver_gives_up_at_expiry():
    assert ph.approve_while_open("abc", 0, call=lambda *a: pytest.fail("called"), sleep=lambda s: None) == 0


# ── owner check in the gateway ─────────────────────────────────────────────

def _runner(admin: bool):
    from gateway.slash_commands import GatewaySlashCommandsMixin as M  # noqa: F401
    r = types.SimpleNamespace()
    r._proactive_caller_is_admin = lambda source: admin
    return r


@pytest.mark.asyncio
async def test_pair_command_is_owner_only(monkeypatch, tmp_path):
    import gateway.slash_commands as sc
    cls = next(v for v in vars(sc).values()
               if isinstance(v, type) and hasattr(v, "_handle_pair_command"))
    monkeypatch.setattr(ph, "pair_reply", lambda home: "LINK")
    ev = types.SimpleNamespace(source=types.SimpleNamespace(), internal=False)
    assert await cls._handle_pair_command(_runner(False), ev) == ph.NOT_OWNER_TEXT
    assert await cls._handle_pair_command(_runner(True), ev) == "LINK"
    ev.internal = True
    assert await cls._handle_pair_command(_runner(True), ev) == ph.NOT_OWNER_TEXT


def test_pair_is_a_registered_command_with_connect_alias():
    from clover_cli.commands import resolve_command
    assert resolve_command("pair").name == "pair"
    assert resolve_command("connect").name == "pair"


# ── setup / uninstall (idempotent, no real systemd) ────────────────────────

def test_setup_then_again_then_uninstall(tmp_path, monkeypatch):
    monkeypatch.setattr(ph, "_host_charm_name", lambda call=None: None)
    monkeypatch.setattr(ph, "host_asset_name", lambda: "clover-host-linux-x64")
    monkeypatch.setattr(ph.shutil, "which", lambda n: f"/usr/bin/{n}" if n in ("systemctl", "loginctl") else None)
    paths = ph.HostPaths(home=tmp_path)
    cmds, out = [], []

    def run(cmd, **kw):
        cmds.append(cmd)
        if cmd[1:3] == ["pair", "--json"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"pairingUrl": "clover://pair?code=z",
                                                                   "expiresAt": 0}) + "\n", "")
        return subprocess.CompletedProcess(cmd, 0, "Linger=yes", "")

    def download(name, dest):
        dest.parent.mkdir(parents=True, exist_ok=True); dest.write_bytes(BIN); dest.chmod(0o755)
        return "x"
    kw = dict(paths=paths, download=download, run=run, answers=lambda p: True, out=out.append, approver=lambda i: None)
    assert ph.setup(tmp_path, **kw) == 0
    unit = paths.unit.read_text()
    assert ph.setup(tmp_path, **kw) == 0
    assert paths.unit.read_text() == unit
    assert ["systemctl", "--user", "enable", ph.UNIT_NAME] in cmds
    assert any("clover://pair?code=z" in line for line in out)
    assert ph.uninstall(paths=paths, run=run, out=out.append) == 0
    assert not paths.unit.exists() and not paths.binary.exists()
    assert ["systemctl", "--user", "disable", "--now", ph.UNIT_NAME] in cmds


def test_setup_on_desktop_os_points_to_desktop_app(tmp_path, monkeypatch):
    monkeypatch.setattr(ph, "host_asset_name", lambda: None)
    monkeypatch.setattr(ph.sys, "platform", "darwin")
    out = []
    assert ph.setup(tmp_path, paths=ph.HostPaths(home=tmp_path), out=out.append) == 1
    assert "desktop app" in out[0]


def test_pair_reply_sets_up_the_host_itself_when_missing(tmp_path, monkeypatch):
    """/pair on a computer without the phone host installs it, then answers with the link."""
    state = {"up": False}
    paths = ph.HostPaths(home=tmp_path)
    monkeypatch.setattr(ph, "setup", lambda *a, **k: state.update(up=True) or 0)
    monkeypatch.setattr(ph, "find_host_binary", lambda p=None: tmp_path / "host" if state["up"] else None)
    monkeypatch.setattr(ph, "pairing_info", lambda *a, **k: INFO)
    out = ph.pair_reply(tmp_path, paths=paths, answers=lambda p: state["up"], approver=lambda i: None,
                        can_setup=lambda: True)
    assert state["up"] and INFO["link"] in out
    assert "clover phone setup" not in out


def test_pair_reply_setup_failure_says_what_failed(tmp_path, monkeypatch):
    def failing(clover_home, **k):
        k["out"]("Couldn't download the host: offline")
        return 1
    monkeypatch.setattr(ph, "setup", failing)
    out = ph.pair_reply(tmp_path, paths=ph.HostPaths(home=tmp_path), answers=lambda p: False,
                        can_setup=lambda: True)
    assert "offline" in out and "clover phone setup" in out

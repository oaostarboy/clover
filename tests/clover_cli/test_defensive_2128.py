"""Regression tests for 2.1.28 defensive fixes from the 2.1.27 full test audit."""

from __future__ import annotations

import asyncio
import io
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from clover_cli import active_sessions, connectors as cn, web_server
from clover_cli.proactive import proactive_command
from clover_cli.slash_exec import CommandContext, execute_command
from tui_gateway import todo_store, turn_marker


def test_resilient_proactor_accept_survives_100_peer_resets():
    """Finding #2: 100 mid-handshake WinError 64 / ConnectionResetError drops
    must re-arm accept() instead of failing the server accept future."""

    async def _run():
        loop = asyncio.get_running_loop()
        calls = {"n": 0}

        class FakeListener:
            closed = False

            def fileno(self) -> int:
                return -1 if self.closed else 42

        class FakeProactor:
            def accept(self, sock):
                fut = loop.create_future()
                calls["n"] += 1
                if calls["n"] <= 100:
                    err = OSError(64, "The specified network name is no longer available")
                    err.winerror = 64  # type: ignore[attr-defined]
                    loop.call_soon(fut.set_exception, err)
                elif calls["n"] == 101:
                    loop.call_soon(fut.set_exception, ConnectionResetError("peer reset"))
                else:
                    loop.call_soon(fut.set_result, ("fake_conn", ("127.0.0.1", 54321)))
                return fut

        class LoopProxy:
            def __init__(self, real_loop):
                self._real = real_loop
                self._proactor = FakeProactor()

            def create_future(self):
                return self._real.create_future()

            def is_closed(self):
                return self._real.is_closed()

            def call_soon(self, cb, *args):
                return self._real.call_soon(cb, *args)

        proxy = web_server._install_resilient_proactor_accept(LoopProxy(loop))
        listener = FakeListener()
        conn, addr = await proxy._proactor.accept(listener)
        assert conn == "fake_conn"
        assert addr == ("127.0.0.1", 54321)
        assert calls["n"] == 102
        assert not listener.closed

    asyncio.run(_run())


def test_connect_invalid_at_input_never_raises_keyerror(tmp_path, monkeypatch):
    """Finding #6: /connect @ and /connect not-an-email@ return plain guidance."""
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    for bad in ("@", "not-an-email@", "@nodomain", "user@localhost"):
        text, data = cn.connect_reply(bad)
        assert "does not look like an email address" in text
        assert data == {}


def test_connect_refuses_passwords_in_chat_and_never_echoes_secret(tmp_path, monkeypatch):
    """Findings #1, #26, #43: app-password email is not offered in chat and secrets are never echoed."""
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    text, _ = cn.connect_reply("zoho me@example.com SUPER-SECRET-PW-999")
    assert "Don't share passwords in chat" in text
    assert "SUPER-SECRET-PW-999" not in text

    for arg in ("zoho", "icloud", "yahoo"):
        reply, _ = cn.connect_reply(arg)
        assert "isn't available in Clover yet" in reply
        assert "THE-PASSWORD" not in reply

    custom, _ = cn.connect_reply("you@yourshop.ca")
    assert "Type your email address." not in custom
    assert "/connect gmail" in custom and "/connect outlook" in custom


def test_zoho_regional_domains_and_mx_fallback(monkeypatch):
    """Findings #8 & #9: Zoho regional DCs and nslookup MX fallback without dnspython."""
    det = cn.detect_provider("info@example-shop.ca", lambda d: ["mx.zohocloud.ca"])
    assert det["id"] == "zoho"
    setup_ca = cn.email_setup("zoho", "info@example-shop.ca", det.get("mx"))
    assert setup_ca["imap"] == ("imap.zohocloud.ca", 993)
    assert setup_ca["smtp"] == ("smtp.zohocloud.ca", 587)
    assert "accounts.zohocloud.ca" in setup_ca["app_password_url"]

    for addr, region in [
        ("a@zoho.in", "zoho.in"),
        ("a@zoho.com.au", "zoho.com.au"),
        ("a@zoho.jp", "zoho.jp"),
        ("a@zoho.sa", "zoho.sa"),
    ]:
        assert cn.detect_provider(addr)["id"] == "zoho"
        s = cn.email_setup("zoho", addr)
        assert s["imap"] == (f"imap.{region}", 993)

    # Simulate missing dnspython + nslookup output on Windows
    import builtins
    real_import = builtins.__import__

    def no_dns(name, *a, **kw):
        if name.startswith("dns"):
            raise ImportError("no dnspython")
        return real_import(name, *a, **kw)

    def fake_run(cmd, **kw):
        assert cmd[:2] == ["nslookup", "-type=mx"]
        stdout = "example-m365.com\tMX preference = 10, mail exchanger = example-m365-com.mail.protection.outlook.com\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(builtins, "__import__", no_dns)
    monkeypatch.setattr(cn.subprocess, "run", fake_run)
    assert cn.detect_provider("owner@example-m365.com")["id"] == "outlook"


def test_connect_typo_tolerance_and_echo_cap(tmp_path, monkeypatch):
    """Findings #105 & #118: cap echoed unknown input and handle common typos."""
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    monkeypatch.delenv("CLOVER_GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("CLOVER_MICROSOFT_CLIENT_ID", raising=False)
    monkeypatch.setattr(cn, "client_id", lambda p: "")

    for typo, expected in [("gmial", "Gmail"), ("g mail", "Gmail"), ("outlok", "Outlook")]:
        reply, _ = cn.connect_reply(typo)
        assert expected in reply

    email_hint, _ = cn.connect_reply("email")
    assert "/connect gmail" in email_hint

    huge = "x" * 5000
    unknown, _ = cn.connect_reply(huge)
    assert len(unknown) < 400


def test_save_and_topic_echo_cap_5000_chars(tmp_path, monkeypatch):
    """Finding #105: /save <5000 chars> and /topic <5000 chars> bound echoed input."""
    from types import SimpleNamespace
    import cli as cli_mod
    from clover_cli.session_export import normalize_save_format
    from gateway.run import GatewayRunner

    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    huge = "z" * 5000

    # 1. /save format validator (shared by CLI and Gateway)
    with pytest.raises(ValueError) as exc_info:
        normalize_save_format(huge)
    err_msg = str(exc_info.value)
    assert len(err_msg) < 200
    assert ("z" * 60 + "…") in err_msg

    # 2. CLI REPL /save <5000 chars> and /topic <5000 chars>
    printed: list[str] = []
    obj = object.__new__(cli_mod.CloverCLI)
    obj.session_id = "test-session"
    obj.config = {}
    obj._console_print = lambda text, **kw: printed.append(str(text))
    monkeypatch.setattr(cli_mod, "_cprint", lambda text, *a, **kw: printed.append(str(text)))
    monkeypatch.setattr("builtins.print", lambda *a, **kw: printed.append(" ".join(str(x) for x in a)))

    obj.process_command(f"/save {huge}")
    assert all(len(ln) < 1000 for ln in printed)
    assert any("Unknown format" in ln and "…" in ln for ln in printed)

    printed.clear()
    obj.process_command(f"/topic {huge}")
    assert all(len(ln) < 200 for ln in printed)
    assert any("Unknown command:" in ln and "…" in ln for ln in printed)

    # 3. Telegram Gateway /topic <5000 chars> session restore lookup
    class FakeSessionDB:
        async def resolve_session_id(self, raw: str):
            return None

    runner = object.__new__(GatewayRunner)
    runner._session_db = FakeSessionDB()
    fake_event = SimpleNamespace(source=SimpleNamespace(user_id="1", chat_id="1", thread_id="2"))
    reply = asyncio.run(runner._restore_telegram_topic_session(fake_event, huge))
    assert reply.startswith("Session not found: ")
    assert len(reply) < 120
    assert reply.endswith("…")


def test_signin_listener_hides_raw_http_400_and_escapes_html(tmp_path, monkeypatch):
    """Finding #44: token rejection shows plain words, not 'HTTP Error 400: Bad Request'."""
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    monkeypatch.setattr(cn, "client_id", lambda p: "cid")

    def reject_post(url, body):
        raise urllib.error.HTTPError(url, 400, "Bad Request", hdrs=None, fp=io.BytesIO(b""))  # type: ignore[arg-type]

    redirect = cn.start_signin_listener(post=reject_post, timeout=5.0)
    s = cn.begin_signin("outlook", redirect)
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        urllib.request.urlopen(f"{redirect}?code=bad&state={s['state']}", timeout=5)
    body = exc_info.value.read().decode("utf-8")
    assert "HTTP Error 400" not in body
    assert "Sign-in didn&#x27;t finish" in body or "Sign-in didn't finish" in body


def test_windows_replace_retries_and_cleans_up_temp_files(tmp_path, monkeypatch):
    """Findings #69 (CR-2), #70 (CR-3), #71 (CR-4), #72 (CR-5)."""
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    real_replace = cn.os.replace
    flaky_calls = {"n": 0}

    def flaky_replace(src, dst):
        flaky_calls["n"] += 1
        if flaky_calls["n"] % 3 != 0:
            raise PermissionError("WinError 32: file in use")
        return real_replace(src, dst)

    monkeypatch.setattr(cn.os, "replace", flaky_replace)
    cn._write("gmail", {"access_token": "tok", "email": "u@gmail.com"})
    assert cn._read("gmail")["email"] == "u@gmail.com"
    assert list((tmp_path / "connections").glob("*.tmp")) == []

    todo_store.save(tmp_path, {"version": 1, "items": [{"id": "1", "text": "buy milk"}], "settings": {}})
    assert todo_store.load(tmp_path)["items"][0]["text"] == "buy milk"
    assert list(tmp_path.glob("*.tmp")) == []

    active_sessions._write_entries(tmp_path / "active.json", [{"session_id": "s1"}])
    assert (tmp_path / "active.json").exists()
    assert list(tmp_path.glob("*.tmp")) == []

    turn_marker.record_turn_start(tmp_path, "sess-1", "send report")
    assert turn_marker.read_turn_marker(tmp_path, "sess-1") is not None
    turn_marker.clear_turn_marker(tmp_path, "sess-1")
    assert turn_marker.read_turn_marker(tmp_path, "sess-1") is None

    # Verify CR-5 leaves NO secret .tmp on permanent replace failure
    def always_fail(src, dst):
        raise PermissionError("locked forever")

    monkeypatch.setattr(cn.os, "replace", always_fail)
    monkeypatch.setattr(cn.time, "sleep", lambda _: None)
    with pytest.raises(PermissionError):
        cn._write("outlook", {"access_token": "TOP-SECRET"})
    assert list((tmp_path / "connections").glob("*.tmp")) == []


def test_gateway_help_filtering_and_telegram_cap():
    """Findings #27 & #28: /help <query> filters and Telegram /help stays < 4096 chars."""
    filtered = execute_command("help", CommandContext(surface="gateway", args="proactive"))
    assert "/proactive" in filtered.text

    empty = execute_command("help", CommandContext(surface="gateway", args="zzzz_nonexistent_cmd"))
    assert "No command matches" in empty.text

    tg = execute_command("help", CommandContext(surface="telegram", args=""))
    assert len(tg.text) <= 4000


def test_proactive_setup_alias_and_off_wording(tmp_path, monkeypatch):
    """Findings #29 & #116: /proactive setup aliases status; /proactive off clarifies kept settings."""
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    status_out = proactive_command("status", can_change=True)
    setup_out = proactive_command("setup", can_change=True)
    assert setup_out == status_out
    assert not (tmp_path / "config.yaml").exists()

    proactive_command("on", can_change=True)
    off_out = proactive_command("off", can_change=True)
    assert "Proactive: Off" in off_out
    assert "Saved choices (kept for later):" in off_out


def test_session_methods_return_invalid_params_for_bad_int_types(tmp_path, monkeypatch):
    """Finding #91: non-integer cols/limit return JSON-RPC -32602 instead of -32603/5006."""
    from tui_gateway import server as gw_server

    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    r1 = gw_server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "session.create", "params": {"cols": "abc"}})
    assert r1 is not None and r1["error"]["code"] == -32602

    r2 = gw_server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "session.list", "params": {"limit": "x"}})
    assert r2 is not None and r2["error"]["code"] == -32602


def test_cli_repl_connect_and_junk_arg_guards(tmp_path, monkeypatch):
    """Findings #25, #34, #101, #103: /connect works in CLI REPL; junk args don't toggle safety settings; bare / prints hint."""
    import cli as cli_mod

    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    printed: list[str] = []
    toggled = {"yolo": 0, "verbose": 0}

    obj = object.__new__(cli_mod.CloverCLI)
    obj._status_bar_visible = True
    obj._console_print = lambda text, **kw: printed.append(str(text))
    obj._toggle_yolo = lambda: toggled.__setitem__("yolo", toggled["yolo"] + 1)
    obj._toggle_verbose = lambda: toggled.__setitem__("verbose", toggled["verbose"] + 1)
    obj.session_id = "test-session"

    monkeypatch.setattr(cli_mod, "_cprint", lambda text, *a, **kw: printed.append(str(text)))

    obj.process_command("/fuckit ???")
    obj.process_command("/verbose ???")
    obj.process_command("/statusbar ???")
    assert toggled["yolo"] == 0
    assert toggled["verbose"] == 0
    assert obj._status_bar_visible is True
    assert any("Usage: /fuckit" in ln for ln in printed)
    assert any("Usage: /verbose" in ln for ln in printed)
    assert any("Usage: /statusbar" in ln for ln in printed)

    printed.clear()
    obj.process_command("/connect")
    assert any("Your connections" in ln for ln in printed)

    printed.clear()
    obj.process_command("/")
    assert any("Type /help" in ln for ln in printed)
    assert not any("Ambiguous command" in ln for ln in printed)


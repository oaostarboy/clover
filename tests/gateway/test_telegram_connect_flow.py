"""connect_flow against a local fake Telegram Bot API (no real accounts)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

import pytest

from plugins.platforms.telegram import connect as tc

GOOD = "123456789:" + "A" * 35


class Fake:
    def __init__(self):
        self.updates = []      # queued updates
        self.sent = []
        self.start_code = None
        self.script = []       # callables run on first getUpdates

    def handler(fake):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                n = int(self.headers.get("content-length", 0))
                q = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode()).items()}
                token, method = self.path[len("/bot"):].split("/")
                if token != GOOD:
                    return self._send({"ok": False, "description": "Unauthorized"}, 401)
                if method == "getMe":
                    return self._send({"ok": True, "result": {"username": "ant_clover_bot", "first_name": "Ant Clover"}})
                if method == "getUpdates":
                    off = int(q.get("offset", 0))
                    out = [u for u in fake.updates if u["update_id"] >= off]
                    return self._send({"ok": True, "result": out})
                if method == "sendMessage":
                    fake.sent.append(q)
                return self._send({"ok": True, "result": True})
            def _send(self, obj, code=200):
                b = json.dumps(obj).encode()
                self.send_response(code); self.send_header("content-length", str(len(b))); self.end_headers()
                self.wfile.write(b)
        return H


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    f = Fake()
    srv = HTTPServer(("127.0.0.1", 0), f.handler())
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    f.base = f"http://127.0.0.1:{srv.server_port}"
    f.home = tmp_path
    yield f
    srv.shutdown()


def msg(uid, text, uid_update, chat_type="private"):
    return {"update_id": uid_update, "message": {"text": text, "from": {"id": uid, "is_bot": False},
                                                  "chat": {"id": uid, "type": chat_type}}}


def drive(flow, answers):
    steps, answers = [], list(answers)
    try:
        step = next(flow)
        while True:
            steps.append(step)
            step = flow.send(answers.pop(0)) if step["step"] == "ask" else next(flow)
    except StopIteration:
        pass
    return steps


def test_links():
    assert tc.start_link("b_bot", "c0de") == "https://t.me/b_bot?start=c0de"
    assert tc.managed_bot_link("Mgr", "XBot", "Ant Clover") == "https://t.me/newbot/Mgr/XBot?name=Ant+Clover"
    assert tc.suggested_bot_name("Ant") == "Ant Clover"


def test_validate_ok_and_bad(api):
    assert tc.validate_token(GOOD, api.base) == {"ok": True, "username": "ant_clover_bot", "name": "Ant Clover"}
    assert "doesn't look like" in tc.validate_token("nope", api.base)["error"]
    bad = tc.validate_token("999:" + "B" * 35, api.base)
    assert not bad["ok"] and "rejected" in bad["error"]
    down = tc.validate_token(GOOD, "http://127.0.0.1:1")
    assert "reach Telegram" in down["error"]


def test_full_flow_matches_code_only(api, monkeypatch):
    codes = []
    real = tc.secrets.token_urlsafe
    monkeypatch.setattr(tc.secrets, "token_urlsafe", lambda n: codes.append(real(n)) or codes[-1])
    # pre-queue noise; the right code is inserted once we know it
    orig_wait = tc.wait_for_start

    def wait(token, code, base, *a, **k):
        api.updates += [msg(1, "/start wrongcode", 10), msg(2, "hello", 11),
                        msg(77, f"/start {code}", 12, chat_type="group"),
                        msg(42, f"/start {code}", 13)]
        return orig_wait(token, code, base, *a, **k)
    monkeypatch.setattr(tc, "wait_for_start", wait)

    steps = drive(tc.connect_flow({"api_base": api.base, "owner_name": "Ant", "poll_s": 0}),
                  ["junk", {"field": "token", "value": GOOD}])
    kinds = [s["step"] for s in steps]
    assert kinds[:3] == ["open_url", "qr", "ask"]
    assert steps[0]["url"] == "https://t.me/BotFather" and "Ant Clover" in steps[0]["hint"]
    assert any(s["step"] == "waiting" and "token" in s["text"].lower() for s in steps)   # bad token first
    start = [s for s in steps if s["step"] == "open_url"][1]["url"]
    assert start == f"https://t.me/ant_clover_bot?start={codes[0]}"
    assert steps[-1] == {"step": "done", "account": "@ant_clover_bot"}
    env = (api.home / ".env").read_text()
    assert f"TELEGRAM_BOT_TOKEN={GOOD}" in env
    assert "TELEGRAM_ALLOWED_USERS=42" in env and "TELEGRAM_HOME_CHANNEL=42" in env
    assert api.sent and api.sent[0]["text"] == "Connected to Clover ✅" and api.sent[0]["chat_id"] == "42"


def test_timeout_writes_nothing(api):
    api.updates = [msg(1, "/start nope", 5)]
    steps = drive(tc.connect_flow({"api_base": api.base, "start_timeout_s": 0.3, "poll_s": 0}), [GOOD])
    assert steps[-1]["step"] == "error" and "tap Start" in steps[-1]["text"]
    assert not (api.home / ".env").exists()
    assert not api.sent


def test_managed_bot_manager_link(api):
    steps = drive(tc.connect_flow({"api_base": api.base, "manager_bot": "CloverMgrBot", "owner_name": "Ant",
                                   "start_timeout_s": 0.1, "poll_s": 0}), [GOOD])
    assert steps[0]["url"].startswith("https://t.me/newbot/CloverMgrBot/")

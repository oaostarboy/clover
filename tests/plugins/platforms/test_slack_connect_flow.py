"""Slack one-tap connect flow against a local fake Slack Web API."""
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from clover_cli.slack_cli import _build_full_manifest
from plugins.platforms.slack.connect import build_manifest_url, connect_flow

STATE = {"dms": []}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        tok = self.headers.get("Authorization", "")[7:]
        m = self.path.rsplit("/", 1)[-1]
        r = {"ok": False, "error": "invalid_auth"}
        if m == "auth.test" and tok == "xoxb-good":
            r = {"ok": True, "user_id": "UBOT", "team": "Acme"}
        elif m == "apps.connections.open" and tok == "xapp-good":
            r = {"ok": True, "url": "wss://x"}
        elif m == "apps.connections.open" and tok == "xapp-noscope":
            r = {"ok": False, "error": "missing_scope"}
        elif m == "conversations.list" and tok == "xoxb-good":
            r = {"ok": True, "channels": STATE["dms"]}
        b = json.dumps(r).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b)


@pytest.fixture
def api():
    STATE["dms"] = []
    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_port}"
    s.shutdown()


class Ctx:
    def __init__(self, base):
        self.api_base = base
        self.saved = {}
        self.dm_wait_seconds = 6
        self.sleep = lambda s: STATE["dms"].append({"user": "U123ABC"}) if False else None

    def save_env(self, k, v):
        self.saved[k] = v


def drive(ctx, answers):
    g = connect_flow(ctx)
    out, step = [], next(g)
    while True:
        out.append(step)
        try:
            step = g.send(answers.pop(0)) if step["step"] == "ask" else next(g)
        except StopIteration:
            return out


def test_deep_link_roundtrip():
    m = _build_full_manifest("Clover", "d")
    u = urllib.parse.urlparse(build_manifest_url(m))
    q = urllib.parse.parse_qs(u.query)
    assert (u.netloc, u.path, q["new_app"]) == ("api.slack.com", "/apps", ["1"])
    assert json.loads(q["manifest_json"][0]) == m
    assert len(build_manifest_url(m)) < 60000


def test_happy_path_captures_owner(api):
    STATE["dms"] = [{"user": "UBOT"}, {"user": "U123ABC"}]
    ctx = Ctx(api)
    out = drive(ctx, [{"field": "bot_token", "value": "xoxb-good"}, "xapp-good"])
    assert out[0]["step"] == "open_url" and "manifest_json=" in out[0]["url"]
    assert out[-1] == {"step": "done", "account": "Acme (U123ABC)"}
    assert ctx.saved == {"SLACK_BOT_TOKEN": "xoxb-good", "SLACK_APP_TOKEN": "xapp-good",
                         "SLACK_ALLOWED_USERS": "U123ABC"}


def test_plain_errors_then_retry(api):
    STATE["dms"] = [{"user": "U123ABC"}]
    ctx = Ctx(api)
    out = drive(ctx, ["xapp-wrong-order", "xoxb-bad", "xoxb-good", "xapp-noscope", "xapp-good"])
    errs = [s["text"] for s in out if s["step"] == "error"]
    assert "starts with 'xoxb-'" in errs[0]
    assert "did not accept" in errs[1]
    assert "connections:write" in errs[2]
    assert out[-1]["step"] == "done"


def test_gives_up_after_three_bad_tokens_and_saves_nothing(api):
    ctx = Ctx(api)
    out = drive(ctx, ["a", "b", "c"])
    assert out[-1]["step"] == "error" and not ctx.saved


def test_no_dm_falls_back_to_asking_id(api):
    ctx = Ctx(api)
    ctx.dm_wait_seconds = 0
    out = drive(ctx, ["xoxb-good", "xapp-good", "UABC123"])
    assert any(s.get("field") == "owner_id" for s in out)
    assert ctx.saved["SLACK_ALLOWED_USERS"] == "UABC123"
    out = drive(Ctx(api), ["xoxb-good", "xapp-good", "nope"])
    assert out[-1]["step"] == "error"


def test_network_error_is_plain():
    ctx = Ctx("http://127.0.0.1:1")
    out = drive(ctx, ["xoxb-good"] * 3)
    assert "Could not reach Slack" in out[2]["text"]

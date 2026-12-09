"""Teams Graph connect flow against a local fake Microsoft (identity + Graph)."""
import asyncio
import base64
import hashlib
import json
import os
import stat
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from plugins.platforms.teams import graph as G

S = {}


def reset():
    S.clear()
    S.update(codes={"goodcode": None}, challenge=None, refreshes=0, sent=[],
             deny="", tokens={"AT1", "AT2"}, messages=[], form=[])


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _j(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.end_headers(); self.wfile.write(b)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n).decode()
        if self.path.endswith("/oauth2/v2.0/token"):
            f = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
            S["form"].append(f)
            if f["grant_type"] == "authorization_code":
                v = base64.urlsafe_b64encode(hashlib.sha256(f["code_verifier"].encode()).digest()).rstrip(b"=").decode()
                if f["code"] != "goodcode" or v != S["challenge"]:
                    return self._j(400, {"error": "invalid_grant", "error_description": "bad"})
                return self._j(200, {"access_token": "AT1", "refresh_token": "RT1", "expires_in": 3600})
            if f["refresh_token"] == "RT1":
                S["refreshes"] += 1
                return self._j(200, {"access_token": "AT2", "refresh_token": "RT2", "expires_in": 3600})
            return self._j(400, {"error": "invalid_grant"})
        if "/messages" in self.path:
            if self.headers.get("Authorization", "")[7:] not in S["tokens"]:
                return self._j(401, {"error": {"code": "InvalidAuthenticationToken", "message": "x"}})
            body = json.loads(raw)
            S["sent"].append(body["body"]["content"])
            return self._j(201, {"id": "sent1"})
        self._j(404, {})

    def do_GET(self):
        if self.headers.get("Authorization", "")[7:] not in S["tokens"]:
            return self._j(401, {"error": {"code": "InvalidAuthenticationToken", "message": "x"}})
        if self.path.startswith("/me/chats"):
            if S["deny"]:
                return self._j(403, {"error": {"code": "Forbidden", "message": S["deny"]}})
            return self._j(200, {"value": [{"id": "19:c1", "chatType": "oneOnOne"}]})
        if self.path.startswith("/me"):
            return self._j(200, {"id": "u-me", "displayName": "Ada Lovelace", "mail": "ada@acme.test"})
        if "/messages" in self.path:
            return self._j(200, {"value": S["messages"]})
        self._j(404, {})


@pytest.fixture
def ms():
    reset()
    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{s.server_address[1]}"
    yield base
    s.shutdown(); s.server_close()


class Ctx:
    def __init__(self, home, base, timeout=5):
        self.home = home
        self.saved = {}
        self.extra = {"login_base": base, "graph_base": base, "timeout": timeout}

    def save_env(self, k, v):
        self.saved[k] = v


def run_flow(ctx, redirect_query=None):
    gen = G.connect_flow(ctx)
    first = next(gen)
    q = urllib.parse.parse_qs(urllib.parse.urlparse(first["url"]).query)
    S["challenge"] = q["code_challenge"][0]
    next(gen)  # waiting
    red = q["redirect_uri"][0]
    state = q["state"][0]
    qs = redirect_query(state) if redirect_query else {"code": "goodcode", "state": state}
    urllib.request.urlopen(red + "?" + urllib.parse.urlencode(qs)).read()
    return first, q, list(gen)


def test_auth_url_and_done(ms, tmp_path):
    ctx = Ctx(tmp_path, ms)
    first, q, rest = run_flow(ctx)
    assert first["step"] == "open_url"
    assert q["client_id"] == [G.CLIENT_ID]
    assert q["code_challenge_method"] == ["S256"]
    assert q["redirect_uri"][0].startswith("http://localhost:") and q["redirect_uri"][0].endswith("/clover-signin")
    scopes = q["scope"][0].split()
    for sc in ("offline_access", "User.Read", "Chat.ReadWrite", "ChatMessage.Send"):
        assert sc in scopes
    assert not any("All" in s or "Admin" in s for s in scopes)
    assert rest[-1] == {"step": "done", "account": "Ada Lovelace <ada@acme.test>"}
    assert S["form"][0]["redirect_uri"] == q["redirect_uri"][0]
    p = tmp_path / G.TOKEN_FILE
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    rec = json.loads(p.read_text())
    assert rec["refresh_token"] == "RT1" and rec["name"] == "Ada Lovelace"
    assert ctx.saved["TEAMS_AUTH_MODE"] == "graph"
    assert "AT1" not in json.dumps(ctx.saved)


def test_refresh_when_expired(ms, tmp_path):
    run_flow(Ctx(tmp_path, ms))
    st = G.TokenStore(tmp_path)
    rec = st.load(); rec["expires_at"] = 0; st.save(rec)
    c = G.GraphClient(tmp_path, ms, ms)
    assert c.me()["displayName"] == "Ada Lovelace"
    assert S["refreshes"] == 1
    assert st.load()["refresh_token"] == "RT2"


def test_admin_consent_plain_error(ms, tmp_path):
    ctx = Ctx(tmp_path, ms)
    _, _, rest = run_flow(ctx, lambda st: {
        "error": "access_denied", "state": st,
        "error_description": "AADSTS65001: The user or administrator has not consented"})
    last = rest[-1]
    assert last["step"] == "error"
    assert "admin" in last["text"].lower() and "AADSTS" not in last["text"]
    assert not (tmp_path / G.TOKEN_FILE).exists()


def test_personal_or_forbidden_chats_plain_error(ms, tmp_path):
    S["deny"] = "Chat access needs an admin to approve the app"
    _, _, rest = run_flow(Ctx(tmp_path, ms))
    assert rest[-1]["step"] == "error" and "admin" in rest[-1]["text"].lower()


def test_state_mismatch(ms, tmp_path):
    _, _, rest = run_flow(Ctx(tmp_path, ms), lambda st: {"code": "goodcode", "state": "evil"})
    assert rest[-1]["step"] == "error"


def test_receive_and_send_round_trip(ms, tmp_path):
    run_flow(Ctx(tmp_path, ms))
    from gateway.config import PlatformConfig
    from plugins.platforms.teams.graph_adapter import TeamsGraphAdapter
    client = G.GraphClient(tmp_path, ms, ms)
    ad = TeamsGraphAdapter(PlatformConfig(enabled=True), client=client)
    got = []

    async def handler(event):
        got.append(event)
        return "pong: " + event.text

    ad.set_message_handler(handler)

    async def go():
        assert await ad.connect()
        S["messages"] = [
            {"id": "m1", "messageType": "message", "createdDateTime": "2026-12-09T10:00:01Z",
             "from": {"user": {"id": "u-boss", "displayName": "Boss"}},
             "body": {"contentType": "html", "content": "<p>hello &amp; hi</p>"}},
            {"id": "m0", "messageType": "message", "createdDateTime": "2026-12-09T10:00:02Z",
             "from": {"user": {"id": "u-me", "displayName": "Ada"}},
             "body": {"contentType": "text", "content": "my own"}}]
        n = await ad.poll_once()
        await asyncio.sleep(0.2)
        await ad.disconnect()
        return n

    assert asyncio.run(go()) == 1
    assert got[0].text == "hello & hi"
    assert S["sent"] == ["pong: hello & hi"]

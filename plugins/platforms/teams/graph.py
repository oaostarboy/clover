"""Teams over Microsoft Graph with the user's own Microsoft sign-in.

Route chosen: delegated Microsoft Graph (auth code + PKCE, loopback redirect)
instead of an Azure Bot registration.  The user signs in once; Clover reads
and sends in that user's Teams chats as that user.  No Azure subscription, no
tunnel, no pasted secrets.

Docs:
- Auth code + PKCE, public client, loopback redirect:
  https://learn.microsoft.com/entra/identity-platform/v2-oauth2-auth-code-flow
- Chat permissions (Chat.ReadWrite is user-consentable; ChatMessage.Send too):
  https://learn.microsoft.com/graph/permissions-reference
- chatMessage list/send (work or school accounts only; getAllMessages is
  metered/protected, so we poll per chat instead):
  https://learn.microsoft.com/graph/api/chat-list-messages
  https://learn.microsoft.com/graph/api/chat-post-messages

Sign-in, code exchange, refresh and the token cache use Microsoft's own MSAL
library (``msal.PublicClientApplication``: ``initiate_auth_code_flow`` /
``acquire_token_by_auth_code_flow`` / ``acquire_token_silent`` with a
``SerializableTokenCache``).  Only the loopback listener that catches the
redirect is ours, because MSAL's ``acquire_token_interactive`` needs a local
browser and a headless gateway has none.
"""
from __future__ import annotations

import html
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable, Optional

# Clover's registered Entra app (public client, no secret, multi-tenant).
CLIENT_ID = "c4e434ed-a1b9-4f09-88a3-56c29a4829ab"
LOGIN_BASE = "https://login.microsoftonline.com"
GRAPH_BASE = "https://graph.microsoft.com/v1.0"
# MSAL adds openid/profile/offline_access itself and rejects them if passed.
SCOPES = ["User.Read", "Chat.ReadWrite", "ChatMessage.Send"]
TOKEN_FILE = "auth/microsoft-teams.json"


class TeamsGraphError(Exception):
    """Plain-language failure to show the user."""


def _plain_ms_error(body: str) -> str:
    """Turn an Entra/Graph error payload into one plain sentence."""
    text = body or ""
    try:
        data = json.loads(body)
        text = " ".join(str(data.get(k, "")) for k in
                        ("error", "error_description", "message"))
        err = data.get("error")
        if isinstance(err, dict):
            text = f"{err.get('code', '')} {err.get('message', '')}"
    except Exception:
        pass
    low = text.lower()
    if any(k in text for k in ("AADSTS65001", "AADSTS90094", "AADSTS650051")) or \
            "admin" in low and ("consent" in low or "approval" in low or "approve" in low):
        return ("Your organization needs an admin to approve Clover for Teams. "
                "Ask your Microsoft 365 admin to approve the Clover app, then connect again.")
    if "AADSTS50020" in text or "personal" in low and "not supported" in low:
        return "Teams chats need a work or school Microsoft account, not a personal one."
    if "access_denied" in low:
        return "Microsoft sign-in was cancelled or refused."
    return text.strip()[:300] or "Microsoft returned an error."


def _load_msal():
    """Import msal, lazily installing the small ``platform.teams_graph`` extra."""
    try:
        import msal
        return msal
    except ImportError:
        from tools.lazy_deps import ensure
        ensure("platform.teams_graph", prompt=False)
        import msal
        return msal


def make_app(cache, login_base: str = LOGIN_BASE):
    """A public-client MSAL app.  ``login_base`` other than Microsoft's is only
    used by tests (a fake identity provider) and goes through OIDC discovery."""
    msal = _load_msal()
    if login_base == LOGIN_BASE:
        return msal.PublicClientApplication(
            CLIENT_ID, authority=f"{LOGIN_BASE}/common", token_cache=cache)
    return msal.PublicClientApplication(
        CLIENT_ID, oidc_authority=f"{login_base}/common/v2.0", token_cache=cache)


def _msal_error(result: dict) -> str:
    return _plain_ms_error(json.dumps({
        "error": result.get("error", ""),
        "error_description": result.get("error_description", "")}))


class LoopbackCapture:
    """Listens on 127.0.0.1:<free port>/clover-signin for the redirect."""

    def __init__(self) -> None:
        self.result: dict = {}
        self.event = threading.Event()
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # silence
                pass

            def do_GET(self):
                u = urllib.parse.urlparse(self.path)
                if u.path != "/clover-signin":
                    self.send_response(404); self.end_headers(); return
                outer.result = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"<html><body style='font-family:sans-serif'>"
                                 b"<h3>Clover is connected to Microsoft.</h3>"
                                 b"You can close this tab.</body></html>")
                outer.event.set()

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.redirect_uri = f"http://localhost:{self.port}/clover-signin"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def wait(self, timeout: float) -> dict:
        self.event.wait(timeout)
        return self.result

    def close(self) -> None:
        self.server.shutdown(); self.server.server_close()


def _graph_call(graph_base: str, method: str, path: str, token: str,
                body: Optional[dict] = None) -> dict:
    url = path if path.startswith("http") else graph_base + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise TeamsGraphError(_plain_ms_error(e.read().decode("utf-8", "replace"))) from None
    except urllib.error.URLError as e:
        raise TeamsGraphError(f"Could not reach Microsoft: {e.reason}") from None


class TokenStore:
    """MSAL ``SerializableTokenCache`` persisted to one 0600 file."""

    def __init__(self, home: Path) -> None:
        self.path = Path(home) / TOKEN_FILE

    def load(self):
        msal = _load_msal()
        cache = msal.SerializableTokenCache()
        try:
            cache.deserialize(self.path.read_text())
        except Exception:
            pass
        return cache

    def save(self, cache) -> None:
        if not cache.has_state_changed and self.path.exists():
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(cache.serialize())
        os.replace(tmp, self.path)
        os.chmod(self.path, 0o600)

    def connected(self) -> bool:
        return self.path.exists() and bool(self.load().find("RefreshToken"))


class GraphClient:
    """Minimal Graph client; MSAL does token refresh from the cache."""

    def __init__(self, home: Path, login_base: str = LOGIN_BASE,
                 graph_base: str = GRAPH_BASE) -> None:
        self.store = TokenStore(home)
        self.login_base, self.graph_base = login_base, graph_base

    def _token(self) -> str:
        cache = self.store.load()
        app = make_app(cache, self.login_base)
        accounts = app.get_accounts()
        if not accounts:
            raise TeamsGraphError("Teams is not connected yet. Connect it from the app.")
        res = app.acquire_token_silent(SCOPES, account=accounts[0])
        self.store.save(cache)
        if not res or "access_token" not in res:
            raise TeamsGraphError(
                _msal_error(res) if res else "Microsoft sign-in expired. Connect Teams again.")
        return res["access_token"]

    def request(self, method: str, path: str, body: Optional[dict] = None) -> dict:
        return _graph_call(self.graph_base, method, path, self._token(), body)

    def me(self) -> dict:
        return self.request("GET", "/me")

    def send(self, chat_id: str, text: str) -> str:
        r = self.request("POST", f"/chats/{urllib.parse.quote(chat_id, safe='')}/messages",
                         {"body": {"contentType": "text", "content": text}})
        return r.get("id", "")

    def new_messages(self, me_id: str, since: dict) -> list[dict]:
        """Messages from other people newer than the per-chat watermark in ``since``
        (updated in place).  First sight of a chat only records its watermark."""
        out: list[dict] = []
        chats = self.request("GET", "/me/chats?$top=50").get("value", [])
        for chat in chats:
            cid = chat["id"]
            msgs = self.request(
                "GET", f"/chats/{urllib.parse.quote(cid, safe='')}/messages?$top=20"
            ).get("value", [])
            msgs = [m for m in msgs if m.get("messageType", "message") == "message"]
            msgs.sort(key=lambda m: m.get("createdDateTime", ""))
            mark = since.get(cid)
            if mark is not None:
                for m in msgs:
                    if m.get("createdDateTime", "") > mark:
                        uid = ((m.get("from") or {}).get("user") or {}).get("id")
                        if uid and uid != me_id:
                            out.append({"chat_id": cid, "chat_type": chat.get("chatType", ""),
                                        "id": m.get("id", ""), "text": _strip_html(
                                            (m.get("body") or {}).get("content", "")),
                                        "user_id": uid,
                                        "user_name": ((m.get("from") or {}).get("user") or {}
                                                      ).get("displayName", "")})
            if msgs:
                since[cid] = max(since.get(cid) or "", msgs[-1].get("createdDateTime", ""))
            else:
                since.setdefault(cid, "")
        return out


def _strip_html(s: str) -> str:
    import re
    return html.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


# ── connect flow ──────────────────────────────────────────────────────────────

def connect_flow(ctx):
    """open_url -> waiting -> done.  ``ctx.extra`` may carry test endpoints:
    login_base, graph_base, timeout."""
    ex = getattr(ctx, "extra", None) or {}
    login_base = ex.get("login_base", LOGIN_BASE)
    graph_base = ex.get("graph_base", GRAPH_BASE)
    timeout = float(ex.get("timeout", 300))
    cap = LoopbackCapture()
    try:
        store = TokenStore(ctx.home)
        cache = store.load()
        try:
            app = make_app(cache, login_base)
            flow = app.initiate_auth_code_flow(
                SCOPES, redirect_uri=cap.redirect_uri, prompt="select_account")
        except Exception as e:  # discovery/network failure
            yield {"step": "error", "text": f"Could not reach Microsoft: {e}"[:300]}
            return
        if "auth_uri" not in flow:
            yield {"step": "error", "text": _msal_error(flow)}
            return
        yield {"step": "open_url", "url": flow["auth_uri"],
               "hint": "Sign in with your work Microsoft account and tap Accept."}
        yield {"step": "waiting", "text": "Waiting for Microsoft sign-in..."}
        res = cap.wait(timeout)
        if not res:
            yield {"step": "error", "text": "Microsoft sign-in timed out. Try again."}
            return
        if res.get("error"):
            yield {"step": "error", "text": _msal_error(res)}
            return
        if res.get("state") != flow.get("state") or not res.get("code"):
            yield {"step": "error", "text": "Microsoft sign-in did not match this request. Try again."}
            return
        try:
            tok = app.acquire_token_by_auth_code_flow(flow, res)
        except ValueError:
            yield {"step": "error", "text": "Microsoft sign-in did not match this request. Try again."}
            return
        except Exception as e:
            yield {"step": "error", "text": f"Could not reach Microsoft: {e}"[:300]}
            return
        if "access_token" not in tok:
            yield {"step": "error", "text": _msal_error(tok)}
            return
        try:
            ctx.home.mkdir(parents=True, exist_ok=True)
            # Chats need a work/school account; check before keeping the sign-in.
            me = _graph_call(graph_base, "GET", "/me", tok["access_token"])
            _graph_call(graph_base, "GET", "/me/chats?$top=1", tok["access_token"])
        except TeamsGraphError as e:
            yield {"step": "error", "text": str(e)}
            return
        store.save(cache)
        ctx.save_env("TEAMS_AUTH_MODE", "graph")
        ctx.save_env("TEAMS_GRAPH_USER_ID", me.get("id", ""))
        ctx.save_env("TEAMS_ALLOWED_USERS", me.get("id", ""))
        who = me.get("displayName") or ""
        mail = me.get("mail") or me.get("userPrincipalName") or ""
        yield {"step": "done", "account": f"{who} <{mail}>".strip() if mail else who}
    finally:
        cap.close()

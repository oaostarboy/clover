"""One list of outside tools Clover can connect to, and one way to sign in.

Everything here runs on the owner's own computer. Sign-in tokens are written
to ``<CLOVER_HOME>/connections/<id>.json`` (owner-only file) and never leave
the machine. No Clover server sees a token or any mail.

Sign-in kinds
-------------
``oauth``      Normal provider sign-in page (PKCE, loopback redirect).
``mcp``        The tool's own hosted MCP sign-in (handled by the MCP client).
``app_password``  Email providers without OAuth: auto-filled servers plus a
               link to the provider's app-password page.
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import html
import json
import os
import re
import secrets
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse, parse_qs

CONNECTED = "connected"
NEEDS_SIGN_IN = "needs_sign_in"
NOT_CONNECTED = "not_connected"
NOT_SET_UP = "not_set_up"  # the sign-in needs a client ID that is not configured yet

GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
MS_AUTH = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
MS_TOKEN = "https://login.microsoftonline.com/common/oauth2/v2.0/token"

# Config values (environment or config.yaml `connections:` block). The code is
# ready the moment the owner of the Clover app registers these.
CLIENT_ID_ENV = {
    "google": "CLOVER_GOOGLE_CLIENT_ID",
    "microsoft": "CLOVER_MICROSOFT_CLIENT_ID",
}
# Google desktop clients still require a (non-secret) client secret at the token endpoint.
CLIENT_SECRET_ENV = {"google": "CLOVER_GOOGLE_CLIENT_SECRET"}


@dataclass(frozen=True)
class Connector:
    id: str
    name: str
    group: str                      # email | calendar | files | work
    kind: str                       # oauth | mcp | app_password
    icon: str                       # official-logo asset key
    provider: str = ""              # google | microsoft | ... (oauth)
    scopes: tuple = ()
    plain_scopes: str = ""          # what Clover can do, in plain words
    mcp_name: str = ""              # mcp catalog entry (kind == mcp)
    imap: Optional[dict] = None     # servers (kind == app_password)
    app_password_url: str = ""
    app_password_hint: str = ""
    aliases: tuple = ()


_G = "https://www.googleapis.com/auth/"
_GM = ("openid", "email")
CATALOG: tuple[Connector, ...] = (
    Connector("gmail", "Gmail", "email", "oauth", "google-gmail", "google",
              _GM + (_G + "gmail.readonly", _G + "gmail.send", _G + "gmail.modify",
                                  _G + "contacts.readonly"),
              "Read and send email", aliases=("google mail", "googlemail", "g mail", "gmial")),
    Connector("google-calendar", "Google Calendar", "calendar", "oauth", "google-calendar", "google",
              _GM + (_G + "calendar",), "See and add events", aliases=("gcal", "calendar")),
    Connector("google-drive", "Google Drive", "files", "oauth", "google-drive", "google",
              _GM + (_G + "drive.file",), "Open and save files Clover creates or you pick", aliases=("drive", "gdrive")),
    Connector("outlook", "Outlook", "email", "oauth", "microsoft-outlook", "microsoft",
              ("offline_access", "openid", "email", "User.Read", "Mail.ReadWrite", "Mail.Send"),
              "Read and send email", aliases=("hotmail", "live", "microsoft 365", "m365", "office 365", "outlok")),
    Connector("microsoft-calendar", "Microsoft Calendar", "calendar", "oauth", "microsoft-outlook", "microsoft",
              ("offline_access", "openid", "email", "User.Read", "Calendars.ReadWrite"), "See and add events"),
    Connector("onedrive", "OneDrive", "files", "oauth", "microsoft-onedrive", "microsoft",
              ("offline_access", "openid", "email", "User.Read", "Files.ReadWrite"), "Open and save files"),
    Connector("icloud", "iCloud Mail", "email", "app_password", "apple-icloud",
              imap={"imap": ("imap.mail.me.com", 993), "smtp": ("smtp.mail.me.com", 587)},
              app_password_url="https://account.apple.com/account/manage/section/security",
              app_password_hint="Sign in, choose App-Specific Passwords, tap +, name it Clover, then copy the password.",
              plain_scopes="Read and send email", aliases=("apple mail", "me.com")),
    Connector("zoho", "Zoho Mail", "email", "app_password", "zoho-mail",
              imap={"imap": ("imap.zoho.com", 993), "smtp": ("smtp.zoho.com", 587)},
              app_password_url="https://accounts.zoho.com/home#security/app_password",
              app_password_hint="Choose App Passwords, tap Generate New Password, name it Clover, then copy it.",
              plain_scopes="Read and send email"),
    Connector("yahoo", "Yahoo Mail", "email", "app_password", "yahoo-mail",
              imap={"imap": ("imap.mail.yahoo.com", 993), "smtp": ("smtp.mail.yahoo.com", 587)},
              app_password_url="https://login.yahoo.com/account/security/app-passwords",
              app_password_hint="Tap Generate app password, name it Clover, then copy it.",
              plain_scopes="Read and send email"),
    Connector("other-email", "Other email", "email", "app_password", "mail",
              imap={"imap": None, "smtp": None}, plain_scopes="Read and send email",
              app_password_hint="Type your email address. Clover finds the servers; you add your mail password or app password."),
    Connector("notion", "Notion", "work", "mcp", "notion", mcp_name="notion",
              plain_scopes="Find and edit pages you share"),
    Connector("slack", "Slack", "work", "mcp", "slack", mcp_name="slack",
              plain_scopes="Search and post in your workspace"),
    Connector("linear", "Linear", "work", "mcp", "linear", mcp_name="linear", plain_scopes="Find and update issues"),
    Connector("asana", "Asana", "work", "mcp", "asana", mcp_name="asana", plain_scopes="Find and update tasks"),
    Connector("dropbox", "Dropbox", "files", "mcp", "dropbox", mcp_name="dropbox", plain_scopes="Open and save files"),
)
_BY_ID = {c.id: c for c in CATALOG}

# ---------------------------------------------------------------------------
# Email-address auto-detect
# ---------------------------------------------------------------------------
_DOMAIN_MAP = {
    "gmail.com": "gmail", "googlemail.com": "gmail",
    "outlook.com": "outlook", "hotmail.com": "outlook", "live.com": "outlook", "msn.com": "outlook",
    "outlook.fr": "outlook", "hotmail.fr": "outlook", "live.ca": "outlook", "hotmail.ca": "outlook",
    "icloud.com": "icloud", "me.com": "icloud", "mac.com": "icloud",
    "zoho.com": "zoho", "zohomail.com": "zoho", "zoho.eu": "zoho", "zohomail.eu": "zoho",
    "zohocloud.ca": "zoho", "zohomail.ca": "zoho", "zoho.in": "zoho", "zohomail.in": "zoho",
    "zoho.com.au": "zoho", "zohomail.com.au": "zoho", "zoho.jp": "zoho", "zohomail.jp": "zoho",
    "zoho.sa": "zoho", "zohomail.sa": "zoho",
    "yahoo.com": "yahoo", "ymail.com": "yahoo", "yahoo.ca": "yahoo", "yahoo.fr": "yahoo", "rocketmail.com": "yahoo",
}

_ZOHO_REGIONS: tuple[tuple[tuple[str, ...], str], ...] = (
    ((".zohocloud.ca", ".zohomail.ca", ".ca"), "zohocloud.ca"),
    ((".zoho.eu", ".zohomail.eu", ".eu"), "zoho.eu"),
    ((".zoho.in", ".zohomail.in", ".in"), "zoho.in"),
    ((".zoho.com.au", ".zohomail.com.au", ".com.au"), "zoho.com.au"),
    ((".zoho.jp", ".zohomail.jp", ".jp"), "zoho.jp"),
    ((".zoho.sa", ".zohomail.sa", ".sa"), "zoho.sa"),
)
_ZOHO_MX_SUFFIXES = (
    "zoho.com", "zoho.eu", "zohomail.com", "zohocloud.ca",
    "zoho.in", "zoho.com.au", "zoho.jp", "zoho.sa",
)
_SAFE_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


def _mx_hosts(domain: str) -> list[str]:
    """MX lookup, best effort (custom domains on Google Workspace / Microsoft 365)."""
    domain = (domain or "").strip().lower().rstrip(".")
    if not _SAFE_DOMAIN_RE.match(domain):
        return []
    try:
        import dns.resolver  # type: ignore
        return [str(r.exchange).rstrip(".").lower() for r in dns.resolver.resolve(domain, "MX")]
    except ImportError:
        pass
    except Exception:
        return []
    try:
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 3.0,
            "stdin": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(["nslookup", "-type=mx", domain], **kwargs)
        out = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        hosts = [m.rstrip(".").lower() for m in re.findall(r"mail exchanger\s*=\s*(?:\d+\s+)?([^\s,]+)", out, re.I)]
        return [h for h in hosts if "." in h]
    except Exception:
        return []


def detect_provider(email: str, mx_lookup: Callable[[str], list[str]] = _mx_hosts) -> dict:
    """Work out the connector for an address. Returns ``{id, name, kind, email, reason}``."""
    addr = (email or "").strip().lower()
    if "@" not in addr or addr.startswith("@") or addr.endswith("@") or any(ch.isspace() for ch in addr):
        return {"id": None, "reason": "not_an_address", "email": addr}
    local, domain = addr.rsplit("@", 1)
    if not local or "." not in domain or domain.startswith(".") or domain.endswith("."):
        return {"id": None, "reason": "not_an_address", "email": addr}
    cid = _DOMAIN_MAP.get(domain)
    reason = "known_domain"
    mx_found: list[str] = []
    if not cid:
        reason = "mail_server"
        mx_found = mx_lookup(domain)
        for host in mx_found:
            if host.endswith(("google.com", "googlemail.com")):
                cid = "gmail"
            elif host.endswith(("mail.protection.outlook.com", "outlook.com")):
                cid = "outlook"
            elif host.endswith(_ZOHO_MX_SUFFIXES):
                cid = "zoho"
            elif host.endswith(("icloud.com", "mail.me.com")):
                cid = "icloud"
            elif host.endswith("yahoodns.net"):
                cid = "yahoo"
            if cid:
                break
    if not cid:
        cid, reason = "other-email", "unknown"
    c = _BY_ID[cid]
    res: dict[str, Any] = {"id": cid, "name": c.name, "kind": c.kind, "email": addr, "reason": reason}
    if mx_found:
        res["mx"] = mx_found
    return res


# ---------------------------------------------------------------------------
# Storage (owner's computer only)
# ---------------------------------------------------------------------------
def _home() -> Path:
    from clover_constants import get_clover_home
    return Path(get_clover_home())


def store_dir() -> Path:
    return _home() / "connections"


def _path(cid: str) -> Path:
    return store_dir() / f"{cid}.json"


def _replace_with_retry(tmp: Path | str, dest: Path | str, retries: int = 6) -> None:
    """Replace ``dest`` with ``tmp``, retrying brief Windows sharing-violation locks."""
    delay = 0.01
    for attempt in range(retries):
        try:
            os.replace(tmp, dest)
            return
        except PermissionError:
            if attempt >= retries - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.15)


def _write(cid: str, data: dict) -> None:
    d = store_dir()
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    p = _path(cid)
    tmp = d / f".{cid}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        _replace_with_retry(tmp, p)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _read(cid: str) -> Optional[dict]:
    try:
        return json.loads(_path(cid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def where_stored(cid: str) -> str:
    """Plain-words answer to 'where does my sign-in live?'"""
    c = _BY_ID[cid]
    if c.kind == "mcp":
        return f"Your {c.name} sign-in is kept in a private file on this computer. It never goes to a Clover server."
    return (f"Your {c.name} sign-in is kept in a private file on this computer "
            f"({store_dir()}). It never goes to a Clover server, and neither does your mail.")


def mark_needs_sign_in(cid: str, reason: str = "expired") -> None:
    """Call when a provider rejects a token. Flips the row to 'sign in again'."""
    data = _read(cid) or {}
    data["needs_sign_in"] = reason
    _write(cid, data)


def disconnect(cid: str) -> None:
    try:
        _path(cid).unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def _bundled(provider: str) -> dict:
    """Sign-in app details the desktop app ships (a file it writes at packaging time, never in git).

    ``CLOVER_CONNECT_DEFAULTS`` names the file (else ``<home>/connect-defaults.json``): ``{"google": {"client_id": ..., "client_secret": ...}, ...}``.
    """
    explicit = os.environ.get("CLOVER_CONNECT_DEFAULTS", "").strip()
    paths = [explicit] if explicit else [
        str(_home() / "connect-defaults.json"),
        str(Path.home() / ".clover" / "connect-defaults.json"),
    ]
    for path in paths:
        if not path:
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                got = (json.load(fh) or {}).get(provider) or {}
            if isinstance(got, dict) and got:
                return got
        except (OSError, ValueError):
            continue
    return {}


def client_id(provider: str) -> str:
    v = os.environ.get(CLIENT_ID_ENV.get(provider, ""), "").strip()
    if v:
        return v
    try:
        from clover_cli.config import load_config
        v = str(((load_config().get("connections") or {}).get(provider) or {}).get("client_id") or "").strip()
    except Exception:
        v = ""
    return v or str(_bundled(provider).get("client_id") or "").strip()


def client_secret(provider: str) -> str:
    v = os.environ.get(CLIENT_SECRET_ENV.get(provider, ""), "").strip()
    return v or str(_bundled(provider).get("client_secret") or "").strip()


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------
_STATUS_TEXT = {
    CONNECTED: "Connected",
    NEEDS_SIGN_IN: "needs you to sign in again",
    NOT_CONNECTED: "Not connected",
    NOT_SET_UP: "Not set up yet",
}


def _mcp_status(c: Connector) -> str:
    try:
        from clover_cli import mcp_catalog
        installed = mcp_catalog.is_installed(c.mcp_name)
    except Exception:
        installed = False
    if not installed:
        return NOT_CONNECTED
    if _read(c.id) and (_read(c.id) or {}).get("needs_sign_in"):
        return NEEDS_SIGN_IN
    tokens = _home() / "mcp-tokens" / f"{c.mcp_name}.json"
    return CONNECTED if tokens.exists() else NEEDS_SIGN_IN


def status_of(c: Connector, now: Optional[float] = None) -> str:
    data = _read(c.id)
    if c.kind == "mcp":
        return _mcp_status(c)
    if not data:
        if c.kind == "oauth" and not client_id(c.provider):
            return NOT_SET_UP
        return NOT_CONNECTED
    if data.get("needs_sign_in"):
        return NEEDS_SIGN_IN
    if c.kind == "oauth":
        now = time.time() if now is None else now
        # An access token past its life is fine while a refresh token exists.
        if not data.get("refresh_token") and data.get("expires_at", 0) <= now:
            return NEEDS_SIGN_IN
    return CONNECTED


def list_connectors(now: Optional[float] = None) -> list[dict]:
    """The one shared list every screen and /connect renders."""
    rows = []
    for c in CATALOG:
        st = status_of(c, now)
        data = _read(c.id) or {}
        rows.append({
            "id": c.id, "name": c.name, "group": c.group, "kind": c.kind, "icon": c.icon,
            "status": st, "status_text": _STATUS_TEXT[st],
            "account": data.get("email", ""), "what": c.plain_scopes,
        })
    return rows


def find(text: str) -> Optional[Connector]:
    t = (text or "").strip().lower()
    if not t:
        return None
    if t in _BY_ID:
        return _BY_ID[t]
    for c in CATALOG:
        if t == c.name.lower() or t in c.aliases:
            return c
    return None


# ---------------------------------------------------------------------------
# OAuth (PKCE, loopback redirect)
# ---------------------------------------------------------------------------
def _pending_path() -> Path:
    return store_dir() / "pending.json"


def _load_pending() -> dict:
    try:
        return json.loads(_pending_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_pending(p: dict) -> None:
    store_dir().mkdir(parents=True, exist_ok=True)
    fd = os.open(_pending_path(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(p, f)


class NotSetUp(RuntimeError):
    """The sign-in needs a client ID that is not configured yet."""


def begin_signin(cid: str, redirect_uri: str, login_hint: str = "") -> dict:
    """Build the one-tap sign-in link. Returns ``{url, state}``."""
    c = _BY_ID[cid]
    if c.kind != "oauth":
        raise ValueError(f"{c.name} does not use an OAuth sign-in")
    cl = client_id(c.provider)
    if not cl:
        raise NotSetUp(f"{c.name} sign-in is not set up yet.")
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    params = {
        "client_id": cl, "redirect_uri": redirect_uri, "response_type": "code",
        "scope": " ".join(c.scopes), "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256",
    }
    if c.provider == "google":
        params.update(access_type="offline", prompt="consent", include_granted_scopes="true")
        base = GOOGLE_AUTH
    else:
        params["prompt"] = "select_account"
        base = MS_AUTH
    if login_hint:
        params["login_hint"] = login_hint
    pend = _load_pending()
    now = time.time()
    pend = {k: v for k, v in pend.items() if now - v.get("at", 0) < 900}
    pend[state] = {"id": cid, "verifier": verifier, "redirect_uri": redirect_uri, "at": now}
    _save_pending(pend)
    return {"url": f"{base}?{urlencode(params)}", "state": state}


def _post_form(url: str, data: dict) -> dict:
    import urllib.request
    req = urllib.request.Request(url, data=urlencode(data).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 - fixed https endpoints
        return json.loads(r.read())


def complete_signin(callback_url_or_query: str, post: Callable[[str, dict], dict] = _post_form,
                    now: Optional[float] = None) -> dict:
    """Finish sign-in from the redirect the browser landed on. Stores tokens locally."""
    q = parse_qs(urlparse(callback_url_or_query).query or callback_url_or_query.lstrip("?"))
    state = (q.get("state") or [""])[0]
    pend = _load_pending()
    entry = pend.get(state)
    if not entry:
        raise ValueError("This sign-in link is old or was already used. Ask for a new one.")
    if "error" in q:
        pend.pop(state, None)
        _save_pending(pend)
        raise ValueError("Sign-in was cancelled." if q["error"][0] == "access_denied" else f"Sign-in failed: {q['error'][0]}")
    c = _BY_ID[entry["id"]]
    body = {
        "grant_type": "authorization_code", "code": q["code"][0], "client_id": client_id(c.provider),
        "redirect_uri": entry["redirect_uri"], "code_verifier": entry["verifier"],
    }
    if client_secret(c.provider):
        body["client_secret"] = client_secret(c.provider)
    tok = post(GOOGLE_TOKEN if c.provider == "google" else MS_TOKEN, body)
    pend.pop(state, None)
    _save_pending(pend)
    t0 = time.time() if now is None else now
    data = {
        "access_token": tok["access_token"], "refresh_token": tok.get("refresh_token", ""),
        "expires_at": t0 + int(tok.get("expires_in", 3600)), "scope": tok.get("scope", ""),
        "email": _email_from_id_token(tok.get("id_token", "")), "connected_at": t0,
    }
    _write(c.id, data)
    return {"id": c.id, "status": CONNECTED, "email": data["email"]}


def _email_from_id_token(tok: str) -> str:
    try:
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        j = json.loads(base64.urlsafe_b64decode(payload))
        return j.get("email") or j.get("preferred_username") or ""
    except Exception:
        return ""


def access_token(cid: str, post: Callable[[str, dict], dict] = _post_form, now: Optional[float] = None) -> str:
    """A working access token, refreshed if needed. Marks 'sign in again' if refusal."""
    c = _BY_ID[cid]
    data = _read(cid)
    if not data or data.get("needs_sign_in"):
        raise PermissionError(sign_in_again_text(c))
    t = time.time() if now is None else now
    if data.get("expires_at", 0) - 60 > t:
        return data["access_token"]
    if not data.get("refresh_token"):
        mark_needs_sign_in(cid)
        raise PermissionError(sign_in_again_text(c))
    body = {"grant_type": "refresh_token", "refresh_token": data["refresh_token"], "client_id": client_id(c.provider)}
    if client_secret(c.provider):
        body["client_secret"] = client_secret(c.provider)
    try:
        tok = post(GOOGLE_TOKEN if c.provider == "google" else MS_TOKEN, body)
    except Exception as exc:  # invalid_grant / revoked / expired refresh token
        if _is_auth_rejection(exc):
            mark_needs_sign_in(cid, "refresh_rejected")
            raise PermissionError(sign_in_again_text(c)) from exc
        raise
    data.update(access_token=tok["access_token"], expires_at=t + int(tok.get("expires_in", 3600)))
    if tok.get("refresh_token"):
        data["refresh_token"] = tok["refresh_token"]
    _write(cid, data)
    return data["access_token"]


def _is_auth_rejection(exc: Exception) -> bool:
    code = getattr(exc, "code", None)
    text = str(exc).lower()
    return code in (400, 401) or "invalid_grant" in text or "unauthorized" in text


def sign_in_again_text(c: Connector) -> str:
    return f"{c.name} needs you to sign in again. Type /connect {c.id} and tap the link."


# ---------------------------------------------------------------------------
# Loopback listener: the browser lands here, so nobody copies or pastes a code.
# ---------------------------------------------------------------------------
_DONE_PAGE = (b"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
              b"<body style='font:20px system-ui;text-align:center;padding:12vh 24px'>"
              b"<h2>%s</h2><p>You can close this tab and go back to Clover.</p>")


def start_signin_listener(post: Callable[[str, dict], dict] = _post_form, timeout: float = 600.0,
                          host: str = "127.0.0.1") -> str:
    """Open a one-shot listener on 127.0.0.1 and return its redirect URI (``host`` is the name the browser is sent to:
    Microsoft accepts only ``localhost`` for a desktop app, Google takes the loopback address)."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if urlparse(self.path).path != "/clover-signin":
                self.send_response(404); self.end_headers(); return
            try:
                out = complete_signin(self.path, post)
                text = f"{_BY_ID[out['id']].name} is connected"
                code = 200
            except HTTPError:
                text = "Sign-in didn't finish. Go back to Clover and try again."
                code = 400
            except Exception as exc:  # shown in plain words
                text = str(exc) or "Sign-in didn't finish. Go back to Clover and try again."
                code = 400
            msg = html.escape(text).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(_DONE_PAGE % msg)
            threading.Thread(target=self.server.shutdown, daemon=True).start()

        def log_message(self, *a):  # keep codes out of logs
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    srv.timeout = timeout
    timer = threading.Timer(timeout, srv.shutdown)
    timer.daemon = True

    def run():
        try:
            srv.serve_forever()
        finally:
            timer.cancel()
            srv.server_close()

    threading.Thread(target=run, daemon=True).start()
    timer.start()
    return f"http://{host}:{srv.server_address[1]}/clover-signin"


def _zoho_region_host(email: str, mx_hosts: Optional[list[str]] = None) -> str:
    """Resolve Zoho regional root domain (zoho.com, zohocloud.ca, zoho.eu, zoho.in, zoho.com.au, zoho.jp, zoho.sa)."""
    candidates = [email.rsplit("@", 1)[-1].lower()] if "@" in email else []
    if mx_hosts:
        candidates = [h.lower() for h in mx_hosts] + candidates
    for cand in candidates:
        for suffixes, region in _ZOHO_REGIONS:
            if cand == region or cand.endswith(suffixes):
                return region
    return "zoho.com"


# ---------------------------------------------------------------------------
# App-password email
# ---------------------------------------------------------------------------
def email_setup(cid: str, email: str, mx_hosts: Optional[list[str]] = None) -> dict:
    """Servers auto-filled from the address, plus the page to get an app password."""
    c = _BY_ID[cid]
    if c.kind != "app_password":
        raise ValueError(f"{c.name} does not use an app password")
    imap = c.imap or {}
    domain = email.rsplit("@", 1)[-1].lower() if "@" in email else ""
    imap_srv, smtp_srv = imap.get("imap"), imap.get("smtp")
    app_url = c.app_password_url
    if cid == "zoho":
        region = _zoho_region_host(email, mx_hosts)
        imap_srv = (f"imap.{region}", 993)
        smtp_srv = (f"smtp.{region}", 587)
        app_url = f"https://accounts.{region}/home#security/app_password"
    elif not imap_srv and domain:
        imap_srv, smtp_srv = (f"imap.{domain}", 993), (f"smtp.{domain}", 587)
    return {"id": cid, "email": email, "imap": imap_srv, "smtp": smtp_srv,
            "app_password_url": app_url, "hint": c.app_password_hint}


def save_app_password(cid: str, email: str, password: str, check: Optional[Callable[[dict, str], None]] = None) -> dict:
    """Store an app password locally after a live check (if ``check`` is given)."""
    setup = email_setup(cid, email)
    if check:
        try:
            check(setup, password)
        except Exception as exc:
            raise ValueError(f"{_BY_ID[cid].name} did not accept that password. Make a new app password and try again.") from exc
    _write(cid, {"email": email, "password": password, "imap": setup["imap"], "smtp": setup["smtp"], "connected_at": time.time()})
    return {"id": cid, "status": CONNECTED, "email": email}


# ---------------------------------------------------------------------------
# Chat reply for /connect
# ---------------------------------------------------------------------------
def render_list(rows: Optional[list[dict]] = None) -> str:
    rows = rows if rows is not None else list_connectors()
    mark = {CONNECTED: "✅", NEEDS_SIGN_IN: "⚠️", NOT_CONNECTED: "➕", NOT_SET_UP: "➕"}
    lines = ["Your connections", ""]
    for r in rows:
        who = f" ({r['account']})" if r["account"] else ""
        txt = r["status_text"] if r["status"] != NEEDS_SIGN_IN else f"{r['name']} needs you to sign in again"
        lines.append(f"{mark[r['status']]} {r['name']}{who}: {txt if r['status'] == NEEDS_SIGN_IN else r['status_text']}")
    lines += ["", "Type /connect gmail (or any name above) to connect one. Or type /connect and your email address."]
    return "\n".join(lines)


def _truncate_echo(raw: str, limit: int = 60) -> str:
    s = " ".join((raw or "").split())
    return s if len(s) <= limit else s[:limit] + "…"


def _suggest_connector(query: str) -> Optional[Connector]:
    q = " ".join((query or "").strip().lower().split())
    if not q or len(q) > 40:
        return None
    lookup: dict[str, Connector] = {}
    for c in CATALOG:
        lookup[c.id] = c
        lookup[c.name.lower()] = c
        for al in c.aliases:
            lookup[al.lower()] = c
    matches = difflib.get_close_matches(q, list(lookup.keys()), n=1, cutoff=0.72)
    return lookup[matches[0]] if matches else None


def connect_reply(args: str, redirect_uri: Optional[str] = None) -> tuple[str, dict]:
    """Text + data for ``/connect [name | email]``."""
    arg = (args or "").strip()
    if not arg:
        return render_list(), {"connectors": list_connectors()}
    if arg.lower() in {"email", "mail"}:
        return (
            "Type /connect gmail or /connect outlook, or type /connect followed by your email address.",
            {},
        )
    mx_found: list[str] = []
    if "@" in arg:
        if any(ch.isspace() for ch in arg):
            return "Enter only a service name or email address. Don't share passwords in chat.", {}
        det = detect_provider(arg)
        cid = det["id"]
        if not cid:
            return "That does not look like an email address. Try /connect you@example.com or /connect gmail.", {}
        email = det["email"]
        mx_found = det.get("mx") or []
    else:
        c = find(arg) or _suggest_connector(arg)
        if not c:
            names = ", ".join(x.name for x in CATALOG if x.kind != "app_password")
            shown = _truncate_echo(arg)
            return f"I don't know \"{shown}\". I can connect: {names}.", {}
        cid, email = c.id, ""
    c = _BY_ID[cid]
    if c.kind == "oauth":
        try:
            if not client_id(c.provider):
                raise NotSetUp(c.name)
            s = begin_signin(cid, redirect_uri or start_signin_listener(
                host="localhost" if c.provider == "microsoft" else "127.0.0.1"), login_hint=email)
        except NotSetUp:
            return (f"{c.name} sign-in isn't set up yet on this Clover. It will be switched on in an update.",
                    {"id": cid, "status": NOT_SET_UP})
        verb = "Sign in again" if status_of(c) == NEEDS_SIGN_IN else f"Connect {c.name}"
        return (f"{verb}: {s['url']}\n\nOpen it on the computer running Clover, pick your account and tap Allow. "
                f"{where_stored(cid)}", {"id": cid, "url": s["url"], "status": NOT_CONNECTED})
    if c.kind == "mcp":
        return (f"To connect {c.name}, open Connections in the Clover app and tap Connect {c.name}. "
                f"{where_stored(cid)}", {"id": cid, "kind": "mcp"})
    setup = email_setup(cid, email, mx_found) if email else email_setup(cid, f"x@{c.id}.com")
    if cid == "other-email" and email:
        body = (
            f"Clover couldn't detect Gmail or Outlook for {_truncate_echo(email)} automatically, and "
            "direct app-password email isn't available yet. Don't share passwords in chat. "
            "If this address uses Google Workspace or Microsoft 365, type /connect gmail or /connect outlook."
        )
    else:
        body = (
            f"{c.name} isn't available in Clover yet. Don't share passwords in chat. "
            "Open Connections in Settings to see what's available."
        )
    return body, {"id": cid, "kind": "app_password", "setup": setup}

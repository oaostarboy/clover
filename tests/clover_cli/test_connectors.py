"""Tests for the shared connector list, sign-in and /connect."""
import base64, hashlib, json, time
from urllib.parse import urlparse, parse_qs

import pytest

from clover_cli import connectors as cn
from clover_cli.slash_exec import CommandContext, execute_command


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOVER_HOME", str(tmp_path))
    for v in ("CLOVER_GOOGLE_CLIENT_ID", "CLOVER_MICROSOFT_CLIENT_ID", "CLOVER_GOOGLE_CLIENT_SECRET"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr("clover_cli.connectors.client_id", lambda p: __import__("os").environ.get(cn.CLIENT_ID_ENV[p], ""))
    return tmp_path


def _rows():
    return {r["id"]: r for r in cn.list_connectors()}


def test_detect_known_and_custom_domains():
    assert cn.detect_provider("a@gmail.com")["id"] == "gmail"
    assert cn.detect_provider("a@hotmail.ca")["id"] == "outlook"
    assert cn.detect_provider("a@me.com")["id"] == "icloud"
    assert cn.detect_provider("a@zoho.eu")["id"] == "zoho"
    mx = lambda d: ["aspmx.l.google.com"]
    assert cn.detect_provider("boss@shop.ca", mx)["id"] == "gmail"
    mx = lambda d: ["shop-ca.mail.protection.outlook.com"]
    assert cn.detect_provider("boss@shop.ca", mx)["id"] == "outlook"
    assert cn.detect_provider("boss@shop.ca", lambda d: [])["id"] == "other-email"
    assert cn.detect_provider("nope")["id"] is None


def test_oauth_rows_say_not_set_up_until_client_id(monkeypatch):
    assert _rows()["gmail"]["status"] == cn.NOT_SET_UP
    monkeypatch.setenv("CLOVER_GOOGLE_CLIENT_ID", "abc.apps.googleusercontent.com")
    assert _rows()["gmail"]["status"] == cn.NOT_CONNECTED
    assert _rows()["icloud"]["status"] == cn.NOT_CONNECTED


def test_signin_link_is_pkce_and_complete_stores_locally(monkeypatch, home):
    monkeypatch.setenv("CLOVER_GOOGLE_CLIENT_ID", "abc")
    s = cn.begin_signin("gmail", "http://127.0.0.1:5000/cb")
    q = parse_qs(urlparse(s["url"]).query)
    assert q["code_challenge_method"] == ["S256"] and q["access_type"] == ["offline"]
    assert "gmail.send" in q["scope"][0]
    verifier = json.loads((home / "connections" / "pending.json").read_text())[s["state"]]["verifier"]
    want = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert q["code_challenge"] == [want]
    idt = "x." + base64.urlsafe_b64encode(b'{"email":"o@gmail.com"}').decode().rstrip("=") + ".y"
    seen = {}
    def post(url, body):
        seen.update(body); return {"access_token": "AT", "refresh_token": "RT", "expires_in": 3600, "id_token": idt}
    out = cn.complete_signin(f"http://127.0.0.1:5000/cb?code=C&state={s['state']}", post)
    assert out["email"] == "o@gmail.com" and seen["code_verifier"] == verifier
    assert _rows()["gmail"]["status"] == cn.CONNECTED
    f = home / "connections" / "gmail.json"
    assert oct(f.stat().st_mode & 0o777) == "0o600"
    with pytest.raises(ValueError):  # state is single-use
        cn.complete_signin(f"http://x/cb?code=C&state={s['state']}", post)


def test_cancelled_signin_is_plain(monkeypatch):
    monkeypatch.setenv("CLOVER_GOOGLE_CLIENT_ID", "abc")
    s = cn.begin_signin("gmail", "http://127.0.0.1:5000/cb")
    with pytest.raises(ValueError, match="cancelled"):
        cn.complete_signin(f"http://x/cb?error=access_denied&state={s['state']}")


def test_expired_refusal_flips_to_sign_in_again(monkeypatch):
    monkeypatch.setenv("CLOVER_GOOGLE_CLIENT_ID", "abc")
    cn._write("gmail", {"access_token": "old", "refresh_token": "RT", "expires_at": 1, "email": "o@gmail.com"})
    def boom(url, body): raise RuntimeError("invalid_grant: Token has been expired or revoked.")
    with pytest.raises(PermissionError, match="Gmail needs you to sign in again"):
        cn.access_token("gmail", boom)
    assert _rows()["gmail"]["status"] == cn.NEEDS_SIGN_IN
    text, data = cn.connect_reply("gmail")
    assert text.startswith("Sign in again: https://accounts.google.com/")


def test_refresh_keeps_working(monkeypatch):
    monkeypatch.setenv("CLOVER_GOOGLE_CLIENT_ID", "abc")
    cn._write("gmail", {"access_token": "old", "refresh_token": "RT", "expires_at": 1})
    tok = cn.access_token("gmail", lambda u, b: {"access_token": "new", "expires_in": 3600})
    assert tok == "new" and _rows()["gmail"]["status"] == cn.CONNECTED


def test_no_refresh_token_and_expired_means_sign_in_again(monkeypatch):
    monkeypatch.setenv("CLOVER_MICROSOFT_CLIENT_ID", "abc")
    cn._write("outlook", {"access_token": "a", "refresh_token": "", "expires_at": 5})
    assert _rows()["outlook"]["status"] == cn.NEEDS_SIGN_IN


def test_app_password_autofill_and_bad_password():
    s = cn.email_setup("icloud", "me@icloud.com")
    assert s["imap"] == ("imap.mail.me.com", 993) and "account.apple.com" in s["app_password_url"]
    s = cn.email_setup("other-email", "me@shop.ca")
    assert s["imap"][0] == "imap.shop.ca"
    def bad(setup, pw): raise OSError("auth")
    with pytest.raises(ValueError, match="did not accept"):
        cn.save_app_password("zoho", "me@zoho.com", "pw", bad)
    assert _rows()["zoho"]["status"] == cn.NOT_CONNECTED
    cn.save_app_password("zoho", "me@zoho.com", "pw", lambda s, p: None)
    assert _rows()["zoho"]["status"] == cn.CONNECTED and _rows()["zoho"]["account"] == "me@zoho.com"


def test_connect_command_list_and_link(monkeypatch):
    r = execute_command("connect", CommandContext(surface="gateway", args=""))
    assert "Gmail" in r.text and "Notion" in r.text
    r = execute_command("connect", CommandContext(surface="gateway", args="gmail"))
    assert "isn't set up yet" in r.text
    monkeypatch.setenv("CLOVER_GOOGLE_CLIENT_ID", "abc")
    r = execute_command("connect", CommandContext(surface="telegram", args="boss@gmail.com"))
    assert "https://accounts.google.com/" in r.text and "never goes to a Clover server" in r.text
    r = execute_command("connect", CommandContext(surface="cli", args="banana"))
    assert "don't know" in r.text


def test_text_never_names_other_brands():
    for cid in [c.id for c in cn.CATALOG]:
        text, _ = cn.connect_reply(cid)
        for bad in ("Codync", "Hermes", "fork", "T3"):
            assert bad not in text


def test_browser_lands_on_local_listener_and_finishes_without_paste(monkeypatch, home):
    """Real HTTP hit on the loopback listener completes the sign-in."""
    import urllib.request
    monkeypatch.setenv("CLOVER_GOOGLE_CLIENT_ID", "abc")
    post = lambda u, b: {"access_token": "AT", "refresh_token": "RT", "expires_in": 3600}
    redirect = cn.start_signin_listener(post, timeout=30)
    assert redirect.startswith("http://127.0.0.1:")
    s = cn.begin_signin("gmail", redirect)
    page = urllib.request.urlopen(f"{redirect}?code=C&state={s['state']}", timeout=10).read().decode()
    assert "Gmail is connected" in page
    assert _rows()["gmail"]["status"] == cn.CONNECTED


def test_listener_shows_plain_message_for_stale_link(monkeypatch):
    import urllib.request, urllib.error
    redirect = cn.start_signin_listener(timeout=30)
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(f"{redirect}?code=C&state=nope", timeout=10)
    assert b"old or was already used" in e.value.read()


@pytest.mark.asyncio
async def test_gateway_connect_is_owner_only(monkeypatch):
    import types
    from gateway.slash_commands import GatewaySlashCommandsMixin as M
    monkeypatch.setenv("CLOVER_GOOGLE_CLIENT_ID", "abc")
    def runner(admin):
        r = types.SimpleNamespace(); r._proactive_caller_is_admin = lambda src: admin; return r
    ev = types.SimpleNamespace(source=types.SimpleNamespace(), internal=False, get_command_args=lambda: "")
    from clover_cli import phone_host
    assert await M._handle_connect_command(runner(False), ev) == phone_host.NOT_OWNER_TEXT
    assert "Your connections" in await M._handle_connect_command(runner(True), ev)
    ev.internal = True
    assert await M._handle_connect_command(runner(True), ev) == phone_host.NOT_OWNER_TEXT


def test_bundled_defaults_fill_in_the_client_when_config_has_none(monkeypatch, tmp_path):
    monkeypatch.undo()  # use the real client_id(), not the env-only stand-in
    monkeypatch.delenv("CLOVER_GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("CLOVER_GOOGLE_CLIENT_SECRET", raising=False)
    f = tmp_path / "connect-defaults.json"
    f.write_text(json.dumps({"google": {"client_id": "bundled.apps.googleusercontent.com", "client_secret": "s3"}}))
    monkeypatch.setenv("CLOVER_CONNECT_DEFAULTS", str(f))
    monkeypatch.setattr("clover_cli.config.load_config", lambda: {})
    assert cn.client_id("google") == "bundled.apps.googleusercontent.com"
    assert cn.client_secret("google") == "s3"
    assert cn.client_id("microsoft") == ""  # not shipped: stays 'Not set up yet'
    monkeypatch.setenv("CLOVER_GOOGLE_CLIENT_ID", "mine")
    assert cn.client_id("google") == "mine"  # the user's own always wins


def test_gmail_asks_for_modify_and_contacts_too():
    scopes = " ".join(cn._BY_ID["gmail"].scopes)
    assert "gmail.modify" in scopes and "contacts.readonly" in scopes and "gmail.send" in scopes


def test_microsoft_signin_redirects_to_localhost_and_google_keeps_loopback_ip(monkeypatch):
    monkeypatch.setenv("CLOVER_GOOGLE_CLIENT_ID", "g")
    monkeypatch.setenv("CLOVER_MICROSOFT_CLIENT_ID", "m")
    seen = []
    real = cn.start_signin_listener

    def spy(*a, **k):
        uri = real(*a, **k)
        seen.append(uri)
        return uri
    monkeypatch.setattr(cn, "start_signin_listener", spy)
    _, data = cn.connect_reply("outlook")
    assert seen[-1].startswith("http://localhost:") and seen[-1].endswith("/clover-signin")
    assert "redirect_uri=http%3A%2F%2Flocalhost%3A" in data["url"]
    cn.connect_reply("gmail")
    assert seen[-1].startswith("http://127.0.0.1:")


def test_outlook_and_calendar_scopes_include_the_profile_and_refresh():
    for cid in ("outlook", "microsoft-calendar"):
        scopes = cn._BY_ID[cid].scopes
        assert "User.Read" in scopes and "offline_access" in scopes
    assert "Mail.Send" in cn._BY_ID["outlook"].scopes and "Calendars.ReadWrite" in cn._BY_ID["microsoft-calendar"].scopes
    assert cn._BY_ID["outlook"].provider == cn._BY_ID["microsoft-calendar"].provider == "microsoft"

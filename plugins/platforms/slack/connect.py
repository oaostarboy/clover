"""One-tap Slack connect flow (``clover gateway connect slack``).

Steps yielded (the app renders them; answers come back via ``generator.send``):
  open_url -> ask(bot token) -> ask(app token) -> waiting(DM the bot) -> done

Slack facts, from Slack's docs:
* Create-app-from-manifest deep link:
  https://docs.slack.dev/app-manifests/configuring-apps-with-app-manifests
  ``https://api.slack.com/apps?new_app=1&manifest_json=<urlencoded JSON>``
  (the same link pattern Slack uses on docs.slack.dev and that OpenObserve's
  web/src/utils/slackManifest.ts builds, Apache-2.0).
* Socket Mode needs an app-level token (xapp, ``connections:write``). No API
  can mint one (the app manifest APIs only create apps), so one copy step stays.
  https://docs.slack.dev/apis/events-api/using-socket-mode
* Validation: ``auth.test`` for xoxb, ``apps.connections.open`` for xapp.
  https://docs.slack.dev/reference/methods/auth.test
  https://docs.slack.dev/reference/methods/apps.connections.open
* Owner ID: the DM channel a person opens with the bot carries their user ID in
  ``conversations.list`` (types=im; needs ``im:read``, already in the manifest)
  https://docs.slack.dev/reference/methods/conversations.list
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Iterator, Optional

API_BASE = "https://slack.com/api"
APPS_URL = "https://api.slack.com/apps"
# Browsers/Slack accept long query strings; stay well under common 64k limits.
MAX_URL_LEN = 60000

_ERRORS = {
    "invalid_auth": "Slack did not accept that token. Copy it again from the page and make sure nothing is cut off.",
    "not_authed": "Slack did not accept that token. Copy it again from the page.",
    "token_revoked": "That token was revoked. Install the app again and copy the new token.",
    "account_inactive": "That token belongs to a deactivated account.",
    "missing_scope": "That app-level token needs the 'connections:write' permission. Make a new one and tick that box.",
    "not_allowed_token_type": "That is the wrong kind of token.",
}


def build_manifest_url(manifest: dict) -> str:
    """Slack's documented create-from-manifest link for ``manifest``."""
    payload = json.dumps(manifest, separators=(",", ":"), ensure_ascii=False)
    url = f"{APPS_URL}?new_app=1&manifest_json={urllib.parse.quote(payload, safe='')}"
    if len(url) > MAX_URL_LEN:
        raise ValueError("Slack manifest is too long for a link")
    return url


def _call(method: str, token: str, base: str = API_BASE, params: Optional[dict] = None) -> dict:
    data = urllib.parse.urlencode(params or {}).encode()
    req = urllib.request.Request(
        f"{base}/{method}",
        data=data,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode())
    except Exception as e:  # network / bad JSON
        return {"ok": False, "error": f"network:{e}"}


def _plain(resp: dict) -> str:
    err = str(resp.get("error", "unknown"))
    if err.startswith("network:"):
        return "Could not reach Slack. Check your internet and try again."
    return _ERRORS.get(err, f"Slack said: {err}.")


def validate_bot_token(token: str, base: str = API_BASE) -> tuple[Optional[dict], str]:
    if not token.startswith("xoxb-"):
        return None, "That is not the Bot token. It starts with 'xoxb-' (under Install App > Bot User OAuth Token)."
    r = _call("auth.test", token, base)
    return (r, "") if r.get("ok") else (None, _plain(r))


def validate_app_token(token: str, base: str = API_BASE) -> tuple[bool, str]:
    if not token.startswith("xapp-"):
        return False, "That is not the App-level token. It starts with 'xapp-' (under Basic Information > App-Level Tokens)."
    r = _call("apps.connections.open", token, base)
    return (True, "") if r.get("ok") else (False, _plain(r))


def find_dm_owner(bot_token: str, bot_user_id: str, base: str = API_BASE) -> Optional[str]:
    """User ID of the first person who has opened a DM with the bot."""
    r = _call("conversations.list", bot_token, base, {"types": "im", "limit": "200", "exclude_archived": "true"})
    for ch in r.get("channels", []) if r.get("ok") else []:
        uid = ch.get("user")
        if uid and uid != bot_user_id and uid != "USLACKBOT":
            return uid
    return None


def _answer(v: Any) -> str:
    if isinstance(v, dict):
        v = v.get("value")
    return (v or "").strip() if isinstance(v, str) else ""


def connect_flow(ctx: Any = None) -> Iterator[dict]:
    """Generator for ``clover gateway connect slack``. ctx optional attrs:
    ``api_base``, ``save_env(key, value)``, ``sleep(sec)``, ``dm_wait_seconds``,
    ``manifest`` (dict override)."""
    base = getattr(ctx, "api_base", None) or API_BASE
    sleep: Callable[[float], None] = getattr(ctx, "sleep", None) or time.sleep
    wait_s = getattr(ctx, "dm_wait_seconds", 180)
    save = getattr(ctx, "save_env", None)
    if save is None:
        from clover_cli.config import save_env_value as save

    manifest = getattr(ctx, "manifest", None)
    if manifest is None:
        from clover_cli.slack_cli import _build_full_manifest

        manifest = _build_full_manifest("Clover", "Your Clover agent on Slack")
    try:
        url = build_manifest_url(manifest)
    except ValueError as e:
        yield {"step": "error", "text": str(e)}
        return

    yield {
        "step": "open_url",
        "url": url,
        "hint": "In Slack: pick your workspace, press Next, then Create. Then open 'Install App' "
        "and press 'Install to Workspace' and Allow.",
    }

    # Bot token (xoxb)
    bot, info = "", None
    for _ in range(3):
        bot = _answer((yield {
            "step": "ask", "field": "bot_token", "secret": True,
            "label": "Bot token: on the left menu open 'Install App', copy 'Bot User OAuth Token' (xoxb-...).",
        }))
        info, err = validate_bot_token(bot, base)
        if info:
            break
        yield {"step": "error", "text": err, "retry": True}
    if not info:
        yield {"step": "error", "text": "Could not confirm the Bot token. Run connect again to retry."}
        return

    # App-level token (xapp)
    app, ok = "", False
    for _ in range(3):
        app = _answer((yield {
            "step": "ask", "field": "app_token", "secret": True,
            "label": "App token: open 'Basic Information', scroll to 'App-Level Tokens', press 'Generate Token', "
            "name it anything, add 'connections:write', press Generate, copy it (xapp-...).",
        }))
        ok, err = validate_app_token(app, base)
        if ok:
            break
        yield {"step": "error", "text": err, "retry": True}
    if not ok:
        yield {"step": "error", "text": "Could not confirm the App token. Run connect again to retry."}
        return

    save("SLACK_BOT_TOKEN", bot)
    save("SLACK_APP_TOKEN", app)

    # Owner ID: first person to DM the bot.
    bot_uid = info.get("user_id", "")
    team = info.get("team") or info.get("url") or "Slack"
    yield {"step": "waiting", "text": "Open Slack and send Clover a direct message (any text). Waiting..."}
    owner, waited = None, 0
    while waited <= wait_s:
        owner = find_dm_owner(bot, bot_uid, base)
        if owner:
            break
        sleep(3)
        waited += 3
    if not owner:
        owner = _answer((yield {
            "step": "ask", "field": "owner_id", "secret": False,
            "label": "No message seen. Paste your Slack member ID (profile > ... > Copy member ID).",
        }))
        if not (owner[:1] in ("U", "W") and owner.isalnum()):
            yield {"step": "error", "text": "That is not a Slack member ID (it looks like U01ABC2DE3F). "
                   "Tokens are saved; run connect again to set the owner."}
            return
    save("SLACK_ALLOWED_USERS", owner)
    yield {"step": "done", "account": f"{team} ({owner})"}

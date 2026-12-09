"""One-tap Telegram connect flow (``clover gateway connect telegram``).

What Telegram allows today (checked against the official docs):

* Bot links: ``https://t.me/<bot>?start=<param>`` and the ``tg://resolve``
  form (https://core.telegram.org/api/links, https://core.telegram.org/bots/features).
  The ``start`` payload reaches the bot as ``/start <param>``.
* Bot creation in @BotFather is still a chat (/newbot, name, username). No
  documented link pre-fills it, so we open the chat and suggest the name.
* "Managed bots" (Bot API 9.6, https://core.telegram.org/bots/api-changelog)
  let a *manager bot* create bots for users via
  ``https://t.me/newbot/<manager>/<username>?name=<name>``. That needs a
  manager bot whose token Clover would have to host, so it is not used here.
  When a manager bot is supplied in ``ctx['manager_bot']`` the flow emits
  that link instead, and the user only taps Create.

Pattern borrowed (idea, not code): the one-time ``/start <code>`` deep-link
handshake that Telegram documents for linking an account to a chat
(https://core.telegram.org/bots/features#deep-linking), also used by
python-telegram-bot's deep-linking example (LGPLv3; only the documented
pattern is reused, no code copied).

Yielded steps (JSON lines in ``clover gateway connect``):
``open_url``, ``qr``, ``ask``, ``waiting``, ``done``, ``error``.
An ``ask`` step receives the answer through ``generator.send(value)``;
``value`` is either the string or ``{"field":..., "value":...}``.
"""

from __future__ import annotations

import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterator, Optional

API_BASE = "https://api.telegram.org"
_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{30,}$")
START_TIMEOUT_S = 300


def botfather_link() -> str:
    return "https://t.me/BotFather"


def start_link(bot_username: str, code: str) -> str:
    return f"https://t.me/{bot_username}?start={code}"


def managed_bot_link(manager: str, suggested_username: str, name: str) -> str:
    return (
        f"https://t.me/newbot/{manager}/{suggested_username}"
        f"?name={urllib.parse.quote_plus(name)}"
    )


def suggested_bot_name(owner: str = "") -> str:
    owner = (owner or "").strip()
    return f"{owner} Clover" if owner else "My Clover"


def _call(base: str, token: str, method: str, params: Optional[dict] = None,
          timeout: float = 15) -> Dict[str, Any]:
    url = f"{base}/bot{token}/{method}"
    data = urllib.parse.urlencode(params or {}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode())
        except Exception:
            return {"ok": False, "description": f"HTTP {exc.code}"}
    except Exception as exc:  # network down, DNS, timeout
        return {"ok": False, "description": f"network: {exc}", "network": True}


def validate_token(token: str, base: str = API_BASE) -> Dict[str, Any]:
    """Return {'ok': True, 'username':..} or {'ok': False, 'error': plain text}."""
    token = (token or "").strip()
    if not _TOKEN_RE.match(token):
        return {"ok": False, "error": "That doesn't look like a bot token. It looks like 123456789:ABC... and BotFather sends it right after you create the bot."}
    res = _call(base, token, "getMe")
    if res.get("network"):
        return {"ok": False, "error": "Couldn't reach Telegram. Check your internet and try again."}
    if not res.get("ok"):
        return {"ok": False, "error": "Telegram rejected this token. Copy it again from BotFather (or ask it for /token)."}
    me = res.get("result") or {}
    return {"ok": True, "username": me.get("username", ""), "name": me.get("first_name", "")}


def _answer(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("value", "")
    return str(value or "").strip()


def _extract_start(update: dict, code: str):
    """Return (user_id, chat_id) if update is a private /start <code> match."""
    msg = update.get("message") or {}
    chat = msg.get("chat") or {}
    user = msg.get("from") or {}
    if chat.get("type") != "private" or user.get("is_bot"):
        return None
    parts = (msg.get("text") or "").split()
    if len(parts) == 2 and parts[0].split("@")[0] == "/start" and secrets.compare_digest(parts[1], code):
        return user.get("id"), chat.get("id")
    return None


def wait_for_start(token: str, code: str, base: str = API_BASE,
                   timeout_s: float = START_TIMEOUT_S, poll_s: int = 2,
                   clock=time.monotonic) -> Optional[tuple]:
    """Long-poll getUpdates until /start <code> arrives. Returns (user_id, chat_id) or None.

    Offset handling: every update seen is acknowledged (offset=last+1) so the
    gateway does not replay the setup chatter when it starts afterwards.
    The gateway must not be polling this token at the same time (Telegram
    allows one getUpdates consumer); a fresh bot has none.
    """
    _call(base, token, "deleteWebhook")
    deadline = clock() + timeout_s
    offset = 0
    while clock() < deadline:
        res = _call(base, token, "getUpdates",
                    {"offset": offset, "timeout": poll_s, "allowed_updates": json.dumps(["message"])},
                    timeout=poll_s + 10)
        if not res.get("ok"):
            time.sleep(min(poll_s, 2))
            continue
        for upd in res.get("result", []):
            offset = max(offset, upd.get("update_id", 0) + 1)
            hit = _extract_start(upd, code)
            if hit and hit[0]:
                # acknowledge so the gateway won't see this update
                _call(base, token, "getUpdates", {"offset": offset, "timeout": 0})
                return hit
    return None


def connect_flow(ctx: Any = None) -> Iterator[Dict[str, Any]]:
    """Generator driven by ``clover gateway connect telegram``."""
    if not isinstance(ctx, dict):  # ConnectContext from the dispatcher: options live in ctx.extra
        ctx = dict(getattr(ctx, "extra", None) or {})
    base = ctx.get("api_base") or API_BASE
    timeout_s = ctx.get("start_timeout_s", START_TIMEOUT_S)
    poll_s = ctx.get("poll_s", 2)
    name = suggested_bot_name(ctx.get("owner_name", ""))

    manager = ctx.get("manager_bot")
    if manager:
        link = managed_bot_link(manager, "MyCloverBot", name)
        hint = "Tap Create in Telegram. Your bot's name is filled in."
    else:
        link = botfather_link()
        hint = (f"In BotFather send /newbot. Name it “{name}”, pick a username ending in 'bot', "
                "then copy the token it sends.")
    yield {"step": "open_url", "url": link, "hint": hint}
    yield {"step": "qr", "data": link, "hint": "Or scan this with your phone's camera."}

    token = ""
    for _ in range(5):
        ans = yield {"step": "ask", "field": "token", "label": "Paste the bot token from BotFather", "secret": True}
        token = _answer(ans)
        check = validate_token(token, base)
        if check["ok"]:
            break
        # The contract ends the flow at the first `error`, so a bad token is a
        # `waiting` note and the field is asked again.
        yield {"step": "waiting", "text": check["error"]}
    else:
        yield {"step": "error", "text": "Too many tries. Run the Telegram connect again when you have the token."}
        return

    username = check["username"]
    code = secrets.token_urlsafe(9)  # start= allows A-Za-z0-9_-
    link = start_link(username, code)
    yield {"step": "open_url", "url": link, "hint": f"Tap Start in @{username} so Clover knows it's you."}
    yield {"step": "qr", "data": link, "hint": "Or scan this with your phone."}
    yield {"step": "waiting", "text": f"Waiting for you to tap Start in @{username}…"}

    hit = wait_for_start(token, code, base, timeout_s, poll_s)
    if not hit:
        yield {"step": "error", "text": f"Didn't see you tap Start in @{username}. Try again."}
        return
    user_id, chat_id = hit

    from clover_cli.config import save_env_value  # same place _setup_telegram writes
    save_env_value("TELEGRAM_BOT_TOKEN", token)
    save_env_value("TELEGRAM_ALLOWED_USERS", str(user_id))
    save_env_value("TELEGRAM_HOME_CHANNEL", str(user_id))
    _call(base, token, "sendMessage", {"chat_id": chat_id, "text": "Connected to Clover ✅"})
    yield {"step": "done", "account": f"@{username}"}

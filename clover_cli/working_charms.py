"""Which charms work on this computer now, for the question ``clover update`` asks in a terminal.

The desktop app and the iPhone ask the same before /update (update-ask.ts); this reads the same
state from the app's host, over the event stream its own windows use.
"""

from __future__ import annotations

import json
import logging
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

_BUSY = ("working", "needsInput")


def _helper_runs(entry: dict) -> bool:
    data = entry.get("data") or {}
    helpers = (data.get("helper") or {}).get("helpers") or []
    return (data.get("helperJob") or {}).get("state") == "running" or any(h.get("state") == "running" for h in helpers)


def names_from(events: Iterable[dict]) -> list[str]:
    """The names of the charms at work: in a chat, in the background, in a group, or with a helper still running."""
    bots: dict[str, dict] = {}
    running: dict[str, dict[Any, dict]] = {}
    for e in events:
        if e.get("type") == "bot":
            bots[e["bot"]["id"]] = e["bot"]
        elif e.get("type") == "entry":
            entry = e["entry"]
            running.setdefault(entry.get("botId") or "", {})[entry.get("id", entry.get("seq"))] = entry
    names: list[str] = []

    def add(bot_id: str) -> None:
        # A group reply thread is its charm at work.
        own = bots.get(bot_id.split(".", 1)[-1]) if bot_id.startswith("thread-room-") else None
        name = (own or bots.get(bot_id) or {}).get("name")
        if name and name not in names:
            names.append(name)

    for bot in bots.values():
        if bot.get("deleted"):
            continue
        cards = [c for c in running.get(bot["id"], {}).values() if _helper_runs(c)]
        if bot.get("kind") == "group":
            for card in cards:
                add((card.get("data") or {}).get("author") or "")
        elif bot.get("status") in _BUSY or (bot.get("outside") or {}).get("status") in _BUSY or cards:
            add(bot["id"])
    return names


def _host_events(timeout: float = 10.0) -> list[dict]:
    from clover_cli.desktop_swap import HOST_PORT

    token = (Path.home() / ".clover-desktop" / "token").read_text(encoding="utf-8").strip()
    request = urllib.request.Request(
        f"http://127.0.0.1:{HOST_PORT}/events?since=0", headers={"Authorization": f"Bearer {token}"}
    )
    events: list[dict] = []
    left = None
    end = time.monotonic() + timeout
    with urllib.request.urlopen(request, timeout=timeout) as stream:
        for line in stream:
            if line.startswith(b"data:"):
                event = json.loads(line[5:])
                if left is None:
                    left = int(event.get("catchUp") or 0)
                else:
                    events.append(event)
                    left -= 1
                if left <= 0:
                    break
            if time.monotonic() >= end:
                break
    return events


def working_charms() -> list[str]:
    """Empty when the app does not run here: then none of its charms works either."""
    try:
        return names_from(_host_events())
    except Exception as exc:
        logger.debug("Could not read which charms are working: %s", exc)
        return []


def confirm_update() -> bool:
    """Say who is working and ask. True when the update may go on."""
    names = working_charms()
    if not names:
        return True
    who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    print(f"{who} {'is' if len(names) == 1 else 'are'} working. Updating now cuts off "
          f"{'that reply' if len(names) == 1 else 'their replies'}.", flush=True)
    if not (sys.stdin and sys.stdin.isatty() and sys.stdout.isatty()):
        return True  # nobody there to answer, as for the updater's other questions
    try:
        answer = input("Update now? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""
        print()
    if answer in ("y", "yes"):
        return True
    print("Not updated. Nothing changed.")
    return False

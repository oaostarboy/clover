"""Drop Clover's silent replies ([SILENT], NO_REPLY) on the ACP/app path.

Uses the same detection as the Telegram gateway (``gateway.response_filters``)
so the app never shows a bare silent token.  A reply that is only a token is
dropped; a token on its own trailing line is stripped; prose that merely
mentions a token is kept.
"""

from __future__ import annotations

import threading
from typing import Callable

from gateway.response_filters import (
    LIVE_GATEWAY_SILENT_MARKERS,
    is_intentional_silence_response,
    is_partial_silence_marker,
)


def _is_token_line(line: str) -> bool:
    return is_intentional_silence_response(line) and bool(line.strip())


def filter_final_text(text: str) -> str:
    """Return ``text`` with silent tokens removed ("" when nothing is left)."""
    if not isinstance(text, str) or not text.strip():
        return text
    if is_intentional_silence_response(text):
        return ""
    body = text.rstrip()
    head, sep, last = body.rpartition("\n")
    if sep and _is_token_line(last):
        return head.rstrip()
    return text


class SilentStreamFilter:
    """Forward streamed chunks, holding back only a possible silent token.

    Holds a leading buffer while it could still become a token, and a trailing
    line (plus trailing whitespace) while it could still become a token.
    ``flush()`` at end of turn releases anything that is not a token.
    """

    def __init__(self, emit: Callable[[str], None]):
        self._emit = emit
        self._held = ""
        self._sent_any = False
        self._lock = threading.Lock()

    @property
    def sent_any(self) -> bool:
        return self._sent_any

    def _send(self, text: str) -> None:
        if text:
            self._sent_any = True
            self._emit(text)

    def feed(self, chunk: str) -> None:
        if not chunk:
            return
        with self._lock:
            body = self._held + chunk
            self._held = ""
            if not self._sent_any and (not body.strip() or is_partial_silence_marker(body)):
                self._held = body
                return
            rest = body.rstrip()
            cut = len(rest)
            head, sep, last = rest.rpartition("\n")
            if sep and is_partial_silence_marker(last):
                cut = len(head.rstrip())
            self._held = body[cut:]
            self._send(body[:cut])

    def flush(self) -> None:
        with self._lock:
            held, self._held = self._held, ""
            if not held:
                return
            if not self._sent_any:
                self._send(filter_final_text(held))
            elif _is_token_line(held.strip()):
                return
            else:
                self._send(held)

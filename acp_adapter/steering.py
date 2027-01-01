"""Messages that join a running turn (``_session/steering``), and which of them no model step read.

The engine puts a steered message into the next tool result. A turn whose last step is already under way never
reads it, so the prompt's answer names those messages (``_meta.clover.unreadSteers``) and the client sends them as
the next turn. Nothing is dropped and nothing is answered twice.
"""

from __future__ import annotations

from typing import Any

STEER_METHOD = "session/steering"  # received as "_session/steering"
_LATER = {"outcome": "promptRequired"}


def _text_of(prompt: Any) -> str:
    """The words of a text-only prompt; empty when it holds anything else."""
    if not isinstance(prompt, list) or not prompt:
        return ""
    if not all(isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) for b in prompt):
        return ""
    return "\n".join(block["text"] for block in prompt).strip()


def _id_of(params: dict[str, Any]) -> str | None:
    clover = (params.get("_meta") or {}).get("clover")
    steer_id = clover.get("steerId") if isinstance(clover, dict) else None
    return steer_id if isinstance(steer_id, str) and steer_id else None


def steer_turn(state: Any, params: dict[str, Any]) -> dict[str, Any]:
    """Hand the message to *state*'s running turn. It never stops or redirects that turn."""
    text = _text_of(params.get("prompt"))
    # A command is run, not read: it needs a turn of its own.
    if state is None or not text or text.startswith("/"):
        return dict(_LATER)
    with state.runtime_lock:
        stopped = state.cancel_event is not None and state.cancel_event.is_set()
        if not state.is_running or stopped or state.busy_mode == "queue":
            return dict(_LATER)
        # The Codex runtime has no tool results of ours to add to: it takes the message itself.
        native = getattr(state.agent, "api_mode", None) == "codex_app_server"
        take = getattr(state.agent, "redirect" if native else "steer", None)
        if not callable(take) or not take(text):
            return dict(_LATER)
        if not native:
            state.steers.append((_id_of(params), text))
    return {"outcome": "injected"}


def take_unread(state: Any, result: dict[str, Any]) -> list[str]:
    """Ids of the messages this turn took and no step read. Hold ``runtime_lock``, as the turn goes idle."""
    steers, state.steers = state.steers, []
    drain = getattr(state.agent, "_drain_pending_steer", None)
    # What the turn handed back at its end, then what came in while it wound down.
    late = drain() if steers and callable(drain) else None
    left = "\n".join(part for part in (result.get("pending_steer"), late) if isinstance(part, str) and part)
    unread: list[str] = []
    # The engine joins waiting messages by line, oldest first, and reads all of them at once: the unread are the last.
    for steer_id, text in reversed(steers):
        if left != text and not left.endswith("\n" + text):
            break
        left = left[: -len(text)].removesuffix("\n")
        if steer_id:
            unread.insert(0, steer_id)
    return unread

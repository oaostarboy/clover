"""Background helper completions for ACP clients (``_clover/completion_ready``).

ACP has no agent-started prompt, so a background helper that finishes after
the turn ended cannot start a turn by itself the way the gateway does.  This
module bridges the shared completion path to ACP in two steps:

1. A watcher drains the shared ``process_registry`` completion queue for the
   ACP sessions this process owns (positive-ownership filter, same as the
   CLI), claims each durable delegation row, formats it with the same
   ``format_process_notification`` text the CLI/gateway inject, and tells the
   client ``_clover/completion_ready`` with a one-shot completion id.
2. The client answers with a normal ``session/prompt`` carrying
   ``_meta.clover.completion.id`` when the session is idle.  The server swaps
   the prompt for the stored completion text and runs ONE normal turn, so the
   result enters as the next user turn between turns (never mid-loop): role
   alternation and the cached prompt prefix stay intact.

Only clients that opt in (``clientCapabilities._meta.clover.helperJobs``)
get any of this; others keep today's behaviour exactly.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

COMPLETION_READY_METHOD = "clover/completion_ready"  # sent as "_clover/completion_ready"
_CONSUMER = "acp"


@dataclass
class PendingCompletion:
    id: str
    session_id: str
    text: str
    events: List[Dict[str, Any]] = field(default_factory=list)
    claims: List[str] = field(default_factory=list)


def _clover_capability(client_capabilities: Any, name: str) -> Any:
    """The value of ``_meta.clover.<name>`` in the client's capabilities."""
    meta = getattr(client_capabilities, "field_meta", None)
    if meta is None and isinstance(client_capabilities, dict):
        meta = client_capabilities.get("_meta")
    if not isinstance(meta, dict):
        return None
    clover = meta.get("clover")
    return clover.get(name) if isinstance(clover, dict) else None


def wants_helper_jobs(client_capabilities: Any) -> bool:
    """Whether the ACP client opted in via ``_meta.clover.helperJobs``."""
    return bool(_clover_capability(client_capabilities, "helperJobs"))


def knows_command_cards(client_capabilities: Any) -> bool:
    """Whether the client shows ``command_card`` updates (``commandCards: 1``).

    Hosts that only announce ``helperJobs`` drop that update without a word.
    """
    return _clover_capability(client_capabilities, "commandCards") == 1


def completion_id_from_kwargs(kwargs: Dict[str, Any]) -> Optional[str]:
    """The completion id a ``session/prompt`` carries in ``_meta.clover``."""
    clover = kwargs.get("clover")
    if not isinstance(clover, dict):
        return None
    completion = clover.get("completion")
    if not isinstance(completion, dict):
        return None
    cid = completion.get("id")
    return str(cid) if cid else None


class CompletionBroker:
    """Owns pending completions for this ACP process."""

    def __init__(self, owned_sessions: Callable[[], set], is_idle: Callable[[str], bool]):
        self._owned_sessions = owned_sessions
        self._is_idle = is_idle
        self._lock = threading.Lock()
        self._pending: Dict[str, PendingCompletion] = {}

    # -- collect -----------------------------------------------------------

    def collect(self) -> List[PendingCompletion]:
        """Drain owned delegation completions into one pending entry per session."""
        from tools.process_registry import process_registry
        from tools.async_delegation import claim_event_delivery

        sessions = self._owned_sessions()
        if not sessions:
            return []

        def owns(evt: Dict[str, Any]) -> bool:
            key = str(evt.get("session_key") or "")
            return bool(key) and key in sessions and self._is_idle(key)

        drained = process_registry.drain_notifications(owns_event=owns, skip_poll_observed=False)
        by_session: Dict[str, PendingCompletion] = {}
        for evt, text in drained:
            key = str(evt.get("session_key") or "")
            if evt.get("type") != "async_delegation" or key not in sessions:
                # Ownerless ordinary events are not ours to deliver: put back.
                process_registry.completion_queue.put(evt)
                continue
            claim = claim_event_delivery(evt, _CONSUMER)
            if claim is None:
                continue  # another consumer already owns this row
            pending = by_session.get(key)
            if pending is None:
                pending = PendingCompletion(id=f"cmp-{uuid.uuid4().hex[:12]}", session_id=key, text="")
                by_session[key] = pending
            pending.text = f"{pending.text}\n\n{text}" if pending.text else text
            pending.events.append(evt)
            pending.claims.append(claim)
        with self._lock:
            for pending in by_session.values():
                self._pending[pending.id] = pending
        return list(by_session.values())

    # -- consume -----------------------------------------------------------

    def take(self, completion_id: str, session_id: str) -> Optional[PendingCompletion]:
        with self._lock:
            pending = self._pending.get(completion_id)
            if pending is None or pending.session_id != session_id:
                return None
            return self._pending.pop(completion_id)

    @staticmethod
    def settle(pending: PendingCompletion, delivered: bool) -> None:
        from tools.async_delegation import complete_event_delivery, release_event_delivery

        for evt, claim in zip(pending.events, pending.claims):
            try:
                if delivered:
                    complete_event_delivery(evt, claim)
                else:
                    release_event_delivery(evt, claim)
            except Exception:
                logger.debug("could not settle ACP completion claim", exc_info=True)

    def release_all(self) -> None:
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for p in pending:
            self.settle(p, delivered=False)


def notice_params(pending: PendingCompletion) -> Dict[str, Any]:
    ids = [str(e.get("delegation_id")) for e in pending.events if e.get("delegation_id")]
    count = 0
    for e in pending.events:
        goals = e.get("goals") or []
        count += len(goals) if e.get("is_batch") and goals else 1
    return {
        "sessionId": pending.session_id,
        "completionId": pending.id,
        "count": count,
        "delegationIds": ids,
        "title": f"{count} helper{'s' if count != 1 else ''} done",
    }


async def run_watcher(broker: CompletionBroker, send: Callable[[Dict[str, Any]], Any], interval: float = 1.0) -> None:
    """Poll for owned completions and notify the client (until cancelled)."""
    loop = asyncio.get_running_loop()
    try:
        while True:
            try:
                ready = await loop.run_in_executor(None, broker.collect)
                for pending in ready:
                    await send(notice_params(pending))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("ACP completion watcher tick failed", exc_info=True)
            await asyncio.sleep(interval)
    finally:
        broker.release_all()

"""Stop one running background helper for an ACP client (``_clover/stop_helper``)."""

from __future__ import annotations

import json
from typing import Any

STOP_HELPER_METHOD = "clover/stop_helper"  # received as "_clover/stop_helper"


def stop_helper(subagent_id: str, parent_agent: Any) -> bool:
    """Ask one of *parent_agent*'s live helpers to stop. False when it is not its own, unknown or finished."""
    from tools import delegate_tool

    with delegate_tool._active_subagents_lock:
        record = delegate_tool._active_subagents.get(subagent_id)
    # A record with an outcome has ended and only awaits unregistering.
    if record is None or record.get("outcome") or not delegate_tool._owns_subagent_record(record, parent_agent):
        return False
    # The same path as delegate_task(action='stop'): follow-through is revoked, then the helper interrupted.
    reply = json.loads(delegate_tool._handle_control_action("stop", subagent_id, None, parent_agent))
    return reply.get("status") == "interrupt_requested"

"""No-tools mode: an ACP agent the host launched only to turn text into text.

The host sets ``CLOVER_ACP_NO_TOOLS=1`` for background jobs (memory upkeep,
chat naming, call titles) whose input may hold text other people wrote, and
for Windwaker, whose input holds pictures of the user's screen. Neither is
saved or logged, and a failure is an error with a category
(``data.errorKind``), never reply text.
"""

import json
import os

NO_TOOLS_ENV = "CLOVER_ACP_NO_TOOLS"

# agent.error_classifier.FailoverReason -> the category the host reads.
_ERROR_KINDS = {
    "auth": "authentication_failed",
    "auth_permanent": "authentication_failed",
    "billing": "billing_error",
    "rate_limit": "rate_limit",
    "upstream_rate_limit": "rate_limit",
    "overloaded": "overloaded",
    "server_error": "server_error",
    "model_not_found": "model_not_found",
}


class OwnToolsError(RuntimeError):
    """The model runs through an agent that brings tools of its own."""


def no_tools_mode() -> bool:
    return os.environ.get(NO_TOOLS_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def refusal(name: str) -> str:
    return json.dumps({"error": f"Tool '{name}' was refused: this session has no tools."})


def error_data(reason: str | None) -> dict:
    """The ``data`` of a failed turn's error answer."""
    return {"errorKind": _ERROR_KINDS.get(reason or "", "failed")}

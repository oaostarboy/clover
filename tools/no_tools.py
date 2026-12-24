"""No-tools mode: an ACP agent the host launched only to turn text into text.

The host sets ``CLOVER_ACP_NO_TOOLS=1`` for background jobs (memory upkeep,
chat naming, call titles) whose input may hold text other people wrote.
"""

import json
import os

NO_TOOLS_ENV = "CLOVER_ACP_NO_TOOLS"


def no_tools_mode() -> bool:
    return os.environ.get(NO_TOOLS_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def refusal(name: str) -> str:
    return json.dumps({"error": f"Tool '{name}' was refused: this session has no tools."})

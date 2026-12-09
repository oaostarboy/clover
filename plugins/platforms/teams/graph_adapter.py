"""Teams adapter that talks to Microsoft Graph as the signed-in user.

Used when ``TEAMS_AUTH_MODE=graph`` (set by ``clover gateway connect teams``).
Polls the user's chats (per-chat list, not the metered getAllMessages API) and
sends replies as the user.  See graph.py for the doc links.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Optional

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, MessageEvent, MessageType, SendResult

try:
    from .graph import GraphClient, TeamsGraphError
except ImportError:  # loaded outside the package
    from graph import GraphClient, TeamsGraphError  # type: ignore

logger = logging.getLogger(__name__)


class TeamsGraphAdapter(BasePlatformAdapter):
    MAX_MESSAGE_LENGTH = 28000

    def __init__(self, config: PlatformConfig, client: Optional[GraphClient] = None,
                 poll_seconds: float = 5.0):
        super().__init__(config, Platform("teams"))
        if client is None:
            from clover_constants import get_clover_home
            extra = config.extra or {}
            client = GraphClient(get_clover_home(), extra.get("login_base") or
                                 __import__("plugins.platforms.teams.graph", fromlist=["x"]).LOGIN_BASE,
                                 extra.get("graph_base") or
                                 __import__("plugins.platforms.teams.graph", fromlist=["x"]).GRAPH_BASE)
        self._client = client
        self._poll_seconds = poll_seconds
        self._task: Optional[asyncio.Task] = None
        self._marks: Dict[str, str] = {}
        self._me_id = ""

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        try:
            me = await asyncio.to_thread(self._client.me)
        except TeamsGraphError as e:
            logger.error("[teams-graph] %s", e)
            return False
        self._me_id = me.get("id", "")
        await self.poll_once()  # record watermarks; old messages are not replayed
        self._task = asyncio.create_task(self._loop())
        self._mark_connected()
        return True

    async def disconnect(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None
        self._mark_disconnected()

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self._poll_seconds)
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # keep polling through blips
                logger.warning("[teams-graph] poll failed: %s", e)

    async def poll_once(self) -> int:
        msgs = await asyncio.to_thread(self._client.new_messages, self._me_id, self._marks)
        for m in msgs:
            source = self.build_source(
                chat_id=m["chat_id"], chat_type="dm" if m["chat_type"] == "oneOnOne" else "group",
                user_id=m["user_id"], user_name=m["user_name"])
            await self.handle_message(MessageEvent(
                text=m["text"], source=source, message_type=MessageType.TEXT,
                message_id=m["id"]))
        return len(msgs)

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        try:
            mid = await asyncio.to_thread(self._client.send, chat_id, content)
        except TeamsGraphError as e:
            return SendResult(success=False, error=str(e))
        return SendResult(success=True, message_id=mid)

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return {"name": chat_id, "type": "dm"}

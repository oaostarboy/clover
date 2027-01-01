"""Unanswered approvals: a real wait, and never reported as the user's "no"."""

import asyncio
import json
import threading
from unittest.mock import patch

import pytest
from acp.schema import AllowedOutcome, DeniedOutcome, RequestPermissionResponse

from acp_adapter import edit_approval as ea
from acp_adapter.permissions import make_approval_callback


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


def _client(outcome=None, delay=0.0):
    async def request_permission(**_):
        await asyncio.sleep(delay)
        return RequestPermissionResponse(outcome=outcome)

    return request_permission


ALLOW = AllowedOutcome(option_id="allow_once", outcome="selected")


def _edit(tmp_path, requester):
    token = ea.set_edit_approval_requester(requester)
    try:
        return ea.maybe_require_edit_approval("write_file", {"path": str(tmp_path / "a.txt"), "content": "hi"})
    finally:
        ea.reset_edit_approval_requester(token)


def test_an_unanswered_edit_is_a_timeout_not_a_refusal(loop, tmp_path):
    with patch("tools.approval._get_approval_timeout", return_value=0.05):
        error = json.loads(_edit(tmp_path, ea.make_acp_edit_approval_requester(_client(ALLOW, 5), loop, "s")))["error"]
    assert "timed out" in error and "denied" not in error


def test_a_refused_edit_still_says_denied(loop, tmp_path):
    requester = ea.make_acp_edit_approval_requester(_client(DeniedOutcome(outcome="cancelled")), loop, "s")
    assert "denied" in json.loads(_edit(tmp_path, requester))["error"]


def test_a_late_yes_inside_the_configured_wait_counts(loop, tmp_path):
    with patch("tools.approval._get_approval_timeout", return_value=10):
        assert _edit(tmp_path, ea.make_acp_edit_approval_requester(_client(ALLOW, 0.3), loop, "s")) is None


def test_commands_use_the_configured_wait_too(loop):
    with patch("tools.approval._get_approval_timeout", return_value=0.05):
        assert make_approval_callback(_client(ALLOW, 5), loop, "s")("rm x", "delete") == "timeout"
    with patch("tools.approval._get_approval_timeout", return_value=10):
        assert make_approval_callback(_client(ALLOW, 0.3), loop, "s")("rm x", "delete") == "once"

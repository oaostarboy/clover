"""No-tools mode answers only with the pictures it was sent, unchanged, or fails (Windwaker clicks on the answer)."""

import copy
import logging
from unittest.mock import MagicMock, patch

import pytest

from tests.run_agent.test_69078_image_corrupt_recovery import _FakeApiError, _make_agent, _mock_response
from tools.no_tools import error_data

PICTURE = "data:image/png;base64,iVBORw0KGgo="
PROMPT = [{"type": "image_url", "image_url": {"url": PICTURE}}, {"type": "text", "text": "PRIVATEWORDS"}]
REJECTIONS = [
    (400, "Only 'text' content type is supported.", "no_images"),
    (400, "Invalid PNG image.", "image_corrupt"),
    (400, "messages.0.content.0.image.source.base64: image exceeds 5 MB maximum", "image_too_large"),
]


def _run(error, *, vision=lambda: True, prompt=PROMPT):
    """The turn's result and the messages of each request; the provider rejects the first with *error*."""
    calls = []

    def provider(api_kwargs):
        calls.append(copy.deepcopy(api_kwargs.get("messages")))
        if len(calls) == 1 and error:
            raise error
        return _mock_response("CLICK 1")

    agent = _make_agent()
    agent._api_max_retries = 3
    agent.suppress_status_output = True
    with (
        patch.object(agent, "_interruptible_api_call", side_effect=provider),
        patch.object(agent, "_model_supports_vision", side_effect=vision),
        patch.object(agent, "_describe_image_for_anthropic_fallback", return_value="a described picture"),
        patch.object(agent, "_try_shrink_image_parts_in_messages", return_value=True),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("run_agent.OpenAI", return_value=MagicMock()),
        patch("agent.agent_runtime_helpers.time.sleep"),
        patch("agent.model_metadata.get_model_context_length", return_value=200000),
    ):
        return agent.run_conversation(prompt), calls


@pytest.mark.parametrize("status, words, reason", REJECTIONS)
def test_a_rejected_picture_fails_after_exactly_one_request(monkeypatch, status, words, reason):
    monkeypatch.setenv("CLOVER_ACP_NO_TOOLS", "1")
    result, calls = _run(_FakeApiError(status, words))
    assert len(calls) == 1
    assert result["failed"] is True and result["failure_reason"] == reason
    # Only a model that takes no pictures at all is told apart: another one would not help with the rest.
    assert error_data(reason) == {"errorKind": "no_images" if reason == "no_images" else "failed"}
    assert "CLICK" not in result["final_response"]


@pytest.mark.parametrize("status, words, reason", REJECTIONS)
def test_a_normal_chat_still_recovers(monkeypatch, status, words, reason):
    monkeypatch.delenv("CLOVER_ACP_NO_TOOLS", raising=False)
    result, calls = _run(_FakeApiError(status, words))
    assert len(calls) == 2 and result["final_response"] == "CLICK 1"


@pytest.mark.parametrize("status, words", [
    (413, "Request entity too large"),
    (400, "This model's maximum context length is 1000 tokens. Please reduce the length of the messages."),
])
def test_a_request_too_large_is_not_cut_down(monkeypatch, status, words):
    monkeypatch.setenv("CLOVER_ACP_NO_TOOLS", "1")
    result, calls = _run(_FakeApiError(status, words))
    assert len(calls) == 1 and result["failed"] is True


def test_no_other_model_describes_the_picture(monkeypatch):
    monkeypatch.setenv("CLOVER_ACP_NO_TOOLS", "1")
    result, calls = _run(None, vision=lambda: False)
    assert not calls
    assert result["failed"] is True and result["failure_reason"] == "no_images"


def test_a_providers_words_are_not_logged(monkeypatch, caplog, capsys):
    monkeypatch.setenv("CLOVER_ACP_NO_TOOLS", "1")
    with caplog.at_level(logging.DEBUG):
        result, _ = _run(_FakeApiError(400, "Unknown parameter near PRIVATEWORDS"), prompt="hi")
    assert result["failed"] is True
    shown = capsys.readouterr()
    assert caplog.records and "PRIVATEWORDS" not in caplog.text + shown.out + shown.err
    monkeypatch.delenv("CLOVER_ACP_NO_TOOLS")
    with caplog.at_level(logging.DEBUG):
        _run(_FakeApiError(400, "Unknown parameter near PRIVATEWORDS"), prompt="hi")
    assert "PRIVATEWORDS" in caplog.text


@pytest.mark.parametrize("status, words, kind", [
    (401, "OAuth token has expired.", "authentication_failed"),
    (400, "Unknown parameter", "failed"),
])
def test_a_refused_request_says_why(monkeypatch, status, words, kind):
    monkeypatch.setenv("CLOVER_ACP_NO_TOOLS", "1")
    result, _ = _run(_FakeApiError(status, words), prompt="hi")
    assert result["failed"] is True
    assert error_data(result.get("failure_reason")) == {"errorKind": kind}

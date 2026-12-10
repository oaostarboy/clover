"""Expired or missing sign-in must tell the owner exactly what to do next."""

from gateway.run import _gateway_provider_error_reply, _looks_like_gateway_provider_error


def test_expired_sign_in_says_sign_in_again_with_command():
    reply = _gateway_provider_error_reply("Provider authentication failed: 401 token expired")
    assert "sign in again" in reply.lower()
    assert "clover model" in reply
    assert "gateway logs" not in reply


def test_no_provider_configured_is_plain_and_actionable():
    text = "No LLM provider configured. Run `clover model` to select a provider"
    assert _looks_like_gateway_provider_error(text)
    reply = _gateway_provider_error_reply(text)
    assert "sign in" in reply.lower()
    assert "clover model" in reply
    assert "failed after retries" not in reply


def test_new_plain_not_signed_in_text_is_recognised():
    text = "This charm isn't signed in to an AI service yet. Open Settings → Providers → Accounts to sign in."
    reply = _gateway_provider_error_reply(text)
    assert "sign in" in reply.lower()

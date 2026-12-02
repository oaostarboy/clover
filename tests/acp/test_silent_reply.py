"""ACP/app path drops silent replies exactly like the Telegram gateway."""

import pytest

from acp_adapter.silence import SilentStreamFilter, filter_final_text


@pytest.mark.parametrize("text", ["[SILENT]", "\n\n[SILENT]\n\n", "NO_REPLY", "NO REPLY", "(pass)"])
def test_bare_token_dropped(text):
    # "(pass)" is not a marker in response_filters; edge punctuation strip
    # turns it into "pass" which is not either -> must follow Telegram's rule.
    from gateway.response_filters import is_intentional_silence_response as telegram

    assert (filter_final_text(text) == "") == telegram(text)


def test_core_tokens_dropped():
    for t in ("[SILENT]", "\n\n[SILENT]\n\n", "NO_REPLY"):
        assert filter_final_text(t) == ""


def test_trailing_token_line_stripped():
    assert filter_final_text("2 deals filtered\n\n[SILENT]") == "2 deals filtered"


def test_prose_mentioning_token_kept():
    t = "I will reply with [SILENT] when nothing changes."
    assert filter_final_text(t) == t


def _run(chunks):
    out = []
    f = SilentStreamFilter(out.append)
    for c in chunks:
        f.feed(c)
    f.flush()
    return "".join(out)


def test_stream_bare_token_sends_nothing():
    assert _run(["[SIL", "ENT", "]"]) == ""
    assert _run(["NO_", "REPLY"]) == ""
    assert _run(["\n\n", "[SILENT]", "\n"]) == ""


def test_stream_trailing_token_stripped():
    assert _run(["Done.\n\n", "[SIL", "ENT]"]) == "Done."


def test_stream_normal_reply_unchanged_and_not_delayed():
    out = []
    f = SilentStreamFilter(out.append)
    f.feed("Hello there")
    assert out == ["Hello there"]
    f.feed(", friend.\nSecond line")
    f.flush()
    assert "".join(out) == "Hello there, friend.\nSecond line"


def test_stream_prose_with_token_mid_sentence_kept():
    s = "Use [SILENT] sparingly.\nok"
    assert _run(["Use [SIL", "ENT] sparingly.", "\nok"]) == s


def test_stream_prefix_then_diverges_flushes():
    assert _run(["NO", " thanks"]) == "NO thanks"

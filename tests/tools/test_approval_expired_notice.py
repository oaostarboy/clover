"""An approval prompt nobody answers must tell the chat, in plain words."""

from __future__ import annotations

from unittest.mock import patch

from tools import approval as ap


def _data(cmd="python fetch.py"):
    return {"command": cmd, "description": "script", "pattern_key": "k", "pattern_keys": ["k"]}


def test_unanswered_prompt_triggers_the_expired_notice():
    sent, expired = [], []
    ap.register_gateway_expired("sk-exp", lambda d: expired.append(d["command"]))
    try:
        with patch.object(ap, "_get_approval_timeout", return_value=0):
            out = ap._await_gateway_decision("sk-exp", sent.append, _data())
    finally:
        ap.unregister_gateway_notify("sk-exp")
    assert out["resolved"] is False
    assert sent and expired == ["python fetch.py"]


def test_answered_prompt_sends_no_expired_notice():
    expired = []
    ap.register_gateway_expired("sk-ok", lambda d: expired.append(d))

    def notify(data):
        for e in list(ap._gateway_queues.get("sk-ok", [])):
            e.result = "once"
            e.event.set()

    try:
        out = ap._await_gateway_decision("sk-ok", notify, _data())
    finally:
        ap.unregister_gateway_notify("sk-ok")
    assert out["resolved"] is True and expired == []


def test_a_failing_expired_notice_never_breaks_the_turn():
    def boom(_d):
        raise RuntimeError("telegram down")

    ap.register_gateway_expired("sk-boom", boom)
    try:
        with patch.object(ap, "_get_approval_timeout", return_value=0):
            out = ap._await_gateway_decision("sk-boom", lambda d: None, _data())
    finally:
        ap.unregister_gateway_notify("sk-boom")
    assert out["resolved"] is False

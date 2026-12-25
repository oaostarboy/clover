"""No-tools mode: an ACP agent the host launched only to turn text into text.

The host sets ``CLOVER_ACP_NO_TOOLS=1`` for background jobs (memory upkeep,
chat naming, call titles) whose input may hold text other people wrote, and
for Windwaker, whose input holds pictures of the user's screen. Neither is
saved or logged, and a failure is an error with a category
(``data.errorKind``), never reply text.
"""

import json
import logging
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
    "no_images": "no_images",
}


class OwnToolsError(RuntimeError):
    """The model runs through an agent that brings tools of its own."""


class CannotStart(RuntimeError):
    """The session can't run on its own provider, and another one must not be used.

    ``reason`` is a key of ``_ERROR_KINDS``, or None.
    """

    def __init__(self, message: str, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


def provider_problem(error: Exception) -> CannotStart:
    """Why the configured provider can't be used: signed out only when a sign-in helps."""
    from clover_cli.auth import AuthError, is_rate_limited_auth_error

    if is_rate_limited_auth_error(error):
        return CannotStart("this model's provider is at its limit", "rate_limit")
    if isinstance(error, AuthError) and error.code != "invalid_provider":
        return CannotStart("this model's provider is signed out", "auth")
    return CannotStart("this model's provider can't be used")


class PictureNotSeen(RuntimeError):
    """The model would get words in place of a picture."""


def no_tools_mode() -> bool:
    return os.environ.get(NO_TOOLS_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def refusal(name: str) -> str:
    return json.dumps({"error": f"Tool '{name}' was refused: this session has no tools."})


def error_data(reason: str | None) -> dict:
    """The ``data`` of a failed turn's error answer."""
    return {"errorKind": _ERROR_KINDS.get(reason or "", "failed")}


def withhold(record: logging.LogRecord) -> None:
    """Take out of a log record everything that may quote what was sent.

    A provider's error text can, and reaches the log from many places, also
    inside f-strings. What stays: where it was logged, numbers, and the type of
    each error. With arguments, the message itself is the code's own text.
    """
    def kept(value):
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return type(value).__name__ if isinstance(value, BaseException) else "[not logged]"

    error = record.exc_info[1] if isinstance(record.exc_info, tuple) else None
    if isinstance(record.args, tuple) and record.args:
        record.args = tuple(kept(value) for value in record.args)
    else:
        record.msg, record.args = "[not logged] at %s:%s", (record.filename, record.lineno)
    if error is not None:
        record.msg = f"{record.msg} (%s)"
        record.args = (*record.args, type(error).__name__)
    record.exc_info = record.exc_text = record.stack_info = None


def picture_refused(classified_reason: str, rejected: bool, error: BaseException) -> str | None:
    """Why the model did not see the pictures as sent, or None when that isn't what failed.

    ``no_images`` is for a model that takes none: the user is told to pick another.
    For no-tools mode: a normal chat then retries without them, or with smaller
    ones. Windwaker clicks on the answer, so here the turn has to fail.
    """
    if classified_reason in {"image_too_large", "image_corrupt"}:
        return classified_reason
    return "no_images" if rejected or isinstance(error, PictureNotSeen) else None

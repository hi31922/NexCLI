"""Readable messages for confirmed provider turn failures."""

import re

from .i18n import tr


OVERLOAD = re.compile(
    r"\b(?:overloaded(?:_error)?|under (?:heavy|high) load|experiencing high demand)\b"
    r"|\b(?:HTTP|API Error:)\s*529\b", re.IGNORECASE,
)


def turn_error_text(error):
    # Only inspect provider failure data. Chat text and progress never pass here.
    if isinstance(error, dict):
        message = error.get("message") or ""
        code = error.get("codexErrorInfo")
    else:
        message = str(error) if error else ""
        code = None
    message = message.strip() if isinstance(message, str) else ""
    if code == "serverOverloaded" or OVERLOAD.search(message):
        return tr("The model is under heavy load. Try again shortly.")
    if code in ("usageLimitExceeded", "rateLimitExceeded") and not message:
        return tr("The provider's usage or rate limit was reached.")
    return message or tr("Response failed.")

"""Read the facts of one Anthropic error answer without keeping its message."""
from __future__ import annotations

import bounded_http
from failure_scope import base_failure, identifier
from mcs_util import strict_json

# A 400 invalid_request_error whose message opens with this is the account's usage limit.
USAGE_LIMIT_400_PREFIX = "You have reached your specified API usage limits"
# The same 400 type the account's prepaid credit answers with once it runs out.
CREDIT_BALANCE_400_PREFIX = "Your credit balance is too low to access the Anthropic API"
# Fixed labels of those messages. A 400 spend limit carries no documented code, so the
# prefix is only a hint: the classification may use it, the result row never stores text.
ACCOUNT_STOP_400_HINTS = (("usage_limit", USAGE_LIMIT_400_PREFIX), ("credit_balance", CREDIT_BALANCE_400_PREFIX))


def _error_object(raw):
    """The ``error`` object of a bounded, well-formed JSON body, else None."""
    if not isinstance(raw, bytes) or len(raw) > bounded_http.MAX_RESPONSE_BYTES:
        return None
    try:
        body = strict_json(raw.decode("utf-8"))
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        return None
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, dict) else None


def failure(status, raw, headers):
    """The :class:`ProviderFailure` of one non-200 answer; a malformed body leaves only status and headers."""
    base = base_failure(status, headers)
    error = _error_object(raw)
    if error is None:
        return base
    details = error.get("details")
    code = identifier(details.get("error_code")) if isinstance(details, dict) else None
    message = error.get("message")
    hint = None
    if status == 400 and error.get("type") == "invalid_request_error" and type(message) is str:
        hint = next((label for label, prefix in ACCOUNT_STOP_400_HINTS if message.startswith(prefix)), None)
    return base._replace(type=identifier(error.get("type")), code=code, hint=hint)

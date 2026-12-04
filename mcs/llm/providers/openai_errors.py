"""Read the facts of one OpenAI error answer without keeping its message."""
from __future__ import annotations

import bounded_http
from failure_scope import base_failure, identifier
from mcs_util import strict_json


def failure(status, raw, headers):
    """The :class:`ProviderFailure` of one non-200 answer; a malformed body leaves only status and headers."""
    base = base_failure(status, headers)
    if not isinstance(raw, bytes) or len(raw) > bounded_http.MAX_RESPONSE_BYTES:
        return base
    try:
        body = strict_json(raw.decode("utf-8"))
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        return base
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return base
    return base._replace(type=identifier(error.get("type")), code=identifier(error.get("code")))

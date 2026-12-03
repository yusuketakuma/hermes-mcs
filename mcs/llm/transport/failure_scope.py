"""Classify one provider HTTP failure by what it stops: the unit, the account, the provider or the link."""
from __future__ import annotations

import re
from collections import namedtuple

from llm_retry import retry_after

# The facts one provider error answer states. ``type`` and ``code`` keep only an
# identifier-shaped value (or :data:`UNREADABLE` when the field is present but not
# one), never the provider's message. ``hint`` is a fixed label a provider module may
# derive from a documented message prefix where no code exists; it is not recorded.
ProviderFailure = namedtuple("ProviderFailure", "status type code should_retry retry_after hint")
# What the failure means: the existing error kind and retry flag, plus who it stops.
Verdict = namedtuple("Verdict", "kind scope cause retryable")

# unit: only this request fails. account: every request on this provider's key fails
# until a person acts. provider/transport: the provider or the link is unhealthy for now.
# unknown: the answer alone cannot say which.
SCOPES = frozenset({"unit", "account", "provider", "transport", "unknown"})
UNREADABLE = "_unreadable"
_IDENTIFIER = re.compile(r"[a-z0-9_]{1,64}")
ANY = object()
# Matches any identifier-shaped value: a field the provider sent and that could be read.
NAMED = object()

# Provider-neutral result-row keys of one HTTP failure.
RECORD_KEYS = ("failure_status", "failure_type", "failure_code", "failure_scope", "failure_cause")

# OpenAI codes that name an exhausted quota or a spend limit, not a pause.
OPENAI_QUOTA_CODES = frozenset({"insufficient_quota", "credit_balance_exhausted",
                                "organization_spend_limit_exceeded", "project_spend_limit_exceeded",
                                "organization_usage_limit_exceeded"})

# First match wins: (provider, status, type, code, hint) -> (scope, cause, kind, retryable).
# ``status`` is an int or a class ("4xx", "5xx"); a frozenset matches its members, ``ANY``
# every value and ``None`` only an absent field. retryable "retry_after" retries only when the answer named a wait.
_RULES = (
    ("anthropic", 429, "rate_limit_error", "enforced_spend_limit_reached", ANY,
     "account", "spend_limit", "payment_required", False),
    ("anthropic", 400, "invalid_request_error", ANY, "credit_balance",
     "account", "credit_balance", "payment_required", False),
    ("anthropic", 400, "invalid_request_error", ANY, "usage_limit",
     "account", "usage_limit", "payment_required", False),
    # A spend cap 429 has no retry-after and keeps failing: only a named wait is retried.
    ("anthropic", 429, ANY, ANY, ANY, "provider", "rate_limit", "rate_limited", "retry_after"),
    ("openai", 429, None, OPENAI_QUOTA_CODES, ANY, "account", "quota", "payment_required", False),
    ("openai", 429, "insufficient_quota", OPENAI_QUOTA_CODES, ANY, "account", "quota", "payment_required", False),
    ("openai", 429, "insufficient_quota", None, ANY, "account", "quota", "payment_required", False),
    ("openai", 400, ANY, "context_length_exceeded", ANY, "unit", "request_too_large", "contract_error", False),
    (ANY, 401, ANY, ANY, ANY, "account", "auth", "auth_error", False),
    (ANY, 403, ANY, ANY, ANY, "account", "permission", "auth_error", False),
    (ANY, 402, ANY, ANY, ANY, "account", "billing", "payment_required", False),
    (ANY, 429, ANY, ANY, ANY, "provider", "rate_limit", "rate_limited", True),
    (ANY, 413, ANY, ANY, ANY, "unit", "request_too_large", "contract_error", False),
    (ANY, 529, ANY, ANY, ANY, "provider", "overloaded", "transport", True),
    (ANY, "5xx", ANY, ANY, ANY, "provider", "server_error", "transport", True),
    (ANY, 400, ANY, ANY, ANY, "unknown", "invalid_request", "contract_error", False),
    (ANY, 404, ANY, ANY, ANY, "unknown", "not_found", "contract_error", False),
    (ANY, "4xx", ANY, ANY, ANY, "unknown", "client_error", "contract_error", False),
    (ANY, ANY, ANY, ANY, ANY, "unknown", "unexpected_status", "protocol_error", False),
)


# Account refusals a provider names by its status, type or code before doing any work:
# a failed attempt with one of them and no usage settles at zero. Keyed on the stored facts,
# not on the rules above, and append-only: a row settled at zero must stay provable.
# (provider, status, type, code); ANY matches every value, NAMED any readable value, None only an absent field.
# A refusal known only from message text (a hint) is not here and keeps its reserved maximum.
UNBILLED_REFUSALS = (
    ("anthropic", 429, "rate_limit_error", "enforced_spend_limit_reached"),
    ("anthropic", 402, "billing_error", ANY),
    ("anthropic", 401, "authentication_error", ANY),
    ("anthropic", 403, "permission_error", ANY),
    ("openai", 429, None, OPENAI_QUOTA_CODES),
    ("openai", 429, "insufficient_quota", OPENAI_QUOTA_CODES),
    ("openai", 429, "insufficient_quota", None),
    # A bare 401 or 403 (from a proxy, say) names nothing and keeps its maximum.
    ("openai", 401, NAMED, ANY),
    ("openai", 403, NAMED, ANY),
)


def unbilled_refusal(provider, meta):
    """Whether a stored, well-formed failed result is an account refusal the provider names
    by status, type or code (:data:`UNBILLED_REFUSALS`), with no usage."""
    if (record_error(meta) is not None or "failure_status" not in meta
            or meta["failure_scope"] != "account" or meta.get("usage") is not None):
        return False
    return any(r_provider == provider and r_status == meta["failure_status"]
               and _field_matches(r_type, meta["failure_type"]) and _field_matches(r_code, meta["failure_code"])
               for r_provider, r_status, r_type, r_code in UNBILLED_REFUSALS)


def identifier(value):
    """``value`` when it is an identifier-shaped string, :data:`UNREADABLE` for any
    other present value, None when absent."""
    if value is None:
        return None
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else UNREADABLE


def header_facts(headers):
    """(should_retry, retry_after) from a response's headers; absent or malformed is None."""
    try:
        value = next((v for k, v in headers.items() if str(k).lower() == "x-should-retry"), None)
    except AttributeError:
        return None, None
    should = {"true": True, "false": False}.get(value.strip().lower()) if isinstance(value, str) else None
    return should, retry_after(headers)


def base_failure(status, headers):
    """The facts every HTTP answer carries, whatever its body."""
    return ProviderFailure(status, None, None, *header_facts(headers or {}), None)


def _status_matches(rule, status):
    if rule is ANY:
        return True
    if isinstance(rule, str):
        return 100 * int(rule[0]) <= status <= 100 * int(rule[0]) + 99
    return rule == status


def _field_matches(rule, value):
    if rule is NAMED:
        return value is not None and value != UNREADABLE
    return rule is ANY or (value in rule if isinstance(rule, frozenset) else rule == value)


def classify(provider, failure):
    """The :class:`Verdict` of one failed answer, read from the first matching rule."""
    for (r_provider, r_status, r_type, r_code, r_hint,
         scope, cause, kind, retryable) in _RULES:
        if (_field_matches(r_provider, provider) and _status_matches(r_status, failure.status)
                and _field_matches(r_type, failure.type) and _field_matches(r_code, failure.code)
                and _field_matches(r_hint, failure.hint)):
            if retryable == "retry_after":
                retryable = failure.retry_after is not None
            # The provider's own "do not retry" wins: every retry is reserved and billed.
            return Verdict(kind, scope, cause, retryable and failure.should_retry is not False)
    raise AssertionError("failure_rules_incomplete")


def record(failure, verdict):
    """The result-row fields of one failed answer: facts and scope, never provider text."""
    return {"failure_status": failure.status, "failure_type": failure.type, "failure_code": failure.code,
            "failure_scope": verdict.scope, "failure_cause": verdict.cause}


def record_error(meta):
    """None when ``meta`` carries no failure fields or a well-shaped set of them, else a fixed code.

    Shape only: a later table may classify the same facts differently, and a row
    written under an earlier one must stay readable."""
    present = [key for key in RECORD_KEYS if key in meta]
    if not present:
        return None
    if len(present) != len(RECORD_KEYS):
        return "failure_fields_incomplete"
    status = meta["failure_status"]
    if (type(status) is not int or not 100 <= status <= 599 or status == 200
            or meta.get("http_class") != f"http_{status}"
            or not meta.get("error_kind") or meta.get("usage") is not None):
        return "failure_status_invalid"
    if any(meta[key] is not None and identifier(meta[key]) != meta[key]
           for key in ("failure_type", "failure_code")):
        return "failure_fact_invalid"
    if meta["failure_scope"] not in SCOPES or identifier(meta["failure_cause"]) != meta["failure_cause"] \
            or meta["failure_cause"] is None:
        return "failure_scope_invalid"
    return None

"""Synthetic provider failures: the retry decision each provider's HTTP answer gets."""
import json

import pytest

import anthropic_client
import openai_client


def _body(error):
    return json.dumps({"type": "error", "error": error}).encode()


_SPEND = {"type": "rate_limit_error", "message": "synthetic", "details": {"error_code": "enforced_spend_limit_reached"}}
_CREDIT = {"type": "invalid_request_error",
           "message": anthropic_client.CREDIT_BALANCE_400_PREFIX + ". synthetic"}
_USAGE = {"type": "invalid_request_error", "message": anthropic_client.USAGE_LIMIT_400_PREFIX + ". synthetic"}

# (status, body, headers) -> (kind, retryable) for the Anthropic Messages client.
ANTHROPIC_DECISIONS = [
    (400, _body({"type": "invalid_request_error", "message": "synthetic"}), {}, ("contract_error", False)),
    (400, _body({"type": "invalid_request_error", "message": "synthetic",
                 "details": {"error_code": "synthetic_new_code"}}), {}, ("contract_error", False)),
    (400, _body(_CREDIT), {}, ("payment_required", False)),
    (400, _body(_USAGE), {}, ("payment_required", False)),
    (400, b"not json", {}, ("contract_error", False)),
    (401, _body({"type": "authentication_error", "message": "synthetic"}), {}, ("auth_error", False)),
    (402, _body({"type": "billing_error", "message": "synthetic"}), {}, ("payment_required", False)),
    (403, _body({"type": "permission_error", "message": "synthetic"}), {}, ("auth_error", False)),
    (404, _body({"type": "not_found_error", "message": "synthetic"}), {}, ("contract_error", False)),
    (413, _body({"type": "request_too_large", "message": "synthetic"}), {}, ("contract_error", False)),
    (429, _body(_SPEND), {"retry-after": "5"}, ("payment_required", False)),
    (429, _body(_SPEND), {}, ("payment_required", False)),
    (429, _body({"type": "rate_limit_error", "message": "synthetic"}), {"retry-after": "5"}, ("rate_limited", True)),
    (429, _body({"type": "rate_limit_error", "message": "synthetic"}), {}, ("rate_limited", False)),
    (500, _body({"type": "api_error", "message": "synthetic"}), {}, ("transport", True)),
    (500, _body({"type": "api_error", "message": "synthetic"}), {"x-should-retry": "false"}, ("transport", True)),
    (504, _body({"type": "timeout_error", "message": "synthetic"}), {}, ("transport", True)),
    (529, _body({"type": "overloaded_error", "message": "synthetic"}), {}, ("transport", True)),
    (302, b"", {}, ("protocol_error", False)),
]

_QUOTA = {"type": "insufficient_quota", "code": "insufficient_quota", "message": "synthetic"}
# (status, body, headers) -> (kind, retryable) for the OpenAI Responses client.
OPENAI_DECISIONS = [
    (400, _body({"type": "invalid_request_error", "code": "context_length_exceeded", "message": "synthetic"}), {},
     ("contract_error", False)),
    (400, _body({"type": "invalid_request_error", "code": None, "message": "synthetic"}), {}, ("contract_error", False)),
    (401, _body({"type": "invalid_request_error", "code": "invalid_api_key", "message": "synthetic"}), {},
     ("auth_error", False)),
    (403, _body({"type": "invalid_request_error", "code": "unsupported_country_region_territory"}), {},
     ("auth_error", False)),
    (429, _body(_QUOTA), {}, ("payment_required", False)),
    (429, _body({"type": None, "code": "insufficient_quota"}), {}, ("payment_required", False)),
    (429, _body({"type": "requests", "code": "rate_limit_exceeded", "message": "synthetic"}), {}, ("rate_limited", True)),
    (429, _body({"type": "insufficient_quota", "code": "rate_limit_exceeded"}), {}, ("rate_limited", True)),
    (429, b"not json", {}, ("rate_limited", True)),
    (500, _body({"type": "server_error", "message": "synthetic"}), {}, ("transport", True)),
    (503, b"", {}, ("transport", True)),
]


@pytest.mark.parametrize("status,raw,headers,decision", ANTHROPIC_DECISIONS)
def test_anthropic_failure_decision_is_fixed(status, raw, headers, decision):
    kind, retryable, _ = anthropic_client.AnthropicClient("synthetic").response_error(status, raw, headers)
    assert (kind, retryable) == decision


@pytest.mark.parametrize("status,raw,headers,decision", OPENAI_DECISIONS)
def test_openai_failure_decision_is_fixed(status, raw, headers, decision):
    kind, retryable, _ = openai_client.OpenAIClient("synthetic").response_error(status, raw, headers)
    assert (kind, retryable) == decision

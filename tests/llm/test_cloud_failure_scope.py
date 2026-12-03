"""Synthetic provider failures: the retry decision, the recorded facts and the scope of each HTTP answer."""
from contextlib import closing
import json
import time

import pytest

import anthropic_client
import anthropic_errors
import bounded_http
import cloud_cli
import cloud_policy
import cloud_usage_accounting
import cloud_usage_record
import cloud_usage_tally
import openai_client
from anthropic_client import AnthropicError, MODEL
from ledger import Ledger
from test_cloud_policy import _reserve, now

__all__ = ["now"]


def _body(error):
    return json.dumps({"type": "error", "error": error}).encode()


_SPEND = {"type": "rate_limit_error", "message": "synthetic", "details": {"error_code": "enforced_spend_limit_reached"}}
_CREDIT = {"type": "invalid_request_error",
           "message": anthropic_errors.CREDIT_BALANCE_400_PREFIX + ". synthetic"}
_USAGE = {"type": "invalid_request_error", "message": anthropic_errors.USAGE_LIMIT_400_PREFIX + ". synthetic"}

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


_MESSAGE = "synthetic-message-canary"

# (provider client, status, body, headers) -> the result-row failure fields.
RECORDS = [
    (anthropic_client.AnthropicClient, 400,
     _body({"type": "invalid_request_error", "message": _MESSAGE, "details": {"error_code": "synthetic_new_code"}}), {},
     (400, "invalid_request_error", "synthetic_new_code", "unknown", "invalid_request")),
    (anthropic_client.AnthropicClient, 400, _body({**_CREDIT, "message": _CREDIT["message"] + _MESSAGE}), {},
     (400, "invalid_request_error", None, "account", "credit_balance")),
    (anthropic_client.AnthropicClient, 429, _body(_SPEND), {},
     (429, "rate_limit_error", "enforced_spend_limit_reached", "account", "spend_limit")),
    (anthropic_client.AnthropicClient, 402, _body({"type": "billing_error", "message": _MESSAGE}), {},
     (402, "billing_error", None, "account", "billing")),
    (anthropic_client.AnthropicClient, 413, _body({"type": "request_too_large", "message": _MESSAGE}), {},
     (413, "request_too_large", None, "unit", "request_too_large")),
    (anthropic_client.AnthropicClient, 529, _body({"type": "overloaded_error", "message": _MESSAGE}), {},
     (529, "overloaded_error", None, "provider", "overloaded")),
    (anthropic_client.AnthropicClient, 400, _body({"type": "Not An Identifier", "details": {"error_code": 7}}), {},
     (400, "_unreadable", "_unreadable", "unknown", "invalid_request")),
    (anthropic_client.AnthropicClient, 400, b"not json " + _MESSAGE.encode(), {},
     (400, None, None, "unknown", "invalid_request")),
    (anthropic_client.AnthropicClient, 400, b"x" * (bounded_http.MAX_RESPONSE_BYTES + 1), {},
     (400, None, None, "unknown", "invalid_request")),
    (openai_client.OpenAIClient, 429, _body(_QUOTA), {}, (429, "insufficient_quota", "insufficient_quota", "account", "quota")),
    (openai_client.OpenAIClient, 400,
     _body({"type": "invalid_request_error", "code": "context_length_exceeded", "message": _MESSAGE}), {},
     (400, "invalid_request_error", "context_length_exceeded", "unit", "request_too_large")),
    (openai_client.OpenAIClient, 400, _body({"type": "invalid_request_error", "code": "synthetic_new_code"}), {},
     (400, "invalid_request_error", "synthetic_new_code", "unknown", "invalid_request")),
    (openai_client.OpenAIClient, 401, _body({"type": "invalid_request_error", "code": "invalid_api_key"}), {},
     (401, "invalid_request_error", "invalid_api_key", "account", "auth")),
]


@pytest.mark.parametrize("cls,status,raw,headers,fields", RECORDS)
def test_a_failed_answer_records_its_facts_and_scope_without_text(cls, status, raw, headers, fields):
    recorded = []
    provider = cls("synthetic", post_fn=lambda *args: (status, headers, raw))
    with pytest.raises(AnthropicError):
        provider.complete("synthetic", deadline=time.monotonic() + 10, reserve_fn=lambda *args: None,
                          after_result=lambda _reservation, meta, **_answer: recorded.append(meta))
    meta = recorded[0]
    assert tuple(meta[key] for key in ("failure_status", "failure_type", "failure_code",
                                       "failure_scope", "failure_cause")) == fields
    assert _MESSAGE not in json.dumps(meta)


def test_a_provider_module_that_cannot_read_the_body_still_records_the_status(monkeypatch):
    import anthropic_errors
    monkeypatch.setattr(anthropic_errors, "failure", lambda *args: 1 / 0)
    recorded = []
    provider = anthropic_client.AnthropicClient("synthetic", post_fn=lambda *args: (400, {}, _body(_CREDIT)))
    with pytest.raises(AnthropicError, match="payment_required"):
        provider.complete("synthetic", deadline=time.monotonic() + 10, reserve_fn=lambda *args: None,
                          after_result=lambda _reservation, meta, **_answer: recorded.append(meta))
    assert recorded[0]["failure_status"] == 400 and recorded[0]["failure_scope"] == "unknown"


def test_the_worker_passes_should_retry_through():
    assert bounded_http._worker_headers({"X-Should-Retry": "false", "X-Other": "1"}) == {"X-Should-Retry": "false"}


def _failed(reservation, **fields):
    return {"model": MODEL, "request_fp": reservation["request_fp"], "usage": None,
            "http_class": "http_400", "error_kind": "contract_error",
            "failure_status": 400, "failure_type": "invalid_request_error", "failure_code": "synthetic_new_code",
            "failure_scope": "unknown", "failure_cause": "invalid_request", **fields}


def test_failure_fields_survive_storage_accounting_and_the_usage_log(tmp_path, now, monkeypatch):
    for module in (cloud_policy, cloud_usage_accounting):
        monkeypatch.setattr(module, "pricing_valid", lambda *args, **kwargs: True)
    with closing(Ledger(str(tmp_path / "l.db"))) as ledger:
        reservation = _reserve(ledger)
        cloud_usage_record.record_result(ledger, reservation, _failed(reservation))
        stored = json.loads(ledger.artifacts("cloud_usage_result")[0]["meta"])
        assert stored["failure_code"] == "synthetic_new_code" and stored["failure_scope"] == "unknown"
        assert stored["cost_usd"] == str(reservation["max_cost_usd"])
        assert not cloud_usage_tally.usage_report(ledger)["pricing_unverified"]
        row = ledger.db.execute("SELECT kind,created_at,model,meta FROM artifacts "
                                "WHERE kind='cloud_usage_result'").fetchone()
        safe = cloud_cli._safe_log(row, json.loads(row["meta"]))
        assert safe["failure_code"] == "synthetic_new_code" and safe["failure_cause"] == "invalid_request"


@pytest.mark.parametrize("changes", [
    {"failure_status": 429}, {"failure_code": "Has Text"}, {"failure_scope": "everything"},
    {"failure_cause": None}, {"failure_type": 3},
])
def test_malformed_failure_fields_are_held_not_saved(tmp_path, now, monkeypatch, changes):
    for module in (cloud_policy, cloud_usage_accounting):
        monkeypatch.setattr(module, "pricing_valid", lambda *args, **kwargs: True)
    with closing(Ledger(str(tmp_path / "l.db"))) as ledger:
        reservation = _reserve(ledger)
        with pytest.raises(AnthropicError, match="pricing_unverified"):
            cloud_usage_record.record_result(ledger, reservation, _failed(reservation, **changes))
        assert ledger.artifacts("cloud_usage_result") == []


def test_a_partial_failure_record_is_held(tmp_path, now, monkeypatch):
    for module in (cloud_policy, cloud_usage_accounting):
        monkeypatch.setattr(module, "pricing_valid", lambda *args, **kwargs: True)
    with closing(Ledger(str(tmp_path / "l.db"))) as ledger:
        reservation = _reserve(ledger)
        meta = _failed(reservation)
        del meta["failure_cause"]
        with pytest.raises(AnthropicError, match="pricing_unverified"):
            cloud_usage_record.record_result(ledger, reservation, meta)

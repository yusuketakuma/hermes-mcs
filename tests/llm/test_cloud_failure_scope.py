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
import cloud_circuit
import failure_scope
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
    (500, _body({"type": "api_error", "message": "synthetic"}), {"x-should-retry": "false"}, ("transport", False)),
    (500, _body({"type": "api_error", "message": "synthetic"}), {"x-should-retry": "true"}, ("transport", True)),
    (400, _body({"type": "invalid_request_error", "message": "synthetic"}), {"x-should-retry": "true"},
     ("contract_error", False)),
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
    # Only the status is left, so the shared rules see a bare 400.
    with pytest.raises(AnthropicError, match="contract_error"):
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


def test_a_provider_do_not_retry_header_stops_the_retries():
    calls = []
    provider = anthropic_client.AnthropicClient("synthetic", post_fn=lambda *args: calls.append(1) or (
        500, {"x-should-retry": "false"}, _body({"type": "api_error", "message": "synthetic"})))
    with pytest.raises(AnthropicError, match="transport"):
        provider.complete("synthetic", deadline=time.monotonic() + 60, reserve_fn=lambda *args: None)
    assert len(calls) == 1


def _priced(monkeypatch):
    for module in (cloud_policy, cloud_usage_accounting):
        monkeypatch.setattr(module, "pricing_valid", lambda *args, **kwargs: True)


def test_unknown_failures_across_distinct_units_stop_only_that_provider_for_a_while(tmp_path, now, monkeypatch):
    _priced(monkeypatch)
    with closing(Ledger(str(tmp_path / "l.db"))) as ledger:
        reservations = [_reserve(ledger, unit=f"u{n}") for n in range(cloud_circuit._CIRCUIT_FAILURE_LIMIT)]
        for n, reservation in enumerate(reservations, 1):
            assert cloud_policy.global_block_reason(ledger, model=MODEL) is None
            cloud_usage_record.record_result(ledger, reservation, _failed(reservation))
        assert cloud_policy.global_block_reason(ledger, model=MODEL) == "account_suspected"
        assert cloud_policy.global_block_reason(ledger, model=openai_client.MODEL) is None
        # Unknown failures never count toward the provider-neutral circuit.
        assert ledger.artifacts("cloud_circuit") == []
        stop = json.loads(ledger.artifacts("cloud_provider_stop")[-1]["content"])
        assert (stop["evidence"], stop["trips"], stop["open_until"]) == ("distinct_units", 1, now + 300.0)
        monkeypatch.setattr(cloud_policy.time, "time", lambda: now + 301)
        assert cloud_policy.global_block_reason(ledger, model=MODEL) is None
        cloud_policy.resume(ledger)
        assert cloud_policy.global_block_reason(ledger, model=MODEL) is None


def _result_row(ledger, model, request_fp, http_class, **meta):
    ledger.artifact_add("cloud_usage_result", "{}", model=model,
                        meta={"model": model, "request_fp": request_fp, "http_class": http_class, **meta})


def test_retries_of_one_request_are_not_evidence_but_a_200_before_is(tmp_path, now):
    with closing(Ledger(str(tmp_path / "l.db"))) as ledger:
        for _ in range(cloud_circuit._CIRCUIT_FAILURE_LIMIT + 2):
            _result_row(ledger, MODEL, "fp-same", "http_400", failure_scope="unknown")
        assert cloud_circuit.unknown_failure_evidence(ledger, "anthropic", "fp-same") is None
        _result_row(ledger, MODEL, "fp-answered", "http_200")
        _result_row(ledger, MODEL, "fp-answered", "http_400", failure_scope="unknown")
        assert cloud_circuit.unknown_failure_evidence(ledger, "anthropic", "fp-answered") == "same_request_after_200"
        # The other provider's answers are not this provider's evidence.
        assert cloud_circuit.unknown_failure_evidence(ledger, "openai", "fp-answered") is None


def test_a_200_between_breaks_the_distinct_unit_streak(tmp_path, now):
    with closing(Ledger(str(tmp_path / "l.db"))) as ledger:
        for n in range(cloud_circuit._CIRCUIT_FAILURE_LIMIT - 1):
            _result_row(ledger, MODEL, f"fp-{n}", "http_400", failure_scope="unknown")
        _result_row(ledger, MODEL, "fp-ok", "http_200")
        _result_row(ledger, MODEL, "fp-last", "http_400", failure_scope="unknown")
        assert cloud_circuit.unknown_failure_evidence(ledger, "anthropic", "fp-last") is None
        _result_row(ledger, openai_client.MODEL, "fp-other", "http_400", failure_scope="unknown")
        assert cloud_circuit.unknown_failure_evidence(ledger, "anthropic", "fp-last") is None


def _suspect(ledger, at):
    ledger.db.execute("BEGIN IMMEDIATE")
    with ledger.db:
        cloud_circuit.write_provider_suspect_tx(ledger, "anthropic", "distinct_units", now=at)
    return json.loads(ledger.artifacts("cloud_provider_stop")[-1]["content"])


def test_a_suspected_stop_waits_longer_each_time_until_the_provider_answers(tmp_path, now):
    with closing(Ledger(str(tmp_path / "l.db"))) as ledger:
        first = _suspect(ledger, now)
        assert (first["trips"], first["open_until"]) == (1, now + 300.0)
        assert _suspect(ledger, now + 10)["open_until"] == now + 300.0   # still open: kept
        second = _suspect(ledger, now + 400)
        assert (second["trips"], second["open_until"]) == (2, now + 400 + 900.0)
        third = _suspect(ledger, now + 2000)
        assert (third["trips"], third["open_until"]) == (3, now + 2000 + 3600.0)
        fourth = _suspect(ledger, now + 6000)
        assert (fourth["trips"], fourth["open_until"]) == (4, now + 6000 + 3600.0)
        # The provider answers after the fourth suspicion began (the clock is frozen at ``now``).
        _result_row(ledger, MODEL, "fp-ok", "http_200")
        with ledger.db:
            ledger.db.execute("UPDATE artifacts SET created_at=? WHERE artifact_id=(SELECT MAX(artifact_id) "
                              "FROM artifacts WHERE kind='cloud_usage_result')", (now + 6500,))
        assert _suspect(ledger, now + 10000)["trips"] == 1


def test_a_suspected_stop_never_replaces_a_latched_one(tmp_path, now):
    with closing(Ledger(str(tmp_path / "l.db"))) as ledger:
        ledger.db.execute("BEGIN IMMEDIATE")
        with ledger.db:
            cloud_circuit._write_provider_stop_tx(ledger, "anthropic", "payment_required")
        _suspect(ledger, now)
        assert cloud_circuit.provider_stop_reason(ledger, "anthropic") == "payment_required"


def test_a_malformed_cloud_circuit_closes_only_for_one_bounded_cooldown(tmp_path):
    with closing(Ledger(str(tmp_path / "l.db"))) as ledger:
        artifact_id = ledger.artifact_add("cloud_circuit", "not json")
        with ledger.db:
            ledger.db.execute("UPDATE artifacts SET created_at=? WHERE artifact_id=?", (1000.0, artifact_id))
        assert cloud_circuit.circuit_open(ledger, now=1000.0 + 299.0, kind="cloud_circuit")
        assert not cloud_circuit.circuit_open(ledger, now=1000.0 + 300.0, kind="cloud_circuit")


def test_the_cloud_circuit_waits_longer_each_time_it_reopens(tmp_path):
    limit = cloud_circuit._CIRCUIT_FAILURE_LIMIT
    with closing(Ledger(str(tmp_path / "l.db"))) as ledger:
        at = 1000.0
        for expected in (300.0, 900.0, 3600.0, 3600.0):
            for _ in range(limit):
                cloud_circuit.record_circuit_result(ledger, AnthropicError("transport", retryable=True),
                                                       now=at, kind="cloud_circuit")
            state = cloud_circuit._circuit_state(ledger, at, kind="cloud_circuit")
            assert state["open_until"] == at + expected
            at = state["open_until"] + 1
        cloud_circuit.record_circuit_result(ledger, None, now=at, kind="cloud_circuit")
        for _ in range(limit):
            cloud_circuit.record_circuit_result(ledger, AnthropicError("transport", retryable=True),
                                                   now=at, kind="cloud_circuit")
        assert cloud_circuit._circuit_state(ledger, at, kind="cloud_circuit")["open_until"] == at + 300.0


def _account_failure(reservation, status, error_type, code, cause, kind="payment_required"):
    return {"model": reservation["model"], "request_fp": reservation["request_fp"], "usage": None,
            "http_class": f"http_{status}", "error_kind": kind,
            "failure_status": status, "failure_type": error_type, "failure_code": code,
            "failure_scope": "account", "failure_cause": cause}


@pytest.mark.parametrize("status,error_type,code,cause,kind,free", [
    (402, "billing_error", None, "billing", "payment_required", True),
    (429, "rate_limit_error", "enforced_spend_limit_reached", "spend_limit", "payment_required", True),
    (401, "authentication_error", None, "auth", "auth_error", True),
    # Known only from the message text: a proven refusal, still charged at its maximum.
    (400, "invalid_request_error", None, "credit_balance", "payment_required", False),
])
def test_an_account_refusal_named_by_type_or_code_settles_at_zero(tmp_path, now, monkeypatch,
                                                                  status, error_type, code, cause, kind, free):
    _priced(monkeypatch)
    with closing(Ledger(str(tmp_path / "l.db"))) as ledger:
        reservation = _reserve(ledger)
        cloud_usage_record.record_result(ledger, reservation,
                                         _account_failure(reservation, status, error_type, code, cause, kind))
        stored = json.loads(ledger.artifacts("cloud_usage_result")[0]["meta"])
        assert stored["cost_usd"] == ("0" if free else str(reservation["max_cost_usd"]))
        report = cloud_usage_tally.usage_report(ledger)
        assert not report["pricing_unverified"]
        assert report["unresolved_requests"] == (0 if free else 1)
        assert cloud_usage_accounting._confirmed_account_rejection(stored, reservation["model"])


def test_an_older_failure_row_without_fields_keeps_its_maximum(tmp_path, now, monkeypatch):
    _priced(monkeypatch)
    with closing(Ledger(str(tmp_path / "l.db"))) as ledger:
        reservation = _reserve(ledger)
        failure = _account_failure(reservation, 402, "billing_error", None, "billing")
        cloud_usage_record.record_result(ledger, reservation, {key: value for key, value in failure.items()
                                                               if not key.startswith("failure_")})
        stored = json.loads(ledger.artifacts("cloud_usage_result")[0]["meta"])
        assert stored["cost_usd"] == str(reservation["max_cost_usd"])
        assert not cloud_usage_tally.usage_report(ledger)["pricing_unverified"]


def test_a_named_refusal_recorded_before_the_zero_rule_keeps_its_maximum(tmp_path, now, monkeypatch):
    """A row with the failure fields but written while every HTTP failure kept its maximum stays valid."""
    _priced(monkeypatch)
    with closing(Ledger(str(tmp_path / "l.db"))) as ledger:
        reservation = _reserve(ledger)
        cloud_usage_record.record_result(ledger, reservation,
                                         _account_failure(reservation, 402, "billing_error", None, "billing"))
        row = ledger.db.execute("SELECT artifact_id,meta FROM artifacts WHERE kind='cloud_usage_result'").fetchone()
        meta = {**json.loads(row["meta"]), "cost_usd": str(reservation["max_cost_usd"])}
        with ledger.db:
            ledger.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?", (json.dumps(meta), row["artifact_id"]))
        report = cloud_usage_tally.usage_report(ledger)
        assert not report["pricing_unverified"] and report["unresolved_requests"] == 1


@pytest.mark.parametrize("error_type,free", [("invalid_request_error", True), (None, False),
                                             (failure_scope.UNREADABLE, False)])
def test_an_openai_403_settles_at_zero_only_when_it_names_its_type(error_type, free):
    meta = {"usage": None, "http_class": "http_403", "error_kind": "auth_error", "failure_status": 403,
            "failure_type": error_type, "failure_code": None, "failure_scope": "account",
            "failure_cause": "permission"}
    assert failure_scope.unbilled_refusal("openai", meta) is free

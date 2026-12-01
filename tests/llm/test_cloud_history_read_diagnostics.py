"""History diagnostics retain the refusal, paid evidence and no-resend contract."""
from contextlib import closing
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

import cloud_client
import cloud_inference
import cloud_usage_record
from ledger import Ledger
from test_cloud_response_recovery import legacy_cloud_routes, paid as paid


_SECRET = "synthetic-private-detail"
_READS = {
    "recover_response": "FROM artifacts WHERE kind=? AND project_id=? AND message_id IS ? AND ",
    "request_send_block_reason": "FROM artifacts WHERE kind IN (?,?) AND project_id=?",
}


class ReadFailure:
    def __init__(self, db, phase, error):
        self.db, self.phase, self.error = db, phase, error
        self.failures = 0

    def __getattr__(self, name):
        return getattr(self.db, name)

    def execute(self, sql, *args, **kwargs):
        if _READS[self.phase] in sql:
            self.failures += 1
            raise self.error
        return self.db.execute(sql, *args, **kwargs)


class TransientReadFailure:
    """Fail the matching read exactly once, then let the fresh snapshot through."""

    def __init__(self, db, phase, error):
        self.db, self.phase, self.error = db, phase, error
        self.failures = 0

    def __getattr__(self, name):
        return getattr(self.db, name)

    def execute(self, sql, *args, **kwargs):
        if self.failures == 0 and _READS[self.phase] in sql:
            self.failures += 1
            raise self.error
        return self.db.execute(sql, *args, **kwargs)


def _ask(provider, prompt="synthetic prompt"):
    return provider(prompt, deadline=time.monotonic() + 60, max_tokens=100)


def _history(ledger):
    return [tuple(row) for row in ledger.db.execute("SELECT * FROM artifacts ORDER BY artifact_id")]


def _assert_refusal(provider, phase, prompt):
    with pytest.raises(cloud_client.CloudNotSent) as caught:
        _ask(provider, prompt)
    error = caught.value
    assert type(error) is cloud_client.CloudNotSent
    assert (error.kind, error.detail, error.retryable, error.status) == (
        "budget_exceeded", "cloud_unit_unresolved", False, 0)
    assert cloud_client.not_sent_reason(error) == "cloud_unit_unresolved"
    assert error.__cause__ is None and error.__suppress_context__
    # An unreadable history — in either phase — cannot prove no prior paid
    # send, so the unit stays possibly-sent/unresolved for both.
    assert provider.possibly_sent is True
    assert provider.unresolved is True
    assert not provider.completed_reservations and not provider.discarded
    assert provider.final_disposition is None


def _events(capsys):
    captured = capsys.readouterr()
    assert captured.out == ""
    assert _SECRET not in captured.out + captured.err
    records = [json.loads(line) for line in captured.err.splitlines()]
    for record in records:
        record.pop("pid")
        record.pop("ts")
    return records


@pytest.mark.parametrize("phase", _READS)
@pytest.mark.parametrize("existing_paid", [False, True])
@pytest.mark.parametrize("kind,code,name", [
    ("sqlite_error", sqlite3.SQLITE_BUSY, "SQLITE_BUSY"),
    ("sqlite_error", sqlite3.SQLITE_LOCKED, "SQLITE_LOCKED"),
    ("sqlite_error", sqlite3.SQLITE_INTERRUPT, "SQLITE_INTERRUPT"),
    ("sqlite_error", sqlite3.SQLITE_IOERR_READ, "SQLITE_IOERR_READ"),
    ("sqlite_error", None, None),
    ("value_error", None, None),
    ("type_error", None, None),
    ("key_error", None, None),
    ("cloud_error", None, None),
])
def test_read_failure_logs_only_the_rejecting_phase_without_send_or_history_change(
        paid, monkeypatch, capsys, phase, existing_paid, kind, code, name):
    path, _cfg, calls, locks, _state, unit, _restart = paid
    errors = {"sqlite_error": sqlite3.OperationalError, "value_error": ValueError,
              "type_error": TypeError, "key_error": KeyError, "cloud_error": cloud_client.CloudError}
    error = errors[kind](_SECRET)
    if code is not None:
        error.sqlite_errorcode, error.sqlite_errorname = code, name
    with closing(Ledger(path)) as ledger:
        if existing_paid:
            with legacy_cloud_routes():
                _ask(unit(ledger))
        before, sent, slots = _history(ledger), len(calls), len(locks)
        provider = unit(ledger, owner=_SECRET)
        provider.unit_key = _SECRET if not existing_paid else provider.unit_key
        proxy = ReadFailure(ledger.db, phase, error)
        with monkeypatch.context() as patch:
            patch.setattr(ledger, "db", proxy)
            _assert_refusal(provider, phase, "synthetic prompt" if phase == "recover_response" else _SECRET)
        # A transiently busy exact-answer read earns one fresh-snapshot retry on the
        # same connection before the same hold; every other failure classifies on
        # first read.
        assert proxy.failures == (2 if phase == "recover_response"
                                  and code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) else 1)
        assert len(calls) == sent and len(locks) == slots
        assert _history(ledger) == before
        assert not ledger.db.in_transaction
    expected = {"event": "cloud_history_read_error", "phase": phase, "error_category": kind}
    if kind == "sqlite_error":
        expected["sqlite_primary_code"] = code & 0xff if code is not None else "unknown"
    if kind == "value_error":
        expected["error_reason"] = "ValueError"
    if kind == "cloud_error":
        expected.update(error_kind="unknown", error_reason="unknown")
    assert _events(capsys) == [expected]


@pytest.mark.parametrize("phase", _READS)
@pytest.mark.parametrize("kind,detail,expected_kind,expected_reason", [
    ("budget_exceeded", "cloud_unit_unresolved", "budget_exceeded", "cloud_unit_unresolved"),
    ("pricing_unverified", "cloud_unit_unresolved", "pricing_unverified", "cloud_unit_unresolved"),
    ("contract_error", "cloud_profile_invalid", "contract_error", "cloud_profile_invalid"),
    (_SECRET, _SECRET, "unknown", "unknown"),
    (["budget_exceeded"], ["cloud_unit_unresolved"], "unknown", "unknown"),
    (type("PrivateCode", (str,), {})("budget_exceeded"),
     type("PrivateDetail", (str,), {})("cloud_unit_unresolved"), "unknown", "unknown"),
])
def test_cloud_history_reason_codes_are_fixed_and_never_format_private_text(
        capsys, phase, kind, detail, expected_kind, expected_reason):
    class PrivateError(cloud_client.CloudError):
        def __str__(self):
            pytest.fail("private exception formatted")

    cloud_inference._history_read_error(phase, PrivateError(kind, detail))
    assert _events(capsys) == [{"event": "cloud_history_read_error", "phase": phase,
                               "error_category": "cloud_error", "error_kind": expected_kind,
                               "error_reason": expected_reason}]


@pytest.mark.parametrize("code,name", [
    (True, "SQLITE_ERROR"), ("5", "SQLITE_BUSY"), (-1, "SQLITE_BUSY"),
    (sqlite3.SQLITE_BUSY | (127 << 8), "SQLITE_BUSY_UNKNOWN"),
    (sqlite3.SQLITE_BUSY, _SECRET), (sqlite3.SQLITE_BUSY, "SQLITE_LOCKED"),
])
def test_untrusted_sqlite_metadata_is_a_fixed_unknown(capsys, code, name):
    error = sqlite3.OperationalError(_SECRET)
    error.sqlite_errorcode, error.sqlite_errorname = code, name
    cloud_inference._history_read_error("recover_response", error)
    assert _events(capsys) == [{"event": "cloud_history_read_error", "phase": "recover_response",
                               "error_category": "sqlite_error", "sqlite_primary_code": "unknown"}]


@pytest.mark.parametrize("attribute", ["sqlite_errorcode", "sqlite_errorname"])
def test_unreadable_sqlite_metadata_and_private_class_are_not_formatted(capsys, attribute):
    def unreadable(_self):
        raise RuntimeError(_SECRET)

    def private_str(_self):
        pytest.fail("private exception formatted")

    private = type(_SECRET, (sqlite3.OperationalError,), {
        attribute: property(unreadable), "__str__": private_str})
    error = private(_SECRET)
    if attribute == "sqlite_errorname":
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    cloud_inference._history_read_error("request_send_block_reason", error)
    assert _events(capsys) == [{"event": "cloud_history_read_error", "phase": "request_send_block_reason",
                               "error_category": "sqlite_error", "sqlite_primary_code": "unknown"}]


@pytest.mark.parametrize("phase", [_SECRET, [_SECRET], type(_SECRET, (str,), {})("recover_response")])
def test_nonfixed_phase_is_never_logged(capsys, phase):
    cloud_inference._history_read_error(phase, ValueError(_SECRET))
    assert _events(capsys) == []


@pytest.mark.parametrize("detail", [
    "SyntheticSecret123", "合成の秘密", "synthetic_private_detail",
    "cloud_future_unknown", ["cloud_result_missing"],
])
def test_value_error_reason_is_a_fixed_whitelist(capsys, detail):
    cloud_inference._history_read_error("recover_response", ValueError(detail))
    assert _events(capsys) == [{"event": "cloud_history_read_error",
                               "phase": "recover_response", "error_category": "value_error",
                               "error_reason": "ValueError"}]


def test_value_error_subclass_is_not_formatted(capsys):
    class PrivateError(ValueError):
        def __str__(self):
            pytest.fail("private exception formatted")

    cloud_inference._history_read_error("recover_response", PrivateError("cloud_result_missing"))
    assert _events(capsys) == [{"event": "cloud_history_read_error",
                               "phase": "recover_response", "error_category": "value_error",
                               "error_reason": "ValueError"}]


@pytest.mark.parametrize("phase", _READS)
def test_log_failure_does_not_replace_safe_refusal_or_mutate_paid_history(paid, monkeypatch, capsys, phase):
    path, _cfg, calls, locks, _state, unit, _restart = paid
    def failed_log(*args, **kwargs):
        raise OSError(_SECRET)

    with closing(Ledger(path)) as ledger:
        with legacy_cloud_routes():
            _ask(unit(ledger))
        before, sent, slots = _history(ledger), len(calls), len(locks)
        provider = unit(ledger)
        with monkeypatch.context() as patch:
            patch.setattr(cloud_inference, "sys", SimpleNamespace(stderr=SimpleNamespace(write=failed_log)))
            patch.setattr(ledger, "db", ReadFailure(ledger.db, phase, sqlite3.OperationalError(_SECRET)))
            _assert_refusal(provider, phase, "synthetic prompt" if phase == "recover_response" else _SECRET)
        assert _history(ledger) == before and len(calls) == sent and len(locks) == slots
    assert _events(capsys) == []


def test_one_transient_busy_recover_read_retries_a_fresh_snapshot_and_reuses_the_paid_answer(
        paid, monkeypatch, capsys):
    """A locked database on the exact paid-answer read is often gone one snapshot
    later: a single bounded retry recovers the answer with zero reservation and
    zero POST instead of parking the unit unresolved."""
    path, _cfg, calls, locks, _state, unit, _restart = paid
    busy = sqlite3.OperationalError(_SECRET)
    busy.sqlite_errorcode, busy.sqlite_errorname = sqlite3.SQLITE_BUSY, "SQLITE_BUSY"
    with closing(Ledger(path)) as ledger:
        with legacy_cloud_routes():
            original = _ask(unit(ledger))
        before, sent, slots = _history(ledger), len(calls), len(locks)
        provider = unit(ledger)
        proxy = TransientReadFailure(ledger.db, "recover_response", busy)
        with monkeypatch.context() as patch:
            patch.setattr(ledger, "db", proxy)
            recovered = _ask(provider, "synthetic prompt")
        assert proxy.failures == 1
        assert recovered.pop("reused_response") is True and recovered == original
        assert provider.unresolved is False
        assert _history(ledger) == before and len(calls) == sent and len(locks) == slots
    assert _events(capsys) == []


def test_busy_read_failure_inside_an_owner_transaction_does_not_retry(paid, monkeypatch, capsys):
    """Inside an owner transaction a reread could share the transaction's stale
    snapshot, so the transient-lock retry stays off and the unit takes the hold."""
    path, _cfg, calls, locks, _state, unit, _restart = paid
    busy = sqlite3.OperationalError(_SECRET)
    busy.sqlite_errorcode, busy.sqlite_errorname = sqlite3.SQLITE_BUSY, "SQLITE_BUSY"
    with closing(Ledger(path)) as ledger:
        with legacy_cloud_routes():
            _ask(unit(ledger))
        before, sent, slots = _history(ledger), len(calls), len(locks)
        provider = unit(ledger)
        ledger.db.execute("BEGIN")
        proxy = TransientReadFailure(ledger.db, "recover_response", busy)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(ledger, "db", proxy)
                _assert_refusal(provider, "recover_response", "synthetic prompt")
            assert proxy.failures == 1
        finally:
            ledger.db.execute("ROLLBACK")
        assert _history(ledger) == before and len(calls) == sent and len(locks) == slots


@pytest.mark.parametrize("error_class,category", [(ValueError, "value_error"), (TypeError, "type_error"),
                                                (KeyError, "key_error")])
def test_paid_answer_proof_failure_remains_recoverable_without_resend(
        paid, monkeypatch, capsys, error_class, category):
    path, _cfg, calls, locks, _state, unit, _restart = paid
    with closing(Ledger(path)) as ledger:
        with legacy_cloud_routes():
            original = _ask(unit(ledger))
        before, sent, slots = _history(ledger), len(calls), len(locks)
        def failed_proof(*args, **kwargs):
            raise error_class(_SECRET)
        with monkeypatch.context() as patch:
            patch.setattr(cloud_usage_record, "_saved_answer", failed_proof)
            _assert_refusal(unit(ledger), "recover_response", "synthetic prompt")
        assert _history(ledger) == before and len(calls) == sent and len(locks) == slots
        recovered = _ask(unit(ledger))
        assert recovered.pop("reused_response") is True and recovered == original
        assert _history(ledger) == before and len(calls) == sent and len(locks) == slots
    expected = {"event": "cloud_history_read_error", "phase": "recover_response",
                "error_category": category}
    if error_class is ValueError:
        expected["error_reason"] = "ValueError"
    assert _events(capsys) == [expected]


@pytest.mark.parametrize("refusal,expected", [
    ("repeat_success", "repeat_success"), ("receipt_inconsistent", "receipt_inconsistent"),
    ("repeat_failed", "repeat_failed"), ("repeat_unsettled", "repeat_unsettled"), ("disposition", "disposition"),
    ("result_missing", "result_missing"),
    (_SECRET, "unknown"), (["repeat_success"], "unknown"),
    (type("PrivateRefusal", (str,), {})("repeat_success"), "unknown"),
])
def test_history_refusal_class_is_fixed_and_only_logged_when_set(capsys, refusal, expected):
    error = cloud_client.CloudError("budget_exceeded", "cloud_unit_unresolved")
    error.history_refusal = refusal
    cloud_inference._history_read_error("request_send_block_reason", error)
    assert _events(capsys) == [{"event": "cloud_history_read_error", "phase": "request_send_block_reason",
                               "error_category": "cloud_error", "error_kind": "budget_exceeded",
                               "error_reason": "cloud_unit_unresolved", "history_refusal": expected}]


def test_cloud_error_codes_are_named_and_free_text_is_not(capsys):
    """A refused send names its fixed policy codes so a stalled backlog is diagnosable."""
    cloud_inference._history_read_error("request_send_block_reason",
                                        cloud_client.CloudError("budget_exceeded", "cloud_unit_unresolved"))
    cloud_inference._history_read_error("request_send_block_reason",
                                        cloud_client.CloudError("budget_exceeded", _SECRET + " free text"))
    first, second = (json.loads(line) for line in capsys.readouterr().err.splitlines())
    assert (first["error_kind"], first["error_reason"]) == ("budget_exceeded", "cloud_unit_unresolved")
    assert second["error_reason"] == "unknown"
    assert _SECRET not in json.dumps(second)


def test_send_blocked_reason_is_recorded_as_a_fixed_code(capsys):
    cloud_inference._send_blocked("daily_cost_cap")
    cloud_inference._send_blocked(_SECRET)
    first, second = (json.loads(line) for line in capsys.readouterr().err.splitlines())
    assert first["event"] == "cloud_send_blocked" and first["reason"] == "daily_cost_cap"
    assert second["reason"] == "unknown"

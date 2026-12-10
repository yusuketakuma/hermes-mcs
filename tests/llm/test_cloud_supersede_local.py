"""Synthetic checks for recording a patient-context request as replaced by local work."""
from contextlib import closing
import hashlib
import json
import os

import pytest

import anthropic_client
import cloud_policy as policy
import cloud_request_guard
import cloud_usage_record
import cloud_usage_tally
import openai_client
from semantic_testkit import _ledger, _message, _patient

CFG = {"cloud_llm": {"mode": "on", "project_ids": [1], "provider": "anthropic"}}
OWNER = {"workday_id": "synthetic", "source_sig": "synthetic"}
BINDING = "b" * 64
STALE = 2 + cloud_request_guard.RESULT_STALE_MARGIN_S   # _reserve's attempt timeout plus the margin


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "pricing_valid", lambda *args, **kwargs: True)
    with closing(_ledger(tmp_path)) as db:
        _patient(db)
        db.save_messages([_message()])
        yield db


def _body(prompt):
    return anthropic_client.AnthropicClient("synthetic").body(prompt, 100, None)


def _reserve(ledger, prompt="synthetic prompt", *, unit="synthetic-unit", route="patient_context",
             binding=None, timeout=2):
    return policy.usage_reserver(ledger, CFG, route=route, project_id=1, message_id=1,
        unit_key=unit, owner=OWNER, input_binding=binding)(_body(prompt), timeout)


def _settle(ledger, reservation, status, error=None, usage=None, **extra):
    cloud_usage_record.record_result(ledger, reservation, {
        "model": reservation["model"], "request_fp": reservation["request_fp"], "usage": usage,
        "http_class": status, "request_id": None, "error_kind": error, **extra})


USAGE = {"input_tokens": 10, "output_tokens": 2}


def _factory(prompt="synthetic prompt", *, unit="synthetic-unit", route="patient_context", binding=None):
    body = _body(prompt)
    return lambda: (cloud_request_guard._request_identity(policy._cfg(CFG), body, route=route, project_id=1,
        unit_key=unit, message_id=1, owner=OWNER, selection=None, input_binding=binding), body)


def _supersede(ledger, *, now=None, **kwargs):
    route = kwargs.pop("route", "patient_context")
    unit = kwargs.pop("unit", "synthetic-unit")
    ledger.db.execute("BEGIN IMMEDIATE")
    try:
        written = cloud_request_guard.supersede_local_tx(ledger, route=route, project_id=1, message_id=1,
            unit_key=unit, request_factory=_factory(unit=unit, route=route, **kwargs), now=now)
    except BaseException:
        ledger.db.rollback()
        raise
    ledger.db.commit()
    return written


def _guard(ledger, *, allow=False, **kwargs):
    unit = kwargs.pop("unit", "synthetic-unit")
    return cloud_request_guard.guard_local_fallback(ledger, route="patient_context", project_id=1, message_id=1,
        unit_key=unit, request_factory=_factory(unit=unit, **kwargs), allow_supersede=allow)


def _refusal(call):
    with pytest.raises(anthropic_client.AnthropicError) as caught:
        call()
    assert (caught.value.kind, caught.value.detail) == ("budget_exceeded", "cloud_unit_unresolved")
    return caught.value


def _financial(ledger):
    return [tuple(row) for row in ledger.db.execute(
        "SELECT * FROM artifacts WHERE kind IN ('cloud_usage_reserve','cloud_usage_result') ORDER BY artifact_id")]


def _dispositions(ledger):
    return [json.loads(row["meta"]) for row in ledger.db.execute(
        "SELECT meta FROM artifacts WHERE kind='cloud_usage_disposition' ORDER BY artifact_id")]


def _created(ledger, reservation):
    return ledger.db.execute("SELECT created_at FROM artifacts WHERE kind='cloud_usage_reserve' "
                             "AND json_extract(meta,'$.reservation_id')=?",
                             (reservation["reservation_id"],)).fetchone()[0]


@pytest.mark.parametrize("history", [False, True])
def test_supersede_requires_caller_transaction(ledger, history):
    if history:
        _settle(ledger, _reserve(ledger), "timeout", "timeout")
    with pytest.raises(RuntimeError, match="^cloud_disposition_transaction_required$"):
        cloud_request_guard.supersede_local_tx(ledger, route="patient_context", project_id=1, message_id=1,
            unit_key="synthetic-unit", request_factory=_factory())
    assert _dispositions(ledger) == []


def test_supersede_rejects_other_routes(ledger, monkeypatch):
    monkeypatch.setattr(policy, "send_route", lambda route: True)
    _settle(ledger, _reserve(ledger, route="reextract"), "timeout", "timeout")
    with pytest.raises(ValueError, match="^cloud_supersede_route_invalid$"):
        _supersede(ledger, route="synthetic_route")
    with pytest.raises(ValueError, match="^cloud_supersede_scope_invalid$"):
        cloud_request_guard.guard_local_fallback(ledger, route="synthetic_route", project_id=1, message_id=1,
            unit_key="synthetic-unit", request_factory=_factory(route="reextract"), allow_supersede=True)
    # LP4: a reextract unit without a message (an attachment page) uses the
    # same replacement guard; semantic member units still require theirs.
    ledger.db.execute("BEGIN IMMEDIATE")
    assert cloud_request_guard.supersede_local_tx(ledger, route="reextract", project_id=1, message_id=None,
        unit_key="synthetic-unit", request_factory=_factory(route="reextract")) == []
    ledger.db.rollback()
    assert cloud_request_guard.guard_local_fallback(ledger, route="reextract", project_id=1, message_id=None,
        unit_key="synthetic-unit", request_factory=_factory(route="reextract"), allow_supersede=True) == []
    ledger.db.execute("BEGIN IMMEDIATE")
    with pytest.raises(ValueError, match="^cloud_supersede_route_invalid$"):
        cloud_request_guard.supersede_local_tx(ledger, route="semantic_backlog", project_id=1, message_id=None,
            unit_key="synthetic-unit", request_factory=_factory(route="semantic_backlog"))
    ledger.db.rollback()
    candidate, body = _factory()()
    for kwargs in ({"local_fallback": False, "supersede": []}, {"local_fallback": True, "supersede": ()}):
        with pytest.raises(ValueError, match="^cloud_supersede_scope_invalid$"):
            cloud_request_guard._guard_repeated_request(ledger, candidate, current_body=body, **kwargs)
    strict, body = _factory(route="reextract")()
    with pytest.raises(ValueError, match="^cloud_supersede_scope_invalid$"):   # no reason map
        cloud_request_guard._guard_repeated_request(ledger, strict, current_body=body, local_fallback=True, supersede=[])
    assert _dispositions(ledger) == []


@pytest.mark.parametrize("status,error,usage,blocks_before", [
    ("timeout", "timeout", None, True),                # repeat_unsettled
    ("http_200", None, USAGE, True),                   # repeat_success
    ("http_200", "contract_error", USAGE, True),       # repeat_failed: resend is send-path only
])
def test_supersede_appends_one_row_per_verified_same_request_and_changes_no_receipt(
        ledger, status, error, usage, blocks_before):
    rejected = _reserve(ledger)
    _settle(ledger, rejected, "http_429", "rate_limited")          # a confirmed rejection: no row
    paid = _reserve(ledger)
    _settle(ledger, paid, status, error, usage)
    other = _reserve(ledger, unit="synthetic-other", prompt="synthetic other")
    _settle(ledger, other, "timeout", "timeout")
    before, report = _financial(ledger), cloud_usage_tally.usage_report(ledger)
    total = cloud_usage_tally._tally(ledger).total
    if blocks_before:
        _refusal(lambda: _guard(ledger))
    else:
        _guard(ledger)
    written = _supersede(ledger)
    assert len(written) == 1 and _dispositions(ledger) == [
        {**policy._receipt_binding(paid), "disposition": "superseded_local"}]
    assert _financial(ledger) == before and cloud_usage_tally.usage_report(ledger) == report
    assert cloud_usage_tally._tally(ledger).total == total
    _guard(ledger)                       # the strict local guard now passes
    _guard(ledger, allow=True)
    assert _supersede(ledger) == [] and len(_dispositions(ledger)) == 1   # first disposition wins
    # the request itself is never sent again
    refused = _refusal(lambda: policy.request_send_block_reason(ledger, CFG, _body("synthetic prompt"),
        route="patient_context", project_id=1, unit_key="synthetic-unit", message_id=1, owner=OWNER))
    assert refused.history_refusal == "disposition" and refused.history_superseded is True
    _refusal(lambda: _reserve(ledger))
    # another unit's history is untouched
    _refusal(lambda: _guard(ledger, unit="synthetic-other", prompt="synthetic other"))
    assert _financial(ledger) == before


def test_plain_local_guard_never_passes_a_settled_failure_without_disposition(ledger):
    """allow_supersede=False writes nothing, so a settled paid failure must not pass
    silently: local substitution stays refused and the send path owns the resend."""
    paid = _reserve(ledger)
    _settle(ledger, paid, "http_200", "contract_error", usage=USAGE)
    refused = _refusal(lambda: _guard(ledger))
    assert refused.history_refusal == "repeat_failed"
    assert _dispositions(ledger) == []
    written = _supersede(ledger)
    assert len(written) == 1 and _dispositions(ledger)[0]["disposition"] == "superseded_local"


def test_a_young_missing_result_is_never_superseded(ledger):
    young = _reserve(ledger)
    refused = _refusal(lambda: _supersede(ledger, now=_created(ledger, young) + 1))
    assert refused.history_refusal == "result_missing" and refused.history_stale is False
    _refusal(lambda: _guard(ledger, allow=True))
    assert _dispositions(ledger) == []


def test_a_legacy_unproven_request_is_never_superseded(ledger):
    paid = _reserve(ledger)
    _settle(ledger, paid, "http_200", usage=USAGE)
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET meta=json_remove(meta,'$.logical_request_fp') "
                          "WHERE kind IN ('cloud_usage_reserve','cloud_usage_result')")
    before = _financial(ledger)
    assert _refusal(lambda: _supersede(ledger)).history_refusal == "repeat_success"
    assert _refusal(lambda: _guard(ledger, allow=True)).history_refusal == "repeat_success"
    assert _dispositions(ledger) == [] and _financial(ledger) == before


def test_an_inconsistent_receipt_is_never_superseded(ledger):
    _reserve(ledger)
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET meta=? WHERE kind='cloud_usage_reserve'",
                          ('{"unit_key":"other","unit_key":"synthetic-unit"}',))
    assert _refusal(lambda: _supersede(ledger)).history_refusal == "receipt_inconsistent"
    assert _dispositions(ledger) == []


@pytest.mark.parametrize("value", ["synthetic_unknown", ["superseded_local"], None])
def test_an_unknown_disposition_value_blocks_every_mode(ledger, value):
    paid = _reserve(ledger)
    _settle(ledger, paid, "timeout", "timeout")
    ledger.artifact_add("cloud_usage_disposition", "{}", project_id=1, message_id=1, model=paid["model"],
                        meta={**policy._receipt_binding(paid), "disposition": value})
    for call in (lambda: _guard(ledger), lambda: _guard(ledger, allow=True), lambda: _supersede(ledger),
                 lambda: _reserve(ledger)):
        assert _refusal(call).history_refusal == "disposition"
    assert len(_dispositions(ledger)) == 1


@pytest.mark.parametrize("timeout,stored", [(2, None), (2, 0), (2, 601), (2, "2"), (2, True)])
def test_stale_missing_result_is_superseded_only_past_the_threshold(ledger, timeout, stored):
    reservation = _reserve(ledger, timeout=timeout)
    if stored is not None:
        reservation = dict(reservation, timeout_seconds=stored)
        with ledger.db:
            ledger.db.execute("UPDATE artifacts SET meta=? WHERE kind='cloud_usage_reserve'",
                              (json.dumps(reservation),))
    wait = (timeout if stored is None else 600) + cloud_request_guard.RESULT_STALE_MARGIN_S
    created = _created(ledger, reservation)
    refused = _refusal(lambda: _supersede(ledger, now=created + wait - 1))
    assert refused.history_refusal == "result_missing" and refused.history_stale is False
    assert _dispositions(ledger) == []
    assert len(_supersede(ledger, now=created + wait)) == 1
    assert [row["disposition"] for row in _dispositions(ledger)] == ["superseded_local"]
    _guard(ledger)


def test_allow_mode_reads_the_stale_clock_from_cloud_policy(ledger, monkeypatch):
    reservation = _reserve(ledger)
    created = _created(ledger, reservation)
    monkeypatch.setattr(policy.time, "time", lambda: created + STALE - 1)
    refused = _refusal(lambda: _guard(ledger, allow=True))
    assert refused.history_stale is False
    monkeypatch.setattr(policy.time, "time", lambda: created + STALE)
    _guard(ledger, allow=True)                       # a stale missing result is a supersede target
    assert _refusal(lambda: _guard(ledger)).history_stale is True   # the strict guard still holds it
    assert _dispositions(ledger) == []               # allow mode writes nothing


def test_late_result_after_supersede_settles_but_is_never_adopted(ledger):
    reservation = _reserve(ledger, binding=BINDING)
    created = _created(ledger, reservation)
    assert len(_supersede(ledger, binding=BINDING, now=created + STALE)) == 1
    text = '{"synthetic": true}'
    _settle(ledger, reservation, "http_200", usage=USAGE,
            answer_text_sha256_v1=hashlib.sha256(text.encode()).hexdigest(), answer_finish_reason_v1="stop")
    assert len(ledger.artifacts("cloud_usage_result")) == 1
    aid = ledger.db.execute("SELECT artifact_id FROM artifacts WHERE kind='cloud_usage_reserve'").fetchone()[0]
    with pytest.raises(ValueError, match="^cloud_receipt_invalid$"):
        policy.reservation_evidence_batch(ledger.db, [aid])
    with pytest.raises(ValueError, match="^cloud_result_superseded$"):
        cloud_usage_record.recover_response(ledger, route="patient_context", project_id=1, message_id=1,
            unit_key="synthetic-unit", input_binding=BINDING, request_fp=reservation["request_fp"])
    assert _refusal(lambda: _reserve(ledger, binding=BINDING)).history_refusal == "disposition"
    _guard(ledger, binding=BINDING)                  # local work stays allowed


def test_a_missing_superseded_result_recovers_as_superseded(ledger):
    reservation = _reserve(ledger, binding=BINDING)
    _supersede(ledger, binding=BINDING, now=_created(ledger, reservation) + STALE)
    with pytest.raises(ValueError, match="^cloud_result_superseded$"):
        cloud_usage_record.recover_response(ledger, route="patient_context", project_id=1, message_id=1,
            unit_key="synthetic-unit", input_binding=BINDING, request_fp=reservation["request_fp"])


def test_discard_after_superseded_local_writes_nothing(ledger):
    reservation = _reserve(ledger)
    _settle(ledger, reservation, "timeout", "timeout")
    [first] = _supersede(ledger)
    for reason in ("discarded_scope", "discarded_workday", "superseded_local"):
        ledger.db.execute("BEGIN IMMEDIATE")
        assert cloud_usage_record.record_disposition_tx(ledger, reservation, reason) == first
        ledger.db.commit()
    assert [row["disposition"] for row in _dispositions(ledger)] == ["superseded_local"]


def test_a_discarded_row_is_never_replaced_by_superseded_local(ledger):
    reservation = _reserve(ledger)
    _settle(ledger, reservation, "timeout", "timeout")
    ledger.db.execute("BEGIN IMMEDIATE")
    cloud_usage_record.record_disposition_tx(ledger, reservation, "discarded_scope")
    ledger.db.commit()
    ledger.db.execute("BEGIN IMMEDIATE")
    with pytest.raises(anthropic_client.AnthropicError, match="^pricing_unverified$") as caught:
        cloud_usage_record.record_disposition_tx(ledger, reservation, "superseded_local")
    ledger.db.rollback()
    assert caught.value.detail == "disposition_conflict"
    assert [row["disposition"] for row in _dispositions(ledger)] == ["discarded_scope"]


@pytest.mark.parametrize("inline", [False, True])
def test_allow_mode_passes_discarded_without_writing(ledger, inline):
    reservation = _reserve(ledger)
    if inline:
        _settle(ledger, reservation, "http_200", usage=USAGE, disposition="discarded_scope")
    else:
        _settle(ledger, reservation, "http_200", usage=USAGE)
        ledger.db.execute("BEGIN IMMEDIATE")
        cloud_usage_record.record_disposition_tx(ledger, reservation, "discarded_workday")
        ledger.db.commit()
    before = [tuple(row) for row in ledger.db.execute("SELECT * FROM artifacts ORDER BY artifact_id")]
    assert _refusal(lambda: _guard(ledger)).history_refusal == "disposition"      # strict: unchanged
    _guard(ledger, allow=True)
    assert _supersede(ledger) == []
    assert _refusal(lambda: _reserve(ledger)).history_refusal == "disposition"    # never resent
    assert [tuple(row) for row in ledger.db.execute("SELECT * FROM artifacts ORDER BY artifact_id")] == before


@pytest.mark.parametrize("status,error,usage,expected", [
    ("timeout", "timeout", None, "repeat_unsettled"),
    ("http_200", None, USAGE, "repeat_success"),
    (None, None, None, "result_missing"),
    ("disposition", "discarded_scope", None, "disposition"),
    ("disposition", "superseded_local", None, "disposition"),
    ("disposition", ["discarded_scope"], None, "disposition"),     # a malformed value (review S-1)
    ("disposition", {"kind": "discarded_scope"}, None, "disposition"),
    ("inconsistent", None, None, "receipt_inconsistent"),
])
def test_default_guard_path_is_unchanged(ledger, status, error, usage, expected):
    reservation = _reserve(ledger)
    if status == "disposition":
        _settle(ledger, reservation, "timeout", "timeout")
        ledger.artifact_add("cloud_usage_disposition", "{}", project_id=1, message_id=1,
                            model=reservation["model"],
                            meta={**policy._receipt_binding(reservation), "disposition": error})
    elif status == "inconsistent":
        with ledger.db:
            ledger.db.execute("UPDATE artifacts SET meta=? WHERE kind='cloud_usage_reserve'",
                              ('{"unit_key":"other","unit_key":"synthetic-unit"}',))
    elif status is not None:
        _settle(ledger, reservation, status, error, usage)
    before = [tuple(row) for row in ledger.db.execute("SELECT * FROM artifacts ORDER BY artifact_id")]
    if expected == "repeat_unsettled":
        # Bounded retry contract (owner 2026-11-26): a settled uncertain failure no longer
        # blocks the unit — the next send is a new billed attempt, so reserving succeeds
        # and the block check reports nothing. Every further state keeps refusing below.
        block = policy.request_send_block_reason(ledger, CFG, _body("synthetic prompt"),
            route="patient_context", project_id=1, unit_key="synthetic-unit", message_id=1, owner=OWNER)
        assert block is None
        reservation = _reserve(ledger)
        assert isinstance(reservation, dict)
        after = [tuple(row) for row in ledger.db.execute("SELECT * FROM artifacts ORDER BY artifact_id")]
        assert after[:-1] == before and after[-1][1] == "cloud_usage_reserve"
        return
    send = _refusal(lambda: _reserve(ledger))
    check = _refusal(lambda: policy.request_send_block_reason(ledger, CFG, _body("synthetic prompt"),
        route="patient_context", project_id=1, unit_key="synthetic-unit", message_id=1, owner=OWNER))
    assert send.history_refusal == check.history_refusal == expected
    assert not hasattr(send, "history_stale") and not hasattr(check, "history_stale")   # no clock read
    if expected in ("disposition", "receipt_inconsistent") and error != "superseded_local":
        assert _refusal(lambda: _guard(ledger)).history_refusal == expected
    assert [tuple(row) for row in ledger.db.execute("SELECT * FROM artifacts ORDER BY artifact_id")] == before


def test_default_guard_path_allows_resend_after_a_settled_failure(ledger):
    reservation = _reserve(ledger)
    _settle(ledger, reservation, "http_200", "contract_error", USAGE)   # repeat_failed
    _reserve(ledger)                                                  # a new billed attempt
    kinds = [row[0] for row in ledger.db.execute(
        "SELECT kind FROM artifacts ORDER BY artifact_id")]
    assert kinds.count("cloud_usage_reserve") == 2
    # The resent attempt is still unsettled: a further send stays refused until it settles.
    assert _refusal(lambda: _reserve(ledger)).history_refusal == 'result_missing'
    # The plain local guard refuses earlier, at the settled failure itself.
    assert _refusal(lambda: _guard(ledger)).history_refusal == 'repeat_failed'


def test_allow_guard_names_what_is_left_to_record_until_the_supersede_ran(ledger):
    assert _guard(ledger) == [] and _guard(ledger, allow=True) == []   # no history
    first = _reserve(ledger)
    _settle(ledger, first, "http_200", None, USAGE)
    rejected = _reserve(ledger, "another synthetic prompt")
    _settle(ledger, rejected, "http_404", "contract_error")
    before = [tuple(row) for row in ledger.db.execute("SELECT * FROM artifacts ORDER BY artifact_id")]
    # The check writes nothing and names the request a supersede would still record.
    assert _guard(ledger, allow=True) == [first["reservation_id"]]
    assert _guard(ledger, prompt="another synthetic prompt", allow=True) == []
    assert [tuple(row) for row in ledger.db.execute("SELECT * FROM artifacts ORDER BY artifact_id")] == before
    assert len(_supersede(ledger)) == 1
    assert _guard(ledger, allow=True) == [] and _guard(ledger) == []


def test_unit_reserved_is_conservative_on_unreadable_meta(ledger):
    def reserved(unit="synthetic-unit", message_id=1, route="patient_context"):
        return cloud_request_guard.unit_reserved(ledger, route=route, project_id=1, message_id=message_id, unit_key=unit)
    assert reserved() is False
    _reserve(ledger)
    assert reserved() is True
    assert reserved(unit="synthetic-other") is False and reserved(message_id=None) is False
    assert reserved(route="reextract") is False
    ledger.artifact_add("cloud_usage_reserve", "{}", project_id=1, message_id=None, model="synthetic",
                        meta={"route": "patient_context", "unit_key": "synthetic-unit"})
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET meta='{not json' WHERE kind='cloud_usage_reserve' "
                          "AND message_id IS NULL")
    assert reserved(message_id=None) is True and reserved(unit="synthetic-other", message_id=None) is True
    assert reserved(unit="synthetic-other") is False


def test_unit_reserved_can_be_bound_to_the_input_the_reservation_was_made_for(ledger):
    def reserved(signature, message_id=1):
        return cloud_request_guard.unit_reserved(ledger, route="patient_context", project_id=1, message_id=message_id,
                                                 unit_key="synthetic-unit", source_sig=signature)
    _reserve(ledger)
    # The unit key outlives its input: only the reservation's own input counts.
    assert reserved(OWNER["source_sig"]) is True and reserved("b" * 64) is False
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET meta=json_remove(meta,'$.owner') WHERE kind='cloud_usage_reserve'")
    assert reserved(OWNER["source_sig"]) is False
    ledger.artifact_add("cloud_usage_reserve", "{}", project_id=1, message_id=None, model="synthetic", meta={})
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET meta='{not json' WHERE kind='cloud_usage_reserve' "
                          "AND message_id IS NULL")
    assert reserved("b" * 64, message_id=None) is True   # an unreadable row still counts


def _sent(ledger, unit="synthetic-unit"):
    return cloud_request_guard.unit_reserved(ledger, route="patient_context", project_id=1, message_id=1,
                                             unit_key=unit, source_sig=OWNER["source_sig"], sent_only=True)


def _any(ledger, unit="synthetic-unit"):
    return cloud_request_guard.unit_reserved(ledger, route="patient_context", project_id=1, message_id=1,
                                             unit_key=unit, source_sig=OWNER["source_sig"])


def test_request_proven_never_sent_is_left_out_only_when_asked(ledger):
    assert _sent(ledger) is False
    unsent = _reserve(ledger)
    # Until its result is stored, the request may have been sent.
    assert _sent(ledger) is True
    _settle(ledger, unsent, "not_sent", "transport")
    before = _financial(ledger)
    assert _sent(ledger) is False and _any(ledger) is True
    assert _financial(ledger) == before and _dispositions(ledger) == []
    # One request that left is enough, whatever the rows around it say.
    _settle(ledger, _reserve(ledger, "another synthetic prompt"), "not_sent", "transport")
    assert _sent(ledger) is False
    _reserve(ledger, "a third synthetic prompt")
    assert _sent(ledger) is True


@pytest.mark.parametrize("status,error,usage", [
    ("http_200", None, USAGE), ("http_429", "rate_limited", None), ("http_503", "overloaded_error", None),
    ("timeout", "timeout", None)])
def test_request_that_reached_the_provider_or_may_have_still_counts(ledger, status, error, usage):
    _settle(ledger, _reserve(ledger), status, error, usage)
    assert _sent(ledger) is True


@pytest.mark.parametrize("fault", ["disposition", "second_result", "result_unreadable", "result_unbound",
                                   "reservation_repeated", "reservation_invalid"])
def test_never_sent_request_counts_unless_its_rows_prove_it(ledger, fault):
    reservation = _reserve(ledger)
    _settle(ledger, reservation, "not_sent", "transport")
    assert _sent(ledger) is False
    result = "kind='cloud_usage_result'"
    if fault == "disposition":
        ledger.db.execute("BEGIN IMMEDIATE")
        cloud_usage_record.record_disposition_tx(ledger, reservation, "discarded_workday")
        ledger.db.commit()
    elif fault == "second_result":
        with ledger.db:
            ledger.db.execute("INSERT INTO artifacts(kind,project_id,message_id,model,content,meta,created_at) "
                              f"SELECT kind,project_id,message_id,model,content,meta,created_at FROM artifacts WHERE {result}")
    elif fault == "result_unreadable":
        with ledger.db:
            ledger.db.execute(f"UPDATE artifacts SET meta=meta||'x' WHERE {result}")
    elif fault == "result_unbound":
        with ledger.db:
            ledger.db.execute(f"UPDATE artifacts SET meta=json_set(meta,'$.request_fp',?) WHERE {result}", ("0" * 64,))
    elif fault == "reservation_repeated":
        with ledger.db:
            ledger.db.execute("INSERT INTO artifacts(kind,project_id,message_id,model,content,meta,created_at) "
                              "SELECT kind,project_id,message_id,model,content,json_set(meta,'$.unit_key','synthetic-other'),"
                              "created_at FROM artifacts WHERE kind='cloud_usage_reserve'")
    else:
        with ledger.db:
            ledger.db.execute("UPDATE artifacts SET meta=json_set(meta,'$.max_cost_usd','0') "
                              "WHERE kind='cloud_usage_reserve'")
    assert _sent(ledger) is True and _any(ledger) is True


def test_terminal_loss_code_only_proves_absence_or_expiry(tmp_path):
    root = str(tmp_path)
    cfg = {"cloud_llm": {"mode": "on", "provider": "anthropic", "project_ids": [1]}}
    assert cloud_request_guard.terminal_loss_code(cfg, root=root) == "env_file_missing"
    env = tmp_path / ".env"
    env.write_text("OTHER=1\n")
    os.chmod(env, 0o600)
    assert cloud_request_guard.terminal_loss_code(cfg, root=root) == "key_missing"
    env.write_text(f"{anthropic_client.KEY_ENV}=synthetic-key\n")
    assert cloud_request_guard.terminal_loss_code(cfg, root=root) is None
    os.chmod(env, 0o644)
    assert cloud_request_guard.terminal_loss_code(cfg, root=root) is None, "an unreadable-for-policy file is not proof of loss"
    expired = {"cloud_llm": {**cfg["cloud_llm"], "until": "2000-01-01T00:00:00+00:00"}}
    assert cloud_request_guard.terminal_loss_code(expired, root=root) == "expired"


def test_selected_key_problem_names_the_fixed_code(tmp_path):
    root = str(tmp_path)
    cfg = {"cloud_llm": {"mode": "on", "provider": "anthropic", "project_ids": [1]}}
    assert policy.selected_key_problem(root, cfg) == "env_file_missing"
    env = tmp_path / ".env"
    env.write_text("OTHER=1\n")
    os.chmod(env, 0o600)
    assert policy.selected_key_problem(root, cfg) == "key_missing"
    env.write_text(f"{anthropic_client.KEY_ENV}=synthetic-key\n")
    assert policy.selected_key_problem(root, cfg) is None
    os.chmod(env, 0o644)
    assert policy.selected_key_problem(root, cfg) == "env_file_mode_not_0600"


DAY = 86400


def _age(ledger, days):
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET created_at=created_at-? "
                          "WHERE kind IN ('cloud_usage_reserve','cloud_usage_result')", (days * DAY,))


@pytest.mark.parametrize("days", [61, 63, 70])
def test_an_old_paid_request_is_replaced_like_a_recent_one(ledger, days):
    # maintenance keeps receipts a current patient context still cites past the 62-day prune
    paid = _reserve(ledger)
    _settle(ledger, paid, "http_200", usage=USAGE)
    _age(ledger, days)
    before = _financial(ledger)
    _refusal(lambda: _guard(ledger))
    _guard(ledger, allow=True)
    [first] = _supersede(ledger)
    assert _dispositions(ledger) == [{**policy._receipt_binding(paid), "disposition": "superseded_local"}]
    _guard(ledger)
    _guard(ledger, allow=True)
    assert _supersede(ledger) == []
    for reason in ("discarded_scope", "discarded_workday", "superseded_local"):
        ledger.db.execute("BEGIN IMMEDIATE")
        assert cloud_usage_record.record_disposition_tx(ledger, paid, reason) == first
        ledger.db.commit()
    assert len(_dispositions(ledger)) == 1 and _financial(ledger) == before
    _guard(ledger)


def test_an_old_discard_still_needs_a_retained_reservation(ledger):
    # the discard path itself is unchanged: an unretained reservation is not found
    paid = _reserve(ledger)
    _settle(ledger, paid, "timeout", "timeout")
    _age(ledger, 63)
    ledger.db.execute("BEGIN IMMEDIATE")
    with pytest.raises(anthropic_client.AnthropicError, match="^pricing_unverified$") as caught:
        cloud_usage_record.record_disposition_tx(ledger, paid, "discarded_scope")
    ledger.db.rollback()
    assert caught.value.detail == "reservation_missing" and _dispositions(ledger) == []


def test_supersede_replaces_only_this_units_own_requests(ledger):
    paid = _reserve(ledger, unit="synthetic-a")
    _settle(ledger, paid, "http_200", usage=USAGE)
    # another unit key with the same prompt is the same request: it is never sent, never replaced
    assert _refusal(lambda: _guard(ledger, allow=True, unit="synthetic-b")).history_refusal == "repeat_success"
    assert _refusal(lambda: _supersede(ledger, unit="synthetic-b")).history_refusal == "repeat_success"
    assert _dispositions(ledger) == []
    assert len(_supersede(ledger, unit="synthetic-a")) == 1
    assert [row["unit_key"] for row in _dispositions(ledger)] == ["synthetic-a"]
    _guard(ledger, unit="synthetic-b")             # the replaced request no longer holds either


def test_a_legacy_unproven_missing_result_is_never_superseded(ledger):
    reservation = _reserve(ledger)
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET meta=json_remove(meta,'$.logical_request_fp') "
                          "WHERE kind='cloud_usage_reserve'")
    past = _created(ledger, reservation) + STALE + 3600
    refused = _refusal(lambda: _supersede(ledger, now=past))
    assert refused.history_refusal == "result_missing" and refused.history_stale is True
    assert _dispositions(ledger) == []


def test_a_legacy_unproven_missing_result_holds_allow_mode(ledger, monkeypatch):
    reservation = _reserve(ledger)
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET meta=json_remove(meta,'$.logical_request_fp') "
                          "WHERE kind='cloud_usage_reserve'")
    monkeypatch.setattr(policy.time, "time", lambda: _created(ledger, reservation) + STALE + 3600)
    assert _refusal(lambda: _guard(ledger, allow=True)).history_refusal == "result_missing"


def test_an_invalid_tally_refuses_without_writing(ledger):
    paid = _reserve(ledger)
    _settle(ledger, paid, "timeout", "timeout")
    # an orphan result elsewhere leaves the month's totals unverifiable
    ledger.artifact_add("cloud_usage_result", "{}", project_id=1, message_id=None, model=paid["model"],
                        meta={**policy._receipt_binding(paid), "reservation_id": "f" * 32,
                              "http_class": "timeout", "error_kind": "timeout", "usage": None,
                              "cost_usd": paid["max_cost_usd"], "route": "patient_context",
                              "unit_key": "synthetic-elsewhere"})
    assert cloud_usage_tally._tally(ledger).invalid
    for call in (lambda: _supersede(ledger), lambda: _guard(ledger, allow=True)):
        with pytest.raises(anthropic_client.AnthropicError) as caught:
            call()
        assert (caught.value.kind, caught.value.detail) == ("budget_exceeded", "cloud_unit_unresolved")
    assert _dispositions(ledger) == []


@pytest.mark.parametrize("value", ["synthetic", "superseded_local", ["discarded_scope"]])
def test_a_malformed_inline_disposition_blocks_allow_mode(ledger, value):
    reservation = _reserve(ledger)
    _settle(ledger, reservation, "http_200", usage=USAGE, disposition="discarded_scope")
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET meta=json_set(meta,'$.disposition',json(?)) "
                          "WHERE kind='cloud_usage_result'", (json.dumps(value),))
    before = _financial(ledger)
    for call in (lambda: _guard(ledger, allow=True), lambda: _supersede(ledger)):
        assert _refusal(call).history_refusal in ("disposition", "receipt_inconsistent")
    assert _dispositions(ledger) == [] and _financial(ledger) == before


def test_a_write_failure_after_an_earlier_target_leaves_no_row(ledger):
    first = _reserve(ledger)
    _settle(ledger, first, "timeout", "timeout")
    # a second reservation of the same request (synthetic copy) whose disposition sits under another message
    second = {**first, "reservation_id": "e" * 32}
    ledger.artifact_add("cloud_usage_reserve", "{}", project_id=1, message_id=1, model=first["model"], meta=second)
    _settle(ledger, second, "timeout", "timeout")
    ledger.artifact_add("cloud_usage_disposition", "{}", project_id=1, message_id=None, model=first["model"],
                        meta={**policy._receipt_binding(second), "disposition": "discarded_scope"})
    before = [tuple(row) for row in ledger.db.execute("SELECT * FROM artifacts ORDER BY artifact_id")]
    ledger.db.execute("BEGIN IMMEDIATE")
    with pytest.raises(anthropic_client.AnthropicError) as caught:
        cloud_request_guard.supersede_local_tx(ledger, route="patient_context", project_id=1, message_id=1,
            unit_key="synthetic-unit", request_factory=_factory())
    assert caught.value.detail == "disposition_conflict"
    ledger.db.commit()          # even a caller that commits anyway keeps no partial replacement
    assert [tuple(row) for row in ledger.db.execute("SELECT * FROM artifacts ORDER BY artifact_id")] == before


@pytest.mark.parametrize('status,extra', [
    ('http_400', {'failure_status': 400, 'failure_type': 'invalid_request_error', 'failure_code': None,
                  'failure_scope': 'account', 'failure_cause': 'usage_limit'}),
    ('http_429', {'failure_status': 429, 'failure_type': 'rate_limit_error',
                  'failure_code': 'enforced_spend_limit_reached', 'failure_scope': 'account',
                  'failure_cause': 'spend_limit'})])
def test_a_verified_anthropic_payment_limit_lets_the_unit_go_local(ledger, status, extra):
    """A strictly verified account limit is a confirmed rejection: the local
    fallback guard passes it through the real request factory and writes nothing."""
    reservation = _reserve(ledger)
    _settle(ledger, reservation, status, 'payment_required', **extra)
    assert _guard(ledger) == []
    assert len(_financial(ledger)) == 2 and not _dispositions(ledger)


def test_an_unmarked_anthropic_payment_receipt_still_blocks_local_fallback(ledger):
    reservation = _reserve(ledger)
    _settle(ledger, reservation, 'http_429', 'payment_required')
    _refusal(lambda: _guard(ledger))
    assert len(_financial(ledger)) == 2 and not _dispositions(ledger)


# ---------- semantic_backlog / reextract: only a request that is never sent again ----------

STRICT_ROUTES = ["semantic_backlog", "reextract"]


@pytest.fixture
def strict(monkeypatch):
    monkeypatch.setattr(policy, "send_route", lambda route: True)


def _send_refusal(ledger, route, prompt="synthetic prompt", unit="synthetic-unit", max_tokens=100):
    body = anthropic_client.AnthropicClient("synthetic").body(prompt, max_tokens, None)
    return _refusal(lambda: policy.request_send_block_reason(ledger, CFG, body, route=route,
        project_id=1, unit_key=unit, message_id=1, owner=OWNER))


def _reasons(ledger):
    return [(row["disposition"], row.get("supersede_reason")) for row in _dispositions(ledger)]


def _guard_route(ledger, route, *, allow=False, **kwargs):
    unit = kwargs.pop("unit", "synthetic-unit")
    return cloud_request_guard.guard_local_fallback(ledger, route=route, project_id=1, message_id=1,
        unit_key=unit, request_factory=_factory(unit=unit, route=route, **kwargs), allow_supersede=allow)


@pytest.mark.parametrize("route", STRICT_ROUTES)
def test_strict_stale_missing_result_is_ended_with_its_reason(ledger, strict, route):
    reservation = _reserve(ledger, route=route)
    created = _created(ledger, reservation)
    before = _financial(ledger)
    refused = _refusal(lambda: _supersede(ledger, route=route, now=created + STALE - 1))
    assert refused.history_refusal == "result_missing" and refused.history_stale is False
    assert _dispositions(ledger) == []
    assert len(_supersede(ledger, route=route, now=created + STALE)) == 1
    assert _dispositions(ledger) == [{**policy._receipt_binding(reservation), "disposition": "superseded_local",
                                      "supersede_reason": "result_missing_stale"}]
    assert _financial(ledger) == before
    # no new paid send: the same request stays refused, as the disposition it now is
    refused = _send_refusal(ledger, route)
    assert refused.history_refusal == "disposition" and refused.history_superseded is True
    assert _guard_route(ledger, route) == [] and _guard_route(ledger, route, allow=True) == []
    assert _supersede(ledger, route=route, now=created + STALE) == []        # ended once


@pytest.mark.parametrize("route", STRICT_ROUTES)
@pytest.mark.parametrize("status,error,extra", [
    ("http_400", "contract_error", {}),                                  # a 4xx is never resent
    ("http_200", "contract_error", {"usage": USAGE, "contract_error_detail": "refusal"}),
])
def test_strict_failure_the_send_path_never_resends_is_ended(ledger, strict, route, status, error, extra):
    reservation = _reserve(ledger, route=route)
    _settle(ledger, reservation, status, error, **extra)
    assert _send_refusal(ledger, route).history_refusal in ("repeat_failed", "repeat_unsettled")
    created = _created(ledger, reservation)
    if status == "http_400":
        # charged at its maximum and never settled: only the age rule ends it
        refused = _refusal(lambda: _supersede(ledger, route=route, now=created + STALE - 1))
        assert refused.history_refusal == "repeat_unsettled" and _dispositions(ledger) == []
    assert len(_supersede(ledger, route=route, now=created + STALE)) == 1
    assert _reasons(ledger) == [("superseded_local", "resend_refused")]
    assert _send_refusal(ledger, route).history_refusal == "disposition"


@pytest.mark.parametrize("route", STRICT_ROUTES)
def test_strict_retryable_failures_end_only_at_the_retry_cap(ledger, strict, route):
    for count in range(1, cloud_request_guard.FAILED_SEND_BILLED_LIMIT + 1):
        _settle(ledger, _reserve(ledger, route=route), "http_200", "contract_error", USAGE)
        if count < cloud_request_guard.FAILED_SEND_BILLED_LIMIT:
            # the send path may still send it again: local work never replaces it yet
            assert _refusal(lambda: _supersede(ledger, route=route)).history_refusal == "repeat_failed"
            assert _refusal(lambda: _guard_route(ledger, route, allow=True)).history_refusal == "repeat_failed"
            assert _dispositions(ledger) == []
    refused = _send_refusal(ledger, route)
    assert refused.history_refusal == "repeat_failed" and refused.retry_cap_reached is True
    assert len(_guard_route(ledger, route, allow=True)) == cloud_request_guard.FAILED_SEND_BILLED_LIMIT
    assert len(_supersede(ledger, route=route)) == cloud_request_guard.FAILED_SEND_BILLED_LIMIT
    assert set(_reasons(ledger)) == {("superseded_local", "retry_cap_reached")}
    assert _send_refusal(ledger, route).history_refusal == "disposition"
    assert len(ledger.artifacts("cloud_usage_reserve")) == cloud_request_guard.FAILED_SEND_BILLED_LIMIT


@pytest.mark.parametrize("route", STRICT_ROUTES)
def test_strict_success_and_young_unsettled_requests_are_never_ended(ledger, strict, route):
    _settle(ledger, _reserve(ledger, route=route), "http_200", None, USAGE)
    assert _refusal(lambda: _supersede(ledger, route=route)).history_refusal == "repeat_success"
    young = _reserve(ledger, "synthetic young", route=route)
    _settle(ledger, young, "timeout", "timeout")
    refused = _refusal(lambda: _supersede(ledger, route=route, prompt="synthetic young",
                                          now=_created(ledger, young) + 1))
    assert refused.history_refusal == "repeat_unsettled"
    assert _dispositions(ledger) == []


def _supersede_cloud_lost(ledger, route, **factory_kwargs):
    now = factory_kwargs.pop("now", None)
    ledger.db.execute("BEGIN IMMEDIATE")
    try:
        written = cloud_request_guard.supersede_local_tx(
            ledger, route=route, project_id=1, message_id=1, unit_key="synthetic-unit",
            request_factory=_factory(route=route, **factory_kwargs), now=now, cloud_lost=True)
    except BaseException:
        ledger.db.rollback()
        raise
    ledger.db.commit()
    return written


@pytest.mark.parametrize("route", STRICT_ROUTES)
def test_cloud_loss_ends_a_settled_success_but_not_an_unknown_missing_result(ledger, strict, route):
    reservation = _reserve(ledger, route=route)
    _settle(ledger, reservation, "http_200", None, USAGE)
    assert len(_supersede_cloud_lost(ledger, route)) == 1
    assert _reasons(ledger) == [("superseded_local", "cloud_lost")]


@pytest.mark.parametrize("route", STRICT_ROUTES)
def test_cloud_loss_ends_another_prompt_of_the_same_input_binding(ledger, strict, route):
    """A chunked unit's earlier prompt is part of the same cloud-owned input."""
    reservation = _reserve(ledger, "synthetic earlier chunk", route=route, binding=BINDING)
    _settle(ledger, reservation, "http_200", None, USAGE)
    assert len(_supersede_cloud_lost(ledger, route, prompt="synthetic current chunk", binding=BINDING)) == 1
    assert _reasons(ledger) == [("superseded_local", "cloud_lost")]


@pytest.mark.parametrize("route", STRICT_ROUTES)
def test_cloud_loss_never_ends_another_providers_answer(ledger, strict, route):
    cfg = {"cloud_llm": {**CFG["cloud_llm"], "provider": "openai"}}
    reservation = policy.usage_reserver(ledger, cfg, route=route, project_id=1, message_id=1,
        unit_key="synthetic-unit", owner=OWNER)(openai_client.OpenAIClient("synthetic").body(
            "synthetic prompt", 100, None), 2)
    _settle(ledger, reservation, "http_200", None, {
        "input_tokens": 10, "output_tokens": 2, "total_tokens": 12,
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 0}})
    refused = _refusal(lambda: _supersede_cloud_lost(ledger, route))
    assert refused.history_refusal == "repeat_success"
    assert _dispositions(ledger) == []


@pytest.mark.parametrize("route", STRICT_ROUTES)
def test_cloud_loss_never_ends_another_input_binding(ledger, strict, route):
    reservation = _reserve(ledger, "synthetic earlier input", route=route, binding="a" * 64)
    _settle(ledger, reservation, "http_200", None, USAGE)
    assert _supersede_cloud_lost(ledger, route, prompt="synthetic current input", binding=BINDING) == []
    assert _dispositions(ledger) == []


@pytest.mark.parametrize("route", STRICT_ROUTES)
def test_cloud_loss_ends_a_stale_missing_result_across_chunk_prompts(ledger, strict, route):
    reservation = _reserve(ledger, "synthetic earlier chunk", route=route, binding=BINDING)
    created = _created(ledger, reservation)
    assert len(_supersede_cloud_lost(ledger, route, prompt="synthetic current chunk", binding=BINDING,
                                     now=created + STALE)) == 1
    assert _reasons(ledger) == [("superseded_local", "result_missing_stale")]


@pytest.mark.parametrize("route", STRICT_ROUTES)
def test_cloud_loss_keeps_a_missing_result_held_across_chunk_prompts(ledger, strict, route):
    _reserve(ledger, "synthetic earlier chunk", route=route, binding=BINDING)
    refused = _refusal(lambda: _supersede_cloud_lost(
        ledger, route, prompt="synthetic current chunk", binding=BINDING))
    assert refused.history_refusal == "result_missing"
    assert _dispositions(ledger) == []


@pytest.mark.parametrize("route", STRICT_ROUTES)
def test_cloud_loss_keeps_a_young_missing_result_held(ledger, strict, route):
    _reserve(ledger, route=route)
    refused = _refusal(lambda: _supersede_cloud_lost(ledger, route))
    assert refused.history_refusal == "result_missing"
    assert _dispositions(ledger) == []


@pytest.mark.parametrize("route", STRICT_ROUTES)
def test_strict_free_attempts_end_only_with_an_ended_request(ledger, strict, route):
    rejected = _reserve(ledger, route=route)
    _settle(ledger, rejected, "http_429", "rate_limited")
    # a free attempt alone ends nothing: the request may still be sent
    assert _supersede(ledger, route=route) == [] and _dispositions(ledger) == []
    missing = _reserve(ledger, route=route)
    assert len(_supersede(ledger, route=route, now=_created(ledger, missing) + STALE)) == 2
    assert sorted(_reasons(ledger)) == [("superseded_local", "not_billed"),
                                        ("superseded_local", "result_missing_stale")]


@pytest.mark.parametrize("route", STRICT_ROUTES)
def test_strict_another_units_request_is_never_ended(ledger, strict, route):
    other = _reserve(ledger, route=route, unit="synthetic-other")
    created = _created(ledger, other)
    # the other key's missing result still refuses this unit's prompt; nothing is written
    assert _refusal(lambda: _supersede(ledger, route=route, now=created + STALE)).history_refusal \
        == "result_missing"
    assert _dispositions(ledger) == []


def _length_stop(ledger, route, max_tokens=100):
    body = anthropic_client.AnthropicClient("synthetic").body("synthetic prompt", max_tokens, None)
    reservation = policy.usage_reserver(ledger, CFG, route=route, project_id=1, message_id=1,
        unit_key="synthetic-unit", owner=OWNER)(body, 2)
    _settle(ledger, reservation, "http_200", None, USAGE)
    ledger.db.execute("BEGIN IMMEDIATE")
    cloud_usage_record.record_validation_failure_tx(ledger, reservation, failure_reason="length_stop")
    ledger.db.commit()
    return reservation


@pytest.mark.parametrize("route", STRICT_ROUTES)
def test_a_length_stop_is_never_resent_under_the_same_output_bound(ledger, strict, route):
    _length_stop(ledger, route)
    refused = _send_refusal(ledger, route)
    assert refused.history_refusal == "repeat_failed" and getattr(refused, "retry_cap_reached", False) is False
    _refusal(lambda: _reserve(ledger, route=route))
    assert len(ledger.artifacts("cloud_usage_reserve")) == 1
    # a larger output bound is a different send and counts against the same retry cap
    body = anthropic_client.AnthropicClient("synthetic").body("synthetic prompt", 200, None)
    assert policy.request_send_block_reason(ledger, CFG, body, route=route, project_id=1,
        unit_key="synthetic-unit", message_id=1, owner=OWNER) is None
    assert len(_supersede(ledger, route=route)) == 1
    assert _reasons(ledger) == [("superseded_local", "resend_refused")]


def _validation_failed(ledger, route, reason="invalid_json"):
    reservation = _reserve(ledger, route=route)
    _settle(ledger, reservation, "http_200", None, USAGE)
    ledger.db.execute("BEGIN IMMEDIATE")
    cloud_usage_record.record_validation_failure_tx(ledger, reservation, failure_reason=reason)
    ledger.db.commit()
    return reservation


@pytest.mark.parametrize("route", STRICT_ROUTES)
def test_other_validation_failures_keep_the_bounded_resend(ledger, strict, route):
    """Reextract and semantic: an answer local validation rejected stays resendable, since a
    unit with saved cloud parts may have no local path. Local work replaces it only at the
    retry cap, like any retryable failure."""
    limit = cloud_request_guard.FAILED_SEND_BILLED_LIMIT
    for count in range(1, limit + 1):
        _validation_failed(ledger, route)
        if count < limit:
            assert _refusal(lambda: _supersede(ledger, route=route)).history_refusal == "repeat_failed"
            assert _dispositions(ledger) == []
    assert len(ledger.artifacts("cloud_usage_reserve")) == limit
    refused = _send_refusal(ledger, route)
    assert refused.history_refusal == "repeat_failed" and refused.retry_cap_reached is True
    assert len(_supersede(ledger, route=route)) == limit
    assert _reasons(ledger) == [("superseded_local", "retry_cap_reached")] * limit


@pytest.mark.parametrize("reason", [
    "invalid_json", "patient_context_unsupported_items", "patient_context_length_stop",
    "patient_context_invalid_response"])
def test_a_patient_context_validation_failure_is_refused_and_replaced(ledger, reason):
    """Patient context (owner decision 2026-12-03): the send path refuses the same prompt at
    once under any output bound, without using the retry cap; the local check with a
    definitive stop passes it and the commit records it as replaced."""
    reservation = _validation_failed(ledger, "patient_context", reason)
    before = _financial(ledger)
    refused = _send_refusal(ledger, "patient_context")
    assert refused.history_refusal == "repeat_failed" and getattr(refused, "retry_cap_reached", False) is False
    assert _send_refusal(ledger, "patient_context", max_tokens=200).history_refusal == "repeat_failed"
    _refusal(lambda: _reserve(ledger))
    assert len(ledger.artifacts("cloud_usage_reserve")) == 1
    # without a definitive stop local work still never passes a settled paid failure
    assert _refusal(lambda: _guard(ledger)).history_refusal == "repeat_failed"
    assert _guard(ledger, allow=True) == [reservation["reservation_id"]]
    assert len(_supersede(ledger)) == 1
    assert [row["disposition"] for row in _dispositions(ledger)] == ["superseded_local"]
    assert _financial(ledger) == before
    assert _send_refusal(ledger, "patient_context").history_refusal == "disposition"


def _member_owner(generation="generation"):
    return {"semantic_target_id": 1, "semantic_thread_root": 1, "semantic_source": "a" * 64,
            "semantic_generation": generation, "semantic_phase": "facts"}


def _member_reserve(ledger, prompt, unit="synthetic-unit"):
    return policy.usage_reserver(ledger, CFG, route="semantic_backlog", project_id=1, message_id=1,
        unit_key=unit, owner=_member_owner())(_body(prompt), 2)


def _member_supersede(ledger, prompt, now, unit="synthetic-unit"):
    body = _body(prompt)
    ledger.db.execute("BEGIN IMMEDIATE")
    written = cloud_request_guard.supersede_local_tx(ledger, route="semantic_backlog", project_id=1, message_id=1,
        unit_key=unit, now=now, request_factory=lambda: (cloud_request_guard._request_identity(
            policy._cfg(CFG), body, route="semantic_backlog", project_id=1, unit_key=unit, message_id=1,
            owner=_member_owner(), selection=None, input_binding=None), body))
    ledger.db.commit()
    return written


def test_a_superseded_member_request_no_longer_owns_its_target(ledger, strict):
    identity = (1, "a" * 64, "facts")

    def owned():
        return cloud_request_guard.owns_member_request(ledger.db, route="semantic_backlog", project_id=1,
                                                       target_id=1, identity=identity)

    def unbound():
        return cloud_request_guard.unbound_member_history(ledger, route="semantic_backlog", project_id=1,
            message_id=1, unit_key="synthetic-unit", target_id=1, identity=identity)
    first = _member_reserve(ledger, "synthetic facts")
    assert owned() is True and unbound() is False
    assert len(_member_supersede(ledger, "synthetic facts", _created(ledger, first) + STALE)) == 1
    assert owned() is False and unbound() is True
    # without a verified identity the broad hold is unchanged
    assert cloud_request_guard.owns_member_request(ledger.db, route="semantic_backlog", project_id=1, target_id=1) is True
    # a second, different live request of the same member still owns it
    _member_reserve(ledger, "synthetic repair")
    assert owned() is True and unbound() is False


def test_a_tampered_superseded_row_still_owns(ledger, strict):
    first = _member_reserve(ledger, "synthetic facts")
    _member_supersede(ledger, "synthetic facts", _created(ledger, first) + STALE)
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET meta=json_set(meta,'$.disposition','discarded_scope') "
                          "WHERE kind='cloud_usage_disposition'")
    assert cloud_request_guard.owns_member_request(ledger.db, route="semantic_backlog", project_id=1, target_id=1,
                                                   identity=(1, "a" * 64, "facts")) is True


def test_disposition_reason_is_a_note_not_identity(ledger, strict):
    reservation = _reserve(ledger, route="reextract")
    assert len(_supersede(ledger, route="reextract", now=_created(ledger, reservation) + STALE)) == 1
    ledger.db.execute("BEGIN IMMEDIATE")
    # first disposition wins; the reason never makes a conflict
    assert cloud_usage_record.record_disposition_tx(ledger, reservation, "superseded_local") \
        == cloud_usage_record.record_disposition_tx(ledger, reservation, "discarded_scope")
    with pytest.raises(ValueError, match="^cloud_disposition_invalid$"):
        cloud_usage_record.record_disposition_tx(ledger, reservation, "discarded_scope", reason="resend_refused")
    with pytest.raises(ValueError, match="^cloud_disposition_invalid$"):
        cloud_usage_record.record_disposition_tx(ledger, reservation, "superseded_local", reason="synthetic")
    ledger.db.rollback()
    assert len(_dispositions(ledger)) == 1


def _supersede_ended(ledger, route, now=None):
    ended = []
    ledger.db.execute("BEGIN IMMEDIATE")
    try:
        written = cloud_request_guard.supersede_local_tx(ledger, route=route, project_id=1, message_id=1,
            unit_key="synthetic-unit", request_factory=_factory(route=route), now=now, ended=ended)
    except BaseException:
        ledger.db.rollback()
        raise
    ledger.db.commit()
    return written, ended


@pytest.mark.parametrize("route", STRICT_ROUTES)
def test_ended_names_only_a_request_proven_ended(ledger, strict, route):
    assert _supersede_ended(ledger, route) == ([], [])                   # no history proves nothing
    rejected = _reserve(ledger, route=route)
    _settle(ledger, rejected, "http_429", "rate_limited")
    assert _supersede_ended(ledger, route) == ([], [])                   # a free attempt proves nothing
    missing = _reserve(ledger, route=route)
    written, ended = _supersede_ended(ledger, route, now=_created(ledger, missing) + STALE)
    assert len(written) == 2
    assert set(ended) == {rejected["reservation_id"], missing["reservation_id"]}
    # a later call writes nothing and still proves the request ended
    written, ended = _supersede_ended(ledger, route, now=_created(ledger, missing) + STALE)
    assert written == [] and set(ended) == {rejected["reservation_id"], missing["reservation_id"]}


def test_ended_is_refused_on_patient_context(ledger):
    _settle(ledger, _reserve(ledger), "timeout", "timeout")
    with pytest.raises(ValueError, match="^cloud_supersede_scope_invalid$"):
        _supersede_ended(ledger, "patient_context")
    assert _dispositions(ledger) == []

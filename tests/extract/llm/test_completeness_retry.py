"""An extraction whose completeness stayed unresolved gets ONE quality re-extract (#425).

Synthetic bodies, temporary DB; only the model call (_llm_call), the endpoint
probe (_llm_up), config and the clock are stubbed."""
import copy
import json
import time
from types import SimpleNamespace

import pytest

import semantic_store

import cloud_inference
import extract_llm
import extract_llm_context
import extract_llm_engine
import extract_llm_prepare
import extract_llm_provider
import extract_llm_qc
import extract_llm_resident
import extract_llm_runner
import extract_llm_selection
import extract_llm_store
from completeness_quality_testkit import OBSERVATIONS, PREFIX
from inference_version import CURRENT_VERSION, VERSION_KEY
from extract_testkit import _hash, _ledger, _message

# Short on purpose: below the thin bound, so only the completeness arm can re-pend it.
_BODY = PREFIX
_PRIOR = {"symptoms": [{"text": "咳", "status": "ongoing", "subject": "patient", "evidence": "咳"}]}


def _completeness(state, remaining=1):
    return {"completeness_chunks": 1,
            "completeness": {"0": {"state": state, "remaining_hint_candidates": remaining}}}


def _prior(db, state="unresolved", **meta):
    return db.artifact_add("extract_llm", json.dumps(_PRIOR, ensure_ascii=False), project_id=1, message_id=1,
                           meta={VERSION_KEY: CURRENT_VERSION, "hash": _hash(db),
                                 "extract_version": extract_llm.EXTRACT_VERSION,
                                 "integrity": _completeness(state), **meta})


def _pending(db):
    return db.db.execute("SELECT 1 FROM messages m WHERE m.message_id=1 AND "
                         + extract_llm.pending_pred(db.db)).fetchone() is not None


def _stub_model(monkeypatch, answer=OBSERVATIONS):
    """Replace only the model call; the engine, validation and commit run for real."""
    calls = []

    def synthetic_model(prompt, **kwargs):
        calls.append(kwargs.get("kind", "first"))
        return copy.deepcopy(answer)

    for module in (extract_llm, extract_llm_context, extract_llm_prepare, extract_llm_provider, extract_llm_qc,
                   extract_llm_resident, extract_llm_runner, extract_llm_selection, extract_llm_store):
        monkeypatch.setattr(module, "load_config", lambda: {})
    monkeypatch.setattr(cloud_inference, "load_config", lambda: {})
    monkeypatch.setattr(extract_llm, "_llm_call", synthetic_model)
    monkeypatch.setattr(extract_llm_engine, "_llm_call", synthetic_model)
    monkeypatch.setattr(extract_llm_runner, "_llm_call", synthetic_model)
    monkeypatch.setattr(extract_llm, "_llm_up", lambda **_: True)
    monkeypatch.setattr(extract_llm_runner, "_llm_up", lambda **_: True)
    return calls


def _fix_clock(monkeypatch):
    """Pin the cap's clock to JST noon of the current day; return that day's JST midnight."""
    day = semantic_store._jst_day_start(time.time())
    monkeypatch.setattr(extract_llm_qc, "time", SimpleNamespace(time=lambda: day + 12 * 3600))
    return day


def test_unresolved_extraction_re_pends_exactly_once(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    try:
        db.ensure_patient(1)
        db.save_messages([_message(body=_BODY)], project_id=1)
        _prior(db)
        calls = _stub_model(monkeypatch)
        # Fails without the completeness arm: nothing is selected and the model is never called.
        first = extract_llm.run_pending(db, limit=1, budget_s=300)
        assert first["done"] == 1 and calls
        spent = list(calls)
        rows = db.artifacts("extract_llm", message_id=1)
        assert len(rows) == 1 and json.loads(rows[0]["meta"])["thin_retried"] is True
        # The retry is spent: the same extraction is never returned again.
        second = extract_llm.run_pending(db, limit=1, budget_s=300)
        assert second["selected"] == 0 and calls == spent
        assert not _pending(db)
    finally:
        db.close()


@pytest.mark.parametrize("state,meta,expected", [
    ("unresolved", {}, True),
    ("unresolved", {"thin_retried": True}, False),       # its one retry is spent
    ("unresolved", {"human_fix": {"feedback_id": 1, "applied": True}}, False),
    ("unresolved", {"prefilter": "no_signal"}, False),
    ("unresolved", {"backend": "synthetic-cloud"}, False),  # never replace a cloud result locally
    ("hint_gaps_resolved", {}, False),
    ("dispatch_unknown", {}, False),
    ("skipped_budget", {}, False),
])
def test_only_local_unretried_unresolved_rows_re_pend(tmp_path, state, meta, expected):
    db = _ledger(tmp_path)
    try:
        db.save_messages([_message(body=_BODY)])
        _prior(db, state, **meta)
        assert _pending(db) is expected
        # The material variant never treats a scheduled quality retry as pending material.
        assert db.db.execute("SELECT 1 FROM messages m WHERE m.message_id=1 AND "
                             + extract_llm.pending_pred(db.db, include_thin=False)).fetchone() is None
    finally:
        db.close()


def test_daily_cap_pauses_completeness_retries_only(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    try:
        db.save_messages([_message(body=_BODY), _message(mid=98, body=_BODY), _message(mid=99, body=_BODY)])
        _prior(db)
        monkeypatch.setattr(extract_llm_qc, "_COMPLETENESS_RETRY_DAILY_MAX", 2)
        _fix_clock(monkeypatch)
        assert _pending(db)

        def retried_today(mid):
            # A settled quality re-extraction stored today on another post.
            db.artifact_add("extract_llm", json.dumps(_PRIOR, ensure_ascii=False), project_id=1, message_id=mid,
                            meta={VERSION_KEY: CURRENT_VERSION, "hash": _hash(db, mid),
                                  "extract_version": extract_llm.EXTRACT_VERSION, "thin_retried": True})
        retried_today(99)
        assert _pending(db)           # one of two used: still open
        retried_today(98)
        assert not _pending(db)       # cap reached for today
        calls = _stub_model(monkeypatch)
        assert extract_llm.run_pending(db, limit=10, budget_s=30)["selected"] == 0 and calls == []
        # The thin arm keeps its own, unbounded retry.
        db.save_messages([_message(mid=2, body="合成の長い本文です。" * 30)])
        db.artifact_add("extract_llm", json.dumps({"urgency": "routine"}), project_id=1, message_id=2,
                        meta={VERSION_KEY: CURRENT_VERSION, "hash": _hash(db, 2),
                              "extract_version": extract_llm.EXTRACT_VERSION})
        assert db.db.execute("SELECT 1 FROM messages m WHERE m.message_id=2 AND "
                             + extract_llm.pending_pred(db.db)).fetchone() is not None
    finally:
        db.close()


def _retried_at(db, created_at, count):
    """Settled quality re-extractions of other posts, stored at ``created_at``."""
    meta = json.dumps({VERSION_KEY: CURRENT_VERSION, "extract_version": extract_llm.EXTRACT_VERSION,
                       "thin_retried": True})
    with db.db:
        db.db.executemany("INSERT INTO artifacts(kind,content,meta,created_at) VALUES('extract_llm','{}',?,?)",
                          [(meta, created_at)] * count)


def test_daily_cap_counts_only_since_jst_midnight(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    try:
        db.save_messages([_message(body=_BODY)])
        _prior(db)
        monkeypatch.setattr(extract_llm_qc, "_COMPLETENESS_RETRY_DAILY_MAX", 2)
        day = _fix_clock(monkeypatch)
        # Fails if the count reaches before JST midnight (all history, or the
        # UTC day): yesterday's retries would already close today's cap.
        _retried_at(db, day - 1, 5)
        assert _pending(db)
        _retried_at(db, day, 1)       # the first instant of the JST day counts
        assert _pending(db)
        _retried_at(db, day, 1)
        assert not _pending(db)
    finally:
        db.close()


def test_failed_completeness_retry_keeps_prior_with_mark_once(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    try:
        db.ensure_patient(1)
        db.save_messages([_message(body=_BODY)])
        _prior(db)
        # An unusable answer: the retry fails and must still settle.
        calls = _stub_model(monkeypatch, answer={})
        first = extract_llm.run_pending(db, limit=1, budget_s=300)
        # The failed-extraction branch, not the keep-the-better-prior one.
        assert calls and first["failed"] == 1, first
        retried = [row for row in db.artifacts("extract_llm", message_id=1)
                   if json.loads(row["meta"]).get("thin_retried") is True]
        # Fails without the completeness arm: no retry runs, so no row carries the mark.
        assert len(retried) == 1 and json.loads(retried[0]["content"]) == _PRIOR
        spent = list(calls)
        assert extract_llm.run_pending(db, limit=1, budget_s=300)["selected"] == 0 and calls == spent
        assert not _pending(db)
    finally:
        db.close()


def test_held_completeness_retry_is_not_queued_again_after_the_hold_is_released(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    try:
        negation = "本人に息切れはありません。"
        db.ensure_patient(1)
        db.save_messages([_message(body=_BODY + negation)])
        # A grounded negation the model answer below drops: the retry is held, not stored.
        protected = {"symptoms": [*_PRIOR["symptoms"], {"text": "息切れ", "status": "ongoing", "subject": "patient",
                                                        "negated": True, "evidence": negation}]}
        prior = db.artifact_add("extract_llm", json.dumps(protected, ensure_ascii=False), project_id=1,
                                message_id=1, meta={VERSION_KEY: CURRENT_VERSION, "hash": _hash(db),
                                                    "extract_version": extract_llm.EXTRACT_VERSION,
                                                    "integrity": _completeness("unresolved")})
        calls = _stub_model(monkeypatch)
        first = extract_llm.run_pending(db, limit=1, budget_s=300)
        assert calls and (first["done"], first["held_prior"]) == (0, 1), first
        receipts = [json.loads(row["content"]) for row in db.artifacts(extract_llm_qc.UPGRADE_KIND, message_id=1)]
        # The held branch really ran: a receipt pins the prior and no row carries the retry mark.
        assert [(r["state"], r["reason"], r["prior_artifact_id"]) for r in receipts] == [
            ("held_prior", "protected_loss", prior)], receipts
        assert not any(json.loads(row["meta"]).get("thin_retried")
                       for row in db.artifacts("extract_llm", message_id=1))
        assert not _pending(db)
        # A later release changes the hold contract, which releases the receipt.
        monkeypatch.setattr(extract_llm_qc, "HOLD_EPOCH", extract_llm_qc.HOLD_EPOCH + 1)
        # Fails without the receipt test in the completeness arm: the prior re-pends for a second retry.
        assert not _pending(db)
        spent = list(calls)
        assert extract_llm.run_pending(db, limit=1, budget_s=300)["selected"] == 0 and calls == spent
    finally:
        db.close()


def _vm_steps(db, mids):
    """SQLite VM instructions one pending_pred statement spends on ``mids``."""
    extract_llm.pending_pred(db.db)  # register the thin-count UDF before counting
    steps = []
    db.db.set_progress_handler(lambda: steps.append(1) or 0, 1)
    try:
        found = db.db.execute(
            f"SELECT COUNT(*) FROM messages m WHERE m.message_id IN ({','.join(map(str, mids))}) AND "
            + extract_llm.pending_pred(db.db)).fetchone()[0]
    finally:
        db.db.set_progress_handler(None, 0)
    assert found == len(mids)
    return len(steps)


def test_daily_count_runs_once_per_statement_not_per_unresolved_post(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    try:
        mids = list(range(1, 21))
        db.save_messages([_message(mid=mid, body=_BODY) for mid in mids])
        for mid in mids:
            db.artifact_add("extract_llm", json.dumps(_PRIOR, ensure_ascii=False), project_id=1, message_id=mid,
                            meta={VERSION_KEY: CURRENT_VERSION, "hash": _hash(db, mid),
                                  "extract_version": extract_llm.EXTRACT_VERSION,
                                  "integrity": _completeness("unresolved")})
        day = _fix_clock(monkeypatch)
        one, twenty = _vm_steps(db, mids[:1]), _vm_steps(db, mids)
        # Today's settled extractions of other posts the count must walk; none
        # is a retry, so the cap stays open and all twenty posts stay pending.
        meta = json.dumps({VERSION_KEY: CURRENT_VERSION, "extract_version": extract_llm.EXTRACT_VERSION})
        with db.db:
            db.db.executemany("INSERT INTO artifacts(kind,content,meta,created_at) VALUES('extract_llm','{}',?,?)",
                              [(meta, day + 60)] * 400)
        count_one = _vm_steps(db, mids[:1]) - one
        count_twenty = _vm_steps(db, mids) - twenty
        assert count_one >= 400                  # the count really walks today's rows
        # A count evaluated per unresolved post would cost about twenty times as much.
        assert count_twenty < 2 * count_one, (count_one, count_twenty)
    finally:
        db.close()

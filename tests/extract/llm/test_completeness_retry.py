"""An extraction whose completeness stayed unresolved gets ONE quality re-extract (#425).

Synthetic bodies, temporary DB; only the model call (_llm_call) and config are stubbed."""
import copy
import json

import pytest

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


def _stub_model(monkeypatch):
    """Replace only the model call; the engine, validation and commit run for real."""
    calls = []

    def synthetic_model(prompt, **kwargs):
        calls.append(kwargs.get("kind", "first"))
        return copy.deepcopy(OBSERVATIONS)

    for module in (extract_llm, extract_llm_context, extract_llm_prepare, extract_llm_provider, extract_llm_qc,
                   extract_llm_resident, extract_llm_runner, extract_llm_selection, extract_llm_store):
        monkeypatch.setattr(module, "load_config", lambda: {})
    monkeypatch.setattr(cloud_inference, "load_config", lambda: {})
    monkeypatch.setattr(extract_llm, "_llm_call", synthetic_model)
    monkeypatch.setattr(extract_llm_engine, "_llm_call", synthetic_model)
    monkeypatch.setattr(extract_llm_runner, "_llm_call", synthetic_model)
    return calls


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

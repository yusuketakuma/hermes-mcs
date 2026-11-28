"""An extraction whose completeness stayed unresolved gets ONE quality re-extract (#425).

Synthetic bodies, temporary DB; only the model call (llm_extract) is stubbed."""
import json

import pytest

import extract_llm
import extract_llm_qc
import extract_llm_runner
from inference_version import CURRENT_VERSION, VERSION_KEY
from extract_testkit import _hash, _ledger, _message

# Short on purpose: below the thin bound, so only the completeness arm can re-pend it.
_BODY = "合成の訪問記録です。咳が続いています。"
_PRIOR = {"summary": "合成", "symptoms": [{"text": "咳"}]}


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
    calls = []

    def extract(body, **_):
        calls.append(body)
        return {"summary": "再抽出", "vitals": {"bt": 37.0}, "symptoms": [{"text": "咳"}]}
    monkeypatch.setattr(extract_llm, "llm_extract", extract)
    monkeypatch.setattr(extract_llm_runner, "llm_extract", extract)
    return calls


def test_unresolved_extraction_re_pends_exactly_once(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    try:
        db.save_messages([_message(body=_BODY)])
        _prior(db)
        calls = _stub_model(monkeypatch)
        first = extract_llm.run_pending(db, limit=10, budget_s=30)
        assert first["done"] == 1 and len(calls) == 1
        rows = db.artifacts("extract_llm", message_id=1)
        assert len(rows) == 1 and json.loads(rows[0]["meta"])["thin_retried"] is True
        # The retry is spent: the same extraction is never returned again.
        second = extract_llm.run_pending(db, limit=10, budget_s=30)
        assert second["selected"] == 0 and len(calls) == 1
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

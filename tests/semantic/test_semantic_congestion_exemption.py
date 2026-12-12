"""Congestion-observed transport failures retry free of the attempt ceiling,
bounded per input by the one decision extract shares (llm_retry)."""
import json
import time

import semantic_runtime as runtime
from semantic_drain_accounting import (_apply_job_status, KIND_LLM_CONGESTION,
                                       _congestion_exemptions)
from semantic_testkit import _seeded


def _job(db, mid=1, generation="gen-1", attempts=2):
    row = db.db.execute(
        "SELECT * FROM fetch_jobs WHERE kind='semantic' AND project_id=1 AND message_id=?",
        (mid,)).fetchone()
    assert row is not None, "the seeded ledger carries one pending semantic job"
    payload = json.loads(row["payload"] or "{}")
    payload["generation"] = generation
    db.db.execute("UPDATE fetch_jobs SET attempts=?,payload=? WHERE job_id=?",
                  (attempts, json.dumps(payload), row["job_id"]))
    row = db.db.execute("SELECT * FROM fetch_jobs WHERE job_id=?", (row["job_id"],)).fetchone()
    return row


def _token(row):
    return runtime.JobToken.from_row(row)


def _state(db, job_id):
    return db.db.execute(
        "SELECT state,attempts,next_try FROM fetch_jobs WHERE job_id=?",
        (job_id,)).fetchone()


def _retry(db, row, *, congestion, limit=5):
    out = {"done": 0, "deferred": 0, "failed": 0}
    _apply_job_status(db, _token(row), limit, "retry", False, out,
                      congestion=congestion)
    return out


def test_congestion_failure_defers_without_spending_the_attempt(tmp_path):
    db = _seeded(tmp_path)
    try:
        row = _job(db)
        before = time.time()
        _retry(db, row, congestion=True)
        state, attempts, next_try = _state(db, row["job_id"])
        assert attempts == 2  # the attempt ceiling was not charged
        assert state == "pending"
        assert before + 250 < next_try <= time.time() + 300
        assert _congestion_exemptions(db, _token(row)) == 1
    finally:
        db.close()


def test_quiet_failure_charges_the_attempt(tmp_path):
    db = _seeded(tmp_path)
    try:
        row = _job(db)
        _retry(db, row, congestion=False)
        state, attempts, _ = _state(db, row["job_id"])
        assert attempts == 3
        assert _congestion_exemptions(db, _token(row)) == 0
    finally:
        db.close()


def test_free_series_stops_at_the_shared_cap(tmp_path):
    db = _seeded(tmp_path)
    try:
        row = _job(db)
        token = _token(row)
        for round_no in range(5):
            _retry(db, row, congestion=True)
            assert _state(db, row["job_id"])[1] == 2  # still uncharged
        assert _congestion_exemptions(db, token) == 5
        # the sixth congested failure charges like any other — a permanently
        # congested server still walks the job to its permanent stop
        _retry(db, row, congestion=True)
        state, attempts, _ = _state(db, row["job_id"])
        assert attempts == 3
        assert _congestion_exemptions(db, token) == 5
    finally:
        db.close()


def test_charged_retries_still_reach_the_permanent_stop(tmp_path):
    db = _seeded(tmp_path)
    try:
        row = _job(db, attempts=4)
        _retry(db, row, congestion=True)  # one free defer
        row = db.db.execute("SELECT * FROM fetch_jobs WHERE job_id=?",
                            (row["job_id"],)).fetchone()
        _apply_job_status(db, _token(row), 5, "retry", False,
                          {"done": 0, "deferred": 0, "failed": 0}, congestion=False)
        state, attempts, _ = _state(db, row["job_id"])
        assert attempts == 5 and state == "failed"
    finally:
        db.close()


def test_a_new_input_generation_restarts_the_free_series(tmp_path):
    db = _seeded(tmp_path)
    try:
        row = _job(db)
        for _ in range(5):
            _retry(db, row, congestion=True)
        assert _congestion_exemptions(db, _token(row)) == 5
        # re-seeded input: the row stays but its generation moves — the new
        # input must not inherit the spent cap
        other = _job(db, generation="gen-2")
        assert other["job_id"] == row["job_id"]
        _retry(db, other, congestion=True)
        assert _state(db, other["job_id"])[1] == 2
        assert _congestion_exemptions(db, _token(other)) == 1
    finally:
        db.close()


def test_fold_write_keeps_one_live_row_per_job(tmp_path):
    """The record never accumulates: repeated exemptions fold into one row,
    and a re-seed withdraws the old generation's count with it."""
    db = _seeded(tmp_path)
    try:
        row = _job(db)
        for _ in range(3):
            _retry(db, row, congestion=True)
        rows = db.db.execute(
            "SELECT COUNT(*) c FROM artifacts WHERE kind=?",
            (KIND_LLM_CONGESTION,)).fetchone()["c"]
        assert rows == 1
        other = _job(db, generation="gen-2")
        _retry(db, other, congestion=True)
        rows = db.db.execute(
            "SELECT COUNT(*) c FROM artifacts WHERE kind=?",
            (KIND_LLM_CONGESTION,)).fetchone()["c"]
        assert rows == 1  # the old generation's row was folded away
    finally:
        db.close()


def test_the_record_kind_is_no_output_and_no_progress_proof():
    """Pinned: the bookkeeping row must stay invisible to the model gate,
    to retire/reprocess progress detection and to the policy fingerprint —
    it is operational accounting, never an interpretation."""
    import semantic_policy
    assert semantic_policy.KIND_LLM_CONGESTION in semantic_policy.LOCAL_MODEL_UNGATED_KINDS
    assert semantic_policy.KIND_LLM_CONGESTION not in semantic_policy.LOCAL_MODEL_GATED_KINDS
    assert semantic_policy.KIND_LLM_CONGESTION not in semantic_policy.RETIRE_PROGRESS_KINDS


def test_exemption_rows_carry_no_model_text(tmp_path):
    db = _seeded(tmp_path)
    try:
        row = _job(db)
        _retry(db, row, congestion=True)
        artifact = db.db.execute(
            "SELECT content,meta,model FROM artifacts WHERE kind=?",
            (KIND_LLM_CONGESTION,)).fetchone()
        assert json.loads(artifact["content"]) == {"job_id": row["job_id"]}
        assert artifact["model"] == ""
        meta = json.loads(artifact["meta"])
        assert meta["congestion_exemptions"] == 1
        assert meta["generation"] == "gen-1"
    finally:
        db.close()


def _transport_result(err):
    """A formatted_chat result shaped like a wire transport death."""
    import local_llm
    return local_llm.FormattedResult(
        "transport", None, "object", "transport", err, 0, 1, None, {})


def _fake_formatted_chat(err):
    """formatted_chat reports transport errors through the caller-owned
    error_out mapping — the stub must do the same or the evidence never
    reaches llm_chat."""
    def call(*a, **kw):
        out = kw.get("error_out")
        if out is not None:
            out.clear()
            out.update(err)
        return _transport_result(err)
    return call


def test_llm_chat_marks_the_failure_detail_when_slots_were_busy(tmp_path, monkeypatch):
    """The evidence plumbing itself: formatted_chat reporting a transport
    death with /slots-observed congestion must surface in the failure
    detail the drain reads — never as a hand-written note."""
    import local_llm
    import semantic_transport
    err = {"kind": "transport", "congested": True}
    monkeypatch.setattr(semantic_transport, "llm_conf", lambda: ("http://127.0.0.1:1", "synthetic"))
    monkeypatch.setattr(local_llm, "formatted_chat", _fake_formatted_chat(err))
    assert semantic_transport.llm_chat("合成プロンプト", timeout=60) is None
    seq, code, detail = semantic_transport.llm_failure_state()
    assert code == "transport"
    assert isinstance(detail, dict) and detail.get("congested") is True


def test_llm_chat_leaves_quiet_transport_failures_unmarked(tmp_path, monkeypatch):
    import local_llm
    import semantic_transport
    err = {"kind": "transport"}
    monkeypatch.setattr(semantic_transport, "llm_conf", lambda: ("http://127.0.0.1:1", "synthetic"))
    monkeypatch.setattr(local_llm, "formatted_chat", _fake_formatted_chat(err))
    assert semantic_transport.llm_chat("合成プロンプト", timeout=60) is None
    seq, code, detail = semantic_transport.llm_failure_state()
    assert code == "transport"
    assert not (isinstance(detail, dict) and detail.get("congested"))


def test_drain_evidence_expression_requires_this_job_own_failure(tmp_path, monkeypatch):
    """The drain's correlation: a stale failure note from before the job
    (the seq never moved) must not exempt, a fresh one must."""
    import local_llm
    import semantic_transport
    err = {"kind": "transport", "congested": True}
    monkeypatch.setattr(semantic_transport, "llm_conf", lambda: ("http://127.0.0.1:1", "synthetic"))
    monkeypatch.setattr(local_llm, "formatted_chat", _fake_formatted_chat(err))
    semantic_transport.llm_chat("前のjobの失敗", timeout=60)
    seq0 = semantic_transport.llm_failure_state()[0]
    # no model call inside this job: the note is stale
    seq1, code, detail = semantic_transport.llm_failure_state()
    stale = (seq1 != seq0 and code == "transport"
             and isinstance(detail, dict) and detail.get("congested") is True)
    assert stale is False
    # this job did call the model and the last failure is congested transport
    semantic_transport.llm_chat("このjobの失敗", timeout=60)
    seq1, code, detail = semantic_transport.llm_failure_state()
    fresh = (seq1 != seq0 and code == "transport"
             and isinstance(detail, dict) and detail.get("congested") is True)
    assert fresh is True

"""Empty semantic-facts results over substantive input are not settled
answers: the legacy fact stage re-extracts once through the existing
retry deferral before accepting the empty set as final (#895)."""
import json
import time

import semantic_drain
import semantic_fact_stages as stages
from semantic_policy import KIND_FACTS
from semantic_testkit import (facts_llm, _ledger, _cfg, _patient, _message, _FakeJev,  # noqa: F401  (path bootstrap)
                              _summary_from_facts)

LONG_BODY = "本日の訪問で入浴を実施しました。途中で気分不良の訴えがあり中断し、バイタル測定を行いました。血圧は135/82、脈拍78でした。"


def _seed(db, body=LONG_BODY, mid=2):
    p = _patient(db)
    p.messages = [_message(mid, body=body)]
    db.save_patient(p)
    return mid


def _member(body=LONG_BODY, mid=2):
    return {"message_id": mid, "body_original": body, "revision": "1",
            "attachments_complete": True, "body_state": "full"}


def _stage(db, member, llm):
    return stages._fact_legacy(
        db, member, 1, member["message_id"], "fp1", "pol1", llm,
        time.monotonic() + 30)


def _facts_rows(db, mid):
    return db.db.execute(
        "SELECT content, meta FROM artifacts WHERE kind=? AND message_id=? ORDER BY artifact_id",
        (KIND_FACTS, mid)).fetchall()


def test_substantive_empty_defers_then_retries_once(tmp_path):
    db = _ledger(tmp_path)
    _seed(db)
    member = _member()
    calls = []
    def counting_llm(prompt):
        calls.append(prompt)
        return json.dumps({"facts": [], "category_presence": {}}, ensure_ascii=False)
    # First extraction: empty over a substantive body — persisted, but the
    # target defers instead of proceeding to summary generation.
    early, facts = _stage(db, member, counting_llm)
    assert early is not None and early["outcome"] in ("retryable", "incomplete")
    # Second pass: the stored empty result is not reused — the extraction
    # re-runs exactly once.
    early, facts = _stage(db, member, counting_llm)
    assert len(calls) == 2
    # Empty again: now accepted as final so the pipeline can proceed
    # honestly — the terminal state is countable through the artifact meta.
    assert early is None and facts == []
    rows = _facts_rows(db, member["message_id"])
    assert any(json.loads(r["meta"] or "{}").get("empty_final") for r in rows)
    # Third pass: a final empty row is reused — no further extraction.
    early, facts = _stage(db, member, counting_llm)
    assert early is None and facts == []
    assert len(calls) == 2


def test_retry_producing_facts_is_accepted(tmp_path):
    db = _ledger(tmp_path)
    _seed(db)
    member = _member()
    responses = [
        json.dumps({"facts": [], "category_presence": {}}, ensure_ascii=False),
        json.dumps({"facts": [{"statement": "中断の記載がある", "kind": "observation",
                               "status": "observed", "polarity": "affirmed",
                               "evidence_quote": "気分不良の訴えがあり中断し"}],
                    "category_presence": {}}, ensure_ascii=False),
    ]
    calls = []
    def seq_llm(prompt):
        calls.append(prompt)
        return responses[min(len(calls) - 1, 1)]
    _stage(db, member, seq_llm)
    early, facts = _stage(db, member, seq_llm)
    assert early is None and len(facts) == 1


def test_short_input_empty_is_final_immediately(tmp_path):
    db = _ledger(tmp_path)
    _seed(db, body="了解しました")
    member = _member(body="了解しました")
    calls = []
    def counting_llm(prompt):
        calls.append(prompt)
        return json.dumps({"facts": [], "category_presence": {}}, ensure_ascii=False)
    # A short input is legitimately empty often enough that the empty set
    # is final on first extraction — no deferral, no retry.
    early, facts = _stage(db, member, counting_llm)
    assert early is None and facts == []
    early, facts = _stage(db, member, counting_llm)
    assert early is None and facts == []
    assert len(calls) == 1


def _seed_thread(db, count=6):
    """One semantic job whose thread has ``count`` substantive full-body targets."""
    p = _patient(db)
    root = _message(1, body=LONG_BODY + "（合成対象1）")
    root.replies = [_message(mid, parent=1, body=LONG_BODY + f"（合成対象{mid}）")
                    for mid in range(2, count + 1)]
    p.messages = [root]
    db.save_patient(p, notify={"source": "unread"}, semantic=True)
    row = db.db.execute(
        "SELECT job_id, payload FROM fetch_jobs WHERE kind='semantic'").fetchone()
    assert set(json.loads(row["payload"])["targets"]) == set(range(1, count + 1))
    return row["job_id"]


def test_first_empty_fact_holds_each_target_without_spending_a_job_attempt(tmp_path):
    """Reproduce the job-budget regression with six substantive targets: the
    first empty extraction of every target is a target-local pending state,
    the rest of the same pass still runs, and the retry pass completes without
    the job row walking toward the six-attempt failure ceiling."""
    db = _ledger(tmp_path)
    job_id = _seed_thread(db)
    extraction_calls = []

    def first_empty_then_fact_llm(prompt):
        if "事実候補抽出器" in prompt:
            extraction_calls.append(prompt)
            if len(extraction_calls) <= 6:
                return json.dumps({"facts": [], "category_presence": {}}, ensure_ascii=False)
            return json.dumps({"facts": [{
                "statement": "気分不良のため入浴を中断した",
                "kind": "observation",
                "status": "execution_reported",
                "polarity": "affirmed",
                "evidence_quote": "気分不良の訴えがあり中断し",
            }], "category_presence": {}}, ensure_ascii=False)
        if "要約器" in prompt:
            return _summary_from_facts(prompt)
        raise AssertionError("unexpected llm prompt")

    out = semantic_drain.run_due(db, _cfg("shadow"), {"errors": []}, time.monotonic() + 300,
                                 jev_client=_FakeJev(), llm_fn=first_empty_then_fact_llm, max_jobs=1)
    row = db.db.execute(
        "SELECT state, attempts, reason_code FROM fetch_jobs WHERE job_id=?", (job_id,)).fetchone()
    facts = db.db.execute(
        "SELECT COUNT(DISTINCT message_id) FROM artifacts WHERE kind=?", (KIND_FACTS,)).fetchone()[0]
    assert out["deferred"] == 1
    assert out["defer_reasons"].get("fact_empty_retry_pending") == 1
    assert row["state"] == "pending" and row["attempts"] == 0
    assert row["reason_code"] is None
    assert facts == 6
    assert len(extraction_calls) == 6

    db.db.execute("UPDATE fetch_jobs SET next_try=0 WHERE job_id=?", (job_id,))
    db.db.commit()
    out2 = semantic_drain.run_due(db, _cfg("shadow"), {"errors": []}, time.monotonic() + 300,
                                  jev_client=_FakeJev(), llm_fn=first_empty_then_fact_llm, max_jobs=1)
    row = db.db.execute(
        "SELECT state, attempts, reason_code FROM fetch_jobs WHERE job_id=?", (job_id,)).fetchone()
    assert out2["done"] == 1
    assert row["state"] == "done" and row["attempts"] == 0
    assert row["reason_code"] is None
    assert len(extraction_calls) == 12
    db.close()

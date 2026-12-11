"""Empty semantic-facts results over substantive input are not settled
answers: the legacy fact stage re-extracts once through the existing
retry deferral before accepting the empty set as final (#895)."""
import json
import time

import semantic_fact_stages as stages
from semantic_policy import KIND_FACTS
from semantic_testkit import facts_llm, _ledger, _cfg, _patient, _message  # noqa: F401  (path bootstrap)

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

"""The patient reply/previsit/handoff views keep unverified requests distinct."""
import pytest

import patient_context_view as pcv
from semantic_testkit import _message
from test_read_model import _artifact, _db, _hash_of

DAY = 86400
T0 = 1_790_000_000


@pytest.fixture
def store(tmp_path):
    db = _db(tmp_path, ())
    db.save_messages([_message(1, body="架空薬の残数確認をお願いします。")], project_id=1)
    db.db.execute("UPDATE messages SET posted_at_ts=? WHERE message_id=1", (T0,))
    db.db.commit()
    yield db
    db.close()


EVIDENCE = {"project_id": 1, "items": [], "as_of": None, "coverage": {}}


def test_unverified_request_is_not_listed_as_a_confirmed_unanswered_request(store):
    # The extraction marks the request unverified (e.g. negated/ungrounded);
    # structured_view shows it only as 依頼候補（未確認）. The patient views drop the flag.
    _artifact(store, "extract_llm", 1, {"requests": [{"to": "pharmacy", "action": "架空薬の残数確認",
                                                      "unverified": True}]},
              {"hash": _hash_of(store, 1)})
    item = pcv.replies(store.db, 1)["items"][0]
    unanswered = pcv.handoff(store.db, EVIDENCE)["unanswered"]
    assert item.get("unverified") is True or 1 not in [r["message_id"] for r in unanswered], item
    assert item["unverified"] is True and unanswered == []
    assert pcv.previsit(store.db, EVIDENCE, T0 + DAY)["unanswered"] == []


def test_undated_request_with_dated_thread_reply_reads_unknown_not_unanswered(tmp_path):
    # A request post without posted_at_ts cannot be ordered against thread replies:
    # a dated reply may answer it, so the evaluation must read unknown, never 記録なし.
    db = _db(tmp_path, ())
    try:
        db.save_messages([_message(1, body="残数確認をお願いします。")], project_id=1)
        db.save_messages([_message(2, parent=1, body="了解です、確認します。")], project_id=1)
        db.db.execute("UPDATE messages SET posted_at_ts=NULL WHERE message_id=1")
        db.db.execute("UPDATE messages SET sender_id=2,posted_at_ts=? WHERE message_id=2", (T0 + 100,))
        db.db.commit()
        _artifact(db, "extract_llm", 1, {"requests": [{"to": "pharmacy", "action": "残数確認"}]},
                  {"hash": _hash_of(db, 1)})
        item = pcv.replies(db.db, 1)["items"][0]
        assert item["reply_state"] is None
        assert item["reply_evaluation"] == "unavailable"
        assert "返信の記録を確認できない" in item["reply"]
    finally:
        db.close()


def test_undated_request_reply_does_not_mistake_the_thread_root_for_an_answer(tmp_path):
    # A request posted as a thread reply without posted_at_ts: the root it replies to
    # is structurally prior and can never be its answer — a thread of only root +
    # request must not read 評価未取得 because of the root alone.
    db = _db(tmp_path, ())
    try:
        db.save_messages([_message(1, body="今週の記録を共有します。")], project_id=1)
        db.save_messages([_message(2, parent=1, body="残数確認をお願いします。")], project_id=1)
        db.db.execute("UPDATE messages SET sender_id=2 WHERE message_id=1")
        db.db.execute("UPDATE messages SET posted_at_ts=NULL WHERE message_id=2")
        db.db.commit()
        _artifact(db, "extract_llm", 2, {"requests": [{"to": "pharmacy", "action": "残数確認"}]},
                  {"hash": _hash_of(db, 2)})
        item = pcv.replies(db.db, 1)["items"][0]
        assert item["reply_state"] is None
        assert item["reply_evaluation"] != "unavailable"
        assert "返信の記録なし" in item["reply"]
    finally:
        db.close()


def test_dated_request_with_undated_thread_reply_reads_unknown_not_unanswered(tmp_path):
    # The mirror case: the request is dated but the thread reply is not — the reply
    # cannot be proven later nor earlier, so the evaluation must read unknown.
    db = _db(tmp_path, ())
    try:
        db.save_messages([_message(1, body="残数確認をお願いします。")], project_id=1)
        db.save_messages([_message(2, parent=1, body="了解です、確認します。")], project_id=1)
        db.db.execute("UPDATE messages SET posted_at_ts=? WHERE message_id=1", (T0,))
        db.db.execute("UPDATE messages SET sender_id=2,posted_at_ts=NULL WHERE message_id=2")
        db.db.commit()
        _artifact(db, "extract_llm", 1, {"requests": [{"to": "pharmacy", "action": "残数確認"}]},
                  {"hash": _hash_of(db, 1)})
        item = pcv.replies(db.db, 1)["items"][0]
        assert item["reply_state"] is None
        assert item["reply_evaluation"] == "unavailable"
        assert "返信の記録を確認できない" in item["reply"]
    finally:
        db.close()

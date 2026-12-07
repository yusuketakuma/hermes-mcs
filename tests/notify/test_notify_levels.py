"""Patient notification levels keep urgent or undecided posts immediate."""
import notify_levels
from notify_testkit import _llm_extract, _msg, led

__all__ = ["led"]


def test_current_level_is_append_only_and_malformed_rows_fail_open(led):
    led.db.execute("INSERT INTO patient_notify_levels(project_id,level,actor,reason,changed_at) "
                   "VALUES(1,'digest_only','actor','合成',10)")
    led.db.execute("INSERT INTO patient_notify_levels(project_id,level,actor,reason,changed_at) "
                   "VALUES(1,'reduced','actor','合成',20)")
    led.db.commit()
    assert notify_levels.current_level(led.db, 1) == "reduced"
    assert notify_levels.current_level(led.db, 2) == "all"


def test_review_due_reads_only_the_current_row(led):
    for level, changed, review in (("digest_only", 10, 30), ("all", 20, 30)):
        led.db.execute("INSERT INTO patient_notify_levels(project_id,level,actor,reason,changed_at,review_after) "
                       "VALUES(1,?,?,?,?,?)", (level, "actor", "合成", changed, review))
    led.db.execute("INSERT INTO patient_notify_levels(project_id,level,actor,reason,changed_at,review_after) "
                   "VALUES(2,'digest_only','actor','合成',10,30)")
    led.db.commit()
    assert notify_levels.review_due(led.db, 31) == [(2, 30)]
    assert notify_levels.review_due(led.db, 29) == []


def test_unclear_or_missing_urgency_fails_open(led):
    _msg(led, 100)
    assert notify_levels.must_deliver_immediately(led.db, 100, {}) is True
    _llm_extract(led, 100, {"urgency": "unclear"})
    assert notify_levels.must_deliver_immediately(led.db, 100, {}) is True


def test_routine_post_without_requests_can_be_batched(led):
    _msg(led, 100)
    _llm_extract(led, 100, {"urgency": "routine", "requests": []})
    assert notify_levels.must_deliver_immediately(led.db, 100, {}) is False


def test_own_office_and_undecided_requests_stay_immediate(led):
    _msg(led, 100)
    _llm_extract(led, 100, {"urgency": "routine", "requests": [
        {"kind": "request", "to": "薬剤師", "action": "合成確認"}]})
    assert notify_levels.must_deliver_immediately(led.db, 100, {"signals": {}}) is True
    led.db.execute("DELETE FROM artifacts")
    _llm_extract(led, 100, {"urgency": "routine", "requests": [
        {"kind": "request", "to": "不明", "action": "合成確認"}]})
    assert notify_levels.must_deliver_immediately(led.db, 100, {"signals": {}}) is True


def test_other_profession_request_can_be_batched(led):
    _msg(led, 100)
    _llm_extract(led, 100, {"urgency": "routine", "requests": [
        {"kind": "request", "to": "医師", "action": "合成確認"}]})
    assert notify_levels.must_deliver_immediately(led.db, 100, {"signals": {}}) is False

"""全スレッド監視でもシグナルの30分優先条件と安全な対象範囲を維持する。"""
import json

import pytest

from common_testkit import ledger_fixture
import message_observations
import stamp_read
from signal_policy import resolved_thresholds

NOW = 1_800_000_000.0
DAY = 86400

# Independent correlated reference for signal priority; future posts are excluded.
OLD_SIGNAL_BRANCH = """
  SELECT m.message_id FROM messages m
  JOIN patients p ON p.project_id=m.project_id
  WHERE p.is_archived=0 AND m.body_state IS NOT 'deleted'
    AND m.posted_at_ts<=?
    AND EXISTS(SELECT 1 FROM artifacts a,json_each(
      CASE WHEN json_valid(a.content) THEN a.content ELSE '{}' END,'$.evidence.message_ids') e
      WHERE a.kind='signal_v1' AND json_valid(a.content) AND json_valid(a.meta)
        AND a.project_id=m.project_id AND e.value=m.message_id
        AND json_extract(a.content,'$.type')='pharmacist_request_unanswered'
        AND (json_extract(a.content,'$.state')='open'
          OR (json_extract(a.content,'$.state')='resolved'
            AND m.posted_at_ts>=?
            AND EXISTS(SELECT 1 FROM message_metadata cap,json_each(
              CASE WHEN json_valid(cap.content) THEN cap.content ELSE '{}' END,
              '$.reactions.value') r
              WHERE cap.message_id=m.message_id AND cap.source='capture'
                AND json_extract(r.value,'$.self_reacted')=1
                AND json_extract(r.value,'$.type') IN ('accepted','completed'))))
        AND NOT EXISTS(SELECT 1 FROM artifacts newer
          WHERE newer.kind=a.kind AND json_valid(newer.meta)
            AND json_extract(newer.meta,'$.key')=json_extract(a.meta,'$.key')
            AND newer.artifact_id>a.artifact_id))
  ORDER BY m.message_id
"""


led = ledger_fixture()


def _msg(db, mid, pid=1, ts=NOW):
    db.execute("INSERT INTO messages(message_id,project_id,posted_at_ts,body_text,"
               "content_hash,body_state) VALUES(?,?,?,?,?,'full')",
               (mid, pid, ts, "合成", f"{mid:064x}"))


def _sig(db, key, state, mids, pid=1, typ="pharmacist_request_unanswered"):
    db.execute("INSERT INTO artifacts(kind,project_id,content,meta,created_at)"
               " VALUES('signal_v1',?,?,?,?)",
               (pid, json.dumps({"type": typ, "state": state,
                                 "evidence": {"message_ids": mids}}),
                json.dumps({} if key is None else {"key": key}), NOW))


def _self_react(db, mid, kind="accepted"):
    db.execute("INSERT INTO message_metadata(message_id,source,content,checked_at)"
               " VALUES(?,'capture',?,?)",
               (mid, json.dumps({"reactions": {"value": [
                   {"type": kind, "count": 1, "self_reacted": True}]}}), NOW))


def test_signal_branch_matches_correlated_reference(led):
    db = led.db
    db.execute("INSERT INTO patients(project_id,patient_name,is_archived) VALUES(1,'合成A',0)")
    db.execute("INSERT INTO patients(project_id,patient_name,is_archived) VALUES(2,'合成B',0)")
    old_ts = NOW - 400 * DAY  # outside any fyi_max_age_d window
    for mid in range(1, 15):
        _msg(db, mid, ts=old_ts if mid in (4, 9) else NOW - 5 * DAY)
    _msg(db, 20, pid=2, ts=NOW - 5 * DAY)
    _sig(db, "open", "open", [1, 2])
    _sig(db, "resolved-in", "resolved", [3])          # self-reacted, recent
    _sig(db, "resolved-old", "resolved", [4])         # self-reacted, too old
    _sig(db, "resolved-noreact", "resolved", [5])
    _sig(db, "superseded", "open", [6])
    _sig(db, "superseded", "resolved", [7])           # latest wins; 6 dropped
    _sig(db, "reopened", "resolved", [8])
    _sig(db, "reopened", "open", [8, 9])
    _sig(db, "other-type", "open", [10], typ="family_concern")
    _sig(db, None, "open", [11])                      # no key: always latest
    _sig(db, None, "open", [12])
    _sig(db, "wrong-room", "open", [20], pid=1)       # project mismatch
    _sig(db, "string-id", "open", ["13"])
    for mid in (3, 4, 7):
        _self_react(db, mid)
    _self_react(db, 14, "viewed")
    _sig(db, "viewed", "resolved", [14])
    # All threads are normally watched, but five-day-old threads use a
    # six-hour interval. At 30 minutes only signal-priority posts are due.
    db.execute("INSERT INTO message_metadata(message_id,source,content,checked_at) "
               "SELECT message_id,'shadow','{}',? FROM messages", (NOW - 1800,))
    _msg(db, 21, ts=NOW + 1)
    _sig(db, "future", "open", [21])
    _msg(db, 22, ts=NOW - 5 * DAY)
    db.execute("UPDATE messages SET body_state='deleted' WHERE message_id=22")
    _sig(db, "deleted", "open", [22])
    db.execute("INSERT INTO patients(project_id,patient_name,is_archived) VALUES(3,'合成C',1)")
    _msg(db, 23, pid=3, ts=NOW - 5 * DAY)
    _sig(db, "archived", "open", [23], pid=3)
    db.commit()

    cutoff = NOW - resolved_thresholds(db)["fyi_max_age_d"] * DAY
    expected = [r[0] for r in db.execute(OLD_SIGNAL_BRANCH, (NOW, cutoff,))]
    got = [r["message_id"] for r in message_observations.metadata_watch_targets(led.db, limit=-1, now=NOW)]
    # 9's thread is 400 days old: outside the 7-day forcing window its priority
    # no longer compresses the interval to 30 minutes, so it is not due yet.
    # Every younger signal-priority post still matches the correlated reference.
    assert expected == [1, 2, 3, 7, 8, 9, 11, 12, 13]
    assert got == [m for m in expected if m != 9]
    assert got == [1, 2, 3, 7, 8, 11, 12, 13]
    # past the last tier an open request stays watched at that tier's interval
    later = NOW - 1800 + message_observations.METADATA_REFRESH_TIERS[-1][1]
    assert 9 not in [r["message_id"] for r in message_observations.metadata_watch_targets(
        led.db, limit=-1, now=later - 1)]
    assert 9 in [r["message_id"] for r in message_observations.metadata_watch_targets(
        led.db, limit=-1, now=later)]


def test_priority_posts_are_read_before_never_read_and_overdue_posts(led):
    """With more posts due than one tick reads, an open pharmacist request
    is read first, ahead of never-read and longer-overdue posts."""
    db = led.db
    db.execute("INSERT INTO patients(project_id,patient_name,is_archived) VALUES(1,'合成A',0)")
    for mid in (1, 2, 3):
        _msg(db, mid, ts=NOW - 5 * DAY)
    _sig(db, "open", "open", [3])
    # 1 was never read; 2 is long overdue; 3 is due only by its 30-minute priority
    db.execute("INSERT INTO message_metadata(message_id,source,content,checked_at) "
               "VALUES(2,'shadow','{}',?),(3,'shadow','{}',?)", (NOW - 30 * DAY, NOW - 1800))
    db.commit()
    got = [r["message_id"] for r in message_observations.metadata_watch_targets(led.db, limit=-1, now=NOW)]
    # before the change: [1, 2, 3]
    assert got == [3, 1, 2]
    assert [r["message_id"] for r in message_observations.metadata_watch_targets(
        led.db, limit=1, now=NOW)] == [3]


def test_priority_posts_take_at_most_half_of_a_tick(led):
    """Priority posts lead but take at most half of a tick's reads, so a busy
    unacked thread never keeps ordinary posts from their first read; with
    too few ordinary posts the rest of the tick goes back to priority."""
    db = led.db
    db.execute("INSERT INTO patients(project_id,patient_name,is_archived) VALUES(1,'合成A',0)")
    for mid in range(1, 8):
        _msg(db, mid, ts=NOW - 5 * DAY)
    _sig(db, "open", "open", [3, 4, 5, 6, 7])
    db.commit()
    def pick(limit):
        return [r["message_id"] for r in message_observations.metadata_watch_targets(
            led.db, limit=limit, now=NOW)]
    assert pick(4) == [3, 4, 1, 2]
    assert pick(6) == [3, 4, 5, 1, 2, 6]
    assert pick(-1) == [3, 4, 5, 6, 7, 1, 2]


@pytest.mark.parametrize("hour,cap", [(0, 8), (1, 24), (4, 24), (5, 8), (13, 8)])
def test_tick_cap_is_larger_only_in_the_quiet_night_hours(hour, cap):
    from datetime import datetime
    from site_time import JST
    at = datetime(2026, 12, 6, hour, 30, tzinfo=JST).timestamp()
    assert message_observations.metadata_tick_cap(at) == cap


@pytest.mark.parametrize("element", ["synthetic", "{broken"])
@pytest.mark.parametrize("selector", ["watch", "actors"])
def test_invalid_reaction_element_does_not_abort_metadata_selectors(led, element, selector):
    from message_observations import get_message_metadata

    db = led.db
    db.execute("INSERT INTO patients(project_id,is_archived) VALUES(1,0)")
    _msg(db, 1, ts=NOW - 5 * DAY)
    _sig(db, "synthetic", "resolved", [1])
    raw = json.dumps({"reactions": {"value": [element, {
        "type": "accepted", "count": 1, "self_reacted": True}], "observed_at": NOW}})
    db.execute("INSERT INTO message_metadata(message_id,source,content,checked_at) "
               "VALUES(1,'capture',?,?)", (raw, NOW))
    db.execute("INSERT INTO message_metadata(message_id,source,content,checked_at) "
               "VALUES(1,'shadow','{}',?)", (NOW - 1800,))
    db.commit()
    # This is only a fetch selector; malformed metadata stays invalid in display.
    assert get_message_metadata(db, 1)["reactions_status"] == "invalid"
    targets = (message_observations.metadata_watch_targets(led.db, now=NOW) if selector == "watch"
               else stamp_read.reaction_actor_targets(led.db, now=NOW))
    assert [r["message_id"] for r in targets] == [1]

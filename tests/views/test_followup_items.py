"""Synthetic contracts for durable follow-up inbox items."""
import json
import time

import pytest

import followup_items
from common_testkit import make_ledger


def _signal(pid, state):
    return json.dumps({"project_id": pid, "state": state, "type": "request_overdue",
                       "evidence": {"message_ids": []}, "detected_at": 1000}, ensure_ascii=False)


def test_sync_opens_closes_and_reopens_one_stable_item(tmp_path):
    led = make_ledger(tmp_path)
    try:
        with led.db:
            led.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'合成患者')")
            led.artifact_add_tx("signal_v1", _signal(1, "open"), project_id=1,
                                meta={"key": "synthetic-key", "type": "request_overdue"})
        first = followup_items.sync(led.db, {}, now=2000)
        assert first["opened"] == 1
        row = led.db.execute("SELECT * FROM followup_items").fetchone()
        assert row["kind"] == "signal" and len(row["item_id"]) == 32
        assert "patient_name" not in row.keys()
        with led.db:
            led.artifact_add_tx("signal_v1", _signal(1, "resolved"), project_id=1,
                                meta={"key": "synthetic-key", "type": "request_overdue"})
        second = followup_items.sync(led.db, {}, now=3000)
        assert second["closed"] == 1
        assert led.db.execute("SELECT closed_at FROM followup_items").fetchone()[0] == 3000
        with led.db:
            led.artifact_add_tx("signal_v1", _signal(1, "open"), project_id=1,
                                meta={"key": "synthetic-key", "type": "request_overdue"})
        third = followup_items.sync(led.db, {}, now=4000)
        assert third["reopened"] == 1 and third["opened"] == 0
        again = led.db.execute("SELECT item_id,closed_at FROM followup_items").fetchone()
        assert again["item_id"] == row["item_id"] and again["closed_at"] is None
    finally:
        led.close()


def test_closed_items_are_retained_then_deleted(tmp_path):
    led = make_ledger(tmp_path)
    try:
        with led.db:
            led.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'合成患者')")
            led.db.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,priority,"
                           "first_seen_at,last_seen_at,closed_at) "
                           "VALUES(?,?,?,?,?,?,?,?)",
                           ("a" * 32, "signal:old", "signal", 1, 10, 1, 2, 100))
        followup_items.sync(led.db, {}, now=100 + followup_items.RETENTION_S)
        assert led.db.execute("SELECT count(*) FROM followup_items").fetchone()[0] == 1
        followup_items.sync(led.db, {}, now=101 + followup_items.RETENTION_S)
        assert led.db.execute("SELECT count(*) FROM followup_items").fetchone()[0] == 0
    finally:
        led.close()


def test_rows_page_filter_and_expose_no_post_body(tmp_path):
    led = make_ledger(tmp_path)
    try:
        with led.db:
            led.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'合成患者')")
        now = time.time()
        for index, (kind, priority) in enumerate((("urgent", 3), ("mention", 5), ("task", 4)), 1):
            led.db.execute(
                "INSERT INTO followup_items(item_id,source_key,kind,project_id,message_id,signal_key,priority,"
                "first_seen_at,last_seen_at,closed_at) VALUES(?,?,?,?,NULL,NULL,?,?,?,NULL)",
                (f"{index:032x}", f"test:{index}", kind, 1, priority, now - 100, now - index))
        first = followup_items.rows(led.db, limit=2, now=now)
        assert [row["kind"] for row in first["items"]] == ["urgent", "task"]
        assert first["next_cursor"]
        second = followup_items.rows(led.db, limit=2, cursor=first["next_cursor"], now=now)
        assert [row["kind"] for row in second["items"]] == ["mention"] and second["next_cursor"] is None
        assert all("body" not in row and row["title"] and row["reason"] and row["age_s"] >= 100 for row in first["items"])
        only = followup_items.rows(led.db, kinds=["mention"], now=now)
        assert [row["kind"] for row in only["items"]] == ["mention"]
        with pytest.raises(ValueError, match="bad_arguments"):
            followup_items.rows(led.db, kinds=["not-a-kind"])
    finally:
        led.close()

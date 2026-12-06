"""Synthetic-only daily aggregation of repeat operational update notices."""
import json
import sys

import pytest

from ledger import Ledger
import mcs_util
import notify_flush
import notify_ops_aggregation
import notify_sender
import notify_system_text


@pytest.fixture
def led(tmp_path):
    ledger = Ledger(str(tmp_path / "ledger.db"))
    yield ledger
    ledger.close()


def _flush(led, monkeypatch):
    monkeypatch.setattr(notify_flush, "_config", lambda: {"notify_system_target": "local"})
    monkeypatch.setattr(mcs_util, "hermes_exe", lambda _: sys.executable)
    sent = []
    monkeypatch.setattr(notify_sender, "send", lambda argv, content, *a, **k: sent.append(content))
    return notify_flush.flush(led), sent


def test_repeat_informational_update_notice_becomes_one_daily_summary_and_rows_remain(led, monkeypatch):
    ids = [led.outbox_add("update_notice", None, {"text": "合成", "notice_code": "applied"}) for _ in range(3)]
    result, sent = _flush(led, monkeypatch)
    assert result["sent"] == 1 and result["suppressed"] == 2 and result["failed"] == 0 and result["skipped"] == 0
    rows = [led.db.execute("SELECT state,payload FROM notify_outbox WHERE event_id=?", (event,)).fetchone() for event in ids]
    assert [row["state"] for row in rows] == ["accepted", "suppressed", "suppressed"]
    first = json.loads(rows[0]["payload"])
    second = json.loads(rows[1]["payload"])
    third = json.loads(rows[2]["payload"])
    assert first["ops_aggregate"]["notice_code"] == "applied"
    assert first["ops_aggregate"]["count"] == 3
    assert first["ops_aggregate"]["first_event_id"] == ids[0]
    assert "ops_aggregate" not in second and "ops_aggregate" not in third
    assert len(sent) == 1
    assert "重複整理: 同じ種類の通知は今日すでに3件記録され" in sent[0]
    assert "今日の同じ種類の通知は省略します" in sent[0]


def test_action_required_update_notices_stay_immediate(led, monkeypatch):
    for _ in range(2):
        led.outbox_add("update_notice", None, {"text": "合成", "notice_code": "rollback_failed"})
    result, sent = _flush(led, monkeypatch)
    assert result["sent"] == 2 and result["suppressed"] == 0
    assert len(sent) == 2 and all("重複整理" not in text for text in sent)
    assert not led.db.execute("SELECT 1 FROM notify_outbox WHERE state='suppressed'").fetchone()


def test_same_notice_code_is_aggregated_even_when_content_differs(led, monkeypatch):
    led.outbox_add("update_notice", None, {"text": "一つ目", "notice_code": "applied"})
    led.outbox_add("update_notice", None, {"text": "別内容", "notice_code": "applied"})
    result, sent = _flush(led, monkeypatch)
    assert result["sent"] == 1 and result["suppressed"] == 1
    assert len(sent) == 1 and "同じ種類の通知は今日すでに2件記録され" in sent[0]


def test_requeued_summary_recount_includes_rows_already_suppressed(led, monkeypatch):
    ids = [led.outbox_add("update_notice", None, {"text": "合成", "notice_code": "applied"}) for _ in range(3)]
    monkeypatch.setattr(notify_flush, "_config", lambda: {"notify_system_target": "local"})
    monkeypatch.setattr(mcs_util, "hermes_exe", lambda _: sys.executable)
    calls = {"count": 0}
    def budget_once(argv, content, *args, **kwargs):
        calls["count"] += 1
        raise notify_sender.SendBudget("send_budget_insufficient")
    monkeypatch.setattr(notify_sender, "send", budget_once)
    first = notify_flush.flush(led)
    assert first["sent"] == 0 and first["suppressed"] == 2 and first["skipped"] == 1
    sent = []
    monkeypatch.setattr(notify_sender, "send", lambda argv, content, *a, **k: sent.append(content))
    second = notify_flush.flush(led)
    assert second["sent"] == 1 and len(sent) == 1
    row = led.db.execute("SELECT payload FROM notify_outbox WHERE event_id=?", (ids[0],)).fetchone()
    assert json.loads(row["payload"])["ops_aggregate"]["count"] == 3


def test_duplicate_with_send_progress_is_never_suppressed(led, monkeypatch):
    led.outbox_add("update_notice", None, {"text": "合成", "notice_code": "applied"})
    second = led.outbox_add("update_notice", None, {"text": "合成", "notice_code": "applied"})
    led.outbox_progress(second, 0, [], "synthetic")
    result, sent = _flush(led, monkeypatch)
    assert result["sent"] == 2 and result["suppressed"] == 0
    assert len(sent) == 2
    assert led.db.execute("SELECT state FROM notify_outbox WHERE event_id=?", (second,)).fetchone()["state"] == "accepted"


def test_aggregation_policy_partitions_every_update_notice_code(led):
    known = set(notify_system_text._UPDATE_TEXT)
    routine = notify_ops_aggregation.ROUTINE_UPDATE_NOTICE_CODES
    immediate = notify_ops_aggregation.ACTION_REQUIRED_UPDATE_NOTICE_CODES
    assert known == routine | immediate and not routine & immediate
    assert {"rollback_failed", "recovery_required", "unknown"} <= immediate


def test_aggregation_never_touches_patient_notification_rows(led):
    before = led.outbox_add("new_messages", 11, {"message_ids": [1]})
    action, replacement, suppressed = notify_ops_aggregation.prepare_update_notice(
        led, led.db.execute("SELECT * FROM notify_outbox WHERE event_id=?", (before,)).fetchone())
    assert (action, replacement, suppressed) == ("send", None, 0)
    row = led.db.execute("SELECT state,payload FROM notify_outbox WHERE event_id=?", (before,)).fetchone()
    assert row["state"] == "pending" and json.loads(row["payload"]) == {"message_ids": [1]}

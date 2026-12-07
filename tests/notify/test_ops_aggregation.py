"""Synthetic-only daily aggregation of repeat operational update notices."""
import json
import sys
import time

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
    ids = [led.outbox_add("update_notice", None, {"text": "合成", "notice_code": "applied"}) for _ in range(5)]
    action_ids = [led.outbox_add("update_notice", None, {"text": "要操作", "notice_code": "rollback_failed"})
                  for _ in range(2)]
    result, sent = _flush(led, monkeypatch)
    assert result["sent"] == 3 and result["suppressed"] == 4 and result["failed"] == 0 and result["skipped"] == 0
    rows = [led.db.execute("SELECT state,payload FROM notify_outbox WHERE event_id=?", (event,)).fetchone() for event in ids]
    assert [row["state"] for row in rows] == ["accepted", "suppressed", "suppressed", "suppressed", "suppressed"]
    action_rows = [led.db.execute("SELECT state,payload FROM notify_outbox WHERE event_id=?", (event,)).fetchone()
                   for event in action_ids]
    assert [row["state"] for row in action_rows] == ["accepted", "accepted"]
    first = json.loads(rows[0]["payload"])
    duplicates = [json.loads(row["payload"]) for row in rows[1:]]
    assert first["ops_aggregate"]["notice_code"] == "applied"
    assert first["ops_aggregate"]["count"] == 5
    assert first["ops_aggregate"]["first_event_id"] == ids[0]
    assert all("ops_aggregate" not in payload for payload in duplicates)
    assert len(sent) == 3
    assert "重複整理: 同じ種類の通知は今日すでに5件記録され" in sent[0]
    assert "今日の同じ種類の通知は省略します" in sent[0]
    assert sum("重複整理" in text for text in sent) == 1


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


def test_same_notice_code_on_a_previous_day_is_not_aggregated(led, monkeypatch):
    first = led.outbox_add("update_notice", None, {"text": "前日", "notice_code": "applied"})
    led.db.execute("UPDATE notify_outbox SET created_at=? WHERE event_id=?", (time.time() - 90000, first))
    led.db.commit()
    led.outbox_add("update_notice", None, {"text": "今日", "notice_code": "applied"})
    result, sent = _flush(led, monkeypatch)
    assert result["sent"] == 2 and result["suppressed"] == 0
    assert len(sent) == 2 and all("重複整理" not in text for text in sent)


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
    action, replacement, suppressed = notify_ops_aggregation.prepare_operational_notice(
        led, led.db.execute("SELECT * FROM notify_outbox WHERE event_id=?", (before,)).fetchone())
    assert (action, replacement, suppressed) == ("send", None, 0)
    row = led.db.execute("SELECT state,payload FROM notify_outbox WHERE event_id=?", (before,)).fetchone()
    assert row["state"] == "pending" and json.loads(row["payload"]) == {"message_ids": [1]}


def test_operational_notification_policy_table_is_explicit():
    rows = notify_ops_aggregation.OPERATIONAL_NOTIFICATION_POLICY
    keys = [(row["family"], row["type"]) for row in rows]
    assert len(keys) == len(set(keys))
    by_key = dict(zip(keys, rows))
    assert {key for key, row in by_key.items() if row["classification"] == "daily_summary"} == {
        ("update_notice", "available"), ("update_notice", "applied"), ("update_notice", "recovery_completed"),
        ("system_alert", "backup_receipt")}
    assert {key[1] for key in keys if key[0] == "update_notice" and by_key[key]["classification"] == "immediate"} == {
        "aborted", "rolled_back", "rollback_failed", "recovery_required", "runtime_rolled_back",
        "gateway_restart_failed", "lineworks_restart_failed", "standalone_restart_failed",
        "delivery_reconcile_held", "drug_master_changed", "drug_insert_changed", "unknown"}
    assert {key[1] for key in keys if key[0] == "update_notice"} == set(notify_system_text._UPDATE_TEXT)
    assert by_key[("system_alert", "backup_receipt")]["classification"] == "daily_summary"
    assert notify_ops_aggregation.operational_classification("system_alert", "backup_receipt") == "daily_summary"
    for kind in notify_sender.SYSTEM_ALERT_KINDS - {"update_notice", "backup_receipt"}:
        assert by_key[("system_alert", kind)]["classification"] == "immediate"
        assert notify_ops_aggregation.operational_classification("system_alert", kind) == "immediate"
    assert by_key[("health_watch", "*")]["classification"] == "immediate"
    assert by_key[("health_watch", "*")]["delivery"] == "direct"
    assert by_key[("card_notice", "daily_digest")]["classification"] == "patient_notice"
    assert by_key[("card_notice", "urgent_notice")]["classification"] == "patient_notice"
    for family in ("update_notice", "system_alert", "health_watch", "card_notice"):
        assert notify_ops_aggregation.operational_classification(family, "future_uncatalogued_type") == "immediate"


def test_every_known_health_watch_reason_stays_immediate_and_unknown_reasons_default_immediate():
    import health_alert_text

    assert health_alert_text._REASON_JA
    for reason in health_alert_text._REASON_JA:
        assert notify_ops_aggregation.operational_classification("health_watch", reason) == "immediate"
    assert notify_ops_aggregation.operational_classification("health_watch", "future_reason") == "immediate"
    assert notify_ops_aggregation.OPS_NOTICE_POLICY["health_watch"]["summary"] == frozenset()


def test_card_notice_types_are_fixed_as_patient_notices_outside_ops_aggregation():
    import notify_cards

    assert notify_cards.NOTICE_KINDS
    for kind in notify_cards.NOTICE_KINDS | {"urgent_notice"}:
        assert notify_ops_aggregation.operational_classification("card_notice", kind) == "patient_notice"
        assert kind not in notify_ops_aggregation.ROUTINE_UPDATE_NOTICE_CODES

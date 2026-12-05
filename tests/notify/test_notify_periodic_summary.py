"""🗒 まとめ配信 — one record per configured slot, each post reported once,
built from stored extraction only, sent to its own channel. Synthetic temp ledger only."""
from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import pytest

import mcs_config
import notify_flush
import notify_sender
import notify_periodic_summary as summary
import summary_schedule
from notify_testkit import _at, _llm_extract, _msg, _patient, led
from semantic_send_gate import DeferredSend, StaleSend

__all__ = ["led"]

DAY = "2026-10-01"          # a Thursday
ON = {"notify_target": "discord:1", "periodic_summary": {"enabled": True, "target": "discord:2"},
      "signals": {"self_organizations": ["みどり薬局"]}}
T = _at(DAY, 12, 3)


def _post(led, mid, at, *, pid=1, body="本文", org="", facts=None):
    _msg(led, mid, pid=pid, body=body, org=org, ts=int(at))
    led.db.execute("UPDATE messages SET first_seen=? WHERE message_id=?", (at, mid))
    led.db.commit()
    if facts is not None:
        _llm_extract(led, mid, facts, pid=pid)


def _events(led):
    return led.db.execute("SELECT * FROM notify_outbox WHERE kind='periodic_summary' "
                          "ORDER BY event_id").fetchall()


def _records(led):
    return [json.loads(r["content"]) for r in led.db.execute(
        "SELECT content FROM artifacts WHERE kind='periodic_summary' ORDER BY artifact_id")]


def _text(led, at=-1):
    return json.loads(_events(led)[at]["payload"])["text"]


def _settings(**block):
    return summary.settings({"periodic_summary": {"enabled": True, **block}})


def test_default_schedule_is_hourly_from_8_to_20_every_day():
    s = _settings()
    assert summary_schedule.due_slot(s, _at(DAY, 7, 59)) is None
    assert summary_schedule.due_slot(s, _at(DAY, 12, 3)).isoformat() == "2026-10-01T12:00:00+09:00"
    assert summary_schedule.due_slot(s, _at(DAY, 23, 0)).hour == 20
    assert summary_schedule.next_slot(s, _at(DAY, 20, 0)).isoformat() == "2026-10-02T08:00:00+09:00"
    assert summary.settings({"periodic_summary": {}}) is None


def test_weekday_holiday_and_listed_holiday_rules():
    s = _settings(schedule=[
        {"days": "weekday", "start": "08:00", "end": "20:00", "interval_min": 45},
        {"days": "all", "times": ["07:30"]},
        {"days": "holiday", "times": ["12:00", "18:00"]}], holidays=["2026-10-02"])
    assert summary_schedule._day_slots(s, date(2026, 10, 1))[:4] == [450, 480, 525, 570]
    for day in ("2026-10-02", "2026-10-03"):         # a listed holiday, a Saturday
        assert summary_schedule._day_slots(s, date.fromisoformat(day)) == [450, 720, 1080]
    # Thursday 20:00 → the listed holiday's 07:30
    assert summary_schedule.next_slot(s, _at(DAY, 20, 0)).isoformat() == "2026-10-02T07:30:00+09:00"


def test_a_slot_just_before_midnight_is_still_sent_after_it():
    s = _settings(schedule=[{"days": "all", "times": ["23:55"]}])
    assert summary_schedule.due_slot(s, _at("2026-10-02", 0, 5)).isoformat() == "2026-10-01T23:55:00+09:00"
    assert summary_schedule.due_slot(s, _at("2026-10-02", 0, 25)).isoformat() == "2026-10-01T23:55:00+09:00"
    assert summary_schedule.due_slot(s, _at("2026-10-02", 0, 26)) is None
    assert summary_schedule.due_slot(s, _at("2026-10-02", 23, 55)).isoformat() == "2026-10-02T23:55:00+09:00"


def test_the_summary_channel_must_differ_from_the_patient_and_ops_channels():
    for key in ("notify_target", "notify_system_target"):
        errors, _warnings = mcs_config.validate_config(
            {key: "slack:C00000002", "periodic_summary": {"enabled": True, "target": "slack:C00000002"}})
        assert any(e.startswith("periodic_summary.target:") for e in errors)


def test_a_disabled_summary_keeps_no_destination():
    cfg = {"notify_target": "slack:C00000001", "notify_system_target": "slack:C00000002",
           "periodic_summary": {"enabled": False, "target": "slack:C00000003"}}
    assert summary_schedule.target(cfg) is None
    assert notify_sender.target(cfg, "periodic_summary") is None
    assert notify_sender.target(cfg, "run_failed") == "slack:C00000002"


@pytest.mark.parametrize("block,key", [
    ({"enabled": "yes"}, "enabled"),
    ({"schedule": []}, "schedule"),
    ({"schedule": [{"days": "sunday", "times": ["07:30"]}]}, "schedule[0]"),
    ({"schedule": [{"times": ["7:30"]}]}, "schedule[0]"),
    ({"schedule": [{"times": ["07:30"], "interval_min": 30}]}, "schedule[0]"),
    ({"schedule": [{"start": "08:00", "end": "20:00", "interval_min": 5}]}, "schedule[0]"),
    ({"schedule": [{"start": "20:00", "end": "08:00", "interval_min": 60}]}, "schedule[0]"),
    ({"holidays": ["2026-13-01"]}, "holidays"),
    ({"holidays": ["2027-W01-1"]}, "holidays"),
    ({"target": "general"}, "target"),
])
def test_invalid_blocks_are_config_errors_and_turn_the_summary_off(block, key):
    errors, _warnings = mcs_config.validate_config({"periodic_summary": block})
    assert any(e.startswith(f"periodic_summary.{key}:") for e in errors)
    assert summary.settings({"periodic_summary": {"enabled": True, **block}}) is None


def test_once_per_slot_into_the_dedicated_channel_only(led):
    assert summary.maybe_issue(led, ON, now=_at(DAY, 7, 0)) == 0
    assert summary.maybe_issue(led, {**ON, "periodic_summary": {"target": "discord:2"}}, now=T) == 0
    assert summary.maybe_issue(led, ON, now=T) == 1
    assert summary.maybe_issue(led, ON, now=T + 600) == 0
    [record] = _records(led)
    assert record["slot"] == "2026-10-01T12:00:00+09:00"
    assert (record["since"], record["until"]) == (T - 3600, T)
    [ev] = _events(led)
    assert ev["route"] == "text" and ev["project_id"] is None
    assert "新しい投稿はありません。" in _text(led)
    assert "12:03以降の投稿は、次回（13:00）のまとめで確認します。" in _text(led)
    assert notify_sender.target(ON, "periodic_summary") == "discord:2"
    assert notify_sender.target(ON, "new_messages") == "discord:1"


def test_without_a_dedicated_channel_the_record_is_kept_and_nothing_is_sent(led):
    cfg = {"notify_target": "discord:1", "periodic_summary": {"enabled": True}}
    assert notify_sender.target(cfg, "periodic_summary") is None
    assert summary.maybe_issue(led, cfg, now=T) == 1
    assert len(_records(led)) == 1 and _events(led) == []


def test_a_summary_never_shares_a_patient_card_or_ops_channel():
    cfg = {"notify_target": "slack:C00000001", "notify_system_target": "slack:C00000002",
           "notify": {"interactive": "slack", "slack": {"channel_id": "C00000004"}},
           "periodic_summary": {"enabled": True, "target": "slack:C00000002"}}
    for shared in ("slack:C00000001", "slack:C00000002", "slack:C00000004"):
        cfg["periodic_summary"]["target"] = shared        # a hand-edited config skips validation
        assert notify_sender.target(cfg, "periodic_summary") is None
        assert any(e.startswith("periodic_summary.target:") for e in mcs_config.validate_config(cfg)[0])
    assert notify_sender.target(cfg, "run_failed") == "slack:C00000002"
    cfg["periodic_summary"]["target"] = "slack:C00000003"
    assert notify_sender.target(cfg, "periodic_summary") == "slack:C00000003"
    assert notify_sender.target(cfg, "run_failed") == "slack:C00000002"


def test_sections_counts_and_one_place_per_post(led):
    _patient(led, 1, name="合成 太郎")
    _patient(led, 2, name="合成 花子")
    _post(led, 100, T - 3000, facts={
        "summary": "便秘薬の服用後に排便あり", "meds": [{"name": "合成薬A"}]})
    _post(led, 101, T - 2900, pid=2, facts={
        "summary": "契約書を家族へ渡した"}, org="みどり薬局")
    _post(led, 102, T - 2800, facts={
        "summary": "総合病院へ入院。合成薬Aは継続", "events": ["admission"],
        "meds": [{"name": "合成薬A"}]})
    _post(led, 103, T - 2700, pid=2, facts={
        "summary": "自宅でお看取り", "events": ["eol", "admission"]})
    _post(led, 104, T - 2600, facts={"summary": "入浴介助を実施"})
    _post(led, 105, T - 2500, facts={"summary": "残薬の確認をお願いしたい"})
    _post(led, 106, T - 2400, body="")                     # attachment only
    _post(led, 107, T - 2300, body="秘密の本文")            # never summarized
    _post(led, 108, T - 2200, facts={
        "summary": "薬剤師へ確認依頼", "requests": [{"to": "薬剤師", "action": "確認"}]})
    _post(led, 109, T - 2100, facts={"events": ["admission"]})              # a projection: facts, no summary
    _post(led, 110, T - 30 * 86400, facts={"summary": "前の投稿"})          # before the window
    _post(led, 111, T - 60, facts={"summary": "履歴取得の投稿"})
    led.db.execute("UPDATE messages SET posted_at_ts=? WHERE message_id=111", (T - 30 * 86400,))
    led.db.commit()
    assert summary.maybe_issue(led, ON, now=T) == 1
    text = _text(led)
    assert "新着 10件" in text
    assert ("**💊 薬局に関係する内容（3件）**\n• **合成 太郎** （11:13）　便秘薬の服用後に排便あり\n"
            "• **合成 太郎** （11:21）　残薬の確認をお願いしたい\n• **合成 太郎** （11:26）　薬剤師へ確認依頼") in text
    assert "**🏠 みどり薬局に関係する内容（1件）**\n• **合成 花子** （11:14）　契約書を家族へ渡した" in text
    assert ("**🏥 入院の連絡（2件）**\n• **合成 太郎** （11:16）　総合病院へ入院。合成薬Aは継続\n"
            "• **合成 太郎** （11:28）　区分: 入院") in text   # no summary text: the card's lines
    assert "**🕊 ご逝去・お看取り（1件）**\n• **合成 花子** （11:18）　自宅でお看取り" in text
    assert "**⏳ 要約がまだない投稿（1件）**\n• **合成 太郎** （11:24）" in text
    assert "薬局に関係しない投稿は1件でした。" in text
    assert "添付だけの投稿は1件ありました（添付の中身は読んでいません）。" in text
    for absent in ("秘密の本文", "前の投稿", "履歴取得の投稿", "入浴介助", "ありません"):
        assert absent not in text
    # the stored record identifies rooms by id; names are resolved only when rendered
    [record] = _records(led)
    assert not {"太郎", "花子"} & set(json.dumps(record, ensure_ascii=False).split())
    assert "太郎" not in json.dumps(record, ensure_ascii=False)
    assert {e["project_id"] for e in record["entries"]} == {1, 2}


def test_summary_target_words_follow_the_own_profession(led):
    """#520: the summary uses the same centralized own-office target words."""
    cfg = {"notify_target": "discord:1",
           "periodic_summary": {"enabled": True, "target": "discord:2"},
           "signals": {"self_professions": ["看護師"]}}
    _patient(led, 1, name="合成 太郎")
    _post(led, 100, T - 3000, facts={
        "summary": "訪問の確認", "requests": [{"to": "訪問看護ステーション", "action": "確認"}]})
    _post(led, 101, T - 2900, facts={
        "summary": "場所の確認", "requests": [{"to": "薬剤師", "action": "確認"}]})
    assert summary.maybe_issue(led, cfg, now=T) == 1
    [record] = _records(led)
    assert [(e["message_id"], e["section"]) for e in record["entries"]] == [(100, "pharmacy")]
    assert record["other"] == 1


def test_only_statements_about_the_patient_now_pick_a_section(led):
    _patient(led)
    _post(led, 100, T - 600, facts={"summary": "合成薬Aは使っていない", "meds": [
        {"name": "合成薬A", "negated": True}, {"name": "合成薬B", "subject": "family"}]})
    _post(led, 101, T - 500, facts={"summary": "先月の経過を共有", "events": ["admission"], "event_records": [
        {"kind": "admission", "status": "past"}, {"kind": "admission", "subject": "family"},
        {"kind": "eol", "negated": True}]})
    _post(led, 102, T - 400, facts={"summary": "本日入院", "event_records": [{"kind": "admission"}]})
    assert summary.maybe_issue(led, ON, now=T) == 1
    text = _text(led)
    assert "**🏥 入院の連絡（1件）**\n• **患者A** （11:56）　本日入院" in text
    assert "薬局に関係しない投稿は2件でした。" in text and "ご逝去" not in text


def test_posts_the_patient_notification_leaves_out_are_left_out(led):
    _patient(led, 1)
    _patient(led, 2, name="合成 花子", archived=1)
    facts = {"summary": "残薬の確認", "meds": [{"name": "合成薬A"}]}
    _post(led, 100, T - 600, pid=2, facts=facts)                       # archived room
    _post(led, 101, T - 500, facts=facts)
    _post(led, 102, T - 400, facts=facts)
    _post(led, 103, T - 300, facts=facts)
    led.db.execute("UPDATE messages SET notify_age_excluded=1 WHERE message_id=101")
    led.db.execute("UPDATE messages SET posted_at_ts=? WHERE message_id=102", (T - 3 * 3600,))
    led.db.execute("DELETE FROM messages WHERE message_id=104")
    led.db.commit()
    assert summary.maybe_issue(led, {**ON, "notify_max_age_h": 2}, now=T) == 1
    text = _text(led)
    assert "新着 1件" in text and "合成 花子" not in text


def test_next_window_starts_where_the_last_record_ended(led):
    _patient(led)
    _post(led, 100, T - 600, facts={"summary": "一度伝えた内容", "meds": [{"name": "合成薬A"}]})
    assert summary.maybe_issue(led, ON, now=T) == 1
    # the chat copy failing does not bring the post back: the record is what was reported
    led.db.execute("UPDATE notify_outbox SET state='failed',next_try=NULL")
    led.db.commit()
    _post(led, 101, T + 600, facts={"summary": "新しい内容", "meds": [{"name": "合成薬A"}]})
    assert summary.maybe_issue(led, ON, now=_at(DAY, 13, 1)) == 1
    second = _records(led)[-1]
    assert second["since"] == T
    assert "新着 1件" in _text(led) and "一度伝えた内容" not in _text(led)


def test_a_long_gap_is_limited_to_a_day_and_counts_what_it_skips(led):
    _patient(led)
    led.db.commit()
    assert summary.maybe_issue(led, ON, now=T) == 1
    later = _at("2026-10-04", 9, 0)
    _post(led, 100, later - 2 * 86400, facts={"summary": "二日前の投稿"})
    _post(led, 101, later - 2 * 86400 + 60, facts={"summary": "二日前の投稿"})
    assert summary.maybe_issue(led, ON, now=later) == 1
    record = _records(led)[-1]
    assert (record["since"], record["skipped"]) == (later - 86400, 2)
    assert "それより前の2件は対象にしていません。" in _text(led) and "二日前の投稿" not in _text(led)


def test_a_post_waiting_for_extraction_moves_to_the_next_summary(led):
    _patient(led)
    _post(led, 100, T - 1200, facts={"summary": "要約済み", "meds": [{"name": "合成薬A"}]})
    _post(led, 101, T - 300)                               # extraction still running
    _post(led, 102, T - 200, facts={"summary": "後の投稿", "meds": [{"name": "合成薬A"}]})
    assert summary.maybe_issue(led, ON, now=T) == 1
    assert _records(led)[0]["until"] == T - 300
    first = _text(led)
    assert "新着 1件" in first and "後の投稿" not in first
    assert "11:58以降の投稿は、次回（13:00）のまとめで確認します。" in first
    assert summary.maybe_issue(led, ON, now=_at(DAY, 13, 1)) == 1
    text = _text(led)
    assert "新着 2件" in text and "後の投稿" in text
    assert "**⏳ 要約がまだない投稿（1件）**" in text         # waited past the grace period


def test_only_waiting_posts_delay_the_slot_instead_of_reporting_zero(led):
    _patient(led)
    _post(led, 100, T - 300)
    assert summary.maybe_issue(led, ON, now=T) == 0
    assert summary.maybe_issue(led, ON, now=T + summary.GRACE_S) == 1
    assert "**⏳ 要約がまだない投稿（1件）**" in _text(led)


def test_tick_hook_and_text_relay(led, monkeypatch):
    import run_check
    monkeypatch.setattr(summary.time, "time", lambda: T)
    monkeypatch.setattr(notify_flush, "flush", lambda *a, **k: None)
    result = {"errors": []}
    run_check._deliver(led, SimpleNamespace(no_notify=True), ON, result, None)
    assert result.get("periodic_summary") == 1
    assert not [e for e in result["errors"] if "periodic_summary" in e]
    [ev] = _events(led)
    monkeypatch.setattr(notify_flush, "_config", lambda: ON)
    text, files = notify_flush._format_event(led, ev)
    assert text.startswith("## 🗒 MCS まとめ配信　10/1（木）12:00\n新しい投稿はありません。") and files == []
    # an older summary is still sent after a newer one was issued: each covers different posts
    led.outbox_add("periodic_summary", None, {"text": "newer", "slot": "x"})
    assert notify_flush._format_event(led, ev)[0] == text
    monkeypatch.setattr(notify_flush, "_config", lambda: {"notify_target": "discord:1"})
    with pytest.raises(StaleSend, match="periodic_summary_disabled"):
        notify_flush._format_event(led, ev)
    broken = {**ON, "periodic_summary": {**ON["periodic_summary"], "schedule": [{"times": ["13:0"]}]}}
    monkeypatch.setattr(notify_flush, "_config", lambda: broken)
    with pytest.raises(DeferredSend, match="periodic_summary_config_invalid"):
        notify_flush._format_event(led, ev)
    unstarted = {**dict(ev), "progress": json.dumps({"next": 0, "sent": []})}
    with pytest.raises(DeferredSend, match="periodic_summary_config_invalid"):
        notify_flush._format_event(led, unstarted)
    started = {**dict(ev), "progress": json.dumps({"next": 1, "sent": ["1"]})}
    assert notify_flush._format_event(led, started)[0] == text


@pytest.mark.parametrize("hermes", [True, False])
def test_a_queued_summary_is_dropped_when_the_summary_is_turned_off(led, monkeypatch, tmp_path, hermes):
    assert summary.maybe_issue(led, ON, now=T) == 1
    exe = tmp_path / "hermes"                 # absent: a standalone install without Hermes
    if hermes:
        exe.write_text("#!/bin/sh\nexit 1\n")
        exe.chmod(0o755)
    off = {**ON, "periodic_summary": {**ON["periodic_summary"], "enabled": False},
           **({} if hermes else {"runtime_mode": "standalone"})}
    monkeypatch.setattr(notify_flush, "_config", lambda: off)
    monkeypatch.setattr(notify_flush.mcs_util, "hermes_exe", lambda cfg: str(exe))
    result = notify_flush.flush(led)
    assert result["suppressed"] == 1 and result["failed"] == 0
    assert _events(led)[0]["state"] == "suppressed"


def test_both_creation_requests_are_not_a_shared_channel():
    cfg = {"notify_target": "slack:new", "periodic_summary": {"enabled": True, "target": "slack:new"}}
    assert not [e for e in mcs_config.validate_config(cfg)[0] if e.startswith("periodic_summary.target")]
    cfg = {"notify_target": "slack:C00000002 ", "periodic_summary": {"enabled": True, "target": "slack:C00000002"}}
    assert [e for e in mcs_config.validate_config(cfg)[0] if e.startswith("periodic_summary.target")]


def test_a_card_line_too_long_for_the_chat_is_not_cut(led, monkeypatch):
    _patient(led, 1, name="合成 太郎")
    _post(led, 100, T - 600, facts={"events": ["admission"]})
    long_line = "依頼: 薬局へ確認 " * 30 + "（血圧が160を超えた場合）"
    monkeypatch.setattr(summary, "structured_summary", lambda *a, **k: ([long_line, "区分: 入院"], None))
    assert summary.maybe_issue(led, ON, now=T) == 1
    assert "• **合成 太郎** （11:53）　要約なし（本文を確認してください）" in _text(led)
    assert "血圧" not in _text(led) and "依頼" not in _text(led)


def test_a_mistyped_destination_keeps_the_queued_summary_for_a_retry(led, monkeypatch, tmp_path):
    assert summary.maybe_issue(led, ON, now=T) == 1
    typo = {**ON, "runtime_mode": "standalone", "periodic_summary": {"enabled": True, "target": "discord:2 "}}
    monkeypatch.setattr(notify_flush, "_config", lambda: typo)
    monkeypatch.setattr(notify_flush.mcs_util, "hermes_exe", lambda cfg: str(tmp_path / "hermes"))
    result = notify_flush.flush(led)
    assert result["suppressed"] == 0
    assert _events(led)[0]["state"] != "suppressed"


def test_a_mistyped_enabled_keeps_a_queued_summary(led, monkeypatch, tmp_path):
    assert summary.maybe_issue(led, ON, now=T) == 1
    typo = {**ON, "runtime_mode": "standalone", "periodic_summary": {**ON["periodic_summary"], "enabled": "true"}}
    assert not summary_schedule.turned_off(typo)
    monkeypatch.setattr(notify_flush, "_config", lambda: typo)
    monkeypatch.setattr(notify_flush.mcs_util, "hermes_exe", lambda cfg: str(tmp_path / "hermes"))
    assert notify_flush.flush(led)["suppressed"] == 0


def test_a_turned_off_summary_is_dropped_even_when_hermes_is_missing(led, monkeypatch, tmp_path):
    assert summary.maybe_issue(led, ON, now=T) == 1
    off = {**ON, "periodic_summary": {**ON["periodic_summary"], "enabled": False}}
    monkeypatch.setattr(notify_flush, "_config", lambda: off)
    monkeypatch.setattr(notify_flush.mcs_util, "hermes_exe", lambda cfg: str(tmp_path / "hermes"))
    assert notify_flush.flush(led)["suppressed"] == 1


def test_unverified_or_unfetched_posts_are_not_reported_as_what_they_are_not(led):
    _patient(led, 1, name="合成 太郎")
    _post(led, 100, T - 600, facts={"summary": "以前に入院歴あり", "events": ["admission"],
                                    "event_records": [{"kind": "admission", "status": "unknown", "unverified": True}]})
    _post(led, 101, T - 500, body="")
    led.db.execute("UPDATE messages SET body_state='unknown' WHERE message_id=101")
    _post(led, 102, T - 400, body="")
    led.db.commit()
    assert summary.maybe_issue(led, ON, now=T) == 1
    text = _text(led)
    assert "入院の連絡" not in text
    assert "添付だけの投稿は1件ありました" in text
    assert "本文をまだ取得できていない投稿が1件あります" in text


def test_an_unreadable_config_holds_a_queued_summary_instead_of_dropping_it(led, monkeypatch, tmp_path):
    assert summary.maybe_issue(led, ON, now=T) == 1
    monkeypatch.setattr(notify_flush, "_config", notify_flush.mcs_util.UnreadableConfig)
    monkeypatch.setattr(notify_flush.mcs_util, "hermes_exe", lambda cfg: str(tmp_path / "absent"))
    result = notify_flush.flush(led)
    assert result["suppressed"] == 0
    [ev] = _events(led)
    assert ev["state"] != "suppressed"
    with pytest.raises(DeferredSend, match="periodic_summary_config_invalid"):
        notify_flush._format_event(led, ev)


@pytest.mark.parametrize("value", [["slack:C00000002"], {"id": "C00000002"}])
def test_a_target_that_is_not_text_is_reported_not_raised(value):
    errors = mcs_config.validate_config({"periodic_summary": {"enabled": True, "target": value}})[0]
    assert any(e.startswith("periodic_summary.target:") for e in errors)


def test_the_flush_reads_an_unreadable_config_once_as_unknown(monkeypatch, tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{broken")
    monkeypatch.setattr(notify_flush, "CONF_PATH", str(path))
    cfg = notify_flush._config()
    assert cfg == {} and not summary_schedule.turned_off(cfg)
    path.write_text("{}")
    assert summary_schedule.turned_off(notify_flush._config())


def test_unverifiable_provider_settings_still_stop_the_flush(monkeypatch):
    def unverifiable(*_args, **_kwargs):
        raise notify_flush.mcs_util.ProviderSettingsUnreadable("synthetic")
    monkeypatch.setattr(notify_flush.mcs_util, "_load_config", unverifiable)
    with pytest.raises(notify_flush.mcs_util.ProviderSettingsUnreadable):
        notify_flush._config()          # never empty defaults that would turn waiting cards into text


SAMPLE = "\n".join([
    "## 🗒 MCS まとめ配信　10/1（木）12:00",
    "新着 5件　｜　💊 薬局 2　🏥 入院 1　その他 2",
    "",
    "**💊 薬局に関係する内容（2件）**",
    "• **合成 太郎** （11:13）　残薬の確認をお願いしたい",
    "• **合成 花子** （9/30 21:40）　一包化の変更を希望",
    "",
    "**🏥 入院の連絡（1件）**",
    "• **合成 次郎** （11:16）　総合病院へ入院",
    "",
    "※ 薬局に関係しない投稿は2件でした。",
    "※ 12:03以降の投稿は、次回（13:00）のまとめで確認します。"])


def test_the_chat_text_leads_with_counts_and_marks_names_sections_and_notes(led):
    _patient(led, 1, name="合成 太郎")
    _post(led, 100, T - 2400, facts={"summary": "残薬の確認をお願いしたい"})
    _post(led, 101, T - 1800, facts={"summary": "来週の訪問日程"})
    assert summary.maybe_issue(led, ON, now=T) == 1
    lines = _text(led).split("\n")
    assert lines[0] == "## 🗒 MCS まとめ配信　10/1（木）12:00"
    assert lines[1] == "新着 2件　｜　💊 薬局 1　その他 1"
    assert lines[3:5] == ["**💊 薬局に関係する内容（1件）**", "• **合成 太郎** （11:23）　残薬の確認をお願いしたい"]
    assert all(line.startswith("-# ※ ") for line in lines[6:]) and len(lines) > 6     # Discord: small text
    # every other destination has no small-text syntax: the notes are plain ※ lines
    other = summary.render_text(led.db, _records(led)[-1]).split("\n")
    assert other[:6] == lines[:6] and all(line.startswith("※ ") for line in other[6:])


def test_staff_text_cannot_draw_markup(led):
    _patient(led, 1, name="合成*太郎_")
    _post(led, 100, T - 600, facts={"summary": "残薬 **至急** _確認_ [薬局](https://example.invalid) ~~中止~~"})
    assert summary.maybe_issue(led, ON, now=T) == 1
    line = next(row for row in _text(led).split("\n") if row.startswith("• "))
    assert line.count("*") == 4 and "_" not in line and "](" not in line and "~~" not in line
    # the office's own name comes from the settings, yet it sits inside the bold section title
    record = {**_records(led)[-1], "own": "みどり*薬局_"}
    record["entries"] = [{**record["entries"][0], "section": "own"}]
    title = next(row for row in summary.render_text(led.db, record).split("\n") if row.startswith("**"))
    assert title.count("*") == 4 and "_" not in title


def test_the_grammar_reads_back_and_strips_to_plain_lines():
    import summary_markup
    kinds = [row[0] for row in summary_markup.parse(SAMPLE)]
    assert kinds == ["title", "line", "gap", "section", "entry", "entry", "gap", "section", "entry", "gap", "note", "note"]
    assert summary_markup.parse(SAMPLE)[5] == ("entry", "合成 花子", "（9/30 21:40）", "一包化の変更を希望")
    assert summary_markup.parse("-# ※ 注記") == [("note", "※ 注記")]
    plain = summary_markup.plain(SAMPLE)
    assert "*" not in plain and "#" not in plain
    assert "■ 💊 薬局に関係する内容（2件）\n・合成 太郎（11:13）　残薬の確認をお願いしたい" in plain


def test_long_summaries_are_cut_between_lines_and_keep_their_section_title():
    import summary_markup
    assert summary_markup.chunks(SAMPLE, 1900) == [SAMPLE]
    parts = summary_markup.chunks(SAMPLE, 110)
    assert all(len(part) <= 110 for part in parts) and len(parts) > 2
    assert not any(part.split("\n")[-1].startswith("**") for part in parts)     # no bare title at the end
    assert any("**💊 薬局に関係する内容（2件）**\n• **合成 太郎**" in part for part in parts)
    # the second post moved to its own message: the title is repeated as a continuation
    assert any(part.startswith("**💊 薬局に関係する内容（2件）（続き）**\n• **合成 花子**") for part in parts)
    rejoined = [line for part in parts for line in part.split("\n") if line and "（続き）" not in line]
    assert rejoined == [line for line in SAMPLE.split("\n") if line]


def test_the_flush_cuts_a_summary_for_its_transport(led, monkeypatch, tmp_path):
    import summary_markup
    _patient(led, 1, name="合成 太郎")
    for n in range(40):
        _post(led, 100 + n, T - 3000 + n * 30, facts={"summary": f"残薬の確認 {n} " + "あ" * 60})
    assert summary.maybe_issue(led, ON, now=T) == 1
    text = _text(led)
    wide = summary_markup.chunks(text, notify_flush.TEXT_CHUNK_WIDTH)
    assert len(summary_markup.chunks(text, notify_flush.SUMMARY_FLEX_WIDTH)) > len(wide) > 1
    seen = []
    monkeypatch.setattr(notify_sender, "send", lambda argv, chunk, files, **kw: seen.append((chunk, kw.get("layout"))))
    monkeypatch.setattr(notify_flush, "_config", lambda: ON)
    exe = tmp_path / "hermes"
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    monkeypatch.setattr(notify_flush.mcs_util, "hermes_exe", lambda cfg: str(exe))
    notify_flush.flush(led)
    assert [chunk for chunk, _layout in seen] == wide and {layout for _chunk, layout in seen} == {"summary"}
    assert all(chunk.startswith(("## ", "**")) for chunk, _layout in seen)


def test_only_a_direct_sender_is_told_the_layout(monkeypatch):
    import sys
    from types import SimpleNamespace
    bodies = []
    monkeypatch.setattr(notify_sender.subprocess, "run", lambda argv, input, **kw: bodies.append(input) or SimpleNamespace(
        returncode=0, stdout="", stderr=""))
    notify_sender.send([sys.executable, "/synthetic/lineworks_adapter/__main__.py", "send"], SAMPLE, layout="summary")
    notify_sender.send(["hermes", "send"], SAMPLE, layout="summary")
    notify_sender.send([sys.executable, "/synthetic/mcs_standalone/__main__.py", "send"], "合成の通知")
    assert json.loads(bodies[0]) == {"text": SAMPLE, "files": [], "layout": "summary"}
    # `hermes send` takes the text itself: its Markdown is what Slack and Discord draw
    assert bodies[1].startswith("## 🗒 MCS まとめ配信") and "**💊 薬局に関係する内容（2件）**" in bodies[1]
    assert json.loads(bodies[2]) == {"text": "合成の通知", "files": []}

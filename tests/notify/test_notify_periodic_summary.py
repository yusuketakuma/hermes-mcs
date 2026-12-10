"""🗒 まとめ配信 — one record per configured slot, each post reported once,
built from stored extraction only, sent to its own channel. Synthetic temp ledger only."""
from __future__ import annotations

import json
import sqlite3
import time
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


_ROUTE = {"route_id": "r1", "transport": "discord", "profile": "mcs", "application_id": "1",
          "guild_id": "9", "channel_id": "0042"}


@pytest.mark.parametrize("cfg,target", [
    # a thread of the patient channel is the patient channel
    ({"notify_target": "slack:C00000002:1700000000.000100"}, "slack:C00000002"),
    ({"notify_system_target": " slack:C00000002 "}, "slack:C00000002"),
    # a Discord id with a leading zero is the same channel
    ({"notify_target": "discord:02"}, "discord:2"),
    # a notify.routes channel, compared as an integer
    ({"notify": {"routes": [_ROUTE]}}, "discord:42"),
    # the LINE WORKS card room
    ({"notify": {"interactive": "lineworks", "lineworks": {"channel_id": "room-1"}}}, "lineworks:room-1"),
])
def test_the_summary_target_never_shares_a_patient_destination_however_it_is_written(cfg, target):
    cfg = {**cfg, "periodic_summary": {"enabled": True, "target": target}}
    errors, _warnings = mcs_config.validate_config(cfg)
    assert any(e.startswith("periodic_summary.target:") for e in errors), errors
    # at send time it is refused, never sent to the patient channel instead
    assert summary_schedule.target(cfg) is None
    assert notify_sender.target(cfg, "periodic_summary") is None


def test_a_distinct_summary_target_is_kept():
    cfg = {"notify_target": "discord:1", "notify": {"routes": [_ROUTE]},
           "periodic_summary": {"enabled": True, "target": "discord:43"}}
    assert summary_schedule.target(cfg) == "discord:43"


def test_two_routes_to_one_channel_are_rejected_whatever_profile_reaches_it():
    base = {"interactive": "discord", "discord": {"profile": "mcs", "application_id": "1",
                                                  "guild_id": "9", "channel_id": "42"}}
    other = {**_ROUTE, "route_id": "r2", "profile": "other", "application_id": "2", "channel_id": "100"}
    assert not [e for e in mcs_config.validate_notify({**base, "routes": [other]}) if "同じ宛先" in e]
    # the implicit default route
    errors = mcs_config.validate_notify({**base, "routes": [_ROUTE]})
    assert any(e.startswith("notify.routes[0]:") and "同じ宛先" in e for e in errors), errors
    # two explicit routes, one spelled with a leading zero and another profile
    errors = mcs_config.validate_notify({**base, "routes": [other, {**other, "route_id": "r3", "profile": "p3",
                                                                    "channel_id": " 0100 "}]})
    assert any(e.startswith("notify.routes[1]:") and "同じ宛先" in e for e in errors), errors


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
    assert "記録された新しい投稿はありません。" in _text(led)
    assert "12:03以降は次回（13:00）" in _text(led)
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
    _post(led, 112, T - 2000, facts={"summary": "合成薬Bを増量", "meds": [{"name": "合成薬B", "action": "increase"}]})
    _post(led, 113, T - 1900, facts={"summary": "残薬は4錠", "patient_context": [{
        "category": "medication_management", "text": "残薬は4錠", "evidence": "残薬は4錠", "subject": "patient",
        "details": [{"key": "residual_quantity", "value": "4錠", "evidence": "残薬は4錠"}]}]})
    _post(led, 114, T - 1800, pid=2, facts={"summary": "来週退院の予定", "events": ["discharge"]})
    _post(led, 115, T - 1700, facts={                       # one place per post: the move outranks the stopped medicine
        "summary": "合成病院へ転院", "events": ["transfer"], "meds": [{"name": "合成薬A", "action": "stop"}]})
    led.db.execute("UPDATE messages SET posted_at_ts=? WHERE message_id=111", (T - 30 * 86400,))
    led.db.commit()
    assert summary.maybe_issue(led, ON, now=T) == 1
    lines = _text(led).split("\n")
    # the counts name every icon; each post then carries only its icon, in the sections' order, with no titles between
    assert lines[1] == ("新着 14件　｜　🔄 処方変更 1　📋 服薬状況 1　💊 薬局 3　🏠 みどり薬局 1　🏥 入院 2　"
                        "🚪 退院・転院 2　🕊 逝去・看取り 1　⏳ 要約待ち 1　その他 1")
    assert lines[2:-1] == [
        "🔄 **合成 太郎** 11:29　合成薬Bを増量",
        "📋 **合成 太郎** 11:31　残薬は4錠",
        "💊 **合成 太郎** 11:13　便秘薬の服用後に排便あり",
        "💊 **合成 太郎** 11:21　残薬の確認をお願いしたい",
        "💊 **合成 太郎** 11:26　薬剤師へ確認依頼",
        "🏠 **合成 花子** 11:14　契約書を家族へ渡した",
        "🏥 **合成 太郎** 11:16　総合病院へ入院。合成薬Aは継続",
        "🏥 **合成 太郎** 11:28　区分: 入院",              # no summary text: the card's lines
        "🚪 **合成 花子** 11:33　来週退院の予定",
        "🚪 **合成 太郎** 11:34　合成病院へ転院",
        "🕊 **合成 花子** 11:18　自宅でお看取り",
        "⏳ **合成 太郎** 11:24"]
    assert lines[-1].startswith("-# ※ 添付のみ 1件（中身は未読） ／ ")
    text = "\n".join(lines)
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
        {"kind": "eol", "negated": True}, {"kind": "discharge", "status": "past"}]})
    _post(led, 102, T - 400, facts={"summary": "本日入院", "event_records": [{"kind": "admission"}]})
    assert summary.maybe_issue(led, ON, now=T) == 1
    lines = _text(led).split("\n")
    assert lines[1] == "新着 3件　｜　🏥 入院 1　その他 2"
    assert lines[2] == "🏥 **患者A** 11:56　本日入院" and len(lines) == 4


def test_a_conditional_admission_is_not_an_admission_but_a_scheduled_one_is(led):
    _patient(led)
    _post(led, 100, T - 600, facts={"summary": "入院した場合は連絡してほしい", "event_records": [
        {"kind": "admission", "status": "conditional"}]})
    _post(led, 101, T - 500, facts={"summary": "来週入院の予定", "event_records": [
        {"kind": "admission", "status": "planned"}]})
    _post(led, 102, T - 400, facts={"summary": "来週退院の予定", "event_records": [
        {"kind": "discharge", "status": "planned"}]})
    assert summary.maybe_issue(led, ON, now=T) == 1
    lines = _text(led).split("\n")
    assert lines[1] == "新着 3件　｜　🏥 入院 1　🚪 退院・転院 1　その他 1"
    assert lines[2].endswith("　来週入院の予定") and lines[3].endswith("　来週退院の予定")
    assert "入院した場合" not in "\n".join(lines)


def test_a_prescription_change_is_read_as_the_signals_read_it(led):
    _patient(led)
    meds = lambda **med: {"summary": "合成の投稿", "meds": [{"name": "合成薬A", **med}]}       # noqa: E731
    _post(led, 100, T - 900, facts=meds(action="start", status="planned"))
    _post(led, 101, T - 800, facts=meds(action="stop", status="past"))             # a report of what once happened
    _post(led, 102, T - 700, facts=meds(action="none"))                            # named, not changed
    _post(led, 103, T - 600, facts=meds(action="stop", evidence="合成薬Aの管理は出来ない"))      # ability, not a change
    _post(led, 104, T - 500, facts=meds(action="change", unverified=True))
    _post(led, 105, T - 400, facts=meds(action="start", subject="family"))         # another person's medicine
    assert summary.maybe_issue(led, ON, now=T) == 1
    lines = _text(led).split("\n")
    assert lines[1] == "新着 6件　｜　🔄 処方変更 1　💊 薬局 4　その他 1"
    assert lines[2].startswith("🔄 **患者A** 11:48")


def test_medication_status_needs_a_stated_detail_about_the_patient(led):
    _patient(led)
    context = lambda details, **item: {"summary": "合成の投稿", "patient_context": [{       # noqa: E731
        "category": "medication_management", "text": "合成", "evidence": "合成", "subject": "patient",
        "details": [{"key": key, "value": "合成", "evidence": "合成"} for key in details], **item}]}
    _post(led, 100, T - 900, facts=context(["missed_doses"]))
    _post(led, 101, T - 800, facts=context(["support_method", "supporter"]))
    _post(led, 102, T - 700, facts=context(["drug_name", "prescriber"]))            # which medicine, not how it is taken
    _post(led, 103, T - 600, facts=context(["residual_quantity"], subject="family"))
    _post(led, 104, T - 500, facts=context(["swallowing"], category="nutrition"))
    _post(led, 105, T - 400, facts=context([]))
    assert summary.maybe_issue(led, ON, now=T) == 1
    lines = _text(led).split("\n")
    assert lines[1] == "新着 6件　｜　📋 服薬状況 2　その他 4"
    assert lines[2].startswith("📋 **患者A** 11:48") and lines[3].startswith("📋 **患者A** 11:49")


def test_a_queued_summary_drops_only_the_archived_patients_entries(led, monkeypatch):
    _patient(led, 1)
    _patient(led, 2, name="合成 花子")
    _patient(led, 3, name="合成 次郎")
    _post(led, 100, T - 600, pid=1, facts={"summary": "合成薬Aの残薬確認", "meds": [{"name": "合成薬A"}]})
    _post(led, 101, T - 500, pid=2, facts={"summary": "世間話"})            # counted only: not named in the text
    _post(led, 102, T - 400, pid=3, facts={"summary": "合成薬Bの処方確認", "meds": [{"name": "合成薬B"}]})
    assert summary.maybe_issue(led, ON, now=T) == 1
    [ev] = _events(led)
    assert json.loads(ev["payload"])["project_ids"] == [1, 2, 3]       # counted rooms too
    monkeypatch.setattr(notify_flush, "_config", lambda: ON)
    led.db.execute("UPDATE patients SET is_archived=1 WHERE project_id=1")
    text = notify_flush._format_event(led, ev)[0]
    assert "合成薬Aの残薬確認" not in text and "患者A" not in text
    assert "合成薬Bの処方確認" in text and "合成 次郎" in text
    assert "新着 2件" in text and "その他 1" in text and "アーカイブした患者の1件は省きました" in text
    # the rest of a partly sent summary is not sent: its remaining chunks were cut from the full text
    started = {**dict(ev), "progress": json.dumps({"next": 1, "sent": ["1"]})}
    with pytest.raises(StaleSend, match="periodic_summary_archived"):
        notify_flush._format_event(led, started)
    # a summary queued by an older version froze only its text, so it is held back whole
    led.outbox_add("periodic_summary", None, {"text": "x", "slot": "y", "project_ids": [1]})
    with pytest.raises(StaleSend, match="periodic_summary_archived"):
        notify_flush._format_event(led, _events(led)[-1])
    # a payload that does not say whom it names is never sent
    led.outbox_add("periodic_summary", None, {"text": "x", "slot": "y"})
    with pytest.raises(ValueError, match="payload_invalid"):
        notify_flush._format_event(led, _events(led)[-1])


def _three_patient_summary(led):
    _patient(led, 1)
    _patient(led, 2, name="合成 花子")
    _patient(led, 3, name="合成 次郎")
    _post(led, 100, T - 600, pid=1, facts={"summary": "合成薬Aの残薬確認", "meds": [{"name": "合成薬A"}]})
    _post(led, 101, T - 500, pid=2, facts={"summary": "合成薬Cの飲み忘れ", "meds": [{"name": "合成薬C"}]})
    _post(led, 102, T - 400, pid=3, facts={"summary": "合成薬Bの処方確認", "meds": [{"name": "合成薬B"}]})
    assert summary.maybe_issue(led, ON, now=T) == 1


def _split_flush(led, monkeypatch, tmp_path, *, fail_at):
    """Flush the summary in short parts; the ``fail_at``-th send (1-based) is refused as not delivered."""
    sent = []

    def fake_send(argv, content, files=None, **kw):
        if len(sent) + 1 == fail_at:
            raise notify_sender.SendFailed("synthetic refusal")
        sent.append(content)

    monkeypatch.setattr(notify_flush, "_config", lambda: ON)
    monkeypatch.setattr(notify_flush, "TEXT_CHUNK_WIDTH", 60)
    monkeypatch.setattr(notify_flush.mcs_util, "hermes_exe", lambda cfg: "/bin/sh")
    monkeypatch.setattr(notify_sender, "send_argv", lambda *args, kind=None: ["hermes"])
    monkeypatch.setattr(notify_sender, "send", fake_send)
    notify_flush.flush(led)
    return sent


def _retry_now(led):
    led.db.execute("UPDATE notify_outbox SET next_try=0 WHERE kind='periodic_summary'")
    led.db.commit()


def test_a_trimmed_summary_resumes_with_the_parts_it_fixed_before_sending(led, monkeypatch, tmp_path):
    """The archived patient is left out before the first part goes out; the resumed send relays
    the same trimmed parts instead of holding the rest back."""
    _three_patient_summary(led)
    led.db.execute("UPDATE patients SET is_archived=1 WHERE project_id=1")
    led.db.commit()
    sent = _split_flush(led, monkeypatch, tmp_path, fail_at=2)
    assert len(sent) == 1
    [ev] = _events(led)
    payload = json.loads(ev["payload"])
    assert payload["project_ids"] == [2, 3] and payload["archived_project_ids"] == [1]
    assert "合成薬Aの残薬確認" not in payload["text"] and "アーカイブした患者の1件は省きました" in payload["text"]
    _retry_now(led)
    sent += _split_flush(led, monkeypatch, tmp_path, fail_at=0)
    [ev] = _events(led)
    assert ev["state"] == "accepted", ev["progress"]
    joined = "\n".join(sent)
    assert "合成薬Aの残薬確認" not in joined
    assert "合成薬Cの飲み忘れ" in joined and "合成薬Bの処方確認" in joined


def test_a_patient_archived_after_a_part_went_out_holds_the_rest(led, monkeypatch, tmp_path):
    _three_patient_summary(led)
    led.db.execute("UPDATE patients SET is_archived=1 WHERE project_id=1")
    led.db.commit()
    sent = _split_flush(led, monkeypatch, tmp_path, fail_at=2)
    assert len(sent) == 1
    led.db.execute("UPDATE patients SET is_archived=1 WHERE project_id=3")
    _retry_now(led)
    assert _split_flush(led, monkeypatch, tmp_path, fail_at=0) == []
    [ev] = _events(led)
    assert ev["state"] == "failed" and ev["next_try"] is None
    assert json.loads(ev["progress"])["hold_reason"] == "stale_after_partial"


def test_an_archived_patients_counted_only_posts_leave_the_counts_too(led, monkeypatch):
    _patient(led, 1)
    _patient(led, 2, name="合成 花子")
    _patient(led, 3, name="合成 次郎")
    _post(led, 100, T - 600, pid=1, facts={"summary": "合成薬Aの残薬確認", "meds": [{"name": "合成薬A"}]})
    _post(led, 101, T - 500, pid=2, facts={"summary": "世間話"})            # 花子's only post: その他
    _post(led, 102, T - 450, pid=3, body="")                                # 次郎: attachment only
    _post(led, 103, T - 400, pid=3, facts={"summary": "天気の話"})          # 次郎: その他
    assert summary.maybe_issue(led, ON, now=T) == 1
    [ev] = _events(led)
    assert "新着 4件" in _text(led) and "その他 2" in _text(led) and "添付のみ 1件" in _text(led)
    monkeypatch.setattr(notify_flush, "_config", lambda: ON)
    led.db.execute("UPDATE patients SET is_archived=1 WHERE project_id=2")
    text = notify_flush._format_event(led, ev)[0]
    assert "新着 3件" in text and "その他 1" in text and "アーカイブした患者の1件は省きました" in text
    led.db.execute("UPDATE patients SET is_archived=1 WHERE project_id=3")
    text = notify_flush._format_event(led, ev)[0]
    assert "新着 1件" in text and "その他" not in text and "添付のみ" not in text
    assert "アーカイブした患者の3件は省きました" in text and "合成薬Aの残薬確認" in text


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
    assert "24時間より前の2件は対象外" in _text(led) and "二日前の投稿" not in _text(led)


def test_a_post_waiting_for_extraction_moves_to_the_next_summary(led):
    _patient(led)
    _post(led, 100, T - 1200, facts={"summary": "要約済み", "meds": [{"name": "合成薬A"}]})
    _post(led, 101, T - 300)                               # extraction still running
    _post(led, 102, T - 200, facts={"summary": "後の投稿", "meds": [{"name": "合成薬A"}]})
    assert summary.maybe_issue(led, ON, now=T) == 1
    assert _records(led)[0]["until"] == T - 300
    first = _text(led)
    assert "新着 1件" in first and "後の投稿" not in first
    assert "11:58以降は次回（13:00）" in first
    assert summary.maybe_issue(led, ON, now=_at(DAY, 13, 1)) == 1
    text = _text(led)
    assert "新着 2件" in text and "後の投稿" in text
    assert "⏳ 要約待ち 1" in text and "⏳ **患者A** 11:58" in text         # waited past the grace period


def test_only_waiting_posts_delay_the_slot_instead_of_reporting_zero(led):
    _patient(led)
    _post(led, 100, T - 300)
    assert summary.maybe_issue(led, ON, now=T) == 0
    assert summary.maybe_issue(led, ON, now=T + summary.GRACE_S) == 1
    assert "⏳ 要約待ち 1\n⏳ **患者A** 11:58\n" in _text(led)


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
    assert text.startswith("## 🗒 MCS まとめ配信　10/1（木）12:00\n記録された新しい投稿はありません。") and files == []
    # an older summary is still sent after a newer one was issued: each covers different posts
    led.outbox_add("periodic_summary", None, {"text": "newer", "slot": "x", "project_ids": []})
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
    assert "🏥 **合成 太郎** 11:53　要約なし（本文を確認してください）" in _text(led)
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
    assert "🏥" not in text
    assert "添付のみ 1件（中身は未読）" in text
    assert "本文未取得 1件（内容は未確認）" in text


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


def _homecare_ledger(tmp_path):
    import homecare_modules
    import homecare_store
    db = homecare_store.connect(tmp_path / "homecare.db", [homecare_modules.CORE])
    now = T
    db.execute("INSERT INTO staff(name,created_at,updated_at) VALUES('職員',?,?)", (now, now))
    db.execute("INSERT INTO facilities(name,created_at,updated_at) VALUES('光の苑',?,?)", (now, now))
    db.execute("INSERT INTO facility_units(facility_id,name,created_at,updated_at) VALUES(1,'北棟',?,?)", (now, now))
    db.commit()
    return db


def _resident(hc, name, room, *, link=None, kind="patient_room", absence=None):
    hc.execute("INSERT INTO patients(name,created_at,updated_at) VALUES(?,?,?)", (name, T, T))
    patient_id = hc.execute("SELECT max(patient_id) FROM patients").fetchone()[0]
    hc.execute("INSERT INTO patient_residencies(patient_id,facility_id,unit_id,started_on,room_label) VALUES(?,1,1,'2026-09-01',?)",
               (patient_id, room))
    if absence:
        hc.execute("INSERT INTO patient_absences(patient_id,kind,started_on,created_at,updated_at) VALUES(?,?,'2026-10-01',?,?)", (patient_id, absence, T, T))
    hc.commit()
    if link is not None:
        import homecare_links
        homecare_links.link(hc, patient_id, link, actor=1, kind=kind)
    return patient_id


def _places(hc, *projects):
    import homecare_mcs_context
    return homecare_mcs_context.projects(hc, projects, on_date=DAY)


def _issued_line(led):
    return next(row for row in _text(led).split("\n") if row.startswith("💊 "))


def _site(tmp_path, monkeypatch):
    import mcs_util
    root = tmp_path / "site"
    monkeypatch.setattr(mcs_util, "HOME", str(root))
    return root


UNREAD = "施設・居室の情報は読めませんでした"


def _forget(led):
    """Drop the issued record so the same slot is issued again."""
    led.db.execute("DELETE FROM artifacts WHERE kind='periodic_summary'")
    led.db.commit()


def test_facility_resident_lines_carry_place_and_absence_without_storing_ledger_data(led, tmp_path, monkeypatch):
    hc = _homecare_ledger(_site(tmp_path, monkeypatch) / "data")
    try:
        _resident(hc, "台帳 花子", "101", link=11, absence="hospital")
    finally:
        hc.close()
    _patient(led, 11, name="合成 花子")
    _post(led, 100, T - 600, pid=11, facts={"summary": "残薬の確認"})
    for privacy, shown in (("full", "**合成 花子（光の苑 北棟 101・入院中）**"), ("initial", "**合○ 花○（光の苑 北棟・入院中）**")):
        _forget(led)
        assert summary.maybe_issue(led, {**ON, "notify": {"preview_privacy": privacy}}, now=T) == 1
        assert shown in _issued_line(led) and "残薬の確認" in _issued_line(led)
    # The record keeps only MCS ids: nothing read from the home-care ledger is copied into it.
    stored = json.dumps(_records(led)[-1], ensure_ascii=False)
    assert "homecare" not in stored and "光の苑" not in stored and "101" not in stored and "hospital" not in stored
    _forget(led)
    assert summary.maybe_issue(led, {**ON, "notify": {"preview_privacy": "minimal"}}, now=T) == 1
    line = _issued_line(led)
    assert line.startswith("💊 **患者記録**") and "残薬の確認" not in line and "光の苑" not in line and "合成" not in line


def test_a_facility_group_line_is_not_attributed_to_one_resident(led, tmp_path):
    hc = _homecare_ledger(tmp_path)
    try:
        _resident(hc, "台帳 花子", "101", link=13, kind="facility_group")
        _resident(hc, "台帳 太郎", "102", link=13, kind="facility_group")
        _patient(led, 13, name="光の苑")
        _post(led, 100, T - 600, pid=13, facts={"summary": "残薬の確認の相談"})
        record = summary.collect(led.db, ON, T - 3600, T)
        record.update(slot="2026-10-01T12:00:00+09:00", upcoming=None, skipped=0)
        text = summary.render_text(led.db, record, places=_places(hc, 13))
        line = next(row for row in text.split("\n") if row.startswith("💊 "))
        assert "光の苑（施設グループ・入居者2名・入居者未仕分け）" in line
        assert "台帳 花子" not in line and "台帳 太郎" not in line
    finally:
        hc.close()


def test_a_group_room_without_a_ledger_link_is_masked_by_its_mcs_room_type(led):
    led.db.execute("INSERT INTO patients(project_id,project_type,patient_name,group_id,group_name) "
                   "VALUES(13,'group','',7,'見本ホーム')")
    _post(led, 100, T - 600, pid=13, facts={"summary": "残薬の確認の相談"})
    record = summary.collect(led.db, ON, T - 3600, T)
    record.update(slot="2026-10-01T12:00:00+09:00", upcoming=None, skipped=0)
    line = lambda privacy: next(row for row in summary.render_text(led.db, record, privacy=privacy).split("\n")  # noqa: E731
                                if row.startswith("💊 "))
    assert line("initial").startswith("💊 **見本ホーム**")
    assert line("minimal").startswith("💊 **施設グループ**")


def test_the_default_and_an_unknown_privacy_leave_the_text_unchanged_with_or_without_a_ledger(led, tmp_path, monkeypatch):
    _patient(led, 11, name="合成 花子")
    _post(led, 100, T - 600, pid=11, facts={"summary": "残薬の確認"})
    texts = []
    for cfg in (ON, {**ON, "notify": {"preview_privacy": "full"}}, {**ON, "notify": {"preview_privacy": "合成の不明値"}}):
        _forget(led)
        assert summary.maybe_issue(led, cfg, now=T) == 1
        texts.append(_text(led))
    # A ledger in use where this room has no link adds nothing either.
    hc = _homecare_ledger(_site(tmp_path, monkeypatch) / "data")
    _resident(hc, "台帳 花子", "101")
    hc.close()
    _forget(led)
    assert summary.maybe_issue(led, ON, now=T) == 1
    texts.append(_text(led))
    assert len(set(texts)) == 1
    assert "💊 **合成 花子** 11:53　残薬の確認" in texts[0] and UNREAD not in texts[0]


def _ledger_before_group_links(path):
    """A ledger at core migration 0011: the last released shape before link kinds."""
    import dataclasses
    import shutil
    import homecare_modules
    import homecare_store
    folder = path.parent / "migrations-0011"
    folder.mkdir(parents=True)
    for source in sorted(homecare_modules.CORE.migrations.glob("00*.sql"))[:11]:
        shutil.copy(source, folder / source.name)
    db = homecare_store.connect(path, [dataclasses.replace(homecare_modules.CORE, migrations=folder)])
    db.execute("INSERT INTO staff(name,created_at,updated_at) VALUES('職員',?,?)", (T, T))
    db.execute("INSERT INTO patients(name,created_at,updated_at) VALUES('台帳 花子',?,?)", (T, T))
    db.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,reason,actor_staff_id,at) "
               "VALUES(1,11,'link','',1,?)", (T,))
    return db


def _issue_with_unreadable_ledger(led):
    _patient(led, 11, name="合成 花子")
    _post(led, 100, T - 600, pid=11, facts={"summary": "残薬の確認"})
    started = time.monotonic()
    assert summary.maybe_issue(led, ON, now=T) == 1
    assert time.monotonic() - started < 5
    text = _text(led)
    assert "💊 **合成 花子** 11:53　残薬の確認" in text and UNREAD in text
    assert _records(led)[-1]["homecare_unread"] is True


def test_a_ledger_at_an_older_migration_is_unreadable_and_never_migrated(led, tmp_path, monkeypatch):
    path = _site(tmp_path, monkeypatch) / "data" / "homecare.db"
    _ledger_before_group_links(path).close()
    versions = lambda: sqlite3.connect(path).execute("SELECT count(*) FROM schema_migrations").fetchone()[0]  # noqa: E731
    before = versions()
    _issue_with_unreadable_ledger(led)
    assert versions() == before == 11


def test_a_file_that_is_not_a_ledger_does_not_stop_the_summary(led, tmp_path, monkeypatch):
    path = _site(tmp_path, monkeypatch) / "data" / "homecare.db"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"synthetic, not a database" * 100)
    _issue_with_unreadable_ledger(led)
    assert path.read_bytes() == b"synthetic, not a database" * 100


def test_minimal_privacy_shows_no_place_so_an_unreadable_ledger_adds_no_note(led, tmp_path, monkeypatch):
    path = _site(tmp_path, monkeypatch) / "data" / "homecare.db"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"synthetic, not a database" * 100)
    _patient(led, 11, name="合成 花子")
    _post(led, 100, T - 600, pid=11, facts={"summary": "残薬の確認"})
    assert summary.maybe_issue(led, {**ON, "notify": {"preview_privacy": "minimal"}}, now=T) == 1
    assert UNREAD not in _text(led) and _records(led)[-1]["homecare_unread"] is True


def test_a_read_error_does_not_stop_the_summary(led, tmp_path, monkeypatch):
    import homecare_mcs_context
    _homecare_ledger(_site(tmp_path, monkeypatch) / "data").close()

    def broken(*_args, **_kwargs):
        raise RuntimeError("synthetic read failure")
    monkeypatch.setattr(homecare_mcs_context, "projects", broken)
    _issue_with_unreadable_ledger(led)


def test_a_locked_ledger_is_read_without_waiting_or_noted_when_it_cannot_be(led, tmp_path, monkeypatch):
    path = _site(tmp_path, monkeypatch) / "data" / "homecare.db"
    hc = _homecare_ledger(path.parent)
    _resident(hc, "台帳 花子", "101", link=11)
    hc.close()
    writer = sqlite3.connect(path, isolation_level=None)
    try:
        # A writer that holds the ledger (the resident server mid-save) leaves it readable.
        writer.execute("BEGIN IMMEDIATE")
        _patient(led, 11, name="合成 花子")
        _post(led, 100, T - 600, pid=11, facts={"summary": "残薬の確認"})
        started = time.monotonic()
        assert summary.maybe_issue(led, ON, now=T) == 1
        assert time.monotonic() - started < 5
        assert "合成 花子（光の苑 北棟 101）" in _text(led) and UNREAD not in _text(led)
        writer.execute("ROLLBACK")
        # A lock no reader may pass gives the summary without the context after a short wait.
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("BEGIN EXCLUSIVE")
        _forget(led)
        started = time.monotonic()
        assert summary.maybe_issue(led, ON, now=T) == 1
        assert time.monotonic() - started < 5
        assert "光の苑" not in _text(led) and UNREAD in _text(led)
    finally:
        writer.close()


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
    "💊 **合成 太郎** 11:13　残薬の確認をお願いしたい",
    "💊 **合成 花子** 9/30 21:40　一包化の変更を希望",
    "🏥 **合成 次郎** 11:16　総合病院へ入院",
    "⏳ **合成 三郎** 11:20",
    "※ 添付のみ 1件（中身は未読） ／ 12:03以降は次回（13:00）"])


def test_the_chat_text_leads_with_counts_and_marks_each_post_with_its_icon(led):
    _patient(led, 1, name="合成 太郎")
    _post(led, 100, T - 2400, facts={"summary": "残薬の確認をお願いしたい"})
    _post(led, 101, T - 1800, facts={"summary": "来週の訪問日程"})
    _post(led, 102, T - 1200, body="")
    led.db.execute("UPDATE messages SET body_state='partial' WHERE message_id=102")
    led.db.commit()
    assert summary.maybe_issue(led, ON, now=T) == 1
    lines = _text(led).split("\n")
    assert lines[:3] == ["## 🗒 MCS まとめ配信　10/1（木）12:00", "新着 3件　｜　💊 薬局 1　その他 1",
                         "💊 **合成 太郎** 11:23　残薬の確認をお願いしたい"]
    # one line of notes, in Discord's small text; a body not fetched yet is said to be unread, never left out
    assert lines[3:] == ["-# ※ 本文未取得 1件（内容は未確認） ／ 12:03以降は次回（13:00）"]
    # every other destination has no small-text syntax: the notes are a plain ※ line
    other = summary.render_text(led.db, _records(led)[-1]).split("\n")
    assert other[:3] == lines[:3] and other[3] == lines[3].removeprefix("-# ")


def test_staff_text_cannot_draw_markup(led):
    _patient(led, 1, name="合成*太郎_")
    _post(led, 100, T - 600, facts={"summary": "残薬 **至急** _確認_ [薬局](https://example.invalid) ~~中止~~"})
    assert summary.maybe_issue(led, ON, now=T) == 1
    line = next(row for row in _text(led).split("\n") if row.startswith("💊 "))
    assert line.count("*") == 4 and "_" not in line and "](" not in line and "~~" not in line
    # the office's own name comes from the settings, and the counts line carries it
    record = {**_records(led)[-1], "own": "みどり*薬局_"}
    record["entries"] = [{**record["entries"][0], "section": "own"}]
    counts = summary.render_text(led.db, record).split("\n")[1]
    assert "🏠 みどり" in counts and "*" not in counts and "_" not in counts


def test_the_grammar_reads_back_and_strips_to_plain_lines():
    import summary_markup
    rows = summary_markup.parse(SAMPLE)
    assert [row[0] for row in rows] == ["title", "line", "entry", "entry", "entry", "entry", "note"]
    assert rows[3] == ("entry", "💊", "合成 花子", "9/30 21:40", "一包化の変更を希望")
    assert rows[5] == ("entry", "⏳", "合成 三郎", "11:20", "")
    assert summary_markup.parse("-# ※ 注記") == [("note", "※ 注記")]
    plain = summary_markup.plain(SAMPLE)
    assert "*" not in plain and "#" not in plain
    assert "💊 合成 太郎 11:13　残薬の確認をお願いしたい\n💊 合成 花子 9/30 21:40　一包化の変更を希望" in plain


def test_long_summaries_are_cut_between_lines():
    import summary_markup
    assert summary_markup.chunks(SAMPLE, 1900) == [SAMPLE]
    parts = summary_markup.chunks(SAMPLE, 80)
    assert all(len(part) <= 80 for part in parts) and len(parts) > 2
    # every post stays whole and keeps its icon; a later message says again which summary it continues
    again = "## 🗒 MCS まとめ配信　10/1（木）12:00（続き）"
    assert all(part.split("\n")[0] == again and len(part.split("\n")) > 1 for part in parts[1:])
    assert [line for part in parts for line in part.split("\n") if line != again] == SAMPLE.split("\n")
    # no room for the title beside the line, or no title at all: only the lines themselves
    assert len(summary_markup.chunks(SAMPLE, 45)) > 2 and again not in "\n".join(summary_markup.chunks(SAMPLE, 45))
    assert summary_markup.chunks("あ" * 25, 10) == ["あ" * 10, "あ" * 10, "あ" * 5]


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
    assert seen[0][0].startswith("## 🗒 MCS まとめ配信　10/1（木）12:00\n")
    assert all(chunk.startswith("## 🗒 MCS まとめ配信　10/1（木）12:00（続き）\n") for chunk, _layout in seen[1:])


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
    assert bodies[1].startswith("## 🗒 MCS まとめ配信") and "💊 **合成 太郎** 11:13" in bodies[1]
    assert json.loads(bodies[2]) == {"text": "合成の通知", "files": []}


def test_morning_brief_defaults_and_only_explicit_contradiction_is_an_error():
    s = _settings()
    assert s["morning_brief"] is True and s["morning_brief_suppress_digest"] is True
    s = _settings(morning_brief=False)
    assert s["morning_brief"] is False and s["morning_brief_suppress_digest"] is False
    errors, _warnings = mcs_config.validate_config({"periodic_summary": {
        "enabled": True, "morning_brief": False, "morning_brief_suppress_digest": True}})
    assert any(e.startswith("periodic_summary.morning_brief_suppress_digest:") for e in errors)
    errors, _warnings = mcs_config.validate_config({"periodic_summary": {"enabled": True, "morning_brief": False}})
    assert not [e for e in errors if e.startswith("periodic_summary.morning_brief")]
    for key in ("morning_brief", "morning_brief_suppress_digest"):
        errors, _warnings = mcs_config.validate_config({"periodic_summary": {"enabled": True, key: "yes"}})
        assert any(e.startswith(f"periodic_summary.{key}:") for e in errors)


def test_a_completely_quiet_morning_issues_no_periodic_summary(led):
    assert summary.maybe_issue(led, ON, now=_at(DAY, 8, 3)) == 0
    assert _records(led) == [] and _events(led) == []


def test_a_morning_new_post_commits_the_brief_and_suppresses_the_digest(led):
    import notify_digest
    _patient(led, 1, name="合成 太郎")
    _post(led, 200, _at(DAY, 7, 50), facts={"summary": "合成薬Aへ変更", "meds": [{"name": "合成薬A", "action": "increase"}]})
    cfg = {**ON, "daily_digest": {"enabled": True, "hour_jst": 8, "skip_when_quiet": False}}
    at = _at(DAY, 8, 3)
    assert summary.maybe_issue(led, cfg, now=at) == 1
    [record] = _records(led)
    assert record["morning_brief_day"] == "2026-10-01" and isinstance(record["metrics"], dict)
    assert "朝のまとめ" in _text(led) and "🔄" in _text(led)
    assert notify_digest.maybe_enqueue(led, cfg, now=at) == 0
    rows = led.db.execute("SELECT state,payload FROM notify_outbox WHERE kind='daily_digest'").fetchall()
    assert [row["state"] for row in rows] == ["suppressed"]
    assert json.loads(rows[0]["payload"])["date"] == "2026-10-01"


def test_morning_matrix_periodic_missing_target_falls_back_to_the_digest(led):
    import notify_digest
    cfg = {"notify_target": "discord:1", "periodic_summary": {"enabled": True},
           "daily_digest": {"enabled": True, "hour_jst": 8}}
    _patient(led, 1)
    _post(led, 201, _at(DAY, 7, 50), facts={"summary": "合成薬Aへ変更", "meds": [{"name": "合成薬A", "action": "increase"}]})
    at = _at(DAY, 8, 3)
    assert summary.maybe_issue(led, cfg, now=at) == 1
    assert _events(led) == []                       # no dedicated target, so no proof of sendability
    assert notify_digest.maybe_enqueue(led, cfg, now=at) == 1


def test_morning_matrix_periodic_failure_falls_back_to_the_digest(led, monkeypatch):
    import notify_digest
    import notify_morning_brief
    _patient(led, 1)
    _morning_med_post(led, mid=202)
    cfg = _matrix_cfg({"enabled": True, "target": "discord:2"})
    def fail_snapshot(*a, **k):
        raise RuntimeError("synthetic")

    with monkeypatch.context() as failing:
        failing.setattr(notify_morning_brief, "snapshot", fail_snapshot)
        with pytest.raises(RuntimeError):
            summary.maybe_issue(led, cfg, now=MORNING)
    assert _records(led) == [] and _events(led) == []
    assert notify_digest.maybe_enqueue(led, cfg, now=MORNING) == 1
    assert _digest_rows(led)[0]["state"] == "pending"


MORNING = _at(DAY, 8, 3)


def _matrix_cfg(periodic):
    return {"notify_target": "discord:1", "periodic_summary": periodic,
            "signals": {"self_organizations": ["みどり薬局"]},
            "daily_digest": {"enabled": True, "hour_jst": 8}}


def _late_task(led, pid=1, due="2026-09-30"):
    led.db.execute(
        "INSERT INTO requests(project_id,source_message_id,source_hash,title,due_date,status,revision,created_at,updated_at) "
        "VALUES(?,1,?,'t',?,'open',1,0,0)", (pid, f"{pid:064x}", due))
    led.db.commit()


def _morning_med_post(led, mid=200, pid=1):
    _post(led, mid, _at(DAY, 7, 50), pid=pid, facts={
        "summary": "合成薬Aへ変更", "meds": [{"name": "合成薬A", "action": "increase"}]})


def _digest_rows(led):
    return led.db.execute("SELECT * FROM notify_outbox WHERE kind='daily_digest' ORDER BY event_id").fetchall()


def test_morning_matrix_periodic_action_and_new_post_integrates_and_suppresses_digest(led):
    import notify_digest
    _patient(led, 1, name="合成 太郎")
    _late_task(led)
    _morning_med_post(led)
    cfg = _matrix_cfg({"enabled": True, "target": "discord:2"})
    assert summary.maybe_issue(led, cfg, now=MORNING) == 1
    [record] = _records(led)
    assert record["morning_brief_day"] == "2026-10-01" and record["total"] == 1
    assert record["morning_brief"]["late_count"] == 1
    text = _text(led)
    assert "要対応 1件" in text and "⚠ **合成 太郎** 要対応" in text and "🔄 **合成 太郎**" in text
    assert notify_digest.maybe_enqueue(led, cfg, now=MORNING) == 0
    assert [row["state"] for row in _digest_rows(led)] == ["suppressed"]


def test_morning_matrix_periodic_action_without_new_posts_integrates_and_suppresses_digest(led):
    import notify_digest
    _patient(led, 1, name="合成 太郎")
    _late_task(led)
    cfg = _matrix_cfg({"enabled": True, "target": "discord:2"})
    assert summary.maybe_issue(led, cfg, now=MORNING) == 1
    [record] = _records(led)
    assert record["total"] == 0 and record["morning_brief"]["late_count"] == 1
    text = _text(led)
    assert "要対応 1件" in text and "新着 0件" in text and "⚠ **合成 太郎** 要対応" in text
    assert notify_digest.maybe_enqueue(led, cfg, now=MORNING) == 0
    assert [row["state"] for row in _digest_rows(led)] == ["suppressed"]


def test_morning_matrix_periodic_new_post_without_action_integrates_and_suppresses_digest(led):
    import notify_digest
    _patient(led, 1, name="合成 太郎")
    _morning_med_post(led)
    cfg = _matrix_cfg({"enabled": True, "target": "discord:2"})
    assert summary.maybe_issue(led, cfg, now=MORNING) == 1
    [record] = _records(led)
    assert record["total"] == 1 and record["morning_brief"]["late_count"] == 0
    assert "要対応 0件" in _text(led) and "🔄 **合成 太郎**" in _text(led)
    assert notify_digest.maybe_enqueue(led, cfg, now=MORNING) == 0
    assert [row["state"] for row in _digest_rows(led)] == ["suppressed"]


def test_morning_matrix_periodic_completely_quiet_sends_nothing(led):
    import notify_digest
    cfg = _matrix_cfg({"enabled": True, "target": "discord:2"})
    assert summary.maybe_issue(led, cfg, now=MORNING) == 0
    assert _records(led) == [] and _events(led) == []
    assert notify_digest.maybe_enqueue(led, cfg, now=MORNING) == 0
    assert [row["state"] for row in _digest_rows(led)] == ["suppressed"]


def test_morning_matrix_periodic_off_with_action_or_new_post_sends_the_digest(led):
    import notify_digest
    _patient(led, 1, name="合成 太郎")
    _late_task(led)
    _morning_med_post(led)
    cfg = _matrix_cfg({"enabled": False, "target": "discord:2"})
    assert summary.maybe_issue(led, cfg, now=MORNING) == 0
    assert _records(led) == []
    assert notify_digest.maybe_enqueue(led, cfg, now=MORNING) == 1
    assert _digest_rows(led)[0]["state"] == "pending"
    assert "未完了タスク" in json.loads(_digest_rows(led)[0]["payload"])["text"]


def test_morning_matrix_periodic_off_completely_quiet_suppresses_the_digest(led):
    import notify_digest
    cfg = _matrix_cfg({"enabled": False, "target": "discord:2"})
    assert summary.maybe_issue(led, cfg, now=MORNING) == 0
    assert notify_digest.maybe_enqueue(led, cfg, now=MORNING) == 0
    rows = _digest_rows(led)
    assert len(rows) == 1 and rows[0]["state"] == "suppressed"


@pytest.mark.parametrize("privacy,hidden,shown", [
    ("initial", "合成 太郎", "合○ 太○"),
    ("minimal", "合成 太郎", "患者記録"),
])
def test_morning_brief_action_rows_follow_preview_privacy(led, privacy, hidden, shown):
    _patient(led, 1, name="合成 太郎")
    _late_task(led)
    cfg = {**ON, "notify": {"preview_privacy": privacy}}
    assert summary.maybe_issue(led, cfg, now=MORNING) == 1
    line = next(row for row in _text(led).split("\n") if row.startswith("⚠ "))
    assert hidden not in line and shown in line and "期限切れタスク" in line


def test_morning_brief_drops_an_archived_patients_action_rows(led, monkeypatch):
    import notify_morning_brief
    _patient(led, 1, name="合成 太郎")
    _late_task(led)
    monkeypatch.setattr(notify_morning_brief, "_visit_rows", lambda day: ([{
        "project_id": 1, "visit_time": "09:30", "place_kind": "patient_room",
        "absence_kind": None, "patient_id": 11}], "ok"))
    assert summary.maybe_issue(led, ON, now=MORNING) == 1
    payload = json.loads(_events(led)[0]["payload"])
    assert payload["project_ids"] == [1] and "📅" in payload["text"]
    fixed = summary.payload_without_archived(led.db, payload, {1})
    assert fixed is not None and fixed["project_ids"] == []
    assert "合成 太郎" not in fixed["text"] and "⚠" not in fixed["text"] and "📅" not in fixed["text"]
    assert "要対応 0件" in fixed["text"] and "アーカイブした患者の2件は省きました" in fixed["text"]


@pytest.mark.parametrize("block,brief_expected", [
    ({"morning_brief": False}, False),
    ({"morning_brief_suppress_digest": False}, True),
])
def test_morning_brief_opt_outs_keep_the_single_digest(led, block, brief_expected):
    import notify_digest
    _patient(led, 1, name="合成 太郎")
    _morning_med_post(led, mid=210)
    cfg = _matrix_cfg({"enabled": True, "target": "discord:2", **block})
    assert summary.maybe_issue(led, cfg, now=MORNING) == 1
    [record] = _records(led)
    assert ("morning_brief" in record) is brief_expected
    assert notify_digest.maybe_enqueue(led, cfg, now=MORNING) == 1
    assert _digest_rows(led)[0]["state"] == "pending"


def test_morning_brief_local_view_filters_rows_to_the_readers_scope(led):
    import periodic_summary_view
    _patient(led, 1, name="合成 太郎")
    _patient(led, 2, name="合成 花子")
    _late_task(led, 1)
    _late_task(led, 2)
    assert summary.maybe_issue(led, ON, now=MORNING) == 1
    view = SimpleNamespace(db=led.db, meta={"synthetic": 1})
    result = periodic_summary_view.summaries(view, {1})
    [item] = result["items"]
    rows = item["morning_brief"]["rows"]
    assert [row["project_id"] for row in rows] == [1]
    assert rows[0]["name"] == "合成 太郎" and item["outside_scope"] == 1
    assert periodic_summary_view.listed_projects(result) == [1]


def test_deliver_issues_the_periodic_summary_before_the_daily_digest(led, monkeypatch):
    import notify_card_maintenance
    import notify_digest
    import notify_urgent
    import run_check
    calls = []
    monkeypatch.setattr(summary, "maybe_issue",
                        lambda *a, **k: calls.append("periodic") or 0)
    monkeypatch.setattr(notify_digest, "maybe_enqueue",
                        lambda *a, **k: calls.append("digest") or 0)
    monkeypatch.setattr(notify_urgent, "maybe_enqueue", lambda *a, **k: 0)
    monkeypatch.setattr(notify_card_maintenance, "sweep", lambda *a, **k: {})
    monkeypatch.setattr(notify_card_maintenance, "gc", lambda *a, **k: {})
    result = {"errors": []}
    run_check._deliver(led, SimpleNamespace(no_notify=True), ON, result, time.monotonic() + 60)
    assert calls[:2] == ["periodic", "digest"]
    assert result["errors"] == []

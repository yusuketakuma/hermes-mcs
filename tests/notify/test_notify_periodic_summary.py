"""🗒 定期まとめ — one notice per configured slot, each post reported once,
built from stored extraction only. Synthetic temp ledger only."""
from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import pytest

import mcs_config
import notify_cards
import notify_card_notices
import notify_flush
import notify_periodic_summary as summary
import summary_schedule
from notify_testkit import (CFG, _at, _begin, _llm_extract, _msg, _patient,
                            _receipt, led)
from semantic_send_gate import StaleSend

__all__ = ["led"]

DAY = "2026-10-01"          # a Thursday
HOURLY = {"enabled": True}
ON = {"notify_target": "discord:1", "periodic_summary": HOURLY,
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


def _payload(led, at=-1):
    return json.loads(_events(led)[at]["payload"])


def _accept(led):
    led.db.execute("UPDATE notify_outbox SET state='accepted' WHERE kind='periodic_summary'")
    led.db.commit()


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


@pytest.mark.parametrize("block,key", [
    ({"enabled": "yes"}, "enabled"),
    ({"schedule": []}, "schedule"),
    ({"schedule": [{"days": "sunday", "times": ["07:30"]}]}, "schedule[0]"),
    ({"schedule": [{"times": ["7:30"]}]}, "schedule[0]"),
    ({"schedule": [{"times": ["07:30"], "interval_min": 30}]}, "schedule[0]"),
    ({"schedule": [{"start": "08:00", "end": "20:00", "interval_min": 5}]}, "schedule[0]"),
    ({"schedule": [{"start": "20:00", "end": "08:00", "interval_min": 60}]}, "schedule[0]"),
    ({"holidays": ["2026-13-01"]}, "holidays"),
])
def test_invalid_blocks_are_config_errors_and_turn_the_summary_off(block, key):
    errors, _warnings = mcs_config.validate_config({"periodic_summary": block})
    assert any(e.startswith(f"periodic_summary.{key}:") for e in errors)
    assert summary.settings({"periodic_summary": {"enabled": True, **block}}) is None


def test_once_per_slot_and_only_with_a_destination(led):
    assert summary.maybe_enqueue(led, ON, now=_at(DAY, 7, 0)) == 0
    assert summary.maybe_enqueue(led, {**ON, "notify_target": ""}, now=T) == 0
    assert summary.maybe_enqueue(led, {**ON, "periodic_summary": {}}, now=T) == 0
    assert summary.maybe_enqueue(led, ON, now=T) == 1
    assert summary.maybe_enqueue(led, ON, now=T + 600) == 0
    first = _payload(led)
    assert first["slot"] == "2026-10-01T12:00:00+09:00"
    assert (first["since"], first["until"]) == (T - 3600, T)
    assert "12:00のまとめです。新しい投稿はありません。" in first["text"]
    assert "12:03以降の投稿は、次回（13:00）のまとめで確認します。" in first["text"]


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
    _post(led, 109, T - 30 * 86400, facts={"summary": "前の投稿"})          # before the window
    _post(led, 110, T - 60, facts={"summary": "履歴取得の投稿"})
    led.db.execute("UPDATE messages SET posted_at_ts=? WHERE message_id=110", (T - 30 * 86400,))
    led.db.commit()
    assert summary.maybe_enqueue(led, ON, now=T) == 1
    text = _payload(led)["text"]
    assert "新しい投稿は9件。" in text
    assert ("■ 薬局に関係する内容（3件）\n・合成 太郎（11:13）— 便秘薬の服用後に排便あり\n"
            "・合成 太郎（11:21）— 残薬の確認をお願いしたい\n・合成 太郎（11:26）— 薬剤師へ確認依頼") in text
    assert "■ みどり薬局に関係する内容（1件）\n・合成 花子（11:14）— 契約書を家族へ渡した" in text
    assert "■ 入院の連絡（1件）\n・合成 太郎（11:16）— 総合病院へ入院。合成薬Aは継続" in text
    assert "■ ご逝去・お看取り（1件）\n・合成 花子（11:18）— 自宅でお看取り" in text
    assert "■ 要約がまだない投稿（1件）\n・合成 太郎（11:24）" in text
    assert "薬局に関係しない投稿は2件でした。" in text
    for absent in ("秘密の本文", "前の投稿", "履歴取得の投稿", "入浴介助"):
        assert absent not in text
    # the push preview names nobody
    assert _payload(led)["parts"]["preview_text"] == "12:00のまとめです。新しい投稿は9件。"


def test_next_window_starts_where_the_delivered_one_ended(led):
    _patient(led)
    _post(led, 100, T - 600, facts={"summary": "一度伝えた内容", "meds": [{"name": "合成薬A"}]})
    assert summary.maybe_enqueue(led, ON, now=T) == 1
    later = _at(DAY, 13, 1)
    # still being sent: the next slot waits instead of chaining onto an unknown outcome
    assert summary.maybe_enqueue(led, ON, now=later) == 0
    _accept(led)
    _post(led, 101, T + 600, facts={"summary": "新しい内容", "meds": [{"name": "合成薬A"}]})
    assert summary.maybe_enqueue(led, ON, now=later) == 1
    second = _payload(led)
    assert second["since"] == T
    assert "新しい投稿は1件。" in second["text"] and "一度伝えた内容" not in second["text"]


def test_an_undelivered_summary_is_covered_again(led):
    _patient(led)
    _post(led, 100, T - 600, facts={"summary": "届かなかった内容", "meds": [{"name": "合成薬A"}]})
    assert summary.maybe_enqueue(led, ON, now=T) == 1
    led.db.execute("UPDATE notify_outbox SET state='suppressed',next_try=NULL")
    led.db.commit()
    assert summary.maybe_enqueue(led, ON, now=T + 600) == 0          # the same slot is not retried
    assert summary.maybe_enqueue(led, ON, now=_at(DAY, 13, 1)) == 1
    assert "届かなかった内容" in _payload(led)["text"]


def test_a_long_gap_is_limited_to_a_day_and_says_so(led):
    _patient(led)
    led.db.commit()
    assert summary.maybe_enqueue(led, ON, now=T) == 1
    _accept(led)
    later = _at("2026-10-04", 9, 0)
    _post(led, 100, later - 2 * 86400, facts={"summary": "二日前の投稿"})
    assert summary.maybe_enqueue(led, ON, now=later) == 1
    payload = _payload(led)
    assert payload["since"] == later - 86400
    assert "直近24時間の投稿だけ" in payload["text"] and "二日前の投稿" not in payload["text"]


def test_a_post_waiting_for_extraction_moves_to_the_next_summary(led):
    _patient(led)
    _post(led, 100, T - 1200, facts={"summary": "要約済み", "meds": [{"name": "合成薬A"}]})
    _post(led, 101, T - 300)                               # extraction still running
    _post(led, 102, T - 200, facts={"summary": "後の投稿", "meds": [{"name": "合成薬A"}]})
    assert summary.maybe_enqueue(led, ON, now=T) == 1
    first = _payload(led)
    assert first["until"] == T - 300
    assert "新しい投稿は1件。" in first["text"] and "後の投稿" not in first["text"]
    assert "11:58以降の投稿は、次回（13:00）のまとめで確認します。" in first["text"]
    _accept(led)
    later = _at(DAY, 13, 1)
    assert summary.maybe_enqueue(led, ON, now=later) == 1
    text = _payload(led)["text"]
    assert "新しい投稿は2件。" in text and "後の投稿" in text
    assert "■ 要約がまだない投稿（1件）" in text         # waited past the grace period


def test_only_waiting_posts_delay_the_slot_instead_of_reporting_zero(led):
    _patient(led)
    _post(led, 100, T - 300)
    assert summary.maybe_enqueue(led, ON, now=T) == 0
    assert summary.maybe_enqueue(led, ON, now=T + summary.GRACE_S) == 1
    assert "■ 要約がまだない投稿（1件）" in _payload(led)["text"]


def test_long_lists_fold_instead_of_overflowing_the_text_notice(led):
    _patient(led)
    for n in range(40):
        _post(led, 100 + n, T - 3000 + n, facts={
            "summary": "薬" * 60, "meds": [{"name": "合成薬A"}]})
    _post(led, 200, T - 100, facts={"summary": "総合病院へ入院", "events": ["admission"]})
    assert summary.maybe_enqueue(led, ON, now=T) == 1
    text = _payload(led)["text"]
    assert len(text) <= summary.NOTICE_BUDGET
    assert "■ 薬局に関係する内容（40件）" in text and "件\n" in text and "・…他" in text
    assert "総合病院へ入院" in text                       # short sections survive


def test_tick_hook_and_text_relay(led, monkeypatch):
    import run_check
    monkeypatch.setattr(summary.time, "time", lambda: T)
    monkeypatch.setattr(notify_flush, "flush", lambda *a, **k: None)
    result = {"errors": []}
    run_check._deliver(led, SimpleNamespace(no_notify=True), ON, result, None)
    assert result.get("periodic_summary") == 1
    assert not [e for e in result["errors"] if "periodic_summary" in e]
    [ev] = _events(led)
    assert ev["route"] == "text"
    monkeypatch.setattr(notify_flush, "_config", lambda: ON)
    text, files = notify_flush._format_event(led, ev)
    assert text.startswith("【🗒 MCS 定期まとめ（10-01 12:00）】") and files == []
    monkeypatch.setattr(notify_flush, "_config", lambda: {"notify_target": "discord:1"})
    with pytest.raises(StaleSend, match="periodic_summary_disabled"):
        notify_flush._format_event(led, ev)


def test_cards_on_delivers_a_notice_and_accepts_the_event(led):
    cfg = {**CFG, "periodic_summary": HOURLY}
    _patient(led)
    _post(led, 100, T - 600, facts={"summary": "要約済み", "meds": [{"name": "合成薬A"}]})
    assert summary.maybe_enqueue(led, cfg, now=T) == 1
    [ev] = _events(led)
    assert ev["route"] == "interactive"
    assert notify_cards.dispatch_intent(led, dict(ev), cfg, now=T) == {"dispatched": True}
    [render] = notify_card_notices._notice_renders(led.db, ev["event_id"])
    spec = json.loads(render["spec_json"])
    assert spec["op"] == "notice" and spec["parts"]["preview_text"].startswith("12:00のまとめです。")
    assert _begin(led, render, n=1, cfg=cfg)["granted"] is True
    _receipt(led, render, f"{1:016x}", message_id="m-1", n=2)
    assert _events(led)[0]["state"] == "accepted"
    # turned off while queued: an unsent notice is dropped, not sent late
    _post(led, 101, T + 3000, facts={"summary": "次の内容", "meds": [{"name": "合成薬A"}]})
    assert summary.maybe_enqueue(led, cfg, now=_at(DAY, 13, 1)) == 1
    off = {**CFG, "periodic_summary": {"enabled": False}}
    assert notify_cards.dispatch_intent(led, dict(_events(led)[1]), off, now=T + 3600) \
        == {"suppressed": True}

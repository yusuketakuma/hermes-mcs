"""完全合成の再確認候補で対象・引用・時点と通知形式を検証する。"""
import json

import pytest

import alert_view
import notify_render
from notify_testkit import NOW, _msg, _patient, led

__all__ = ["led"]


def test_grounded_reason_and_separate_post_observation_times(led):
    _patient(led)
    _msg(led, 100, body="本人は息苦しいと話しています。担当者へ連絡します。", ts=NOW - 3600)
    checked = {"project_id": 1, "message_id": 100, "subject": "patient",
               "reasons": ["本人は息苦しいと話しています。"], "observed_at": NOW}
    parts = alert_view.render_parts(checked, led.db)
    assert parts["containers"][1]["rule"] is True
    assert notify_render.parts_text(parts).count(notify_render.SECTION_RULE) >= 1
    from adapters.discord.cards import _zones
    assert len(_zones({"kind": "signal", "parts": parts}, str)[0]) >= 2
    from adapters.slack.presentation import render_parts
    assert [block["type"] for block in render_parts(parts, card_kind="signal")][:3] == [
        "header", "divider", "section"]
    from present_lineworks import urgent_room_head
    assert notify_render.parts_text(urgent_room_head(parts)).count(notify_render.SECTION_RULE) >= 1
    text = notify_render.parts_text(parts)
    assert "患者本人" in text and "引用: 本人は息苦しいと話しています。" in text
    assert "投稿 " in text and "判定 " in text and "AI" not in text
    assert "記録がないことは未対応・業務完了を意味しません" not in text
    # reason before sender/time; the patient name appears once
    assert text.index("引用: ") < text.index("投稿 ")
    assert parts["preview_text"].startswith("🚨 緊急度高 ")
    assert "MCSで開く" in text and "投稿 #100" in text
    assert len(text) < 600
    assert "🚨" in notify_render.parts_text(parts, "discord")
    from adapters.slack.presentation import render_parts
    blocks = render_parts(parts, silent=True)
    assert blocks[0]["type"] == "header"


@pytest.mark.parametrize("subject", [None, "family", "unknown", "other", "invalid"])
def test_unconfirmed_subject_never_labelled_patient(led, subject):
    _patient(led)
    _msg(led, 100)
    text = notify_render.parts_text(alert_view.render_parts({"project_id": 1, "message_id": 100, "subject": subject}, led.db))
    assert "対象人物は未確認" in text and "患者本人" not in text


@pytest.mark.parametrize("body,state,pid,reasons", [
    ("合成理由。合成理由。", "full", 1, ["合成理由。"]),
    ("合成理由。", "deleted", 1, ["合成理由。"]),
    ("合成理由。", "full", 2, ["合成理由。"]),
    ("合成理由。", "full", 1, ["捏造理由", "", None]),
])
def test_unavailable_or_cross_scope_reason_never_quoted(led, body, state, pid, reasons):
    _patient(led)
    _msg(led, 100, body=body)
    with led.db:
        led.db.execute("UPDATE messages SET body_state=? WHERE message_id=100", (state,))
    parts = alert_view.render_parts({"project_id": pid, "message_id": 100, "reasons": reasons}, led.db)
    assert not any(p["type"] == "quote" for p in parts["containers"])
    assert "緊急理由の引用は未取得" in notify_render.parts_text(alert_view.render_parts(
        {"project_id": pid, "message_id": 100, "reasons": reasons}, led.db))


def test_quotes_deduplicated_bounded_and_never_whole_body_fallback(led):
    _patient(led)
    _msg(led, 100, body="理由一。理由二。理由三。PRIVATE-SYNTHETIC-CANARY")
    parts = alert_view.render_parts({"project_id": 1, "message_id": 100,
                                    "reasons": ["理由一。", "理由一。", "理由二。", "理由三。"]}, led.db)
    assert [p["text"] for p in parts["containers"] if p["type"] == "quote"] == ["理由一。", "理由二。"]
    assert "CANARY" not in notify_render.parts_text(parts)


def test_long_reason_never_truncates_negation_or_subject_tail(led):
    _patient(led)
    quote = "合成記述" * 50 + "本人の症状ではありません。"
    _msg(led, 100, body=quote)
    parts = alert_view.render_parts({"project_id": 1, "message_id": 100, "reasons": [quote]}, led.db)
    assert not any(p["type"] == "quote" for p in parts["containers"])
    assert "緊急理由の引用は未取得" in notify_render.parts_text(parts)


@pytest.mark.parametrize("timestamp", [True, float("nan"), -1, 1e30, None])
def test_unknown_observation_time_is_explicit(timestamp):
    text = notify_render.parts_text(alert_view.render_parts({"project_id": 1, "message_id": 100, "observed_at": timestamp}))
    assert "判定 日時未取得" in text and "不明" not in text


def test_missing_post_time_reads_as_unobtained(led):
    _patient(led)
    _msg(led, 100)
    with led.db:
        led.db.execute("UPDATE messages SET posted_at=NULL WHERE message_id=100")
    text = notify_render.parts_text(alert_view.render_parts(
        {"project_id": 1, "message_id": 100, "observed_at": 1790000000}, led.db))
    assert "投稿 日時未取得 · 判定 " in text and "不明" not in text


def test_source_preview_fields_come_from_same_patient_message_not_checked_overrides(led):
    _patient(led)
    _msg(led, 100, body="本人の息苦しさを確認します。PRIVATE-SYNTHETIC-TAIL")
    with led.db:
        led.db.execute("UPDATE messages SET sender_name='合成発信者',organization='合成所属',posted_at='2026-10-06T08:30:00+09:00' WHERE message_id=100")
    parts = alert_view.render_parts({"project_id": 1, "message_id": 100,
        "subject": "patient", "reasons": ["本人の息苦しさを確認します。"],
        "source_sender": "UNTRUSTED-SENDER", "source_date": "UNTRUSTED-DATE"}, led.db)
    assert "合成発信者（合成所属） / 10-06 08:30" in parts["preview_text"]
    assert "合成発信者（合成所属） · 投稿 " in notify_render.parts_text(parts)
    assert "本人の息苦しさを確認します。" in parts["preview_text"]
    assert "UNTRUSTED" not in notify_render.parts_text(parts)
    assert "PRIVATE-SYNTHETIC-TAIL" not in parts["preview_text"]



def test_card_fields_follow_screen_row_order(led):
    _patient(led)
    _msg(led, 100, body="本人は息苦しいと話しています。", ts=NOW - 3600)
    parts = alert_view.render_parts({"project_id": 1, "message_id": 100, "subject": "patient",
                                    "reasons": ["本人は息苦しいと話しています。"], "observed_at": NOW}, led.db)
    text = notify_render.parts_text(parts)
    positions = [text.index(label) for label in ("種類:", "患者:", "場所:", "理由:", "経過:", "状態:")]
    assert positions == sorted(positions)
    assert "状態: 再確認候補" in text


def test_alert_link_uses_the_followup_item_identifier(led):
    _patient(led)
    _msg(led, 100, body="本人は息苦しいと話しています。", ts=NOW - 3600)
    with led.db:
        led.db.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,message_id,priority,first_seen_at,last_seen_at,opened_at) VALUES(?,?,?,?,?,?,?,?,?)",
                       ("d" * 32, "urgent:100", "urgent", 1, 100, 3, 1.0, 1.0, 1.0))
    cfg = {"remote_access": {"tailnet_host": "mac-mini.example.ts.net"}, "notify": {"card_local_link": True}}
    parts = alert_view.render_parts({"project_id": 1, "message_id": 100, "subject": "patient", "observed_at": NOW}, led.db, cfg)
    text = notify_render.parts_text(parts)
    assert "画面で開く: https://mac-mini.example.ts.net/#item=" + "d" * 32 in text
    assert "#item=100" not in text
    from adapters.slack.presentation import render_parts as slack_blocks
    rendered = json.dumps(slack_blocks(parts), ensure_ascii=False)
    assert "<https://mac-mini.example.ts.net/#item=" + "d" * 32 + "|画面で開く>" in rendered
    from adapters.discord.cards import _zones
    assert any("画面で開く" in line for line in _zones({"kind": "signal", "parts": parts}, str)[1])
    from present_lineworks import parts_text as lineworks_text, urgent_room_head
    assert "画面で開く" in lineworks_text(urgent_room_head(parts))
    parts = alert_view.render_parts({"project_id": 1, "message_id": 100, "subject": "patient", "observed_at": NOW},
                                    led.db, {"remote_access": cfg["remote_access"]})
    assert "画面で開く" not in notify_render.parts_text(parts)


def _item(led, item_id, source_key, kind, mid, *, closed_at=None, seen=1.0):
    with led.db:
        led.db.execute(
            "INSERT INTO followup_items(item_id,source_key,kind,project_id,message_id,priority,"
            "first_seen_at,last_seen_at,closed_at,opened_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (item_id, source_key, kind, 1, mid, 2, seen, seen, closed_at, seen))


def test_request_notice_links_the_open_addressed_post_item(led):
    _patient(led)
    _msg(led, 100, body="薬剤師さん、残薬を確認してください。", ts=NOW - 3600)
    cfg = {"remote_access": {"tailnet_host": "mac-mini.example.ts.net"}, "notify": {"card_local_link": True}}
    checked = {"project_id": 1, "message_id": 100, "subject": "patient", "observed_at": NOW,
               "notice_kind": "request"}
    # a closed item is settled work: no link to it
    _item(led, "e" * 32, "mention:100", "mention", 100, closed_at=2.0, seen=2.0)
    assert "画面で開く" not in notify_render.parts_text(alert_view.render_parts(checked, led.db, cfg))
    _item(led, "f" * 32, "loop:7", "loop", 100)
    text = notify_render.parts_text(alert_view.render_parts(checked, led.db, cfg))
    assert "画面で開く: https://mac-mini.example.ts.net/#item=" + "f" * 32 in text
    with led.db:
        led.db.execute("UPDATE followup_items SET closed_at=NULL WHERE item_id=?", ("e" * 32,))
    text = notify_render.parts_text(alert_view.render_parts(checked, led.db, cfg))
    assert "#item=" + "e" * 32 in text


def test_untyped_link_ignores_closed_items_of_the_same_post(led):
    import notify_local_link
    _patient(led)
    _msg(led, 100, body="本文", ts=NOW - 3600)
    _item(led, "a" * 32, "mention:100", "mention", 100, closed_at=2.0)
    _item(led, "b" * 32, "urgent:100", "urgent", 100)
    assert notify_local_link.item_id_for_message(led.db, 1, 100) == "b" * 32

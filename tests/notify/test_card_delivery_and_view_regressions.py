"""Card attachment delivery, live views, health alerts and transport gate — synthetic temp ledger only."""
from __future__ import annotations

import asyncio
import semantic_send_gate
import notify_parts
import hashlib
import json
import os
import sys

import pytest

import notify_cards
import notify_card_maintenance
import notify_spool
import notify_action_context
import notify_action_tokens
import notify_actions
import notify_action_views
import notify_cmds
import notify_flush
import notify_event_format
import notify_sender
import mcs_util
import notify_render
import notify_card_footer
import notify_part_receipts
from mcs_util import payload_hash
from semantic_projection import PROJECTION_VERSION
from inference_version import CURRENT_VERSION, VERSION_KEY
from notify_testkit import (
    CFG, CLICKER, NOW, ORIGIN, SCOPE, _begin, _card, _click, _delivered_card,
    _dispatch, _intent, _latest_render, _llm_extract, _msg, _receipt,
    _seed_thread, _spec, _token_for, _uuid, led, pinned_clock,
)
from slack_testkit import ROOT_TS, SCOPE as SLACK_SCOPE, SLACK, _granted_card, _mkworld

__all__ = ["led", "pinned_clock"]
pytestmark = pytest.mark.usefixtures("pinned_clock")


def _attachment(led, tmp_path, mid=100, name="syn.bin"):
    blob = b"synthetic-file"
    f = tmp_path / f"blob-{mid}.bin"
    f.write_bytes(blob)
    aid = led.db.execute(
        "INSERT INTO attachments(message_id,file_id,name,local_path,"
        "bytes,sha256,state) VALUES(?,?,?,?,?,?,'downloaded')",
        (mid, f"file-{mid}", name, str(f), len(blob),
         hashlib.sha256(blob).hexdigest())).lastrowid
    led.db.commit()
    return aid


def _followups(led):
    return [json.loads(r["payload"])["attachment_id"] for r in led.db.execute(
        "SELECT payload FROM notify_outbox WHERE kind='attachment_followup' "
        "AND state!='suppressed'")]


# 1 ---------------------------------------------------------------------

@pytest.mark.parametrize("transport", ["slack", "discord"])
def test_earlier_native_content_fp_drifts_layout_once_and_keeps_ack_source(led, transport):
    if transport == "slack":
        _seed_thread(led)
        assert _dispatch(led, _intent(led), SLACK)["dispatched"]
        world = _mkworld(led)
        asyncio.run(_granted_card(world.worker, led, world.root))
        spec = _spec(led)
        actor = "slack:T_SYNTHETIC:U_OPERATOR"
        token = _token_for(spec, "ack")
        request = {"version": 2, "transport": "slack", "op": "notification",
                   "command_id": f"{token}:{'ab' * 8}", "actor": actor,
                   "token": token, "origin": {**SLACK_SCOPE, "message_id": ROOT_TS}}
        assert notify_cmds.validate_int(request) is None
        assert notify_actions.apply_notification(led, request, SLACK, now=NOW)["outcome"] == "applied"
    else:
        spec = _delivered_card(led)
        actor = CLICKER
        assert _click(led, spec, "ack")["outcome"] == "applied"
    card = _card(led)
    assert card["transport"] == transport
    content = notify_cards.card_content(led.db, card)
    assert content["shown"] == ([100] if transport == "slack" else [100, 101])
    old_fp = payload_hash({"c": content["containers"], "f": content["footer"],
                           "s": content["shown"], "p": content["page"],
                           "a": content.get("actor_fp")})
    card.update(content_fp=old_fp, source_fp=content["source_fp"])
    source_generation = card["source_generation"]
    acknowledged = notify_card_footer.current_ackers(led.db, card["card_id"], source_generation, content["shown"])
    assert acknowledged == [actor]
    drift = notify_cards._generation_drift(card, content)
    assert drift["presentation_generation"] == card["presentation_generation"] + 1
    assert "source_generation" not in drift and "source_fp" not in drift
    card.update(drift)
    assert card["source_generation"] == source_generation
    assert notify_card_footer.current_ackers(led.db, card["card_id"], source_generation, content["shown"]) == acknowledged
    assert notify_cards._generation_drift(card, content) == {}
    changed = {**content, "preview_text": "別のプレビュー"}
    assert notify_cards._presentation_fp(card, changed) == card["content_fp"]


@pytest.mark.parametrize("transport", ["lineworks", None])
def test_legacy_content_fp_migrates_only_when_delivery_presentation_changes(led, transport):
    _delivered_card(led)
    card = _card(led)
    card["layout"] = 1                    # a card created before layout 2
    if transport is None:
        card.pop("transport")
    else:
        card["transport"] = transport
    content = notify_cards.card_content(led.db, card)
    assert "thread_layout" not in content
    assert "layout" not in content
    old_fp = payload_hash({"c": content["containers"], "f": content["footer"],
                           "s": content["shown"], "p": content["page"],
                           "a": content.get("actor_fp")})
    card.update(content_fp=old_fp, source_fp=content["source_fp"])
    drift = notify_cards._generation_drift(card, content)
    if transport == "lineworks":
        # chat_format_version=1 is a presentation change: unchanged content migrates
        assert drift == {"presentation_generation": card["presentation_generation"] + 1,
                         "content_fp": notify_cards._presentation_fp(card, content)}
        card.update(drift)
        assert notify_cards._generation_drift(card, content) == {}
    else:
        assert drift == {}
        assert notify_cards._generation_drift(card, content) == {}
    changed = {**content, "preview_text": "別のプレビュー"}
    assert notify_cards._presentation_fp(card, changed) == card["content_fp"]


def test_layout_one_card_keeps_legacy_face_and_new_cards_use_layout_two(led):
    _delivered_card(led)
    card = _card(led)
    # Reply cards use layout twelve; ordinary faces use the newest layout thirteen.
    assert card["layout"] == notify_cards.FACE_LAYOUT == 13
    assert notify_cards.CARD_LAYOUT == 13 and notify_cards.REPLY_LAYOUT == 12
    new = notify_cards.card_content(led.db, card)
    legacy = notify_cards.card_content(led.db, {**card, "layout": 1})
    assert " · 起点 " in legacy["containers"][0]["text"]
    assert " · 起点 " not in new["containers"][0]["text"]
    assert notify_render.content_fingerprint(legacy) != notify_render.content_fingerprint(new)


def test_concise_layout_uses_short_check_wording_and_older_layout_is_unchanged(led):
    _seed_thread(led, mids=(100,))
    led.db.execute("UPDATE messages SET body_text=? WHERE message_id=100",
                   ("合成です。受診かもしれません。",))
    led.db.commit()
    _llm_extract(led, 100, {"event_records": [
        {"kind": "exam", "evidence": "受診かもしれません", "unverified": True}]})
    _dispatch(led, _intent(led, payload={"message_ids": [100]}))
    card = _card(led)
    assert card["layout"] == notify_cards.FACE_LAYOUT == 13
    concise = "\n".join(part["text"] for part in notify_cards.card_content(led.db, card)["containers"]
                        if part.get("type") == "text")
    legacy = "\n".join(part["text"] for part in notify_cards.card_content(led.db, {**card, "layout": 11})["containers"]
                       if part.get("type") == "text")
    assert "🔎 要確認 1件" in concise
    assert "本文で確認が必要" not in concise
    assert "🔎 本文で確認が必要 1件" in legacy
    assert "🔎 要確認" not in legacy
    legacy_card = {**card, "layout": 11}
    legacy_content = notify_cards.card_content(led.db, legacy_card)
    legacy_card["content_fp"] = notify_cards._presentation_fp(legacy_card, legacy_content)
    assert notify_cards._presentation_fp(
        legacy_card, notify_cards.card_content(led.db, legacy_card)) == legacy_card["content_fp"]


# 2 ---------------------------------------------------------------------

def test_pending_text_followup_owns_the_file_not_the_part(led, tmp_path):
    _seed_thread(led)
    aid = _attachment(led, tmp_path)
    assert [a["attachment_id"] for a in notify_parts._plan_attachments(led.db, [100])] == [aid]
    led.outbox_add("attachment_followup", 1,
                   {"attachment_id": aid, "message_id": 100})
    assert notify_parts._plan_attachments(led.db, [100]) == []
    led.db.execute("UPDATE notify_outbox SET state='suppressed' "
                   "WHERE kind='attachment_followup'")
    assert [a["attachment_id"] for a in notify_parts._plan_attachments(led.db, [100])] == [aid]


@pytest.mark.parametrize("state", ["pending", "delivered", "unknown"])
def test_followup_aborts_while_a_card_part_owns_the_file(led, tmp_path, state):
    _seed_thread(led)
    aid = _attachment(led, tmp_path)
    _dispatch(led, _intent(led))
    led.db.execute("UPDATE notification_render_parts SET state=? "
                   "WHERE kind='attachment_part'", (state,))
    with pytest.raises(semantic_send_gate.StaleSend):
        notify_event_format._followup_files(
            led, {"attachment_id": aid, "message_id": 100}, 1)


# 3 ---------------------------------------------------------------------

def _part_receipt(led, render, part_id, **fields):
    req = {"version": 1, "op": "part_receipt", "command_id": _uuid(77),
           "attempt_id": f"p:{render['delivery_id'].replace('-', '')}:{part_id}",
           "delivery_id": render["delivery_id"],
           "render_rev": render["render_rev"],
           "payload_hash": render["payload_hash"], "route_epoch": 1,
           "correlation": render["correlation"], **SCOPE,
           "part_id": part_id, **fields}
    return notify_part_receipts.apply_part_receipt(led, req, CFG, now=NOW)


def test_failed_thread_hands_held_files_to_the_text_followup(led, tmp_path):
    _seed_thread(led)
    # a long body overflows the face -> the file binds a thread body_part
    # surface, so a failed thread still holds it for the text followup
    _msg(led, 102, parent=100, body="あ" * 8000)
    aid = _attachment(led, tmp_path, mid=102)
    _dispatch(led, _intent(led, payload={"message_ids": [100, 101, 102]}))
    render = _latest_render(led)
    grant = _begin(led, render)
    _receipt(led, render, grant["attempt_id"], message_id="m-9")
    out = _part_receipt(led, render, "thread", result="not_sent",
                        error_code="http_403")
    assert out["applied"] is True
    assert led.db.execute(
        "SELECT state FROM notification_render_parts WHERE attachment_id=?",
        (aid,)).fetchone()["state"] == "held"
    assert _followups(led) == [aid]
    # the held part never blocks the followup it was handed to
    text, files = notify_event_format._followup_files(
        led, {"attachment_id": aid, "message_id": 100}, 1)
    assert files and "添付ファイル（後送）" in text


def test_unknown_thread_keeps_files_for_the_next_render(led, tmp_path):
    _seed_thread(led)
    _attachment(led, tmp_path)
    _dispatch(led, _intent(led))
    render = _latest_render(led)
    grant = _begin(led, render)
    _receipt(led, render, grant["attempt_id"], message_id="m-9")
    _part_receipt(led, render, "thread", result="unknown")
    assert _followups(led) == []


# 4 ---------------------------------------------------------------------

def test_tasks_view_is_live_and_not_persisted(led):
    import notify_testkit as kit
    spec = _delivered_card(led)
    kit._add_request(led, title="合成タスク1")
    notify_card_maintenance.sweep(led, CFG, now=NOW + 1)
    kit._deliver(led)
    spec = _spec(led)
    tok = _token_for(spec, "tasks")
    req = {"version": 1, "op": "notification",
           "command_id": f"{tok}:{'ab' * 8}", "actor": CLICKER,
           "token": tok, "origin": dict(ORIGIN, message_id="m-9")}
    first = notify_actions.apply_notification(led, dict(req), CFG, now=NOW + 2)
    assert [t["title"] for t in first["tasks"]] == ["合成タスク1"]
    kit._add_request(led, title="合成タスク2")
    again = notify_actions.apply_notification(led, dict(req), CFG, now=NOW + 3)
    assert sorted(t["title"] for t in again["tasks"]) == ["合成タスク1", "合成タスク2"]
    stored = led.db.execute("SELECT receipt_json FROM command_receipts "
                            "WHERE command_id=?", (req["command_id"],)).fetchone()
    assert "合成タスク" not in stored["receipt_json"]
    assert "token_ctx" not in json.loads(stored["receipt_json"])


# 6 ---------------------------------------------------------------------

def test_extract_ref_skips_message_shown_from_canonical_projection(led):
    _seed_thread(led)
    _llm_extract(led, 101, {"meds": []})
    assert notify_action_context._extract_ref(led.db, 1, root=100)["message_id"] == 101
    h = led.db.execute("SELECT content_hash FROM messages WHERE message_id=101"
                       ).fetchone()[0]
    led.db.execute(
        "INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,"
        "created_at) VALUES('canonical_projection',1,101,'{}','test',?,?)",
        (json.dumps({"hash": h, "projection_version": PROJECTION_VERSION,
                     VERSION_KEY: CURRENT_VERSION}), NOW))
    assert notify_action_context._extract_ref(led.db, 1, root=100) is None


# 7 ---------------------------------------------------------------------

def test_long_attachment_name_keeps_its_extension(led, tmp_path):
    _seed_thread(led)
    _attachment(led, tmp_path, name="写" * 300 + ".png")
    (entry,) = notify_parts._plan_attachments(led.db, [100])
    assert len(entry["name"]) == 200 and entry["name"].endswith("….png")


# 8 ---------------------------------------------------------------------

def test_health_write_failed_alert_is_sent(led, monkeypatch, tmp_path):
    import health_report

    health = tmp_path / "health.json"
    health.write_text(json.dumps({"at": NOW - 1}))
    monkeypatch.setattr(health_report, "HEALTH_FILE", str(health))
    monkeypatch.setattr(mcs_util, 'hermes_exe', lambda cfg: sys.executable)
    monkeypatch.setattr(notify_sender, 'target', lambda *a: "synthetic")
    monkeypatch.setattr(notify_sender, 'send_argv', lambda *a, kind=None: ["hermes"])
    monkeypatch.setattr(notify_flush, "_config", lambda: {})
    sent = []
    monkeypatch.setattr(notify_sender, 'send',
                        lambda argv, content, *a, **k: sent.append(content))
    led.outbox_add("health_write_failed", None,
                   {"detail": "OSError", "run_id": 7})
    notify_flush.flush(led)
    assert len(sent) == 1
    text = sent[0]
    assert text.startswith("[MCSLOG]") and "監視記録の保存失敗" in text
    assert "影響:" in text and "次の操作:" in text
    assert "実行: run 7" in text
    assert text.endswith("コード: health_write_failed")
    assert "OSError" not in text
    assert led.db.execute("SELECT state FROM notify_outbox WHERE "
                          "kind='health_write_failed'").fetchone()[0] == "accepted"


def test_health_watch_stalled_alert_is_sent_as_a_system_alert(led, monkeypatch):
    monkeypatch.setattr(mcs_util, 'hermes_exe', lambda cfg: sys.executable)
    targets = []
    monkeypatch.setattr(notify_sender, 'send_argv', lambda cfg, target, *a, kind=None: [target])
    monkeypatch.setattr(notify_flush, "_config", lambda: {
        "notify_target": "slack:C12345678", "notify_system_target": "slack:C87654321"})
    sent = []
    monkeypatch.setattr(notify_sender, 'send',
                        lambda argv, content, *a, **k: (targets.append(argv), sent.append(content)))
    led.outbox_add("health_watch_stalled", None, {"detail": "stale", "run_id": 7})
    notify_flush.flush(led)
    assert targets == [["slack:C87654321"]]
    (text,) = sent
    assert text.startswith("[MCSLOG]") and "監視処理の停止" in text
    assert "影響:" in text and "次の操作:" in text and "実行: run 7" in text
    assert text.endswith("コード: health_watch_stalled")
    assert led.db.execute("SELECT state FROM notify_outbox WHERE "
                          "kind='health_watch_stalled'").fetchone()[0] == "accepted"


# 9 ---------------------------------------------------------------------

@pytest.mark.parametrize("actor", ["slack:T1:U1", "lineworks:T1:U1", "unknown"])
def test_human_command_from_another_transport_is_refused(led, tmp_path, actor):
    _delivered_card(led)
    req = {"version": 1, "cmd": "request.create",
           "command_id": "11111111-2222-4333-8444-555555555558",
           "actor": actor, "human_confirmed": True, "project_id": 1,
           "source_message_id": 101, "source_hash": f"{101:064x}",
           "title": "合成タスク", "reason": "合成理由"}
    out = notify_cmds.dispatch(led, req, CFG, str(tmp_path / "data"))
    assert out["error"] == "interactive_off"
    assert led.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 0


# 10 --------------------------------------------------------------------

def test_view_results_expire_after_an_hour(led):
    _delivered_card(led)
    root = notify_spool.data_root(led)
    dirs = notify_spool.notify_dirs(root)
    spec = _spec(led)
    tok = _token_for(spec, "summary")
    env = {"version": 1, "op": "notification", "command_id": f"{tok}:{'cd' * 8}",
           "actor": CLICKER, "token": tok, "origin": dict(ORIGIN, message_id="m-9"),
           "request_id": _uuid(91)}
    notify_spool.publish_file(dirs["cmd_int"], "a.json", json.dumps(env).encode())
    notify_cmds.drain_int_commands(led, {}, CFG, root)
    path = os.path.join(dirs["cmd_results"], _uuid(91) + ".json")
    assert "body" in json.loads(open(path, encoding="utf-8").read())
    import time
    age = time.time() - os.stat(path).st_mtime
    assert notify_action_tokens.TOKEN_WRITE_S - notify_action_views.LIVE_RESULT_S - 60 < age
    notify_card_maintenance.gc(led, CFG, now=time.time() + notify_action_views.LIVE_RESULT_S + 1)
    assert not os.path.exists(path)


# 11 --------------------------------------------------------------------

def test_discord_digest_text_is_literal():
    from adapters.discord.cards import escape_md
    staff = "[link](https://x.example) ||spoiler|| **b** <@123>\n# 見出し\n> 引用\n1. 項目"
    parts = {"containers": [{"type": "heading", "text": "# 題"},
                            {"type": "text", "text": staff}],
             "footer": [{"type": "text", "text": "- 注記 _x_"}]}
    out = notify_render.parts_text(parts, "discord")
    assert "## ＃ 題" in out and escape_md(staff).replace("<@123>", "メンバー") in out
    assert "-# － 注記 ＿x＿" in out
    assert notify_render.presenter("discord").literal(staff) == escape_md(staff)
    assert "[link]" in notify_render.parts_text(parts, "plain")

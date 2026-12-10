"""Card layout zones (2026-10-05): heading identity, context/change lines,
per-post 要約 states, state footer, primary buttons, thread posts, and the
LINE WORKS planning rules. Synthetic ledger only."""
import notify_part_chunks
import present_lineworks
import json

import pytest

import extract_llm
import notify_cards
import notify_card_maintenance
import notify_card_renders
import notify_render
import notify_card_footer
from inference_version import CURRENT_VERSION, VERSION_KEY
from notify_testkit import (

    CFG, NOW, _add_request, _card, _deliver, _dispatch, _intent,
    _latest_render, _msg, _patient, _seed_thread, _signal_row, _spec,
    led as led,
)
from notify_lineworks_testkit import LINEWORKS, _deliver as _lw_deliver, _render as _lw_render
from notify_testkit import delivered_source

pytestmark = pytest.mark.usefixtures("v1_thread_bodies")


def _texts(spec):
    return [c.get("text", "") for c in spec["parts"]["containers"]]


def test_heading_names_patient_station_and_same_name_suffix(led):
    _seed_thread(led)
    led.db.execute("UPDATE patients SET station_name='あおぞら' WHERE project_id=1")
    _patient(led, 2345, name="患者A")              # a same-name room
    _dispatch(led, _intent(led))
    head = _texts(_spec(led))[0]
    # layout 2: the title is the patient alone; start date moves below
    assert head == "💬 患者A（あおぞら） #1"


def test_context_line_counts_posts_missing_replies_files_and_mention(led):
    import processing_route

    _seed_thread(led)
    led.db.execute("UPDATE messages SET reply_count=3 WHERE message_id=100")
    led.db.execute("INSERT INTO attachments(message_id,name,state) "
                   "VALUES(101,'a.jpg','downloaded')")
    led.db.commit()
    _dispatch(led, _intent(led))
    spec = _spec(led)
    texts = _texts(spec)
    header = spec["parts"]["containers"][1]
    states = dict.fromkeys(processing_route.PROVIDERS, "unknown")
    assert header["provider_scope"] == "header" and header["provider_states"] == states
    assert header["visible_providers"] == ["jev", "local"]
    assert texts[1] == ("09-24〜 · 2投稿 · 返信未取得 2件 · 📎 1 · "
                        + "解析中 · 👤 0% · Jev 不明 · 💻 不明")
    assert header["processing_status"] == "processing"
    assert header["context_progress"]["stage"] == "inputs"
    assert header["context_progress"]["percent"] == 0
    assert "採用結果の処理順" not in header["text"] and "☁" not in header["text"]
    assert spec["parts"]["provider_states_version"] == 4
    # each post is its own zone: rule before it, its 要約 state after it
    rules = [c for c in spec["parts"]["containers"] if c.get("rule")]
    progress = {mid: notify_render.progress_state(led.db, mid, CFG) for mid in (100, 101)}
    assert all(value["state"] == "processing" for value in progress.values())
    summary = notify_render._summary_block(led.db, 100, cfg=CFG,
                                           progress_by_mid=progress, label=False, include_progress=False)["text"]
    assert len(rules) == 2 and texts.count(summary) == 2
    assert summary == "要約 処理待ち"


def test_new_replies_since_the_card_was_posted(led):
    _seed_thread(led, mids=(100,))
    _dispatch(led, _intent(led, payload={"message_ids": [100]}))
    _deliver(led)
    created = _card(led)["created_at"]
    _msg(led, 101, parent=100)
    led.db.execute("UPDATE messages SET first_seen=? WHERE message_id=101",
                   (created + 5,))
    led.db.commit()
    _dispatch(led, _intent(led, payload={"message_ids": [101]}))
    assert "🆕 返信+1" in _texts(_spec(led))


def test_failed_extraction_is_named_on_the_post(led):
    import processing_route

    _seed_thread(led, mids=(100,))
    led.db.execute(
        "INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,"
        "created_at) VALUES('extract_llm',1,100,'{}','m',?,?)",
        (json.dumps({VERSION_KEY: CURRENT_VERSION, "error": 1, "attempts": 5, "hash": f"{100:064x}",
                     "extract_version": extract_llm.EXTRACT_VERSION}), NOW))
    led.db.commit()
    _dispatch(led, _intent(led, payload={"message_ids": [100]}))
    progress = {100: notify_render.progress_state(led.db, 100, CFG)}
    assert progress[100]["state"] == "attention"
    summary = notify_render._summary_block(led.db, 100, cfg=CFG,
                                           progress_by_mid=progress, label=False, include_progress=False)["text"]
    spec = _spec(led)
    assert summary in _texts(spec)
    assert summary == "要約 作成失敗"
    header = spec["parts"]["containers"][1]
    states = dict.fromkeys(processing_route.PROVIDERS, "unknown")
    assert header["provider_scope"] == "header" and header["provider_states"] == states
    assert header["visible_providers"] == ["jev", "local"]
    assert header["text"] == "09-24〜 · 1投稿 · 解析未完了・要確認 · 👤 0% · Jev 不明 · 💻 不明"
    assert header["processing_status"] == "attention"
    assert header["context_progress"]["stage"] == "inputs"
    assert header["context_progress"]["percent"] == 0
    assert "採用結果の処理順" not in header["text"] and "☁" not in header["text"]
    assert spec["parts"]["provider_states_version"] == 4


def test_footer_is_one_state_item_and_revoked_card_has_no_buttons(led):
    _seed_thread(led)
    _add_request(led, title="期限切れ", due="2020-01-01")
    led.db.execute("UPDATE patients SET fetch_state='incomplete'")
    led.db.commit()
    _dispatch(led, _intent(led))
    footer = [f for f in _spec(led)["parts"]["footer"] if f["type"] == "text"]
    assert len(footer) == 1
    assert footer[0]["text"].splitlines()[0] == "📝 タスク 1件（期限切れ 1）"
    assert "⚠ 履歴取得未完了" in footer[0]["text"]
    card = _card(led) | {"delivery_state": "revoked"}
    content = notify_render.card_content(led.db, card)
    assert "⛔ 取り下げ済み" in content["footer"][0]["text"]
    assert notify_cards._action_rows(led.db, card, content, NOW) == []


def test_signal_face_labels_type_and_state_in_japanese(led):
    _patient(led)
    _msg(led, 100)
    _signal_row(led, "s1", stype="request_overdue", state="resolved", mids=[100])
    _signal_row(led, "s2", stype="discharge_notice", mids=[100])
    _dispatch(led, _intent(led, "signal", payload={
        "signal_keys": ["s1", "s2"], "project_id": 1}))
    delivered_source(led, card_id=2, mids=(100,))
    notify_card_maintenance.sweep(led, CFG, now=NOW)
    texts = _texts(_spec(led))
    assert texts[0] == "🔔 アラート · 要確認"           # discharge is immediate
    assert "・【期限超過】note s1 · 解消" in texts[-1]
    assert "・【退院連絡】note s2\n" in texts[-1] + "\n"
    assert "未確認" not in texts[-1]
    assert "resolved" not in "".join(texts)


def test_signal_face_urgency_follows_configured_tiers(led):
    """The 要確認 heading uses the same signals.tiers resolution as delivery."""
    _patient(led)
    _msg(led, 100)
    _signal_row(led, "s1", stype="request_overdue", mids=[100])
    _dispatch(led, _intent(led, "signal", payload={
        "signal_keys": ["s1"], "project_id": 1}))
    card = _card(led)
    assert card["kind"] == "signal"

    def heading(cfg):
        return notify_render.card_content(led.db, card, cfg=cfg)["containers"][0]["text"]

    assert heading(CFG) == "🔔 アラート"                    # digest by default
    promoted = CFG | {"signals": {"notify": True,
                                  "tiers": {"request_overdue": "immediate"}}}
    assert heading(promoted) == "🔔 アラート · 要確認"


def test_signal_thread_posts_are_keyed_per_signal(led):
    _patient(led)
    _msg(led, 100)
    _signal_row(led, "s1", mids=[100])
    _signal_row(led, "s2", mids=[100])
    _dispatch(led, _intent(led, "signal", payload={
        "signal_keys": ["s1", "s2"], "project_id": 1}))
    delivered_source(led, card_id=2, mids=(100,))
    notify_card_maintenance.sweep(led, CFG, now=NOW)
    names = [p["name"] for p in _spec(led)["parts"]["manifest"]
             if p["kind"] == "body_part"]
    assert len(names) == 4 and all(n.startswith("s:") for n in names)
    assert names[0] != names[1]
    body = "".join(_spec(led)["parts"]["thread_body_parts"])
    assert "状態:" not in body and "未確認" not in body and "↳ 患者A · " in body
    assert "[MCS]" not in body and "project 1" not in body


def test_attachment_parts_carry_a_caption(led):
    _seed_thread(led)
    led.db.execute("INSERT INTO attachments(message_id,name,state,local_path,"
                   "sha256,bytes) VALUES(100,'a.jpg','downloaded','/x/a.jpg',?,1)",
                   ("ab" * 32,))
    led.db.commit()
    _dispatch(led, _intent(led))
    att = next(p for p in _spec(led)["parts"]["manifest"]
               if p["kind"] == "attachment_part")
    assert att["caption"].startswith("患者A / ") and "職員（所属未取得） / 09-24 08:40" in att["caption"]
    assert "要約処理待ち" not in att["caption"] and "📋 要約" not in att["caption"]
    assert "📎 a.jpg" in att["caption"]
    assert "要約処理待ち" in _spec(led)["parts"]["preview_text"]


def test_lineworks_card_member_names_repost_marker_and_more(led):
    cfg = json.loads(json.dumps(LINEWORKS))
    cfg["notify"]["lineworks"]["user_names"] = {"u-1": "田中"}
    render = _lw_render(led)
    spec = json.loads(render["spec_json"])
    rows = spec["parts"]["action_rows"]
    assert [b["id"] for b in rows[0]] == ["ack", "assign", "request", "link", "more"]
    assert not any(p["name"].startswith("actions#")
                   for p in spec["parts"]["manifest"] if p["kind"] == "body_part")
    # names: a configured member and an unknown one, never a mention
    card = _card(led)
    footer = [{"type": "text", "text": "✅ 確認: <@u-1>・<@u-2>"}]
    out = notify_card_footer.lineworks_member_names(footer[0]["text"],
                                               cfg["notify"]["lineworks"]["user_names"])
    assert out == "✅ 確認: 田中・メンバー"
    assert notify_card_footer.actor_label("lineworks:40029600:u-1") == "<@u-1>"
    assert card["transport"] == "lineworks"
    marked = present_lineworks.mark_reposted(spec["parts"]["containers"])
    assert "🔄 更新版" in [c.get("text") for c in marked]


def _lw_reissue(led, change=False):
    render = _lw_render(led)
    spec = json.loads(render["spec_json"])
    assert any("スタンプ 未取得" in b for b in spec["parts"]["thread_body_parts"])
    _lw_deliver(led, render)
    led.db.execute(
        "UPDATE notification_render_parts SET state='delivered',"
        "remote_id='lw:p-'||part_id WHERE delivery_id=? AND kind='body_part'",
        (render["delivery_id"],))
    if change:
        led.db.execute("UPDATE notification_render_parts SET "
                       "payload_sha256='changed' WHERE kind='body_part'")
    led.db.commit()
    with led.db:
        assert notify_cards.issue_render(led.db, 1, LINEWORKS, NOW + 1, [],
                                          force=True)
    again = json.loads(_latest_render(led)["spec_json"])
    assert again["op"] == "update"
    return [p for p in again["parts"]["manifest"] if p["kind"] == "body_part"]


def test_lineworks_identical_post_is_not_reposted(led):
    posts = _lw_reissue(led)
    assert posts and all(p.get("prior_remote_id") for p in posts)


def test_lineworks_reuses_provider_visibility_during_one_render(led, monkeypatch):
    import processing_route

    _seed_thread(led, mids=(100, 101))
    led.db.execute("UPDATE messages SET first_seen=? WHERE message_id=101", (NOW - 1,))
    led.db.commit()
    observations = []
    monkeypatch.setattr(processing_route, "visible_providers",
                        lambda: observations.append("checked") or ("openai", "jev", "local"))
    calls = []
    original = notify_card_renders.card_content

    def record_content(*args, **kwargs):
        calls.append(kwargs.get("visible_providers"))
        return original(*args, **kwargs)

    monkeypatch.setattr(notify_card_renders, "card_content", record_content)
    _dispatch(led, _intent(led), LINEWORKS)
    assert observations == ["checked"]
    assert calls == [("openai", "jev", "local"), ("openai", "jev", "local")]


def test_lineworks_changed_post_is_posted_anew(led):
    posts = _lw_reissue(led, change=True)
    assert posts and not any(p.get("prior_remote_id") for p in posts)


def test_body_chunks_never_end_blank():
    for text in ("a" * 1898 + "\n\n\n", "x" * 1899 + "\n" + " " * 30):
        chunks = notify_part_chunks.split_body_chunks(text)
        assert "".join(chunks) == text
        assert all(c.strip() for c in chunks)
        assert all(len(c) <= notify_part_chunks.THREAD_PART_LIMIT for c in chunks)


def test_lineworks_card_split_breaks_at_a_line():
    text = "\n".join(["行" * 30] * 40)
    head, rest = present_lineworks.card_split(text)
    assert len(head) <= 1000 and head.endswith("\n↓ 続き")
    assert head.removesuffix("\n↓ 続き") + "\n" + rest == text
    assert present_lineworks.card_split("短い") == ("短い", "")


@pytest.mark.parametrize("off_page", [False, True])
@pytest.mark.parametrize("changed_field", ["reply", "actor", "failed"])
def test_lineworks_stamp_change_revises_only_changed_post(led, monkeypatch, off_page, changed_field):
    # A card created before layout 7 still reposts on a stamp change.
    monkeypatch.setattr(notify_cards, "FACE_LAYOUT", 3)
    _seed_thread(led, mids=tuple(range(100, 115)) if off_page else (100, 101))
    _dispatch(led, _intent(led), LINEWORKS)
    render = _latest_render(led)
    if off_page:
        assert 100 not in notify_card_renders.card_content(led.db, _card(led), cfg=LINEWORKS)["shown"]
    _lw_deliver(led, render)
    observed = {"reactions": {"value": [{"type": "viewed", "count": 2,
                                         "self_reacted": False}], "observed_at": NOW}}
    with led.db:
        led.db.execute("INSERT INTO message_metadata(message_id,source,content,checked_at,last_error) "
                       "VALUES(100,'capture',?,?,NULL)", (json.dumps(observed), NOW))
    actors = [{"actor_id": 7, "reaction_type": "viewed", "name": "合成人員"}]
    led.save_reaction_actors(100, actors, True, now=NOW)
    assert notify_card_maintenance.sweep(led, LINEWORKS, now=NOW + 1)["updated"] == 1
    spec = json.loads(_latest_render(led)["spec_json"])
    root = next(p for p in spec["parts"]["manifest"] if p.get("name") == "m:100:header#1")
    reply = next(p for p in spec["parts"]["manifest"] if p.get("name") == "m:101:header#1")
    text = spec["parts"]["thread_body_parts"][int(root["part_id"].split(":")[1]) - 1]
    assert text.index("要約 処理待ち") < text.index("スタンプ 👀2")
    assert "本文" not in text
    assert "本文" in spec["parts"]["thread_body_parts"]
    assert "合成人員" in text and "投稿時点" in text
    assert "prior_remote_id" not in root
    assert reply["prior_remote_id"]  # the unchanged reply is skipped, not reposted
    from adapters.common import envelopes
    from notify_lineworks_testkit import MID, _apply, _claim
    claim = _claim(_latest_render(led), attempt="c" * 16)
    assert _apply(led, envelopes.transport_begin(claim))["granted"]
    assert _apply(led, envelopes.transport_receipt(claim, "delivered", message_id=MID))["applied"]
    for part in spec["parts"]["manifest"][1:]:
        remote_id = part.get("prior_remote_id") or "lw:revision:" + part["part_id"]
        assert _apply(led, envelopes.part_receipt(claim, part, "delivered", remote_id=remote_id))["applied"]
    assert notify_card_maintenance.sweep(led, LINEWORKS, now=NOW + 2)["updated"] == 0
    # Re-observation of unchanged counts is not a new immutable post.
    observed["reactions"]["observed_at"] = NOW + 600
    with led.db:
        led.db.execute("UPDATE message_metadata SET content=?,checked_at=? WHERE message_id=100",
                       (json.dumps(observed), NOW + 600))
    led.save_reaction_actors(100, actors, True, now=NOW + 600)
    assert notify_card_maintenance.sweep(led, LINEWORKS, now=NOW + 601)["updated"] == 0
    # An unrelated reply update must also reuse the timestamp-only changed root.
    from notify_testkit import _extract
    if changed_field == "reply":
        _extract(led, 101, {"summary": "合成返信の新しい要約"}, kind="extract_llm")
    elif changed_field == "actor":
        led.save_reaction_actors(100, [{**actors[0], "name": "合成更新名"}], True, now=NOW + 601)
    else:
        with led.db:
            led.db.execute("UPDATE message_metadata SET last_error='network_error' WHERE message_id=100")
    assert notify_card_maintenance.sweep(led, LINEWORKS, now=NOW + 602)["updated"] == 1
    revised = json.loads(_latest_render(led)["spec_json"])
    root = next(p for p in revised["parts"]["manifest"] if p.get("name") == "m:100:header#1")
    reply = next(p for p in revised["parts"]["manifest"] if p.get("name") == "m:101:header#1")
    if changed_field == "reply":
        assert root["prior_remote_id"]
        assert "prior_remote_id" not in reply
    else:
        assert "prior_remote_id" not in root
        assert reply["prior_remote_id"]
        revised_text = revised["parts"]["thread_body_parts"][int(root["part_id"].split(":")[1]) - 1]
        assert ("合成更新名" if changed_field == "actor" else "再取得失敗") in revised_text


@pytest.mark.parametrize("changed_field", ["actor", "failed", "actors_failed", "reply"])
def test_layout7_lineworks_stamp_only_change_waits_for_the_next_repost(led, changed_field):
    """Owner decision 2026-11-16: a stamp alone never reposts a LINE WORKS
    card; a failed stamp read or another change still does, and the
    repost then carries the current stamp rows."""
    _seed_thread(led, mids=(100, 101))
    _dispatch(led, _intent(led), LINEWORKS)
    assert _card(led)["layout"] == notify_cards.FACE_LAYOUT == 13
    _lw_deliver(led, _latest_render(led))
    observed = {"reactions": {"value": [{"type": "viewed", "count": 2,
                                         "self_reacted": False}], "observed_at": NOW}}
    with led.db:
        led.db.execute("INSERT INTO message_metadata(message_id,source,content,checked_at,last_error) "
                       "VALUES(100,'capture',?,?,NULL)", (json.dumps(observed), NOW))
    actors = [{"actor_id": 7, "reaction_type": "viewed", "name": "合成人員"}]
    led.save_reaction_actors(100, actors, True, now=NOW)
    assert notify_card_maintenance.sweep(led, LINEWORKS, now=NOW + 1)["updated"] == 0
    from notify_testkit import _extract
    if changed_field == "actor":
        led.save_reaction_actors(100, [{**actors[0], "name": "合成更新名"}], True, now=NOW + 2)
        assert notify_card_maintenance.sweep(led, LINEWORKS, now=NOW + 3)["updated"] == 0
        return
    if changed_field == "reply":
        _extract(led, 101, {"summary": "合成返信の新しい要約"}, kind="extract_llm")
    elif changed_field == "actors_failed":
        # who-pressed fails alone while the counts read fine
        with led.db:
            led.db.execute("UPDATE message_reaction_actor_fetch SET last_error='network_error' "
                           "WHERE message_id=100")
    else:
        with led.db:
            led.db.execute("UPDATE message_metadata SET last_error='network_error' WHERE message_id=100")
    assert notify_card_maintenance.sweep(led, LINEWORKS, now=NOW + 3)["updated"] == 1
    if changed_field == "actors_failed":
        failed = notify_render.card_content(led.db, _card(led), cfg=LINEWORKS)["actor_fp"]
        with led.db:
            led.db.execute("UPDATE message_reaction_actor_fetch SET last_error=NULL WHERE message_id=100")
        # recovering is a change too, so the failure row does not linger
        assert notify_render.card_content(led.db, _card(led), cfg=LINEWORKS)["actor_fp"] != failed
        return
    spec = json.loads(_latest_render(led)["spec_json"])
    assert "スタンプ" not in json.dumps(spec["parts"]["footer"], ensure_ascii=False)
    root = next(p for p in spec["parts"]["manifest"] if p.get("name") == "m:100:header#1")
    text = spec["parts"]["thread_body_parts"][int(root["part_id"].split(":")[1]) - 1]
    assert ("スタンプ 👀2" if changed_field == "reply" else "再取得失敗") in text


@pytest.mark.parametrize("layout,state,head", [
    (5, "acked", "💬 患者A"),                 # an existing card keeps its face
    (6, None, "💬 患者A"), (6, "assigned", "👤 患者A"), (6, "acked", "✅ 患者A")])
def test_layout6_heading_icon_follows_the_card_state(led, monkeypatch, layout, state, head):
    _seed_thread(led)
    _dispatch(led, _intent(led))
    led.db.execute("UPDATE notification_cards SET layout=? WHERE card_id=1", (layout,))
    if state == "assigned":
        led.db.execute("INSERT INTO notification_triage(card_id,owner,state,revision,updated_at)"
                       " VALUES(1,'合成 担当','assigned',1,?)", (NOW,))
    if state == "acked":
        monkeypatch.setattr(notify_card_footer, "current_ackers", lambda *a: ["合成 確認"])
    content = notify_render.card_content(led.db, _card(led), cfg=CFG)
    assert content["containers"][0]["text"] == head
    assert content["card_state"] == state


def _summary_texts(led, layout, cfg=CFG):
    content = notify_render.card_content(led.db, dict(_card(led)) | {"layout": layout}, cfg=cfg)
    return [block.get("text") or "" for block in content["containers"]]


def test_tiered_summary_belongs_to_new_layouts_and_earlier_cards_keep_their_wording(led):
    """A card posted before layouts 8 and 9 never changes its summary wording, so
    the sweep neither edits it nor re-posts it on LINE WORKS for this change."""
    _seed_thread(led, mids=(100,))
    body = "体温は37.1℃、血圧は120/70でした。合成薬エーを開始。"
    with led.db:
        led.db.execute("UPDATE messages SET body_text=? WHERE message_id=100", (body,))
    from notify_testkit import _extract
    _extract(led, 100, {"summary": "合成の概要", "points": ["合成の要点"],
                        "vitals": {"bt": 37.1, "sbp": 120, "dbp": 70},
                        "meds": [{"name": "合成薬エー", "action": "start", "status": "current",
                                  "evidence": "合成薬エーを開始"}]}, kind="extract_llm")
    _dispatch(led, _intent(led, payload={"message_ids": [100]}))
    assert _card(led)["layout"] == notify_cards.FACE_LAYOUT
    tiered = ("合成の概要\n💊 薬: ＋ 合成薬エー[開始]\n🌡 測定: 体温 37.1℃ ・ 血圧 120/70mmHg")
    grouped = ("・バイタル・測定:\n　・体温 37.1℃\n　・収縮期血圧 120mmHg\n　・拡張期血圧 70mmHg\n"
               "・薬剤: 合成薬エー[開始]\n・合成の概要\n・要点: 合成の要点")
    for layout, summary in ((13, tiered), (12, tiered), (11, tiered), (10, tiered), (9, tiered), (8, tiered),
                            (7, grouped), (6, grouped)):
        texts = _summary_texts(led, layout)
        assert any(text.endswith(summary) for text in texts), (layout, texts)
    assert notify_render.content_fingerprint(notify_render.card_content(led.db, dict(_card(led)) | {"layout": 7})) \
        != notify_render.content_fingerprint(notify_render.card_content(led.db, _card(led)))


def test_new_layout_card_stores_each_posts_measurement_series_once(led, monkeypatch):
    """The series of earlier readings is read when the card is issued, stored with the post,
    and only compared afterwards: a sweep neither reads the patient again nor redraws the card."""
    import measurement_trend
    from notify_testkit import _extract

    _seed_thread(led, mids=(100, 101))
    with led.db:
        led.db.execute("UPDATE messages SET body_text='体温は37.1℃でした。'")
    for mid in (100, 101):
        _extract(led, mid, {"summary": "合成の概要", "vitals": {"bt": 37.1}}, kind="extract_llm")
    hashes = dict(led.db.execute("SELECT message_id,content_hash FROM messages"))
    series = {"kind": "lab", "key": "creatinine", "name": "合成検査", "unit": "mg/dL", "condition": "空腹時",
              "points": [{"day": "2026-09-10", "value": "1.0", "message_id": 100, "content_hash": hashes[100]},
                         {"day": "2026-09-24", "value": "1.4", "message_id": 101, "content_hash": hashes[101]}]}
    reads = []
    monkeypatch.setattr(measurement_trend, "read",
                        lambda db, project_id, **_: reads.append(project_id) or {101: [series]})
    _dispatch(led, _intent(led, payload={"message_ids": [100, 101]}))
    assert _card(led)["layout"] == notify_cards.FACE_LAYOUT and reads == [1]
    line = "推移 合成検査（空腹時）▁█ 9/10 1.0 → 9/24 1.4 mg/dL"
    assert [text for text in _summary_texts(led, 9) if "推移" in text] == [
        "合成の概要\n🌡 測定:\n　・体温 37.1℃\n　・" + line]
    assert not any("推移" in text for text in _summary_texts(led, 7))
    before = _latest_render(led)["delivery_id"]
    notify_card_maintenance.sweep(led, CFG, now=NOW + 1)
    assert reads == [1] and _latest_render(led)["delivery_id"] == before
    # an edited earlier post takes its value off the card; nothing is read again
    with led.db:
        led.db.execute("UPDATE messages SET content_hash=? WHERE message_id=100", ("e" * 64,))
    assert not any("推移" in text for text in _summary_texts(led, 9))
    assert reads == [1]

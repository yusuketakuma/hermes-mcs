"""🌅 daily digest (ROADMAP #13) — once per JST day, ids and counts only,
coverage always disclosed. Synthetic temp ledger only."""
from __future__ import annotations

import json
import sqlite3

import pytest

import notify_digest
import notify_homecare
import notify_flush
from inference_version import CURRENT_VERSION, VERSION_KEY
from notify_testkit import _at, _msg, _patient, _signal_row, led
from semantic_send_gate import StaleSend
import clinical_urgency

__all__ = ["led"]

ON = {"notify_target": "discord:1", "daily_digest": {"enabled": True,
                                                     "hour_jst": 8,
                                                     "skip_when_quiet": False}}


T = _at("2026-10-01", 8, 5)


def _seen(led, mid, at, pid=1, prof="看護師", body="秘密の本文", posted=None):
    _msg(led, mid, pid=pid, prof=prof, body=body,
         ts=int(posted if posted is not None else at))
    led.db.execute("UPDATE messages SET first_seen=? WHERE message_id=?",
                   (at, mid))
    led.db.commit()


def _digests(led):
    return led.db.execute("SELECT * FROM notify_outbox "
                          "WHERE kind='daily_digest' ORDER BY event_id"
                          ).fetchall()


def _text(led, ev=None):
    return json.loads((ev or _digests(led)[-1])["payload"])["text"]


@pytest.mark.parametrize("key,error_prefix", [
    ("project", "患者指定が不正（患者IDは数字）:"),
    ("患者", "患者指定が不正（患者IDは数字）:"),
    ("days", "絞込み不明:"),
    ("日数", "絞込み不明:"),
    ("facility", "絞込み不明:"),
    ("unit", "絞込み不明:"),
])
def test_scope_integer_decoder_failure_is_usage_error_before_io(
        monkeypatch, capsys, key, error_prefix):
    import mcs_util
    raw = "1" * 5000
    convert = int
    try:
        convert(raw)
    except ValueError:
        limited = True
    else:
        limited = False
    if not limited:
        def decoder(value, *args, **kwargs):
            if value == raw:
                raise ValueError("synthetic integer decoder limit")
            return convert(value, *args, **kwargs)
        monkeypatch.setattr(notify_digest, "int", decoder, raising=False)
    scope = key + ":" + raw
    error = notify_digest.parse_scope(scope)
    assert isinstance(error, str) and error.startswith(error_prefix)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("invalid scope opens DB"))
    monkeypatch.setattr(mcs_util, "load_config", lambda *a, **kw: pytest.fail("invalid scope reads config"))
    assert notify_digest.main(["--print", scope]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.strip() == error
    assert raw not in captured.err
    assert notify_digest.parse_scope("project:1,2 days:2") == {
        "mine": False, "stations": [], "projects": [1, 2], "days": 2, "homecare": []}


def test_once_per_day_after_the_hour(led):
    assert notify_digest.maybe_enqueue(led, ON, now=_at("2026-10-01", 7)) == 0
    assert notify_digest.maybe_enqueue(led, {**ON, "daily_digest": {}},
                                       now=T) == 0
    assert notify_digest.maybe_enqueue(
        led, {**ON, "notify_target": ""}, now=T) == 0
    assert notify_digest.maybe_enqueue(led, ON, now=T) == 1
    assert notify_digest.maybe_enqueue(led, ON, now=T + 600) == 0
    # a late tick the next day catches up; the window chains on
    nxt = _at("2026-10-02", 13)
    assert notify_digest.maybe_enqueue(led, ON, now=nxt) == 1
    first, second = (json.loads(e["payload"]) for e in _digests(led))
    assert (first["date"], second["date"]) == ("2026-10-01", "2026-10-02")
    assert first["since"] == T - 86400 and second["since"] == first["until"]


@pytest.mark.parametrize("scope,days", [
    ("days:3", 3), ("日数:1", 1), ("日数：３", 3), ("ＤＡＹＳ：３", 3),
])
def test_daily_explicit_days_controls_content_and_recorded_window(led, scope, days):
    _patient(led)
    _seen(led, 100, T - 2 * 86400)
    cfg = {**ON, "daily_digest": {**ON["daily_digest"], "scope": scope}}
    assert notify_digest.maybe_enqueue(led, cfg, now=T) == 1
    payload = json.loads(_digests(led)[0]["payload"])
    assert payload["since"] == T - days * 86400
    assert ("新着 1件" in payload["text"]) is (days == 3)
    assert all(e["route"] == "text" for e in _digests(led))


@pytest.mark.parametrize("days", ["days:3", "日数：３", "ｄａｙｓ:３", "ＤＡＹＳ：3"])
def test_daily_fullwidth_days_selects_window_without_normalizing_station(led, days):
    for pid, station in ((1, "Ａ棟：東"), (2, "A棟:東")):
        _patient(led, pid)
        led.db.execute("UPDATE patients SET station_name=? WHERE project_id=?", (station, pid))
    _seen(led, 100, T - 2 * 86400)
    _seen(led, 101, T - 4 * 86400)  # outside the requested three days
    _seen(led, 102, T - 2 * 86400, pid=2)  # a different, ASCII-named station
    cfg = {**ON, "daily_digest": {**ON["daily_digest"], "scope": f"施設：Ａ棟：東 {days}"}}
    text = notify_digest.parts_text(notify_digest.daily_parts(led.db, cfg, T - 86400, T), "plain")
    assert "対象: 施設 Ａ棟：東 1人・直近3日" in text
    assert "新着 1件" in text
    assert "・project 1 1件" in text
    assert "project 2" not in text


def test_body_is_built_outside_the_write_lock(led, monkeypatch):
    """daily_parts runs before BEGIN IMMEDIATE; a digest another writer
    queued meanwhile wins and no duplicate is written."""
    real = notify_digest.daily_parts

    def build(db, *a, **kw):
        assert not db.in_transaction
        led.outbox_add(notify_digest.KIND, None, {"text": "x",
                                                  "date": "2026-10-01"})
        return real(db, *a, **kw)
    monkeypatch.setattr(notify_digest, "daily_parts", build)
    assert notify_digest.maybe_enqueue(led, ON, now=T) == 0
    assert len(_digests(led)) == 1


def test_counts_ids_and_no_patient_content(led):
    _patient(led, 1, name="患者A")
    _patient(led, 2, name="患者B", archived=1)
    clinical = "本人が急変。至急連絡してください。秘密の本文"
    _seen(led, 100, T - 3600, body=clinical)
    _seen(led, 101, T - 60, prof="医師")
    _seen(led, 102, T - 60, prof="")
    _seen(led, 103, T - 2 * 86400)                   # before the window
    _seen(led, 104, T - 60, posted=T - 30 * 86400)   # history import
    _seen(led, 105, T - 60, pid=2)                   # archived room
    led.db.execute(
        "INSERT INTO artifacts(kind,project_id,message_id,content,model,"
        "meta,created_at) VALUES('extract_v1',1,100,?,'rules',?,?)",
        (json.dumps({"urgency": "high", "urgency_evidence": ["本人が急変"]}), json.dumps({VERSION_KEY: CURRENT_VERSION, "hash": f"{100:064x}"}),
         T))
    led.db.commit()
    cfg = {**ON, "notify_max_age_h": 48}
    notify_digest.maybe_enqueue(led, cfg, now=T)
    text = _text(led)
    # the archived room is listed last and marked, not counted as a patient
    assert "対象: 全患者 1人・" in text
    assert "新着 4件・緊急度高 1件・未完了タスク 0件\n" in text
    assert ("■ 新着（患者別 2人）\n・project 1 3件（看護師 1・医師 1・職種不明 1）\n"
            "・project 2（アーカイブ済み） 1件（看護師 1）\n") in text
    assert "スタンプ未取得 3投稿" in text
    assert "■ 緊急度高 1件\n・project 1 09-24 08:40 🚨" in text
    for secret in ("秘密の本文", "本人が急変", "患者A", "患者B", "職員"):
        assert secret not in text
    assert "記録が見つからないことは対応がなかったことを意味せず" not in text
    assert "欠落なしの保証ではありません" not in text


def test_patient_names_only_when_opted_in(led):
    """include_names adds the patient name next to each listed project;
    bodies and staff names never appear either way."""
    _patient(led, 1, name="患者A")
    _seen(led, 100, T - 3600, body="本人が急変。至急連絡してください。秘密の本文")
    led.db.execute(
        "INSERT INTO artifacts(kind,project_id,message_id,content,model,"
        "meta,created_at) VALUES('extract_v1',1,100,?,'rules',?,?)",
        (json.dumps({"urgency": "high", "urgency_evidence": ["本人が急変"]}), json.dumps({VERSION_KEY: CURRENT_VERSION, "hash": f"{100:064x}"}),
         T))
    led.db.commit()
    cfg = {**ON, "daily_digest": {**ON["daily_digest"], "include_names": True}}
    notify_digest.maybe_enqueue(led, cfg, now=T)
    text = _text(led)
    assert "■ 緊急度高 1件\n・患者A 09-24 08:40 🚨" in text
    for secret in ("秘密の本文", "本人が急変", "職員"):
        assert secret not in text



def test_ai_urgency_row_is_marked_at_least_as_strongly_as_rule(led, monkeypatch):
    import structured_view
    _patient(led, 1, name="患者A")
    _seen(led, 100, T - 3600)
    _seen(led, 101, T - 60)
    monkeypatch.setattr(clinical_urgency, 'message_urgency',
                        lambda db, m: {100: "llm", 101: "rule"}.get(m))
    monkeypatch.setattr(structured_view, "urgency_qc_suffix", lambda db, m: "")
    notify_digest.maybe_enqueue(led, ON, now=T)
    text = _text(led)
    assert "■ 緊急度高 2件" in text
    assert "・project 1 09-24 08:41 🚨" in text

def _summary_at(led, pid, at, comment="連携の秘密本文", empty=False):
    led.karte_summary_store(pid, pid * 10, None if empty else
                            {"comment": comment, "updated_at": "2026-10-01",
                             "user": {"profession": "医師", "name": "職員X"},
                             "is_editable": False})
    led.db.execute("UPDATE artifacts SET created_at=? WHERE artifact_id="
                   "(SELECT max(artifact_id) FROM artifacts WHERE "
                   "kind='karte_summary' AND project_id=?)", (at, pid))
    led.db.commit()


def test_karte_summary_count_and_ids_without_comment(led):
    """Registered summaries stored in the window that change an earlier
    stored one are counted with their project ids; a room's first
    fetch/backfill, empty stores and out-of-window ones are not; the
    comment and updater never appear."""
    _patient(led, 1, name="患者A")
    _patient(led, 2, name="患者B")
    _patient(led, 3, name="患者C")
    _patient(led, 4, name="患者D")
    _patient(led, 5, name="患者E")
    _summary_at(led, 1, T - 3600)                          # first fetch
    _summary_at(led, 1, T - 60, comment="二度目の秘密")      # the update
    _summary_at(led, 1, T - 30, comment="三度目の秘密")      # same room: counted once
    _summary_at(led, 2, T - 2 * 86400)
    _summary_at(led, 2, T - 60, empty=True)                # 空: not counted
    _summary_at(led, 5, T - 60)                            # backfill: not an update
    _summary_at(led, 3, T - 2 * 86400)                     # before window
    _summary_at(led, 4, T + 5)                             # after window
    notify_digest.maybe_enqueue(led, ON, now=T)
    text = _text(led)
    assert "■ 連携サマリー更新\n・1件: project 1" in text     # rooms, not artifacts
    assert "project 2" not in text and "project 3" not in text
    assert "project 4" not in text and "project 5" not in text
    for secret in ("連携の秘密本文", "二度目の秘密", "三度目の秘密", "職員X",
                   "患者A"):
        assert secret not in text


def test_karte_summary_names_when_opted_in(led):
    _patient(led, 1, name="患者A")
    _summary_at(led, 1, T - 2 * 86400)
    _summary_at(led, 1, T - 60, comment="更新後")
    cfg = {**ON, "daily_digest": {**ON["daily_digest"], "include_names": True}}
    notify_digest.maybe_enqueue(led, cfg, now=T)
    text = _text(led)
    assert "■ 連携サマリー更新\n・1件: 患者A" in text
    assert "連携の秘密本文" not in text and "職員X" not in text


def test_karte_summary_zero_line(led):
    notify_digest.maybe_enqueue(led, ON, now=T)
    assert "連携サマリー更新" not in _text(led)   # empty sections are hidden


def test_coverage_block_always_present(led):
    notify_digest.maybe_enqueue(led, ON, now=T)
    text = _text(led)
    assert "■ 取得状況" in text
    assert "未完了として記録されたルーム: なし" in text and "保証" not in text

    _patient(led, 1)
    _patient(led, 2, name="患者B")
    led.db.execute("UPDATE patients SET fetch_state='incomplete',"
                   "fetch_reason='network_error' WHERE project_id=1")
    led.db.execute("UPDATE patients SET fetch_state='incomplete' "
                   "WHERE project_id=2")
    led.db.execute("INSERT INTO fetch_jobs(kind,project_id,state) "
                   "VALUES('reply',1,'failed')")
    _msg(led, 100)
    led.db.execute("UPDATE messages SET body_state='snippet'")
    led.db.execute("INSERT INTO notify_outbox(kind,payload,state,next_try) "
                   "VALUES('new_messages','{}','failed',NULL)")
    led.db.commit()
    notify_digest.maybe_enqueue(led, ON, now=_at("2026-10-02", 9))
    text = _text(led)
    assert ("・取得未完了のルーム 2件: project 1（通信エラー）, "
            "project 2（unrecorded）") in text
    assert "・処理待ち・失敗: reply 1" in text
    assert "・本文未取得の投稿: 1件" in text
    assert "・送信保留の通知（全体）: 1件" in text


def test_signal_block_excludes_request_and_deadline_types(led):
    _patient(led, 1)
    _signal_row(led, "a", stype="adherence_concern")
    _signal_row(led, "b", stype="request_overdue")
    _signal_row(led, "c", stype="rx_period_expiry")
    _signal_row(led, "d", stype="request_aging")
    _signal_row(led, "e", stype="adherence_concern", state="dismissed")
    led.db.commit()
    notify_digest.maybe_enqueue(led, {**ON, "signals": {"notify": True}},
                                now=T)
    assert "■ 確認待ちのアラート\n・服薬状況 1" in _text(led)


def test_signal_block_needs_signals_notify(led):
    _patient(led, 1)
    _signal_row(led, "a", stype="adherence_concern")
    led.db.commit()
    notify_digest.maybe_enqueue(led, ON, now=T)
    assert "アラート" not in _text(led)


def _age_signal(led, key, first_seen):
    led.db.execute("UPDATE artifacts SET created_at=? WHERE "
                   "kind='signal_v1' AND json_extract(meta,'$.key')=?",
                   (first_seen, key))


def test_stale_alerts_resurface(led):
    """open のまま3日超で誰にも確認されていないアラートは日次
    ダイジェストで再掲する。"""
    _patient(led, 1)
    _signal_row(led, "old-open", stype="adherence_concern")
    _signal_row(led, "fresh-open", stype="comm_concentration")
    _age_signal(led, "old-open", T - 4 * 86400)
    _age_signal(led, "fresh-open", T - 86400)
    led.db.commit()
    notify_digest.maybe_enqueue(led, {**ON, "signals": {"notify": True}},
                                now=T)
    text = _text(led)
    assert "アラート 2件" in text
    assert ("・滞留アラート（3日超・未確認）1件: 服薬状況"
            in text)


def test_stale_alerts_skip_acked(led):
    """カードで確認済みのシグナルキーは滞留に数えない。"""
    _patient(led, 1)
    _signal_row(led, "old-open", stype="adherence_concern")
    _age_signal(led, "old-open", T - 4 * 86400)
    led.db.execute(
        "INSERT INTO notification_cards(card_key,kind,anchor_key,"
        "created_at,updated_at) VALUES('k1','signal','k1',?,?)",
        (T, T))
    led.db.execute(
        "INSERT INTO notification_view_manifests(card_id,render_rev,"
        "source_generation,presentation_generation,shown,created_at)"
        " VALUES(1,1,1,1,?,?)", (json.dumps(["old-open"]), T))
    led.db.execute(
        "INSERT INTO notification_acknowledgements(card_id,manifest_id,"
        "actor,command_id,created_at) VALUES(1,1,'nurse','c1',?)",
        (T,))
    led.db.commit()
    notify_digest.maybe_enqueue(led, {**ON, "signals": {"notify": True}},
                                now=T)
    assert "滞留アラート" not in _text(led)   # nothing stale: no line


def test_task_counts(led):
    _patient(led, 1)
    _msg(led, 1)
    for due, status in (("2026-09-30", "open"), ("2026-10-01", "in_progress"),
                        (None, "open"), ("2026-09-01", "done")):
        led.db.execute(
            "INSERT INTO requests(project_id,source_message_id,source_hash,"
            "title,due_date,status,revision,created_at,updated_at) "
            "VALUES(1,1,?,'t',?,?,1,0,0)", ("0" * 64, due, status))
    led.db.commit()
    notify_digest.maybe_enqueue(led, ON, now=T)
    assert "未完了タスク 3件（期限切れ 1・本日期限 1）" in _text(led)


def test_flush_relays_text_and_drops_when_turned_off(led, monkeypatch):
    notify_digest.maybe_enqueue(led, ON, now=T)
    ev = _digests(led)[0]
    monkeypatch.setattr(notify_flush, "_config", lambda: ON)
    text, files = notify_flush._format_event(led, ev)
    assert text.startswith("【🌅 MCS 日次サマリー") and files == []
    assert len(text) < 1900
    monkeypatch.setattr(notify_flush, "_config", lambda: {})
    with pytest.raises(StaleSend):
        notify_flush._format_event(led, ev)


def test_tick_hook_enqueues_even_without_notify(led, monkeypatch):
    from types import SimpleNamespace
    import run_check
    monkeypatch.setattr(notify_digest.time, "time", lambda: T)
    sent = []
    monkeypatch.setattr(notify_flush, "flush",
                        lambda *a, **k: sent.append(1))
    result = {"errors": []}
    run_check._deliver(led, SimpleNamespace(no_notify=True), ON, result,
                       None)
    assert result.get("daily_digest") == 1 and sent == []
    assert not [e for e in result["errors"] if "daily_digest" in e]
    assert len(_digests(led)) == 1


def test_text_route_never_sends_a_superseded_day(led, monkeypatch):
    monkeypatch.setattr(notify_flush, "_config", lambda: ON)
    old = led.outbox_add("daily_digest", None, {"text": "x", "date": "a"})
    led.outbox_add("daily_digest", None, {"text": "y", "date": "b"})
    ev = led.db.execute("SELECT * FROM notify_outbox WHERE event_id=?",
                        (old,)).fetchone()
    with pytest.raises(StaleSend, match="superseded"):
        notify_flush._format_event(led, ev)


# 本人スタンプ集計がbody_state NULLの旧行を未削除として数えることの回帰テスト。
def test_self_reaction_count_includes_null_body_state():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(
        "CREATE TABLE patients(project_id, is_archived);"
        "CREATE TABLE messages(message_id, project_id, body_state);"
        "CREATE TABLE message_metadata(message_id, source, content, checked_at, last_error);"
        "INSERT INTO patients VALUES(1,0);"
        "INSERT INTO messages VALUES(10,1,NULL),(11,1,'full'),(12,1,'deleted');")
    content = json.dumps({"reactions": {"value": [
        {"type": "like", "count": 1, "self_reacted": True}], "observed_at": 150}})
    for mid in (10, 11, 12):
        db.execute("INSERT INTO message_metadata VALUES(?,?,?,?,?)",
                   (mid, "capture", content, 150, None))
    posts, counts = notify_digest._self_reaction_count(db, 100, 200)
    assert posts == 2
    assert sum(counts.values()) == 2


def test_self_reaction_count_merges_unknown_types_with_the_same_label():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(
        "CREATE TABLE patients(project_id, is_archived);"
        "CREATE TABLE messages(message_id, project_id, body_state);"
        "CREATE TABLE message_metadata(message_id, source, content, checked_at, last_error);"
        "INSERT INTO patients VALUES(1,0);"
        "INSERT INTO messages VALUES(10,1,'full'),(11,1,'full');")
    for mid, reaction_type in ((10, "synthetic-a"), (11, "synthetic-b")):
        content = json.dumps({"reactions": {"value": [
            {"type": reaction_type, "count": 1, "self_reacted": True}], "observed_at": 150}})
        db.execute("INSERT INTO message_metadata VALUES(?,?,?,?,?)",
                   (mid, "capture", content, 150, None))
    posts, counts = notify_digest._self_reaction_count(db, 100, 200)
    assert posts == 2
    assert counts == {"❔未知": 2}


def test_self_reaction_count_deduplicates_unknown_types_on_one_post():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(
        "CREATE TABLE patients(project_id, is_archived);"
        "CREATE TABLE messages(message_id, project_id, body_state);"
        "CREATE TABLE message_metadata(message_id, source, content, checked_at, last_error);"
        "INSERT INTO patients VALUES(1,0);"
        "INSERT INTO messages VALUES(10,1,'full');")
    content = json.dumps({"reactions": {"value": [
        {"type": "synthetic-a", "count": 1, "self_reacted": True},
        {"type": "synthetic-b", "count": 1, "self_reacted": True}], "observed_at": 150}})
    db.execute("INSERT INTO message_metadata VALUES(?,?,?,?,?)",
               (10, "capture", content, 150, None))
    posts, counts = notify_digest._self_reaction_count(db, 100, 200)
    assert posts == 1
    assert counts == {"❔未知": 1}


# Digest keeps posts whose time is unknown (NULL posted_at_ts), matching
# the notification age filter. Synthetic temp ledger only.
def test_null_posted_at_counted_with_max_age(led):
    _patient(led, 1)
    _seen(led, 100, T - 3600)
    _seen(led, 101, T - 1800)
    led.db.execute("UPDATE messages SET posted_at_ts=NULL WHERE message_id=101")
    led.db.commit()
    notify_digest.maybe_enqueue(led, {**ON, "notify_max_age_h": 48}, now=T)
    assert "新着 2件" in _text(led)


def test_rx_period_block_lists_open_ends_by_date(led):
    def period(key, pid, end, stype="rx_period_expiry", state="open"):
        led.db.execute(
            "INSERT INTO artifacts(kind,project_id,content,model,meta,created_at) "
            "VALUES('signal_v1',?,?,'test',?,0)",
            (pid, json.dumps({"type": stype, "state": state, "project_id": pid, "note": "n",
                              "evidence": {"message_id": 1, "end": end}}),
             json.dumps({"key": key, "type": stype})))
    for pid in (1, 2, 3, 4):
        _patient(led, pid)
    period("a", 1, "2026-10-04")
    period("b", 2, "2026-09-29", stype="rx_period_lapsed")
    period("c", 3, "2026-10-03", state="resolved")
    period("d", 4, "2026-10-20")
    led.db.commit()
    notify_digest.maybe_enqueue(led, {**ON, "signals": {"notify": True}}, now=T)
    text = _text(led)
    # the heading and filter follow the detector's horizon (expiry_ahead_days, default 3)
    block = text.split("■ 処方期限の記録（3日以内・期限後）\n", 1)[1].split("\n■", 1)[0]
    assert block.splitlines()[:2] == ["・09/29 project 2（2日経過）", "・10/04 project 1（あと3日）"]
    assert "原記録確認" in block and "project 3" not in block and "project 4" not in block


@pytest.mark.parametrize("signals_notify", [False, True])
def test_rx_period_block_needs_signals_notify(led, signals_notify):
    _patient(led, 1)
    led.db.execute(
        "INSERT INTO artifacts(kind,project_id,content,model,meta,created_at) "
        "VALUES('signal_v1',1,?,'test',?,0)",
        (json.dumps({"type": "rx_period_expiry", "state": "open", "project_id": 1, "note": "n",
                     "evidence": {"message_id": 1, "end": "2026-10-04"}}),
         json.dumps({"key": "a", "type": "rx_period_expiry"})))
    led.db.commit()
    cfg = {**ON, "signals": {"notify": True}} if signals_notify else ON
    notify_digest.maybe_enqueue(led, cfg, now=T)
    assert ("処方期限の記録" in _text(led)) is signals_notify


def test_homecare_scope_uses_residency_without_confusing_unknown_rooms(tmp_path, led, monkeypatch):
    import homecare_catalog
    import homecare_records
    import homecare_store
    registry = homecare_catalog.registry(["pharmacy"])
    hc = homecare_store.connect(tmp_path / "homecare.db", registry.modules)
    me = homecare_records.create(hc, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                                 actor=None, registry=registry)
    resident = homecare_records.create(hc, "patient", {"name": "合成 入居", "phone": "000-0000-0000"}, actor=me["staff_id"], registry=registry)
    unlinked = homecare_records.create(hc, "patient", {"name": "合成 未紐付", "phone": "000-0000-0000"}, actor=me["staff_id"], registry=registry)
    now = 1000.0
    with hc:
        hc.execute("INSERT INTO facilities(facility_id,name,created_at,updated_at) VALUES(1,'合成施設',?,?)", (now, now))
        hc.execute("INSERT INTO patient_residencies(patient_id,facility_id,started_on) VALUES(?,1,'2020-01-01')",
                   (resident["patient_id"],))
        hc.execute("INSERT INTO patient_residencies(patient_id,facility_id,started_on) VALUES(?,1,'2020-01-01')",
                   (unlinked["patient_id"],))
        hc.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,actor_staff_id,at) VALUES(?,?,?,?,?)",
                   (resident["patient_id"], 103, "link", me["staff_id"], now))
    monkeypatch.setattr(notify_homecare, "open_readonly", lambda: (homecare_store.connect_readonly(tmp_path / "homecare.db"), "ok"))
    flt = notify_digest.parse_scope("facility:1")
    assert flt["homecare"] == ["facility:1"]
    meta = {}
    assert notify_digest.scope_projects(led.db, flt, allowed={102, 103}, scope_meta=meta) == {103}
    assert meta["unlinked_mcs"] == 1 and "unlinked" not in meta
    parts = notify_digest.build(led.db, {}, T - 100, T, flt, private=True, allowed={102, 103})
    text = notify_digest.parts_text(parts, "plain")
    assert "対象: 施設ID 1（範囲未確認 1件）" in text and "台帳未紐付け" not in text
    home = notify_digest.parse_scope("home")
    assert notify_digest.scope_projects(led.db, home, allowed={102, 103}, scope_meta={}) == set()
    hc.close()


def test_homecare_scope_read_failure_defers_the_daily_digest(led, monkeypatch):
    broken = sqlite3.connect(":memory:")
    monkeypatch.setattr(notify_homecare, "open_readonly", lambda: (broken, "ok"))
    cfg = {**ON, "daily_digest": {**ON["daily_digest"], "scope": "facility:1"}}
    assert notify_digest.maybe_enqueue(led, cfg, now=T) == 0
    assert _digests(led) == []


def test_missing_homecare_ledger_defers_the_daily_digest(led, monkeypatch):
    monkeypatch.setattr(notify_homecare, "open_readonly", lambda: (None, "missing"))
    cfg = {**ON, "daily_digest": {**ON["daily_digest"], "scope": "home"}}
    assert notify_digest.maybe_enqueue(led, cfg, now=T) == 0
    assert _digests(led) == []


def test_homecare_scope_query_failure_is_disclosed_in_the_on_demand_view(led, monkeypatch):
    broken = sqlite3.connect(":memory:")
    monkeypatch.setattr(notify_homecare, "open_readonly", lambda: (broken, "ok"))
    flt = notify_digest.parse_scope("facility:1")
    parts = notify_digest.build(led.db, {}, T - 100, T, flt, private=True, allowed={102, 103})
    assert "対象: 施設ID 1（在宅台帳不明） 0人" in notify_digest.parts_text(parts, "plain")


@pytest.mark.parametrize("opened", ["missing", "unreadable", "query_fails"])
def test_mine_scope_ledger_read_failure_is_not_an_empty_care_list(led, monkeypatch, opened):
    broken = sqlite3.connect(":memory:")
    monkeypatch.setattr(notify_digest, "_staff_lookup", lambda actor: ((7, "合成"), "ok"))
    monkeypatch.setattr(notify_homecare, "open_readonly",
                        lambda: (broken, "ok") if opened == "query_fails" else (None, opened))
    flt = notify_digest.parse_scope("mine")
    meta = {}
    assert notify_digest.scope_projects(led.db, flt, actor="slack:T:U", scope_meta=meta) == set()
    state = "unreadable" if opened == "query_fails" else opened
    assert meta["homecare_state"] == state
    label = {"missing": "（在宅台帳なし）", "unreadable": "（在宅台帳不明）"}[state]
    assert notify_digest._scope_label(flt, "合成", meta).endswith(label)


@pytest.mark.parametrize("opened", ["missing", "unreadable", "query_fails"])
def test_mine_scope_identity_lookup_failure_keeps_name_scope_and_flags_unreadable(led, monkeypatch, opened):
    broken = sqlite3.connect(":memory:")
    monkeypatch.setattr(notify_homecare, "open_readonly",
                        lambda: (broken, "ok") if opened == "query_fails" else (None, opened))
    led.db.execute(
        "INSERT INTO requests(project_id,source_message_id,source_hash,title,assignee,due_date,status,revision,created_at,updated_at) "
        "VALUES(101,1,?,'t','合成','2026-10-01','open',1,0,0)", ("2" * 64,))
    flt = notify_digest.parse_scope("mine")
    meta = {}
    kept = notify_digest.scope_projects(led.db, flt, name="合成", actor="slack:T:U", scope_meta=meta)
    assert kept == {101}
    assert "mine_authoritative" not in meta
    if opened == "missing":
        # no home-care ledger at all: the name scope is the only scope, nothing to flag
        assert "homecare_state" not in meta
    else:
        assert meta["homecare_state"] == "unreadable"
        assert notify_digest._scope_label(flt, "合成", meta).endswith("（在宅台帳不明）")


def test_mine_lookup_unreadable_is_kept_when_a_facility_scope_reads_the_ledger(led, monkeypatch):
    """A later home-care read that succeeds does not hide the failed staff lookup."""
    monkeypatch.setattr(notify_digest, "_staff_lookup", lambda actor: (None, "unreadable"))
    flt = {**notify_digest.parse_scope("mine"), "homecare": ("facility:1",)}
    hc = sqlite3.connect(":memory:")
    monkeypatch.setattr(notify_homecare, "open_readonly", lambda: (hc, "ok"))
    import homecare_scope
    monkeypatch.setattr(homecare_scope, "scope_projects",
                        lambda *a, **k: {"projects": [], "unlinked_mcs": 0})
    meta = {}
    notify_digest.scope_projects(led.db, flt, name="合成", actor="slack:T:U", scope_meta=meta)
    assert meta["homecare_state"] == "unreadable"


def test_mine_scope_includes_verified_chat_actor_care_team(led, tmp_path, monkeypatch):
    import homecare_catalog
    import homecare_identities
    import homecare_records
    import homecare_store
    registry = homecare_catalog.registry(["pharmacy"])
    hc = homecare_store.connect(tmp_path / "homecare.db", registry.modules)
    admin = homecare_records.create(hc, "staff", {"name": "合成 管理者", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=registry)
    person = homecare_records.create(hc, "patient", {"name": "合成 受持", "phone": "000-0000-0000"},
                                     actor=admin["staff_id"], registry=registry)
    now = 1000.0
    with hc:
        hc.execute("INSERT INTO care_team(patient_id,staff_id,role,started_at,started_by) VALUES(?,?,?,?,?)",
                   (person["patient_id"], admin["staff_id"], "core.clerk", now, admin["staff_id"]))
        hc.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,actor_staff_id,at) VALUES(?,?,?,?,?)",
                   (person["patient_id"], 2, "link", admin["staff_id"], now))
    homecare_identities.create(hc, admin["staff_id"], "slack_user", "T:U", actor=admin["staff_id"])
    hc.close()
    _patient(led, pid=2)
    _patient(led, pid=3)
    led.db.execute(
        "INSERT INTO requests(project_id,source_message_id,source_hash,title,assignee,due_date,status,revision,created_at,updated_at) "
        "VALUES(2,1,?,'t','別職員','2026-10-01','open',1,0,0)", ("0" * 64,))
    led.db.execute(
        "INSERT INTO requests(project_id,source_message_id,source_hash,title,assignee,due_date,status,revision,created_at,updated_at) "
        "VALUES(3,1,?,'t','合成 管理者','2026-10-01','open',1,0,0)", ("1" * 64,))
    led.db.commit()
    monkeypatch.setattr(notify_homecare, "open_readonly", lambda: (homecare_store.connect_readonly(tmp_path / "homecare.db"), "ok"))
    flt = notify_digest.parse_scope("mine")
    assert notify_digest.scope_projects(led.db, flt, name="別名", actor="slack:T:U") == {2}
    got = notify_digest.view(led.db, {}, "mine", name="", actor="slack:T:U", now=T)
    assert "error" not in got
    text = json.dumps(got["parts"], ensure_ascii=False)
    assert "未完了タスク 1件" in text and "未完了タスク 2件" not in text
    assert "※ 担当: 在宅台帳の受け持ち患者" in text


def test_snapshot_without_notify_levels_table_has_no_review_section(led):
    """A pre-v13 snapshot has no patient_notify_levels table: the summary still builds."""
    led.db.execute("DROP TABLE patient_notify_levels")
    flt = notify_digest.parse_scope("")
    parts = notify_digest.build(led.db, {}, T - 100, T, flt, private=True)
    assert "見直し" not in notify_digest.parts_text(parts, "plain")


def test_quiet_morning_is_recorded_as_suppressed_by_default(led):
    cfg = {"notify_target": "discord:1", "daily_digest": {"enabled": True, "hour_jst": 8}}
    assert notify_digest.maybe_enqueue(led, cfg, now=T) == 0
    rows = _digests(led)
    assert len(rows) == 1 and rows[0]["state"] == "suppressed" and rows[0]["next_try"] is None
    payload = json.loads(rows[0]["payload"])
    assert payload["date"] == "2026-10-01" and payload["until"] == T
    assert set(payload["metrics"]) == {"open_tasks", "late_tasks", "stale_alerts", "urgent", "ocr_unacked"}
    assert notify_digest.maybe_enqueue(led, cfg, now=T + 600) == 0 and len(_digests(led)) == 1


def test_quiet_morning_opt_out_still_sends(led):
    assert notify_digest.maybe_enqueue(led, ON, now=T) == 1
    assert _digests(led)[0]["state"] == "pending"


def test_digest_loop_candidates_respect_external_handling(led, monkeypatch):
    import request_loops
    _patient(led, 1)
    _seen(led, 1, T - 60)
    with led.db:
        loop_id = led.artifact_add_tx(
            "loop_candidate", "{}", project_id=1, message_id=1, meta={})
        led.artifact_add_tx("external_handling_v1", json.dumps({
            "type": "external_handling_v1", "target_kind": "loop",
            "loop_artifact_id": loop_id, "channel": "phone",
            "reason": "電話で確認した", "actor": "synthetic", "handled_at": T}),
            project_id=1, meta={"type": "external_handling_v1"})

    def eligible(_db, rows, **_kwargs):
        return [{"artifact_id": row["artifact_id"], "project_id": row["project_id"],
                 "message_id": row["message_id"]} for row in rows]

    monkeypatch.setattr(request_loops, "effective_loop_states", eligible)
    parts = notify_digest.build(
        led.db, {}, T - 100, T, notify_digest.parse_scope(""), private=True,
        snapshot_data={"today_visits": {}, "health": {"ocr": {}}, "delta": {}})
    assert "Loop候補" not in notify_digest.parts_text(parts, "plain")


def test_morning_snapshot_visits_respect_scope_and_archive(led, monkeypatch):
    import notify_morning_brief
    for pid, archived in ((1, 0), (2, 0), (3, 1)):
        _patient(led, pid, archived=archived)
    monkeypatch.setattr(notify_morning_brief, "_visit_rows", lambda day: ([
        {"project_id": pid, "visit_time": "09:00", "place_kind": "patient_room",
         "absence_kind": "hospital", "patient_id": pid + 10}
        for pid in (1, 2, 3)], "ok"))
    snap = notify_morning_brief.snapshot(led.db, {}, T - 100, T, ok=lambda pid: pid != 2)
    assert [row["project_id"] for row in snap["today_visits"]["items"]] == [1]


def test_visit_rows_include_facility_rounds_once(monkeypatch):
    import homecare_links
    import homecare_rounds
    import homecare_visits
    import notify_morning_brief
    monkeypatch.setattr(homecare_links, "current_rows", lambda hc: [
        {"patient_id": 11, "project_id": 1, "kind": "facility"}])
    visit = {"visit_id": 5, "patient_id": 11, "status": "planned", "start_time": "10:00",
             "kind": "care", "absence_kind": None}
    monkeypatch.setattr(homecare_rounds, "for_day", lambda hc, day: [
        {"status": "planned", "visits": [visit]}])
    monkeypatch.setattr(homecare_visits, "for_day", lambda hc, day: [visit])
    monkeypatch.setattr(notify_homecare, "read_with_state", lambda fn, default: (fn(object()), "ok"))
    rows, state = notify_morning_brief._visit_rows("2026-10-01")
    assert state == "ok" and [row["project_id"] for row in rows] == [1]
    assert rows[0]["place_kind"] == "facility" and rows[0]["visit_time"] == "10:00"


def test_morning_stamp_gaps_break_quiet_health(led):
    import notify_morning_brief
    _patient(led, 1)
    _seen(led, 100, T - 60)
    _seen(led, 101, T - 50)
    led.db.execute("INSERT INTO message_metadata(message_id,source,content,checked_at,last_error) "
                   "VALUES(101,'capture','not-json',?,NULL)", (T - 40,))
    led.db.commit()
    snap = notify_morning_brief.snapshot(
        led.db, {"periodic_summary": {"enabled": True}}, T - 100, T)
    assert snap["health"]["stamps"] == {"unfetched": 1, "invalid": 1}
    assert snap["quiet_morning"] is False


def test_private_digest_view_keeps_new_posts_when_compact(led):
    _patient(led, 1)
    _seen(led, 100, T - 60)
    snapshot = {"periodic_bridge": {"enabled": True, "counts": {"pharmacy": 1}, "total_listed": 1},
                "today_visits": {}, "health": {"ocr": {}}, "delta": {}}
    private = notify_digest.parts_text(notify_digest.build(
        led.db, ON, T - 100, T, notify_digest.parse_scope(""), private=True,
        snapshot_data=snapshot), "plain")
    public = notify_digest.parts_text(notify_digest.build(
        led.db, ON, T - 100, T, notify_digest.parse_scope(""), private=False,
        snapshot_data=snapshot), "plain")
    assert "新着（患者別" in private and "新着（患者別" not in public


def _staff_world(led, tmp_path, monkeypatch):
    """A synthetic ledger where one staff member holds project 2 only; returns the staff id."""
    import homecare_catalog
    import homecare_records
    import homecare_store
    registry = homecare_catalog.registry(["pharmacy"])
    hc = homecare_store.connect(tmp_path / "homecare.db", registry.modules)
    admin = homecare_records.create(hc, "staff", {"name": "合成 職員", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=registry)
    own = homecare_records.create(hc, "patient", {"name": "合成 受持", "phone": "000-0000-0000"},
                                  actor=admin["staff_id"], registry=registry)
    other = homecare_records.create(hc, "patient", {"name": "合成 他患者", "phone": "000-0000-0000"},
                                    actor=admin["staff_id"], registry=registry)
    with hc:
        hc.execute("INSERT INTO care_team(patient_id,staff_id,role,started_at,started_by) VALUES(?,?,?,?,?)",
                   (own["patient_id"], admin["staff_id"], "core.clerk", 1000.0, admin["staff_id"]))
        hc.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,actor_staff_id,at) VALUES(?,?,?,?,?)",
                   (own["patient_id"], 2, "link", admin["staff_id"], 1000.0))
        hc.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,actor_staff_id,at) VALUES(?,?,?,?,?)",
                   (other["patient_id"], 3, "link", admin["staff_id"], 1000.0))
    hc.close()
    monkeypatch.setattr(notify_homecare, "open_readonly", lambda: (homecare_store.connect_readonly(tmp_path / "homecare.db"), "ok"))
    _patient(led, pid=2)
    _patient(led, pid=3)
    _seen(led, 100, T - 7200, pid=2)
    _seen(led, 101, T - 1800, pid=2)
    _seen(led, 102, T - 1800, pid=3)
    return admin["staff_id"]


def test_staff_scope_uses_care_team_and_latest_confirmation_as_shift_baseline(led, tmp_path, monkeypatch):
    staff_id = _staff_world(led, tmp_path, monkeypatch)
    led.db.execute(
        """INSERT INTO round_confirmations(message_id,project_id,actor,state,command_id,at)
           VALUES(100,2,?,?,?,?)""",
        (f"homecare:{staff_id}", "confirmed", "shift-test", T - 3600))
    led.db.commit()
    flt = notify_digest.parse_scope(f"staff:{staff_id}")
    assert flt["staff"] == staff_id
    assert notify_digest.scope_projects(led.db, flt) == {2}
    got = notify_digest.view(led.db, {}, f"staff:{staff_id}", now=T)
    assert "error" not in got
    text = notify_digest.parts_text(got["parts"], "plain")
    assert "職員ID" in text and "新着 1件" in text
    assert "合成 他患者" not in text
    # the window starts at the staff member's last confirmation (T - 3600)
    assert "10-01 07:05〜10-01 08:05" in text
    assert "前回の確認時刻を読み取れなかった" not in text


def test_staff_shift_baseline_is_bounded_to_max_days(led, tmp_path, monkeypatch):
    staff_id = _staff_world(led, tmp_path, monkeypatch)
    led.db.execute(
        """INSERT INTO round_confirmations(message_id,project_id,actor,state,command_id,at)
           VALUES(100,2,?,?,?,?)""",
        (f"homecare:{staff_id}", "confirmed", "shift-old", T - 30 * 86400))
    led.db.commit()
    text = notify_digest.parts_text(
        notify_digest.view(led.db, {}, f"staff:{staff_id}", now=T)["parts"], "plain")
    assert f"直近{notify_digest.MAX_DAYS}日" in text


def test_unreadable_shift_baseline_falls_back_to_one_day_and_says_so(led, tmp_path, monkeypatch):
    staff_id = _staff_world(led, tmp_path, monkeypatch)
    led.db.execute(
        """INSERT INTO round_confirmations(message_id,project_id,actor,state,command_id,at)
           VALUES(100,2,?,?,?,?)""",
        (f"homecare:{staff_id}", "confirmed", "shift-test", T - 3600))
    led.db.execute("DROP TABLE daily_closings")
    led.db.commit()
    text = notify_digest.parts_text(
        notify_digest.view(led.db, {}, f"staff:{staff_id}", now=T)["parts"], "plain")
    assert "09-30 08:05〜10-01 08:05" in text
    assert "前回の確認時刻を読み取れなかったため、直近24時間を表示" in text


def _hc_ledger(tmp_path, *, planned=False):
    """A synthetic home-care ledger with one patient, optionally with a far-future planned visit."""
    import homecare_catalog
    import homecare_records
    import homecare_store
    import homecare_visits
    registry = homecare_catalog.registry(["pharmacy"])
    path = tmp_path / "homecare.db"
    hc = homecare_store.connect(path, registry.modules)
    actor = homecare_records.create(hc, "staff", {"name": "合成 職員"}, actor=None, registry=registry)["staff_id"]
    patient = homecare_records.create(hc, "patient", {"name": "合成 花子", "phone": "000"},
                                      actor=actor, registry=registry)["patient_id"]
    if planned:
        homecare_visits.create(hc, registry, {"patient_id": patient, "kind": "pharmacy.home_visit",
                                              "visit_date": "2099-01-01", "start_time": "10:00"}, actor=actor)
    hc.close()
    return path


def _notice_text(led, parts):
    return notify_digest.parts_text(parts, "plain")


def test_homecare_notice_counts_appear_in_the_daily_digest(led, tmp_path, monkeypatch):
    import homecare_store
    path = _hc_ledger(tmp_path)
    monkeypatch.setattr(notify_homecare, "open_readonly",
                        lambda: (homecare_store.connect_readonly(path), "ok"))
    cfg = {**ON, "daily_digest": {**ON["daily_digest"], "homecare_notices": True}}
    text = _notice_text(led, notify_digest.daily_parts(led.db, cfg, T - 86400, T))
    assert "台帳のお知らせ" in text
    assert "次の訪問が決まっていない 1件" in text
    assert "合成 花子" not in text  # counts only: never a patient name


def test_homecare_notice_section_stays_off_by_default(led, tmp_path, monkeypatch):
    import homecare_store
    path = _hc_ledger(tmp_path)
    monkeypatch.setattr(notify_homecare, "open_readonly",
                        lambda: (homecare_store.connect_readonly(path), "ok"))
    text = _notice_text(led, notify_digest.daily_parts(led.db, ON, T - 86400, T))
    assert "台帳のお知らせ" not in text


def test_zero_notices_and_a_missing_ledger_show_no_section(led, tmp_path, monkeypatch):
    import homecare_store
    path = _hc_ledger(tmp_path, planned=True)
    monkeypatch.setattr(notify_homecare, "open_readonly",
                        lambda: (homecare_store.connect_readonly(path), "ok"))
    cfg = {**ON, "daily_digest": {**ON["daily_digest"], "homecare_notices": True}}
    text = _notice_text(led, notify_digest.daily_parts(led.db, cfg, T - 86400, T))
    assert "台帳のお知らせ" not in text
    monkeypatch.setattr(notify_homecare, "open_readonly", lambda: (None, "missing"))
    text = _notice_text(led, notify_digest.daily_parts(led.db, cfg, T - 86400, T))
    assert "台帳のお知らせ" not in text


def test_unreadable_ledger_is_disclosed_not_zero(led, monkeypatch):
    broken = sqlite3.connect(":memory:")
    monkeypatch.setattr(notify_homecare, "open_readonly", lambda: (broken, "ok"))
    cfg = {**ON, "daily_digest": {**ON["daily_digest"], "homecare_notices": True}}
    text = _notice_text(led, notify_digest.daily_parts(led.db, cfg, T - 86400, T))
    assert "台帳のお知らせ: 取得できませんでした" in text


@pytest.mark.parametrize("scope", ["project:101", "staff:1"])
def test_narrowed_scope_hides_the_notice_section(led, tmp_path, monkeypatch, scope):
    import homecare_store
    path = _hc_ledger(tmp_path)
    monkeypatch.setattr(notify_homecare, "open_readonly",
                        lambda: (homecare_store.connect_readonly(path), "ok"))
    cfg = {**ON, "daily_digest": {**ON["daily_digest"], "homecare_notices": True, "scope": scope}}
    text = _notice_text(led, notify_digest.daily_parts(led.db, cfg, T - 86400, T))
    assert "台帳のお知らせ" not in text

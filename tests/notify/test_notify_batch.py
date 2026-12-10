"""Patient-level batching coalesces routine posts without delaying urgent ones."""
import json

import pytest

import mcs_config
import notify_batch
import notify_homecare
from notify_testkit import CFG, NOW, _click, _deliver, _dispatch, _intent, _seed_thread, _llm_extract, _spec, led

__all__ = ["led"]



def level(led, value="digest_only", pid=1):
    led.db.execute(
        "INSERT INTO patient_notify_levels(project_id,level,actor,reason,changed_at) "
        "VALUES(?,?,?,?,?)", (pid, value, "actor", "合成", NOW))
    led.db.commit()


def routine(led, *mids):
    for mid in mids:
        _llm_extract(led, mid, {"urgency": "routine", "requests": []})


def outbox(led, event_id):
    return led.db.execute("SELECT * FROM notify_outbox WHERE event_id=?", (event_id,)).fetchone()


def batch_events(led, pid=1):
    rows = led.db.execute(
        "SELECT * FROM notify_outbox WHERE kind='new_messages' AND project_id=? ORDER BY event_id",
        (pid,)).fetchall()
    return [row for row in rows
            if isinstance(json.loads(row["payload"]), dict)
            and json.loads(row["payload"]).get("_patient_batch") is True]


def raw_batch_event(led, pid, mids=(), *, group=None, groups=None, payload_text=None):
    if payload_text is None:
        payload = {"message_ids": list(mids), "_patient_batch": True,
                   "batch_window_end": NOW + 7200}
        if group is not None:
            payload["group"] = group
        if groups is not None:
            payload["groups"] = groups
        payload_text = json.dumps(payload, ensure_ascii=False)
    event_id = led.db.execute(
        "INSERT INTO notify_outbox(kind,project_id,payload,state,next_try,route,created_at,updated_at) "
        "VALUES('new_messages',?,?,'pending',?,'interactive',?,?)",
        (pid, payload_text, NOW + 7200, NOW, NOW)).lastrowid
    led.db.commit()
    return event_id


def unrelated_batches(led, count=100, start_pid=1000):
    for n in range(count):
        pid = start_pid + n
        raw_batch_event(led, pid, [5000 + n], group=["patient", pid],
                        groups={str(pid): [5000 + n]})


def test_validation_rejects_bad_batch_settings():
    errors = mcs_config.validate_notify({"batch": {"enabled": "yes"}})
    assert any("batch.enabled" in error for error in errors)
    errors = mcs_config.validate_notify({"batch": {"window_minutes": 3}})
    assert any("batch.window_minutes" in error for error in errors)
    errors = mcs_config.validate_notify({"batch": {"unknown": True}})
    assert any("使えない項目" in error for error in errors)
    assert not mcs_config.validate_notify({"batch": {"enabled": True, "window_minutes": 120}})


def test_routine_posts_are_delayed_into_one_scheduled_patient_batch(led):
    _seed_thread(led)
    routine(led, 100, 101)
    level(led)
    ev = _intent(led)
    outcome = _dispatch(led, ev, cfg=batch_cfg(), now=NOW)
    assert outcome == {"batched": True}
    original = outbox(led, ev["event_id"])
    assert original["state"] == "accepted"
    assert json.loads(original["progress"])["batched"] is True
    assert led.db.execute("SELECT count(*) FROM notification_cards").fetchone()[0] == 0
    batches = batch_events(led)
    assert len(batches) == 1
    payload = json.loads(batches[0]["payload"])
    assert payload["message_ids"] == [100, 101]
    assert batches[0]["next_try"] == payload["batch_window_end"]


def test_a_second_routine_event_merges_without_resetting_the_window(led):
    _seed_thread(led)
    routine(led, 100, 101)
    level(led)
    first = _intent(led)
    _dispatch(led, first, cfg=batch_cfg(), now=NOW)
    batch = batch_events(led)[0]
    second = _intent(led, payload={"message_ids": [101]})
    assert _dispatch(led, second, cfg=batch_cfg(), now=NOW + 10) == {"batched": True}
    batches = batch_events(led)
    assert len(batches) == 1
    assert json.loads(batches[0]["payload"])["message_ids"] == [100, 101]
    assert batches[0]["next_try"] == batch["next_try"]


def test_the_scheduled_batch_renders_as_one_normal_thread_card(led):
    _seed_thread(led)
    routine(led, 100, 101)
    level(led)
    _dispatch(led, _intent(led), cfg=batch_cfg(), now=NOW)
    batch = batch_events(led)[0]
    outcome = _dispatch(led, batch, cfg=batch_cfg(), now=json.loads(batch["payload"])["batch_window_end"])
    assert outcome["dispatched"] is True
    assert led.db.execute("SELECT count(*) FROM notification_cards").fetchone()[0] == 1
    coverage = led.db.execute("SELECT coverage FROM notification_intent_cards").fetchone()[0]
    assert sorted(json.loads(coverage)) == [100, 101]


def test_urgent_posts_stay_immediate_and_routine_posts_split_into_the_batch(led):
    _seed_thread(led)
    _llm_extract(led, 100, {"urgency": "high", "urgency_evidence": ["至急"]})
    routine(led, 101)
    level(led)
    outcome = _dispatch(led, _intent(led), cfg=batch_cfg(), now=NOW)
    assert outcome["dispatched"] is True
    coverage = led.db.execute("SELECT coverage FROM notification_intent_cards").fetchone()[0]
    assert sorted(json.loads(coverage)) == [100]
    batches = batch_events(led)
    assert len(batches) == 1
    assert json.loads(batches[0]["payload"])["message_ids"] == [101]


def test_default_off_and_all_level_do_not_batch(led):
    _seed_thread(led)
    routine(led, 100, 101)
    level(led)
    outcome = _dispatch(led, _intent(led), cfg=CFG, now=NOW)
    assert outcome["dispatched"] is True and not batch_events(led)
    level(led, "all")
    outcome = _dispatch(led, _intent(led), cfg=batch_cfg(), now=NOW)
    assert outcome["dispatched"] is True and not batch_events(led)


def test_night_window_end_moves_to_the_morning(monkeypatch):
    end = notify_batch._night_adjusted(NOW + 7200, 22, 7)
    from datetime import datetime
    from mcs_queries import JST
    assert datetime.fromtimestamp(end, JST).hour == 7


def test_a_message_reclassified_urgent_leaves_the_batch_before_the_window(led):
    _seed_thread(led)
    routine(led, 100, 101)
    level(led)
    _dispatch(led, _intent(led), cfg=batch_cfg(), now=NOW)
    batch = batch_events(led)[0]
    _llm_extract(led, 101, {"urgency": "high", "urgency_evidence": ["至急"]})
    assert notify_batch.release_immediate(led, batch_cfg(), NOW + 30) == 1
    payload = json.loads(outbox(led, batch["event_id"])["payload"])
    assert payload["message_ids"] == [100]
    rows = led.db.execute(
        "SELECT * FROM notify_outbox WHERE kind='new_messages' AND project_id=1 "
        "AND event_id>? ORDER BY event_id DESC", (batch["event_id"],)).fetchall()
    replacement = next(row for row in rows
                       if json.loads(row["payload"]).get("message_ids") == [101])
    assert replacement["state"] == "pending" and replacement["next_try"] == NOW + 30


def test_returning_to_all_releases_everything_and_closes_the_batch(led):
    _seed_thread(led)
    routine(led, 100, 101)
    level(led)
    _dispatch(led, _intent(led), cfg=batch_cfg(), now=NOW)
    batch = batch_events(led)[0]
    level(led, "all")
    assert notify_batch.release_immediate(led, batch_cfg(), NOW + 30) == 2
    closed = outbox(led, batch["event_id"])
    assert closed["state"] == "accepted" and closed["next_try"] is None
    assert closed["accepted_ref"].startswith("patient_batch_release:")


def test_one_batch_card_spans_separate_threads_of_the_same_patient(led):
    from notify_testkit import _msg
    _seed_thread(led)
    _msg(led, 200, pid=1, body="別スレッド")
    routine(led, 100, 200)
    level(led)
    ev = _intent(led, payload={"message_ids": [100, 200], "_patient_batch": True})
    outcome = _dispatch(led, ev, cfg=batch_cfg(), now=NOW)
    assert outcome["dispatched"] is True and outcome["cards"] == 1
    card = led.db.execute("SELECT * FROM notification_cards").fetchone()
    assert sorted(json.loads(card["anchor_key"])["batch_message_ids"]) == [100, 200]
    coverage = led.db.execute("SELECT coverage FROM notification_intent_cards").fetchone()[0]
    assert sorted(json.loads(coverage)) == [100, 200]
    import notify_render
    assert notify_render.card_content(led.db, card, cfg=batch_cfg())["shown"] == [100, 200]


def test_a_pending_batch_reply_does_not_leak_into_the_existing_thread_card(led):
    import notify_render
    _seed_thread(led)
    routine(led, 100, 101)
    first = _intent(led, payload={"message_ids": [100]})
    assert _dispatch(led, first, cfg=batch_cfg(), now=NOW)["dispatched"] is True
    level(led)
    second = _intent(led, payload={"message_ids": [101]})
    assert _dispatch(led, second, cfg=batch_cfg(), now=NOW + 1) == {"batched": True}
    card = led.db.execute("SELECT * FROM notification_cards ORDER BY card_id LIMIT 1").fetchone()
    content = notify_render.card_content(led.db, card, cfg=batch_cfg())
    assert content["shown"] == [100]
    batches = batch_events(led)
    assert json.loads(batches[0]["payload"])["message_ids"] == [101]


def test_arrival_flushes_release_immediate_posts_before_due_batches(led, monkeypatch):
    import notify_flush
    import notify_batch
    calls = []
    monkeypatch.setattr(notify_flush, "_config", batch_cfg)
    def release(ledger, cfg, now, telemetry=None):
        calls.append(now)
        telemetry.update({"scan_pages": 2})
        return 0

    monkeypatch.setattr(notify_batch, "release_immediate", release)
    monkeypatch.setattr(notify_flush.mcs_util, "hermes_exe", lambda *_: "/nonexistent/synthetic-hermes")
    result = notify_flush.flush(led, arrivals_after=0)
    assert calls and result["sent"] == 0
    assert result["batch_scan_pages"] == 2


def test_batch_body_plan_and_tasks_span_the_batch_not_one_thread(led):
    import notify_parts
    import notify_actions
    from notify_testkit import _msg
    _seed_thread(led)
    _msg(led, 200, pid=1, body="別スレッドの投稿")
    routine(led, 100, 200)
    level(led)
    led.db.execute("INSERT INTO requests(project_id,source_message_id,source_hash,title,status,revision,created_at,updated_at) "
                   "VALUES(1,200,'h','別スレッドの依頼','open',1,?,?)", (NOW, NOW))
    ev = _intent(led, payload={"message_ids": [100, 200], "_patient_batch": True})
    assert _dispatch(led, ev, cfg=batch_cfg(), now=NOW)["dispatched"] is True
    card = led.db.execute("SELECT * FROM notification_cards").fetchone()
    plan = notify_parts._thread_plan_ids(led.db, card, [100], waiting=frozenset())
    assert plan == [100, 200]
    items, _tokens, _more = notify_actions._thread_tasks(led.db, card,
        {"need_source_gen": 0, "need_manifest_id": 0, "need_ui_rev": 0}, NOW)
    assert [item["title"] for item in items] == ["別スレッドの依頼"]



def batch_cfg(grouping="patient"):
    return {"notify": {**CFG["notify"],
            "batch": {"enabled": True, "window_minutes": 120, "grouping": grouping}},
            "signals": dict(CFG["signals"])}


def facility_homecare(tmp_path, monkeypatch, *, unit=True):
    import homecare_catalog
    import homecare_store
    registry = homecare_catalog.registry(["pharmacy"])
    hc = homecare_store.connect(tmp_path / "homecare.db", registry.modules)
    with hc:
        hc.execute("INSERT INTO staff(name,created_at,updated_at) VALUES('s','2024-01-01','2024-01-01')")
        hc.execute("INSERT INTO patients(name,created_at,updated_at) VALUES('p','2024-01-01','2024-01-01')")
        hc.execute("INSERT INTO facilities(name,created_at,updated_at) VALUES('施設A','2024-01-01','2024-01-01')")
        if unit:
            hc.execute("INSERT INTO facility_units(facility_id,name,created_at,updated_at) VALUES(1,'ユニット1','2024-01-01','2024-01-01')")
        hc.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,actor_staff_id,at) VALUES(1,1,'link',1,'2024-01-01')")
        hc.execute("INSERT INTO patients(name,created_at,updated_at) VALUES('p2','2024-01-01','2024-01-01')")
        hc.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,actor_staff_id,at) VALUES(2,2,'link',1,'2024-01-01')")
        hc.execute("INSERT INTO patient_residencies(patient_id,facility_id,unit_id,started_on)"
                   " VALUES(2,1,?,'2024-01-01')", (1 if unit else None,))
        hc.execute("INSERT INTO patient_residencies(patient_id,facility_id,unit_id,started_on)"
                   " VALUES(1,1,?,?)", (1 if unit else None, '2024-01-01'))
    monkeypatch.setattr(notify_homecare, "open_readonly",
                        lambda: (homecare_store.connect_readonly(tmp_path / "homecare.db"), "ok"))
    return hc


def test_batch_grouping_validation():
    import mcs_config
    assert not mcs_config.validate_notify({"batch": {"grouping": "facility"}})
    assert mcs_config.validate_notify({"batch": {"grouping": "wing"}})


def test_residency_group_resolves_facility_and_unit(tmp_path, monkeypatch):
    import notify_batch
    hc = facility_homecare(tmp_path, monkeypatch)
    assert notify_batch.residency_group(batch_cfg("patient"), 1, today="2025-01-10") is None
    assert notify_batch.residency_group(batch_cfg("facility"), 1, today="2025-01-10") == ("facility", 1)
    assert notify_batch.residency_group(batch_cfg("unit"), 1, today="2025-01-10") == ("unit", 1)
    assert notify_batch.residency_group(batch_cfg("facility"), 99, today="2025-01-10") is None
    assert notify_batch.residency_group(batch_cfg("facility"), 1, today="2020-01-01") is None
    hc.close()


def test_unit_grouping_falls_back_to_facility_without_unit(tmp_path, monkeypatch):
    import notify_batch
    hc = facility_homecare(tmp_path, monkeypatch, unit=False)
    assert notify_batch.residency_group(batch_cfg("unit"), 1, today="2025-01-10") == ("facility", 1)
    hc.close()


def test_facility_grouping_merges_residents_into_one_batch_event(led, tmp_path, monkeypatch):
    hc = facility_homecare(tmp_path, monkeypatch)
    stg = notify_batch.settings(batch_cfg("facility"))
    with led.db:
        led.db.execute("BEGIN IMMEDIATE")
        first = notify_batch.merge_messages(led, led.db, 1, [100], NOW, stg, batch_cfg("facility"))
        second = notify_batch.merge_messages(led, led.db, 2, [200], NOW + 1, stg, batch_cfg("facility"))
    assert first == second
    payload = json.loads(led.db.execute("SELECT payload FROM notify_outbox WHERE event_id=?", (first,)).fetchone()[0])
    assert payload["group"] == ["facility", 1]
    assert payload["groups"] == {"1": [100], "2": [200]}
    assert sorted(payload["message_ids"]) == [100, 200]
    hc.close()


def test_patient_grouping_keeps_separate_batch_events(led, tmp_path, monkeypatch):
    hc = facility_homecare(tmp_path, monkeypatch)
    stg = notify_batch.settings(batch_cfg())
    with led.db:
        led.db.execute("BEGIN IMMEDIATE")
        first = notify_batch.merge_messages(led, led.db, 1, [100], NOW, stg, batch_cfg())
        second = notify_batch.merge_messages(led, led.db, 2, [200], NOW + 1, stg, batch_cfg())
    assert first != second
    hc.close()


def test_facility_batch_dispatches_one_card_across_projects(led, tmp_path, monkeypatch):
    from notify_testkit import _msg, _patient
    hc = facility_homecare(tmp_path, monkeypatch)
    _seed_thread(led)
    _patient(led, 2, name="患者B")
    _msg(led, 200, pid=2, body="別の入居者")
    _llm_extract(led, 100, {"urgency": "routine", "requests": []})
    _llm_extract(led, 200, {"urgency": "routine", "requests": []}, pid=2)
    ev = _intent(led, payload={"message_ids": [100, 200], "_patient_batch": True,
                               "group": ["facility", 1], "groups": {"1": [100], "2": [200]}})
    outcome = _dispatch(led, ev, cfg=batch_cfg("facility"), now=NOW)
    assert outcome["dispatched"] is True and outcome["cards"] == 1
    card = led.db.execute("SELECT * FROM notification_cards").fetchone()
    assert card["card_key"].startswith("v1|facility-batch|1|")
    coverage = sorted(json.loads(led.db.execute("SELECT coverage FROM notification_intent_cards").fetchone()[0]))
    assert coverage == [100, 200]
    import notify_render
    content = notify_render.card_content(led.db, dict(card), cfg=batch_cfg("facility"))
    assert content["shown"] == [100, 200], content["shown"]
    heading = next(c for c in content["containers"] if c["type"] == "heading")
    assert heading["text"] == "💬 施設A ユニット1 まとめ", heading["text"]
    lines = [c.get("text", "") for c in content["containers"] if c["type"] == "text"]
    assert any(t.startswith("患者A · ") for t in lines), lines
    assert any(t.startswith("患者B · ") for t in lines), lines
    hc.close()


def test_facility_batch_fingerprint_follows_every_resident_project(led, tmp_path, monkeypatch):
    """#801: a non-primary resident's edit or deletion bumps the batch card fingerprint."""
    import notify_render
    from notify_testkit import _msg, _patient
    hc = facility_homecare(tmp_path, monkeypatch)
    _seed_thread(led)
    _patient(led, 2, name="患者B")
    _msg(led, 200, pid=2, body="別の入居者")
    _llm_extract(led, 100, {"urgency": "routine", "requests": []})
    _llm_extract(led, 200, {"urgency": "routine", "requests": []}, pid=2)
    ev = _intent(led, payload={"message_ids": [100, 200], "_patient_batch": True,
                               "group": ["facility", 1], "groups": {"1": [100], "2": [200]}})
    assert _dispatch(led, ev, cfg=batch_cfg("facility"), now=NOW)["dispatched"] is True
    card = dict(led.db.execute("SELECT * FROM notification_cards").fetchone())
    before = notify_render.source_fingerprint(led.db, card)
    led.db.execute("UPDATE messages SET body_text=?,content_hash=? WHERE message_id=200",
                   ("別の入居者の訂正", "0" * 63 + "1"))
    led.db.commit()
    after_other = notify_render.source_fingerprint(led.db, card)
    assert after_other != before
    led.db.execute("UPDATE messages SET body_state='deleted' WHERE message_id=200")
    led.db.commit()
    after_delete = notify_render.source_fingerprint(led.db, card)
    assert after_delete != after_other
    led.db.execute("UPDATE messages SET body_text=?,content_hash=? WHERE message_id=100",
                   ("先頭の入居者の訂正", "0" * 63 + "2"))
    led.db.commit()
    assert notify_render.source_fingerprint(led.db, card) != after_delete
    hc.close()


def test_facility_batch_fingerprint_includes_every_resident_heading(led, tmp_path, monkeypatch):
    """A non-primary resident's name correction invalidates the planned batch body."""
    import notify_render
    from notify_testkit import _msg, _patient
    hc = facility_homecare(tmp_path, monkeypatch)
    _seed_thread(led)
    _patient(led, 2, name="患者B")
    _msg(led, 200, pid=2, body="別の入居者")
    _llm_extract(led, 100, {"urgency": "routine", "requests": []})
    _llm_extract(led, 200, {"urgency": "routine", "requests": []}, pid=2)
    ev = _intent(led, payload={"message_ids": [100, 200], "_patient_batch": True,
                               "group": ["facility", 1], "groups": {"1": [100], "2": [200]}})
    assert _dispatch(led, ev, cfg=batch_cfg("facility"), now=NOW)["dispatched"] is True
    card = dict(led.db.execute("SELECT * FROM notification_cards").fetchone())
    before = notify_render.source_fingerprint(led.db, card)
    led.db.execute("UPDATE patients SET patient_name='患者B訂正' WHERE project_id=2")
    led.db.commit()
    assert notify_render.source_fingerprint(led.db, card) != before
    hc.close()


def test_facility_batch_body_text_includes_every_resident_post(led, tmp_path, monkeypatch):
    """#802: the body action serves the whole multi-project batch, not only the first resident."""
    import notify_render
    from notify_testkit import _msg, _patient
    hc = facility_homecare(tmp_path, monkeypatch)
    _seed_thread(led)
    led.db.execute("UPDATE messages SET body_text=? WHERE message_id=100", ("先頭の入居者",))
    led.db.commit()
    _patient(led, 2, name="患者B")
    _msg(led, 200, pid=2, body="別の入居者")
    _llm_extract(led, 100, {"urgency": "routine", "requests": []})
    _llm_extract(led, 200, {"urgency": "routine", "requests": []}, pid=2)
    ev = _intent(led, payload={"message_ids": [100, 200], "_patient_batch": True,
                               "group": ["facility", 1], "groups": {"1": [100], "2": [200]}})
    assert _dispatch(led, ev, cfg=batch_cfg("facility"), now=NOW)["dispatched"] is True
    card = dict(led.db.execute("SELECT * FROM notification_cards").fetchone())
    _title, text = notify_render.card_body_text(led.db, card, {"shown": json.dumps([100, 200])},
                                                cfg=batch_cfg("facility"))
    assert "先頭の入居者" in text and "別の入居者" in text
    assert "患者A" in text and "患者B" in text
    hc.close()


def test_facility_batch_body_scope_covers_every_resident(led, tmp_path, monkeypatch):
    """A clicker allowed only for the first resident receives no multi-resident body rows."""
    from adapters.common import text
    from notify_testkit import _msg, _patient
    hc = facility_homecare(tmp_path, monkeypatch)
    _seed_thread(led)
    led.db.execute("UPDATE messages SET body_text=? WHERE message_id=100", ("先頭の入居者",))
    led.db.commit()
    _patient(led, 2, name="患者B")
    _msg(led, 200, pid=2, body="別の入居者")
    _llm_extract(led, 100, {"urgency": "routine", "requests": []})
    _llm_extract(led, 200, {"urgency": "routine", "requests": []}, pid=2)
    ev = _intent(led, payload={"message_ids": [100, 200], "_patient_batch": True,
                               "group": ["facility", 1], "groups": {"1": [100], "2": [200]}})
    assert _dispatch(led, ev, cfg=batch_cfg("facility"), now=NOW)["dispatched"] is True
    _deliver(led)
    result = _click(led, _spec(led), "body")
    assert result["outcome"] == "applied" and result["projects"] == [1, 2]
    answer = text.view_answer(result, lambda pid: pid == 1)
    assert answer == [(text.SCOPE_CHANGED_TEXT, None)]
    hc.close()


def test_single_resident_and_legacy_batch_fingerprints_keep_their_deployed_shape(led):
    """Compatibility pins the pre-#801 project-scoped fingerprint for one-resident batches."""
    import notify_render
    from notify_testkit import _msg, _patient
    _seed_thread(led)
    _patient(led, 2, name="患者B")
    _msg(led, 300, pid=2, body="別プロジェクト")
    base = {"kind": "thread", "project_id": 1, "root_message_id": 100}
    legacy = {**base, "anchor_key": json.dumps({"batch_message_ids": [100, 101]})}
    single = {**base, "anchor_key": json.dumps({
        "batch_message_ids": [100, 101], "batch_groups": {"1": [100, 101]}})}
    legacy_fp = notify_render.source_fingerprint(led.db, legacy)
    single_fp = notify_render.source_fingerprint(led.db, single)
    assert single_fp == legacy_fp
    led.db.execute("UPDATE messages SET body_text=?,content_hash=? WHERE message_id=300",
                   ("別プロジェクトの訂正", "0" * 63 + "4"))
    led.db.commit()
    assert notify_render.source_fingerprint(led.db, legacy) == legacy_fp
    assert notify_render.source_fingerprint(led.db, single) == single_fp


def test_multi_resident_batch_scope_change_bumps_once_and_then_is_stable(led, tmp_path, monkeypatch):
    """A stale pre-#801 fingerprint causes one generation bump and render;
    the next sweep is clean, while a later non-primary edit is a real change."""
    import notify_card_maintenance
    import notify_render
    from notify_testkit import _deliver, _msg, _patient
    hc = facility_homecare(tmp_path, monkeypatch)
    _seed_thread(led)
    _patient(led, 2, name="患者B")
    _msg(led, 200, pid=2, body="別の入居者")
    _llm_extract(led, 100, {"urgency": "routine", "requests": []})
    _llm_extract(led, 200, {"urgency": "routine", "requests": []}, pid=2)
    ev = _intent(led, payload={"message_ids": [100, 200], "_patient_batch": True,
                               "group": ["facility", 1], "groups": {"1": [100], "2": [200]}})
    assert _dispatch(led, ev, cfg=batch_cfg("facility"), now=NOW)["dispatched"] is True
    _deliver(led)
    card = dict(led.db.execute("SELECT * FROM notification_cards").fetchone())
    current_fp = notify_render.source_fingerprint(led.db, card)
    stale_fp = "f" * 64
    assert current_fp != stale_fp
    first = dict(led.db.execute("SELECT * FROM notification_renders").fetchone())
    with led.db:
        led.db.execute("UPDATE notification_cards SET source_fp=? WHERE card_id=?",
                       (stale_fp, card["card_id"]))
    assert notify_card_maintenance.sweep(led, batch_cfg("facility"), now=NOW + 1)["updated"] == 1
    migrated = dict(led.db.execute("SELECT * FROM notification_cards").fetchone())
    assert migrated["source_fp"] == current_fp
    assert migrated["source_generation"] == card["source_generation"] + 1
    assert led.db.execute("SELECT COUNT(*) FROM notification_renders").fetchone()[0] == 2
    assert dict(led.db.execute(
        "SELECT * FROM notification_renders ORDER BY render_rev DESC LIMIT 1").fetchone()
        )["delivery_id"] != first["delivery_id"]
    assert notify_card_maintenance.sweep(led, batch_cfg("facility"), now=NOW + 2)["updated"] == 0
    assert led.db.execute("SELECT COUNT(*) FROM notification_renders").fetchone()[0] == 2

    led.db.execute("UPDATE messages SET body_text=?,content_hash=? WHERE message_id=200",
                   ("別の入居者の訂正", "0" * 63 + "3"))
    led.db.commit()
    assert notify_card_maintenance.sweep(led, batch_cfg("facility"), now=NOW + 3)["updated"] == 1
    updated = dict(led.db.execute("SELECT * FROM notification_cards").fetchone())
    assert updated["source_generation"] == card["source_generation"] + 2
    assert led.db.execute("SELECT COUNT(*) FROM notification_renders").fetchone()[0] == 3
    hc.close()


def test_replace_mode_assignee_batch_stays_patient_keyed(led, tmp_path, monkeypatch):
    import notify_assignment
    hc = facility_homecare(tmp_path, monkeypatch)
    cfg = batch_cfg("facility")
    cfg["notify"]["routes"] = [{"route_id": "assignee1", "transport": "discord", "profile": "mcs",
                                "application_id": "app1", "guild_id": "g1", "channel_id": "ch-a"}]
    cfg["notify"]["assignment"] = {"enabled": True, "shared": "replace", "routes": {"discord:U100": "assignee1"}}
    monkeypatch.setattr(notify_assignment, "assigned_route_id", lambda c, pid, **kw: "assignee1")
    stg = notify_batch.settings(cfg)
    with led.db:
        led.db.execute("BEGIN IMMEDIATE")
        event = notify_batch.merge_messages(led, led.db, 1, [100], NOW, stg, cfg)
    payload = json.loads(led.db.execute("SELECT payload FROM notify_outbox WHERE event_id=?", (event,)).fetchone()[0])
    assert payload["group"] == ["patient", 1]
    hc.close()


def test_keep_mode_assignee_keeps_a_patient_batch_that_reaches_the_assignee(led, tmp_path, monkeypatch):
    """A facility batch goes to the shared route only; with ``shared=keep`` the assignee
    must still receive their patient's batched posts, so the patient stays patient-keyed."""
    import notify_assignment
    import notify_cards
    hc = facility_homecare(tmp_path, monkeypatch)
    cfg = batch_cfg("facility")
    cfg["notify"]["routes"] = [{"route_id": "assignee1", "transport": "discord", "profile": "mcs",
                                "application_id": "app1", "guild_id": "g1", "channel_id": "ch-a"}]
    cfg["notify"]["assignment"] = {"enabled": True, "shared": "keep", "routes": {"discord:U100": "assignee1"}}
    monkeypatch.setattr(notify_assignment, "assigned_route_id",
                        lambda c, pid, **kw: "assignee1" if pid == 1 else None)
    import notify_scope
    monkeypatch.setattr(notify_assignment, "_assignee_routes",
                        lambda c, pid: [notify_scope.route_by_id(c, "assignee1")] if pid == 1 else [])
    stg = notify_batch.settings(cfg)
    with led.db:
        led.db.execute("BEGIN IMMEDIATE")
        event = notify_batch.merge_messages(led, led.db, 1, [100], NOW, stg, cfg)
        other = notify_batch.merge_messages(led, led.db, 2, [200], NOW, stg, cfg)
    row = led.db.execute("SELECT * FROM notify_outbox WHERE event_id=?", (event,)).fetchone()
    payload = json.loads(row["payload"])
    assert payload["group"] == ["patient", 1]
    assert json.loads(led.db.execute("SELECT payload FROM notify_outbox WHERE event_id=?",
                                     (other,)).fetchone()[0])["group"] == ["facility", 1]
    routes = [route["route_id"] for route in notify_cards._event_routes(led.db, cfg, row, payload)]
    assert routes == ["assignee1", "default"]
    hc.close()


def _office_default_pharmacist(hc):
    """Staff 1 becomes a reachable pharmacist; patients 1 and 2 have no care team (office default)."""
    with hc:
        hc.execute("INSERT INTO staff_qualifications(staff_id,code) VALUES(1,'pharmacy.pharmacist')")
        hc.execute("INSERT INTO staff_identities(staff_id,kind,external_id,verified_by,verified_at)"
                   " VALUES(1,'discord_user','U100',1,?)", (NOW,))


def _assignment_batch_cfg(shared):
    cfg = batch_cfg("facility")
    cfg["notify"]["routes"] = [{"route_id": "assignee1", "transport": "discord", "profile": "mcs",
                                "application_id": "app1", "guild_id": "g1", "channel_id": "ch-a"}]
    cfg["notify"]["assignment"] = {"enabled": True, "shared": shared, "routes": {"discord:U100": "assignee1"}}
    return cfg


def test_replace_mode_office_default_patient_stays_out_of_the_shared_facility_batch(led, tmp_path, monkeypatch):
    """With ``shared=replace`` an office-default patient's routine posts go to every pharmacist's
    route only; a facility batch would carry them to the shared route, so they stay patient-keyed."""
    import notify_cards
    _seed_thread(led)
    routine(led, 100)
    hc = facility_homecare(tmp_path, monkeypatch)
    _office_default_pharmacist(hc)
    cfg = _assignment_batch_cfg("replace")
    stg = notify_batch.settings(cfg)
    with led.db:
        led.db.execute("BEGIN IMMEDIATE")
        event = notify_batch.merge_messages(led, led.db, 1, [100], NOW, stg, cfg)
    row = led.db.execute("SELECT * FROM notify_outbox WHERE event_id=?", (event,)).fetchone()
    payload = json.loads(row["payload"])
    assert payload["group"] == ["patient", 1]
    routes = [route["route_id"] for route in notify_cards._event_routes(led.db, cfg, row, payload)]
    assert "default" not in routes and routes == ["assignee1"]
    hc.close()


def test_keep_mode_office_default_patients_stay_in_the_facility_batch(led, tmp_path, monkeypatch):
    import notify_cards
    hc = facility_homecare(tmp_path, monkeypatch)
    _office_default_pharmacist(hc)
    cfg = _assignment_batch_cfg("keep")
    stg = notify_batch.settings(cfg)
    with led.db:
        led.db.execute("BEGIN IMMEDIATE")
        first = notify_batch.merge_messages(led, led.db, 1, [100], NOW, stg, cfg)
        second = notify_batch.merge_messages(led, led.db, 2, [200], NOW, stg, cfg)
    assert first == second
    row = led.db.execute("SELECT * FROM notify_outbox WHERE event_id=?", (first,)).fetchone()
    payload = json.loads(row["payload"])
    assert payload["group"] == ["facility", 1]
    routes = [route["route_id"] for route in notify_cards._event_routes(led.db, cfg, row, payload)]
    assert routes[0] == "default"
    hc.close()


def _ledger_before_link_kinds(path):
    """A synthetic home-care ledger at core migration 0011 (the v1.3.x shape: residencies, no link kinds)."""
    import dataclasses
    import shutil
    import homecare_modules
    import homecare_store
    folder = path.parent / "migrations-0011"
    folder.mkdir(parents=True)
    for source in sorted(homecare_modules.CORE.migrations.glob("00*.sql"))[:11]:
        shutil.copy(source, folder / source.name)
    db = homecare_store.connect(path, [dataclasses.replace(homecare_modules.CORE, migrations=folder)])
    with db:
        db.execute("INSERT INTO staff(name,created_at,updated_at) VALUES('s','2024-01-01','2024-01-01')")
        db.execute("INSERT INTO patients(name,created_at,updated_at) VALUES('p','2024-01-01','2024-01-01')")
        db.execute("INSERT INTO facilities(name,created_at,updated_at) VALUES('施設A','2024-01-01','2024-01-01')")
        db.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,reason,actor_staff_id,at)"
                   " VALUES(1,1,'link','',1,'2024-01-01')")
        db.execute("INSERT INTO patient_residencies(patient_id,facility_id,started_on) VALUES(1,1,'2024-01-01')")
    db.close()


def test_an_unmigrated_homecare_ledger_falls_back_to_patient_batches(led, tmp_path, monkeypatch):
    """connect_readonly never migrates: a 1.3.x ledger must not fail the outbox claim transaction."""
    import mcs_util
    import notify_render
    from notify_testkit import _msg, _patient
    monkeypatch.setattr(mcs_util, "HOME", str(tmp_path / "site"))
    _ledger_before_link_kinds(tmp_path / "site" / "data" / "homecare.db")
    cfg = batch_cfg("facility")
    assert notify_batch.residency_group(cfg, 1, today="2025-01-10") is None
    stg = notify_batch.settings(cfg)
    with led.db:
        led.db.execute("BEGIN IMMEDIATE")
        event = notify_batch.merge_messages(led, led.db, 1, [100], NOW, stg, cfg)
    payload = json.loads(led.db.execute("SELECT payload FROM notify_outbox WHERE event_id=?", (event,)).fetchone()[0])
    assert payload["group"] == ["patient", 1]
    _seed_thread(led)
    _patient(led, 2, name="患者B")
    _msg(led, 200, pid=2, body="別の入居者")
    _llm_extract(led, 100, {"urgency": "routine", "requests": []})
    _llm_extract(led, 200, {"urgency": "routine", "requests": []}, pid=2)
    ev = _intent(led, payload={"message_ids": [100, 200], "_patient_batch": True,
                               "group": ["facility", 1], "groups": {"1": [100], "2": [200]}})
    assert _dispatch(led, ev, cfg=cfg, now=NOW)["dispatched"] is True
    card = dict(led.db.execute("SELECT * FROM notification_cards").fetchone())
    assert notify_render.batch_residency_names(led.db, card) == (None, None, 2)


def test_turning_batching_off_releases_pending_batches_at_once(led):
    _seed_thread(led)
    routine(led, 100, 101)
    level(led)
    _dispatch(led, _intent(led), cfg=batch_cfg(), now=NOW)
    batch = batch_events(led)[0]
    assert notify_batch.pending_message_ids(led.db, 1) == {100, 101}
    off = {"notify": {**CFG["notify"]}, "signals": dict(CFG["signals"])}
    assert notify_batch.release_immediate(led, off, NOW + 30) == 2
    closed = outbox(led, batch["event_id"])
    assert closed["state"] == "accepted" and closed["accepted_ref"].startswith("patient_batch_release:")
    assert notify_batch.pending_message_ids(led.db, 1) == set()
    released = led.db.execute(
        "SELECT * FROM notify_outbox WHERE kind='new_messages' AND event_id>? AND state='pending'",
        (batch["event_id"],)).fetchall()
    assert [json.loads(row["payload"])["message_ids"] for row in released] == [[100, 101]]
    assert released[0]["next_try"] == NOW + 30
    assert notify_batch.release_immediate(led, off, NOW + 60) == 0


def test_turning_batching_off_with_no_batches_returns_before_the_write_lock(monkeypatch):
    calls = []

    def no_batches(db, after, limit=100):
        calls.append((after, limit))
        return []

    class Db:
        def __enter__(self):
            raise AssertionError("write lock must not be taken")

        def __exit__(self, *exc):
            return False

    class Ledger:
        db = Db()

    monkeypatch.setattr(notify_batch, "_unsealed_batch_page", no_batches)
    off = {"notify": {**CFG["notify"]}, "signals": dict(CFG["signals"])}
    telemetry = {}
    assert notify_batch.release_immediate(Ledger(), off, NOW, telemetry=telemetry) == 0
    assert calls == [(0, 1)] and telemetry == {"scan_pages": 0}


def test_merge_finds_a_legacy_active_batch_beyond_the_first_hundred_rows(led):
    target = raw_batch_event(led, 1, [100])
    raw_batch_event(led, 1, payload_text='{"_patient_batch"')
    unrelated_batches(led)
    stg = notify_batch.settings(batch_cfg())
    with led.db:
        led.db.execute("BEGIN IMMEDIATE")
        merged = notify_batch.merge_messages(led, led.db, 1, [101], NOW + 1, stg)
    assert merged == target
    payload = json.loads(outbox(led, target)["payload"])
    assert payload["message_ids"] == [100, 101]


@pytest.mark.parametrize("bad_group", [["other", 1], ["patient", 0], ["patient", 1, 2]])
def test_an_invalid_group_key_still_falls_back_to_the_patient_batch(led, bad_group):
    target = raw_batch_event(led, 1, [100], group=bad_group, groups={"1": [100]})
    stg = notify_batch.settings(batch_cfg())
    with led.db:
        led.db.execute("BEGIN IMMEDIATE")
        merged = notify_batch.merge_messages(led, led.db, 1, [101], NOW + 1, stg)
    assert merged == target


def test_pending_message_ids_cover_project_groups_beyond_the_first_hundred_rows(led):
    raw_batch_event(led, 1, [100, 200], group=["facility", 1],
                    groups={"1": [100], "02": [200]})
    raw_batch_event(led, 1, payload_text='{"_patient_batch"')
    unrelated_batches(led)
    assert notify_batch.pending_message_ids(led.db, 1) == {100}
    assert notify_batch.pending_message_ids(led.db, 2) == {200}


def test_release_immediate_scans_every_batch_page(led):
    unrelated_batches(led)
    target = raw_batch_event(led, 1, [9999], group=["patient", 1],
                             groups={"1": [9999]})
    telemetry = {}
    off = {"notify": {**CFG["notify"]}, "signals": dict(CFG["signals"])}
    assert notify_batch.release_immediate(led, off, NOW + 30, telemetry=telemetry) == 101
    assert telemetry["scan_pages"] >= 2
    assert outbox(led, target)["state"] == "accepted"


# Discord cards covering a whole thread (no per-post reply cards), as in #862
WHOLE_THREAD = {**batch_cfg("facility"),
                "notify": {**batch_cfg("facility")["notify"], "reply_cards": False}}


def _cards_sharing_one_task(led, tmp_path, monkeypatch):
    """Resident B's thread root 200 on an ordinary card, its reply 201 (with a
    task) and resident A's post 100 on one facility batch card."""
    from notify_testkit import _add_request, _msg, _patient
    facility_homecare(tmp_path, monkeypatch)
    _seed_thread(led)
    _patient(led, 2, name="患者B")
    _msg(led, 200, pid=2, body="入居者Bの起点")
    _msg(led, 201, pid=2, parent=200, body="入居者Bの返信")
    _llm_extract(led, 100, {"urgency": "routine", "requests": []})
    for mid in (200, 201):
        _llm_extract(led, mid, {"urgency": "routine", "requests": []}, pid=2)
    # B's root is due now (no digest level), so it gets its ordinary card
    assert _dispatch(led, _intent(led, pid=2, payload={"message_ids": [200]}),
                     cfg=WHOLE_THREAD, now=NOW)["dispatched"] is True
    ev = _intent(led, payload={"message_ids": [100, 201], "_patient_batch": True,
                               "group": ["facility", 1], "groups": {"1": [100], "2": [201]}})
    assert _dispatch(led, ev, cfg=WHOLE_THREAD, now=NOW)["dispatched"] is True
    ordinary = dict(led.db.execute("SELECT * FROM notification_cards WHERE card_key=?",
                                   ("v1|thread|2|200",)).fetchone())
    batch = dict(led.db.execute("SELECT * FROM notification_cards "
                                "WHERE card_key LIKE 'v1|facility-batch|%'").fetchone())
    from notify_card_identity import batch_groups, own_post
    from notify_render import source_fingerprint
    assert batch_groups(batch) == {1: [100], 2: [201]}
    # the ordinary card shows its whole thread, reply 201 included
    assert own_post(ordinary) is None
    for card in (ordinary, batch):
        assert card["source_fp"] in (None, source_fingerprint(led.db, card)), card["card_key"]
    rid = _add_request(led, title="合成の依頼", pid=2, src_mid=201)
    return ordinary, batch, rid


def _record_renders(monkeypatch):
    import notify_card_maintenance
    import notify_cards
    refreshed = []

    def issue(db, card_id, cfg, now, specs):
        refreshed.append(card_id)
        return f"synthetic-render-{card_id}"

    for module in (notify_cards, notify_card_maintenance):
        monkeypatch.setattr(module, "issue_render", issue)
    return refreshed


@pytest.mark.parametrize("clicked", ["batch", "ordinary"])
def test_a_task_done_on_one_card_refreshes_every_card_showing_it(led, tmp_path, monkeypatch, clicked):
    """#862: the transition redraws the other card in the same pass, not at a sweep."""
    import notify_action_tokens
    import notify_actions
    from notify_testkit import ORIGIN
    ordinary, batch, rid = _cards_sharing_one_task(led, tmp_path, monkeypatch)
    face = batch if clicked == "batch" else ordinary
    token = notify_action_tokens.mint(
        led.db, face["card_id"], "task_status",
        {"request_id": rid, "status": "done", "ephemeral": True},
        {"source_gen": face["source_generation"], "request_rev": 1}, NOW)
    led.db.commit()
    refreshed = _record_renders(monkeypatch)
    result = notify_actions.apply_notification(led, {
        "version": 1, "op": "notification", "command_id": f"{token}:{'ab' * 8}",
        "actor": "discord:1001", "token": token, "origin": ORIGIN,
    }, WHOLE_THREAD, now=NOW + 1)
    assert (result["outcome"], result.get("error")) == ("applied", None)
    assert result["status"] == "done"
    assert result["delivery_id"] == f"synthetic-render-{face['card_id']}"
    assert sorted(set(refreshed)) == sorted({ordinary["card_id"], batch["card_id"]})


def test_a_landed_task_refreshes_the_batch_card_holding_its_post(led, tmp_path, monkeypatch):
    import notify_cards
    ordinary, batch, _rid = _cards_sharing_one_task(led, tmp_path, monkeypatch)
    refreshed = _record_renders(monkeypatch)
    notify_cards.rerender_message_cards(led, WHOLE_THREAD, 2, 201, now=NOW + 1)
    assert sorted(set(refreshed)) == sorted({ordinary["card_id"], batch["card_id"]})
    refreshed.clear()
    # resident A's post is on the batch card only
    notify_cards.rerender_message_cards(led, WHOLE_THREAD, 1, 100, now=NOW + 1)
    assert refreshed == [batch["card_id"]]

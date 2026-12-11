"""E1/E2 and real sender regressions using only a synthetic ledger and send stubs."""
import notify_spool
import json
import sqlite3

import pytest

import notify_flush
import notify_urgent
from inference_version import CURRENT_VERSION, LEGACY_VERSION, LLM_EXTRACT_VERSION, VERSION_KEY
from ledger import Ledger
from self_identity import record_station_staff
from notify_testkit import (
    NOW, _add_request, _click, _deliver, _dispatch, _intent,
    _msg, _patient, _signal_row, _spec, led,
)
from notify_urgent_testkit import _base, _events, _fact, world
from test_artifact_json_guards import MALFORMED, PLANNERS, _skew
import clinical_urgency

__all__ = ["led", "world"]


_NATIVE_SEQ = iter(range(500000, 600000, 2))


def _flush_native(store, cfg, calls, *, outcome="delivered", **kwargs):
    """Flush then simulate one native wire attempt through real grants/receipts."""
    import notify_scope
    import notify_render
    import notify_transport
    from notify_testkit import _begin, _uuid
    result = notify_flush.flush(store, **kwargs)
    for render in store.db.execute("SELECT * FROM notification_renders WHERE op='notice' AND state='queued'").fetchall():
        serial = next(_NATIVE_SEQ)
        if not _begin(store, render, n=serial, cfg=cfg)["granted"]:
            continue
        spec = json.loads(render["spec_json"])
        calls.append((("native", notify_render.parts_text(spec["parts"])), {}))
        receipt = {"version": 1, "op": "transport_receipt", "command_id": _uuid(serial + 1),
                   "attempt_id": f"{serial:016x}", "delivery_id": render["delivery_id"],
                   "render_rev": render["render_rev"], "payload_hash": render["payload_hash"],
                   "route_epoch": 1, "correlation": render["correlation"],
                   **notify_scope.delivery_scope(cfg), "result": outcome}
        if outcome == "delivered":
            receipt["message_id"] = "alert-reply-" + str(serial)
        assert notify_transport.apply_transport_receipt(store, receipt, cfg)["applied"]
        result["sent" if outcome == "delivered" else "uncertain"] = result.get("sent" if outcome == "delivered" else "uncertain", 0) + 1
    return result


def test_high_initial_delivery_is_not_a_late_high_transition(world):
    store, cfg, clock, _ = world
    _fact(store, at=NOW - 60)
    _base(store, at=NOW - 30, interactive=True)
    _fact(store, at=NOW - 1)
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 0
    clock[0] = NOW - 30 + 1800
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    assert json.loads(_events(store)[0]["payload"])["stage"] == "E2:1"


def test_missing_initial_observation_never_invents_ordinary_delivery(world):
    store, cfg, _, _ = world
    _base(store, interactive=True)
    with store.db:
        store.db.execute("DELETE FROM artifacts WHERE kind='urgency_initial_v1'")
    _fact(store)
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    assert json.loads(_events(store)[0]["payload"])["stage"] == "E2:1"


def test_interactive_seal_records_only_covered_initial_messages_and_allows_late_high(world):
    store, cfg, clock, _ = world
    _patient(store, 2)
    _msg(store, 101, pid=2, body="synthetic other scope")
    event = _intent(store, payload={"message_ids": [100, 101, 999]})
    assert _dispatch(store, event, cfg=cfg, now=NOW)["dispatched"]
    captured = store.db.execute(
        "SELECT message_id,content FROM artifacts WHERE kind='urgency_initial_v1'").fetchall()
    assert [row["message_id"] for row in captured] == [100]
    assert json.loads(captured[0]["content"])["urgency_source"] is None
    _deliver(store)
    state = store.db.execute("SELECT state FROM notify_outbox WHERE event_id=?",
                             (event["event_id"],)).fetchone()[0]
    assert state == "accepted"
    clock[0] = NOW + 1
    _fact(store, at=clock[0])
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    assert json.loads(_events(store)[0]["payload"])["stage"] == "E1"
    assert _dispatch(store, event, cfg=cfg, now=clock[0]).get("skipped") is True
    assert store.db.execute(
        "SELECT count(*) FROM artifacts WHERE kind='urgency_initial_v1'").fetchone()[0] == 1


@pytest.mark.parametrize("policy", [
    {}, {"mode": "off"}, {"mode": "on"}, {"mode": "on", "room_cooldown_min": 0},
    {"mode": "on", "room_cooldown_min": True},
    {"mode": "on", "room_cooldown_min": 1, "source": "rule"},
])
def test_unapproved_or_incomplete_policy_never_enqueues(world, policy):
    store, cfg, _, calls = world
    cfg["urgency_escalation"] = policy
    _base(store)
    _fact(store)
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 0
    assert not _events(store) and calls == []


@pytest.mark.parametrize("key", ["after_min", "repeat_min", "room_cooldown_min"])
@pytest.mark.parametrize("value", [10 ** 400, -(10 ** 400)], ids=["huge", "negative_huge"])
def test_unrepresentable_policy_numbers_are_rejected_without_stopping_notifications(
        led, key, value):
    import mcs_config

    policy = {"mode": "on", "room_cooldown_min": 1, key: value}
    cfg = {"urgency_escalation": policy}
    before = led.db.total_changes
    assert notify_urgent.settings(cfg) is None
    assert mcs_config._urgency_escalation(policy) is not None
    assert notify_urgent.maybe_enqueue(led, cfg)["queued"] == 0
    assert led.db.total_changes == before


def test_e1_is_durable_and_independent_of_signals_switch(world):
    store, cfg, _, calls = world
    cfg["signals"] = {"notify": False}
    _base(store)
    _fact(store)
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    event = _events(store)[0]
    assert json.loads(event["payload"])["stage"] == "E1"
    assert event["route"] == "interactive"
    second = Ledger(store.db.execute("PRAGMA database_list").fetchone()["file"])
    try:
        assert notify_urgent.maybe_enqueue(second, cfg)["queued"] == 0
    finally:
        second.close()
    result = _flush_native(store, cfg, calls)
    assert result["sent"] == 1 and len(calls) == 1
    assert _events(store)[0]["state"] == "accepted"
    assert "PRIVATE-BODY-CANARY" not in calls[0][0][1]
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 0


def test_e2_exact_deadline_repeat_interval_and_cap(world):
    store, cfg, clock, calls = world
    _base(store, interactive=True)
    _fact(store, at=NOW - 1801)  # already high when first delivery completed
    clock[0] = NOW - .125
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 0
    clock[0] = NOW
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    assert json.loads(_events(store)[0]["payload"])["stage"] == "E2:1"
    assert _flush_native(store, cfg, calls)["sent"] == 1
    clock[0] = NOW + 3600 - .125
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 0
    clock[0] = NOW + 3600
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    assert json.loads(_events(store)[1]["payload"])["stage"] == "E2:2"
    assert _flush_native(store, cfg, calls)["sent"] == 1
    clock[0] += 3600
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 0
    assert len(_events(store)) == 2


@pytest.mark.parametrize(("kind", "level", "meta", "rule", "expected"), [
    ("extract_llm", "high", {}, None, 1),
    ("extract_llm", "high", {}, "routine", 1),
    ("extract_llm", "routine", {}, "high", 0),
    ("extract_llm", "high", {"stale": True}, "high", 0),
    ("canonical_projection", "high", {}, "high", 1),
    ("canonical_projection", "high", {"invalidated": True}, "high", 0),
    ("canonical_projection", "high", {"hash": "0" * 64}, "high", 0),
    ("semantic_facts_v4", "high", {}, "high", 1),
    ("semantic_facts_v4", "high", {"invalidated": True}, "high", 0),
    ("semantic_facts_v4", "high", {"engine_version": 3}, "high", 0),
])
def test_only_current_llm_generation_can_escalate(world, kind, level, meta, rule, expected):
    store, cfg, _, _ = world
    _base(store)
    _fact(store, kind=kind, urgency=level, **meta)
    if rule:
        _fact(store, kind="extract_v1", urgency=rule)
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == expected


@pytest.mark.parametrize("kind", ["canonical_projection", "semantic_facts_v4"])
@pytest.mark.parametrize("projection,legacy,verdict,queued", [
    (None, "high", "high", 1), (False, "high", "high", 1),
    ("routine", "high", "routine", 0), ("unclear", "high", "unclear", 0),
    ("high", "routine", "high", 1), (None, "routine", "routine", 0),
    (None, "unclear", "unclear", 0),
])
def test_projection_urgency_selection_matches_display_and_real_send(
        world, kind, projection, legacy, verdict, queued):
    store, cfg, _, calls = world
    _base(store)
    llm_id = _fact(store, urgency=legacy, at=NOW - 600)
    projection_id = _fact(store, kind=kind, urgency=projection, at=NOW - 60)
    if projection is None:
        with store.db:
            store.db.execute("UPDATE artifacts SET content=? WHERE artifact_id=?",
                             (json.dumps({"meds": [], "canonical_facts": []}), projection_id))
    row = notify_urgent._current(store.db, 100)
    assert row["urgency"] == verdict
    expected_id = projection_id if isinstance(projection, str) else llm_id
    assert row["artifact_id"] == expected_id
    assert row["created_at"] == (NOW - 60 if expected_id == projection_id else NOW - 600)
    assert clinical_urgency.message_urgency(store.db, 100) == ("llm" if verdict == "high" else None)
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == queued
    if queued:
        event = _events(store)[0]
        payload = json.loads(event["payload"])
        assert payload["urgency_artifact_id"] == expected_id
        assert payload["stage"] == "E1"
        assert notify_urgent.check_delivery(store, cfg, event)["ok"]
        assert _flush_native(store, cfg, calls)["sent"] == 1 and len(calls) == 1
        assert "PRIVATE-BODY-CANARY" not in calls[0][0][1]
    else:
        assert _events(store) == [] and calls == []


@pytest.mark.parametrize("kind", ["canonical_projection", "semantic_facts_v4"])
def test_projection_without_verdict_does_not_restart_initial_high_clock(world, kind):
    store, cfg, _, _ = world
    llm_id = _fact(store, at=NOW - 2000)
    event = _base(store, interactive=True)
    projection_id = _fact(store, kind=kind, urgency=None, at=NOW - 1)
    with store.db:
        store.db.execute("UPDATE artifacts SET content='{}' WHERE artifact_id=?", (projection_id,))
    assert notify_urgent._initial(store.db, event, 100)["urgency_source"] == "llm"
    result = notify_urgent.maybe_enqueue(store, cfg, now=NOW + 8000)
    assert result["queued"] == 1
    payload = json.loads(_events(store)[0]["payload"])
    assert payload["stage"] == "E2:1" and payload["urgency_artifact_id"] == llm_id


@pytest.mark.parametrize("fault", ["hash", "deleted", "archived", "error", "routine"])
def test_fallback_high_is_revalidated_before_send(world, fault):
    store, cfg, _, calls = world
    _base(store)
    llm_id = _fact(store)
    projection_id = _fact(store, kind="semantic_facts_v4", urgency=None)
    with store.db:
        store.db.execute("UPDATE artifacts SET content='{}' WHERE artifact_id=?", (projection_id,))
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    with store.db:
        if fault == "hash":
            store.db.execute("UPDATE messages SET content_hash=? WHERE message_id=100", ("0" * 64,))
        elif fault == "deleted":
            store.db.execute("UPDATE messages SET body_state='deleted' WHERE message_id=100")
        elif fault == "archived":
            store.db.execute("UPDATE patients SET is_archived=1 WHERE project_id=1")
        elif fault == "error":
            store.db.execute("UPDATE artifacts SET meta=json_set(meta,'$.error',1) WHERE artifact_id=?",
                             (llm_id,))
        else:
            store.db.execute("UPDATE artifacts SET content=? WHERE artifact_id=?",
                             (json.dumps({"urgency": "routine"}), llm_id))
    assert notify_flush.flush(store)["suppressed"] == 1 and calls == []


@pytest.mark.parametrize("artifact_project", [None, 1])
def test_legacy_llm_project_scope_matches_the_current_urgency_display(
        world, artifact_project):

    store, cfg, _, calls = world
    _base(store)
    aid = _fact(store)
    with store.db:
        store.db.execute("UPDATE artifacts SET project_id=? WHERE artifact_id=?",
                         (artifact_project, aid))
    # Both legacy and scoped LLM artifacts stay bound by the unique
    # message and its current hash, just like the urgency display.
    assert clinical_urgency.message_urgency(store.db, 100) == "llm"
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    assert notify_urgent.check_delivery(store, cfg, _events(store)[0])["ok"]
    assert _flush_native(store, cfg, calls)["sent"] == 1 and len(calls) == 1


def test_conflicting_llm_project_is_rejected_before_notification(world):
    store, cfg, _, _ = world
    _base(store)
    aid = _fact(store)
    with pytest.raises(sqlite3.IntegrityError, match="artifacts message relation"):
        with store.db:
            store.db.execute("UPDATE artifacts SET project_id=2 WHERE artifact_id=?", (aid,))
    assert store.db.execute("SELECT project_id FROM artifacts WHERE artifact_id=?",
                            (aid,)).fetchone()[0] == 1
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1


@pytest.mark.parametrize("state", ["pending", "failed", "suppressed"])
def test_initial_delivery_must_be_proven(world, state):
    store, cfg, _, _ = world
    _base(store, state=state)
    _fact(store)
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 0
    assert not _events(store)


@pytest.mark.parametrize("cancel", [
    "routine", "expired", "hash", "deleted", "archived", "request", "own_post", "ack", "off",
])
def test_queued_followup_is_cancelled_before_real_send(world, cancel):
    store, cfg, clock, calls = world
    _base(store)
    aid = _fact(store, kind="canonical_projection")
    if cancel == "ack":
        import notify_cards
        notify_cards.rerender_message_cards(store, cfg, 1, 100)
        _deliver(store)
        clock[0] += 1801
    observed = notify_urgent.maybe_enqueue(store, cfg)
    assert observed["queued"] == 1, observed
    if cancel == "routine":
        _fact(store, kind="canonical_projection", urgency="routine", at=NOW - 1)
        _fact(store, kind="extract_v1", urgency="high")
    elif cancel == "expired":
        with store.db:
            store.db.execute("UPDATE artifacts SET meta=json_set(meta,'$.invalidated',1) "
                             "WHERE artifact_id=?", (aid,))
        _fact(store, kind="extract_v1", urgency="high")
    elif cancel == "hash":
        with store.db:
            store.db.execute("UPDATE messages SET content_hash=? WHERE message_id=100",
                             ("0" * 64,))
    elif cancel == "deleted":
        with store.db:
            store.db.execute("UPDATE messages SET body_state='deleted' WHERE message_id=100")
    elif cancel == "archived":
        with store.db:
            store.db.execute("UPDATE patients SET is_archived=1 WHERE project_id=1")
    elif cancel == "request":
        _add_request(store)
    elif cancel == "own_post":
        _msg(store, 101, ts=int(NOW - 1))
        with store.db:
            store.db.execute("UPDATE messages SET sender_id=7 WHERE message_id=101")
    elif cancel == "ack":
        assert _click(store, _spec(store), "ack")["outcome"] == "applied"
    else:
        cfg["urgency_escalation"]["mode"] = "off"
    result = notify_flush.flush(store)
    assert result["suppressed"] == 1 and calls == []
    assert _events(store)[0]["state"] == "suppressed"


def test_rechecks_after_formatting_and_does_not_infer_completion(world, monkeypatch):
    import alert_view
    store, cfg, _, calls = world
    _base(store)
    _fact(store)
    notify_urgent.maybe_enqueue(store, cfg)
    original = alert_view.render_parts
    def format_then_cancel(*args):
        value = original(*args)
        _add_request(store)
        return value
    monkeypatch.setattr(alert_view, "render_parts", format_then_cancel)
    assert _flush_native(store, cfg, calls)["sent"] == 0
    assert calls == []
    assert store.db.execute("SELECT error_code FROM notification_delivery_attempts WHERE error_code='denied_urgent_source_changed'").fetchone()
    assert store.db.execute("SELECT status FROM requests").fetchone()[0] == "open"


def test_shadow_does_not_send_or_consume_live_stage(world):
    store, cfg, _, calls = world
    _base(store)
    _fact(store)
    cfg["urgency_escalation"]["mode"] = "shadow"
    assert notify_urgent.maybe_enqueue(store, cfg)["suppressed"] == 1
    assert notify_urgent.maybe_enqueue(store, cfg)["suppressed"] == 0
    assert _flush_native(store, cfg, calls)["sent"] == 0 and calls == []
    cfg["urgency_escalation"]["mode"] = "on"
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    assert _flush_native(store, cfg, calls)["sent"] == 1
    assert len(_events(store)) == 2


def test_unknown_delivery_is_held_before_stale_cancellation_and_blocks_repeats(world):
    import notify_card_notices
    store, cfg, clock, calls = world
    _base(store)
    _fact(store)
    notify_urgent.maybe_enqueue(store, cfg)
    assert _flush_native(store, cfg, calls, outcome="unknown")["uncertain"] == 1
    event = _events(store)[0]
    assert notify_card_notices._notice_renders(store.db, event["event_id"])[0]["state"] == "unknown"
    cfg["urgency_escalation"]["mode"] = "off"
    with store.db:
        store.db.execute("UPDATE notify_outbox SET next_try=? WHERE event_id=?", (NOW, event["event_id"]))
    assert notify_flush.flush(store)["parked"] == 1
    assert len(calls) == 1
    cfg["urgency_escalation"]["mode"] = "on"
    clock[0] += 7200
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 0
    assert len(_events(store)) == 1


def test_minimum_budget_and_restore_keep_pending_without_send(world, tmp_path):
    store, cfg, clock, calls = world
    _base(store)
    _fact(store)
    notify_urgent.maybe_enqueue(store, cfg)
    result = notify_flush.flush(store, deadline=NOW - .125)
    assert result["skipped"] == 1 and calls == []
    assert _events(store)[0]["attempts"] == 0 and _events(store)[0]["progress"] is None
    marker = tmp_path / "data" / "restore_pending.json"
    marker.write_text("{}", encoding="utf-8")
    assert notify_flush.flush(store)["restore_pending"] == 1
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 0
    assert calls == [] and _events(store)[0]["state"] == "pending"
    marker.unlink()
    clock[0] += notify_flush.RERENDER_RETRY_S  # restore gate deferred it
    assert _flush_native(store, cfg, calls)["sent"] == 1


def test_room_cooldown_and_daily_cap_are_durable(world):
    store, cfg, _, _ = world
    cfg["urgency_escalation"]["max_per_day"] = 1
    _base(store)
    _fact(store)
    _msg(store, 101, ts=int(NOW - 3600), body="本人が急変し至急確認が必要です。")
    _base(store, mid=101)
    _fact(store, mid=101)
    result = notify_urgent.maybe_enqueue(store, cfg)
    assert result["queued"] == 1 and result["deferred"]["daily_cap"] == 1
    cfg["urgency_escalation"]["max_per_day"] = 10
    result = notify_urgent.maybe_enqueue(store, cfg)
    assert result["queued"] == 0 and result["deferred"]["room_cooldown"] == 1


def test_tick_reads_history_and_restore_marker_once(world, monkeypatch, tmp_path):
    store, cfg, _, _ = world
    _base(store)
    _fact(store)
    _msg(store, 101, ts=int(NOW - 3600), body="本人が急変し至急確認が必要です。")
    _base(store, mid=101)
    _fact(store, mid=101)
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1  # 101 is room_cooldown
    loads, marker_reads = [], []
    real_history, real_restore = notify_urgent._history, notify_spool.restore_pending
    monkeypatch.setattr(notify_urgent, "_history",
                        lambda *a: loads.append(1) or real_history(*a))
    monkeypatch.setattr(notify_spool, "restore_pending",
                        lambda root: marker_reads.append(1) or real_restore(root))
    result = notify_urgent.maybe_enqueue(store, cfg)
    assert result["queued"] == 0 and sum(result["deferred"].values()) == 2
    assert loads == [1] and marker_reads == [1]
    (tmp_path / "data" / "restore_pending.json").write_text("{}", encoding="utf-8")
    assert notify_urgent.maybe_enqueue(store, cfg)["deferred"] == {"restore_pending": 2}


@pytest.mark.parametrize(("llm", "frozen_urgent"), [("high", False), ("routine", True)])
def test_signal_text_warning_uses_current_urgency_not_frozen_modifier(world, llm, frozen_urgent):
    store, _, _, _ = world
    _fact(store, urgency=llm)
    _fact(store, kind="extract_v1", urgency="high")
    _signal_row(store, "s", mids=[100])
    event = _intent(store, "signal", payload={"signal_keys": ["s"], "urgent": frozen_urgent})
    text, files = notify_flush._format_event(store, event)
    assert ("緊急度高" in text) == (llm == "high")
    assert "原投稿が urgency:high" not in text and files == []


def test_real_initial_sender_captures_ordinary_then_late_high_e1(world):
    store, cfg, clock, calls = world
    with store.db:
        base = store.outbox_add_tx("new_messages", 1, {"message_ids": [100]}, route="text")
    assert notify_flush.flush(store)["sent"] == 1
    initial = notify_urgent._initial(store.db, base, 100)
    assert initial["urgency_source"] is None and initial["observed_at"] == NOW
    clock[0] += 600.125
    _fact(store, at=clock[0] - .125)
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    event = _events(store)[0]
    assert json.loads(event["payload"])["stage"] == "E1"
    checked = notify_urgent.check_delivery(store, cfg, event)
    assert checked["observed_at"] == NOW + 600
    assert notify_flush.flush(store)["parked"] == 1
    assert len(calls) == 1
    clock[0] += 7200
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 0
    assert len(_events(store)) == 1  # Text permits E1, never unconfirmable E2.


def test_text_initial_delivery_never_creates_e2_without_confirmation_route(world):
    store, cfg, clock, calls = world
    _fact(store, at=NOW - 3600)
    _base(store, interactive=False)
    clock[0] += 7200
    result = notify_urgent.maybe_enqueue(store, cfg)
    assert result["queued"] == 0
    assert result["deferred"] == {"text_confirmation_unavailable": 1}
    assert not _events(store) and not calls


def test_preexisting_text_e2_is_cancelled_at_send_time(world):
    store, _, _, calls = world
    aid = _fact(store, at=NOW - 3600)
    base = _base(store, interactive=False)
    with store.db:
        store.outbox_add_tx("urgent_notice", 1, {
            "message_id": 100, "hash": f"{100:064x}", "stage": "E2:1",
            "base_event_id": base, "urgency_artifact_id": aid, "shadow": False,
        }, route="text")
    assert notify_flush.flush(store)["suppressed"] == 1
    assert not calls


def test_text_initial_render_and_urgency_witness_share_writer_snapshot(world, monkeypatch):
    store, cfg, clock, calls = world
    aid = _fact(store, urgency="routine", at=NOW - 1)
    with store.db:
        base = store.outbox_add_tx("new_messages", 1, {"message_ids": [100]}, route="text")
    other = Ledger(store.db.execute("PRAGMA database_list").fetchone()["file"])
    other.db.execute("PRAGMA busy_timeout=0")
    original = notify_flush._format_event
    blocked = []

    def concurrent_high(*args):
        rendered = original(*args)
        try:
            with other.db:
                other.db.execute("UPDATE artifacts SET content=?,created_at=? WHERE artifact_id=?",
                                 (json.dumps({"urgency": "high", "urgency_evidence": ["本人が急変し至急確認が必要です"]}), NOW + .1, aid))
        except sqlite3.OperationalError as exc:
            assert "locked" in str(exc)
            blocked.append(True)
        return rendered

    monkeypatch.setattr(notify_flush, "_format_event", concurrent_high)
    try:
        assert notify_flush.flush(store)["sent"] == 1
        assert blocked == [True]
        assert "緊急度高" not in calls[0][0][1]
        assert notify_urgent._initial(store.db, base, 100)["urgency_source"] is None
        with other.db:
            other.db.execute("UPDATE artifacts SET content=?,created_at=? WHERE artifact_id=?",
                             (json.dumps({"urgency": "high", "urgency_evidence": ["本人が急変し至急確認が必要です"]}), NOW + .1, aid))
        clock[0] += 1
        assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
        assert json.loads(_events(store)[0]["payload"])["stage"] == "E1"
    finally:
        other.close()


def test_page_ack_does_not_confirm_hidden_urgent_message(world):
    store, cfg, clock, calls = world
    _base(store)
    _fact(store)
    mids = list(range(100, 112))
    for mid in mids[1:]:
        _msg(store, mid, parent=100, ts=int(NOW - 3600 + mid))
    _dispatch(store, _intent(store, payload={"message_ids": mids}))
    _deliver(store)
    assert _spec(store)["parts"]["pages"] == 2
    assert _click(store, _spec(store), "ack")["outcome"] == "applied"
    clock[0] += 1801
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    _deliver(store)
    assert _click(store, _spec(store), "prev")["outcome"] == "applied"
    _deliver(store)
    assert _click(store, _spec(store), "ack")["outcome"] == "applied"
    assert notify_flush.flush(store)["suppressed"] == 1 and calls == []


def test_old_confirmation_is_not_current_after_llm_generation_arrives(world):
    store, cfg, clock, _ = world
    _base(store)
    _dispatch(store, _intent(store, payload={"message_ids": [100]}))
    _deliver(store)
    assert _click(store, _spec(store), "ack")["outcome"] == "applied"
    clock[0] += 1
    _fact(store, at=clock[0])
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    assert json.loads(_events(store)[0]["payload"])["stage"] == "E1"


def test_unknown_self_identity_and_future_self_posts_are_not_negative_proof(world):
    store, cfg, _, _ = world
    _base(store)
    _fact(store)
    with store.db:
        store.db.execute("DELETE FROM artifacts WHERE kind='station_staff_v1'")
    result = notify_urgent.maybe_enqueue(store, cfg)
    assert result["queued"] == 0 and result["deferred"]["identity_unknown"] == 1
    with store.db:
        record_station_staff(store.db, [{"staff_id": 7, "is_self": True}])
    _msg(store, 101, ts=int(NOW + 1))
    with store.db:
        store.db.execute("UPDATE messages SET sender_id=7 WHERE message_id=101")
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1


def test_uncertain_attempt_after_day_change_reserves_current_daily_budget(world, monkeypatch):
    store, cfg, clock, _ = world
    cfg["urgency_escalation"]["max_per_day"] = 1
    _base(store)
    _fact(store)
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    clock[0] += 86400

    calls = []
    assert _flush_native(store, cfg, calls, outcome="unknown")["uncertain"] == 1
    _msg(store, 101, ts=int(NOW - 3600), body="本人が急変し至急確認が必要です。")
    _base(store, mid=101)
    _fact(store, mid=101, at=clock[0] - 1)
    result = notify_urgent.maybe_enqueue(store, cfg)
    assert result["queued"] == 0 and result["deferred"]["daily_cap"] == 1


def test_partial_interactive_acceptance_is_not_delivery_of_suppressed_member(world):
    store, cfg, clock, _ = world
    _msg(store, 101, ts=int(NOW - 3000))
    clock[0] = NOW - 2000
    event = _intent(store, payload={"message_ids": [100, 101]})
    _dispatch(store, event)
    clock[0] = NOW - 1800
    # Synthetic worker receipts: one root was delivered; the other was suppressed.
    with store.db:
        store.db.execute("UPDATE notification_intent_cards SET state="
                         "CASE WHEN EXISTS(SELECT 1 FROM json_each(coverage) "
                         "WHERE value=100) THEN 'suppressed' ELSE 'delivered' END "
                         "WHERE event_id=?", (event["event_id"],))
        store.db.execute("UPDATE notify_outbox SET state='accepted',updated_at=? "
                         "WHERE event_id=?", (clock[0], event["event_id"]))
    clock[0] = NOW
    _fact(store)
    result = notify_urgent.maybe_enqueue(store, cfg)
    assert result["queued"] == 0
    assert result["deferred"]["initial_delivery_unproven"] == 1


def test_sealed_interactive_delivery_is_proven_for_e2(world):
    store, cfg, clock, _ = world
    _fact(store)
    _dispatch(store, _intent(store, payload={"message_ids": [100]}))
    _deliver(store)
    clock[0] += 1800
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    assert json.loads(_events(store)[0]["payload"])["stage"] == "E2:1"


@pytest.mark.parametrize(("state", "defer_delta", "claimed"), [
    ("assigned", None, True),
    ("deferred", 7200, True),
    ("deferred", -1, False),
    ("open", None, False),
])
def test_triage_assigned_or_live_deferral_stops_e2_and_queued_send(
        world, state, defer_delta, claimed):
    store, cfg, clock, calls = world
    _fact(store)
    _dispatch(store, _intent(store, payload={"message_ids": [100]}))
    _deliver(store)
    from notify_testkit import _part_receipt
    from notify_testkit import _latest_render
    assert _part_receipt(store, _latest_render(store), "thread", remote_id="synthetic-thread", n=98000)["applied"]
    clock[0] += 1800
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    until = None if defer_delta is None else clock[0] + defer_delta
    with store.db:
        store.db.execute(
            "INSERT INTO notification_triage(card_id,owner,defer_until,state,updated_at) "
            "SELECT card_id,'synthetic',?,?,? FROM notification_cards WHERE kind='thread'",
            (until, state, clock[0]))
    result = _flush_native(store, cfg, calls)
    if claimed:
        assert result["suppressed"] == 1 and calls == []
        clock[0] += 3600
        result = notify_urgent.maybe_enqueue(store, cfg)
        assert result["queued"] == 0 and result["deferred"]["triage_claimed"] == 1
    else:
        assert result["sent"] == 1 and len(calls) == 1


def _qc_urgency(store, mid, aid, jev, *, inference_version=CURRENT_VERSION):
    """A done QC verdict on urgency, pinned to artifact `aid`."""
    h = store.db.execute("SELECT content_hash FROM messages WHERE message_id=?",
                         (mid,)).fetchone()[0]
    with store.db:
        store.db.execute(
            "INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at)"
            " VALUES('extract_qc',1,?,?,'test',?,?)",
            (mid, json.dumps({"qc": "done", "items": [],
                              "urgency": {"extracted": "high", "jev": jev,
                                          "confidence": 0.9}}),
             json.dumps({"hash": h, "source_artifact_id": aid,
                         "extract_version": LLM_EXTRACT_VERSION,
                         VERSION_KEY: inference_version}), NOW))


@pytest.mark.parametrize("jev", ["routine", "unclear"])
def test_qc_disagreement_vetoes_urgent_escalation(world, jev):
    """A current QC verdict of routine/unclear on the displayed artifact
    holds the urgent re-ask — fail-open only when QC is absent or stale."""
    store, cfg, _, _ = world
    _base(store, interactive=True)
    aid = _fact(store)
    _qc_urgency(store, 100, aid, jev)
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 0
    # a newer extraction supersedes the audited one — its veto expires
    _fact(store, at=NOW - 300)
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1


def test_qc_agreement_does_not_veto_escalation(world):
    store, cfg, _, _ = world
    _base(store, interactive=True)
    aid = _fact(store)
    _qc_urgency(store, 100, aid, "high")
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1


def test_legacy_qc_disagreement_does_not_veto_current_escalation(world):
    store, cfg, _, _ = world
    _base(store, interactive=True)
    aid = _fact(store)
    _qc_urgency(store, 100, aid, "routine", inference_version=LEGACY_VERSION)
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1


# One malformed fact row must not abort urgency follow-ups under any join order.
@pytest.mark.parametrize("planner", PLANNERS)
@pytest.mark.parametrize("raw", MALFORMED)
def test_malformed_extract_content_does_not_block_e1(world, raw, planner):
    store, cfg, _, _ = world
    _base(store)
    _fact(store)
    _msg(store, 200, ts=int(NOW - 7200))
    with store.db:
        store.db.execute(
            "INSERT INTO artifacts(kind,project_id,message_id,content,meta) "
            "VALUES ('extract_llm',1,200,?,?)", (raw, json.dumps({"hash": "h200"})))
    if planner == "skewed":
        _skew(store.db)
    assert notify_urgent.maybe_enqueue(store, cfg)["queued"] == 1
    assert json.loads(_events(store)[0]["payload"])["stage"] == "E1"


# Urgency escalation resolves 'our' organizations from signals.self_organizations.
def test_documented_self_organizations_count_as_own_post(world):
    store, cfg, _, _ = world
    cfg = {**cfg, "signals": {**cfg["signals"], "self_organizations": ["SYNTH薬局"]}}
    _base(store)
    _fact(store)
    with store.db:
        store.db.execute("DELETE FROM artifacts WHERE kind='station_staff_v1'")
        _msg(store, 101, ts=int(store.db.execute(
            "SELECT posted_at_ts FROM messages WHERE message_id=100").fetchone()[0]) + 60,
            org="SYNTH薬局")
        store.db.execute("UPDATE messages SET sender_id=99 WHERE message_id=101")
    result = notify_urgent.maybe_enqueue(store, cfg)
    assert result["queued"] == 0
    assert result["deferred"].get("own_post_observed") == 1, result


def test_self_office_request_renotifies_after_four_hours_and_confirmation_stops_it(world):
    store, cfg, _, _ = world
    _base(store, at=NOW - 7000, interactive=True)
    content = {"urgency": "routine",
               "requests": [{"to": "薬剤師", "action": "残薬を確認", "kind": "request"}]}
    from notify_testkit import _extract
    _extract(store, 100, content, kind="extract_llm")
    result = notify_urgent.maybe_enqueue(store, cfg, now=NOW + 8000)
    assert result["queued"] == 1
    payload = json.loads(_events(store)[0]["payload"])
    assert payload["notice_kind"] == "request"


def test_self_office_request_waits_for_the_request_window(world):
    store, cfg, _, _ = world
    _base(store, interactive=True)
    content = {"urgency": "routine",
               "requests": [{"to": "薬剤師", "action": "残薬を確認", "kind": "request"}]}
    from notify_testkit import _extract
    _extract(store, 100, content, kind="extract_llm")
    result = notify_urgent.maybe_enqueue(store, cfg)
    assert result["queued"] == 0 and result["deferred"]["request_after_window"] == 1


def test_shared_confirmation_record_stops_request_renotification(world):
    store, cfg, _, _ = world
    _base(store, at=NOW - 7000, interactive=True)
    content = {"urgency": "routine",
               "requests": [{"to": "薬剤師", "action": "残薬を確認", "kind": "request"}]}
    from notify_testkit import _extract
    _extract(store, 100, content, kind="extract_llm")
    with store.db:
        store.db.execute(
            "INSERT INTO round_confirmations(message_id,project_id,actor,state,command_id,at) "
            "VALUES(100,1,'homecare:1','confirmed','12345678-1234-4234-8234-123456789abc',?)",
            (NOW,))
    result = notify_urgent.maybe_enqueue(store, cfg, now=NOW + 8000)
    assert result["queued"] == 0 and result["deferred"]["confirmation_observed"] == 1


_REQUEST = {"urgency": "routine",
            "requests": [{"to": "薬剤師", "action": "残薬を確認", "kind": "request"}]}


@pytest.mark.parametrize("requests", ["薬剤師へ", ["薬剤師へ", "残薬"], [1, None, ["x"]]])
def test_malformed_requests_do_not_stop_the_candidate_query(world, requests):
    store, cfg, _, _ = world
    from notify_testkit import _extract
    _msg(store, 101, ts=int(NOW - 7000), body="残薬について")
    _extract(store, 101, {"urgency": "routine", "requests": requests}, kind="extract_llm")
    _base(store, interactive=True)
    _fact(store)
    result = notify_urgent.maybe_enqueue(store, cfg)
    assert result["queued"] == 1
    assert json.loads(_events(store)[0]["payload"])["message_id"] == 100


def test_request_notice_is_bounded_to_48h_after_initial_delivery(world):
    store, cfg, _, _ = world
    from notify_testkit import _extract
    _base(store, at=NOW - 49 * 3600, interactive=True)
    _extract(store, 100, _REQUEST, kind="extract_llm")
    # 鮮度窓内の配送がない部屋は候補の読込みから外れる
    assert notify_urgent.maybe_enqueue(store, cfg) == {
        "queued": 0, "suppressed": 0, "deferred": {}, "reason": None}
    # 同じ部屋に新しい配送があっても、この投稿の初回配送が古ければ対象外
    _msg(store, 101, ts=int(NOW - 3600), body="別の投稿")
    _base(store, mid=101, at=NOW - 1800, interactive=True)
    result = notify_urgent.maybe_enqueue(store, cfg)
    assert result["queued"] == 0 and result["deferred"]["request_stale"] == 1


def test_request_notices_are_judged_newest_first_under_the_daily_cap(world):
    store, cfg, _, _ = world
    from notify_testkit import _extract
    cfg["urgency_escalation"]["max_per_day"] = 1
    _msg(store, 101, ts=int(NOW - 7100), body="残薬について")
    for mid in (100, 101):
        _base(store, mid=mid, at=NOW - 7000, interactive=True)
        _extract(store, mid, _REQUEST, kind="extract_llm")
    result = notify_urgent.maybe_enqueue(store, cfg, now=NOW + 8000)
    assert result["queued"] == 1 and result["deferred"]["daily_cap"] == 1
    assert json.loads(_events(store)[0]["payload"])["message_id"] == 101


def test_request_addressed_to_another_office_is_not_renotified(world):
    store, cfg, _, _ = world
    from notify_testkit import _extract
    _base(store, at=NOW - 7000, interactive=True)
    _extract(store, 100, {"urgency": "routine", "requests": [
        {"to": "訪問看護ステーション", "action": "バイタルを確認", "kind": "request"}]},
        kind="extract_llm")
    result = notify_urgent.maybe_enqueue(store, cfg, now=NOW + 8000)
    assert result["queued"] == 0 and not _events(store)


def test_request_confirmation_between_enqueue_and_send_cancels_the_notice(world):
    store, cfg, _, _ = world
    from notify_testkit import _extract
    _base(store, at=NOW - 7000, interactive=True)
    _extract(store, 100, _REQUEST, kind="extract_llm")
    assert notify_urgent.maybe_enqueue(store, cfg, now=NOW + 8000)["queued"] == 1
    event = _events(store)[0]
    checked = notify_urgent.check_delivery(store, cfg, event, now=NOW + 8001)
    assert checked["ok"] and checked["notice_kind"] == "request"
    with store.db:
        store.db.execute(
            "INSERT INTO round_confirmations(message_id,project_id,actor,state,command_id,at) "
            "VALUES(100,1,'homecare:1','confirmed','12345678-1234-4234-8234-123456789abd',?)",
            (NOW + 8002,))
    assert notify_urgent.check_delivery(store, cfg, event, now=NOW + 8003) == {
        "ok": False, "reason": "confirmation_observed"}

"""Human-approved retirement of stale operational alerts.

A retire withdraws the notification without claiming it was unsent,
delivered, or recovered: payload/progress/attempt evidence stays
byte-identical and delivery_outcome remains unknown."""
from __future__ import annotations

from contextlib import closing
import copy
import json
import os
import sqlite3
from types import SimpleNamespace
import uuid

import pytest

import notification_cancel as cancel
import notify_sender
from common_testkit import make_ledger
from notify_testkit import NOW


TABLES = (
    "notify_outbox", "notification_intent_cards", "notification_cards",
    "notification_renders", "notification_render_parts", "notification_delivery_attempts", "command_receipts",
)


def _snapshot(db):
    return {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in TABLES}


def _alert(led, *, kind="run_failed", progress=None, attempts=0, accepted_ref=None, **overrides):
    eid = led.outbox_add(kind, None, {"code": "synthetic_crash"})
    held = {"sending": {"chunk": 0}, "fingerprint": "synthetic-fp",
            "sent": {"chunk": 0}, "hold_reason": "send_outcome_unknown"}
    led.db.execute(
        "UPDATE notify_outbox SET state='failed',next_try=NULL,route='text',progress=?,"
        "attempts=?,accepted_ref=? WHERE event_id=?",
        (json.dumps(held if progress is None else progress), attempts,
         accepted_ref, eid))
    for column, value in overrides.items():
        led.db.execute(f"UPDATE notify_outbox SET {column}=? WHERE event_id=?",
                       (value, eid))
    led.db.commit()
    return eid


def _request(case, events):
    return {"command_id": str(uuid.uuid4()), "actor": "synthetic-operator",
            "reason": "合成の退役受入確認", "human_confirmed": True,
            "plan": cancel.build_plan(case.led.db, events,
                                      action="retire_operational_alert")}


@pytest.fixture
def case(tmp_path, monkeypatch):
    root = tmp_path / "synthetic-install"
    root.mkdir()
    led = make_ledger(root, data_dir=True)
    data = root / "data"
    # One alert carries real-looking evidence (attempts>0, accepted_ref,
    # sending/sent/fingerprint progress) — retirement must keep every
    # byte, not just the easy case.
    eligible = [_alert(led, attempts=2, accepted_ref="synthetic-accepted-ref"),
                _alert(led, progress={"hold_reason": "restore_text_unverified"})]
    unrelated = _alert(led)
    value = SimpleNamespace(root=root, data=data, led=led,
                            events=eligible, unrelated=unrelated)
    try:
        yield value
    finally:
        led.close()


def test_retire_suppresses_eligible_alerts_and_preserves_evidence_bytes(case):
    request = _request(case, case.events)
    before = _snapshot(case.led.db)
    receipt = cancel.apply(case.root, request)
    preserved = ("payload", "progress", "attempts", "accepted_ref")
    rows = [dict(r) for r in case.led.db.execute(
        "SELECT event_id,state,next_try," + ",".join(preserved) + " FROM notify_outbox "
        "WHERE event_id IN (?,?) ORDER BY event_id", case.events)]
    assert [(row["state"], row["next_try"]) for row in rows] == [("suppressed", None)] * 2
    columns = [d[0] for d in case.led.db.execute("SELECT * FROM notify_outbox LIMIT 0").description]
    prior = {dict(zip(columns, old))["event_id"]: dict(zip(columns, old))
             for old in before["notify_outbox"]}
    # non-vacuous evidence: attempts>0, accepted_ref, sent/sending progress
    assert prior[case.events[0]]["attempts"] == 2
    assert prior[case.events[0]]["accepted_ref"] == "synthetic-accepted-ref"
    assert json.loads(prior[case.events[0]]["progress"])["sent"] == {"chunk": 0}
    for row in rows:
        for column in preserved:
            assert row[column] == prior[row["event_id"]][column]
    assert receipt["kind"] == "ops.notification_retire_operational_alert"
    assert receipt["action"] == "retire_operational_alert"
    assert receipt["delivery_outcome"] == "unknown"
    assert receipt["residual"] == "orphan_delivery_unproven"
    assert receipt["remote_operations"] == 0
    assert receipt["event_ids"] == case.events
    assert receipt["notice_specs"] == []
    archive = case.data / "notification_cancellations" / request["command_id"]
    assert json.loads((archive / "receipt.json").read_text()) == receipt
    with closing(sqlite3.connect(receipt["backup"])) as backup:
        assert _snapshot(backup) == before
    assert case.led.db.execute("SELECT COUNT(*) FROM command_receipts").fetchone()[0] == 1
    assert [tuple(r) for r in case.led.db.execute(
        "SELECT state,next_try FROM notify_outbox WHERE event_id=?", (case.unrelated,))] \
        == [("failed", None)]


def test_same_command_is_idempotent_but_changed_payload_conflicts(case):
    request = _request(case, case.events)
    first = cancel.apply(case.root, request)
    before = _snapshot(case.led.db)
    assert cancel.apply(case.root, copy.deepcopy(request)) == first
    assert _snapshot(case.led.db) == before
    with pytest.raises(ValueError, match="command_id_conflict"):
        cancel.apply(case.root, dict(request, reason="別の合成理由"))
    assert _snapshot(case.led.db) == before
    assert len(list((case.data / "notification_cancellations").glob("*/before-*.db"))) == 1


@pytest.mark.parametrize("damage", [
    "project_id", "interactive", "pending", "accepted", "next_try", "other_kind",
    "route_empty", "route_unknown",
    "progress_broken", "progress_list", "progress_dup_hold", "progress_nested_dup",
    "progress_nan", "progress_inf", "progress_deep", "other_hold_reason",
    "no_hold_reason", "intent_batch", "intent_card", "render",
])
def test_retire_rejects_ineligible_events(case, damage):
    db = case.led.db
    event = case.events[0]
    if damage == "project_id":
        db.execute("UPDATE notify_outbox SET project_id=1 WHERE event_id=?", (event,))
    elif damage == "interactive":
        db.execute("UPDATE notify_outbox SET route='interactive' WHERE event_id=?", (event,))
    elif damage == "pending":
        db.execute("UPDATE notify_outbox SET state='pending' WHERE event_id=?", (event,))
    elif damage == "accepted":
        db.execute("UPDATE notify_outbox SET state='accepted' WHERE event_id=?", (event,))
    elif damage == "next_try":
        db.execute("UPDATE notify_outbox SET next_try=? WHERE event_id=?", (NOW + 60, event))
    elif damage == "other_kind":
        db.execute("UPDATE notify_outbox SET kind='new_messages' WHERE event_id=?", (event,))
    elif damage == "route_empty":
        db.execute("UPDATE notify_outbox SET route='' WHERE event_id=?", (event,))
    elif damage == "route_unknown":
        db.execute("UPDATE notify_outbox SET route='bogus' WHERE event_id=?", (event,))
    elif damage == "progress_broken":
        db.execute("UPDATE notify_outbox SET progress='{' WHERE event_id=?", (event,))
    elif damage == "progress_list":
        db.execute("UPDATE notify_outbox SET progress='[]' WHERE event_id=?", (event,))
    elif damage == "progress_dup_hold":
        # plain json.loads would keep the LAST key and make it eligible
        db.execute("UPDATE notify_outbox SET progress=? WHERE event_id=?",
                   ('{"hold_reason":"resend_exhausted","hold_reason":"send_outcome_unknown"}',
                    event))
    elif damage == "progress_nested_dup":
        db.execute("UPDATE notify_outbox SET progress=? WHERE event_id=?",
                   ('{"a":{"x":1,"x":2},"hold_reason":"send_outcome_unknown"}', event))
    elif damage == "progress_nan":
        db.execute("UPDATE notify_outbox SET progress=? WHERE event_id=?",
                   ('{"hold_reason":"send_outcome_unknown","x":NaN}', event))
    elif damage == "progress_inf":
        db.execute("UPDATE notify_outbox SET progress=? WHERE event_id=?",
                   ('{"hold_reason":"send_outcome_unknown","x":1e1000}', event))
    elif damage == "progress_deep":
        deep = "[" * 2000 + "]" * 2000
        db.execute("UPDATE notify_outbox SET progress=? WHERE event_id=?", (deep, event))
    elif damage == "other_hold_reason":
        db.execute("UPDATE notify_outbox SET progress=? WHERE event_id=?",
                   (json.dumps({"hold_reason": "resend_exhausted"}), event))
    elif damage == "no_hold_reason":
        db.execute("UPDATE notify_outbox SET progress='{}' WHERE event_id=?", (event,))
    elif damage == "intent_batch":
        db.execute("INSERT INTO notification_intent_batches "
                   "(event_id,frozen_payload,payload_hash,route_epoch,transport,sealed_at) "
                   "VALUES(?,?,?,?,?,?)", (event, "{}", "h", 1, "slack", NOW))
    elif damage == "intent_card":
        db.execute("INSERT INTO notification_cards"
                   "(card_key,kind,anchor_key,created_at,updated_at) "
                   "VALUES('synthetic','thread','a',?,?)", (NOW, NOW))
        db.execute("INSERT INTO notification_intent_cards(event_id,card_id,coverage) "
                   "VALUES(?,?,?)", (event, 1, "[]"))
    elif damage == "render":
        db.execute("INSERT INTO notification_renders "
                   "(delivery_id,card_id,op,render_rev,route_epoch,transport,"
                   "payload_hash,correlation,state,intent_event_id,created_at,updated_at) "
                   "VALUES(?,NULL,'notice',1,1,'slack','h','c','not_sent',?,?,?)",
                   (str(uuid.uuid4()), event, NOW, NOW))
    db.commit()
    before = _snapshot(db)
    with pytest.raises(ValueError):
        cancel.build_plan(db, case.events, action="retire_operational_alert")
    assert _snapshot(db) == before


@pytest.mark.parametrize("kind", sorted(notify_sender.SYSTEM_ALERT_KINDS))
def test_every_system_alert_kind_with_an_unknown_outcome_can_be_retired(case, kind):
    # A recovered-session notice held as send_outcome_unknown had no exit
    # at all: the retire path only took run_failed, so health stayed degraded.
    event = _alert(case.led, kind=kind)
    request = _request(case, [event])
    assert request["plan"]["events"][0]["kind"] == kind
    receipt = cancel.apply(case.root, request)
    assert receipt["outcome"] == "applied" and receipt["event_ids"] == [event]
    row = case.led.db.execute("SELECT state,next_try FROM notify_outbox WHERE event_id=?", (event,)).fetchone()
    assert tuple(row) == ("suppressed", None)


def test_a_held_text_event_that_is_not_a_system_alert_is_refused(case):
    event = _alert(case.led, kind="new_messages")
    with pytest.raises(ValueError, match="unsupported_event"):
        cancel.build_plan(case.led.db, [event], action="retire_operational_alert")


def test_retire_plan_rejects_cancel_targets_and_vice_versa(case):
    db = case.led.db
    plain = case.led.outbox_add("new_messages", 1, {"message_ids": [1]})
    db.execute("UPDATE notify_outbox SET route='interactive',next_try=?,progress='{}' "
               "WHERE event_id=?", (NOW, plain))
    db.commit()
    # A retire plan over an event that is not a system alert is refused...
    with pytest.raises(ValueError):
        cancel.build_plan(db, case.events + [plain], action="retire_operational_alert")
    # ...and the cancel path still refuses run_failed (route is text).
    with pytest.raises(ValueError):
        cancel.build_plan(db, [plain] + case.events)


def test_retire_stale_plan_locks_markers_and_restore_holds(case):
    request = _request(case, case.events)
    db = case.led.db
    db.execute("UPDATE notify_outbox SET updated_at=updated_at+1 WHERE event_id=?",
               (case.events[0],))
    db.commit()
    before = _snapshot(db)
    with pytest.raises(ValueError, match="stale_plan"):
        cancel.apply(case.root, request)
    assert _snapshot(db) == before
    assert not (case.data / "notification_cancellations").exists()
    db.execute("UPDATE notify_outbox SET updated_at=updated_at-1 WHERE event_id=?",
               (case.events[0],))
    db.commit()

    for lock_name in ("update.lock", "run.lock"):
        fd = cancel.acquire_run_lock(str(case.data / lock_name))
        assert fd is not None
        try:
            with pytest.raises(ValueError, match="operation_lock_held"):
                cancel.apply(case.root, _request(case, case.events))
        finally:
            os.close(fd)

    for marker in ("restore_pending.json", "update_in_progress.marker"):
        (case.data / marker).write_text("{}")
        with pytest.raises(ValueError, match="lifecycle_operation_pending"):
            cancel.apply(case.root, _request(case, case.events))
        (case.data / marker).unlink()

    db.execute("INSERT INTO notification_restore_holds(reason,held_at) VALUES('synthetic',?)",
               (NOW,))
    db.commit()
    with pytest.raises(ValueError, match="restore_delivery_held"):
        cancel.apply(case.root, _request(case, case.events))
    db.execute("DELETE FROM notification_restore_holds")
    db.commit()
    receipt = cancel.apply(case.root, _request(case, case.events))
    assert receipt["event_ids"] == case.events


def test_retire_plan_is_readonly_and_hash_bound(case):
    before = _snapshot(case.led.db)
    plan = cancel.build_plan(case.led.db, case.events, action="retire_operational_alert")
    assert _snapshot(case.led.db) == before
    assert plan["version"] == 1 and plan["action"] == "retire_operational_alert"
    for event in plan["events"]:
        assert event["action"] == "retire_operational_alert"
        assert event["delivery_outcome"] == "unknown"
        assert event["notice_specs"] == []
        assert len(event["state_sha256"]) == 64
    db = case.led.db
    db.execute("UPDATE notify_outbox SET attempts=attempts+1 WHERE event_id=?",
               (case.events[0],))
    db.commit()
    with pytest.raises(ValueError, match="stale_plan"):
        cancel.apply(case.root, {"command_id": str(uuid.uuid4()),
                                 "actor": "synthetic-operator",
                                 "reason": "合成", "human_confirmed": True,
                                 "plan": plan})
    assert not (case.data / "notification_cancellations").exists()


@pytest.mark.parametrize('wait_seconds', [0, 20])
def test_cli_plan_then_apply_round_trip(case, capsys, monkeypatch, wait_seconds):
    """The real CLI entry: plan prints a side-effect-free plan, apply
    re-validates it — covering the subcommand/--action dest split."""
    db = case.led.db
    before = _snapshot(db)
    root = str(case.root)
    assert cancel.main(["--root", root, "plan", "--event-id", str(case.events[0]),
                        "--action", "retire_operational_alert"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["action"] == "retire_operational_alert"
    assert _snapshot(db) == before                     # plan is read-only
    plan_path = case.data / "plan.json"
    plan_path.write_text(json.dumps(plan))
    original_apply = cancel.apply
    observed = []
    def apply(root, request, **kwargs):
        observed.append(kwargs)
        return original_apply(root, request, **kwargs)
    monkeypatch.setattr(cancel, 'apply', apply)
    extra = ['--wait-seconds', str(wait_seconds)] if wait_seconds else []
    assert cancel.main(["--root", root, "apply", "--plan", str(plan_path),
                        "--command-id", str(uuid.uuid4()), "--actor", "synthetic",
                        "--reason", "合成の退役", "--confirm-human", *extra]) == 0
    assert observed == [{'wait_seconds': wait_seconds}]
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["action"] == "retire_operational_alert"
    assert receipt["delivery_outcome"] == "unknown"
    assert receipt["event_ids"] == [case.events[0]]

    # the legacy two-key cancel plan shape stays accepted by apply —
    # needs a cancel-eligible daily_digest (failed + resend_exhausted +
    # only not_sent renders/attempts on one transport)
    digest = case.led.outbox_add("daily_digest", None, {"date": "2026-11-09"})
    delivery = str(uuid.uuid4())
    db.execute("UPDATE notify_outbox SET route='interactive',state='failed',next_try=NULL,"
               "progress=? WHERE event_id=?",
               (json.dumps({"hold_reason": "resend_exhausted"}), digest))
    db.execute("INSERT INTO notification_renders "
               "(delivery_id,card_id,op,render_rev,route_epoch,transport,"
               "payload_hash,correlation,state,intent_event_id,created_at,updated_at) "
               "VALUES(?,NULL,'notice',1,1,'slack','h','c','not_sent',?,?,?)",
               (delivery, digest, NOW, NOW))
    db.execute("INSERT INTO notification_delivery_attempts "
               "(attempt_id,delivery_id,begin_command_id,state,worker_id,"
               "created_at,finished_at) VALUES(?,?,?,?,?,?,?)",
               (uuid.uuid4().hex[:16], delivery, str(uuid.uuid4()), "not_sent",
                "b" * 16, NOW, NOW))
    witnesses = case.data / "worker_status"
    witnesses.mkdir(exist_ok=True)
    (witnesses / "slack-synthetic.json").write_text(json.dumps({
        "version": cancel.VERSION, "reason": "worker_started", "pid": 999999}))
    (case.data / "slack_state").mkdir(exist_ok=True)
    (case.data / "slack_state" / "send-synthetic.lock").touch()
    db.commit()
    assert cancel.main(["--root", root, "plan", "--event-id", str(digest)]) == 0
    legacy_plan = json.loads(capsys.readouterr().out)
    assert set(legacy_plan) == {"version", "events"}     # no action key
    plan_path.write_text(json.dumps(legacy_plan))
    assert cancel.main(["--root", root, "apply", "--plan", str(plan_path),
                        "--command-id", str(uuid.uuid4()), "--actor", "synthetic",
                        "--reason", "合成の取消", "--confirm-human"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["kind"] == "ops.notification_cancel_unissued"
    assert receipt["event_ids"] == [digest]
    assert "delivery_outcome" not in receipt


def test_explicit_wait_reuses_shared_gate_and_preserves_retire_receipt(case, monkeypatch):
    request = _request(case, case.events)
    held = cancel.acquire_run_lock(str(case.data / 'run.lock'))
    assert held is not None
    observed = []
    monkeypatch.setattr(cancel, 'code_stamp', lambda: 123)
    def wait(path, **kwargs):
        observed.append((path, kwargs))
        os.close(held)
        return cancel.acquire_run_lock(path)
    monkeypatch.setattr(cancel, 'wait_run_lock', wait)
    result = cancel.apply(case.root, request, wait_seconds=20)
    assert result['delivery_outcome'] == 'unknown'
    assert observed == [(str(case.data / 'run.lock'), {
        'wait_s': 20, 'expected_code_stamp': 123,
        'marker_path': str(case.data / 'update_in_progress.marker')})]


@pytest.mark.parametrize('marker', [None, 'restore_pending.json'])
def test_explicit_wait_timeout_or_restore_never_writes(case, monkeypatch, marker):
    request = _request(case, case.events)
    held = cancel.acquire_run_lock(str(case.data / 'run.lock'))
    assert held is not None
    before = _snapshot(case.led.db)
    def wait(path, **kwargs):
        if marker:
            os.close(held)
            (case.data / marker).write_text('{}')
            return cancel.acquire_run_lock(path)
        return None
    monkeypatch.setattr(cancel, 'wait_run_lock', wait)
    try:
        with pytest.raises(ValueError, match='lifecycle_operation_pending' if marker else 'operation_lock_held'):
            cancel.apply(case.root, request, wait_seconds=20)
        assert _snapshot(case.led.db) == before
        fd = cancel.acquire_run_lock(str(case.data / 'update.lock'))
        assert fd is not None
        os.close(fd)
    finally:
        if marker is None:
            os.close(held)


@pytest.mark.parametrize('value', [-1, 601, True, 1.0, None])
def test_invalid_wait_budget_is_rejected_without_writing(case, value):
    before = _snapshot(case.led.db)
    with pytest.raises(ValueError, match='bad_wait_seconds'):
        cancel.apply(case.root, _request(case, case.events), wait_seconds=value)
    assert _snapshot(case.led.db) == before

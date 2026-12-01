"""Restore-time delivery reconciliation — journal vs restored DB.

A DB restore rewinds card/render/attempt rows while external effects
(sent cards, journaled phases, spec files) persist. Before senders may
resume, the independent delivery journal is compared against the
restored DB: verified delivered effects stay delivered without a
duplicate, provable not_sent resumes, and anything unverifiable is
held fail-closed. All fixtures are synthetic; no real services.
"""
from __future__ import annotations

import notify_card_resolve

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import notify_cards
import notify_card_maintenance
import notify_spool
import notify_reconcile
import notify_transport
import notify_part_receipts

from adapters.common import envelopes, journal, registry
from notify_reconcile_testkit import CFG, NOW, _journal_claim, _journal_result, world
from notify_testkit import pinned_clock

__all__ = ["CFG", "pinned_clock", "world"]
pytestmark = pytest.mark.usefixtures("pinned_clock", "v1_thread_bodies")


def _attempt_row(led, aid, delivery_id, state="granted"):
    led.db.execute(
        """INSERT INTO notification_delivery_attempts(
             attempt_id,delivery_id,begin_command_id,state,
             error_code,worker_id,created_at,finished_at)
           VALUES(?,?,?,?,NULL,'w1',?,NULL)""",
        (aid, delivery_id, str(__import__("uuid").uuid4()), state, NOW))
    led.db.commit()


# ---------- marker ----------

def test_restore_pending_marker_blocks_begins(world):
    world.seed()
    world.dispatch()
    spec = world.spec(world.render()["delivery_id"])
    notify_spool.mark_restored(str(world.data), backup_path="b.db",
                               by="test")
    req = envelopes.transport_begin(
        {"attempt_id": registry.new_attempt_id(), "worker_id": "w" + "0" * 15,
         "spec": spec, "payload_hash": envelopes.payload_hash(spec)})
    out = notify_transport.apply_transport_begin(world.led, req, CFG)
    assert out["granted"] is False
    assert out["error"] == "denied_restore_pending"
    # no attempt row minted — a restore denial is not a send attempt
    assert world.led.db.execute(
        "SELECT COUNT(*) c FROM notification_delivery_attempts"
        ).fetchone()["c"] == 0
    # spec file survives — post-reconcile the same render can grant
    assert (world.data / "discord_render"
            / (spec["delivery_id"] + ".json")).exists()


@pytest.mark.parametrize("prior_grant", [False, True])
def test_delivery_hold_blocks_begin_without_changing_saved_evidence(world, prior_grant):
    import sqlite3

    world.seed()
    before_dispatch = sqlite3.connect(":memory:")
    try:
        world.led.db.backup(before_dispatch)
        world.dispatch()
        delivery_id = world.render()["delivery_id"]
        spec = world.spec(delivery_id)
        req = envelopes.transport_begin(
            {"attempt_id": registry.new_attempt_id(), "worker_id": "w" + "0" * 15,
             "spec": spec, "payload_hash": envelopes.payload_hash(spec)})
        if prior_grant:
            assert notify_transport.apply_transport_begin(world.led, req, CFG)["granted"]
        else:
            before_dispatch.backup(world.led.db)
    finally:
        before_dispatch.close()

    with world.led.db:
        world.led.db.execute(
            "INSERT INTO notification_restore_holds(delivery_id, reason, held_at) VALUES(?,?,?)",
            (delivery_id, "synthetic", NOW))
    reply = notify_transport.apply_transport_begin(world.led, req, CFG)
    assert not reply["granted"] and reply["error"] == "denied_restore_hold"
    assert world.led.db.execute("SELECT COUNT(*) FROM notification_delivery_attempts").fetchone()[0] == int(prior_grant)
    assert (world.data / "discord_render" / (delivery_id + ".json")).is_file()
    if prior_grant:
        with world.led.db:
            world.led.db.execute("UPDATE notification_restore_holds SET released_at=?", (NOW + 1,))
        assert notify_transport.apply_transport_begin(world.led, req, CFG)["granted"]


@pytest.mark.parametrize("spec_lost", [True, False])
def test_commands_only_recover_republishes_under_hold_then_grants_follow_reconcile(
        world, spec_lost):
    """commands_only runs recover before reconcile: whether the spec file
    survived the restore or recover republished it first, every grant
    stays held until reconcile clears the marker — the worker.tick reach
    is reconcile -> 印解除 -> existing spec, for both spec states."""
    world.seed()
    world.dispatch()
    delivery_id = world.render()["delivery_id"]
    spec_path = world.data / "discord_render" / (delivery_id + ".json")
    spec = json.loads(spec_path.read_text())
    if spec_lost:
        spec_path.unlink()
    notify_spool.mark_restored(str(world.data), backup_path="b.db", by="test")
    # cmd_recover republishes the missing spec BEFORE the reconcile runs
    fixed = notify_spool.recover(world.led, CFG, {})
    assert fixed["republished"] == (1 if spec_lost else 0)
    assert spec_path.exists()

    def begin():
        return notify_transport.apply_transport_begin(world.led,
            envelopes.transport_begin(
                {"attempt_id": registry.new_attempt_id(),
                 "worker_id": "w" + "0" * 15, "spec": spec,
                 "payload_hash": envelopes.payload_hash(spec)}), CFG)

    held = begin()
    assert held["granted"] is False and held["error"] == "denied_restore_pending"
    notify_reconcile.reconcile_after_restore(world.led, CFG)
    assert notify_spool.restore_pending(str(world.data)) is None
    # the spec on disk is the same bytes the worker would claim
    assert json.loads(spec_path.read_text()) == spec
    assert begin()["granted"]


def test_flags_publish_restore_pending(world):
    notify_spool.mark_restored(str(world.data), by="test")
    notify_spool.publish_flags(CFG, str(world.data))
    flags = json.loads(
        (world.data / "flags" / "notify.json").read_text())
    assert flags["restore_pending"] is True
    notify_reconcile.reconcile_after_restore(world.led, CFG)
    notify_spool.publish_flags(CFG, str(world.data))
    flags = json.loads(
        (world.data / "flags" / "notify.json").read_text())
    assert flags["restore_pending"] is False


@pytest.mark.parametrize("raw", [b"{broken", b"[]", b"{}", b'[{"x":' * 1200],
                         ids=["syntax", "array", "empty", "recursive"])
def test_invalid_restore_marker_keeps_writers_and_senders_held(world, raw):
    path = world.data / notify_spool.RESTORE_MARKER
    path.write_bytes(raw)
    assert notify_spool.restore_pending(str(world.data)) is not None
    assert notify_spool.restore_awaiting_consent(str(world.data)) is not None
    with pytest.raises(ValueError, match="restore_marker_unreadable"):
        notify_reconcile.reconcile_after_restore(world.led, CFG)
    assert path.read_bytes() == raw


def test_unreadable_restore_marker_is_not_absent(world):
    path = world.data / notify_spool.RESTORE_MARKER
    path.mkdir()
    assert notify_spool.restore_pending(str(world.data)) is not None
    assert notify_spool.restore_awaiting_consent(str(world.data)) is not None


@pytest.mark.parametrize("raw", [b"[]", b"null", b"1", b"[" * 1200, b"\xff"],
                         ids=["array", "null", "number", "recursive", "encoding"])
def test_flags_repaired_after_invalid_json_shape(world, raw):
    path = world.data / "flags" / "notify.json"
    path.write_bytes(raw)
    assert notify_spool.publish_flags(CFG, str(world.data)) is True
    flags = json.loads(path.read_bytes())
    assert flags["interactive"] is True
    assert notify_spool.publish_flags(CFG, str(world.data)) is False


def test_unreadable_journal_keeps_restore_hold(world):
    notify_spool.mark_restored(str(world.data))
    (world.data / "discord_state" / "journal-w1.jsonl").mkdir()
    with pytest.raises(OSError):
        notify_reconcile.reconcile_after_restore(world.led, CFG)
    assert notify_spool.restore_pending(str(world.data)) is not None


def test_unattributed_corrupt_journal_cannot_release_restore(world):
    notify_spool.mark_restored(str(world.data))
    (world.data / "discord_state" / "journal-w1.jsonl").write_text("{broken\n")
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    assert rep["journal_incomplete"] is True
    assert notify_spool.restore_pending(str(world.data)) is not None


def test_corrupt_part_journal_does_not_prove_non_delivery(world):
    world.seed()
    world.dispatch()
    render = world.render()
    aid = f"p:{render['delivery_id'].replace('-', '')}:body:0001"
    state = world.data / "discord_state"
    journal.append(str(state), "w1", {
        "phase": "begin", "attempt_id": aid, "part_id": "body:0001",
        "delivery_id": render["delivery_id"]})
    with (state / "journal-w1.jsonl").open("a") as stream:
        stream.write("{broken\n")
    notify_spool.mark_restored(str(world.data))
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    row = next(v for v in rep["verdicts"] if v["attempt_id"] == aid)
    assert row["verdict"] == "held"
    assert notify_spool.restore_pending(str(world.data)) is not None


def test_unknown_part_catches_up_from_a_journaled_factual_result(world):
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    part = next(p for p in spec["parts"]["manifest"] if p["kind"] == "body_part")
    claim = {"attempt_id": "a" * 16, "worker_id": "b" * 16,
             "spec": spec, "payload_hash": render["payload_hash"]}
    envelope = envelopes.part_receipt(
        claim, part, "delivered", remote_id="synthetic-known-body")
    with world.led.db:
        world.led.db.execute(
            "UPDATE notification_render_parts SET state='unknown' "
            "WHERE delivery_id=? AND part_id=?",
            (render["delivery_id"], part["part_id"]))
    journal.append(str(world.data / "discord_state"), "w1", {
        "attempt_id": envelope["attempt_id"], "delivery_id": render["delivery_id"],
        "part_id": part["part_id"], "phase": "result", "result": "delivered",
        "remote_id": "synthetic-known-body", "receipt_envelope": envelope})
    notify_spool.mark_restored(str(world.data))
    report = notify_reconcile.reconcile_after_restore(world.led, CFG)
    verdict = next(v for v in report["verdicts"]
                   if v["attempt_id"] == envelope["attempt_id"])
    assert verdict["verdict"] == "settled" and verdict["detail"] == "delivered"
    row = world.led.db.execute(
        "SELECT state,remote_id FROM notification_render_parts "
        "WHERE delivery_id=? AND part_id=?",
        (render["delivery_id"], part["part_id"])).fetchone()
    assert tuple(row) == ("delivered", "synthetic-known-body")
    assert not report["held"]


def _conflicting_part_journal(state, render, part):
    """Two contradictory factual rows for one part attempt."""
    paid = f"p:{render['delivery_id'].replace('-', '')}:{part['part_id']}"
    journal.append(state, "w1", {
        "attempt_id": paid, "delivery_id": render["delivery_id"],
        "part_id": part["part_id"], "phase": "result", "result": "delivered",
        "remote_id": "synthetic-body-1"})
    journal.append(state, "w1", {
        "attempt_id": paid, "delivery_id": render["delivery_id"],
        "part_id": part["part_id"], "phase": "result", "result": "not_sent",
        "error_code": "send_failed"})
    return paid


def test_parent_settlement_keeps_part_journal_conflict_held(world):
    """A factual parent-card settlement is no evidence for an independent
    body part: the part's journal_conflict hold must survive it."""
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    # the card attempt began before the crash: its durable row exists and
    # the worker journaled claimed/begin, but no result yet
    claim = {"attempt_id": registry.new_attempt_id(), "worker_id": "b" * 16,
             "spec": spec, "payload_hash": render["payload_hash"]}
    assert notify_transport.apply_transport_begin(
        world.led, envelopes.transport_begin(claim), CFG)["granted"]
    aid = claim["attempt_id"]
    journal.append(state, "w1", {
        "phase": "claimed", "attempt_id": aid,
        "delivery_id": spec["delivery_id"],
        "render_rev": spec["render_rev"], "op": spec["op"]})
    journal.append(state, "w1", {
        "phase": "begin", "attempt_id": aid,
        "delivery_id": spec["delivery_id"],
        "begin_envelope": envelopes.transport_begin(claim),
        "receipt_envelope": envelopes.transport_receipt(claim, "unknown")})
    journal.append(state, "w1", {
        "phase": "started", "attempt_id": aid,
        "delivery_id": spec["delivery_id"]})
    part = next(p for p in spec["parts"]["manifest"] if p["kind"] == "body_part")
    paid = _conflicting_part_journal(state, render, part)
    notify_spool.mark_restored(str(world.data))
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    part_holds = [h for h in world.holds() if h["attempt_id"] == paid]
    assert len(part_holds) == 1 and part_holds[0]["reason"] == "journal_conflict"
    assert part_holds[0]["released_at"] is None

    # the card's own consistent result surfaces on a later tick; settling
    # the parent must leave the part hold untouched
    _journal_result(state, "w1", aid, render["delivery_id"],
                    "delivered", message_id="synthetic-parent")
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    card_verdict = next(v for v in rep["verdicts"] if v["attempt_id"] == aid)
    assert card_verdict["verdict"] == "settled", card_verdict
    part_holds = [h for h in world.holds() if h["attempt_id"] == paid]
    assert len(part_holds) == 1 and part_holds[0]["released_at"] is None


def test_part_confirmed_receipt_releases_only_its_own_hold(world):
    """Part-confirmed evidence releases exactly that part's hold — an
    'unknown' outcome proves nothing and releases nothing."""
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    part = next(p for p in spec["parts"]["manifest"] if p["kind"] == "body_part")
    paid = _conflicting_part_journal(state, render, part)
    notify_spool.mark_restored(str(world.data))
    notify_reconcile.reconcile_after_restore(world.led, CFG)
    assert any(h["attempt_id"] == paid and h["released_at"] is None
               for h in world.holds())

    claim = {"attempt_id": "a" * 16, "worker_id": "b" * 16,
             "spec": spec, "payload_hash": render["payload_hash"]}
    env = envelopes.part_receipt(claim, part, "unknown")
    out = notify_part_receipts.apply_part_receipt(world.led, env, CFG)
    assert out.get("applied") in (True, False)
    assert any(h["attempt_id"] == paid and h["released_at"] is None
               for h in world.holds())

    env = envelopes.part_receipt(claim, part, "delivered",
                                 remote_id="synthetic-body-1")
    out = notify_part_receipts.apply_part_receipt(world.led, env, CFG)
    assert out.get("applied") is True
    part_holds = [h for h in world.holds() if h["attempt_id"] == paid]
    assert all(h["released_at"] is not None for h in part_holds)


def test_tainted_journal_rerun_alerts_once(world):
    """U03-F06: a tainted journal keeps the restore marker, so reconcile
    re-runs every tick; the held-scope notice must not repeat for holds
    it already announced."""
    world.seed()
    world.dispatch()
    render = world.render()
    aid = f"p:{render['delivery_id'].replace('-', '')}:body:0001"
    state = world.data / "discord_state"
    journal.append(str(state), "w1", {
        "phase": "begin", "attempt_id": aid, "part_id": "body:0001",
        "delivery_id": render["delivery_id"]})
    with (state / "journal-w1.jsonl").open("a") as stream:
        stream.write("{broken\n")
    notify_spool.mark_restored(str(world.data))
    for _ in range(3):
        rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
        assert rep["held"]
        assert notify_spool.restore_pending(str(world.data)) is not None
    assert world.led.db.execute(
        "SELECT COUNT(*) FROM notify_outbox WHERE kind='update_notice'"
    ).fetchone()[0] == 1


# ---------- reconcile: delivered effect lost by restore ----------

def test_lost_delivered_attempt_holds_scope(world):
    """Backup predates the send; journal proves it delivered. The
    restored queued render must be held, the pending outbox event
    quarantined, and no re-send may occur."""
    world.seed()
    eid = world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    _journal_result(state, "w1", aid, render["delivery_id"],
                    "delivered", message_id="999001")
    world.led.db.execute("UPDATE notify_outbox SET progress='{\"next\":1}'"
                         " WHERE event_id=?", (eid,))
    world.led.db.commit()
    notify_spool.mark_restored(str(world.data), backup_path="b.db")

    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    verdict = {v["attempt_id"]: v for v in rep["verdicts"]}[aid]
    assert verdict["verdict"] == "held"
    assert verdict["detail"] == "attempt_lost:delivered"
    assert json.loads(world.led.db.execute(
        "SELECT progress FROM notify_outbox WHERE event_id=?",
        (eid,)).fetchone()[0]) == {"next": 1, "hold_reason": "restore_hold"}
    # render held, card unknown, outbox event quarantined
    assert world.render()["state"] == "held"
    assert world.card()["delivery_state"] == "delivery_unknown"
    st = world.led.db.execute(
        "SELECT state,next_try FROM notify_outbox WHERE event_id=?",
        (eid,)).fetchone()
    assert st["state"] == "failed" and st["next_try"] is None
    assert world.holds()
    # marker cleared only after the receipt was written
    assert notify_spool.restore_pending(str(world.data)) is None
    receipt = json.loads(
        (world.data / "restore_reconcile.json").read_text())
    assert receipt["held"]
    # a begin against the held render is denied — no send possible
    req = envelopes.transport_begin(
        {"attempt_id": registry.new_attempt_id(), "worker_id": "w" + "0" * 15,
         "spec": spec, "payload_hash": envelopes.payload_hash(spec)})
    out = notify_transport.apply_transport_begin(world.led, req, CFG)
    assert out["granted"] is False


def test_unlinked_lost_delivery_holds_pending_interactive_with_reason(world):
    """Spec file gone: every pending interactive intent is held with a
    stable reason while its receipt keys survive."""
    world.seed()
    eid = world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    _journal_result(state, "w1", aid, render["delivery_id"],
                    "delivered", message_id="999001")
    (world.data / "discord_render" / (render["delivery_id"] + ".json")).unlink()
    world.led.db.execute("UPDATE notify_outbox SET progress='{\"next\":1}'"
                         " WHERE event_id=?", (eid,))
    world.led.db.commit()
    notify_spool.mark_restored(str(world.data))
    notify_reconcile.reconcile_after_restore(world.led, CFG)
    row = world.led.db.execute(
        "SELECT state,progress FROM notify_outbox WHERE event_id=?",
        (eid,)).fetchone()
    assert row["state"] == "failed"
    assert json.loads(row["progress"]) == {"next": 1,
                                           "hold_reason": "restore_unlinked"}


def test_rebind_delivered_releases_hold(world):
    """Operator verifies the remote receipt and rebinds the card —
    delivered stays delivered, hold releases, nothing resends."""
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    _journal_result(state, "w1", aid, render["delivery_id"],
                    "delivered", message_id="999001")
    notify_spool.mark_restored(str(world.data))
    notify_reconcile.reconcile_after_restore(world.led, CFG)

    req = {"version": 1, "cmd": "ops.card_resolve",
           "command_id": str(__import__("uuid").uuid4()),
           "actor": "op-user", "human_confirmed": True,
           "reason": "remote message confirmed on channel",
           "delivery_id": render["delivery_id"],
           "attempt_id": aid,
           "result": "mark_delivered",
           "profile": "mcs", "application_id": "1", "guild_id": "7",
           "channel_id": "42", "message_id": "999001",
           "evidence": {"method": "remote_receipt", "ref": "msg:999001"}}
    out = notify_card_resolve.apply_card_resolve(world.led, req, CFG)
    assert out["outcome"] == "applied"
    card = world.card()
    assert card["delivery_state"] == "delivered"
    assert card["message_id"] == "999001"
    assert all(h["released_at"] is not None for h in world.holds())


def test_rebind_delivered_completes_only_its_coverage_and_waits_for_siblings(world):
    world.seed()
    eid = world.dispatch()  # one intent fans out into two independent cards
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    _journal_result(state, "w1", aid, render["delivery_id"],
                    "delivered", message_id="synthetic-rebound")
    notify_spool.mark_restored(str(world.data))
    notify_reconcile.reconcile_after_restore(world.led, CFG)
    req = {"version": 1, "cmd": "ops.card_resolve",
           "command_id": str(__import__("uuid").uuid4()),
           "actor": "op-user", "human_confirmed": True,
           "reason": "合成の配送済みカード確認",
           "delivery_id": render["delivery_id"], "attempt_id": aid,
           "result": "mark_delivered", **CFG["notify"]["discord"],
           "message_id": "synthetic-rebound",
           "evidence": {"method": "synthetic", "ref": "synthetic-card"}}
    assert notify_card_resolve.apply_card_resolve(world.led, req, CFG)["outcome"] == "applied"
    coverage = world.led.db.execute(
        "SELECT card_id,state FROM notification_intent_cards WHERE event_id=?",
        (eid,)).fetchall()
    assert len(coverage) == 2
    assert {r["card_id"]: r["state"] for r in coverage} == {
        render["card_id"]: "delivered", 3 - render["card_id"]: "pending"}
    outbox = world.led.db.execute(
        "SELECT state FROM notify_outbox WHERE event_id=?", (eid,)).fetchone()
    assert outbox["state"] != "accepted"
    card_part = world.led.db.execute(
        "SELECT state,remote_id FROM notification_render_parts "
        "WHERE delivery_id=? AND part_id='card'", (render["delivery_id"],)).fetchone()
    assert tuple(card_part) == ("delivered", "synthetic-rebound")
    sibling = dict(world.led.db.execute(
        "SELECT * FROM notification_renders WHERE card_id!=?",
        (render["card_id"],)).fetchone())
    claim = {"attempt_id": registry.new_attempt_id(), "worker_id": "b" * 16,
             "spec": world.spec(sibling["delivery_id"]),
             "payload_hash": sibling["payload_hash"]}
    assert notify_transport.apply_transport_begin(
        world.led, envelopes.transport_begin(claim), CFG)["granted"]
    assert notify_transport.apply_transport_receipt(
        world.led, envelopes.transport_receipt(
            claim, "delivered", message_id="synthetic-sibling"), CFG)["applied"]
    assert world.led.db.execute(
        "SELECT state FROM notify_outbox WHERE event_id=?", (eid,)).fetchone()[0] == "accepted"


@pytest.mark.parametrize("result", ["mark_delivered", "mark_not_sent"])
def test_rebind_never_revives_a_revoked_card(world, result):
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    aid = _journal_claim(str(world.data / "discord_state"), "w1", spec)
    _journal_result(str(world.data / "discord_state"), "w1", aid,
                    render["delivery_id"], "unknown")
    notify_spool.mark_restored(str(world.data))
    notify_reconcile.reconcile_after_restore(world.led, CFG)
    with world.led.db:
        notify_card_maintenance.revoke_card(world.led.db, render["card_id"], NOW)
    req = {"version": 1, "cmd": "ops.card_resolve",
           "command_id": str(__import__("uuid").uuid4()),
           "actor": "op-user", "human_confirmed": True,
           "reason": "合成の配送結果確認", "delivery_id": render["delivery_id"],
           "attempt_id": aid, "result": result, **CFG["notify"]["discord"],
           "message_id": "synthetic-rebound",
           "evidence": {"method": "synthetic", "ref": "synthetic-card",
                        "worker_stopped": True, "proof": "remote_absent"}}
    assert notify_card_resolve.apply_card_resolve(world.led, req, CFG)["outcome"] == "applied"
    assert world.card(render["card_id"])["delivery_state"] == "revoked"


@pytest.mark.parametrize(("mutation", "error"), [
    ({"attempt_id": "f" * 16}, "attempt_mismatch"),
    ({"message_id": "synthetic-wrong-message"}, "message_id_mismatch"),
    ({"result": "mark_not_sent"}, "journal_contradicts_proof"),
])
def test_rebind_checks_the_held_attempt_and_its_journal_witness(world, mutation, error):
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    _journal_result(state, "w1", aid, render["delivery_id"],
                    "delivered", message_id="synthetic-known-message")
    notify_spool.mark_restored(str(world.data))
    notify_reconcile.reconcile_after_restore(world.led, CFG)
    req = {"version": 1, "cmd": "ops.card_resolve",
           "command_id": str(__import__("uuid").uuid4()),
           "actor": "op-user", "human_confirmed": True,
           "reason": "合成の配送確認", "delivery_id": render["delivery_id"],
           "attempt_id": aid, "result": "mark_delivered",
           "message_id": "synthetic-known-message", **CFG["notify"]["discord"],
           "evidence": {"method": "synthetic", "ref": "synthetic-card",
                        "worker_stopped": True, "proof": "remote_absent"},
           **mutation}
    out = notify_card_resolve.apply_card_resolve(world.led, req, CFG)
    assert out["outcome"] == "rejected" and out["error"] == error
    assert world.card(render["card_id"])["message_id"] is None
    assert all(h["released_at"] is None for h in world.holds())


@pytest.mark.parametrize("scope_json", [
    'synthetic-deep',
    '[]', '"synthetic"', 'null', '{"transport":[]}', '{"transport":{}}',
], ids=["deep", "array", "string", "null", "transport-array", "transport-object"])
def test_rebind_rejects_corrupt_scope_with_a_durable_receipt(world, scope_json, recursion_limited_json):
    if scope_json == 'synthetic-deep':
        depth = 10000  # Python 3.13's C decoder has a separate stack limit.
        scope_json = '{"profile":' + '[' * depth + '0' + ']' * depth + '}'
    world.seed()
    world.dispatch()
    render = world.render()
    aid = _journal_claim(str(world.data / "discord_state"), "w1",
                         world.spec(render["delivery_id"]))
    _journal_result(str(world.data / "discord_state"), "w1", aid,
                    render["delivery_id"], "unknown")
    notify_spool.mark_restored(str(world.data))
    notify_reconcile.reconcile_after_restore(world.led, CFG)
    assert world.holds()
    with world.led.db:
        world.led.db.execute(
            "UPDATE notification_restore_holds SET scope_json=? "
            "WHERE delivery_id=?", (scope_json, render["delivery_id"]))
    req = {"version": 1, "cmd": "ops.card_resolve",
           "command_id": str(__import__("uuid").uuid4()),
           "actor": "op-user", "human_confirmed": True,
           "reason": "合成の破損した復旧scope確認",
           "delivery_id": render["delivery_id"], "attempt_id": aid,
           "result": "mark_delivered", **CFG["notify"]["discord"],
           "message_id": "synthetic-known-message",
           "evidence": {"method": "synthetic", "ref": "synthetic-card"}}
    receipt = notify_card_resolve.apply_card_resolve(world.led, req, CFG)
    assert (receipt["outcome"], receipt["error"]) == ("rejected", "hold_scope_corrupt")
    stored = world.led.db.execute(
        "SELECT receipt_json FROM command_receipts WHERE command_id=?",
        (req["command_id"],)).fetchone()
    assert json.loads(stored[0]) == receipt
    assert notify_card_resolve.apply_card_resolve(world.led, req, CFG) == receipt
    assert all(h["released_at"] is None for h in world.holds())
    assert world.card(render["card_id"])["message_id"] is None


@pytest.mark.parametrize("events_json", [
    'synthetic-deep', '[0]', '[-1]', '[1.5]', '[true]', '["1"]', '"x"', '{}',
    'null', '{broken',
], ids=["deep", "zero", "negative", "float", "bool", "text-id", "string",
        "object", "null", "malformed"])
def test_rebind_rejects_corrupt_hold_events_with_a_durable_receipt(
        world, events_json, recursion_limited_json):
    # runner-side twin of the plugin's hold_events_corrupt gate: a hold
    # whose quarantined event list is not exactly positive ids is never
    # partly honoured — rejected, receipted, and the hold stays
    if events_json == 'synthetic-deep':
        depth = 10000  # Python 3.13's C decoder has a separate stack limit.
        events_json = '[' * depth + '1' + ']' * depth
    world.seed()
    world.dispatch()
    render = world.render()
    aid = _journal_claim(str(world.data / "discord_state"), "w1",
                         world.spec(render["delivery_id"]))
    _journal_result(str(world.data / "discord_state"), "w1", aid,
                    render["delivery_id"], "unknown")
    notify_spool.mark_restored(str(world.data))
    notify_reconcile.reconcile_after_restore(world.led, CFG)
    assert world.holds()
    with world.led.db:
        world.led.db.execute(
            "UPDATE notification_restore_holds SET events_json=? "
            "WHERE delivery_id=?", (events_json, render["delivery_id"]))
    req = {"version": 1, "cmd": "ops.card_resolve",
           "command_id": str(__import__("uuid").uuid4()),
           "actor": "op-user", "human_confirmed": True,
           "reason": "合成の破損した復旧イベント確認",
           "delivery_id": render["delivery_id"], "attempt_id": aid,
           "result": "mark_delivered", **CFG["notify"]["discord"],
           "message_id": "synthetic-known-message",
           "evidence": {"method": "synthetic", "ref": "synthetic-card"}}
    receipt = notify_card_resolve.apply_card_resolve(world.led, req, CFG)
    assert (receipt["outcome"], receipt["error"]) == ("rejected", "hold_events_corrupt")
    stored = world.led.db.execute(
        "SELECT receipt_json FROM command_receipts WHERE command_id=?",
        (req["command_id"],)).fetchone()
    assert json.loads(stored[0]) == receipt
    assert notify_card_resolve.apply_card_resolve(world.led, req, CFG) == receipt
    assert all(h["released_at"] is None for h in world.holds())
    assert world.card(render["card_id"])["message_id"] is None


def test_lost_not_sent_attempt_resumes(world):
    """Journal proves the send never committed — the pending intent may
    redispatch without a hold."""
    world.seed()
    eid = world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    _journal_result(state, "w1", aid, render["delivery_id"],
                    "not_sent", error_code="http_403")
    notify_spool.mark_restored(str(world.data))
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    verdict = {v["attempt_id"]: v for v in rep["verdicts"]}[aid]
    assert verdict["verdict"] == "not_sent"
    assert world.render()["state"] == "queued"
    st = world.led.db.execute(
        "SELECT state FROM notify_outbox WHERE event_id=?",
        (eid,)).fetchone()
    assert st["state"] != "failed"
    assert not world.holds()


def test_lost_unknown_attempt_holds(world):
    """started without result — honestly unknown; hold, never resend."""
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    journal.append(state, "w1", {
        "phase": "started", "attempt_id": aid,
        "delivery_id": render["delivery_id"]})
    notify_spool.mark_restored(str(world.data))
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    verdict = {v["attempt_id"]: v for v in rep["verdicts"]}[aid]
    assert verdict["verdict"] == "held"
    assert world.render()["state"] == "held"


# ---------- reconcile: attempt row survives, receipt missing ----------

def test_present_attempt_catches_up_from_journal(world):
    """Restore kept the granted attempt but lost the settlement — the
    journal's factual result is re-applied via the normal receipt path."""
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    _attempt_row(world.led, aid, render["delivery_id"])
    _journal_result(state, "w1", aid, render["delivery_id"],
                    "delivered", message_id="999001")
    notify_spool.mark_restored(str(world.data))
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    verdict = {v["attempt_id"]: v for v in rep["verdicts"]}[aid]
    assert verdict["verdict"] == "settled"
    assert verdict["detail"] == "delivered"
    assert world.attempt(aid)["state"] == "delivered"
    assert world.card()["delivery_state"] == "delivered"
    assert not world.holds()


def test_present_attempt_settles_unknown_from_started(world):
    """Attempt survived granted; journal shows started without result —
    the receipt settles it honestly unknown, never resends."""
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    _attempt_row(world.led, aid, render["delivery_id"])
    journal.append(state, "w1", {
        "phase": "started", "attempt_id": aid,
        "delivery_id": render["delivery_id"]})
    notify_spool.mark_restored(str(world.data))
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    verdict = {v["attempt_id"]: v for v in rep["verdicts"]}[aid]
    assert verdict["verdict"] == "settled"
    assert verdict["detail"] == "unknown"
    assert world.attempt(aid)["state"] == "unknown"
    assert world.card()["delivery_state"] == "delivery_unknown"


def test_present_attempt_pre_http_settles_not_sent(world):
    """Attempt survived granted; journal proves HTTP never began —
    settle not_sent so the card may re-issue."""
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    _attempt_row(world.led, aid, render["delivery_id"])
    notify_spool.mark_restored(str(world.data))
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    verdict = {v["attempt_id"]: v for v in rep["verdicts"]}[aid]
    assert verdict["verdict"] == "settled"
    assert verdict["detail"] == "not_sent"
    assert world.attempt(aid)["state"] == "not_sent"


def test_present_attempt_terminal_consistent(world):
    """DB already settled delivered with the same message — consistent,
    no-op."""
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    _attempt_row(world.led, aid, render["delivery_id"],
                 state="delivered")
    world.led.db.execute(
        "UPDATE notification_delivery_attempts SET message_id='999001'"
        " WHERE attempt_id=?", (aid,))
    world.led.db.commit()
    _journal_result(state, "w1", aid, render["delivery_id"],
                    "delivered", message_id="999001")
    notify_spool.mark_restored(str(world.data))
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    verdict = {v["attempt_id"]: v for v in rep["verdicts"]}[aid]
    assert verdict["verdict"] == "consistent"
    assert not world.holds()


def test_present_attempt_terminal_conflict_holds(world):
    """Journal and DB disagree on a terminal fact — hold, never pick a
    side silently."""
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    _attempt_row(world.led, aid, render["delivery_id"],
                 state="delivered")
    world.led.db.execute(
        "UPDATE notification_delivery_attempts SET message_id='999001'"
        " WHERE attempt_id=?", (aid,))
    world.led.db.commit()
    _journal_result(state, "w1", aid, render["delivery_id"],
                    "delivered", message_id="888002")
    notify_spool.mark_restored(str(world.data))
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    verdict = {v["attempt_id"]: v for v in rep["verdicts"]}[aid]
    assert verdict["verdict"] == "held"
    assert world.holds()


def test_journal_less_attempt_is_held(world):
    """DB claims a granted attempt the journal never saw — the journal
    may be lost; hold the scope."""
    world.seed()
    world.dispatch()
    render = world.render()
    aid = registry.new_attempt_id()
    _attempt_row(world.led, aid, render["delivery_id"])
    notify_spool.mark_restored(str(world.data))
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    verdict = {v["attempt_id"]: v for v in rep["verdicts"]}[aid]
    assert verdict["verdict"] == "held"
    assert verdict["detail"] == "unknown_attempt"
    assert world.render()["state"] == "held"


def test_tainted_journal_upgrades_pre_http(world):
    """A corrupt line inside the journal file makes 'no started row'
    unprovable — pre_http promotes to hold, not not_sent."""
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    # corrupt a line mid-file
    path = Path(state) / "journal-w1.jsonl"
    path.write_text(path.read_text() + '{broken json\n')
    journal.append(state, "w1", {
        "phase": "claimed", "attempt_id": "other",
        "delivery_id": "x"})
    notify_spool.mark_restored(str(world.data))
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    verdict = {v["attempt_id"]: v for v in rep["verdicts"]}[aid]
    assert verdict["verdict"] == "held"
    assert "journal_corrupt" in verdict["detail"]


def test_scope_mismatch_receipt_is_held(world):
    """A journal receipt envelope whose scope disagrees with the stored
    render fails _receipt_check — hold instead of applying."""
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    _attempt_row(world.led, aid, render["delivery_id"])
    # tamper the stored scope after the journal was written
    world.led.db.execute(
        "UPDATE notification_renders SET channel_id='999' "
        "WHERE delivery_id=?", (render["delivery_id"],))
    world.led.db.commit()
    _journal_result(state, "w1", aid, render["delivery_id"],
                    "delivered", message_id="999001")
    notify_spool.mark_restored(str(world.data))
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    verdict = {v["attempt_id"]: v for v in rep["verdicts"]}[aid]
    assert verdict["verdict"] == "held"
    assert verdict["detail"] == "receipt_rejected:scope_mismatch"


def test_held_card_blocks_reissue(world):
    """An active restore hold stops _issue_render from minting a new
    queued render even when drift would otherwise demand one."""
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    _journal_result(state, "w1", aid, render["delivery_id"],
                    "delivered", message_id="999001")
    notify_spool.mark_restored(str(world.data))
    notify_reconcile.reconcile_after_restore(world.led, CFG)
    # drift the card — without the hold a new render would issue
    notify_card_maintenance.sweep(world.led, CFG)
    assert world.render()["state"] == "held"


def test_reconcile_idempotent(world):
    world.seed()
    world.dispatch()
    render = world.render()
    spec = world.spec(render["delivery_id"])
    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    _journal_result(state, "w1", aid, render["delivery_id"],
                    "delivered", message_id="999001")
    notify_spool.mark_restored(str(world.data))
    rep1 = notify_reconcile.reconcile_after_restore(world.led, CFG)
    rep2 = notify_reconcile.reconcile_after_restore(world.led, CFG)
    assert rep1["verdicts"] == rep2["verdicts"]
    assert rep1["held"] == rep2["held"]
    assert len(world.holds()) == 1
    assert world.led.db.execute(
        "SELECT COUNT(*) FROM notify_outbox WHERE kind='update_notice'"
    ).fetchone()[0] == 1


@pytest.mark.parametrize("rewound_render", [False, True])
@pytest.mark.parametrize("resolve_result", ["mark_delivered", "mark_not_sent"])
def test_repeat_reconcile_preserves_exact_spec_bytes_and_unrelated_pending_intent(
        world, tmp_path, rewound_render, resolve_result):
    import sqlite3
    import uuid
    from contextlib import closing

    world.seed()
    world.led.db.execute(
        "INSERT INTO patients(project_id,patient_name,is_archived) VALUES(?,?,0)",
        (2, "患者B"))
    world.led.db.execute(
        "INSERT INTO messages(message_id,project_id,sender_name,posted_at,"
        "posted_at_ts,body_text,content_hash,body_state,parent_id) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (202, 2, "職員", "2026-09-24T08:02", int(NOW) + 202,
         "別スレッド本文", f"{202:064x}", "full", None))
    disputed_eid = world.led.outbox_add(
        "new_messages", 1, {"message_ids": [100, 101]})
    other_eid = world.led.outbox_add(
        "new_messages", 2, {"message_ids": [202]})
    world.led.db.execute(
        "UPDATE notify_outbox SET route='interactive', state='pending' "
        "WHERE event_id IN (?,?)", (disputed_eid, other_eid))
    world.led.db.commit()

    backup = tmp_path / "pre_dispatch.db"
    if rewound_render:
        with closing(sqlite3.connect(str(backup))) as dest:
            world.led.db.backup(dest)

    ev = dict(world.led.db.execute(
        "SELECT * FROM notify_outbox WHERE event_id=?",
        (disputed_eid,)).fetchone())
    notify_cards.dispatch_intent(world.led, ev, CFG, now=NOW)
    did = world.render()["delivery_id"]
    published_path = world.data / "discord_render" / f"{did}.json"
    original_bytes = published_path.read_bytes()
    spec = json.loads(original_bytes.decode("utf-8"))
    assert "transport" not in spec["delivery"]

    state = str(world.data / "discord_state")
    aid = _journal_claim(state, "w1", spec)
    if resolve_result == "mark_delivered":
        _journal_result(state, "w1", aid, did, "delivered", message_id="999001")
    else:
        journal.append(state, "w1", {
            "phase": "started", "attempt_id": aid, "delivery_id": did})

    seen = []
    for _ in range(2):
        if rewound_render:
            with closing(sqlite3.connect(str(backup))) as src:
                src.backup(world.led.db)
            assert world.led.db.execute(
                "SELECT 1 FROM notification_renders WHERE delivery_id=?",
                (did,)).fetchone() is None
        notify_spool.mark_restored(str(world.data), backup_path="b.db")
        rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
        verdict = next(v for v in rep["verdicts"] if v["attempt_id"] == aid)
        other_row = world.led.db.execute(
            "SELECT state, progress FROM notify_outbox WHERE event_id=?",
            (other_eid,)).fetchone()
        seen.append((
            verdict["spec_linked"],
            verdict["events_held"],
            verdict["spec_withdrawn"],
            other_row["state"],
            json.loads(other_row["progress"] or "{}").get("hold_reason"),
        ))
        assert not published_path.exists()
        archived_path = world.data / "restore_specs" / f"{did}.json"
        assert archived_path.read_bytes() == original_bytes

    assert seen[0] == seen[1] == (True, 1, True, "pending", None)
    dirs = notify_spool.notify_dirs(str(world.data))
    assert notify_reconcile._read_spec_bytes(dirs, did) == (original_bytes, spec)

    # Unrelated pending interactive notification still dispatches normally.
    other_ev = dict(world.led.db.execute(
        "SELECT * FROM notify_outbox WHERE event_id=?",
        (other_eid,)).fetchone())
    assert notify_cards.dispatch_intent(world.led, other_ev, CFG, now=NOW + 5)["dispatched"]

    # Human-approved resolution preserves its exact contract after repeated reconcile.
    req = {"version": 1, "cmd": "ops.card_resolve",
           "command_id": str(uuid.uuid4()),
           "actor": "op-user", "human_confirmed": True,
           "reason": "合成チャネル確認による保留解除",
           "delivery_id": did, "attempt_id": aid,
           "result": resolve_result, **CFG["notify"]["discord"],
           "evidence": {"method": "synthetic", "ref": "channel:42"}}
    if resolve_result == "mark_delivered":
        req["message_id"] = "999001"
    else:
        req["evidence"].update(worker_stopped=True, proof="remote_absent")
    out = notify_card_resolve.apply_card_resolve(world.led, req, CFG, now=NOW + 10)
    assert out["outcome"] == "applied"
    assert all(h["released_at"] is not None for h in world.holds())
    disputed_state = world.led.db.execute(
        "SELECT state FROM notify_outbox WHERE event_id=?",
        (disputed_eid,)).fetchone()["state"]
    if rewound_render:
        assert disputed_state == ("accepted" if resolve_result == "mark_delivered" else "pending")


# --- cloud sends after a restore ---------------------------------------------

CLOUD_CFG = {**CFG, "cloud_llm": {"mode": "on", "project_ids": [1]}}


def _cloud_controls(world):
    return [(row[0], json.loads(row[1])) for row in world.led.db.execute(
        "SELECT content,meta FROM artifacts WHERE kind='cloud_control' ORDER BY artifact_id")]


def test_restore_reconcile_stops_cloud_sends_before_the_marker_clears(world, monkeypatch):
    import cloud_policy
    notify_spool.mark_restored(str(world.data), backup_path="b.db", now=NOW)

    monkeypatch.setattr(cloud_policy, "pause_for_restore",
                        lambda *args: (_ for _ in ()).throw(ValueError("synthetic")))
    with pytest.raises(ValueError, match="synthetic"):
        notify_reconcile.reconcile_after_restore(world.led, CLOUD_CFG, now=NOW + 1)
    assert notify_spool.restore_pending(str(world.data)) is not None   # senders stay held
    monkeypatch.undo()

    notify_reconcile.reconcile_after_restore(world.led, CLOUD_CFG, now=NOW + 2)
    assert notify_spool.restore_pending(str(world.data)) is None
    assert _cloud_controls(world) == [("paused", {"reason": "database_restored", "restore": repr(NOW)})]
    assert cloud_policy.global_block_reason(world.led) == "paused"
    assert not world.led.db.in_transaction


def test_reconcile_owned_marker_is_not_a_database_restore(world):
    notify_spool.mark_restored(str(world.data), by="reconcile_incomplete", now=NOW)
    notify_reconcile.reconcile_after_restore(world.led, CLOUD_CFG, now=NOW + 1)
    assert _cloud_controls(world) == []


@pytest.mark.parametrize("adopted", [False, True])
def test_adopted_backup_stops_cloud_sends_once_and_keeps_its_marker(world, monkeypatch, adopted):
    import cloud_policy
    import mcs_restore
    monkeypatch.setattr(mcs_restore, "writers_resumed", lambda root: adopted)
    notify_spool.mark_restored(str(world.data), by="mcs_backup_restore", phase="awaiting_consent",
                               now=NOW, report_id="a" * 64)
    for step in (1, 2):
        rep = notify_reconcile.reconcile_after_restore(world.led, CLOUD_CFG, now=NOW + step)
        assert rep["skipped"] == "awaiting_consent"
    assert notify_spool.restore_pending(str(world.data))["phase"] == "awaiting_consent"
    assert [content for content, _ in _cloud_controls(world)] == (["paused"] if adopted else [])
    if adopted:
        cloud_policy.resume(world.led)
        notify_reconcile.reconcile_after_restore(world.led, CLOUD_CFG, now=NOW + 3)
        assert cloud_policy.global_block_reason(world.led) != "paused"


# ---------- receipt: durable hold inventory across re-runs ----------

def _stored_hold(led, events_json, reason, *, card_id=None, delivery_id=None,
                 attempt_id=None, scope=None):
    led.db.execute(
        "INSERT INTO notification_restore_holds(card_id,delivery_id,"
        "attempt_id,events_json,reason,scope_json,held_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (card_id, delivery_id, attempt_id, events_json, reason,
         json.dumps(scope or CFG["notify"]["discord"]), NOW))
    led.db.commit()
    return led.db.execute(
        "SELECT MAX(hold_id) FROM notification_restore_holds").fetchone()[0]


def _held_outbox(led, event_id, route, progress):
    led.db.execute(
        "INSERT INTO notify_outbox(event_id,kind,project_id,payload,state,"
        "attempts,next_try,route,progress,created_at,updated_at) "
        "VALUES(?,?,?,?,'failed',1,NULL,?,?,?,?)",
        (event_id, "new_messages", 1, "{}", route,
         progress if isinstance(progress, str) else json.dumps(progress),
         NOW, NOW))
    led.db.commit()


def _hold_inventory(world):
    """Two stored holds (H1: ids 11,12 — H2: id 12), parked interactive
    intents 12,13, and a quarantined text intent 14."""
    h1 = _stored_hold(world.led, "[11,12]",
                      "unknown_attempt:beyond_horizon",
                      delivery_id="d-syn-a", attempt_id="syn-a1")
    h2 = _stored_hold(world.led, "[12]", "restore_beyond_journal_horizon",
                      delivery_id="d-syn-b")
    _held_outbox(world.led, 12, "interactive", {"hold_reason": "restore_hold"})
    _held_outbox(world.led, 13, "interactive", {"hold_reason": "restore_unlinked"})
    _held_outbox(world.led, 14, "text", {"hold_reason": "restore_text_unverified"})
    return h1, h2


def test_receipt_reports_the_active_hold_inventory(world):
    """held/events_held list every unreleased hold, and active_* carry the
    durable worklist so a re-run of reconcile does not report an empty
    receipt while operators still owe releases."""
    _hold_inventory(world)
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    assert [h["attempt_id"] for h in rep["held"]] == ["syn-a1", None]
    assert rep["events_held"] == 4   # 2+1 hold-quarantined events + the parked text event
    assert [h["hold_id"] for h in rep["active_holds"]] == [1, 2]
    first = rep["active_holds"][0]
    assert (first["attempt_id"], first["delivery_id"],
            first["reason"]) == ("syn-a1", "d-syn-a",
                                 "unknown_attempt:beyond_horizon")
    assert first["scope"] == CFG["notify"]["discord"]
    assert rep["active_events_held"] == 4
    assert rep["active_holds_incomplete"] is False
    again = notify_reconcile.reconcile_after_restore(world.led, CFG)
    assert again["active_holds"] == rep["active_holds"]
    assert again["active_events_held"] == 4
    assert again["active_holds_incomplete"] is False


def test_receipt_inventory_drops_released_holds(world):
    h1, h2 = _hold_inventory(world)
    notify_reconcile.reconcile_after_restore(world.led, CFG)
    with world.led.db:
        world.led.db.execute(
            "UPDATE notification_restore_holds SET released_at=? "
            "WHERE hold_id=?", (NOW, h1))
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    assert [h["hold_id"] for h in rep["active_holds"]] == [h2]
    assert rep["active_events_held"] == 3   # {12} ∪ {12,13} ∪ {14}
    with world.led.db:
        world.led.db.execute(
            "UPDATE notification_restore_holds SET released_at=? "
            "WHERE hold_id=?", (NOW, h2))
        world.led.db.execute(
            "UPDATE notify_outbox SET state='pending',next_try=? "
            "WHERE event_id=12", (NOW,))
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    assert rep["active_holds"] == []
    assert rep["active_events_held"] == 2   # {13} ∪ {14}
    assert rep["active_holds_incomplete"] is False


def test_receipt_flags_damaged_hold_records(world):
    """A stored record the receipt cannot confirm flags the inventory
    incomplete — never silently counted as released work."""
    _stored_hold(world.led, '[11,"bad"]', "unknown_attempt:beyond_horizon",
                 delivery_id="d-syn-a", attempt_id="syn-a1")
    _stored_hold(world.led, "[12]", "restore_beyond_journal_horizon",
                 delivery_id="d-syn-b")
    _held_outbox(world.led, 13, "interactive",
                 {"hold_reason": "restore_hold"})
    _held_outbox(world.led, 14, "text",
                 {"hold_reason": "restore_text_unverified"})
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    assert len(rep["active_holds"]) == 2
    assert rep["active_events_held"] == 3   # {12} ∪ {13} ∪ {14}
    assert rep["active_holds_incomplete"] is True


def test_receipt_flags_unreadable_parked_progress_and_scope(world):
    _stored_hold(world.led, "[12]", "restore_beyond_journal_horizon",
                 delivery_id="d-syn-b", scope="not-json")
    _held_outbox(world.led, 13, "interactive", "{broken")
    _held_outbox(world.led, 14, "text",
                 {"hold_reason": "restore_text_unverified"})
    _held_outbox(world.led, 15, "text", "{broken")
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    assert len(rep["active_holds"]) == 1
    assert rep["active_holds"][0]["scope"] == {}
    assert rep["active_events_held"] == 2   # {12} ∪ {14}; 13 and 15 unreadable
    assert rep["active_holds_incomplete"] is True


def test_receipt_inventory_is_empty_on_a_clean_ledger(world):
    rep = notify_reconcile.reconcile_after_restore(world.led, CFG)
    assert rep["active_holds"] == []
    assert rep["active_events_held"] == 0
    assert rep["active_holds_incomplete"] is False

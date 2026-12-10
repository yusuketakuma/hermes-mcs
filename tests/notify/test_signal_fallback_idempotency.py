"""Synthetic signal fallback routes retain their proven card and companion thread."""
import itertools
import json

import pytest

import notify_cards
import notify_card_maintenance
import notify_scope
import notify_spool
import notify_transport
import notify_part_receipts
from adapters.common.spec import validate
from adapters.slack.cards import validate as validate_slack
from notify_testkit import CFG, NOW, _card, _dispatch, _intent, _latest_render, _seed_thread, _signal_row, _uuid, delivered_source, led
from slack_testkit import SLACK

__all__ = ["led"]
LATE = NOW + notify_cards.SIGNAL_SOURCE_HOLD_MAX_S + 60
SERIAL = itertools.count(45000)


def _identity(render, cfg):
    return {"version": notify_scope.TRANSPORT_VERSIONS[notify_scope.active_transport(cfg)],
            **notify_scope.delivery_scope(cfg), "delivery_id": render["delivery_id"],
            "render_rev": render["render_rev"], "payload_hash": render["payload_hash"],
            "route_epoch": render["route_epoch"], "correlation": render["correlation"]}


def _begin(store, render, cfg, now=LATE):
    serial = next(SERIAL)
    attempt = f"{serial:016x}"
    result = notify_transport.apply_transport_begin(store, {
        **_identity(render, cfg), "op": "transport_begin", "command_id": _uuid(serial),
        "attempt_id": attempt, "worker_id": "bb" * 8}, cfg, now=now)
    assert result["granted"], result
    return attempt


def _part(store, render, cfg, part, remote, now=LATE):
    result = notify_part_receipts.apply_part_receipt(store, {
        **_identity(render, cfg), "op": "part_receipt", "command_id": _uuid(next(SERIAL)),
        "attempt_id": "p:" + render["delivery_id"].replace("-", "") + ":" + part,
        "part_id": part, "result": "delivered", "remote_id": remote}, cfg, now=now)
    assert result["applied"], result


def _land(store, render, cfg, *, finish=True, result="delivered", now=LATE):
    spec = json.loads(render["spec_json"])
    attempt = _begin(store, render, cfg, now)
    mid = spec["delivery"].get("message_id") or (
        f"1790000000.{next(SERIAL):06d}" if cfg is SLACK else f"synthetic-card-{next(SERIAL)}")
    receipt = notify_transport.apply_transport_receipt(store, {
        **_identity(render, cfg), "op": "transport_receipt", "command_id": _uuid(next(SERIAL)),
        "attempt_id": attempt, "result": result, "message_id": mid}, cfg, now=now)
    assert receipt["applied"], receipt
    if result != "delivered":
        return mid, None
    thread = spec["delivery"].get("thread_id") or (mid if cfg is SLACK else f"synthetic-thread-{next(SERIAL)}")
    _part(store, render, cfg, "thread", thread, now)
    if finish:
        for part in spec["parts"]["manifest"]:
            if part["kind"] == "body_part":
                _part(store, render, cfg, part["part_id"], f"synthetic-body-{next(SERIAL)}", now)
    return mid, thread


def _fallback(store, cfg):
    _seed_thread(store)
    _signal_row(store, "synthetic-transition", stype="transition_reconciliation", mids=[101])
    event = _intent(store, "signal", payload={"signal_keys": ["synthetic-transition"], "project_id": 1})
    _dispatch(store, event, cfg)
    assert _latest_render(store) is None
    assert _dispatch(store, event, cfg, now=LATE)["dispatched"]
    return _latest_render(store)


def _signal_updates(store, cfg, now):
    before = _latest_render(store)["delivery_id"]
    notify_card_maintenance.sweep(store, cfg, now=now)
    return int(_latest_render(store)["delivery_id"] != before)


@pytest.mark.parametrize("cfg", [CFG, SLACK], ids=["discord", "slack"])
@pytest.mark.parametrize("gc", [False, True], ids=["full-spec", "after-gc"])
def test_delivered_fallback_is_stable_and_updates_its_own_thread(led, cfg, gc):
    created = _fallback(led, cfg)
    mid, thread = _land(led, created, cfg)
    expires = list(led.db.execute("SELECT token,expires_at FROM notification_action_tokens ORDER BY token"))
    if gc:
        notify_card_maintenance.gc(led, cfg, now=LATE + 1)
        witness = json.loads(_latest_render(led)["spec_json"])
        assert witness == {"signal_thread_route": "card", "thread_id": None}
        assert "synthetic-transition" not in json.dumps(witness)
    for tick in (LATE + 2, LATE + 62, LATE + 122):
        assert _signal_updates(led, cfg, tick) == 0
    assert (_card(led)["message_id"], _card(led)["thread_id"]) == (mid, thread)
    assert _latest_render(led)["render_rev"] == 1
    assert list(led.db.execute("SELECT token,expires_at FROM notification_action_tokens ORDER BY token")) == expires
    with led.db:
        specs = []
        notify_cards.issue_render(led.db, 1, cfg, LATE + 180, specs, force=True)
    spec = specs[0]
    assert spec["op"] == "update" and spec["delivery"]["message_id"] == mid
    assert spec["delivery"]["thread_id"] == thread and "source_thread" not in spec["parts"]
    assert all(part.get("prior_remote_id") for part in spec["parts"]["manifest"] if part["kind"] == "body_part")
    (validate_slack if cfg is SLACK else validate)(spec)
    _land(led, _latest_render(led), cfg, now=LATE + 180)
    assert _signal_updates(led, cfg, LATE + 181) == 0


@pytest.mark.parametrize("cfg", [CFG, SLACK], ids=["discord", "slack"])
@pytest.mark.parametrize("state", ["granted", "unknown", "unfinished-parts"])
def test_fallback_never_moves_while_attempt_or_parts_are_unsettled(led, cfg, state):
    created = _fallback(led, cfg)
    if state == "granted":
        _begin(led, created, cfg)
    elif state == "unknown":
        _land(led, created, cfg, result="unknown")
    else:
        _land(led, created, cfg, finish=False)
    before = _card(led)
    delivered_source(led, card_id=2, cfg=cfg)
    assert _signal_updates(led, cfg, LATE + 60) == 0
    after = _card(led)
    assert (after["message_id"], after["thread_id"], after["desired_render_rev"]) == (
        before["message_id"], before["thread_id"], before["desired_render_rev"])


@pytest.mark.parametrize("cfg", [CFG, SLACK], ids=["discord", "slack"])
def test_available_source_moves_fallback_once_and_lost_source_falls_back_once(led, cfg):
    created = _fallback(led, cfg)
    _land(led, created, cfg)
    notify_card_maintenance.gc(led, cfg, now=LATE + 1)
    delivered_source(led, card_id=2, cfg=cfg)
    source = _card(led, 2)
    assert _signal_updates(led, cfg, LATE + 60) == 1
    moved = _latest_render(led)
    spec = json.loads(moved["spec_json"])
    assert spec["op"] == "create" and spec["parts"]["source_thread"] is True
    assert spec["delivery"]["thread_id"] == source["thread_id"]
    _land(led, moved, cfg, now=LATE + 60)
    notify_card_maintenance.gc(led, cfg, now=LATE + 61)
    assert _signal_updates(led, cfg, LATE + 62) == 0
    with led.db:
        led.db.execute("UPDATE notification_cards SET thread_state='deleted' WHERE card_id=2")
    notify_card_maintenance.sweep(led, cfg, now=LATE + 120)
    prior_revision = moved["render_rev"]
    moved = _latest_render(led)
    assert moved["render_rev"] == prior_revision + 1
    spec = json.loads(moved["spec_json"])
    assert spec["op"] == "create" and "source_thread" not in spec["parts"]
    assert "thread_id" not in spec["delivery"]
    mid, thread = _land(led, moved, cfg, now=LATE + 120)
    assert _signal_updates(led, cfg, LATE + 121) == 0
    assert (_card(led)["message_id"], _card(led)["thread_id"]) == (mid, thread)


@pytest.mark.parametrize("cfg", [CFG, SLACK], ids=["discord", "slack"])
def test_legacy_null_specs_keep_slack_own_root_and_hold_unknown_discord_route(led, cfg):
    created = _fallback(led, cfg)
    mid, thread = _land(led, created, cfg)
    with led.db:
        led.db.execute("UPDATE notification_renders SET spec_json=NULL WHERE card_id=1")
    assert _signal_updates(led, cfg, LATE + 60) == 0
    assert (_card(led)["message_id"], _card(led)["thread_id"]) == (mid, thread)
    with led.db:
        specs = []
        notify_cards.issue_render(led.db, 1, cfg, LATE + 120, specs, force=True)
    assert bool(specs) is (cfg is SLACK)


@pytest.mark.parametrize("cfg", [CFG, SLACK], ids=["discord", "slack"])
def test_failed_source_face_update_does_not_remove_proven_original_thread(led, cfg):
    created = _fallback(led, cfg)
    _land(led, created, cfg)
    delivered_source(led, card_id=2, cfg=cfg)
    source = _card(led, 2)
    with led.db:
        led.db.execute("UPDATE notification_cards SET delivery_state='update_failed' WHERE card_id=2")
    assert notify_cards.signal_thread_target(led.db, _card(led), cfg)["thread_id"] == source["thread_id"]
    assert _signal_updates(led, cfg, LATE + 60) == 1
    moved = _latest_render(led)
    _land(led, moved, cfg, now=LATE + 60)
    assert _signal_updates(led, cfg, LATE + 61) == 0
    with led.db:
        led.db.execute("UPDATE notification_render_parts SET state='unknown' WHERE part_id='thread' "
                       "AND delivery_id IN (SELECT delivery_id FROM notification_renders WHERE card_id=2)")
    assert notify_cards.signal_thread_target(led.db, _card(led), cfg) is None


@pytest.mark.parametrize("fault", ["card-receipt", "thread-receipt", "scope", "partial", "foreign", "thread-deleted", "revoked", "creation-unknown"])
def test_failed_source_update_still_requires_current_owned_delivery_proof(led, fault):
    created = _fallback(led, CFG)
    _land(led, created, CFG)
    delivered_source(led, card_id=2)
    source_render = _latest_render(led, 2)
    with led.db:
        led.db.execute("UPDATE notification_cards SET delivery_state='update_failed' WHERE card_id=2")
        if fault in ("card-receipt", "thread-receipt"):
            led.db.execute("UPDATE notification_render_parts SET remote_id='unrelated' WHERE delivery_id=? AND part_id=?",
                           (source_render["delivery_id"], "card" if fault == "card-receipt" else "thread"))
        elif fault == "scope":
            led.db.execute("UPDATE notification_renders SET channel_id='unrelated' WHERE delivery_id=?", (source_render["delivery_id"],))
        elif fault == "partial":
            led.db.execute("UPDATE messages SET body_state='partial' WHERE message_id=101")
        elif fault == "foreign":
            led.db.execute("UPDATE messages SET project_id=2 WHERE message_id=101")
        elif fault == "thread-deleted":
            led.db.execute("UPDATE notification_cards SET thread_state='deleted' WHERE card_id=2")
        elif fault == "revoked":
            led.db.execute("UPDATE notification_cards SET delivery_state='revoked' WHERE card_id=2")
        else:
            led.db.execute("UPDATE notification_render_parts SET state='unknown' WHERE delivery_id=? AND part_id='card'", (source_render["delivery_id"],))
    assert notify_cards.signal_thread_target(led.db, _card(led), CFG) is None


def test_gc_route_witness_contains_no_content_and_is_not_replayed(led):
    created = _fallback(led, CFG)
    _land(led, created, CFG)
    notify_card_maintenance.gc(led, CFG, now=LATE + 1)
    witness = json.loads(_latest_render(led)["spec_json"])
    with pytest.raises(ValueError, match="bad_schema"):
        validate(witness)
    assert notify_spool.recover(led, CFG, {"errors": []})["republished"] == 0
    assert notify_card_maintenance.gc(led, CFG, now=LATE + 2)["spec_json_cleared"] == 0
    with led.db:
        led.db.execute("UPDATE notification_renders SET spec_json=? WHERE card_id=1",
                       (json.dumps({**witness, "text": "SYNTHETIC-CONTENT-CANARY"}),))
    notify_card_maintenance.gc(led, CFG, now=LATE + 3)
    assert "SYNTHETIC-CONTENT-CANARY" not in (_latest_render(led)["spec_json"] or "")


@pytest.mark.parametrize("pending", [False, True], ids=["settled", "pending-parts"])
def test_route_move_returns_card_effect_and_keeps_caller_transaction(led, pending):
    created = _fallback(led, CFG)
    _land(led, created, CFG, finish=not pending)
    card = _card(led)
    original = dict(card)
    tokens = [tuple(row) for row in led.db.execute(
        "SELECT token,expires_at FROM notification_action_tokens ORDER BY token")]
    led.db.execute("BEGIN IMMEDIATE")
    try:
        moved, changed, wait = notify_cards._move_signal(
            led.db, card, "synthetic-new-source-thread", LATE + 10)
        assert card == original
        assert led.db.in_transaction
        if pending:
            assert not changed and wait
            assert moved == original and _card(led) == original
        else:
            assert changed and not wait
            assert moved is not card
            assert moved["message_id"] is None
            assert moved["thread_id"] == "synthetic-new-source-thread"
            assert moved["thread_state"] == "created"
            assert moved["delivery_state"] == "pending"
            persisted = _card(led)
            for key in ("message_id", "thread_id", "thread_state", "delivery_state"):
                assert persisted[key] == moved[key]
            assert all(row[0] <= LATE + 10 for row in led.db.execute(
                "SELECT expires_at FROM notification_action_tokens WHERE card_id=1"))
    finally:
        led.db.rollback()
    assert _card(led) == original
    assert [tuple(row) for row in led.db.execute(
        "SELECT token,expires_at FROM notification_action_tokens ORDER BY token")] == tokens


def test_signal_binding_distinguishes_wait_from_unchanged_route(led):
    _seed_thread(led)
    _signal_row(led, "synthetic-transition", stype="transition_reconciliation", mids=[101])
    event = _intent(led, "signal", payload={"signal_keys": ["synthetic-transition"], "project_id": 1})
    _dispatch(led, event, CFG)
    card = _card(led)
    original = dict(card)
    with led.db:
        early, changed, wait = notify_cards._bind_signal_thread(led.db, card, CFG, NOW + 1)
        assert early == original and not changed and wait
        late, changed, wait = notify_cards._bind_signal_thread(led.db, card, CFG, LATE)
        assert late == original and not changed and not wait
    assert card == original


def _unfinished_landed(store, cfg):
    """A delivered card whose only body part is still unsettled."""
    created = _fallback(store, cfg)
    _land(store, created, cfg, finish=False)
    return created


def _body_part_id(render):
    spec = json.loads(render["spec_json"])
    return next(p["part_id"] for p in spec["parts"]["manifest"] if p["kind"] == "body_part")


def _settle(store, render, cfg, **kwargs):
    """Settle every still-open body part of the render, so the card leaves in-flight."""
    spec = json.loads(render["spec_json"])
    result = None
    for part in spec["parts"]["manifest"]:
        if part["kind"] != "body_part":
            continue
        pid = part["part_id"]
        result = notify_part_receipts.apply_part_receipt(store, {
            **_identity(render, cfg), "op": "part_receipt", "command_id": _uuid(next(SERIAL)),
            "attempt_id": "p:" + render["delivery_id"].replace("-", "") + ":" + pid,
            "part_id": pid, "result": "delivered", "remote_id": f"synthetic-body-{pid}"},
            cfg, now=LATE, **kwargs)
        assert result["applied"], result
    return result


def _spy_renders(monkeypatch):
    import notify_card_renders
    calls = []
    real = notify_card_renders.issue_render

    def spy(db, card_id, cfg, now, specs, **kw):
        calls.append(card_id)
        return real(db, card_id, cfg, now, specs, **kw)

    monkeypatch.setattr(notify_card_renders, "issue_render", spy)
    return calls


def test_part_receipt_renders_successor_on_first_transition_only(led, monkeypatch):
    """The last part's first settlement renders; the same receipt resent does not."""
    calls = _spy_renders(monkeypatch)
    created = _unfinished_landed(led, CFG)
    calls.clear()                      # setup receipts may plan on their own paths
    receipt_kwargs = {}
    result = _settle(led, created, CFG, **receipt_kwargs)
    assert result["applied"], result
    first = len(calls)
    assert first == 1
    result = _settle(led, created, CFG)   # idempotent resend: applied, no new render
    assert result["applied"], result
    assert len(calls) == first


def test_part_receipt_successor_suppressed_by_caller(led, monkeypatch):
    """Restore reconcile's path never renders from a receipt."""
    calls = _spy_renders(monkeypatch)
    created = _unfinished_landed(led, CFG)
    calls.clear()
    result = _settle(led, created, CFG, issue_successor=False)
    assert result["applied"], result
    assert calls == []


def test_part_receipt_never_renders_over_a_held_part(led, monkeypatch):
    """A held part is not in flight, but it must never be replanned from a receipt."""
    calls = _spy_renders(monkeypatch)
    created = _unfinished_landed(led, CFG)
    led.db.execute("UPDATE notification_render_parts SET state='held' "
                   "WHERE delivery_id=? AND kind='thread'", (created["delivery_id"],))
    led.db.commit()
    calls.clear()
    result = _settle(led, created, CFG)
    assert result["applied"], result
    assert calls == []

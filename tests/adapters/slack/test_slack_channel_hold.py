"""Runner-driven Slack external-share hold and re-bind resume tests."""
import asyncio
from types import SimpleNamespace

import pytest

import notify_cards
import notify_delivery_health
import notify_recovery_guidance
import notify_spool
import notify_cmds as runner_cmds
from adapters.common import registry, journal
from adapters.slack.delivery import DeliveryWorker, SlackCardAdapter

from slack_testkit import (SLACK, SCOPE, _dispatch, _intent, _latest_render,
                           _mkworld, _seed_thread, isolated_slack_ledger)

led = isolated_slack_ledger


def _channel_info(client, kind):
    async def conversations_info(channel):
        if kind == "external":
            return {"ok": True, "channel": {"id": channel, "is_ext_shared": True,
                                            "is_private": True}}
        if isinstance(kind, Exception):
            raise kind
        return {"ok": True, "channel": {"id": channel, "is_private": True}}
    client.conversations_info = conversations_info


def _drain(led, root):
    result = {"errors": []}
    count = runner_cmds.drain_int_commands(led, result, SLACK, str(root))
    assert not result["errors"]
    return count


def _parts(led, delivery_id):
    return led.db.execute(
        "SELECT part_id,kind,state,error_code FROM notification_render_parts "
        "WHERE delivery_id=? ORDER BY part_id", (delivery_id,)).fetchall()


def _replacement_worker(world, kind, worker_id=None):
    client = type(world.client)()
    _channel_info(client, kind)
    sender = SlackCardAdapter(
        SimpleNamespace(client=client), team_id=SCOPE["team_id"],
        application_id=SCOPE["application_id"], channel_id=SCOPE["channel_id"],
        profile=SCOPE["profile"])
    reg = registry.Registry(world.dirs["state"], scope=SCOPE)
    worker = DeliveryWorker(sender=sender, settings=SCOPE, root=str(world.root),
                            reg=reg, worker_id=worker_id or registry.new_worker_id(),
                            log=lambda *_a, **_k: None)
    return client, sender, worker


@pytest.mark.thread_bodies
def test_external_shared_hold_resumes_same_spec_after_rebind(led):
    _seed_thread(led)
    led.db.execute("UPDATE messages SET body_text=?,content_hash=? WHERE message_id=100",
                   ("SYNTHETIC-THREAD-BODY " + "x" * 4200, "d" * 64))
    led.db.commit()
    assert _dispatch(led, _intent(led), SLACK)["dispatched"]
    world = _mkworld(led)
    _channel_info(world.client, "external")
    render = _latest_render(led)
    async def first_worker():
        assert await world.sender.bind()
        assert world.worker.acquire_scope_lock()
        try:
            await world.worker.tick()
            assert _drain(led, world.root) == 1       # begin grant
            await world.worker.tick()                  # pre-HTTP hold receipt
            assert _drain(led, world.root) >= 1        # receipt applied
            assert not world.worker._reg.is_dead(render["delivery_id"])
            before = len(list((world.root / "cmd_int").glob("*.json")))
            await world.worker.tick()
            await world.worker.tick()
            after = len(list((world.root / "cmd_int").glob("*.json")))
            assert after == before                     # no periodic re-begin
        finally:
            world.worker.release_scope_lock()
    asyncio.run(first_worker())

    row = led.db.execute("SELECT * FROM notification_renders WHERE delivery_id=?",
                         (render["delivery_id"],)).fetchone()
    assert row["state"] == "held"
    card_part = led.db.execute(
        "SELECT state,error_code FROM notification_render_parts WHERE delivery_id=? AND part_id='card'",
        (render["delivery_id"],)).fetchone()
    assert tuple(card_part) == ("held", "channel_external_shared")
    dependents = [p for p in _parts(led, render["delivery_id"]) if p["part_id"] != "card"]
    assert dependents and all(p["state"] == "held" and p["error_code"] == "channel_external_shared"
                              for p in dependents)
    assert not [c for c in world.client.calls if c[0] in ("create", "update")]
    rows = [r for rows in journal.scan(world.dirs["state"]).values() for r in rows]
    assert not any(r.get("phase") == "started" for r in rows)
    health = notify_delivery_health.health_cards(led.db, SLACK)
    assert health["operator_holds"]["channel_external_shared"] == 1
    guide = notify_recovery_guidance.recovery_guidance(
        "body_part", "slack", "channel_external_shared", "synthetic-attempt")
    assert "外部共有を解除" in guide["resume"] and "再起動" in guide["resume"]

    # A rebuilt app re-binds the same scope. Sharing is gone, so the same
    # spec file is claimed again and the runner admits the held render.
    root = world.root
    dirs = world.dirs
    client2 = type(world.client)()
    _channel_info(client2, "private")
    sender2 = SlackCardAdapter(
        SimpleNamespace(client=client2), team_id=SCOPE["team_id"],
        application_id=SCOPE["application_id"], channel_id=SCOPE["channel_id"],
        profile=SCOPE["profile"])
    reg2 = registry.Registry(dirs["state"], scope=SCOPE)
    worker2 = DeliveryWorker(sender=sender2, settings=SCOPE, root=str(root),
                             reg=reg2, worker_id=registry.new_worker_id(),
                             log=lambda *_a, **_k: None)

    async def second_worker():
        assert await sender2.bind()
        assert worker2.acquire_scope_lock()
        try:
            await worker2.reload_reconcile()
            await worker2.tick()
            assert _drain(led, root) == 1               # same begin admitted
            await worker2.tick()                         # delivered + receipt
            assert _drain(led, root) >= 1
            for _ in range(6):
                await worker2.tick()
                _drain(led, root)
        finally:
            worker2.release_scope_lock()
    asyncio.run(second_worker())

    row = led.db.execute("SELECT * FROM notification_renders WHERE delivery_id=?",
                         (render["delivery_id"],)).fetchone()
    assert row["state"] == "delivered"
    creates = [kw for kind, kw in client2.calls if kind == "create"]
    assert len([kw for kw in creates if "thread_ts" not in kw]) == 1
    parts = _parts(led, render["delivery_id"])
    assert parts and all(p["state"] == "delivered" for p in parts)
    assert row["parts_state"] == "complete"
    assert any(kind == "create" and "thread_ts" in kw for kind, kw in client2.calls)
    assert notify_delivery_health.health_cards(led.db, SLACK)["operator_holds"]["channel_external_shared"] == 0
    assert not reg2.is_dead(render["delivery_id"]) or row["state"] == "delivered"


def test_held_render_is_replaced_by_newer_content_before_resume(led):
    _seed_thread(led)
    assert _dispatch(led, _intent(led), SLACK)["dispatched"]
    world = _mkworld(led)
    _channel_info(world.client, "external")
    first = _latest_render(led)

    async def hold():
        assert await world.sender.bind()
        assert world.worker.acquire_scope_lock()
        try:
            await world.worker.tick()
            _drain(led, world.root)
            await world.worker.tick()
            _drain(led, world.root)
        finally:
            world.worker.release_scope_lock()
    asyncio.run(hold())
    assert led.db.execute("SELECT state FROM notification_renders WHERE delivery_id=?",
                          (first["delivery_id"],)).fetchone()[0] == "held"

    # New source content arrives while the first render is held. The next
    # dispatch cancels the stale held plan instead of stacking live specs.
    # Generation drift stands in for a newer source snapshot in this
    # synthetic ledger; the render machinery must replace the held plan.
    led.db.execute("UPDATE messages SET body_text=?,content_hash=? WHERE message_id=101",
                   ("続報の合成本文", "f" * 64))
    # force the runner to recompute the fingerprint branch in this small fixture
    led.db.execute("UPDATE notification_cards SET source_fp='stale' WHERE card_id=1")
    led.db.commit()
    specs = []
    with led.db:
        led.db.execute("BEGIN IMMEDIATE")
        notify_cards.issue_render(led.db, 1, SLACK, 1_790_000_000.0, specs)
    notify_spool.publish_specs(led.db, notify_spool.notify_dirs(str(world.root)), specs,
                               1_790_000_000.0)
    assert specs
    old = led.db.execute("SELECT state FROM notification_renders WHERE delivery_id=?",
                         (first["delivery_id"],)).fetchone()[0]
    latest = _latest_render(led)
    assert old == "cancelled"
    assert latest["delivery_id"] != first["delivery_id"]
    assert latest["state"] in ("queued", "held")

    # Re-bind safe: the stale cancelled spec is denied and unlinked; only the
    # newest content is posted.
    client2 = type(world.client)()
    _channel_info(client2, "private")
    sender2 = SlackCardAdapter(
        SimpleNamespace(client=client2), team_id=SCOPE["team_id"],
        application_id=SCOPE["application_id"], channel_id=SCOPE["channel_id"],
        profile=SCOPE["profile"])
    reg2 = registry.Registry(world.dirs["state"], scope=SCOPE)
    worker2 = DeliveryWorker(sender=sender2, settings=SCOPE, root=str(world.root),
                             reg=reg2, worker_id=registry.new_worker_id(),
                             log=lambda *_a, **_k: None)

    async def resume():
        assert await sender2.bind()
        assert worker2.acquire_scope_lock()
        try:
            await worker2.reload_reconcile()
            notify_spool.publish_committed(led, led.db, [], 0)  # no-op: dirs already exist
            await worker2.tick()
            _drain(led, world.root)
            await worker2.tick()
            _drain(led, world.root)
            # A second pass lets the live successor claim after the stale
            # file's final denial has been applied and unlinked.
            await worker2.tick()
            _drain(led, world.root)
            await worker2.tick()
            _drain(led, world.root)
        finally:
            worker2.release_scope_lock()
    asyncio.run(resume())

    creates = [kw for kind, kw in client2.calls if kind == "create"]
    assert len(creates) == 1
    assert latest["render_rev"] > first["render_rev"]
    assert not (world.root / "slack_render" / (first["delivery_id"] + ".json")).exists()
    assert led.db.execute("SELECT state FROM notification_renders WHERE delivery_id=?",
                          (latest["delivery_id"],)).fetchone()[0] == "delivered"


def test_update_is_held_while_shared_and_resumes_after_rebind(led):
    """An update writes new patient text, so unlike revoke it waits for an unshared re-bind."""
    _seed_thread(led)
    assert _dispatch(led, _intent(led), SLACK)["dispatched"]
    world = _mkworld(led)
    _channel_info(world.client, "private")

    async def deliver_initial():
        assert await world.sender.bind()
        assert world.worker.acquire_scope_lock()
        try:
            await world.worker.tick()
            _drain(led, world.root)
            await world.worker.tick()
            _drain(led, world.root)
        finally:
            world.worker.release_scope_lock()
    asyncio.run(deliver_initial())
    first = _latest_render(led)
    assert first["state"] == "delivered"

    # Force a newer source snapshot; the update render targets the delivered card.
    led.db.execute("UPDATE messages SET body_text=?,content_hash=? WHERE message_id=101",
                   ("更新後の合成本文", "e" * 64))
    led.db.execute("UPDATE notification_cards SET source_fp='stale' WHERE card_id=1")
    led.db.commit()
    specs = []
    with led.db:
        led.db.execute("BEGIN IMMEDIATE")
        notify_cards.issue_render(led.db, 1, SLACK, 1_790_000_000.0, specs)
    notify_spool.publish_specs(led.db, notify_spool.notify_dirs(str(world.root)), specs,
                               1_790_000_000.0)
    assert specs and specs[0]["op"] == "update"
    update = _latest_render(led)
    assert update["delivery_id"] != first["delivery_id"]

    client2 = type(world.client)()
    _channel_info(client2, "external")
    sender2 = SlackCardAdapter(
        SimpleNamespace(client=client2), team_id=SCOPE["team_id"],
        application_id=SCOPE["application_id"], channel_id=SCOPE["channel_id"],
        profile=SCOPE["profile"])
    reg2 = registry.Registry(world.dirs["state"], scope=SCOPE)
    worker2 = DeliveryWorker(sender=sender2, settings=SCOPE, root=str(world.root),
                             reg=reg2, worker_id=registry.new_worker_id(),
                             log=lambda *_a, **_k: None)

    async def hold_update():
        assert await sender2.bind()
        assert worker2.acquire_scope_lock()
        try:
            await worker2.tick()
            assert _drain(led, world.root) == 1
            await worker2.tick()
            assert _drain(led, world.root) >= 1
            before = len(list((world.root / "cmd_int").glob("*.json")))
            await worker2.tick()
            assert len(list((world.root / "cmd_int").glob("*.json"))) == before
        finally:
            worker2.release_scope_lock()
    asyncio.run(hold_update())
    assert led.db.execute("SELECT state FROM notification_renders WHERE delivery_id=?",
                          (update["delivery_id"],)).fetchone()[0] == "held"
    assert not [kw for kind, kw in client2.calls if kind == "update"]

    client3 = type(world.client)()
    _channel_info(client3, "private")
    sender3 = SlackCardAdapter(
        SimpleNamespace(client=client3), team_id=SCOPE["team_id"],
        application_id=SCOPE["application_id"], channel_id=SCOPE["channel_id"],
        profile=SCOPE["profile"])
    reg3 = registry.Registry(world.dirs["state"], scope=SCOPE)
    worker3 = DeliveryWorker(sender=sender3, settings=SCOPE, root=str(world.root),
                             reg=reg3, worker_id=registry.new_worker_id(),
                             log=lambda *_a, **_k: None)

    async def resume_update():
        assert await sender3.bind()
        assert worker3.acquire_scope_lock()
        try:
            await worker3.reload_reconcile()
            await worker3.tick()
            assert _drain(led, world.root) == 1
            await worker3.tick()
            assert _drain(led, world.root) >= 1
            for _ in range(6):
                await worker3.tick()
                _drain(led, world.root)
        finally:
            worker3.release_scope_lock()
    asyncio.run(resume_update())
    assert led.db.execute("SELECT state FROM notification_renders WHERE delivery_id=?",
                          (update["delivery_id"],)).fetchone()[0] == "delivered"
    updates = [kw for kind, kw in client3.calls if kind == "update"]
    assert len(updates) == 1


def test_revoke_passes_while_shared_to_reduce_exposure(led):
    _seed_thread(led)
    assert _dispatch(led, _intent(led), SLACK)["dispatched"]
    world = _mkworld(led)
    _channel_info(world.client, "private")

    async def deliver_initial():
        assert await world.sender.bind()
        assert world.worker.acquire_scope_lock()
        try:
            await world.worker.tick()
            _drain(led, world.root)
            await world.worker.tick()
            _drain(led, world.root)
        finally:
            world.worker.release_scope_lock()
    asyncio.run(deliver_initial())
    assert _latest_render(led)["state"] == "delivered"

    led.db.execute("UPDATE notification_cards SET delivery_state='revoked',revoked_at=?,updated_at=? "
                   "WHERE card_id=1", (1_790_000_000.0, 1_790_000_000.0))
    led.db.commit()
    specs = []
    with led.db:
        led.db.execute("BEGIN IMMEDIATE")
        notify_cards.issue_render(led.db, 1, SLACK, 1_790_000_000.0, specs, force=True)
    notify_spool.publish_specs(led.db, notify_spool.notify_dirs(str(world.root)), specs,
                               1_790_000_000.0)
    assert specs and specs[0]["op"] == "revoke"
    revoke = _latest_render(led)

    client2 = type(world.client)()
    _channel_info(client2, "external")
    sender2 = SlackCardAdapter(
        SimpleNamespace(client=client2), team_id=SCOPE["team_id"],
        application_id=SCOPE["application_id"], channel_id=SCOPE["channel_id"],
        profile=SCOPE["profile"])
    reg2 = registry.Registry(world.dirs["state"], scope=SCOPE)
    worker2 = DeliveryWorker(sender=sender2, settings=SCOPE, root=str(world.root),
                             reg=reg2, worker_id=registry.new_worker_id(),
                             log=lambda *_a, **_k: None)

    async def run_revoke():
        assert await sender2.bind()
        assert worker2.acquire_scope_lock()
        try:
            await worker2.tick()
            assert _drain(led, world.root) == 1
            await worker2.tick()
            assert _drain(led, world.root) >= 1
        finally:
            worker2.release_scope_lock()
    asyncio.run(run_revoke())
    assert led.db.execute("SELECT state FROM notification_renders WHERE delivery_id=?",
                          (revoke["delivery_id"],)).fetchone()[0] == "delivered"
    assert len([kw for kind, kw in client2.calls if kind == "delete"]) == 1


def test_external_shared_hold_resumes_attachment_file_group(led, tmp_path):
    """Attachment/file-group dependent parts resume with the same held spec."""
    from slack_testkit import _attach

    _seed_thread(led, mids=(100,))
    ids = [_attach(led, tmp_path, name=f"synthetic-hold-{index}.bin",
                   blob=f"synthetic-hold-{index}".encode())
           for index in range(2)]
    assert _dispatch(led, _intent(led), SLACK)["dispatched"]
    world = _mkworld(led)
    _channel_info(world.client, "external")
    render = _latest_render(led)

    async def hold():
        assert await world.sender.bind()
        assert world.worker.acquire_scope_lock()
        try:
            await world.worker.tick()
            assert _drain(led, world.root) == 1
            await world.worker.tick()
            assert _drain(led, world.root) >= 1
        finally:
            world.worker.release_scope_lock()
    asyncio.run(hold())

    parts = {p["part_id"]: p for p in _parts(led, render["delivery_id"])}
    attachment_ids = [f"attach:{aid:04d}" for aid, _path, _blob in ids]
    assert all(parts[part_id]["state"] == "held" and
               parts[part_id]["error_code"] == "channel_external_shared"
               for part_id in [*attachment_ids, "file_group"])
    assert not world.client.upload_calls

    client2 = type(world.client)()
    _channel_info(client2, "private")
    sender2 = SlackCardAdapter(
        SimpleNamespace(client=client2), team_id=SCOPE["team_id"],
        application_id=SCOPE["application_id"], channel_id=SCOPE["channel_id"],
        profile=SCOPE["profile"])
    reg2 = registry.Registry(world.dirs["state"], scope=SCOPE)
    worker2 = DeliveryWorker(sender=sender2, settings=SCOPE, root=str(world.root),
                             reg=reg2, worker_id=registry.new_worker_id(),
                             log=lambda *_a, **_k: None)

    async def resume():
        assert await sender2.bind()
        assert worker2.acquire_scope_lock()
        try:
            await worker2.reload_reconcile()
            for _ in range(10):
                await worker2.tick()
                _drain(led, world.root)
        finally:
            worker2.release_scope_lock()
    asyncio.run(resume())

    assert len(client2.upload_calls) == 2
    parts = {p["part_id"]: p for p in _parts(led, render["delivery_id"])}
    assert all(parts[part_id]["state"] == "delivered"
               for part_id in [*attachment_ids, "file_group"])
    row = led.db.execute("SELECT state,parts_state FROM notification_renders WHERE delivery_id=?",
                         (render["delivery_id"],)).fetchone()
    assert tuple(row) == ("delivered", "complete")
    # Once the retried hold is delivered, its stale deferred row must not keep
    # the group non-final: parts_done is recorded and the rescanning stops.
    assert reg2.parts_done(render["delivery_id"])


@pytest.mark.thread_bodies
def test_dependent_part_external_hold_resumes_after_card_already_delivered(led, tmp_path):
    """A crash after the card post must not strand thread/body/file parts on re-bind."""
    from slack_testkit import _attach
    _seed_thread(led)
    aid, _path, _blob = _attach(led, tmp_path, name="synthetic-late-hold.bin")
    led.db.execute("UPDATE messages SET body_text=?,content_hash=? WHERE message_id=100",
                   ("SYNTHETIC-THREAD-BODY " + "x" * 4200, "d" * 64))
    led.db.commit()
    assert _dispatch(led, _intent(led), SLACK)["dispatched"]
    world = _mkworld(led)
    _channel_info(world.client, "private")
    render = _latest_render(led)

    async def crash_after_card():
        assert await world.sender.bind()
        assert world.worker.acquire_scope_lock()
        try:
            await world.worker.tick()
            assert _drain(led, world.root) == 1
            async def no_parts(*_args, **_kwargs):
                raise RuntimeError("synthetic crash before dependent parts")
            world.worker._deliver_parts = no_parts
            try:
                await world.worker.tick()
            except RuntimeError:
                pass
            assert _drain(led, world.root) >= 1
        finally:
            world.worker.release_scope_lock()
    asyncio.run(crash_after_card())
    row = led.db.execute("SELECT state,parts_state FROM notification_renders WHERE delivery_id=?",
                         (render["delivery_id"],)).fetchone()
    assert tuple(row) == ("delivered", "pending")

    for kind in ("external", "private", "private"):
        client, sender, worker = _replacement_worker(world, kind)
        async def run_worker():
            assert await sender.bind()
            assert worker.acquire_scope_lock()
            try:
                await worker.reload_reconcile()
                for _ in range(8):
                    await worker.tick()
                    _drain(led, world.root)
            finally:
                worker.release_scope_lock()
        asyncio.run(run_worker())
        if kind == "external":
            parts = {p["part_id"]: p for p in _parts(led, render["delivery_id"])}
            assert parts["thread"]["state"] == "held"
            assert parts["thread"]["error_code"] == "channel_external_shared"
            bodies = [p for pid, p in parts.items() if pid.startswith("body:")]
            assert bodies and all(p["state"] == "held" and
                                  p["error_code"] == "channel_external_shared" for p in bodies)
            attachment = parts[f"attach:{aid:04d}"]
            assert (attachment["state"], attachment["error_code"]) == ("held", "channel_external_shared")
            assert notify_delivery_health.health_cards(led.db, SLACK)["operator_holds"]["channel_external_shared"] == 1

    parts = {p["part_id"]: p for p in _parts(led, render["delivery_id"])}
    assert parts["thread"]["state"] == "delivered"
    bodies = [p for pid, p in parts.items() if pid.startswith("body:")]
    assert bodies and all(p["state"] == "delivered" for p in bodies)
    assert parts[f"attach:{aid:04d}"]["state"] == "delivered"
    row = led.db.execute("SELECT state,parts_state FROM notification_renders WHERE delivery_id=?",
                         (render["delivery_id"],)).fetchone()
    assert tuple(row) == ("delivered", "complete")
    assert notify_delivery_health.health_cards(led.db, SLACK)["operator_holds"]["channel_external_shared"] == 0


def test_external_hold_skips_followup_failure_and_rearms_blocked_group(led, tmp_path, monkeypatch):
    """Post-card external hold is not a thread failure; after rebind a
    blocked group loses the stale operator-hold reason."""
    from slack_testkit import _attach

    _seed_thread(led, mids=(100,))
    ids = [_attach(led, tmp_path, name=f"synthetic-rebind-{index}.bin",
                   blob=f"synthetic-rebind-{index}".encode())
           for index in range(2)]
    assert _dispatch(led, _intent(led), SLACK)["dispatched"]
    world = _mkworld(led)
    _channel_info(world.client, "private")
    render = _latest_render(led)
    followups_before = led.db.execute(
        "SELECT COUNT(*) FROM notify_outbox WHERE kind='attachment_followup'").fetchone()[0]

    async def crash_after_card():
        assert await world.sender.bind()
        assert world.worker.acquire_scope_lock()
        try:
            await world.worker.tick()
            assert _drain(led, world.root) == 1
            async def no_parts(*_args, **_kwargs):
                raise RuntimeError("synthetic crash before dependent parts")
            world.worker._deliver_parts = no_parts
            try:
                await world.worker.tick()
            except RuntimeError:
                pass
            assert _drain(led, world.root) >= 1
        finally:
            world.worker.release_scope_lock()
    asyncio.run(crash_after_card())

    client_ext, sender_ext, worker_ext = _replacement_worker(world, "external")
    async def hold():
        assert await sender_ext.bind()
        assert worker_ext.acquire_scope_lock()
        try:
            await worker_ext.reload_reconcile()
            for _ in range(8):
                await worker_ext.tick()
                _drain(led, world.root)
        finally:
            worker_ext.release_scope_lock()
    asyncio.run(hold())

    assert led.db.execute(
        "SELECT COUNT(*) FROM notify_outbox WHERE kind='attachment_followup'").fetchone()[0] == followups_before
    card = led.db.execute("SELECT thread_state FROM notification_cards WHERE card_id=?",
                          (render["card_id"],)).fetchone()
    assert card[0] != "failed"
    assert notify_delivery_health.health_cards(led.db, SLACK)["operator_holds"]["channel_external_shared"] == 1

    client2, sender2, worker2 = _replacement_worker(world, "private")
    client2.upload_fail_at = {0}

    async def resume():
        assert await sender2.bind()
        assert worker2.acquire_scope_lock()
        try:
            await worker2.reload_reconcile()
            for _ in range(12):
                await worker2.tick()
                _drain(led, world.root)
        finally:
            worker2.release_scope_lock()
    asyncio.run(resume())

    parts = {p["part_id"]: p for p in _parts(led, render["delivery_id"])}
    attachment_ids = [f"attach:{aid:04d}" for aid, _path, _blob in ids]
    assert (parts[attachment_ids[0]]["state"], parts[attachment_ids[0]]["error_code"]) == \
        ("unknown", "timeouterror")
    assert parts[attachment_ids[1]]["state"] == "delivered"
    assert (parts["file_group"]["state"], parts["file_group"]["error_code"]) == ("pending", None)
    assert notify_delivery_health.health_cards(led.db, SLACK)["operator_holds"]["channel_external_shared"] == 0
    assert led.db.execute(
        "SELECT COUNT(*) FROM notify_outbox WHERE kind='attachment_followup'").fetchone()[0] == followups_before
    assert len(client2.upload_calls) == 1

    import mcs_util
    import notify_flush
    import notify_sender
    text_sends, interactive = [], []
    monkeypatch.setattr(notify_flush, "_config", lambda: SLACK)
    monkeypatch.setattr(mcs_util, "hermes_exe", lambda *_: "/bin/sh")
    monkeypatch.setattr(notify_sender, "target", lambda *_args, **_kw: "slack:C_SYNTHETIC")
    monkeypatch.setattr(notify_sender, "send_argv", lambda *_args, **_kw: ["hermes"])
    monkeypatch.setattr(notify_flush, "_format_event", lambda *_args: ("synthetic followup", []))
    monkeypatch.setattr(notify_sender, "send",
                        lambda *_args, **_kw: text_sends.append(1))
    monkeypatch.setattr(notify_flush, "_dispatch_interactive",
                        lambda *_args: interactive.append(1) or True)
    notify_flush.flush(led)
    assert not text_sends and not interactive


@pytest.mark.thread_bodies
def test_external_rehold_mid_resume_has_no_duplicate_parts(led, tmp_path):
    """A stop mid-resume followed by another external hold still resumes
    exactly the unsent parts after the final private re-bind."""
    from slack_testkit import _attach
    _seed_thread(led)
    attachment_ids = [_attach(led, tmp_path, name=f"synthetic-rehold-{i}.bin")[0]
                      for i in range(2)]
    led.db.execute("UPDATE messages SET body_text=?,content_hash=? WHERE message_id=100",
                   ("SYNTHETIC-THREAD-BODY " + "x" * 4200, "d" * 64))
    led.db.commit()
    assert _dispatch(led, _intent(led), SLACK)["dispatched"]
    world = _mkworld(led)
    _channel_info(world.client, "private")
    render = _latest_render(led)

    async def crash_after_card():
        assert await world.sender.bind()
        assert world.worker.acquire_scope_lock()
        try:
            await world.worker.tick()
            assert _drain(led, world.root) == 1
            async def no_parts(*_args, **_kwargs):
                raise RuntimeError("synthetic crash before dependent parts")
            world.worker._deliver_parts = no_parts
            try:
                await world.worker.tick()
            except RuntimeError:
                pass
            assert _drain(led, world.root) >= 1
        finally:
            world.worker.release_scope_lock()
    asyncio.run(crash_after_card())

    async def run_worker(sender, worker, *, expect_crash=False):
        assert await sender.bind()
        assert worker.acquire_scope_lock()
        try:
            await worker.reload_reconcile()
            try:
                for _ in range(10):
                    await worker.tick()
                    _drain(led, world.root)
            except (RuntimeError, asyncio.CancelledError):
                if not expect_crash:
                    raise
        finally:
            worker.release_scope_lock()

    client_ext, sender_ext, worker_ext = _replacement_worker(world, "external", worker_id="10")
    asyncio.run(run_worker(sender_ext, worker_ext))

    client_private, sender_private, worker_private = _replacement_worker(world, "private", worker_id="20")
    original_attempt = worker_private._attempt_part

    async def stop_after_second_body(claim, part, ctx):
        await original_attempt(claim, part, ctx)
        if part["part_id"] == "body:0002":
            raise asyncio.CancelledError("synthetic stop after second body")

    worker_private._attempt_part = stop_after_second_body
    asyncio.run(run_worker(sender_private, worker_private, expect_crash=True))
    assert len(client_private.thread_posts) == 2

    client_ext2, sender_ext2, worker_ext2 = _replacement_worker(world, "external", worker_id="30")
    asyncio.run(run_worker(sender_ext2, worker_ext2))
    parts = {p["part_id"]: p for p in _parts(led, render["delivery_id"])}
    remaining = [p for pid, p in parts.items()
                 if pid.startswith(("body:", "attach:")) and p["state"] != "delivered"]
    remaining_errors = [(p["part_id"], p["state"], p["error_code"]) for p in remaining]
    assert remaining and all(p["error_code"] == "channel_external_shared"
                             for p in remaining), remaining_errors

    client_final, sender_final, worker_final = _replacement_worker(world, "private", worker_id="40")
    asyncio.run(run_worker(sender_final, worker_final))

    clients = (client_ext, client_private, client_ext2, client_final)
    assert sum(len(client.thread_posts) for client in clients) == 4
    assert sum(len(client.upload_calls) for client in clients) == 2
    group_updates = [kw for client in clients for kind, kw in client.calls
                     if kind == "update" and "file_ids" in kw]
    assert len(group_updates) == 1
    parts = {p["part_id"]: p for p in _parts(led, render["delivery_id"])}
    bodies = [p for pid, p in parts.items() if pid.startswith("body:")]
    assert len(bodies) == 4 and all(p["state"] == "delivered" for p in bodies)
    assert all(parts[f"attach:{aid:04d}"]["state"] == "delivered" for aid in attachment_ids)
    assert parts["file_group"]["state"] == "delivered"


@pytest.mark.thread_bodies
def test_exception_after_successful_part_neither_resends_nor_blocks_followers(led, tmp_path):
    """The worker may catch an exception after a part's receipt; the proven part stays delivered."""
    _seed_thread(led)
    body = "SYNTHETIC-THREAD-BODY " + "".join(
        f"{pos:04d}-" + "x" * 95 for pos in range(0, 4200, 100))
    led.db.execute("UPDATE messages SET body_text=?,content_hash=? WHERE message_id=100",
                   (body, "d" * 64))
    led.db.commit()
    assert _dispatch(led, _intent(led), SLACK)["dispatched"]
    world = _mkworld(led)
    _channel_info(world.client, "private")
    render = _latest_render(led)

    async def crash_after_card():
        assert await world.sender.bind()
        assert world.worker.acquire_scope_lock()
        try:
            await world.worker.tick()
            assert _drain(led, world.root) == 1
            async def no_parts(*_args, **_kwargs):
                raise RuntimeError("synthetic crash before dependent parts")
            world.worker._deliver_parts = no_parts
            try:
                await world.worker.tick()
            except RuntimeError:
                pass
            assert _drain(led, world.root) >= 1
        finally:
            world.worker.release_scope_lock()
    asyncio.run(crash_after_card())

    client, sender, worker = _replacement_worker(world, "private", worker_id="10")
    original_attempt = worker._attempt_part

    async def raise_after_second_body(claim, part, ctx):
        await original_attempt(claim, part, ctx)
        if part["part_id"] == "body:0002":
            raise RuntimeError("synthetic exception after a proven body send")
    worker._attempt_part = raise_after_second_body

    async def run_worker():
        assert await sender.bind()
        assert worker.acquire_scope_lock()
        try:
            await worker.reload_reconcile()
            for _ in range(10):
                await worker.tick()
                _drain(led, world.root)
        finally:
            worker.release_scope_lock()
    asyncio.run(run_worker())

    assert len(client.thread_posts) == 4
    assert len({repr(post.get("blocks")) for post in client.thread_posts}) == 4
    parts = {p["part_id"]: p for p in _parts(led, render["delivery_id"])}
    bodies = [p for pid, p in parts.items() if pid.startswith("body:")]
    assert len(bodies) == 4 and all(p["state"] == "delivered" for p in bodies)


@pytest.mark.thread_bodies
def test_external_hold_reason_does_not_survive_later_thread_failure(led, tmp_path):
    """When the resumed thread itself fails for another reason, dependents
    keep that ordinary blocked state rather than the stale external-share hold."""
    from slack_testkit import _attach
    _seed_thread(led)
    attachment_ids = [_attach(led, tmp_path, name=f"synthetic-failed-thread-{i}.bin")[0]
                      for i in range(2)]
    led.db.execute("UPDATE messages SET body_text=?,content_hash=? WHERE message_id=100",
                   ("SYNTHETIC-THREAD-BODY " + "x" * 4200, "d" * 64))
    led.db.commit()
    assert _dispatch(led, _intent(led), SLACK)["dispatched"]
    world = _mkworld(led)
    _channel_info(world.client, "private")
    render = _latest_render(led)

    async def crash_after_card():
        assert await world.sender.bind()
        assert world.worker.acquire_scope_lock()
        try:
            await world.worker.tick()
            assert _drain(led, world.root) == 1
            async def no_parts(*_args, **_kwargs):
                raise RuntimeError("synthetic crash before dependent parts")
            world.worker._deliver_parts = no_parts
            try:
                await world.worker.tick()
            except RuntimeError:
                pass
            assert _drain(led, world.root) >= 1
        finally:
            world.worker.release_scope_lock()
    asyncio.run(crash_after_card())

    for kind in ("external", "private"):
        client, sender, worker = _replacement_worker(
            world, kind, worker_id={"external": "20", "private": "10"}[kind])
        if kind == "private":
            async def unverified(*_args, **_kwargs):
                return "thread_root_unverified"
            sender.verify_thread_root = unverified

        async def run_worker():
            assert await sender.bind()
            assert worker.acquire_scope_lock()
            try:
                await worker.reload_reconcile()
                for _ in range(8):
                    await worker.tick()
                    _drain(led, world.root)
            finally:
                worker.release_scope_lock()
        asyncio.run(run_worker())

    parts = {p["part_id"]: p for p in _parts(led, render["delivery_id"])}
    assert (parts["thread"]["state"], parts["thread"]["error_code"]) == \
        ("not_sent", "thread_root_unverified")
    bodies = [p for pid, p in parts.items() if pid.startswith("body:")]
    assert bodies and all(p["state"] == "held" and p["error_code"] is None for p in bodies)
    assert notify_delivery_health.health_cards(led.db, SLACK)["operator_holds"]["channel_external_shared"] == 0
    followups_after_failure = led.db.execute(
        "SELECT COUNT(*) FROM notify_outbox WHERE kind='attachment_followup'").fetchone()[0]

    client3, sender3, worker3 = _replacement_worker(world, "private", worker_id="30")
    async def run_normal_rebind():
        assert await sender3.bind()
        assert worker3.acquire_scope_lock()
        try:
            await worker3.reload_reconcile()
            for _ in range(8):
                await worker3.tick()
                _drain(led, world.root)
        finally:
            worker3.release_scope_lock()
    asyncio.run(run_normal_rebind())

    assert not [call for call in client3.calls if call[0] in ("create", "files_upload_v2")]
    assert worker3._reg.parts_done(render["delivery_id"])
    parts = {p["part_id"]: p for p in _parts(led, render["delivery_id"])}
    assert parts["thread"]["state"] == "not_sent"
    bodies = [p for pid, p in parts.items() if pid.startswith("body:")]
    assert bodies and all(p["state"] == "held" and p["error_code"] is None for p in bodies)
    attachments = [parts[f"attach:{aid:04d}"] for aid in attachment_ids]
    assert all(p["state"] == "held" and p["error_code"] is None for p in attachments)
    assert (parts["file_group"]["state"], parts["file_group"]["error_code"]) == ("held", None)
    assert notify_delivery_health.health_cards(led.db, SLACK)["operator_holds"]["channel_external_shared"] == 0
    assert led.db.execute(
        "SELECT COUNT(*) FROM notify_outbox WHERE kind='attachment_followup'").fetchone()[0] == followups_after_failure

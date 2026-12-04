"""Writer-side probe of held Slack attachment identities, verified by the stub worker only."""
import asyncio
import json

import notify_auto_verify
import notify_cards
from notify_testkit import NOW, _latest_render
from slack_testkit import SLACK, _granted_card
from slack_testkit import isolated_slack_ledger as led
from test_attachment_upload_identity import _held_collected, uploaded

__all__ = ["led", "uploaded"]


def _probe_receipts(led):
    return [json.loads(raw) for (raw,) in led.db.execute(
        "SELECT receipt_json FROM command_receipts WHERE json_extract(receipt_json,'$.kind')=?",
        (notify_auto_verify.PROBE_KIND,))]


def _part(led, delivery_id, part_id):
    return led.db.execute("SELECT state,remote_id,error_code FROM notification_render_parts "
                          "WHERE delivery_id=? AND part_id=?", (delivery_id, part_id)).fetchone()


def test_single_recorded_file_is_probed_then_sealed_by_the_worker_check(led, uploaded):
    world, prior, latest, held, part, _attachment_id = _held_collected(led, uploaded)
    remote = _part(led, prior["delivery_id"], part["part_id"])["remote_id"]
    counts = notify_auto_verify.run(led, SLACK, NOW + 2)
    assert counts["probe_sealed"] == 1 and counts["probe_rejected"] == 0
    sealed = _latest_render(led)
    assert sealed["delivery_id"] == latest["delivery_id"] and sealed["state"] == "queued"
    spec = json.loads(sealed["spec_json"])
    entry = next(p for p in spec["parts"]["manifest"] if p["part_id"] == held["part_id"])
    assert entry["edit_only"] is True and entry["prior_remote_id"] == remote
    assert "operator_verified" not in entry
    receipt, = _probe_receipts(led)
    assert receipt["outcome"] == "applied" and receipt["actor"] == notify_auto_verify.ACTOR
    assert receipt["parts"][0]["remote_id"] == remote
    uploads, posts = len(world.client.upload_calls), len(world.client.thread_posts)
    asyncio.run(_granted_card(world.worker, led, world.root))
    assert any(kind == "files_info" and kw.get("file") == remote for kind, kw in world.client.calls)
    row = _part(led, sealed["delivery_id"], held["part_id"])
    assert row["state"] == "delivered" and row["remote_id"] == remote
    assert len(world.client.upload_calls) == uploads and len(world.client.thread_posts) == posts
    # the worker-verified receipt is a sealed identity: the next rename is no longer held
    with led.db:
        led.db.execute("UPDATE attachments SET name='synthetic-later.bin' WHERE attachment_id=?",
                       (_attachment_id,))
        notify_cards.issue_render(led.db, 1, SLACK, NOW + 3, [], force=True)
    assert _latest_render(led)["state"] != "held"
    assert not any(notify_auto_verify.run(led, SLACK, NOW + 4).values())


def test_worker_mismatch_writes_nothing_and_the_probe_is_never_repeated(led, uploaded):
    world, prior, latest, held, part, _attachment_id = _held_collected(led, uploaded)
    remote = _part(led, prior["delivery_id"], part["part_id"])["remote_id"]
    world.client._files[remote] = {**world.client._files[remote], "sha256": "0" * 64}
    assert notify_auto_verify.run(led, SLACK, NOW + 2)["probe_sealed"] == 1
    calls_before = len(world.client.calls)
    uploads = len(world.client.upload_calls)
    asyncio.run(_granted_card(world.worker, led, world.root))
    row = _part(led, latest["delivery_id"], held["part_id"])
    assert row["state"] == "unknown" and row["error_code"] == "edit_file_unverified"
    assert not any(kw.get("file_ids") for kind, kw in world.client.calls[calls_before:]
                   if kind == "update")
    assert len(world.client.upload_calls) == uploads
    with led.db:
        notify_cards.issue_render(led.db, 1, SLACK, NOW + 3, [], force=True)
    assert not any(notify_auto_verify.run(led, SLACK, NOW + 4).values())
    assert len(_probe_receipts(led)) == 1


def test_ambiguous_or_unsafe_hold_is_left_to_the_human_attestation(led, uploaded, monkeypatch):
    _world, _prior, latest, _held, _part_entry, _attachment_id = _held_collected(led, uploaded)
    import notify_attachment_confirm
    monkeypatch.setattr(notify_attachment_confirm, "held_attachment_identity",
                        lambda db, did, pid: {"error": "remote_identity_unverified"})
    assert not any(notify_auto_verify.run(led, SLACK, NOW + 2).values())
    monkeypatch.undo()
    monkeypatch.setattr(notify_cards, "unsettled_attempt", lambda db, card_id: True)
    assert not any(notify_auto_verify.run(led, SLACK, NOW + 2).values())
    assert _latest_render(led)["state"] == "held" and not _probe_receipts(led)
    assert _latest_render(led)["delivery_id"] == latest["delivery_id"]


def test_contradicted_hold_is_left_to_a_human_without_scanning_under_the_write_lock(led, uploaded, monkeypatch):
    _world, _prior, latest, _held, _part_entry, _attachment_id = _held_collected(led, uploaded)
    db = notify_cards.connection(led)
    scans = []

    def contradicting_scan(*args, **kwargs):
        scans.append(db.in_transaction)
        rows = [{"delivery_id": latest["delivery_id"], "result": "unknown"}]
        return {"syn-attempt": {"rows": rows, "tainted": False}}, False

    monkeypatch.setattr(notify_auto_verify.notify_journal, "scan_journals", contradicting_scan)
    for tick in range(2):
        assert not any(notify_auto_verify.run(led, SLACK, NOW + 2 + tick).values())
    assert scans and not any(scans)
    assert _latest_render(led)["state"] == "held" and not _probe_receipts(led)


def _held_cards(led, tmp_path, monkeypatch, layout):
    """Delivered Slack cards whose uploads lost their sealed manifest, then held.

    ``layout`` lists (project_id, attachment count); every card is held for
    the collected upload identity of each of its files."""
    from notify_testkit import _dispatch, _intent, _seed_thread
    from slack_testkit import _attach, _mkworld, legacy_attachment_parts
    monkeypatch.setattr(notify_cards.time, "time", lambda: NOW)
    with monkeypatch.context() as legacy:
        legacy_attachment_parts(legacy)
        for pid, files in layout:
            root = pid * 100
            _seed_thread(led, pid=pid, root=root, mids=(root,))
            for n in range(files):
                _attach(led, tmp_path, mid=root, name=f"synthetic-{pid}-{n}.bin",
                        blob=f"synthetic-bytes-{pid}-{n}".encode())
            assert _dispatch(led, _intent(led, pid=pid, payload={"message_ids": [root]}), SLACK)["dispatched"]
        world = _mkworld(led)
        for _tick in range(3):  # a later card's dispatch may queue an earlier card again
            asyncio.run(_granted_card(world.worker, led, world.root))
        assert not led.db.execute("SELECT 1 FROM notification_renders WHERE state!='delivered'").fetchone()
        held = {}
        for card_id in range(1, len(layout) + 1):
            prior = _latest_render(led, card_id)
            with led.db:
                led.db.execute("UPDATE notification_renders SET spec_json=NULL WHERE delivery_id=?",
                               (prior["delivery_id"],))
                led.db.execute("UPDATE attachments SET name='attested-'||name WHERE message_id="
                               "(SELECT root_message_id FROM notification_cards WHERE card_id=?)", (card_id,))
                notify_cards.issue_render(led.db, card_id, SLACK, NOW + 1, [], force=True)
            latest = _latest_render(led, card_id)
            assert latest["delivery_id"] != prior["delivery_id"] and latest["state"] == "held"
            held[card_id] = latest["delivery_id"]
    return held


def _count_fingerprints(monkeypatch):
    import notify_render
    counted = []
    real = notify_render.source_fingerprint

    def counting(db, card, **kwargs):
        counted.append(card["card_id"])
        return real(db, card, **kwargs)

    monkeypatch.setattr(notify_render, "source_fingerprint", counting)
    return counted


def test_automatic_probe_never_computes_the_card_fingerprint(led, tmp_path, monkeypatch):
    held = _held_cards(led, tmp_path, monkeypatch, [(1, 2), (2, 1)])
    root = notify_auto_verify.notify_spool.data_root(led)
    scope = notify_auto_verify.delivery_scope(SLACK)
    db = notify_cards.connection(led)
    counted = _count_fingerprints(monkeypatch)
    counts = {"held_back": 0}
    parts, probes, _evidence = notify_auto_verify._candidates(
        db, led, root, notify_auto_verify.CARD_LIMIT, scope, counts)
    assert not parts and [delivery_id for delivery_id, _plans in probes] == [held[1], held[2]]
    assert [len(plans) for _delivery_id, plans in probes] == [2, 1]
    counts = notify_auto_verify.run(led, SLACK, NOW + 2)
    assert counts["probe_sealed"] == 2 and counts["probe_rejected"] == 0
    assert sorted(receipt["card_id"] for receipt in _probe_receipts(led)) == [1, 2]
    # the approval request (and its source fingerprint) is only built for a human
    assert counted == []


def test_journal_blocked_card_does_not_use_the_slot_of_the_next_card(led, tmp_path, monkeypatch):
    held = _held_cards(led, tmp_path, monkeypatch, [(1, 1), (2, 1)])

    def contradicting_scan(*args, **kwargs):
        rows = [{"delivery_id": held[1], "result": "unknown"}]
        return {"syn-attempt": {"rows": rows, "tainted": False}}, False

    monkeypatch.setattr(notify_auto_verify.notify_journal, "scan_journals", contradicting_scan)
    counts = notify_auto_verify.run(led, SLACK, NOW + 2, limit=1)
    assert counts["probe_sealed"] == 1
    receipt, = _probe_receipts(led)
    assert receipt["card_id"] == 2 and receipt["delivery_id"] == held[2]
    assert _latest_render(led, 1)["delivery_id"] == held[1] and _latest_render(led, 1)["state"] == "held"


def test_unreadable_earlier_probe_receipt_skips_the_card_before_planning(led, tmp_path, monkeypatch):
    held = _held_cards(led, tmp_path, monkeypatch, [(1, 1), (2, 1)])
    receipt = {"kind": notify_auto_verify.PROBE_KIND, "card_id": 1, "targets": 7}
    with led.db:
        led.db.execute("INSERT INTO command_receipts VALUES(?,?,?,?,?,?,?)",
                       ("syn-unreadable-probe", "0" * 64, None, None, "rejected",
                        json.dumps(receipt), NOW))
    import notify_attachment_confirm
    planned = []
    real = notify_attachment_confirm.held_attachment_identity

    def recording(db, delivery_id, part_id):
        planned.append(delivery_id)
        return real(db, delivery_id, part_id)

    monkeypatch.setattr(notify_attachment_confirm, "held_attachment_identity", recording)
    counts = notify_auto_verify.run(led, SLACK, NOW + 2, limit=1)
    assert counts["probe_sealed"] == 1 and counts["probe_rejected"] == 0
    assert held[1] not in planned and held[2] in planned
    assert [r["card_id"] for r in _probe_receipts(led) if r.get("actor") == notify_auto_verify.ACTOR] == [2]
    assert _latest_render(led, 1)["delivery_id"] == held[1] and _latest_render(led, 1)["state"] == "held"

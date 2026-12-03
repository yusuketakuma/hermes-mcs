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
    import notify_recovery
    monkeypatch.setattr(notify_recovery, "attachment_identity_confirm_plan",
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

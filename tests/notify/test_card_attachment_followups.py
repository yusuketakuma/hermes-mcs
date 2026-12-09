"""Only files actually covered by accepted cards reach the attachment outbox."""
import hashlib
import json

import pytest

import ledger
import notify_cards
import notify_card_maintenance
import mcs_util
import notify_parts
import notify_sender
import notify_spool
from notify_testkit import (
    NOW, _dispatch, _intent, _latest_render, _msg, _seed_thread,
)
from slack_testkit import SLACK
from common_testkit import ledger_fixture


led = ledger_fixture(data_dir=True)


@pytest.mark.parametrize("download_after", [False, True])
def test_card_attachment_scope_uses_frozen_delivered_coverage(
        led, tmp_path, monkeypatch, download_after):
    _seed_thread(led, mids=(100,))
    _msg(led, 200)
    _msg(led, 300)
    event = _intent(led, payload={"message_ids": [100, 200]})
    _dispatch(led, event)
    with led.db:
        led.db.execute(
            "UPDATE notification_intent_cards SET state=CASE "
            "WHEN card_id=(SELECT card_id FROM notification_cards "
            "WHERE root_message_id=100) THEN 'delivered' ELSE 'suppressed' END")
        # The accepted intent was sealed before this mutable row changed.
        led.db.execute("UPDATE notify_outbox SET payload=? WHERE event_id=?",
                       (json.dumps({"message_ids": [300]}), event["event_id"]))
        for mid in (100, 200, 300):
            led.db.execute(
                "INSERT INTO attachments(message_id,file_id,state,local_path) "
                "VALUES(?,?,?,?)", (mid, f"file-{mid}",
                                   "pending" if download_after else "downloaded",
                                   str(tmp_path / f"synthetic-{mid}.txt")))
        assert notify_cards.complete_intent(led.db, event["event_id"], NOW) == "accepted"
    if download_after:
        monkeypatch.setattr(ledger.time, "time", lambda: NOW + 1)
        for row in led.db.execute("SELECT * FROM attachments").fetchall():
            led.attachment_saved(row["attachment_id"], row["local_path"], 1, "synthetic")
    rows = led.db.execute(
        "SELECT payload FROM notify_outbox WHERE kind='attachment_followup'").fetchall()
    assert [json.loads(row["payload"])["message_id"] for row in rows] == [100]


def test_slack_manifest_attachment_suppresses_text_followup(led, tmp_path):
    """A file sealed into the slack card's durable part manifest is
    owned by the part pipeline — the legacy text follow-up must not
    send the same file a second time (T10)."""
    _seed_thread(led, mids=(100,))
    blob = b"synthetic-slack-file"
    f = tmp_path / "syn.bin"
    f.write_bytes(blob)
    cur = led.db.execute(
        "INSERT INTO attachments(message_id,file_id,name,local_path,"
        "bytes,sha256,state) VALUES(?,?,?,?,?,?,'downloaded')",
        (100, "file-syn", "syn.bin", str(f), len(blob),
         hashlib.sha256(blob).hexdigest()))
    aid = cur.lastrowid
    event = _intent(led, payload={"message_ids": [100]})
    assert _dispatch(led, event, SLACK)["dispatched"]
    render = _latest_render(led)
    parts = led.db.execute(
        "SELECT kind,state,attachment_id FROM notification_render_parts "
        "WHERE delivery_id=?", (render["delivery_id"],)).fetchall()
    assert any(p["kind"] == "attachment_part"
               and p["attachment_id"] == aid for p in parts)
    assert not led.db.execute(
        "SELECT 1 FROM notify_outbox WHERE kind='attachment_followup'"
    ).fetchall()


@pytest.mark.parametrize("part_state", ["pending", "unknown", "held"])
def test_retention_waits_for_unsettled_attachment_parts(led, tmp_path, monkeypatch, part_state):
    import maintenance
    _seed_thread(led, mids=(100,))
    attachments = tmp_path / "data" / "attachments"
    attachments.mkdir()
    blob = attachments / "1"
    blob.write_bytes(b"synthetic")
    led.db.execute(
        "INSERT INTO attachments(message_id,file_id,name,local_path,bytes,sha256,state,downloaded_at) "
        "VALUES(100,'synthetic','synthetic.bin',?,9,?,'downloaded',?)",
        (str(blob), hashlib.sha256(blob.read_bytes()).hexdigest(),
         NOW - maintenance.ATTACHMENT_KEEP_S - 1))
    event = _intent(led, payload={"message_ids": [100]})
    _dispatch(led, event, SLACK)
    with led.db:
        led.db.execute("UPDATE notify_outbox SET state='accepted'")
        led.db.execute("UPDATE notification_renders SET state='delivered'")
        led.db.execute("UPDATE notification_render_parts SET state=? WHERE kind='attachment_part'",
                       (part_state,))
    monkeypatch.setattr(maintenance.time, "time", lambda: NOW)
    db_path = led.db.execute("PRAGMA database_list").fetchone()[2]
    assert maintenance.prune_attachments(db_path) == 0
    assert blob.exists()
    with led.db:
        led.db.execute("UPDATE notification_render_parts SET state='delivered' WHERE kind='attachment_part'")
    assert maintenance.prune_attachments(db_path) == 1
    assert not blob.exists()


def test_retention_releases_attachment_parts_held_by_card_revocation(led, tmp_path, monkeypatch):
    import maintenance
    _seed_thread(led, mids=(100,))
    attachments = tmp_path / "data" / "attachments"
    attachments.mkdir()
    blob = attachments / "1"
    blob.write_bytes(b"synthetic")
    led.db.execute(
        "INSERT INTO attachments(message_id,file_id,name,local_path,bytes,sha256,state,downloaded_at) "
        "VALUES(100,'synthetic','synthetic.bin',?,9,?,'downloaded',?)",
        (str(blob), hashlib.sha256(blob.read_bytes()).hexdigest(),
         NOW - maintenance.ATTACHMENT_KEEP_S - 1))
    _dispatch(led, _intent(led, payload={"message_ids": [100]}), SLACK)
    with led.db:
        led.db.execute("UPDATE notify_outbox SET state='accepted'")
        led.db.execute("UPDATE notification_renders SET state='delivered'")
        card_id = led.db.execute("SELECT card_id FROM notification_renders").fetchone()[0]
        notify_card_maintenance.revoke_card(led.db, card_id, NOW)
    assert tuple(led.db.execute(
        "SELECT state,error_code FROM notification_render_parts WHERE kind='attachment_part'"
    ).fetchone()) == ("held", "card_revoked")
    monkeypatch.setattr(maintenance.time, "time", lambda: NOW)
    db_path = led.db.execute("PRAGMA database_list").fetchone()[2]
    # a revoked card's parts can never be sent: they must not pin the payload
    assert maintenance.prune_attachments(db_path) == 1
    assert not blob.exists()


# Late-file regressions drive the same runner/worker wire contracts as the
# already-downloaded Slack attachment tests. No new production helper/API.
def _late_slack_file(led, tmp_path, monkeypatch, name="synthetic.png", mid=100):
    import asyncio
    import notify_flush
    from slack_testkit import _mkworld, _granted_card

    monkeypatch.setattr(ledger.time, "time", lambda: NOW)
    cfg = {**SLACK, "notify_target": "slack:C_SYNTHETIC"}
    monkeypatch.setattr(notify_flush, "_config", lambda: cfg)
    monkeypatch.setattr(mcs_util, "hermes_exe", lambda *_: "/bin/sh")
    mids = (100,) if mid == 100 else (100, mid)
    _seed_thread(led, mids=mids)
    with led.db:
        aid = led.db.execute(
            "INSERT INTO attachments(message_id,file_id,name,state) "
            "VALUES(?,'synthetic-late',?,'pending')", (mid, name)).lastrowid
    event = _intent(led, payload={"message_ids": list(mids)})
    assert _dispatch(led, event, SLACK)["dispatched"]
    world = _mkworld(led)
    # Each source post owns a card; finish every card before adding the late file.
    for _ in range(len(mids) + 1):
        asyncio.run(_granted_card(world.worker, led, world.root))
        if led.db.execute("SELECT state FROM notify_outbox WHERE event_id=?",
                          (event["event_id"],)).fetchone()[0] == "accepted":
            break
        notify_flush.flush(led)  # The parent's receipts wake and dispatch its held reply cards.
    assert led.db.execute("SELECT COUNT(*) FROM notification_intent_cards "
                          "WHERE event_id=? AND state='delivered'", (event["event_id"],)).fetchone()[0] == len(mids)
    assert led.db.execute("SELECT state FROM notify_outbox WHERE event_id=?",
                          (event["event_id"],)).fetchone()[0] == "accepted"
    assert not world.client.upload_calls
    source = world.root / "attachments" / str(aid)
    source.parent.mkdir(exist_ok=True)
    blob = ("completely synthetic " + name).encode()
    source.write_bytes(blob)
    monkeypatch.setattr(ledger.time, "time", lambda: NOW + 10)
    led.attachment_saved(aid, str(source), len(blob), hashlib.sha256(blob).hexdigest())
    followup = led.db.execute(
        "SELECT * FROM notify_outbox WHERE kind='attachment_followup'").fetchone()
    assert followup is not None
    assert json.loads(followup["payload"])["attachment_id"] == aid
    legacy = []

    def no_legacy(*args, **kwargs):
        legacy.append((args, kwargs))
        raise AssertionError("late interactive file must use its bound native thread")

    monkeypatch.setattr(notify_sender, "send", no_legacy)
    return world, aid, int(followup["event_id"]), blob, legacy


def _late_followup_state(led, event_id):
    return led.db.execute("SELECT state FROM notify_outbox WHERE event_id=?",
                          (event_id,)).fetchone()[0]


async def _late_slack_cycle(world, led, *, before_receipt=None):
    import notify_cmds

    assert await world.sender.bind()
    assert world.worker.acquire_scope_lock()
    try:
        await world.worker.tick()
        notify_cmds.drain_int_commands(led, {"errors": []}, SLACK, str(world.root))
        await world.worker.tick()
        if before_receipt is not None:
            before_receipt()
        notify_cmds.drain_int_commands(led, {"errors": []}, SLACK, str(world.root))
    finally:
        world.worker.release_scope_lock()


@pytest.mark.parametrize("name,mid", [
    ("synthetic.png", 100), ("synthetic.pdf", 100), ("synthetic.psf", 100),
    ("synthetic.pdf", 200)])
@pytest.mark.parametrize("receipt_last", ["attachment", "thread", "card"],
                         ids=["file-last", "thread-last", "card-last"])
def test_late_slack_file_uses_original_thread_and_exact_attachment_receipt(
        led, tmp_path, monkeypatch, name, mid, receipt_last):
    import asyncio
    import os
    import notify_cmds
    import notify_flush
    from slack_testkit import ROOT_TS

    world, aid, event_id, blob, legacy = _late_slack_file(
        led, tmp_path, monkeypatch, name, mid)
    previous_posts = len(world.client.thread_posts)
    notify_flush.flush(led)
    assert not legacy
    assert _late_followup_state(led, event_id) != "accepted"
    held = []

    def delay_matching_receipt():
        for path in (world.root / "cmd_int").glob("*.json"):
            req = json.loads(path.read_text())
            matching = receipt_last == "card" and req.get("op") == "transport_receipt"
            if req.get("op") == "part_receipt":
                row = led.db.execute(
                    "SELECT kind,attachment_id FROM notification_render_parts "
                    "WHERE delivery_id=? AND part_id=?",
                    (req.get("delivery_id"), req.get("part_id"))).fetchone()
                matching = row is not None and (
                    (receipt_last == "attachment" and row[1] == aid)
                    or (receipt_last == "thread" and row[0] == "thread"))
            if matching:
                parked = world.root / ("held-" + path.name)
                os.replace(path, parked)
                held.append((path, parked))
        assert len(held) == 1

    try:
        asyncio.run(_late_slack_cycle(world, led, before_receipt=delay_matching_receipt))
        # Every required receipt must land, regardless of arrival order.
        notify_flush.flush(led)
        assert _late_followup_state(led, event_id) != "accepted"
        assert len(world.client.upload_calls) == 1
        upload = world.client.upload_calls[0]
        # private stage: no channel/thread on the upload — the group
        # chat.update(file_ids) attaches the FID to the card itself.
        assert "channel" not in upload and "thread_ts" not in upload
        assert upload["filename"] == name and upload["file"] == blob
        groups = [c[1] for c in world.client.calls if c[0] == "update"
                  and c[1].get("file_ids")]
        assert groups and groups[-1]["file_ids"]
        assert not any("新しい返信をカードに追加しました" in post["text"]
                       for post in world.client.thread_posts[previous_posts:])
        assert not legacy
    finally:
        for path, parked in held:
            if parked.exists():
                os.replace(parked, path)
    notify_cmds.drain_int_commands(led, {"errors": []}, SLACK, str(world.root))
    notify_flush.flush(led)
    assert _late_followup_state(led, event_id) == "accepted"
    row = led.db.execute(
        "SELECT state,remote_id,payload_sha256 FROM notification_render_parts "
        "WHERE attachment_id=? AND state='delivered'", (aid,)).fetchone()
    assert row is not None and row[1].startswith("F_SYNTHETIC")
    assert row[2] == hashlib.sha256(blob).hexdigest()
    owner = led.db.execute(
        "SELECT c.message_id,c.thread_id FROM notification_render_parts p "
        "JOIN notification_renders r ON r.delivery_id=p.delivery_id "
        "JOIN notification_cards c ON c.card_id=r.card_id "
        "WHERE p.attachment_id=? AND p.state='delivered' ORDER BY r.render_rev DESC LIMIT 1", (aid,)).fetchone()
    assert owner[1] == ROOT_TS
    assert (owner[0] == ROOT_TS) is (mid == 100)
    assert groups[-1]["ts"] == owner[0] and groups[-1]["file_ids"] == [row[1]]
    notify_flush.flush(led)
    asyncio.run(_late_slack_cycle(world, led))
    assert len(world.client.upload_calls) == 1 and not legacy


@pytest.mark.parametrize("fault", ["definitive_rejection", "unknown"])
def test_late_slack_file_failure_never_becomes_accepted_or_auto_duplicates(
        led, tmp_path, monkeypatch, fault):
    import asyncio
    from types import SimpleNamespace
    import notify_flush

    world, aid, event_id, _blob, legacy = _late_slack_file(led, tmp_path, monkeypatch)
    if fault == "unknown":
        failure = TimeoutError("synthetic upload uncertainty")
    else:
        class RejectedUpload(RuntimeError):
            response = SimpleNamespace(
                status_code=403, data={"ok": False, "error": "missing_scope"})

        failure = RejectedUpload("synthetic definitive rejection")
    world.client.upload_fail_at = {0}
    world.client.upload_failure = failure
    notify_flush.flush(led)
    asyncio.run(_late_slack_cycle(world, led))
    notify_flush.flush(led)
    assert _late_followup_state(led, event_id) != "accepted"
    attempts = [call for call in world.client.calls if call[0] == "files_upload_v2"]
    assert len(attempts) == 1 and not world.client.upload_calls
    row = led.db.execute(
        "SELECT state FROM notification_render_parts WHERE attachment_id=?", (aid,)).fetchone()
    # A composite upload may have allocated a private FID before its later 403.
    assert row is not None and row[0] == "unknown"
    for _ in range(2):
        notify_flush.flush(led)
        asyncio.run(_late_slack_cycle(world, led))
    assert [call for call in world.client.calls if call[0] == "files_upload_v2"] == attempts
    assert _late_followup_state(led, event_id) != "accepted" and not legacy


def test_late_slack_file_cannot_complete_if_render_omits_the_attachment(
        led, tmp_path, monkeypatch):
    import asyncio
    import notify_flush

    world, _aid, event_id, _blob, legacy = _late_slack_file(led, tmp_path, monkeypatch)
    monkeypatch.setattr(notify_parts, "_plan_attachments", lambda *_: [])
    notify_flush.flush(led)
    asyncio.run(_late_slack_cycle(world, led))
    notify_flush.flush(led)
    assert not world.client.upload_calls and not legacy
    assert _late_followup_state(led, event_id) != "accepted"


@pytest.mark.parametrize("invalid", ["foreign_project", "missing_attachment", "deleted_source", "revoked_card"])
def test_late_slack_file_source_scope_and_revocation_fail_closed(
        led, tmp_path, monkeypatch, invalid):
    import asyncio
    import notify_flush

    world, aid, event_id, _blob, legacy = _late_slack_file(led, tmp_path, monkeypatch)
    with led.db:
        if invalid == "foreign_project":
            led.ensure_patient(2)
            led.db.execute("UPDATE notify_outbox SET project_id=2 WHERE event_id=?", (event_id,))
        elif invalid == "missing_attachment":
            led.db.execute("DELETE FROM attachments WHERE attachment_id=?", (aid,))
        elif invalid == "deleted_source":
            led.db.execute("UPDATE messages SET body_state='deleted' WHERE message_id=100")
        else:
            card = led.db.execute("SELECT card_id FROM notification_cards").fetchone()[0]
            notify_card_maintenance.revoke_card(led.db, card, NOW + 10)
    notify_flush.flush(led)
    asyncio.run(_late_slack_cycle(world, led))
    notify_flush.flush(led)
    assert not world.client.upload_calls and not legacy
    assert _late_followup_state(led, event_id) != "accepted"


@pytest.mark.parametrize("prior", ["accepted_text", "unknown_text"])
def test_late_slack_file_never_blindly_adopts_old_text_outcomes(
        led, tmp_path, monkeypatch, prior):
    import asyncio
    import notify_flush

    world, aid, event_id, _blob, legacy = _late_slack_file(led, tmp_path, monkeypatch)
    progress = json.dumps({"next": 0, "sending": 0, "ids": [], "fingerprint": "synthetic"})
    with led.db:
        if prior == "accepted_text":
            led.db.execute("UPDATE notify_outbox SET state='accepted' WHERE event_id=?", (event_id,))
        else:
            led.db.execute("UPDATE notify_outbox SET progress=? WHERE event_id=?", (progress, event_id))
    notify_flush.flush(led)
    asyncio.run(_late_slack_cycle(world, led))
    assert not world.client.upload_calls and not legacy
    assert not led.db.execute(
        "SELECT 1 FROM notification_render_parts WHERE attachment_id=?", (aid,)).fetchone()
    if prior == "accepted_text":
        assert _late_followup_state(led, event_id) == "accepted"
    else:
        assert _late_followup_state(led, event_id) != "accepted"
        raw = led.db.execute("SELECT progress FROM notify_outbox WHERE event_id=?", (event_id,)).fetchone()[0]
        assert json.loads(raw).get("sending") == 0


def test_two_late_slack_files_survive_one_spec_publish_failure(
        led, tmp_path, monkeypatch):
    import asyncio
    from pathlib import Path
    import notify_flush
    from slack_testkit import ROOT_TS

    world, aid, event_id, blob, legacy = _late_slack_file(led, tmp_path, monkeypatch)
    second_blob = b"completely synthetic second PDF"
    with led.db:
        second_aid = led.db.execute(
            "INSERT INTO attachments(message_id,file_id,name,state) "
            "VALUES(100,'synthetic-late-second','synthetic-second.pdf','pending')").lastrowid
    second_source = world.root / "attachments" / str(second_aid)
    second_source.write_bytes(second_blob)
    led.attachment_saved(second_aid, str(second_source), len(second_blob),
                         hashlib.sha256(second_blob).hexdigest())
    second_event = led.db.execute(
        "SELECT event_id FROM notify_outbox WHERE kind='attachment_followup' "
        "AND json_extract(payload,'$.attachment_id')=?", (second_aid,)).fetchone()
    assert second_event is not None and second_event[0] != event_id
    events = (event_id, second_event[0])
    original_publish = notify_spool.publish_file
    failed = []

    def fail_once(directory, name, raw):
        if Path(directory) == world.root / "slack_render" and not failed:
            failed.append(name)
            raise OSError("synthetic spec publication failure")
        return original_publish(directory, name, raw)

    monkeypatch.setattr(notify_spool, "publish_file", fail_once)
    notify_flush.flush(led)
    assert len(failed) == 1 and not world.client.upload_calls and not legacy
    assert all(_late_followup_state(led, eid) != "accepted" for eid in events)
    # Recover the exact committed render; the other followup waits for
    # the first render's parts instead of claiming a second send owner.
    assert notify_spool.recover(led, SLACK, {})["republished"] == 1
    asyncio.run(_late_slack_cycle(world, led))
    monkeypatch.setattr(ledger.time, "time", lambda: NOW + 11 + notify_cards.RESEAT_S)
    notify_flush.flush(led)
    asyncio.run(_late_slack_cycle(world, led))
    notify_flush.flush(led)
    assert all(_late_followup_state(led, eid) == "accepted" for eid in events), json.dumps({
        "outbox": [tuple(row) for row in led.db.execute(
            "SELECT event_id,state,route,next_try,progress FROM notify_outbox")],
        "intents": [tuple(row) for row in led.db.execute(
            "SELECT event_id,state,delivery_id FROM notification_intent_cards")],
        "renders": [tuple(row) for row in led.db.execute(
            "SELECT delivery_id,render_rev,state,spec_published FROM notification_renders")],
        "parts": [tuple(row) for row in led.db.execute(
            "SELECT delivery_id,part_id,kind,state,remote_id,error_code "
            "FROM notification_render_parts")],
    }, ensure_ascii=False)
    expected = {"synthetic.png": blob, "synthetic-second.pdf": second_blob}
    assert len(world.client.upload_calls) == 2
    assert {call["filename"]: call["file"] for call in world.client.upload_calls} == expected
    assert all("channel" not in call and "thread_ts" not in call
               for call in world.client.upload_calls)
    groups = [call[1] for call in world.client.calls if call[0] == "update" and call[1].get("file_ids")]
    assert groups and groups[-1]["ts"] == ROOT_TS and len(set(groups[-1]["file_ids"])) == 2
    for attachment_id, content in ((aid, blob), (second_aid, second_blob)):
        assert led.db.execute(
            "SELECT 1 FROM notification_render_parts WHERE attachment_id=? "
            "AND state='delivered' AND remote_id IS NOT NULL AND payload_sha256=?",
            (attachment_id, hashlib.sha256(content).hexdigest())).fetchone() is not None
    # Re-entry and worker resume must consume the same factual receipts.
    notify_spool.recover(led, SLACK, {})
    notify_flush.flush(led)
    asyncio.run(_late_slack_cycle(world, led))
    assert len([call for call in world.client.calls if call[0] == "files_upload_v2"]) == 2
    assert len(world.client.upload_calls) == 2 and not legacy
    assert all(_late_followup_state(led, eid) == "accepted" for eid in events)


def test_second_late_file_waits_for_the_thread_receipt_beside_a_delivered_file(
        led, tmp_path, monkeypatch):
    # The card receipt and the part receipts reach one drain in filename
    # (command-id) order. Applying the card receipt while the thread
    # receipt is still pending beside a delivered file must not plan the
    # next update: its file identity is proven only under that thread receipt.
    import asyncio
    import os
    from pathlib import Path
    import notify_flush

    world, aid, event_id, blob, legacy = _late_slack_file(led, tmp_path, monkeypatch)
    second_blob = b"completely synthetic second PDF"
    with led.db:
        second_aid = led.db.execute(
            "INSERT INTO attachments(message_id,file_id,name,state) "
            "VALUES(100,'synthetic-late-second','synthetic-second.pdf','pending')").lastrowid
    second_source = world.root / "attachments" / str(second_aid)
    second_source.write_bytes(second_blob)
    led.attachment_saved(second_aid, str(second_source), len(second_blob),
                         hashlib.sha256(second_blob).hexdigest())
    events = (event_id, led.db.execute(
        "SELECT event_id FROM notify_outbox WHERE kind='attachment_followup' "
        "AND json_extract(payload,'$.attachment_id')=?", (second_aid,)).fetchone()[0])
    original_publish = notify_spool.publish_file
    failed = []

    def fail_once(directory, name, raw):
        # One unpublished spec splits the two files into successive updates.
        if Path(directory) == world.root / "slack_render" and not failed:
            failed.append(name)
            raise OSError("synthetic spec publication failure")
        return original_publish(directory, name, raw)

    monkeypatch.setattr(notify_spool, "publish_file", fail_once)
    notify_flush.flush(led)
    assert notify_spool.recover(led, SLACK, {})["republished"] == 1
    cmd_int = world.root / "cmd_int"

    def thread_receipt_last():
        # file and file-group receipts, then the card receipt, then the thread
        commands = []
        for path in cmd_int.glob("*.json"):
            req = json.loads(path.read_bytes())
            if req.get("op") == "transport_receipt":
                commands.append((1, path))
            elif req.get("op") == "part_receipt":
                commands.append((2 if req.get("kind") == "thread" else 0, path))
        assert sorted(rank for rank, _ in commands) == [0, 0, 1, 2]
        for n, (_, path) in enumerate(sorted(commands)):
            os.replace(path, cmd_int / f"{n:04}.json")

    asyncio.run(_late_slack_cycle(world, led, before_receipt=thread_receipt_last))
    assert not led.db.execute("SELECT 1 FROM notification_render_parts "
                              "WHERE state='held'").fetchone()
    monkeypatch.setattr(ledger.time, "time", lambda: NOW + 11 + notify_cards.RESEAT_S)
    notify_flush.flush(led)
    asyncio.run(_late_slack_cycle(world, led))
    notify_flush.flush(led)
    assert all(_late_followup_state(led, eid) == "accepted" for eid in events)
    assert {call["filename"]: call["file"] for call in world.client.upload_calls} == {
        "synthetic.png": blob, "synthetic-second.pdf": second_blob}
    assert not legacy


def _two_late_files_recovered(led, tmp_path, monkeypatch):
    """Two late files on one Slack card whose first followup's spec publication failed once and
    was recovered: the first update's receipts are still to land."""
    from pathlib import Path
    import notify_flush

    world, aid, event_id, blob, legacy = _late_slack_file(led, tmp_path, monkeypatch)
    second_blob = b"completely synthetic second PDF"
    with led.db:
        second_aid = led.db.execute(
            "INSERT INTO attachments(message_id,file_id,name,state) "
            "VALUES(100,'synthetic-late-second','synthetic-second.pdf','pending')").lastrowid
    second_source = world.root / "attachments" / str(second_aid)
    second_source.write_bytes(second_blob)
    led.attachment_saved(second_aid, str(second_source), len(second_blob),
                         hashlib.sha256(second_blob).hexdigest())
    second_event = led.db.execute(
        "SELECT event_id FROM notify_outbox WHERE kind='attachment_followup' "
        "AND json_extract(payload,'$.attachment_id')=?", (second_aid,)).fetchone()
    original_publish = notify_spool.publish_file
    failed = []

    def fail_once(directory, name, raw):
        if Path(directory) == world.root / "slack_render" and not failed:
            failed.append(name)
            raise OSError("synthetic spec publication failure")
        return original_publish(directory, name, raw)

    monkeypatch.setattr(notify_spool, "publish_file", fail_once)
    notify_flush.flush(led)
    assert notify_spool.recover(led, SLACK, {})["republished"] == 1
    return world, (event_id, second_event[0]), (blob, second_blob), legacy


def _cycle_card_then_thread(world, led, *, before_thread=None):
    """One worker cycle whose receipts land files first, then the card, then the thread: the
    order in which the next update is issued while the first update's thread is unproven
    (receipt files are named by random UUIDs and drained in name order)."""
    import asyncio
    import os
    import notify_cmds

    parked = {}

    def park():
        for path in (world.root / "cmd_int").glob("*.json"):
            req = json.loads(path.read_text())
            row = led.db.execute(
                "SELECT kind FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
                (req.get("delivery_id"), req.get("part_id"))).fetchone()
            kind = ("card" if req.get("op") == "transport_receipt"
                    else "thread" if req.get("op") == "part_receipt" and row is not None and row[0] == "thread"
                    else None)
            if kind is not None:
                parked[kind] = (path, world.root / ("held-" + path.name))
                os.replace(path, parked[kind][1])
        assert sorted(parked) == ["card", "thread"]

    def land(kind):
        path, held = parked.pop(kind)
        os.replace(held, path)
        notify_cmds.drain_int_commands(led, {"errors": []}, SLACK, str(world.root))

    try:
        asyncio.run(_late_slack_cycle(world, led, before_receipt=park))
        # Recreate a stored hold from installations predating the pending-thread gate.
        # Restore the current gate before checking recovery or handling the next receipt.
        from unittest.mock import patch
        import notify_card_state
        legacy_parts = ("((p.kind IN ('body_part','attachment_part','file_group') "
                        "AND p.state IN ('pending','unknown')) OR (p.kind='thread' AND p.state='unknown'))")
        with patch.object(notify_card_state, "PARTS_IN_FLIGHT_SQL", legacy_parts):
            land("card")
        if before_thread is not None:
            before_thread()
        land("thread")
    finally:
        for path, held in parked.values():
            if held.exists():
                os.replace(held, path)


def _parts_dump(led):
    return json.dumps({
        "renders": [tuple(row) for row in led.db.execute(
            "SELECT delivery_id,render_rev,state,spec_published FROM notification_renders")],
        "parts": [tuple(row) for row in led.db.execute(
            "SELECT delivery_id,part_id,kind,state,remote_id,error_code FROM notification_render_parts")],
    }, ensure_ascii=False)


def _identity_held(led):
    return [row[0] for row in led.db.execute(
        "SELECT r.delivery_id FROM notification_renders r WHERE r.state='held' AND EXISTS("
        "SELECT 1 FROM notification_render_parts p WHERE p.delivery_id=r.delivery_id "
        "AND p.error_code='attachment_upload_identity_unverified')")]


def _snapshot(led):
    """Every stored row a blocked replacement must leave alone."""
    return {table: [tuple(row) for row in led.db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in ("notification_renders", "notification_render_parts", "notification_intent_cards",
                          "notification_delivery_attempts", "notification_action_tokens",
                          "notification_view_manifests")}


def test_a_followup_held_before_the_first_updates_thread_receipt_replans_once_it_lands(
        led, tmp_path, monkeypatch):
    import asyncio
    import notify_flush
    from slack_testkit import ROOT_TS

    world, events, (blob, second_blob), legacy = _two_late_files_recovered(led, tmp_path, monkeypatch)
    held_seen = []

    def before_thread():
        # Repeated sweeps while the first update's thread is still pending change nothing.
        held_seen.extend(_identity_held(led))
        before = _snapshot(led)
        for _ in range(2):
            notify_card_maintenance.sweep(led, notify_flush._config())
            assert _snapshot(led) == before, _parts_dump(led)
    _cycle_card_then_thread(world, led, before_thread=before_thread)
    # While the first update's thread was unproven the second followup was held, and
    # nothing unverified went out: only the first file was uploaded.
    assert held_seen, _parts_dump(led)
    assert [call["filename"] for call in world.client.upload_calls] == ["synthetic.png"]
    monkeypatch.setattr(ledger.time, "time", lambda: NOW + 11 + notify_cards.RESEAT_S)
    # The tick's card sweep is what reconsiders a held card (flush does not): with the first
    # update's receipts all in, it replaces the held update.
    notify_card_maintenance.sweep(led, notify_flush._config())
    assert not _identity_held(led), _parts_dump(led)
    notify_flush.flush(led)
    asyncio.run(_late_slack_cycle(world, led))
    notify_card_maintenance.sweep(led, notify_flush._config())
    notify_flush.flush(led)
    assert all(_late_followup_state(led, eid) == "accepted" for eid in events), _parts_dump(led)
    assert not _identity_held(led), _parts_dump(led)
    held_states = {row[0] for row in led.db.execute(
        "SELECT state FROM notification_renders WHERE delivery_id IN (%s)" % ",".join("?" * len(held_seen)),
        held_seen)}
    assert held_states == {"cancelled"}, _parts_dump(led)     # replaced, never sent
    expected = {"synthetic.png": blob, "synthetic-second.pdf": second_blob}
    assert {call["filename"]: call["file"] for call in world.client.upload_calls} == expected
    assert len(world.client.upload_calls) == 2 and not legacy
    groups = [call[1] for call in world.client.calls if call[0] == "update" and call[1].get("file_ids")]
    assert groups and groups[-1]["ts"] == ROOT_TS and len(set(groups[-1]["file_ids"])) == 2
    # Each file group publication is a new set of files: the first update's group is never
    # published again, and the replacement publishes both files once.
    sets = [tuple(sorted(group["file_ids"])) for group in groups]
    assert len(sets) == 2 and len(set(sets)) == 2 and sorted(map(len, sets)) == [1, 2], sets
    # Re-entry and worker resume consume the same receipts and write nothing more to Slack
    # (re-binding the worker reads auth_test again; that is not a send).
    def writes():
        return [call for call in world.client.calls if call[0] in ("create", "files_upload_v2", "update", "delete")]
    sent = writes()
    notify_spool.recover(led, SLACK, {})
    notify_card_maintenance.sweep(led, notify_flush._config())
    notify_flush.flush(led)
    asyncio.run(_late_slack_cycle(world, led))
    assert len(world.client.upload_calls) == 2 and writes() == sent, writes()[len(sent):]
    assert all(_late_followup_state(led, eid) == "accepted" for eid in events)


@pytest.mark.parametrize("kind,state,target,drift", [
    ("file_group", "unknown", "latest", None), ("file_group", "held", "latest", None),
    ("attachment_part", "unknown", "latest", None), ("thread", "pending", "latest", None),
    ("thread", "unknown", "first", None), ("file_group", "unknown", "latest", "route"),
    ("file_group", "unknown", "latest", "source"), ("attachment_part", "wrong-hash", "latest", None)],
    ids=["group-unknown", "group-held-without-code", "file-unknown", "thread-pending",
         "first-render-thread-unknown", "group-unknown-route-drift", "group-unknown-source-drift",
         "file-hash-mismatch"])
def test_a_held_followup_is_not_replanned_while_the_first_update_is_unsettled_or_unproven(
        led, tmp_path, monkeypatch, kind, state, target, drift):
    import notify_flush

    world, events, _blobs, legacy = _two_late_files_recovered(led, tmp_path, monkeypatch)
    _cycle_card_then_thread(world, led)
    [held] = _identity_held(led)
    order = "DESC" if target == "latest" else "ASC"
    earlier = led.db.execute(
        "SELECT r.delivery_id FROM notification_renders r WHERE r.state='delivered' AND EXISTS("
        "SELECT 1 FROM notification_render_parts p WHERE p.delivery_id=r.delivery_id AND p.kind=?) "
        f"ORDER BY r.render_rev {order} LIMIT 1", (kind,)).fetchone()[0]
    with led.db:
        # An earlier update's part is not settled (pending, unknown, or held with no code that a
        # late receipt can still move), or its sealed file does not match the held update's.
        if state == "wrong-hash":
            led.db.execute("UPDATE notification_render_parts SET payload_sha256=? "
                           "WHERE delivery_id=? AND kind=?", ("0" * 64, earlier, kind))
        else:
            led.db.execute("UPDATE notification_render_parts SET state=?, error_code=NULL "
                           "WHERE delivery_id=? AND kind=?", (state, earlier, kind))
    monkeypatch.setattr(ledger.time, "time", lambda: NOW + 11 + notify_cards.RESEAT_S)
    before = _snapshot(led)
    if drift == "route":
        # A route epoch bump would cancel the held update; the admission before any cancel keeps it.
        cfg = notify_flush._config()
        monkeypatch.setattr(notify_flush, "_config", lambda: {
            **cfg, "notify": {**cfg["notify"], "route_epoch": cfg["notify"]["route_epoch"] + 1}})
    elif drift == "source":
        # The source post is edited (its body and content hash together), so the card's source
        # fingerprint, not only its presentation, drifts.
        import notify_render
        import notify_scope
        card_id = led.db.execute("SELECT card_id FROM notification_renders WHERE delivery_id=?",
                                 (held,)).fetchone()[0]
        fingerprint = notify_render.source_fingerprint(led.db, notify_scope.card_row(led.db, card_id))
        edited = "合成の本文を編集しました。"
        with led.db:
            led.db.execute("UPDATE messages SET body_text=?, content_hash=? WHERE message_id=100",
                           (edited, hashlib.sha256(edited.encode()).hexdigest()))
        assert notify_render.source_fingerprint(
            led.db, notify_scope.card_row(led.db, card_id)) != fingerprint
    for _ in range(3):           # real sweeps and flushes neither replan nor touch any stored row
        notify_card_maintenance.sweep(led, notify_flush._config())
        notify_flush.flush(led)
        assert _snapshot(led) == before, _parts_dump(led)
    assert _identity_held(led) == [held], _parts_dump(led)
    assert [call["filename"] for call in world.client.upload_calls] == ["synthetic.png"]
    assert _late_followup_state(led, events[1]) != "accepted" and not legacy


@pytest.mark.parametrize("target", ["latest-group", "older-thread"])
def test_a_non_identity_held_update_waits_for_the_delivered_render_before_it(led, tmp_path, monkeypatch, target):
    import notify_card_renders
    import notify_flush
    import notify_scope
    import notify_delivery_health

    world, _events, _blobs, _legacy = _two_late_files_recovered(led, tmp_path, monkeypatch)
    _cycle_card_then_thread(world, led)
    [held] = _identity_held(led)
    card_id = led.db.execute("SELECT card_id FROM notification_renders WHERE delivery_id=?", (held,)).fetchone()[0]
    delivered = [row[0] for row in led.db.execute(
        "SELECT delivery_id FROM notification_renders WHERE card_id=? AND state='delivered' ORDER BY render_rev",
        (card_id,))]
    assert len(delivered) >= 2, _parts_dump(led)
    # latest-group: the latest delivered update's file group is not known. older-thread: the
    # first delivered render's thread is not known while a later delivered update is settled,
    # as an older version could leave behind.
    earlier, kind = (delivered[-1], "file_group") if target == "latest-group" else (delivered[0], "thread")
    with led.db:
        # The latest render is held for another reason.
        led.db.execute("UPDATE notification_render_parts SET error_code='part_budget_exceeded' "
                       "WHERE delivery_id=?", (held,))
        led.db.execute("UPDATE notification_render_parts SET state='unknown' WHERE delivery_id=? AND kind=?",
                       (earlier, kind))
        assert led.db.execute("SELECT changes()").fetchone()[0] == 1
    monkeypatch.setattr(ledger.time, "time", lambda: NOW + 11 + notify_cards.RESEAT_S)
    cfg = notify_flush._config()
    drifted = {**cfg, "notify": {**cfg["notify"], "route_epoch": cfg["notify"]["route_epoch"] + 1}}
    monkeypatch.setattr(notify_flush, "_config", lambda: drifted)
    before = _snapshot(led)
    for _ in range(2):           # the route drift would cancel the held update; it waits instead
        notify_card_maintenance.sweep(led, drifted)
        assert _snapshot(led) == before, _parts_dump(led)
    card = notify_scope.card_row(led.db, card_id)
    assert not notify_card_renders._prior_parts_admit(led.db, card)
    # Health names the wait the admission applies: an unknown part, so it needs attention.
    now = NOW + 12 + notify_cards.RESEAT_S
    breakdown = notify_delivery_health.pending_breakdown(led.db, now)
    assert breakdown["by_reason"].get("card_parts_unknown", {}).get("count", 0) >= 1, breakdown
    assert breakdown["attention"] >= 1, breakdown
    led.db.execute("SAVEPOINT revoked_card")
    try:
        # A revoke does not wait on the older delivered renders, so health does not report them
        # for a revoked card; an unknown part on its latest render, when that one was delivered,
        # is still reported as before.
        led.db.execute("UPDATE notification_cards SET delivery_state='revoked' WHERE card_id=?", (card_id,))
        assert "card_parts_unknown" not in notify_delivery_health.pending_breakdown(led.db, now)["by_reason"]
        led.db.execute("UPDATE notification_renders SET state='delivered' WHERE delivery_id=?", (held,))
        led.db.execute("UPDATE notification_render_parts SET state='unknown' WHERE delivery_id=? "
                       "AND part_id=(SELECT part_id FROM notification_render_parts WHERE delivery_id=? "
                       "AND kind IN ('body_part','attachment_part','file_group') ORDER BY idx LIMIT 1)",
                       (held, held))
        assert led.db.execute("SELECT changes()").fetchone()[0] == 1
        assert "card_parts_unknown" in notify_delivery_health.pending_breakdown(led.db, now)["by_reason"]
    finally:
        led.db.execute("ROLLBACK TO revoked_card")
        led.db.execute("RELEASE revoked_card")
    with led.db:
        led.db.execute("UPDATE notification_render_parts SET state='delivered' "
                       "WHERE delivery_id=? AND kind=?", (earlier, kind))
    assert "card_parts_unknown" not in notify_delivery_health.pending_breakdown(led.db, now)["by_reason"]
    # Once that receipt is known, an unpublished queued latest render no longer waits either.
    assert notify_card_renders._prior_parts_admit(led.db, card)
    with led.db:
        led.db.execute("UPDATE notification_renders SET state='queued' WHERE delivery_id=?", (held,))
    assert notify_card_renders._prior_parts_admit(led.db, notify_scope.card_row(led.db, card_id))
    with led.db:
        led.db.execute("UPDATE notification_renders SET state='held' WHERE delivery_id=?", (held,))
    notify_card_maintenance.sweep(led, drifted)
    assert led.db.execute("SELECT state FROM notification_renders WHERE delivery_id=?",
                          (held,)).fetchone()[0] == "cancelled", _parts_dump(led)
    assert led.db.execute("SELECT MAX(render_rev) FROM notification_renders WHERE card_id=?", (card_id,)).fetchone()[0] \
        > led.db.execute("SELECT render_rev FROM notification_renders WHERE delivery_id=?", (held,)).fetchone()[0]


def test_a_replacement_whose_build_fails_after_a_passing_trial_leaves_the_hold_intact(
        led, tmp_path, monkeypatch):
    import notify_card_renders
    import notify_flush

    world, _events, _blobs, _legacy = _two_late_files_recovered(led, tmp_path, monkeypatch)
    _cycle_card_then_thread(world, led)
    [held] = _identity_held(led)
    card_id = led.db.execute("SELECT card_id FROM notification_renders WHERE delivery_id=?", (held,)).fetchone()[0]
    monkeypatch.setattr(ledger.time, "time", lambda: NOW + 11 + notify_cards.RESEAT_S)
    real, builds = notify_card_renders._build_spec, []

    def build(*args, **kwargs):
        if args[1]["card_id"] == card_id:
            builds.append(args[3])
            if len(builds) == 2:     # the trial passed; the real replacement build fails
                raise RuntimeError("synthetic build failure")
        return real(*args, **kwargs)

    monkeypatch.setattr(notify_card_renders, "_build_spec", build)
    before = _snapshot(led)
    result = notify_card_maintenance.sweep(led, notify_flush._config())
    assert len(builds) == 2 and builds == ["update", "update"], builds
    assert any(row.get("card_id") == card_id and row.get("error") == "card_sweep_card_failed"
               for row in result.get("failed") or []), result
    # The cancel, the unbinding and every token or part row of the trial and the failed build are gone.
    assert _snapshot(led) == before and _identity_held(led) == [held], _parts_dump(led)


# Slack's thread part binds an existing root without a thread-creation HTTP
# call. Settle its canonical receipts to model a factual rejected binding.
def _failed_slack_thread_file(led, tmp_path, monkeypatch, result="not_sent"):
    from pathlib import Path
    from adapters.common import envelopes
    import notify_flush
    import notify_transport
    import notify_part_receipts
    from slack_testkit import ROOT_TS

    monkeypatch.setattr(ledger.time, "time", lambda: NOW)
    _seed_thread(led, mids=(100,))
    source = Path(notify_spool.data_root(led)) / "attachments" / "fallback.pdf"
    source.parent.mkdir(parents=True, exist_ok=True)
    blob = b"completely synthetic rejected-thread PDF"
    source.write_bytes(blob)
    with led.db:
        aid = led.db.execute(
            "INSERT INTO attachments(message_id,file_id,name,state,local_path,bytes,sha256) "
            "VALUES(100,'synthetic-rejected','fallback.pdf','downloaded',?,?,?)",
            (str(source), len(blob), hashlib.sha256(blob).hexdigest())).lastrowid
    event = _intent(led, payload={"message_ids": [100]})
    assert _dispatch(led, event, SLACK)["dispatched"]
    render = _latest_render(led)
    spec = json.loads(render["spec_json"])
    claim = {"spec": spec, "attempt_id": "ab" * 8,
             "worker_id": "bc" * 8, "payload_hash": render["payload_hash"]}
    assert notify_transport.apply_transport_begin(
        led, envelopes.transport_begin(claim), SLACK, now=NOW)["granted"]
    assert notify_transport.apply_transport_receipt(
        led, envelopes.transport_receipt(claim, "delivered", message_id=ROOT_TS),
        SLACK, now=NOW)["applied"]
    thread = next(p for p in spec["parts"]["manifest"] if p["kind"] == "thread")
    assert notify_part_receipts.apply_part_receipt(
        led, envelopes.part_receipt(claim, thread, result, error_code="http_404"),
        SLACK, now=NOW)["applied"]
    assert led.db.execute(
        "SELECT state FROM notification_render_parts WHERE attachment_id=?", (aid,)
    ).fetchone()[0] == "held"
    row = led.db.execute(
        "SELECT event_id FROM notify_outbox WHERE kind='attachment_followup'").fetchone()
    # An unknown thread normally queues nothing; a legacy pending row is
    # deliberately supplied so the negative case checks refusal to send it.
    eid = row[0] if row else led.outbox_add(
        "attachment_followup", 1, {"attachment_id": aid, "message_id": 100})
    cfg = {**SLACK, "notify_target": "slack:C_SYNTHETIC"}
    monkeypatch.setattr(notify_flush, "_config", lambda: cfg)
    monkeypatch.setattr(mcs_util, "hermes_exe", lambda *_: "/bin/sh")
    sent = []
    monkeypatch.setattr(notify_sender, "send_argv", lambda *args, kind=None: ["hermes"])
    monkeypatch.setattr(notify_sender, "send", lambda argv, text, files=None, **kw:
                        sent.append((text, files)))
    return eid, aid, source, blob, cfg, sent


@pytest.mark.parametrize("blocked", [
    None, "unknown_thread", "revoked", "foreign_scope", "foreign_project",
    "owner_pending", "owner_unknown", "owner_delivered", "owner_remote"])
def test_failed_slack_thread_file_falls_back_only_with_safe_witness(
        led, tmp_path, monkeypatch, blocked):
    import notify_flush

    eid, aid, source, blob, cfg, sent = _failed_slack_thread_file(
        led, tmp_path, monkeypatch,
        result="unknown" if blocked == "unknown_thread" else "not_sent")
    if blocked == "revoked":
        with led.db:
            notify_card_maintenance.revoke_card(led.db, _latest_render(led)["card_id"], NOW)
    elif blocked == "foreign_scope":
        cfg["notify"] = {**cfg["notify"], "slack": {
            **cfg["notify"]["slack"], "channel_id": "C_FOREIGN_SYNTHETIC"}}
    elif blocked == "foreign_project":
        led.ensure_patient(2)
        with led.db:
            led.db.execute("UPDATE notify_outbox SET project_id=2 WHERE event_id=?", (eid,))
    elif blocked and blocked.startswith("owner_"):
        state = blocked.removeprefix("owner_")
        # Adversarial persisted witness: even contradictory owner state
        # cannot be discarded merely because its thread was not_sent.
        with led.db:
            led.db.execute(
                "UPDATE notification_render_parts SET state=?,remote_id=? "
                "WHERE attachment_id=?",
                ("held" if state == "remote" else state,
                 "F_SYNTHETIC_PRIOR" if state in ("remote", "delivered") else None, aid))
    notify_flush.flush(led)
    row = led.db.execute("SELECT state,route FROM notify_outbox WHERE event_id=?",
                         (eid,)).fetchone()
    if blocked is None:
        assert row["state"] == "accepted" and row["route"] == "text"
        assert len(sent) == 1 and sent[0][1] == [("fallback.pdf", str(source))]
        assert source.read_bytes() == blob
        notify_flush.flush(led)
        assert len(sent) == 1
    else:
        assert not sent and row["state"] != "accepted"


@pytest.mark.parametrize("prior", ["unsealed_unsent", "sealed", "unsealed_unknown"])
@pytest.mark.parametrize("switch", ["interactive", "card_thread"])
def test_slack_attachment_kill_switch_preserves_send_ownership(
        led, tmp_path, monkeypatch, prior, switch):
    import notify_flush

    world, aid, eid, blob, _legacy = _late_slack_file(led, tmp_path, monkeypatch)
    if prior == "sealed":
        notify_flush.flush(led)
        assert led.db.execute(
            "SELECT 1 FROM notification_intent_batches WHERE event_id=?", (eid,)
        ).fetchone() is not None
    else:
        with led.db:
            led.db.execute("UPDATE notify_outbox SET route='interactive' WHERE event_id=?", (eid,))
            if prior == "unsealed_unknown":
                led.db.execute("UPDATE notify_outbox SET progress=? WHERE event_id=?",
                               (json.dumps({"next": 0, "sent": [], "sending": 1}), eid))
    off = {**SLACK, "notify": {**SLACK["notify"], switch: "off" if switch == "interactive" else False},
           "notify_target": "slack:C_SYNTHETIC"}
    monkeypatch.setattr(notify_flush, "_config", lambda: off)
    monkeypatch.setattr(ledger.time, "time", lambda: NOW + 11 + notify_cards.RESEAT_S)
    sent = []
    monkeypatch.setattr(notify_sender, "send_argv", lambda *args, kind=None: ["hermes"])
    monkeypatch.setattr(notify_sender, "send", lambda argv, text, files=None, **kw:
                        sent.append((text, files)))
    notify_flush.flush(led)
    row = led.db.execute("SELECT state,route,progress FROM notify_outbox WHERE event_id=?",
                         (eid,)).fetchone()
    if prior == "unsealed_unsent":
        assert row["state"] == "accepted" and row["route"] == "text"
        assert len(sent) == 1 and len(sent[0][1]) == 1
        assert sent[0][1][0][0] == "synthetic.png"
        from pathlib import Path
        assert Path(sent[0][1][0][1]).read_bytes() == blob
        notify_flush.flush(led)
        assert len(sent) == 1
    else:
        assert not sent and row["route"] == "interactive" and row["state"] != "accepted"
        if prior == "unsealed_unknown":
            assert json.loads(row["progress"])["sending"] == 1
    assert not world.client.upload_calls


def test_layout10_late_reply_attachment_uses_the_reply_card_not_the_root(led, tmp_path):
    _seed_thread(led, mids=(100, 101))
    assert _dispatch(led, _intent(led, payload={"message_ids": [100, 101]}), SLACK)["dispatched"]
    layouts = {row["card_id"]: row["layout"] for row in
               led.db.execute("SELECT card_id,layout FROM notification_cards")}
    assert sorted(layouts.values()) == [notify_cards.REPLY_LAYOUT, notify_cards.REPLY_LAYOUT]
    path = tmp_path / "synthetic-reply-file"
    path.write_bytes(b"synthetic reply file")
    sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    aid = led.db.execute(
        "INSERT INTO attachments(message_id,file_id,state,local_path,sha256) VALUES(101,'synthetic','downloaded',?,?)",
        (str(path), sha256)).lastrowid
    with led.db:
        led.db.execute("UPDATE notification_intent_cards SET state='delivered'")
        led.db.execute("UPDATE notify_outbox SET state='accepted'")
        led.db.execute("UPDATE notification_cards SET delivery_state='delivered',thread_state='created',"
                       "thread_id='synthetic-thread',message_id=101")
    ev = {"kind": "attachment_followup", "project_id": 1,
          "payload": {"attachment_id": aid, "message_id": 101}}
    targets = notify_cards._resolve_targets(led.db, ev, ev["payload"])
    assert len(targets) == 1
    row = led.db.execute("SELECT anchor_key FROM notification_cards WHERE card_id=?",
                         (targets[0]["card_id"],)).fetchone()
    assert json.loads(row["anchor_key"]).get("source") == 101

"""Synthetic contracts for durable follow-up inbox items."""
from datetime import datetime, timedelta
import json
import re
import sqlite3

import pytest

import followup_items
import ledger
import mcs_local_chat as chat
from common_testkit import make_ledger
from notify_testkit import led

__all__ = ["led"]


def _signal(pid, state):
    return json.dumps({"project_id": pid, "state": state, "type": "med_followup",
                       "evidence": {"message_ids": []}, "detected_at": 1000}, ensure_ascii=False)


def test_sync_opens_closes_and_reopens_one_stable_item(tmp_path):
    led = make_ledger(tmp_path)
    try:
        with led.db:
            led.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'合成患者')")
            led.artifact_add_tx("signal_v1", _signal(1, "open"), project_id=1,
                                meta={"key": "synthetic-key", "type": "med_followup"})
        first = followup_items.sync(led.db, {}, now=2000)
        assert first["opened"] == 1
        row = led.db.execute("SELECT * FROM followup_items").fetchone()
        assert row["kind"] == "signal" and len(row["item_id"]) == 32
        assert "patient_name" not in row.keys()
        with led.db:
            led.artifact_add_tx("signal_v1", _signal(1, "resolved"), project_id=1,
                                meta={"key": "synthetic-key", "type": "med_followup"})
        second = followup_items.sync(led.db, {}, now=3000)
        assert second["closed"] == 1
        assert led.db.execute("SELECT closed_at FROM followup_items").fetchone()[0] == 3000
        with led.db:
            led.artifact_add_tx("signal_v1", _signal(1, "open"), project_id=1,
                                meta={"key": "synthetic-key", "type": "med_followup"})
        third = followup_items.sync(led.db, {}, now=4000)
        assert third["reopened"] == 1 and third["opened"] == 0
        again = led.db.execute("SELECT item_id,closed_at FROM followup_items").fetchone()
        assert again["item_id"] == row["item_id"] and again["closed_at"] is None
    finally:
        led.close()


def test_external_handling_closes_only_the_recorded_signal_generation(tmp_path):
    led = make_ledger(tmp_path)
    try:
        with led.db:
            led.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'合成患者')")
            signal_id = led.artifact_add_tx("signal_v1", _signal(1, "open"), project_id=1,
                                            meta={"key": "synthetic-key", "type": "med_followup"})
        followup_items.sync(led.db, {}, now=2000)
        assert led.db.execute("SELECT count(*) FROM followup_items WHERE closed_at IS NULL").fetchone()[0] == 1
        with led.db:
            led.artifact_add_tx("external_handling_v1", json.dumps({
                "type": "external_handling_v1", "target_kind": "signal",
                "signal_key": "synthetic-key", "signal_artifact_id": signal_id,
                "channel": "phone", "reason": "電話で確認した", "actor": "synthetic", "handled_at": 2500}),
                project_id=1, meta={"type": "external_handling_v1"})
        followup_items.sync(led.db, {}, now=3000)
        assert led.db.execute("SELECT count(*) FROM followup_items WHERE closed_at IS NULL").fetchone()[0] == 0
        with led.db:
            led.artifact_add_tx("signal_v1", _signal(1, "open"), project_id=1,
                                meta={"key": "synthetic-key", "type": "med_followup"})
        followup_items.sync(led.db, {}, now=4000)
        assert led.db.execute("SELECT count(*) FROM followup_items WHERE closed_at IS NULL").fetchone()[0] == 1
    finally:
        led.close()


def test_reopened_task_leaves_the_recorded_external_handling_generation(tmp_path):
    led = make_ledger(tmp_path)
    try:
        with led.db:
            led.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'合成患者')")
            cur = led.db.execute("INSERT INTO requests(project_id,source_message_id,source_hash,title,due_date,status,revision,created_at,updated_at) "
                                 "VALUES(1,1,'h','合成依頼','2000-01-01','open',2,1,1)")
            request_id = cur.lastrowid
        followup_items.sync(led.db, {}, now=1_790_000_000)
        source_key = f"task:{request_id}"
        row = led.db.execute("SELECT first_seen_at,last_seen_at,closed_at FROM followup_items WHERE source_key=?", (source_key,)).fetchone()
        assert row["first_seen_at"] == row["last_seen_at"] == 1_790_000_000 and row["closed_at"] is None
        with led.db:
            led.db.execute("UPDATE requests SET status='done',revision=3 WHERE request_id=?", (request_id,))
            led.artifact_add_tx("external_handling_v1", json.dumps({
                "type": "external_handling_v1", "target_kind": "task", "request_id": request_id,
                "expected_revision": 2, "channel": "phone", "reason": "電話で確認した"}), project_id=1)
        followup_items.sync(led.db, {}, now=1_790_000_050)
        assert led.db.execute("SELECT count(*) FROM followup_items WHERE closed_at IS NULL").fetchone()[0] == 0
        with led.db:
            led.db.execute("UPDATE requests SET status='open',revision=4 WHERE request_id=?", (request_id,))
        followup_items.sync(led.db, {}, now=1_790_000_100)
        row = led.db.execute("SELECT kind,first_seen_at,last_seen_at,closed_at FROM followup_items WHERE source_key=?", (source_key,)).fetchone()
        assert row["kind"] == "task" and row["closed_at"] is None
        assert row["first_seen_at"] == 1_790_000_000 and row["last_seen_at"] == 1_790_000_100
    finally:
        led.close()


def test_closed_items_are_retained_then_deleted(tmp_path):
    led = make_ledger(tmp_path)
    try:
        with led.db:
            led.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'合成患者')")
            led.db.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,priority,"
                           "first_seen_at,last_seen_at,closed_at) "
                           "VALUES(?,?,?,?,?,?,?,?)",
                           ("a" * 32, "signal:old", "signal", 1, 10, 1, 2, 100))
        cfg = {"followup_items": {"retention_days": 30}}
        followup_items.sync(led.db, cfg, now=100 + 30 * 86400)
        assert led.db.execute("SELECT count(*) FROM followup_items").fetchone()[0] == 1
        followup_items.sync(led.db, cfg, now=101 + 30 * 86400)
        assert led.db.execute("SELECT count(*) FROM followup_items").fetchone()[0] == 0
    finally:
        led.close()


# ---- route, scope, paging and access record (through mcs_local_chat.response) ----

def _item(db, index, pid, kind="signal", priority=10, seen=1000.0):
    db.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,message_id,signal_key,priority,"
               "first_seen_at,last_seen_at,closed_at) VALUES(?,?,?,?,NULL,NULL,?,?,?,NULL)",
               (f"{index:032x}", f"test:{index}", kind, pid, priority, seen, seen))


@pytest.fixture
def inbox_snapshot(tmp_path):
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    try:
        with store.db:
            for pid, name, state in ((1, "試験 さくら", "complete"), (2, "試験 かえで", "incomplete"),
                                     (3, "範囲外 もみじ", "incomplete")):
                store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state,fetch_reason) "
                                 "VALUES(?,?,?,?)", (pid, name, state, None if state == "complete" else "cap"))
            for index in range(1, 106):
                _item(store.db, index, 1, seen=1000.0 + index)
            _item(store.db, 200, 2, kind="task", priority=4)
            store.db.execute("UPDATE followup_items SET message_id=55 WHERE item_id=?", (f"{200:032x}",))
            store.db.execute("INSERT INTO messages(message_id,project_id,sender_name,posted_at_ts,body_text,body_state) "
                             "VALUES(55,2,'試験 花子',1000,'合成の依頼本文','visible')")
            _item(store.db, 300, 3, kind="urgent", priority=3)
        yield ledger.publish_snapshot(str(path), str(tmp_path / "snapshots"))
    finally:
        store.close()


def test_followups_page_exposes_pins_only_for_supported_targets(tmp_path):
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    try:
        with store.db:
            store.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'合成患者')")
            signal_id = store.artifact_add_tx("signal_v1", _signal(1, "open"), project_id=1,
                                              meta={"key": "synthetic-key", "type": "med_followup"})
            cur = store.db.execute("INSERT INTO requests(project_id,source_message_id,source_hash,title,status,revision,created_at,updated_at) "
                                   "VALUES(1,1,'h','合成作業','open',3,1,1)")
            request_id = cur.lastrowid
            loop_id = store.artifact_add_tx("loop_candidate", '{"state":"PROPOSED"}', project_id=1, meta={})
            rows = (
                ("a" * 32, "signal:synthetic-key", "signal", "synthetic-key", 5),
                ("b" * 32, f"task:{request_id}", "task", None, 4),
                ("c" * 32, f"loop:{loop_id}", "loop", None, 8),
                ("d" * 32, "mention:1", "mention", None, 2),
            )
            for item_id, source_key, kind, signal_key, priority in rows:
                store.db.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,signal_key,priority,first_seen_at,last_seen_at) "
                                 "VALUES(?,?,?,?,?,?,1,1)", (item_id, source_key, kind, 1, signal_key, priority))
            store.db.execute("UPDATE followup_items SET message_id=77 WHERE kind='mention'")
            store.db.execute("INSERT INTO messages(message_id,project_id,sender_name,posted_at_ts,body_text,body_state) "
                             "VALUES(77,1,'試験 花子',1000,'合成の投稿本文','full')")
        snapshot = ledger.publish_snapshot(str(path), str(tmp_path / "snapshots"))
    finally:
        store.close()
    answer = chat.response(snapshot, {1}, "followups", "")
    by_kind = {item["kind"]: item for item in answer["items"]}
    assert by_kind["signal"]["external_target"] == {
        "target_kind": "signal", "signal_key": "synthetic-key", "expected_signal_artifact_id": signal_id}
    assert by_kind["task"]["external_target"] == {
        "target_kind": "task", "request_id": request_id, "expected_revision": 3}
    assert by_kind["loop"]["external_target"] == {"target_kind": "loop", "loop_artifact_id": loop_id}
    assert by_kind["mention"]["external_target"] == {"target_kind": "message", "message_id": 77}
    assert all("source_key" not in item for item in answer["items"])


def test_followups_route_pages_the_scope_and_lists_uncounted_patients(inbox_snapshot):
    first = chat.response(inbox_snapshot, {1, 2}, "followups", "")
    assert first["items"][0]["kind"] == "task" and len(first["items"]) == 100
    assert first["items"][0]["is_archived"] == 0 and "_key" not in first["items"][0]
    assert {item["project_id"] for item in first["items"]} == {1, 2}
    assert [row["project_id"] for row in first["not_counted"]] == [2]
    assert first["not_counted"][0]["fetch_state"] == "incomplete"
    assert first["not_counted"][0]["fetch_reason_label"] and "fetch_reason" not in first["not_counted"][0]
    assert "範囲外" not in json.dumps(first, ensure_ascii=False)
    # The oldest waiting signal comes first within one priority.
    assert [item["item_id"] for item in first["items"][1:3]] == [f"{1:032x}", f"{2:032x}"]
    rest = chat.response(inbox_snapshot, {1, 2}, "followups", "cursor=" + first["next_cursor"])
    assert len(rest["items"]) == 6 and rest["next_cursor"] is None and rest["not_counted"] == []
    seen = [item["item_id"] for item in first["items"] + rest["items"]]
    assert len(seen) == len(set(seen)) == 106
    assert chat.read_subject("followups", "", first) == (None, [2, 1], False)
    only = chat.response(inbox_snapshot, {1, 2}, "followups", "kinds=task")
    assert [item["item_id"] for item in only["items"]] == [f"{200:032x}"]
    everyone = chat.response(inbox_snapshot, None, "followups", "kinds=urgent,task")
    assert [item["kind"] for item in everyone["items"]] == ["urgent", "task"]
    with pytest.raises(ValueError, match="cursor_scope_or_generation_changed"):
        chat.response(inbox_snapshot, {1}, "followups", "cursor=" + first["next_cursor"])
    with pytest.raises(ValueError, match="cursor_scope_or_generation_changed"):
        chat.response(inbox_snapshot, {1, 2}, "followups", "kinds=signal&cursor=" + first["next_cursor"])
    for query in ("kinds=", "kinds=nope", "project=1", "q=試験", "message=1", "kinds=task&kinds=task"):
        with pytest.raises(ValueError, match="bad_arguments"):
            chat.response(inbox_snapshot, {1, 2}, "followups", query)
    with pytest.raises(ValueError, match="bad_arguments"):
        chat.response(inbox_snapshot, {1, 2}, "patients", "kinds=task")


def test_item_route_returns_common_evidence_and_missing_facts(inbox_snapshot):
    item_id = f"{200:032x}"
    answer = chat.response(inbox_snapshot, {1, 2}, "item", "id=" + item_id)
    item = answer["item"]
    assert item["item_id"] == item_id and item["kind"] == "task" and item["project_id"] == 2
    assert item["title"] == "期限のある作業" and item["state"] == "open"
    assert item["evidence"] == [{"kind": "post", "message_id": 55, "source": "根拠の投稿",
                                 "sender_name": "試験 花子", "posted_at": 1000, "text": "合成の依頼本文"}]
    assert item["missing"] == ["依頼の記録は見つかっていません"]
    assert chat.read_subject("item", "id=" + item_id, answer) == (2, [2], False)
    with pytest.raises(ValueError, match="project_not_allowed"):
        chat.response(inbox_snapshot, {1}, "item", "id=" + item_id)
    for query in ("id=short", "id=" + item_id + "&cursor=1", "project=2&id=" + item_id):
        with pytest.raises(ValueError, match="bad_arguments"):
            chat.response(inbox_snapshot, {1, 2}, "item", query)
    with pytest.raises(ValueError, match="bad_arguments"):
        chat.response(inbox_snapshot, {1, 2}, "patients", "id=" + item_id)
    with pytest.raises(ValueError, match="item_not_found"):
        chat.response(inbox_snapshot, {1, 2}, "item", "id=" + "f" * 32)


def test_open_page_index_is_rebuilt_on_existing_ledgers(tmp_path):
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    with store.db:
        store.db.execute("DROP INDEX idx_followup_items_open")
        store.db.execute("CREATE INDEX idx_followup_items_open ON followup_items(closed_at,priority,last_seen_at,project_id)")
    store.close()
    store = ledger.Ledger(str(path))
    try:
        sql = store.db.execute(
            "SELECT sql FROM sqlite_schema WHERE type='index' AND name='idx_followup_items_open'").fetchone()[0]
        assert "first_seen_at" in sql and "item_id" in sql
    finally:
        store.close()


def test_followups_large_scope_is_readable(inbox_snapshot):
    scope = set(range(1000, 2200)) | {1, 2}
    page = chat.response(inbox_snapshot, scope, "followups", "kinds=task")
    assert [item["item_id"] for item in page["items"]] == [f"{200:032x}"]
    assert [row["project_id"] for row in page["not_counted"]] == [2]


def test_existing_followup_items_table_accepts_loop_rows_after_migration(tmp_path):
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    store.close()
    raw = sqlite3.connect(path)
    try:
        sql = raw.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name='followup_items'").fetchone()[0]
        raw.execute("ALTER TABLE followup_items RENAME TO followup_items_new")
        raw.execute(sql.replace("'mention','signal','urgent','task','rx_period','own_unreacted','loop'",
                                "'mention','signal','urgent','task','rx_period','own_unreacted'"))
        raw.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,priority,first_seen_at,last_seen_at) "
                    "VALUES('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','signal:old','signal',1,5,1,1)")
        raw.execute("DROP TABLE followup_items_new")
        raw.commit()
    finally:
        raw.close()
    store = ledger.Ledger(str(path))
    try:
        assert store.db.execute("SELECT item_id FROM followup_items").fetchone()[0] == "a" * 32
        store.db.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,priority,first_seen_at,last_seen_at) "
                         "VALUES('bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb','loop:1','loop',1,8,1,1)")
        store.db.commit()
    finally:
        store.close()


def test_mark_routes_use_the_snapshot_and_the_launch_scope(inbox_snapshot, tmp_path):
    """Through the route wiring: the server's snapshot and scope decide which items can carry a mark."""
    from types import SimpleNamespace
    import homecare_catalog
    import homecare_records
    import homecare_store
    import local_chat_homecare as hc
    registry = homecare_catalog.registry(["pharmacy"])
    path = tmp_path / "homecare.db"
    db = homecare_store.connect(path, registry.modules)
    actor = homecare_records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=registry)["staff_id"]
    db.close()
    server = SimpleNamespace(homecare=path, homecare_registry=registry, snapshot=inbox_snapshot, allowed={1},
                             route_settings=None)
    mine, other, missing = f"{1:032x}", f"{200:032x}", "e" * 32

    def mark(item):
        return hc.answer(server, "POST", "followup.mark", body={"item": item, "action": "confirmed", "actor": actor})

    assert mark(mine)["mark"]["item_id"] == mine
    for item in (other, missing):  # another patient's item and an id that names nothing answer alike
        with pytest.raises(ValueError, match="not_found"):
            mark(item)
    query = "items=" + ",".join((mine, other, missing))
    assert [row["item_id"] for row in hc.answer(server, "GET", "followup-marks", query)["items"]] == [mine]
    server.allowed = {1, 2}
    assert mark(other)["mark"]["item_id"] == other
    server.allowed = {2}  # the scope of this launch, not the scope when the mark was written
    assert [row["item_id"] for row in hc.answer(server, "GET", "followup-marks", query)["items"]] == [other]


def test_item_projects_names_only_items_inside_the_scope(inbox_snapshot):
    import local_chat_homecare as hc
    mine, other, outside, missing = f"{1:032x}", f"{200:032x}", f"{300:032x}", "e" * 32
    asked = [mine, other, outside, missing, mine]
    assert hc.followup_item_ids(inbox_snapshot, {1, 2}, asked) == {mine: 1, other: 2}
    assert hc.followup_item_ids(inbox_snapshot, {1}, asked) == {mine: 1}
    assert hc.followup_item_ids(inbox_snapshot, None, asked) == {mine: 1, other: 2, outside: 3}
    assert hc.followup_item_ids(inbox_snapshot, {1, 2}, []) == {}


# ---- sync: incomplete collection, stable rows, retention ----

def test_a_failing_source_read_closes_nothing(tmp_path, monkeypatch):
    import followup_queue
    led = make_ledger(tmp_path)
    try:
        with led.db:
            led.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'試験 さくら')")
            led.db.execute("INSERT INTO requests(project_id,source_message_id,source_hash,title,due_date,status,"
                           "revision,created_at,updated_at) VALUES(1,1,?,'合成依頼','2000-01-01','open',1,1,1)",
                           ("0" * 64,))
            followup_items.sync(led.db, {}, now=1_790_000_000)
        assert led.db.execute("SELECT kind,closed_at FROM followup_items").fetchone()[:] == ("task", None)

        def broken(*_args, **_kwargs):
            raise sqlite3.OperationalError("synthetic")
        monkeypatch.setattr(followup_queue, "task_due_rows", broken)
        with pytest.raises(sqlite3.Error):
            with led.db:
                followup_items.sync(led.db, {}, now=1_790_000_600)
        assert led.db.execute("SELECT closed_at FROM followup_items").fetchone()[0] is None
    finally:
        led.close()


def test_a_steady_item_is_not_rewritten(tmp_path):
    led = make_ledger(tmp_path)
    try:
        with led.db:
            led.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'試験 さくら')")
            led.artifact_add_tx("signal_v1", _signal(1, "open"), project_id=1,
                                meta={"key": "synthetic-key", "type": "med_followup"})
        followup_items.sync(led.db, {}, now=2000)
        again = followup_items.sync(led.db, {}, now=3000)
        assert again == {"open": 1, "opened": 0, "reopened": 0, "changed": 0, "closed": 0}
        assert led.db.execute("SELECT first_seen_at,last_seen_at FROM followup_items").fetchone()[:] == (2000, 2000)
    finally:
        led.close()


def _task_item(led, due):
    with led.db:
        led.db.execute("INSERT INTO requests(project_id,source_message_id,source_hash,title,due_date,status,"
                       "revision,created_at,updated_at) VALUES(1,1,?,'合成依頼',?,'open',1,1,1)", ("0" * 64, due))


def test_a_priority_change_keeps_the_open_time_and_a_reopen_moves_it(tmp_path):
    """A due date passing raises the priority and moves last_seen_at, but the open episode is the
    same, so a mark made in it still counts; closing and reopening starts a new episode."""
    day = 86400
    today = datetime(2026, 10, 1, 12) - timedelta(hours=9)          # 12:00 JST
    now = (today - datetime(1970, 1, 1)).total_seconds()
    led = make_ledger(tmp_path)
    try:
        with led.db:
            led.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'試験 さくら')")
        _task_item(led, "2026-10-01")
        with led.db:
            followup_items.sync(led.db, {}, now=now)
        row = led.db.execute("SELECT priority,last_seen_at,opened_at FROM followup_items").fetchone()
        assert row[:] == (4, now, now)
        with led.db:
            changed = followup_items.sync(led.db, {}, now=now + day)      # the due date has passed
        assert changed["changed"] == 1
        row = led.db.execute("SELECT priority,last_seen_at,opened_at FROM followup_items").fetchone()
        assert row[:] == (3, now + day, now)
        with led.db:
            led.db.execute("UPDATE requests SET status='done'")
            assert followup_items.sync(led.db, {}, now=now + 2 * day)["closed"] == 1
            led.db.execute("UPDATE requests SET status='open'")
            assert followup_items.sync(led.db, {}, now=now + 3 * day)["reopened"] == 1
        assert led.db.execute("SELECT opened_at FROM followup_items").fetchone()[0] == now + 3 * day
    finally:
        led.close()


def test_page_reports_the_open_time_and_reads_snapshots_without_it(tmp_path):
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    try:
        with store.db:
            store.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'試験 さくら')")
            store.db.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,priority,first_seen_at,"
                             "last_seen_at,closed_at,opened_at) VALUES(?,?,?,?,?,?,?,NULL,?)",
                             ("a" * 32, "task:1", "task", 1, 4, 1000.0, 3000.0, 2000.0))
            _item(store.db, 2, 1)                                     # a row written before opened_at
        snap = ledger.publish_snapshot(str(path), str(tmp_path / "snapshots"))
        items = {i["item_id"]: i for i in chat.response(snap, None, "followups", "")["items"]}
        assert items["a" * 32]["opened_at"] == 2000.0 and items["a" * 32]["last_seen_at"] == 3000.0
        assert items[f"{2:032x}"]["opened_at"] == items[f"{2:032x}"]["last_seen_at"]
        # a snapshot published before the column existed is still read, with last_seen_at as the open time
        old = sqlite3.connect(snap)
        old.execute("ALTER TABLE followup_items DROP COLUMN opened_at")
        old.commit()
        old.close()
        items = {i["item_id"]: i for i in chat.response(snap, None, "followups", "")["items"]}
        assert items["a" * 32]["opened_at"] == 3000.0
    finally:
        store.close()


def test_existing_ledgers_gain_the_open_time_column(tmp_path):
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    with store.db:
        store.db.execute("ALTER TABLE followup_items DROP COLUMN opened_at")
        store.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'試験 さくら')")
        _item(store.db, 1, 1)
    store.close()
    store = ledger.Ledger(str(path))
    try:
        assert "opened_at" in {r[1] for r in store.db.execute("PRAGMA table_info(followup_items)")}
        assert store.db.execute("SELECT opened_at FROM followup_items").fetchone()[0] is None
    finally:
        store.close()


def test_retention_follows_the_setting(tmp_path):
    assert followup_items.retention_s({}) == 180 * 86400
    assert followup_items.retention_s({"followup_items": {"retention_days": 7}}) == 7 * 86400
    assert followup_items.retention_s({"followup_items": {"retention_days": 0}}) == 180 * 86400


@pytest.mark.parametrize("block,ok", [({"retention_days": 30}, True), ({}, True), ({"retention_days": 0}, False),
                                      ({"retention_days": True}, False), ({"retention_days": "30"}, False),
                                      ({"retention_days": 30, "other": 1}, False), ([], False)])
def test_retention_setting_is_a_known_checked_config_item(block, ok):
    import mcs_config
    errors, warnings = mcs_config.validate_config({"mcs_login_id": "u", "mcs_account_user_id": 77,
                                                   "notify_target": "slack", "followup_items": block})
    assert warnings == [] and (errors == []) is ok
    assert ok or errors == ["followup_items: retention_days に1以上の整数だけを指定してください"]


# ---- per-kind counts against the daily digest (#524, #596) ----

def _digest_counts(text):
    """Per-kind counts read from the rendered digest sections that correspond to inbox kinds."""
    def number(pattern):
        found = re.search(pattern, text)
        return int(found.group(1)) if found else 0
    rx = text.split("■ 処方期限の記録", 1)[1].split("\n■", 1)[0] if "■ 処方期限の記録" in text else ""
    return {
        "urgent": number(r"■ 緊急度高 (\d+)件"),
        "mention": number(r"■ 自分宛返信記録なし[^\n]*\n(\d+)件"),
        "task": number(r"・期限切れタスク (\d+)件") + number(r"・本日期限タスク (\d+)件"),
        "signal": number(r"・アラート (\d+)件"),
        "rx_period": sum(line.startswith("・") for line in rx.splitlines()),
        "own_unreacted": number(r"反応なし (\d+)投稿"),
        "loop": number(r"■ 採用を確認するLoop候補 (\d+)件"),
        "notify_review": number(r"■ 通知レベルの見直し (\d+)件"),
    }



def test_per_kind_counts_equal_the_daily_digest_sections(led):
    # Every inbox kind has a digest section here; a kind without one would have to be left out explicitly.
    import notify_digest
    import notify_render
    from notify_testkit import NOW, CLINICAL_BODY, _add_request, _extract, _msg, _patient, _signal_row
    from self_identity import record_station_staff
    _patient(led, 1, name="試験 さくら")
    _patient(led, 2, name="試験 かえで", archived=1)
    today = datetime.fromtimestamp(NOW, followup_items.JST).date()
    _add_request(led, pid=1, src_mid=100, due="2000-01-01")
    _add_request(led, pid=2, src_mid=100, due="2000-01-01")
    _add_request(led, pid=1, src_mid=100, due=today.isoformat())
    _add_request(led, pid=1, src_mid=100, due=(today + timedelta(days=3)).isoformat())
    _signal_row(led, "follow", pid=1, stype="med_followup")
    _signal_row(led, "archived", pid=2, stype="adherence_concern")
    _signal_row(led, "request", pid=1, stype="request_overdue")
    led.db.execute("INSERT INTO artifacts(kind,project_id,content,model,meta,created_at) "
                   "VALUES('signal_v1',1,?,'test',?,?)",
                   (json.dumps({"type": "rx_period_expiry", "state": "open", "project_id": 1,
                                "evidence": {"message_ids": [], "end": (today + timedelta(days=2)).isoformat()}}),
                    json.dumps({"key": "rx", "type": "rx_period_expiry"}), NOW))
    _msg(led, 100, pid=1, body=CLINICAL_BODY, ts=int(NOW) - 3600)
    _msg(led, 101, pid=1, ts=int(NOW) - 3600)
    _msg(led, 102, pid=1, ts=int(NOW) - 3600)
    with led.db:
        led.db.execute("UPDATE messages SET first_seen=?", (NOW - 3600,))
        record_station_staff(led.db, [{"staff_id": 7, "is_self": True}])
        led.db.execute("UPDATE messages SET sender_id=7 WHERE message_id=102")
        led.db.execute("INSERT INTO message_metadata VALUES(102,'capture',?,?,NULL)",
                       (json.dumps({"reactions": {"value": [], "observed_at": NOW - 10}}), NOW - 5))
    _extract(led, 100, {"urgency": "high", "urgency_evidence": [CLINICAL_BODY]}, kind="extract_llm")
    _signal_row(led, "asked", pid=1, mids=[101], stype="pharmacist_request_unanswered")
    led.db.commit()
    led.db.execute("INSERT INTO patient_notify_levels(project_id,level,actor,reason,changed_at,review_after) "
                   "VALUES(1,'digest_only','合成職員','合成の理由',?,?)", (NOW - 1000, NOW - 1))
    cfg = {"signals": {"notify": True}, "metadata_refresh_publish": True}
    with led.db:
        followup_items.sync(led.db, cfg, now=NOW)
    inbox = dict.fromkeys(followup_items.KIND_TITLES, 0)
    for kind, count in led.db.execute(
            "SELECT kind,count(*) FROM followup_items WHERE closed_at IS NULL GROUP BY kind"):
        inbox[kind] = count
    text = notify_render.parts_text(notify_digest.view(led.db, cfg, "", now=NOW)["parts"])
    assert inbox == _digest_counts(text)
    # The synthetic ledger exercises every digest-backed kind except Loop. A valid adoption-eligible
    # Loop candidate depends on semantic thread/policy generations and is covered separately.
    assert all(count for kind, count in inbox.items() if kind != "loop"), inbox    # equality is not 0 == 0


def test_snapshot_without_followup_table_says_not_computed(tmp_path):
    """A snapshot published by v1.3.6 has no follow-up table: the route says so instead of raising or claiming none."""
    import local_chat_homecare as hc
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    try:
        with store.db:
            store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state,fetch_reason) "
                             "VALUES(1,'試験 さくら','incomplete','cap')")
            store.db.execute("DROP TABLE followup_items")
        snapshot = ledger.publish_snapshot(str(path), str(tmp_path / "snapshots"))
    finally:
        store.close()
    page = chat.response(snapshot, {1}, "followups", "")
    assert page["computed"] is False and page["items"] == [] and page["next_cursor"] is None
    assert [row["project_id"] for row in page["not_counted"]] == [1]
    with pytest.raises(ValueError, match="bad_arguments"):
        chat.response(snapshot, {1}, "followups", "kinds=nope")
    assert hc.followup_item_ids(snapshot, {1}, ["a" * 32]) == {}


def test_followups_page_says_computed_when_the_table_exists(inbox_snapshot):
    assert chat.response(inbox_snapshot, {1}, "followups", "kinds=task")["computed"] is True


def test_due_notify_level_review_surfaces_and_clears(tmp_path):
    """A patient whose notification level review is due gets an inbox item; re-setting the level closes it."""
    led = make_ledger(tmp_path)
    try:
        with led.db:
            led.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'合成患者')")
            led.db.execute("INSERT INTO patient_notify_levels(project_id,level,actor,reason,changed_at,review_after) "
                           "VALUES(1,'digest_only','合成職員','合成の理由',1000,2000)")
        first = followup_items.sync(led.db, {}, now=2500)
        assert first["opened"] == 1
        row = led.db.execute("SELECT * FROM followup_items WHERE kind='notify_review'").fetchone()
        assert row is not None and row["project_id"] == 1
        # not yet due -> closes; a fresh review extends the deadline
        with led.db:
            led.db.execute("INSERT INTO patient_notify_levels(project_id,level,actor,reason,changed_at,review_after) "
                           "VALUES(1,'digest_only','合成職員','見直し済み',2600,90000)")
        second = followup_items.sync(led.db, {}, now=3000)
        assert second["closed"] == 1
        # level back to 'all' never surfaces
        with led.db:
            led.db.execute("INSERT INTO patient_notify_levels(project_id,level,actor,reason,changed_at,review_after) "
                           "VALUES(1,'all','合成職員','通知を戻す',91000,92000)")
        followup_items.sync(led.db, {}, now=93000)
        assert led.db.execute("SELECT COUNT(*) FROM followup_items WHERE kind='notify_review' AND closed_at IS NULL").fetchone()[0] == 0
    finally:
        led.close()


"""Synthetic-only patient chat scope, snapshot, cursor and HTTP privacy contracts."""
from email.message import Message
import gzip
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
from types import SimpleNamespace
import shutil
import socket
import re
import subprocess

import pytest

import ledger
import local_chat_view
import local_chat_vocabulary
import mcs_local_chat as chat
import mcs_view
from mcs_contract import project_url
from patient_context import extract_context
from inference_version import CURRENT_VERSION, VERSION_KEY
from semantic_projection import PROJECTION_VERSION


@pytest.fixture
def snapshot(tmp_path):
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    try:
        with store.db:
            for pid, name in ((1, "合成 花子"), (2, "非対象 太郎")):
                station = "合成ステーション" if pid == 1 else "別ステーション"
                store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state,station_name) VALUES(?,?,'incomplete',?)", (pid, name, station))
            for mid in range(1, 124):
                pid = 2 if mid == 123 else 1
                parent = 1 if 61 <= mid <= 115 else None
                body = f'合成記録 {mid} ﾛｷｿﾆﾝ <script>alert(1)</script>'
                if mid == 2:
                    body += '\nSpO2 85%'
                store.db.execute("INSERT INTO messages(message_id,project_id,parent_id,sender_id,sender_name,"
                                 "profession,organization,posted_at_ts,body_text,body_state,content_hash,reply_count) "
                                 "VALUES(?,?,?,7,'合成 看護師','看護師','合成事業所',?,?,'full',?,?)",
                                 (mid, pid, parent, mid // 2, body, f'{mid:064x}', 55 if mid == 1 else 0))
            store.db.execute("UPDATE messages SET body_state='deleted' WHERE message_id=122")
            store.db.execute("UPDATE messages SET posted_at_ts=NULL WHERE message_id=121")
            store.db.execute("INSERT INTO attachments(message_id,name,state,url,local_path,error) VALUES"
                             "(1,'合成資料.pdf','failed','https://private.invalid/signed','/private/file','download_failed'),"
                             "(122,'削除済み資料.pdf','failed',NULL,NULL,'download_failed')")
            for item_id, pid, mid in (("a" * 32, 1, 1), ("b" * 32, 2, 123)):
                store.db.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,message_id,priority,"
                                 "first_seen_at,last_seen_at,opened_at) VALUES(?,?,?,?,?,?,?,?,?)",
                                 (item_id, "urgent:" + str(mid), "urgent", pid, mid, 3, 1.0, 1.0, 1.0))
            for mid, pid in ((1, 1), (122, 1), (123, 2)):
                body = f"病名: 合成疾患{mid}\n合成記録 {mid} ﾛｷｿﾆﾝ <script>alert(1)</script>"
                if mid == 1:
                    body += "\n体温は37.1℃。看護師へ連絡。"
                elif mid == 2:
                    body += "\nSpO2 85%"
                store.db.execute("UPDATE messages SET body_text=? WHERE message_id=?", (body, mid))
                store.artifact_add_tx("extract_v1", json.dumps({"patient_context": extract_context(body)}),
                                      project_id=pid, message_id=mid,
                                      meta={"hash": f"{mid:064x}", VERSION_KEY: CURRENT_VERSION})
            store.artifact_add_tx("canonical_projection", json.dumps({
                "summary": "自由文概要",
                "requests": [{"to": "看護師", "action": "連絡", "evidence": "看護師へ連絡"}],
                "vitals": {"bt": 37.1}}),
                project_id=1, message_id=1,
                meta={"hash": f"{1:064x}", "projection_version": PROJECTION_VERSION,
                      VERSION_KEY: CURRENT_VERSION})
            store.artifact_add_tx("canonical_projection", json.dumps({
                "vitals": {"spo2": 85}, "vital_flags": [{"key": "spo2", "value": 85}]}),
                project_id=1, message_id=2,
                meta={"hash": f"{2:064x}", "projection_version": PROJECTION_VERSION,
                      VERSION_KEY: CURRENT_VERSION})
        yield ledger.publish_snapshot(str(path), str(tmp_path / "snapshots"))
    finally:
        store.close()


def test_patients_scope_and_fold(snapshot):
    view = mcs_view.View(snapshot)
    try:
        got = local_chat_view.patients(view, {1}, query="合成")
        assert [item["project_id"] for item in got["items"]] == [1]
        assert "非対象" not in json.dumps(got, ensure_ascii=False)
        assert local_chat_view.patients(view, set())["items"] == []
        for sort in ("activity", "waiting"):
            match = local_chat_view.patients(view, None, query="合成 １", sort=sort)
            assert [item["project_id"] for item in match["items"]] == [1]
            assert not local_chat_view.patients(view, {2}, query="１", sort=sort)["items"]
            assert not local_chat_view.patients(view, None, query="１１", sort=sort)["items"]
        assert len(local_chat_view.patients(view, None)["items"]) == 2
    finally:
        view.close()


def test_patients_filters_are_scoped_cursorable_and_do_not_treat_unknown_waiting_as_zero(snapshot):
    view = mcs_view.View(snapshot)
    try:
        waiting = local_chat_view.patients(view, None, sort="waiting", filters=["waiting"])
        assert waiting["items"] == []
        missing = local_chat_view.patients(view, None, filters=["summary_missing"])
        assert {row["project_id"] for row in missing["items"]} == {1, 2}
        station = local_chat_view.patients(view, None, station="合成ステーション")
        assert [row["project_id"] for row in station["items"]] == [1]
        page = local_chat_view.patients(view, None, filters=["summary_missing"], sort="name")
        if page["next_cursor"]:
            assert local_chat_view.patients(view, None, filters=["summary_missing"], sort="name",
                                            cursor=page["next_cursor"])["items"] is not None
    finally:
        view.close()


def test_external_preview_payload_pins_the_current_signal_generation(tmp_path):
    from types import SimpleNamespace
    from ops.local_chat import local_chat_requests
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    try:
        with store.db:
            store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state) VALUES(1,'合成 花子','incomplete')")
            old_artifact_id = store.artifact_add_tx("signal_v1", '{"state":"open"}', project_id=1,
                                                    meta={"key": "synthetic-signal"})
            artifact_id = store.artifact_add_tx("signal_v1", '{"state":"open"}', project_id=1,
                                                meta={"key": "synthetic-signal"})
            store.db.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,signal_key,priority,first_seen_at,last_seen_at) "
                             "VALUES('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','signal:synthetic-signal','signal',1,'synthetic-signal',5,1,1)")
        snapshot_path = ledger.publish_snapshot(str(path), str(tmp_path / "snapshots"))
    finally:
        store.close()
    handler = SimpleNamespace(server=SimpleNamespace(allowed=None), user={"staff_id": 7})
    view = mcs_view.View(snapshot_path)
    try:
        with pytest.raises(ValueError, match="signal_changed"):
            local_chat_requests._external_payload(handler, view, {
                "item": "a" * 32, "channel": "phone", "reason": "電話で確認",
                "target_kind": "signal", "signal_key": "synthetic-signal",
                "expected_signal_artifact_id": old_artifact_id})
        payload = local_chat_requests._external_payload(handler, view, {
            "item": "a" * 32, "channel": "phone", "reason": "電話で確認", "note": "合成メモ",
            "target_kind": "signal", "signal_key": "synthetic-signal",
            "expected_signal_artifact_id": artifact_id})
        assert payload["cmd"] == "ops.handled_outside"
        assert payload["expected_signal_artifact_id"] == artifact_id
        assert payload["actor"] == "homecare:7"
        assert local_chat_requests.verify_external_state(payload, view) is None
    finally:
        view.close()


def test_external_preview_uses_the_displayed_task_revision(tmp_path):
    from types import SimpleNamespace
    from ops.local_chat import local_chat_requests
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    try:
        with store.db:
            store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state) VALUES(1,'合成 花子','incomplete')")
            cur = store.db.execute("INSERT INTO requests(project_id,source_message_id,source_hash,title,status,revision,created_at,updated_at) "
                                   "VALUES(1,1,'h','合成作業','open',2,1,1)")
            request_id = cur.lastrowid
            store.db.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,priority,first_seen_at,last_seen_at) "
                             "VALUES('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',?,'task',1,4,1,1)", (f"task:{request_id}",))
        snapshot_path = ledger.publish_snapshot(str(path), str(tmp_path / "snapshots"))
    finally:
        store.close()
    handler = SimpleNamespace(server=SimpleNamespace(allowed=None), user={"staff_id": 7})
    view = mcs_view.View(snapshot_path)
    try:
        body = {"item": "a" * 32, "channel": "fax", "reason": "FAXで回答",
                "target_kind": "task", "request_id": request_id, "expected_revision": 1}
        with pytest.raises(ValueError, match="request_changed"):
            local_chat_requests._external_payload(handler, view, body)
        body["expected_revision"] = 2
        payload = local_chat_requests._external_payload(handler, view, body)
        assert payload["expected_revision"] == 2
        assert local_chat_requests.verify_external_state(payload, view) is None
    finally:
        view.close()


def test_external_preview_and_confirm_reject_an_inactive_loop_candidate(tmp_path):
    from types import SimpleNamespace
    from ops.local_chat import local_chat_requests
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    try:
        with store.db:
            store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state) VALUES(1,'合成 花子','incomplete')")
            loop_id = store.artifact_add_tx("loop_candidate", '{"state":"PROPOSED"}', project_id=1, meta={})
            store.db.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,priority,first_seen_at,last_seen_at) "
                             "VALUES('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',?,'loop',1,8,1,1)", (f"loop:{loop_id}",))
        snapshot_path = ledger.publish_snapshot(str(path), str(tmp_path / "snapshots"))
    finally:
        store.close()
    handler = SimpleNamespace(server=SimpleNamespace(allowed=None), user={"staff_id": 7})
    view = mcs_view.View(snapshot_path)
    try:
        body = {"item": "a" * 32, "channel": "phone", "reason": "電話で確認",
                "target_kind": "loop", "loop_artifact_id": loop_id}
        with pytest.raises(ValueError, match="loop_not_current"):
            local_chat_requests._external_payload(handler, view, body)
        payload = {"cmd": "ops.handled_outside", "project_id": 1, "target_kind": "loop", "loop_artifact_id": loop_id}
        assert local_chat_requests.verify_external_state(payload, view) == "loop_not_current"
    finally:
        view.close()


def test_summary_filters_distinguish_missing_from_stale_rollups(tmp_path):
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    try:
        with store.db:
            store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state) VALUES"
                             "(1,'合成 花子','incomplete'),(2,'合成 太郎','incomplete')")
            store.artifact_add_tx("patient_rollup", "{}", project_id=1, meta={})
        snapshot_path = ledger.publish_snapshot(str(path), str(tmp_path / "snapshots"))
    finally:
        store.close()
    view = mcs_view.View(snapshot_path)
    try:
        assert [row["project_id"] for row in local_chat_view.patients(
            view, None, filters=["summary_missing"])["items"]] == [2]
        assert [row["project_id"] for row in local_chat_view.patients(
            view, None, filters=["summary_stale"])["items"]] == [1]
    finally:
        view.close()


def test_patients_large_scope_is_readable(snapshot):
    view = mcs_view.View(snapshot)
    try:
        scope = set(range(1000, 2200)) | {1}
        assert [item["project_id"] for item in local_chat_view.patients(view, scope)["items"]] == [1]
    finally:
        view.close()


@pytest.mark.parametrize("kind", ["timeline", "search", "thread", "attachments", "evidence", "context"])
def test_every_detail_route_rejects_foreign_patient(snapshot, kind):
    with pytest.raises(ValueError, match="project_not_allowed"):
        chat.response(snapshot, {1}, kind, "project=2&message=123&q=合成")


def test_item_route_resolves_followup_item_without_project_argument(snapshot):
    got = chat.response(snapshot, {1}, "item", "item=" + "a" * 32)
    assert got == {"snapshot": got["snapshot"], "project_id": 1, "message_id": 1, "item_id": "a" * 32}
    with pytest.raises(ValueError, match="project_not_allowed"):
        chat.response(snapshot, {1}, "item", "item=" + "b" * 32)
    with pytest.raises(ValueError, match="bad_arguments"):
        chat.response(snapshot, {1}, "item", "project=1&item=" + "a" * 32)
    with pytest.raises(ValueError, match="bad_arguments"):
        chat.response(snapshot, {1}, "item", "message=1")


@pytest.mark.parametrize("kind", ["thread", "attachments", "evidence"])
def test_message_must_belong_to_patient(snapshot, kind):
    with pytest.raises(ValueError):
        chat.response(snapshot, {1}, kind, "project=1&message=123")


def test_timeline_pages_have_no_gaps_or_duplicates_and_no_replies(snapshot):
    seen, cursor = [], None
    while True:
        query = "project=1" + ("&cursor=" + cursor if cursor else "")
        page = chat.response(snapshot, {1}, "timeline", query)
        seen.extend(row["message_id"] for row in page["items"])
        assert all(row["parent_id"] is None for row in page["items"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == 67
    assert seen[-1] == 121  # unknown posting time is not invented


def test_search_includes_replies_and_normalizes_japanese(snapshot):
    page = chat.response(snapshot, {1}, "search", "project=1&q=ロキソニン")
    assert any(row["parent_id"] == 1 for row in page["items"])
    assert all(row["project_id"] == 1 for row in page["items"])
    assert all("body_html" not in row and "source_url" not in row for row in page["items"])


def test_chats_feed_is_newest_first_across_patients_and_processed(snapshot):
    page = chat.response(snapshot, None, "chats", "")
    assert page["items"], "the feed carries the synthetic posts"
    assert {row["project_id"] for row in page["items"]} == {1, 2}
    assert all(row["parent_id"] is None for row in page["items"])
    times = [(row["posted_at_ts"] if row["posted_at_ts"] is not None else -1, row["message_id"]) for row in page["items"]]
    assert times == sorted(times, reverse=True)
    row = next(item for item in page["items"] if item["message_id"] == 123)
    assert row["patient_name"] == "非対象 太郎"
    first = next(item for item in page["items"] if item["project_id"] == 1)
    assert first["patient_name"] == "合成 花子"
    # The same processing as the room timeline: summary lines, stamps and states ride on every card.
    for key in ("summary_lines", "summary_zones", "stamp_line", "summary_state", "body_text"):
        assert key in first
    assert "非対象" not in json.dumps(
        chat.response(snapshot, {1}, "chats", ""), ensure_ascii=False)
    assert chat.response(snapshot, set(), "chats", "")["items"] == []


def test_chats_feed_surfaces_late_replies_independently(snapshot):
    page = chat.response(snapshot, {1}, "chats", "")
    # The roots-only stream is unchanged: no reply rows in items.
    assert all(row["parent_id"] is None for row in page["items"])
    replies = page["replies"]
    assert replies, "the first page carries the scope's newest replies"
    assert all(row["parent_id"] is not None for row in replies)
    # Root 1 is too old for the first roots page, yet answers to it are new activity.
    assert 1 not in {row["message_id"] for row in page["items"]}
    assert all(row["parent_id"] == 1 for row in replies)
    times = [(row["posted_at_ts"] if row["posted_at_ts"] is not None else -1, row["message_id"]) for row in replies]
    assert times == sorted(times, reverse=True)
    # The card leads with the root's opening lines; a stored root quotes its text.
    card = replies[0]["reply_card"]
    assert card["parent_id"] == 1 and card["sender_name"] == "合成 看護師"
    assert card["snippet"].startswith("病名: 合成疾患1")
    assert replies[0]["parent_available"] is True
    # The same processing as the timeline rides on reply cards too.
    for key in ("summary_lines", "stamp_line", "summary_state", "body_text"):
        assert key in replies[0]
    # Paging older roots does not re-read replies.
    older = chat.response(snapshot, {1}, "chats", "cursor=" + page["next_cursor"])
    assert older["replies"] == [] and older["replies_truncated"] is False
    # The patient filter narrows replies to the patient's rooms exactly like the roots.
    assert all(row["project_id"] == 1 for row in chat.response(snapshot, None, "chats", "project=1")["replies"])
    assert chat.response(snapshot, {2}, "chats", "")["replies"] == []


def test_chats_pages_have_no_gaps_or_duplicates(snapshot):
    seen, cursor = [], None
    while True:
        query = "cursor=" + cursor if cursor else ""
        page = chat.response(snapshot, {1}, "chats", query)
        seen.extend(row["message_id"] for row in page["items"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == 67
    assert chat.read_subject("chats", "", page) == (None, [1], False)


def test_chats_project_filter_narrows_within_the_scope(snapshot):
    page = chat.response(snapshot, None, "chats", "project=2")
    assert [row["message_id"] for row in page["items"]] == [123]
    with pytest.raises(ValueError, match="project_not_allowed"):
        chat.response(snapshot, {1}, "chats", "project=2")
    for query in ("project=abc", "project=%2B1", "q=合成", "message=1", "project=1&message=1"):
        with pytest.raises(ValueError, match="bad_arguments"):
            chat.response(snapshot, None, "chats", query)


FEED_TS = 1797559300


def _feed_snapshot(root, posts, patients=(1, 2), revisions=()):
    """A published synthetic ledger from ``(message_id, project_id, parent_id, posted_at_ts, state)`` rows and
    ``message_revisions`` rows."""
    root.mkdir(parents=True, exist_ok=True)
    path = root / "ledger.db"
    store = ledger.Ledger(str(path))
    try:
        with store.db:
            store.db.executemany("INSERT INTO patients(project_id,patient_name) VALUES(?,?)",
                                 [(pid, f"合成 患者{pid}") for pid in patients])
            store.db.executemany(
                "INSERT INTO messages(message_id,project_id,parent_id,sender_id,sender_name,posted_at_ts,body_text,"
                "body_state,content_hash) VALUES(?,?,?,7,'合成 職員',?,?,?,?)",
                [(mid, pid, parent, ts, f"合成本文 {mid}", state, f"{mid:064x}")
                 for mid, pid, parent, ts, state in posts])
            store.db.executemany("INSERT INTO message_revisions(message_id,seq,content_hash,prev_content_hash,"
                                 "body_state,observed_at) VALUES(?,?,?,?,?,?)", revisions)
        return ledger.publish_snapshot(str(path), str(root / "snapshots"))
    finally:
        store.close()


def _reply_pages(snapshot, allowed, query=""):
    """Every reply page of one chats scope, following ``replies_next_cursor`` from the first page."""
    page = chat.response(snapshot, allowed, "chats", query)
    pages = [page]
    while page["replies_next_cursor"]:
        page = chat.response(snapshot, allowed, "chats",
                             "&".join(filter(None, [query, "replies_cursor=" + page["replies_next_cursor"]])))
        pages.append(page)
    return pages


def test_chats_access_record_names_rooms_shown_only_by_replies(tmp_path):
    # Room 1 fills the roots page; room 2's old root is not on it, but its late reply is.
    posts = [(mid, 1, None, FEED_TS + mid, "full") for mid in range(100, 160)]
    posts += [(1, 2, None, FEED_TS - 100, "full"), (2, 2, 1, FEED_TS + 500, "full")]
    snapshot = _feed_snapshot(tmp_path, posts)
    page = chat.response(snapshot, None, "chats", "")
    assert {row["project_id"] for row in page["items"]} == {1}
    assert [(row["project_id"], row["message_id"]) for row in page["replies"]] == [(2, 2)]
    assert chat.read_subject("chats", "", page) == (None, [1, 2], False)
    # A replies-only page shows no roots: its rooms still come from the replies.
    only = {"items": [], "replies": page["replies"]}
    assert chat.read_subject("chats", "", only) == (None, [2], False)


def test_chats_access_record_does_not_depend_on_the_column_contract(snapshot):
    # S-1: a column names the rooms it read, but the access record still names the rooms the answer showed.
    page = chat.response(snapshot, None, "chats", "project=1")
    assert (page["project_ids"], page["column_state"]) == ([1], "ok")
    bare = {key: value for key, value in page.items() if key not in ("project_ids", "column_state")}
    assert chat.read_subject("chats", "project=1", page) == chat.read_subject("chats", "project=1", bare) == (None, [1], False)
    assert all(row["unit_id"] == 1 for row in page["items"] + page["replies"])
    empty = chat.response(snapshot, None, "chats", "project=999")
    assert empty["column_state"] == "unknown_room"
    assert chat.read_subject("chats", "project=999", empty) == (None, [], False)


def test_chats_reply_page_is_refused_when_the_read_record_fails(tmp_path):
    # S-4 (#1065): a reply page of the feed is answered only after its read is recorded. When the access log
    # cannot be written, the handler answers 503 with a fixed code and no patient text.
    import access_log
    posts = [(1, 1, None, FEED_TS - 10_000, "full")] + [(1000 + n, 1, 1, FEED_TS + n, "full") for n in range(31)]
    snapshot = _feed_snapshot(tmp_path / "feed", posts)
    first = chat.response(snapshot, None, "chats", "")
    assert first["replies_next_cursor"]
    query = "replies_cursor=" + first["replies_next_cursor"]
    writable = tmp_path / "data"
    writable.mkdir()
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory")

    def ask(log_dir):
        obj, sent = handler("/synthetic-capability/api/chats?" + query)
        obj.server = SimpleNamespace(snapshot=snapshot, allowed=None, homecare=None, read_only=False,
                                     tailnet_host="synthetic.invalid", access_log_dir=log_dir)
        obj.user, obj.login, obj.device_policy = {"staff_id": 7}, "nurse@example.invalid", None
        obj._mcs("chats", query)
        status, body = sent[-1][:2]
        return status, body.decode()

    status, body = ask(writable)
    assert status == 200
    assert [row["message_id"] for row in json.loads(body)["replies"]] == [1000]
    views = [entry for entry in access_log.read(writable) if entry.get("op") == "view" and entry.get("kind") == "chats"]
    assert len(views) == 1
    status, body = ask(blocked)
    assert status == 503
    assert json.loads(body) == {"error": "access_log_unavailable"}
    assert "合成本文" not in body


@pytest.mark.parametrize("count,same_time", [(0, False), (1, False), (29, False), (30, False), (31, False),
                                             (51, False), (51, True)])
def test_chats_reply_pages_reach_every_reply_once_in_order(tmp_path, count, same_time):
    posts = [(1, 1, None, FEED_TS - 10_000, "full"), (2, 2, None, FEED_TS - 9_000, "full")]
    posts += [(1000 + n, 1 + n % 2, 1 + n % 2, FEED_TS if same_time else FEED_TS + n, "full") for n in range(count)]
    snapshot = _feed_snapshot(tmp_path, posts)
    pages = _reply_pages(snapshot, None)
    first = pages[0]
    assert first["replies_truncated"] is (count > 30)
    assert [len(page["replies"]) for page in pages] == ([min(count, 30)] + ([count - 30] if count > 30 else []))
    for page in pages[1:]:
        # A continuation carries replies only: the roots stay on their own cursor.
        assert page["items"] == [] and page["next_cursor"] is None
        assert page["replies_truncated"] is (page["replies_next_cursor"] is not None)
    assert pages[-1]["replies_next_cursor"] is None
    seen = [(row["project_id"], row["parent_id"], row["message_id"]) for page in pages for row in page["replies"]]
    expected = sorted(((1 + n % 2, 1 + n % 2, 1000 + n) for n in range(count)),
                      key=lambda key: (FEED_TS if same_time else FEED_TS + key[2] - 1000, key[2]), reverse=True)
    assert seen == expected
    assert all(row["reply_card"]["parent_id"] == row["parent_id"] for page in pages for row in page["replies"])


def test_chats_reply_cursor_is_bound_to_scope_kind_and_generation(tmp_path):
    posts = [(1, 1, None, FEED_TS, "full"), (2, 2, None, FEED_TS, "full")]
    posts += [(1000 + n, 1, 1, FEED_TS + n, "full") for n in range(35)]
    posts += [(3000 + n, 1, None, FEED_TS - n - 1, "full") for n in range(55)]
    snapshot = _feed_snapshot(tmp_path, posts)
    first = chat.response(snapshot, None, "chats", "")
    replies_cursor, roots_cursor = first["replies_next_cursor"], first["next_cursor"]
    assert replies_cursor and roots_cursor
    for allowed, query in ((None, "replies_cursor=" + roots_cursor),             # a roots cursor is not a reply page
                           ({1}, "replies_cursor=" + replies_cursor),            # another room set
                           (None, "project=1&replies_cursor=" + replies_cursor),  # another column
                           (None, "replies_cursor=" + replies_cursor[:-4])):     # a damaged cursor
        with pytest.raises(ValueError, match="cursor_scope_or_generation_changed"):
            chat.response(snapshot, allowed, "chats", query)
    view = mcs_view.View(snapshot)
    try:
        view.meta["generation_id"] = "another-synthetic-generation"
        with pytest.raises(ValueError, match="cursor_scope_or_generation_changed"):
            local_chat_view.chats(view, None, replies_cursor=replies_cursor)
    finally:
        view.close()
    for route, query in (("chats", f"cursor={roots_cursor}&replies_cursor={replies_cursor}"),
                         ("chats", "replies_cursor="), ("timeline", f"project=1&replies_cursor={replies_cursor}")):
        with pytest.raises(ValueError, match="bad_arguments"):
            chat.response(snapshot, None, route, query)
    # Paging older roots neither repeats the replies nor offers their continuation.
    older = chat.response(snapshot, None, "chats", "cursor=" + roots_cursor)
    assert older["replies"] == [] and older["replies_next_cursor"] is None
    assert chat.response(snapshot, set(), "chats", "")["replies_next_cursor"] is None


def test_chats_reply_card_tells_a_deleted_root_from_a_missing_one(tmp_path):
    posts = [(1, 1, None, FEED_TS, "full"), (2, 1, None, FEED_TS + 1, "deleted"),
             (10, 1, 1, FEED_TS + 10, "full"), (11, 1, 2, FEED_TS + 11, "full"), (12, 1, 999, FEED_TS + 12, "full")]
    snapshot = _feed_snapshot(tmp_path, posts)
    replies = {row["message_id"]: row for row in chat.response(snapshot, None, "chats", "")["replies"]}
    stored, deleted = replies[10]["reply_card"], replies[11]["reply_card"]
    assert stored["body_state"] == "full" and stored["snippet"] == "合成本文 1"
    # A deleted root is named as deleted and never quotes its retained text.
    assert deleted["body_state"] == "deleted" and deleted["snippet"] is None
    assert replies[11]["parent_available"] is True
    # A root the collection never stored has no card at all.
    assert replies[12]["reply_card"] is None and replies[12]["parent_available"] is False


def test_changes_panel_pages_past_eight_items_and_counts_from_the_given_moment(tmp_path):
    """The chat column's change panel needs no new argument: api/panel already pages and takes ``since``."""
    posts = [(mid, 1, None, FEED_TS + mid, "deleted") for mid in range(1, 11)]
    # Ten deletions the collector observed one second apart (a revision after a full read).
    revisions = [row for mid in range(1, 11) for row in ((mid, 1, f"{mid:064x}", None, "full", FEED_TS),
                                                          (mid, 2, f"{mid:064x}", f"{mid:064x}", "deleted",
                                                           FEED_TS + 100 + mid))]
    snapshot = _feed_snapshot(tmp_path, posts, revisions=revisions)

    def panel(**params):
        query = "&".join(f"{key}={value}" for key, value in {"project": 1, "section": "changes", **params}.items())
        return chat.response(snapshot, None, "panel", query)["panel"]

    def shown(data):
        return sorted(item["message_id"] for item in data["items"])

    first, second = panel(since=FEED_TS, page=0), panel(since=FEED_TS, page=1)
    assert (first["page"], first["pages"], second["page"]) == (0, 2, 1)
    assert len(first["items"]) == 8 and shown(second) and set(shown(first)).isdisjoint(shown(second))
    assert sorted(shown(first) + shown(second)) == list(range(1, 11))
    # Just before, at and just after one observation: the moment itself counts as "since".
    assert 5 in shown(panel(since=FEED_TS + 104, page=0)) and 5 in shown(panel(since=FEED_TS + 105, page=0))
    assert 5 not in shown(panel(since=FEED_TS + 106, page=0))


def test_chats_is_a_snapshot_route_in_the_read_only_workspace():
    assert "chats" in chat.SNAPSHOT_ROUTES and "chats" in chat.SCOPED_VIEWS


def test_thread_paginates_and_attachment_detail_has_no_paths(snapshot):
    first = chat.response(snapshot, {1}, "thread", "project=1&message=1")
    second = chat.response(snapshot, {1}, "thread", "project=1&message=1&cursor=" + first["next_cursor"])
    assert len(first["items"]) + len(second["items"]) == 55
    assert not ({r["message_id"] for r in first["items"]} & {r["message_id"] for r in second["items"]})
    files = chat.response(snapshot, {1}, "attachments", "project=1&message=1")
    assert files["items"][0]["name"] == "合成資料.pdf"
    assert files["items"][0]["state"] == "failed"
    assert "private" not in json.dumps(files)
    # A failed original can still be checked in its MCS room, the medical-room page derived from the project.
    assert files["items"][0]["mcs_url"] == project_url(1)


def test_deleted_post_hides_retained_body_and_attachment(snapshot):
    result = chat.response(snapshot, {1}, "evidence", "project=1&message=122")["message"]
    assert result["body_text"] is None
    assert result["summary_lines"] == result["patient_context"] == result["attachments"] == []
    assert chat.response(snapshot, {1}, "attachments", "project=1&message=122")["items"] == []


def test_shared_summary_and_stamp_projection(snapshot, monkeypatch):
    monkeypatch.setattr(local_chat_view, "tiered_summary", lambda db, mid, **kwargs: ([f"合成要約 {mid}"], None, ()))
    result = chat.response(snapshot, {1}, "evidence", "project=1&message=1")["message"]
    assert result["summary_lines"] == ["合成要約 1"]
    assert result["stamp_line"] == "スタンプ 未取得"
    assert result["profession"] == "看護師"


def test_local_summary_flattens_embedded_group_lines(snapshot, monkeypatch):
    monkeypatch.setattr(local_chat_view, "tiered_summary",
                        lambda db, mid, **kwargs: (["依頼・指示:\n　・確認\n　・連絡"], None, ()))
    result = chat.response(snapshot, {1}, "evidence", "project=1&message=1")["message"]
    assert result["summary_lines"] == ["依頼・指示:", "　・確認", "　・連絡"]




def test_local_chat_read_route_uses_the_tiered_summary_and_keeps_a_detail_line(snapshot):
    row = chat.response(snapshot, {1}, "evidence", "project=1&message=1")["message"]
    assert row["body_text"].endswith("体温は37.1℃。看護師へ連絡。")
    tiered = row["summary_lines"]
    assert tiered == ["自由文概要", "📌 看護師へ連絡", "🌡 測定: 体温 37.1℃"]
    zones = chat.response(snapshot, {1}, "evidence", "project=1&message=1")["message"]["summary_zones"]
    assert [(zone["key"], [item["text"] for item in zone["items"]]) for zone in zones] == [
        ("headline", ["自由文概要"]), ("action", ["看護師へ連絡"]), ("measurements", ["体温 37.1℃"])]
    carried = chat.response(snapshot, {1}, "evidence", "project=1&message=2")["message"]["summary_lines"]
    assert any("閾値超過の測定値" in line for line in carried)
    assert not any(line.startswith("バイタル・測定:") for line in carried)


def test_cursor_binds_query_patient_and_generation(snapshot):
    page = chat.response(snapshot, None, "timeline", "project=1")
    cursor = page["next_cursor"]
    for route, query in (("timeline", "project=2"), ("search", "project=1&q=合成")):
        with pytest.raises(ValueError, match="cursor_scope_or_generation_changed"):
            chat.response(snapshot, None, route, query + "&cursor=" + cursor)
    view = mcs_view.View(snapshot)
    try:
        view.meta["generation_id"] = "another-synthetic-generation"
        with pytest.raises(ValueError, match="cursor_scope_or_generation_changed"):
            local_chat_view.read(view, {1}, "timeline", 1, cursor=cursor)
    finally:
        view.close()


def test_live_ledger_and_missing_snapshot_are_rejected(tmp_path):
    path = tmp_path / "live.db"
    store = ledger.Ledger(str(path))
    store.close()
    with pytest.raises(ValueError):
        chat.response(path, None, "patients", "")
    with pytest.raises(SystemExit) as error:
        chat.main(["--snapshot", str(tmp_path / "missing.db"), "--all-patients"])
    assert error.value.code == 2


def test_reads_write_nothing_to_the_snapshot(snapshot, monkeypatch):
    # The summary state, reply checks and OCR states read configuration as the chat cards do; nothing is written.
    import mcs_util
    monkeypatch.setattr(mcs_util, "load_config", lambda: {})
    path = Path(snapshot)
    before = hashlib.sha256(path.read_bytes()).digest()
    for kind, query in (("patients", ""), ("timeline", "project=1"), ("evidence", "project=1&message=1"),
                        ("counts", "project=1"), ("attachments", "project=1&message=1")):
        chat.response(snapshot, {1}, kind, query)
    assert hashlib.sha256(path.read_bytes()).digest() == before


def handler(path, headers=None):
    obj = chat.ChatHandler.__new__(chat.ChatHandler)
    obj.server = SimpleNamespace(server_port=8765, token="synthetic-capability", snapshot="unused", allowed={1}, tailnet_host=None, homecare=None)
    obj.path = path
    obj.headers = Message()
    for name, value in (headers if headers is not None else [("Host", "127.0.0.1:8765")]):
        obj.headers[name] = value
    results = []
    obj._send = lambda *args: results.append(args)
    return obj, results


@pytest.mark.parametrize("headers", [[], [("Host", "evil.invalid:8765")],
    [("Host", "127.0.0.1:8765"), ("Host", "127.0.0.1:8765")],
    [("Host", "127.0.0.1:8765"), ("Origin", "http://evil.invalid")],
    [("Host", "127.0.0.1:8765"), ("Sec-Fetch-Site", "cross-site")],
    [("Host", "127.0.0.1:8765"), ("Sec-Fetch-Site", "same-site")],
    # Only the resident workspace opens a login page for a link in another site; a capability URL never does.
    [("Host", "127.0.0.1:8765"), ("Sec-Fetch-Site", "cross-site"), ("Sec-Fetch-Mode", "navigate"),
     ("Sec-Fetch-Dest", "document")]])
def test_http_rejects_rebinding_and_cross_site(headers):
    obj, result = handler("/synthetic-capability/", headers)
    obj.do_GET()
    assert result[0][0] == 403


@pytest.mark.parametrize("path", ["/", "/wrong/", "/synthetic-capability/../config.json", "/synthetic-capability/style.css/../app.js", "/synthetic-capability/あ"])
def test_http_requires_capability_and_allowlisted_routes(path):
    obj, result = handler(path)
    obj.do_GET()
    assert result[0][0] == 404


def test_assets_are_static_and_patient_text_is_not_html():
    obj, result = handler("/synthetic-capability/")
    obj.do_GET()
    assert result[0][0] == 200
    assert b"synthetic" not in result[0][1]


def test_cross_patient_scope_narrows_the_read_scope(monkeypatch):
    seen = []
    def fake_response(snapshot, allowed, route, query, **_ignored):
        seen.append((route, allowed))
        assert allowed == set(resolved["projects"]) & {1}
        assert _ignored["patient_ids"] == {7}
        if route in ("followups", "board", "people"):
            return {"items": [{"project_id": 1}], "not_counted": [], "next_cursor": None}
        return {"items": [{"id": 1, "total": 1, "sections": [
            {"key": "pharmacy", "entries": [{"project_id": 1}]}]}], "next_cursor": None}
    monkeypatch.setattr(chat, "response", fake_response)
    resolved = {"projects": [1], "patients": [7]}
    monkeypatch.setattr(chat.homecare_api, "read", lambda *args, **kwargs: resolved)
    class FakeDb:
        def close(self):
            pass
    monkeypatch.setattr(chat.homecare_store, "connect_readonly", lambda path: FakeDb())
    for route in ("followups", "summaries", "board", "people"):
        obj, result = handler(f"/synthetic-capability/api/{route}?scope=home")
        obj.server.homecare = "synthetic-homecare.db"
        obj.server.homecare_registry = object()
        obj.do_GET()
        assert result[0][0] == 200
    assert seen == [("followups", {1}), ("summaries", {1}), ("board", {1}), ("people", {1})]
    resolved["projects"] = []
    obj, result = handler("/synthetic-capability/api/followups?scope=home")
    obj.server.homecare = "synthetic-homecare.db"
    obj.server.homecare_registry = object()
    obj.do_GET()
    assert result[0][0] == 200 and seen[-1] == ("followups", set())


@pytest.mark.parametrize("projects", [[], [2]])
def test_empty_ledger_intersection_reads_no_rooms(snapshot, monkeypatch, projects):
    # Exercise the real SQL scope, including follow-up counts and incomplete rooms.
    obj, _ = handler("/synthetic-capability/")
    obj.server.homecare = "synthetic-homecare.db"
    obj.server.homecare_registry = object()
    monkeypatch.setattr(chat.homecare_api, "read", lambda *a, **kw: {"projects": projects, "patients": []})
    monkeypatch.setattr(chat.homecare_store, "connect_readonly", lambda path: SimpleNamespace(close=lambda: None))
    obj.user = None
    for route in ("patients", "followups"):
        query = "scope=home"
        allowed, patient_ids = obj._read_scope(route, query, {1})
        assert allowed == set() and patient_ids == set()
        reply = chat.response(snapshot, allowed, route, query)
        assert reply["items"] == [] and reply["next_cursor"] is None
        if route == "followups":
            assert reply["not_counted"] == [] and reply["counts"] == {}


def test_manual_actor_does_not_block_place_scopes_or_authorize_mine(monkeypatch):
    def fake_response(snapshot, allowed, route, query, **_ignored):
        return {"items": [], "not_counted": [], "next_cursor": None}
    monkeypatch.setattr(chat, "response", fake_response)
    seen = []
    def fake_read(db, route, params, **kwargs):
        seen.append(params)
        return {"projects": [1], "patients": [7]}
    monkeypatch.setattr(chat.homecare_api, "read", fake_read)
    class FakeDb:
        def close(self):
            pass
    monkeypatch.setattr(chat.homecare_store, "connect_readonly", lambda path: FakeDb())
    obj, result = handler("/synthetic-capability/api/followups?scope=home&actor=3")
    obj.server.homecare = "synthetic-homecare.db"
    obj.server.homecare_registry = object()
    obj.do_GET()
    assert result[0][0] == 200
    assert seen == [{"scope": "home"}]
    obj, result = handler("/synthetic-capability/api/followups?scope=mine&actor=3")
    obj.server.homecare = "synthetic-homecare.db"
    obj.server.homecare_registry = object()
    obj.do_GET()
    assert result[0][0] == 400


def test_generation_etag_matches_weak_and_listed_validators():
    etag = '"generation"'
    assert chat.etag_matches('W/"generation"', etag)
    assert chat.etag_matches('"other", "generation"', etag)
    assert chat.etag_matches("*", etag)
    assert not chat.etag_matches('"other"', etag)
    assert not chat.etag_matches(None, etag)


def test_generation_response_is_metadata_only_and_refuses_arguments(snapshot):
    data = chat.response(snapshot, {1}, "generation", "")
    assert sorted(data) == ["generated_at", "generation_id"]
    assert isinstance(data["generation_id"], str) and isinstance(data["generated_at"], (int, float))
    with pytest.raises(ValueError, match="bad_arguments"):
        chat.response(snapshot, {1}, "generation", "project=1")


def test_generation_http_carries_etag_and_answers_not_modified(monkeypatch):
    result_data = {"generation_id": "synthetic-generation", "generated_at": 1793491200}
    monkeypatch.setattr(chat, "response", lambda *args, **kwargs: result_data)
    obj, result = handler("/synthetic-capability/api/generation")
    obj.do_GET()
    assert result == [(200, json.dumps(result_data).encode(), "application/json", (("ETag", '"synthetic-generation"'),))]
    obj, result = handler("/synthetic-capability/api/generation", [("Host", "127.0.0.1:8765"), ("If-None-Match", '"synthetic-generation"')])
    monkeypatch.setattr(chat, "response", lambda *args, **kwargs: result_data)
    obj.do_GET()
    assert result == [(304, b"", "text/plain; charset=utf-8", (("ETag", '"synthetic-generation"'),))]


def test_http_errors_do_not_echo_paths_queries_or_exception(monkeypatch):
    obj, result = handler("/synthetic-capability/api/patients?q=private")
    monkeypatch.setattr(chat, "response", lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("private")))
    obj.do_GET()
    assert result == [(400, b'{"error": "bad_request"}', "application/json")]


@pytest.mark.parametrize("code", ["search_query_empty", "bad_search_filter", "search_cursor_invalid"])
def test_http_passes_fixed_search_codes(monkeypatch, code):
    obj, result = handler("/synthetic-capability/api/sources?project=1&q=")
    monkeypatch.setattr(chat, "response", lambda *args, **kwargs: (_ for _ in ()).throw(ValueError(code)))
    obj.do_GET()
    assert result == [(400, json.dumps({"error": code}).encode(), "application/json")]


def test_http_unreadable_settings_are_unavailable_not_defaults(monkeypatch):
    import mcs_util
    obj, result = handler("/synthetic-capability/api/registered?project=1")
    monkeypatch.setattr(chat, "response", lambda *args, **kwargs: (_ for _ in ()).throw(
        mcs_util.ProviderSettingsUnreadable("provider_settings_unreadable")))
    obj.do_GET()
    assert result == [(503, b'{"error": "config_unreadable"}', "application/json")]


def test_headers_forbid_cache_external_resources_and_embedding():
    obj, _ = handler("/")
    headers = {}
    obj.send_response = lambda status: None
    obj.send_header = lambda key, value: headers.update({key: value})
    obj.end_headers = lambda: None
    obj.wfile = BytesIO()
    chat.ChatHandler._send(obj, 200, b"synthetic")
    assert headers["Cache-Control"] == "no-store"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert headers["X-Frame-Options"] == "DENY"
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    policies = {item.strip() for item in headers["Content-Security-Policy"].split(";")}
    assert {"base-uri 'none'", "connect-src 'self'"} <= policies
    assert not any("Access-Control" in key for key in headers)


def test_server_is_loopback_only_and_capability_changes(monkeypatch):
    addresses = []
    monkeypatch.setattr(chat.ThreadingHTTPServer, "__init__", lambda self, address, handler: addresses.append(address))
    one, two = chat.ChatServer("synthetic", {1}), chat.ChatServer("synthetic", {1})
    assert addresses == [("127.0.0.1", 0), ("127.0.0.1", 0)]
    assert one.token != two.token and len(one.token) >= 40


def test_browser_preconnections_do_not_block_other_clients(monkeypatch):
    assert issubclass(chat.ChatServer, chat.ThreadingHTTPServer)
    assert chat.ChatServer.daemon_threads
    timeouts = []
    obj = chat.ChatHandler.__new__(chat.ChatHandler)
    obj.request = SimpleNamespace(settimeout=timeouts.append)
    obj.server = SimpleNamespace(tailnet_host=None)
    monkeypatch.setattr(chat.BaseHTTPRequestHandler, "setup", lambda self: None)
    obj.setup()
    assert timeouts == [10]


def test_loopback_bind_never_resolves_network_names(monkeypatch):
    bound = []
    monkeypatch.setattr(chat.TCPServer, "server_bind", lambda server: bound.append(server.server_address))
    monkeypatch.setattr("socket.getfqdn", lambda *_: pytest.fail("loopback server must not trigger DNS or mDNS"))
    server = chat.ChatServer.__new__(chat.ChatServer)
    server.server_address = ("127.0.0.1", 12345)
    server.socket_path = None
    server.server_bind()
    assert bound == [("127.0.0.1", 12345)]
    assert (server.server_name, server.server_port) == ("127.0.0.1", 12345)


@pytest.mark.parametrize("args", [[], ["--project", "0"], ["--project", "-1"], ["--all-patients", "--port", "65536"]])
def test_cli_requires_explicit_valid_scope(args):
    with pytest.raises(SystemExit) as error:
        chat.main(["--snapshot", "synthetic", *args])
    assert error.value.code == 2


def test_workspace_help_identifies_the_app_and_the_patient_scope(capsys):
    with pytest.raises(SystemExit) as result:
        chat.main(["--help"])
    assert result.value.code == 0
    help_text = "".join(capsys.readouterr().out.split())
    assert "ケアボード" in help_text and "--project" in help_text and "--all-patients" in help_text
    assert "全患者の閲覧を許可" in help_text and "共用PC" in help_text and "職員認証" in help_text
    assert "利用を推奨" not in help_text
    site = Path(chat.__file__).resolve().parents[1] / "views" / "local_chat"
    page = (site / "index.html").read_text()
    login = (site / "enroll.html").read_text()
    assert "<title>ケアボード</title>" in page and "利用を推奨" not in page
    assert "<title>職員認証 | ケアボード</title>" in login
    assert 'document.title = "職員認証 | ケアボード"' in (site / "resident_session.js").read_text()
    for document in (page, login):
        assert '<meta name="application-name" content="ケアボード">' in document
        assert '<meta name="apple-mobile-web-app-title" content="ケアボード">' in document
        assert '<span>ケアボード</span>' in document


_SCRIPT_ORDER = ("ui_kit.js", "app.js", "panels.js", "ops.js", "boot.js", "today.js",
                 "record_forms.js", "clinical.js", "patient_profile.js", "visit_memos.js", "series.js", "absences.js", "coordination.js", "organizations.js", "relationships.js", "patient_files.js", "patient_visits.js", "facility_residents.js", "facilities.js", "round_planner.js", "staff.js", "urgent.js", "suggestions.js", "schedule_checks.js", "office_status.js", "settings.js", "monthly_outputs.js", "recipient_output.js", "statistics.js", "meetings.js", "schedule.js", "resident_session.js", "homecare.js", "operations.js", "pharmacy_lines.js", "pharmacy_editor.js", "pharmacy_history.js", "pharmacy_insurance.js", "pharmacy_requirements.js", "pharmacy_previsit.js", "pharmacy_records.js", "pharmacy_documents.js", "pharmacy_plans.js", "pharmacy_reports.js", "pharmacy_cooperation.js", "pharmacy.js", "summary.js", "notifications.js", "collab.js", "collab_composer.js", "collab_feed.js", "chat.js")


def test_resident_static_page_preserves_script_and_style_order_with_two_requests():
    assets = chat.local_chat_assets
    html, mime, headers = assets.content("", True, [])
    assert html.count(b"<script ") == html.count(b"<link ") == 1
    assert b'<script src="workspace.js" defer></script>' in html
    assert b'<link rel="stylesheet" href="workspace.css">' in html
    assert mime.startswith("text/html") and ("Vary", "Accept-Encoding") in headers
    js, mime, _ = assets.content("workspace.js", True, [])
    assert mime.startswith("text/javascript")
    assert js == b"\n;\n".join((chat.ASSETS / name).read_bytes() for name in _SCRIPT_ORDER)
    css, mime, _ = assets.content("workspace.css", True, [])
    assert mime.startswith("text/css")
    assert css == b"\n".join((chat.ASSETS / name).read_bytes() for name in ("style.css", "mcs.css", "homecare.css", "patient_profile.css"))
    assert assets.content("", False, ["gzip"])[0] == (chat.ASSETS / "index.html").read_bytes()
    assert assets.content("app.js", True, ["gzip"])[0] == (chat.ASSETS / "app.js").read_bytes()


@pytest.mark.parametrize("route", ["", "workspace.js", "workspace.css"])
def test_resident_compression_is_confined_to_static_files_and_preserves_bytes(route):
    content = chat.local_chat_assets.content
    identity, mime, headers = content(route, True, [])
    for encodings in (["identity"], ["br, gzip;q=0"], ["x-gzip"], [""]):
        assert content(route, True, encodings) == (identity, mime, headers)
    for encodings in (["gzip, deflate, br"], ["br", "GZip"]):
        compressed, kind, extra = content(route, True, encodings)
        assert gzip.decompress(compressed) == identity and kind == mime
        assert ("Content-Encoding", "gzip") in extra and ("Vary", "Accept-Encoding") in extra
    for path in ("../config.json", "enroll.html", "api/session", "api/patients"):
        with pytest.raises(KeyError):
            content(path, True, ["gzip"])


def test_reads_share_a_connection_while_writes_refusals_and_limits_close_it():
    class Probe(chat.ChatHandler):
        KEEPALIVE_REQUESTS = 3

        def do_GET(self):
            timeouts.append(self.request.gettimeout())
            self._send(403 if self.path == "/refused" else 200, b"ok")

        def do_POST(self):
            self._send(200, b"ok")

    def exchange(*requests, peer=SimpleNamespace(login="synthetic@example.invalid")):
        ours, theirs = socket.socketpair()
        with ours, theirs:
            theirs.sendall(b"".join(requests))
            theirs.shutdown(socket.SHUT_WR)
            Probe(ours, ("", 0), SimpleNamespace(tailnet_host=None, https_identity=None), verified_peer=peer)
            ours.close()
            answer = b""
            while chunk := theirs.recv(65536):
                answer += chunk
        # The interim 100 Continue of an Expect header is not an answer.
        return [part for part in answer.split(b"HTTP/1.1 ")[1:] if not part.startswith(b"100 ")]

    def get(path="/"):
        return f"GET {path} HTTP/1.1\r\nHost: synthetic\r\n\r\n".encode()

    post = b"POST / HTTP/1.1\r\nHost: synthetic\r\nContent-Length: 2\r\n\r\n{}"
    timeouts = []
    first, second = exchange(get(), get())
    assert timeouts == [10, 10], "the short idle wait never limits reading or answering a request"
    assert first.startswith(b"200") and b"Connection: close" not in first and second.startswith(b"200")
    refused, = exchange(get("/refused"), get())
    assert refused.startswith(b"403") and b"Connection: close" in refused
    written, = exchange(post, get())
    assert b"Connection: close" in written
    *kept, last = exchange(get(), get(), get(), get())
    assert len(kept) == 2 and all(b"Connection: close" not in answer for answer in kept)
    assert b"Connection: close" in last, "the last answer within the limit says the connection ends"
    closing = b"GET / HTTP/1.1\r\nHost: synthetic\r\nConnection: close\r\n\r\n"
    assert len(exchange(closing, get())) == 1
    # Serve multiplexes several people over its upstream connection: never keep it open.
    alone, = exchange(get(), get(), peer=None)
    assert b"Connection: close" in alone
    # An unread request body must never be parsed as the next request.
    for header in (b"Content-Length: 5\r\n", b"Transfer-Encoding: chunked\r\n", b"Expect: 100-continue\r\n"):
        smuggled = b"GET / HTTP/1.1\r\nHost: synthetic\r\n" + header + b"\r\n" + get("/refused")
        answers = exchange(smuggled, get())
        assert len(answers) == 1 and answers[0].startswith(b"200") and b"Connection: close" in answers[0]


def test_resident_bundles_carry_one_tag_per_representation():
    content = chat.local_chat_assets.content
    for route in ("workspace.js", "workspace.css"):
        plain, _, plain_headers = content(route, True, [])
        packed, _, packed_headers = content(route, True, ["gzip"])
        tags = dict(plain_headers)["ETag"], dict(packed_headers)["ETag"]
        assert tags[0] != tags[1] and all(re.fullmatch(r'"[0-9a-f]{32}"', tag) for tag in tags)
        assert tags[0] == '"' + hashlib.sha256(plain).hexdigest()[:32] + '"'
        assert dict(plain_headers)["Cache-Control"] == "private, no-cache"
    assert "ETag" not in dict(content("", True, ["gzip"])[2])
    assert content("app.js", False, [])[2] == ()


def test_page_loads_scripts_in_dependency_order():
    """The controls are wired before the session starts, and all screens register before DOMContentLoaded."""
    html = (chat.ASSETS / "index.html").read_text()
    assert tuple(re.findall(r'<script src="([^"]+)" defer></script>', html)) == _SCRIPT_ORDER
    assert all(name in {asset for asset, _ in chat.FILES.values()} for name in _SCRIPT_ORDER)


def test_nodelist_results_are_spread_before_array_methods():
    """A browser NodeList has no map/filter/find. Spread querySelectorAll results before array methods."""
    methods = ("map", "filter", "find", "some", "every", "slice", "at", "flatMap", "reduce",
               "join", "sort", "reverse", "concat", "indexOf", "findIndex", "findLast", "includes")
    method_re = "|".join(methods)
    direct = re.compile(r"querySelectorAll\((?:[^()]|\([^()]*\))*\)\s*\.\s*(?:" + method_re + r")\s*\(")
    alias = re.compile(r"(?:const|let|var)\s+(\w+)\s*=\s*([^;\n]*)querySelectorAll\(")
    for name in _SCRIPT_ORDER:
        source = (chat.ASSETS / name).read_text()
        offenders = []
        offenders += [m.start() for m in direct.finditer(source)]
        for match in alias.finditer(source):
            if match.group(2).lstrip().startswith("["):
                continue  # spread first: the result is a real array
            uses = re.compile(r"\b" + re.escape(match.group(1)) + r"\s*\.\s*(?:" + method_re + r")\s*\(")
            offenders += [m.start() for m in uses.finditer(source)]
        lines = sorted(source.count("\n", 0, at) + 1 for at in offenders)
        assert not lines, f"{name}: spread querySelectorAll results before array methods (lines {lines})"


def test_browser_dom_contracts():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is optional; browser DOM contract checks require it")
    for names in (tuple(name for name in _SCRIPT_ORDER if not name.startswith("pharmacy")), _SCRIPT_ORDER):
        run = subprocess.run([node, str(Path(__file__).with_name("local_chat_dom_checks.js")),
                              *(str(chat.ASSETS / name) for name in names)],
                             capture_output=True, text=True,
                             env={**os.environ, "MCS_LOCAL_CHAT_VOCABULARY": json.dumps(local_chat_vocabulary.payload())})
        # The failing checks name themselves on stderr; the report carries them.
        assert run.returncode == 0, run.stderr[-20000:] or run.stdout[-2000:]


def test_patient_header_context_is_scoped_grounded_and_readonly(snapshot):
    before = hashlib.sha256(Path(snapshot).read_bytes()).digest()
    data = chat.response(snapshot, {1}, "context", "project=1")
    text = json.dumps(data, ensure_ascii=False)
    assert "合成疾患1" in text
    assert "合成疾患122" not in text  # deleted source
    assert "合成疾患123" not in text  # different patient
    assert "source_url" not in text and "local_path" not in text
    assert data["sections"][0]["label"] == "主病名"
    assert data["sections"][0]["items"][0]["evidence"].startswith("病名:")
    assert hashlib.sha256(Path(snapshot).read_bytes()).digest() == before
    assert chat.response(snapshot, {2}, "context", "project=2")["sections"]
    with pytest.raises(ValueError):
        chat.response(snapshot, {1}, "context", "project=1&message=123")


@pytest.mark.parametrize("body,category,heading", [
    ("アレルギー：なし\n訪問しました。体温36.5℃。朝食は全量。", "allergies", "アレルギー：なし"),
    ("アレルギー：なし\nただし家族から合成薬による発疹の情報あり。確認中。", "allergies", "アレルギー：なし"),
    ("服薬管理: 家族が管理\n本日は合成の訪問記録。", "medication_management", "服薬管理: 家族が管理"),
    ("既往歴\n合成疾患の治療歴。\n後続の記録。", "history", None),
])
def test_multiline_context_never_promotes_unscoped_continuation(body, category, heading):
    original = extract_context(body)[0]
    assert original["category"] == category
    projected = local_chat_view._context_item(original, category)
    assert projected["source_evidence"] == body
    assert projected["subject"] == "unspecified"
    assert "分類範囲は未確認" in projected["scope_note"]
    assert projected["details"] == []
    assert projected["evidence"] == heading
    assert "訪問しました" not in projected["text"]
    assert "確認中" not in projected["text"]


def test_multiline_context_boundary_applies_to_header_and_message(tmp_path):
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    body = "アレルギー：なし\n訪問しました。体温36.5℃。朝食は全量。"
    try:
        with store.db:
            store.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'合成花子'),(2,'合成太郎')")
            for mid, text in ((1, body), (2, "アレルギー：合成薬Bで発疹")):
                store.db.execute("INSERT INTO messages(message_id,project_id,body_text,body_state,content_hash) "
                                 "VALUES(?,?,?,'full',?)", (mid, mid, text, f"{mid:064x}"))
                store.artifact_add_tx("extract_v1", json.dumps({"patient_context": extract_context(text)}),
                                      project_id=mid, message_id=mid,
                                      meta={"hash": f"{mid:064x}", VERSION_KEY: CURRENT_VERSION})
        snapshot = ledger.publish_snapshot(str(path), str(tmp_path / "snapshots"))
        header = chat.response(snapshot, {1, 2}, "context", "project=1")["sections"][0]["items"][0]
        detail = chat.response(snapshot, {1, 2}, "evidence", "project=1&message=1")["message"]["patient_context"][0]
        assert header["text"] == detail["text"] == "アレルギー：なし"
        assert header["evidence"] == detail["evidence"] == "アレルギー：なし"
        assert header["source_evidence"] == detail["source_evidence"] == body
        other = chat.response(snapshot, {1, 2}, "context", "project=2")
        assert "合成薬Bで発疹" in json.dumps(other, ensure_ascii=False)
        assert "体温" not in json.dumps(other, ensure_ascii=False)
    finally:
        store.close()


def test_context_retains_wider_published_quote_and_subject():
    quote = "母の記録です。\nアレルギー：なし\nただし合成薬について確認中。"
    item = {"text": "なし", "evidence": "アレルギー：なし", "quote": quote,
            "subject": "unspecified", "reported_subject": "family", "details": []}
    got = local_chat_view._context_item(item, "allergies")
    assert got["text"] == item["text"]
    assert got["evidence"] == item["evidence"]
    assert got["source_evidence"] == quote
    assert got["reported_subject"] == "family"
    assert "原文あり" in got["scope_note"]


@pytest.mark.parametrize("subject", ["family", "patient", "other", "unspecified"])
def test_narrow_context_fact_does_not_take_another_subjects_heading(subject):
    evidence = "アレルギー：なし\n母は合成薬Bで発疹。"
    item = {"text": "母は合成薬Bで発疹。", "evidence": evidence, "subject": subject}
    got = local_chat_view._context_item(item, "allergies")
    assert got["text"] == item["text"]
    assert got["subject"] == subject
    assert got["source_evidence"] == evidence
    assert got["evidence"] is None
    assert got["text"] != "アレルギー：なし"


@pytest.mark.parametrize("subject,reported", [("unspecified", None), ("unspecified", "unspecified"),
    ("unspecified", "family"), ("family", "family"), ("patient", "patient"), ("other", "other")])
def test_multiline_derived_record_stays_out_of_classified_text(subject, reported):
    evidence = "アレルギー：なし\n母は合成薬Eで発疹。"
    item = {"text": "なし\n母は合成薬Eで発疹。", "evidence": evidence, "quote": evidence,
            "subject": subject, "reported_subject": reported, "details": []}
    got = local_chat_view._context_item(item, "allergies")
    assert "\n" not in got["text"] and "合成薬E" not in got["text"]
    assert got["subject"] == subject and got["reported_subject"] == reported
    assert got["source_evidence"] == evidence
    assert got["details"] == []


def test_multiline_record_wording_not_in_raw_quote_is_preserved_separately():
    item = {"text": "合成の保存済み記載。\nただし確認中。", "evidence": "確認中。", "subject": "unspecified"}
    got = local_chat_view._context_item(item, "allergies")
    assert got["text"] == "複数行の記録（分類範囲は未確認）"
    assert got["record_text"] == item["text"]
    assert got["source_evidence"] == item["evidence"]


def test_orphan_reply_remains_readable_without_exposing_foreign_parent(tmp_path):
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    try:
        with store.db:
            store.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'合成'),(2,'別患者')")
            store.db.execute("INSERT INTO messages(message_id,project_id,parent_id,body_text,body_state) VALUES"
                             "(7,1,999,'合成の孤立した返信','full'),(999,2,NULL,'別患者の本文','full')")
        snapshot = ledger.publish_snapshot(str(path), str(tmp_path / "snapshots"))
        data = chat.response(snapshot, {1}, "search", "project=1&q=合成")
        assert data["items"][0]["parent_available"] is False
        assert "別患者" not in json.dumps(data, ensure_ascii=False)
        evidence = chat.response(snapshot, {1}, "evidence", "project=1&message=7")
        assert evidence["message"]["body_text"] == "合成の孤立した返信"
        assert chat.response(snapshot, {1}, "thread", "project=1&message=7")["items"] == []
    finally:
        store.close()


def test_sections_list_every_card_view_including_measurements():
    keys = [item["key"] for item in chat.response("unused", {1}, "sections", "")["items"]]
    assert keys[0] == "summary" and "previsit" in keys and "timeline" in keys and "signals" in keys
    assert "measurements" in keys and "meds" not in keys


@pytest.mark.parametrize("section", [item["key"] for item in local_chat_view.sections()["items"]])
def test_panel_reuses_card_views_scoped_and_readonly(snapshot, section):
    before = hashlib.sha256(Path(snapshot).read_bytes()).digest()
    data = chat.response(snapshot, {1}, "panel", f"project=1&section={section}")
    assert data["section"] == section and data["panel"]["title"]
    text = json.dumps(data, ensure_ascii=False)
    assert "非対象" not in text and "合成疾患123" not in text
    assert all(set(item) <= {"group", "text", "quotes", "source", "message_id"} for item in data["panel"]["items"])
    with pytest.raises(ValueError, match="project_not_allowed"):
        chat.response(snapshot, {1}, "panel", f"project=2&section={section}")
    assert hashlib.sha256(Path(snapshot).read_bytes()).digest() == before


def test_panel_medication_view_is_bound_to_one_post_of_the_patient(snapshot):
    data = chat.response(snapshot, {1}, "panel", "project=1&section=meds&message=1")
    assert data["panel"]["title"].endswith("選択した投稿の薬剤")
    for query in ("project=1&section=meds", "project=1&section=meds&message=123",
                  "project=1&section=summary&message=1"):
        with pytest.raises(ValueError):
            chat.response(snapshot, {1}, "panel", query)


@pytest.mark.parametrize("route,query", [
    ("panel", "project=1&section=unknown"), ("panel", "project=1&section=summary&page=-1"),
    ("panel", "project=1&section=summary&page=x"), ("panel", "project=1&section=background&role=nope"),
    ("panel", "project=1&section=summary&q=合成"), ("timeline", "project=1&section=summary"),
    ("timeline", "project=1&page=1"), ("patients", "role=pharmacy")])
def test_panel_arguments_are_strict(snapshot, route, query):
    with pytest.raises(ValueError):
        chat.response(snapshot, {1}, route, query)


@pytest.mark.parametrize("last_run, errors, definite", [(None, [], False), (1.0, ["synthetic"], False), (1.0, [], True)])
def test_empty_signal_list_is_definite_only_after_a_complete_readable_run(monkeypatch, last_run, errors, definite):
    import mcs_signals
    monkeypatch.setattr(mcs_signals, "current_open", lambda *_args, **_kw: {
        "items": [], "pipeline_last_run_at": last_run, "truncated": False, "returned": 0, "total": 0, "errors": errors})
    view = local_chat_view._signals(SimpleNamespace(db=None), 1)
    assert (view["empty"] == "未解消シグナルなし。") is definite
    assert definite or view["empty"] == "確認できた範囲では該当なし。"
    assert bool(view["notes"]) is not definite


def test_drug_search_reads_only_the_approved_dictionary(monkeypatch, tmp_path):
    import drug_catalog
    import mcs_util
    from medications_testkit import _source_document

    document = _source_document()
    document["entries"][0]["products"] = [{"medicine": "900000001", "name": "架空製品錠5mg", "unit": "錠", "form_code": "1"}]
    raw = json.dumps(document, ensure_ascii=False).encode()
    (tmp_path / "catalog.json").write_bytes(raw)
    (tmp_path / "catalog.json").chmod(0o600)
    cfg = {"drug_map": {"path": str(tmp_path / "catalog.json"), "sha256": hashlib.sha256(raw).hexdigest()}}
    monkeypatch.setattr(mcs_util, "load_config", lambda: cfg)
    data = chat.response("unused", {1}, "drugs", "q=架空製品")
    assert data == {"status": "active", "items": [{"code": "900000001", "code_system": drug_catalog.CODE_SYSTEM,
                                                   "name": "架空製品錠5mg", "generic_name": None, "unit": "錠"}]}
    monkeypatch.setattr(mcs_util, "load_config", lambda: {})
    assert chat.response("unused", {1}, "drugs", "q=架空") == {"status": "unconfigured", "items": []}
    for query in ("q=", "q=架空&project=1", "q=架空&cursor=x"):
        with pytest.raises(ValueError):
            chat.response("unused", {1}, "drugs", query)


def test_visit_brief_route_is_scoped_and_takes_the_last_visit_time(snapshot, monkeypatch):
    import mcs_util
    monkeypatch.setattr(mcs_util, "load_config", lambda: {})
    data = chat.response(snapshot, {1}, "brief", "project=1&since=1793458800")
    assert data["since"] == 1793458800 and data["snapshot"]["generation_id"]
    assert [section["key"] for section in data["sections"]][-1] == "signals"
    assert chat.response(snapshot, {1}, "brief", "project=1")["since"] is None
    with pytest.raises(ValueError, match="project_not_allowed"):
        chat.response(snapshot, {1}, "brief", "project=2")
    for query in ("project=1&since=nan", "project=1&since=-1", "project=1&since=1.5", "project=1&message=1",
                  "project=1&q=x", "since=1"):
        with pytest.raises(ValueError):
            chat.response(snapshot, {1}, "brief", query)
    with pytest.raises(ValueError):
        chat.response(snapshot, {1}, "timeline", "project=1&since=1")


def test_context_panel_rows_keep_their_source_post_for_the_open_button(snapshot):
    items = chat.response(snapshot, {1}, "panel", "project=1&section=background")["panel"]["items"]
    assert 1 in {item["message_id"] for item in items}
    import notify_views
    view = mcs_view.View(snapshot)
    try:
        card = notify_views.patient_context_list(view.db, 1, "background", cfg={}, since=0,
                                                 now=view.meta["generated_at"], first_view=True)
    finally:
        view.close()
    assert all("message_id" not in item for item in card["items"])  # chat cards are unchanged


def test_attachment_ocr_rows_open_the_post_that_carries_the_attachment(snapshot, monkeypatch):
    import notify_views
    rows = [{"text": "添付の記録", "message_id": 0, "parent_message_id": 7},
            {"text": "出所のない記録"}]
    monkeypatch.setattr(notify_views, "patient_context_list", lambda *a, **k: {"items": rows})
    items = chat.response(snapshot, {1}, "panel", "project=1&section=background")["panel"]["items"]
    assert [item["message_id"] for item in items] == [7, None]


def test_visit_sheet_pages_count_from_the_same_last_visit(snapshot):
    sheet = chat.response(snapshot, {1}, "panel", "project=1&section=changes&since=1700000000&page=0")["panel"]
    assert any(line.startswith("前回の訪問: ") for line in sheet["head"]), sheet["head"]
    plain = chat.response(snapshot, {1}, "panel", "project=1&section=changes")["panel"]
    assert any(line.startswith("初回（直近7日）") for line in plain["head"]), plain["head"]
    for query in ("project=1&section=summary&since=1", "project=1&section=signals&since=1",
                  "project=1&section=changes&since=-1", "project=1&since=1"):
        with pytest.raises(ValueError):
            chat.response(snapshot, {1}, "panel" if "section" in query else "timeline", query)


@pytest.mark.parametrize("project", ["%2B1", "%201", "1%20", "%EF%BC%91", "1_0", "-1", ""])
def test_a_room_is_named_in_plain_digits_so_the_access_record_names_the_same_room(snapshot, project):
    # int() would read these as a room that read_subject cannot name: the read would go unrecorded.
    with pytest.raises(ValueError, match="bad_arguments"):
        chat.response(snapshot, {1, 10}, "timeline", "project=" + project)
    assert chat.read_subject("timeline", "project=" + project) == (None, [], False)
    assert chat.read_subject("timeline", "project=1") == (1, [1], False)


def test_a_view_that_does_not_exist_is_refused_before_the_room_is_checked(snapshot):
    # Otherwise a refused room would be recorded under whatever view name the request carried.
    with pytest.raises(ValueError, match="unknown_view"):
        chat.response(snapshot, {1}, "synthetic_view", "project=2")
    with pytest.raises(ValueError, match="project_not_allowed"):
        chat.response(snapshot, {1}, "timeline", "project=2")


def _summary_record(slot, entries, **counts):
    return json.dumps({"slot": slot, "since": 1_000, "until": 4_600, "upcoming": None, "own": "みどり薬局",
                       "total": len(entries) + counts.get("other", 0), "other": 0, "attachment_only": 0,
                       "entries": entries, **counts}, ensure_ascii=False)


def test_summary_screen_lists_records_newest_first_within_the_staff_scope(tmp_path):
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    try:
        with store.db:
            for pid, name in ((1, "合成 花子"), (2, "非対象 太郎")):
                store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state) VALUES(?,?,'incomplete')",
                                 (pid, name))
            store.artifact_add_tx("periodic_summary", _summary_record("2026-12-05T08:00:00+09:00", []))
            for hour in range(9, 21):
                store.artifact_add_tx("periodic_summary", _summary_record(f"2026-12-05T{hour:02d}:00:00+09:00", [
                    {"section": "pharmacy", "project_id": 1, "message_id": 10, "posted_at": 4_000,
                     "summary": "合成薬Aの残薬を確認してほしい"},
                    {"section": "admission", "project_id": 2, "message_id": 11, "posted_at": 4_100, "summary": "入院"},
                    {"section": "unsummarized", "project_id": 1, "message_id": 12, "posted_at": 4_200, "summary": None},
                ], other=3))
        snapshot = ledger.publish_snapshot(str(path), str(tmp_path / "snapshots"))
    finally:
        store.close()
    first = chat.response(snapshot, {1}, "summaries", "")
    assert [item["slot"][11:16] for item in first["items"]] == [f"{h:02d}:00" for h in range(20, 10, -1)]
    newest = first["items"][0]
    assert [(s["key"], s["title"]) for s in newest["sections"]] == [
        ("pharmacy", "薬局に関係する内容"), ("unsummarized", "要約がまだない投稿")]
    assert newest["sections"][0]["entries"][0]["name"] == "合成 花子"
    assert [(s["icon"], s["short"]) for s in newest["sections"]] == [("💊", "薬局"), ("⏳", "要約待ち")]
    assert newest["outside_scope"] == 1 and newest["other"] == 3
    assert "非対象" not in json.dumps(first, ensure_ascii=False)
    assert chat.read_subject("summaries", "", first) == (None, [1], False)
    rest = chat.response(snapshot, {1}, "summaries", "cursor=" + first["next_cursor"])
    assert [item["slot"][11:16] for item in rest["items"]] == ["10:00", "09:00", "08:00"]
    assert rest["next_cursor"] is None and rest["items"][-1]["sections"] == []
    everyone = chat.response(snapshot, None, "summaries", "")["items"][0]
    assert [s["key"] for s in everyone["sections"]] == ["pharmacy", "admission", "unsummarized"]
    assert everyone["outside_scope"] == 0
    for query in ("cursor=abc", "project=1", "q=合成", "message=10"):
        with pytest.raises(ValueError, match="bad_arguments"):
            chat.response(snapshot, {1}, "summaries", query)


def test_morning_rows_share_the_reasons_on_chat_and_screen_and_respect_scope(monkeypatch):
    import periodic_summary_view
    from notify_periodic_summary import brief_rows
    from types import SimpleNamespace

    brief = {"visits": [{"project_id": 1, "visit_time": "09:30",
                        "flags": ["late_task", "recent_post"], "counts": {"late": 2}}],
             "late_projects": [1], "urgent_projects": [2], "addressed_projects": [1, 3],
             "ocr_unacknowledged": 4, "ocr_state": "partial"}
    all_rows = list(brief_rows(brief))
    assert [row["project_id"] for row in all_rows] == [1, 2, 3]
    assert all_rows[0]["reason"] == "期限切れタスク 2件・自分宛返信記録なし・直近の投稿あり"
    assert all_rows[1]["reason"] == "緊急" and all_rows[2]["addressed"]
    opened = []
    monkeypatch.setattr(periodic_summary_view, "project_display_name", lambda _db, pid: opened.append(pid))
    item = periodic_summary_view._item(SimpleNamespace(db=None), 5, {"morning_brief": brief}, {1, 3})
    assert opened == [1, 3] and item["outside_scope"] == 1
    assert periodic_summary_view.listed_projects({"items": [item]}) == [1, 3]
    morning = item["morning_brief"]
    assert morning["rows"][0]["reason"] == all_rows[0]["reason"]
    assert morning["ocr_partial"] and morning["counts"]["ocr_unacknowledged"] == 4


def test_summary_screen_follows_the_configured_switch(monkeypatch):
    import mcs_util
    import periodic_summary_view
    monkeypatch.setattr(mcs_util, "config_read_state", lambda: ({"periodic_summary": {"enabled": True}}, "read"))
    assert periodic_summary_view.enabled() is True
    monkeypatch.setattr(mcs_util, "config_read_state", lambda: ({}, "missing"))
    assert periodic_summary_view.enabled() is False


def test_local_chat_css_custom_properties_are_defined():
    css = (Path(__file__).resolve().parents[2] / "mcs/views/local_chat/style.css").read_text(encoding="utf-8")
    defined = set(re.findall(r"(?m)^\s*(--[A-Za-z0-9-]+)\s*:", css))
    used = set(re.findall(r"var\((--[A-Za-z0-9-]+)", css))
    assert not (used - defined)


def test_collab_feed_grid_areas_do_not_leak_to_other_sections():
    css = (Path(__file__).resolve().parents[2] / "mcs/views/local_chat/homecare.css").read_text(encoding="utf-8")
    for cls, area in (("collab-composer", "create"), ("collab-search-form", "search"), ("feed-groups", "filters")):
        assert re.search(rf"^\.feed-controls > \.{cls} {{ grid-area: {area};", css, re.M)
        assert not re.search(rf"^\.{cls} {{[^}}]*grid-area:", css, re.M)


def test_main_navigation_drops_icons_before_wrapping():
    css = (Path(__file__).resolve().parents[2] / "mcs/views/local_chat/style.css").read_text(encoding="utf-8")
    match = re.search(r"@container main-navigation \(max-width: 65rem\) {([^}]|}(?!@))+", css)
    assert match and ".hc-modes > button .icon" in match.group(0) and "display: none" in match.group(0)
    base = re.search(r"^\.hc-modes > button, \.nav-other > summary \{([^}]+)}", css, re.M)
    assert base and "padding: 5px 9px" in base.group(1)


def test_patient_list_is_one_space_efficient_drawer_on_every_screen():
    css = (Path(__file__).resolve().parents[2] / "mcs/views/local_chat/style.css").read_text(encoding="utf-8")
    body = re.search(r"^body {([^}]+)}", css, re.M)
    assert body and "grid-template-columns: minmax(0, 1fr);" in body.group(1)
    drawer = re.search(r"^\.sidebar {([^}]+)}", css, re.M)
    assert drawer and "position: fixed" in drawer.group(1) and "visibility: hidden" in drawer.group(1)
    assert "transform: translateX(-105%)" in drawer.group(1)
    assert 'body[data-list-kind]:not([data-list-kind="none"]):not([data-directory]) .patients-toggle' in css
    assert re.search(r"^\.patient-filters {[^}]*border: 1px solid var\(--line\)", css, re.M)


def test_main_navigation_prioritizes_daily_work_and_keeps_module_screens_in_menu():
    root = Path(__file__).resolve().parents[2]
    js = (root / "mcs/views/local_chat/homecare.js").read_text(encoding="utf-8")
    css = (root / "mcs/views/local_chat/style.css").read_text(encoding="utf-8")
    assert 'const primaryKeys = ["chats", "today", "patients", "collab", "visits"]' in js
    assert "nav-extra" not in js
    assert "for (const definition of extras) list.append(navButton(definition));" in js
    narrow = re.search(r"@media \(max-width: 899px\) {\s*body:has\(#hc-tools[\s\S]+?\.hc-modes \{ position: fixed", css)
    assert narrow, "small tablets use the same bottom navigation as phones instead of squeezing the patient header"


def test_scope_control_joins_the_main_menu_at_every_width():
    root = Path(__file__).resolve().parents[2]
    html = (root / "mcs/views/local_chat/index.html").read_text(encoding="utf-8")
    js = (root / "mcs/views/local_chat/boot.js").read_text(encoding="utf-8")
    css = (root / "mcs/views/local_chat/style.css").read_text(encoding="utf-8")
    assert html.index('id="hc-modes"') < html.index('id="hc-scope-bar"') < html.index('id="hc-account"') < html.index('id="hc-actor"')
    assert '<details id="hc-account" class="hc-account" hidden>' in html
    assert html.index('id="hc-actor"') < html.index('id="account-settings"') < html.index('id="account-system"') < html.index('id="account-logout"')
    assert 'id="staff-session"' not in html
    assert html.index('id="hc-scope-bar"') < html.index('id="scope-outside"')
    assert "const dock = wideBoard.matches;" not in js
    assert '.app-bar .hc-scope-bar' in css
    assert '.app-bar .scope-choice { flex: 0 1 auto; min-width: 6rem; max-width: 12rem; }' in css


def test_scope_recovery_keeps_navigation_controls_available():
    js = (Path(__file__).resolve().parents[2] / "mcs/views/local_chat/homecare.js").read_text(encoding="utf-8")
    recovery = re.search(r'if \(!options\.some\(option => option\.value === requested\)[\s\S]+?return false;', js)
    assert recovery
    assert recovery.group(0).index('$("hc-tools").hidden = false;') < recovery.group(0).index('shell.heading("範囲を選んでください");')
    assert "renderScreenNav();" in recovery.group(0)
    assert "installAccountMenu();" in recovery.group(0)


def test_scope_compact_label_keeps_the_full_scope_discoverable():
    js = (Path(__file__).resolve().parents[2] / "mcs/views/local_chat/homecare.js").read_text(encoding="utf-8")
    assert "label.replace(/^(施設|ユニット): /, \"\")" in js
    assert 'const title = `患者の範囲: ${label}`;' in js
    assert 'syncScopeName(scope);' in js


def test_patient_drawer_outside_press_and_chat_column_flow():
    root = Path(__file__).resolve().parents[2]
    app = (root / "mcs/views/local_chat/app.js").read_text(encoding="utf-8")
    chat_js = (root / "mcs/views/local_chat/chat.js").read_text(encoding="utf-8")
    assert 'document.addEventListener("pointerdown"' in app
    assert 'shell.openList(false);' in app
    assert 'const keepListOpen = !mobileColumns() && document.body.classList.contains("list-open");' in chat_js
    assert '「一覧」ボタンか、投稿の患者帯を押すと' in chat_js


def test_account_menu_actions_restore_keyboard_focus():
    root = Path(__file__).resolve().parents[2]
    homecare = (root / "mcs/views/local_chat/homecare.js").read_text(encoding="utf-8")
    resident = (root / "mcs/views/local_chat/resident_session.js").read_text(encoding="utf-8")
    assert "function openMenuScreen" in homecare and '$("patient-name").focus({preventScroll: true});' in homecare
    assert 'button.closest(".hc-account, .viewer-account")?.querySelector("summary")' in resident


def test_stale_patient_sheet_layout_hooks_are_removed():
    root = Path(__file__).resolve().parents[2]
    sources = "".join((root / name).read_text(encoding="utf-8") for name in (
        "mcs/views/local_chat/homecare.js", "mcs/views/local_chat/pharmacy.js", "mcs/views/local_chat/style.css"))
    assert "usesPatientSheet" not in sources
    assert "patientSheet" not in sources
    assert "#viewer-tools { display: grid" not in sources


def test_chat_columns_use_available_width_before_scrolling_horizontally():
    css = (Path(__file__).resolve().parents[2] / "mcs/views/local_chat/mcs.css").read_text(encoding="utf-8")
    match = re.search(r"^\.chat-col {([^}]+)}", css, re.M)
    assert match and "flex: 1 0 clamp(310px, 31vw, 420px)" in match.group(1)


def test_directory_search_uses_free_width_and_link_filter_is_labelled():
    css = (Path(__file__).resolve().parents[2] / "mcs/views/local_chat/homecare.css").read_text(encoding="utf-8")
    block = re.search(r"@container patient-directory \(max-width: 60rem\) {([^@]+)", css)
    assert block and "grid-template-columns: minmax(0, 1fr) auto" in block.group(1)
    assert '.directory-filter:not(:empty)::before' in css and 'content: "連携状態"' in css


def test_patient_header_grid_has_a_real_patient_list_track():
    css = (Path(__file__).resolve().parents[2] / "mcs/views/local_chat/patient_profile.css").read_text(encoding="utf-8")
    assert '"list name meta refresh edit"' in css
    assert '"list name refresh edit" "meta meta meta meta"' in css
    assert "grid-template-columns: auto minmax(8rem, 20rem) minmax(0, 1fr) auto auto" in css

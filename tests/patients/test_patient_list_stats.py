"""Patient-list reply stats stay bound to the rollup artifact that proved them."""
import json
import sqlite3
from contextlib import closing

import ledger
import patient_context_view
import patient_list_stats
import rollup
from inference_version import CURRENT_VERSION, VERSION_KEY
from semantic_testkit import _ledger, _message, _patient, _seeded
from test_read_model import _artifact, _db, _hash_of

DIGEST = patient_list_stats.settings_digest({})


def test_rebuild_writes_proof_bound_reply_stats(tmp_path):
    store = _seeded(tmp_path)
    try:
        artifact_id = rollup.rebuild(store, 1, cfg={})
        row = patient_list_stats.current_reply_rows(store.db, [1], DIGEST)[1]
        assert row["rollup_artifact_id"] == artifact_id
        talk = patient_context_view.replies(store.db, 1)
        waiting = patient_context_view._open_requests(talk)
        assert (row["requests"], row["not_found"], row["unknown"]) == (
            len(talk["items"]), len(waiting["unanswered"]), len(waiting["reply_unknown"]))
        assert 1 not in patient_list_stats.projects_missing_current_rows(store.db, DIGEST)
        assert patient_list_stats.current_reply_rows(store.db, [1], "other-settings") == {}
        assert 1 in patient_list_stats.projects_missing_current_rows(store.db, "other-settings")
        with store.db:
            store.db.execute("DELETE FROM artifacts WHERE artifact_id=?", (artifact_id,))
        assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST) == {}
    finally:
        store.close()


def test_legacy_null_body_state_counts_as_full_in_reply_stats(tmp_path):
    store = _db(tmp_path, ())
    try:
        store.save_messages([_message(1, body="架空依頼の確認をお願いします。")], project_id=1)
        _artifact(store, "extract_llm", 1, {"requests": [{"to": "pharmacy", "action": "架空依頼"}]},
                  {"hash": _hash_of(store, 1)})
        with store.db:
            store.db.execute("UPDATE messages SET body_state=NULL WHERE project_id=1")
        rollup.rebuild(store, 1, cfg={})
        row = patient_list_stats.current_reply_rows(store.db, [1], DIGEST)[1]
        talk = patient_context_view.replies(store.db, 1)
        waiting = patient_context_view._open_requests(talk)
        assert len(talk["items"]) == 1
        assert (row["requests"], row["not_found"], row["unknown"]) == (
            len(talk["items"]), len(waiting["unanswered"]), len(waiting["reply_unknown"]))
    finally:
        store.close()


def test_stats_reject_wrong_patient_and_schema_version(tmp_path):
    store = _seeded(tmp_path)
    try:
        artifact_id = rollup.rebuild(store, 1, cfg={})
        assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST)[1]["rollup_artifact_id"] == artifact_id
        with store.db:
            store.db.execute(
                "INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at) "
                "VALUES('patient_rollup',2,NULL,'{}',NULL,?,0)",
                (json.dumps({VERSION_KEY: CURRENT_VERSION}),))
            other_artifact = store.db.execute("SELECT max(artifact_id) FROM artifacts").fetchone()[0]
            store.db.execute("UPDATE patient_list_stats SET rollup_artifact_id=? WHERE project_id=1",
                             (other_artifact,))
        assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST) == {}
        assert 1 in patient_list_stats.projects_missing_current_rows(store.db, DIGEST)
        with store.db:
            store.db.execute("UPDATE patient_list_stats SET rollup_artifact_id=?,schema_version=? WHERE project_id=1",
                             (artifact_id, patient_list_stats.SCHEMA_VERSION + 1))
        assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST) == {}
        assert 1 in patient_list_stats.projects_missing_current_rows(store.db, DIGEST)
    finally:
        store.close()


def test_local_chat_uses_only_proof_bound_stats(tmp_path, monkeypatch):
    import local_chat_view

    store = _seeded(tmp_path)
    try:
        rollup.rebuild(store, 1, cfg={})
        view = type("View", (), {"db": store.db, "meta": {"generation_id": "stats-test-1"}})()
        monkeypatch.setattr(patient_context_view, "replies",
                            lambda *a: (_ for _ in ()).throw(AssertionError("live rebuild")))
        import patient_context_refresh
        monkeypatch.setattr(patient_context_refresh, "inference_coverage",
                            lambda *a, **k: {"complete": True})
        out, kept, _ = local_chat_view._build_replies(view, 1, {})
        assert kept is True and out["state"] == "observed"
        stored = patient_list_stats.current_reply_rows(store.db, [1], DIGEST)[1]
        assert (out["requests"], out["not_found"], out["unknown"]) == (
            stored["requests"], stored["not_found"], stored["unknown"])

        with store.db:
            store.db.execute("UPDATE patient_list_stats SET rollup_artifact_id=-1 WHERE project_id=1")
        view.meta["generation_id"] = "stats-test-2"
        calls = []
        monkeypatch.setattr(patient_context_view, "replies", lambda *a: calls.append(1) or {"items": []})
        out, _, _ = local_chat_view._build_replies(view, 1, {})
        assert calls == [1] and out["requests"] == 0
    finally:
        store.close()


def test_patient_list_reads_proof_bound_message_and_reply_counts(tmp_path, monkeypatch):
    import ledger
    import local_chat_view
    import mcs_view

    (tmp_path / "source").mkdir()
    store = _seeded(tmp_path / "source")
    try:
        rollup.rebuild(store, 1, cfg={})
        digest = patient_list_stats.settings_digest({})
        stored = patient_list_stats.current_reply_rows(store.db, [1], digest)[1]
        snapshot = ledger.publish_snapshot(store.db.execute("PRAGMA database_list").fetchone()[2],
                                           str(tmp_path / "snapshots"))
    finally:
        store.close()
    view = mcs_view.View(snapshot)
    try:
        monkeypatch.setattr(patient_context_view, "replies",
                            lambda *a: (_ for _ in ()).throw(AssertionError("live rebuild")))
        page = local_chat_view.patients(view, None)
        item = next(row for row in page["items"] if row["project_id"] == 1)
        assert item["message_count"] == stored["message_count"]
        assert item["latest_at"] == stored["latest_at"]
        assert (item["replies"]["requests"], item["replies"]["not_found"], item["replies"]["unknown"]) == (
            stored["requests"], stored["not_found"], stored["unknown"])
    finally:
        view.close()


def test_patient_list_falls_back_when_old_snapshot_has_no_stats_table(tmp_path):
    import ledger
    import local_chat_view
    import mcs_view

    (tmp_path / "source").mkdir()
    store = _seeded(tmp_path / "source")
    try:
        with store.db:
            store.db.execute("DROP TABLE patient_list_stats")
        snapshot = ledger.publish_snapshot(store.db.execute("PRAGMA database_list").fetchone()[2],
                                           str(tmp_path / "snapshots"))
    finally:
        store.close()
    view = mcs_view.View(snapshot)
    try:
        page = local_chat_view.patients(view, None)
        assert page["items"] and page["items"][0]["message_count"] is not None
    finally:
        view.close()


def test_deleting_an_old_unreferenced_rollup_keeps_the_current_stats(tmp_path):
    store = _seeded(tmp_path)
    try:
        artifact_id = rollup.rebuild(store, 1, cfg={})
        assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST)
        old_id = store.db.execute(
            "INSERT INTO artifacts(kind,project_id,content,meta,created_at) "
            "VALUES('patient_rollup',1,'{}','{}',0)").lastrowid
        store.db.commit()
        assert old_id != artifact_id
        with store.db:
            store.db.execute("DELETE FROM artifacts WHERE artifact_id=?", (old_id,))
        assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST)[1]["rollup_artifact_id"] == artifact_id
        with store.db:
            store.db.execute("DELETE FROM artifacts WHERE artifact_id=?", (artifact_id,))
        assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST) == {}
    finally:
        store.close()


def test_attachment_writes_invalidate_stats_before_the_next_rebuild(tmp_path):
    store = _seeded(tmp_path)
    try:
        for write in (
                "INSERT INTO attachments(message_id,file_id,state) VALUES(1,'synthetic-file','pending')",
                "UPDATE attachments SET state='downloaded' WHERE message_id=1",
                "DELETE FROM attachments WHERE message_id=1"):
            rollup.rebuild(store, 1, cfg={})
            assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST)
            with store.db:
                store.db.execute(write)
            assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST) == {}
            assert 1 in patient_list_stats.projects_missing_current_rows(store.db, DIGEST)
    finally:
        store.close()


def test_attachment_relisting_and_retries_keep_stats(tmp_path):
    store = _seeded(tmp_path)
    try:
        with store.db:
            store.db.execute("INSERT INTO attachments(message_id,file_id,url,state) "
                             "VALUES(1,'synthetic-file','https://example.invalid/a?sig=1','pending')")
        artifact_id = rollup.rebuild(store, 1, cfg={})
        # a capture relists the file with a freshly signed link; a failed
        # download moves only the retry bookkeeping
        with store.db:
            store.db.execute("UPDATE attachments SET url='https://example.invalid/a?sig=2', "
                             "attempts=attempts+1, next_try=1, error='timeout' WHERE message_id=1")
        assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST)[1]["rollup_artifact_id"] == artifact_id
    finally:
        store.close()


def test_observation_rewrites_keep_stats_and_post_edits_invalidate(tmp_path):
    store = _ledger(tmp_path)
    try:
        patient = _patient(store)
        patient.messages = [_message(1)]
        patient.messages[0].replies = [_message(2, parent=1)]
        store.save_patient(patient, notify={"source": "unread"}, semantic=True)
        artifact_id = rollup.rebuild(store, 1, cfg={})
        # every capture re-saves the posts it lists, rewriting when and how
        # they were seen; none of that is a count input
        store.save_patient(patient)
        with store.db:
            store.db.execute("UPDATE messages SET is_unread=0, first_seen=1, "
                             "updated_seen=updated_seen+1, notified_at=1, "
                             "notify_age_excluded=1 WHERE project_id=1")
        assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST)[1]["rollup_artifact_id"] == artifact_id
        for write in ("UPDATE messages SET body_text='合成の訂正' WHERE message_id=2",
                      "UPDATE messages SET reply_count=reply_count+1 WHERE message_id=1"):
            rollup.rebuild(store, 1, cfg={})
            assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST)
            with store.db:
                store.db.execute(write)
            assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST) == {}
            assert 1 in patient_list_stats.projects_missing_current_rows(store.db, DIGEST)
    finally:
        store.close()


def test_every_post_and_attachment_column_is_a_stats_input_or_bookkeeping(tmp_path):
    from ledger_table_ddl import _STATS_ATTACHMENT_INPUTS, _STATS_MESSAGE_INPUTS

    # A new column must be placed on one side, or a count input it adds
    # would never invalidate the cached row.
    bookkeeping = {"messages": {"is_unread", "first_seen", "updated_seen", "notify_age_excluded",
                                "notified_at"},
                   "attachments": {"attachment_id", "url", "created_at", "attempts", "next_try",
                                   "error"}}
    inputs = {"messages": set(_STATS_MESSAGE_INPUTS), "attachments": set(_STATS_ATTACHMENT_INPUTS)}
    store = _ledger(tmp_path)
    try:
        for table in inputs:
            columns = {row[1] for row in store.db.execute(f"PRAGMA table_info({table})")}
            assert not inputs[table] & bookkeeping[table]
            assert inputs[table] | bookkeeping[table] == columns
    finally:
        store.close()


def test_reopening_the_ledger_installs_changed_stats_triggers_once(tmp_path):
    from ledger_table_ddl import PATIENT_LIST_STATS_TRIGGERS

    path = tmp_path / "ledger.db"
    ledger.Ledger(str(path)).close()
    with closing(sqlite3.connect(path)) as raw, raw:
        raw.execute("DROP TRIGGER patient_list_stats_messages_update")
        raw.execute("CREATE TRIGGER patient_list_stats_messages_update AFTER UPDATE ON messages BEGIN "
                    "DELETE FROM patient_list_stats WHERE project_id IN (NEW.project_id,OLD.project_id); END")

    def opened():
        ledger.Ledger(str(path)).close()
        with closing(sqlite3.connect(path)) as raw:
            installed = dict(raw.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'").fetchall())
            return raw.execute("PRAGMA schema_version").fetchone()[0], installed

    before = sqlite3.connect(path)
    with closing(before):
        outdated = before.execute("PRAGMA schema_version").fetchone()[0]
    replaced, installed = opened()
    assert replaced > outdated
    assert {name: installed.get(name) for name in PATIENT_LIST_STATS_TRIGGERS} == PATIENT_LIST_STATS_TRIGGERS
    # an unchanged definition is left alone: reopening moves no schema cookie
    assert opened()[0] == replaced
    assert opened()[0] == replaced


def test_input_writes_invalidates_stats_before_the_next_rebuild(tmp_path):
    store = _seeded(tmp_path)
    try:
        rollup.rebuild(store, 1, cfg={})
        assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST)
        with store.db:
            store.db.execute("INSERT INTO messages(message_id,project_id) VALUES(99,1)")
        assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST) == {}
        assert store.db.execute("SELECT count(*) FROM patient_list_stats").fetchone()[0] == 0

        artifact_id = rollup.rebuild(store, 1, cfg={})
        assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST)[1]["rollup_artifact_id"] == artifact_id
        with store.db:
            store.db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,meta,created_at) "
                             "VALUES('loop_candidate',1,1,'{}','{}',0)")
        assert patient_list_stats.current_reply_rows(store.db, [1], DIGEST) == {}
        assert 1 in patient_list_stats.projects_missing_current_rows(store.db, DIGEST)
    finally:
        store.close()


JST_NOON_BASE = 1796698800


def _future_reply_case(store, base, future):
    """One request whose only later post carries a timestamp still ahead of ``base``."""
    from extract_testkit import _hash
    with store.db:
        store.db.execute("UPDATE messages SET posted_at_ts=? WHERE message_id=1", (base - 100,))
        store.db.execute("UPDATE messages SET posted_at_ts=?,sender_id=2 WHERE message_id=2", (future,))
    store.artifact_add(
        "extract_v1", json.dumps({"requests": [{"kind": "rule", "ctx": "合成ルール"}]}),
        project_id=1, message_id=1,
        meta={"hash": _hash(store, 1), VERSION_KEY: CURRENT_VERSION})


def test_reply_stats_expire_with_the_rollup_that_proved_them(tmp_path, monkeypatch):
    import time

    import local_chat_view

    store = _seeded(tmp_path)
    try:
        base = JST_NOON_BASE
        future = base + 200
        _future_reply_case(store, base, future)
        monkeypatch.setattr(time, "time", lambda: base)
        artifact_id = rollup.rebuild(store, 1, cfg={})
        digest = patient_list_stats.settings_digest({})
        stored = patient_list_stats.current_reply_rows(store.db, [1], digest)[1]
        assert stored["valid_until"] == future == json.loads(store.db.execute(
            "SELECT meta FROM artifacts WHERE artifact_id=?", (artifact_id,)).fetchone()[0])["valid_until"]
        assert (stored["requests"], stored["not_found"], stored["unknown"]) == (1, 1, 0)

        import patient_context_refresh
        monkeypatch.setattr(patient_context_refresh, "inference_coverage", lambda *a, **k: {"complete": True})
        view = type("View", (), {"db": store.db, "meta": {"generation_id": "stats-expiry"}})()
        before = local_chat_view._replies(view, 1, ({}, "sig"))
        assert (before["not_found"], before["unknown"]) == (1, 0)

        # The reply's timestamp has arrived: the stored row and the kept result of the same
        # snapshot generation both stop being counts, and the read evaluates the posts again.
        monkeypatch.setattr(time, "time", lambda: future + 1)
        assert patient_list_stats.current_reply_rows(store.db, [1], digest) == {}
        assert 1 in patient_list_stats.projects_missing_current_rows(store.db, digest)
        after = local_chat_view._replies(view, 1, ({}, "sig"))
        assert (after["requests"], after["not_found"], after["unknown"]) == (1, 0, 1)
    finally:
        store.close()


def test_materialized_reply_rows_expire_when_a_future_reply_arrives(tmp_path, monkeypatch):
    import time

    import local_chat_view
    import rollup_builder

    store = _seeded(tmp_path)
    try:
        base = JST_NOON_BASE
        future = base + 200
        _future_reply_case(store, base, future)
        monkeypatch.setattr(time, "time", lambda: base)
        monkeypatch.setattr("mcs_util.load_config", lambda: {})
        request = rollup_builder.build_request_rollup(store.db, 1, cfg={})
        replies_obj = patient_context_view._replies_view(store.db, 1, request)
        waiting = patient_context_view._open_requests(replies_obj)
        with store.db:
            store.db.execute("CREATE TABLE patient_request_rollup(project_id INTEGER PRIMARY KEY,payload TEXT NOT NULL)")
            store.db.execute("CREATE TABLE patient_replies(project_id INTEGER PRIMARY KEY,payload TEXT NOT NULL)")
            store.db.execute("CREATE TABLE patient_reply_counts(project_id INTEGER PRIMARY KEY,requests INTEGER NOT NULL,"
                             "not_found INTEGER NOT NULL,unknown INTEGER NOT NULL,valid_until REAL NOT NULL)")
            store.db.execute("INSERT INTO patient_request_rollup VALUES(?,?)",
                             (1, json.dumps(request, ensure_ascii=False, sort_keys=True)))
            store.db.execute("INSERT INTO patient_replies VALUES(?,?)",
                             (1, json.dumps(replies_obj, ensure_ascii=False, sort_keys=True)))
            store.db.execute("INSERT INTO patient_reply_counts VALUES(?,?,?,?,?)",
                             (1, len(replies_obj["items"]), len(waiting["unanswered"]),
                              len(waiting["reply_unknown"]), replies_obj["valid_until"]))
        payload = json.loads(store.db.execute(
            "SELECT payload FROM patient_request_rollup WHERE project_id=1").fetchone()[0])
        assert payload["valid_until"] == future
        assert tuple(store.db.execute(
            "SELECT requests,not_found,unknown,valid_until FROM patient_reply_counts WHERE project_id=1"
        ).fetchone()) == (1, 1, 0, future)
        cached = patient_context_view.replies(store.db, 1)
        assert len(patient_context_view._open_requests(cached)["unanswered"]) == 1

        import patient_context_refresh
        monkeypatch.setattr(patient_context_refresh, "inference_coverage", lambda *a, **k: {"complete": True})
        view = type("View", (), {"db": store.db, "meta": {"generation_id": "materialized-expiry"}})()
        with store.db:
            store.db.execute("DELETE FROM patient_list_stats")
        before, _, until = local_chat_view._build_replies(view, 1, {})
        assert (before["not_found"], before["unknown"], until) == (1, 0, future)

        monkeypatch.setattr(time, "time", lambda: future + 1)
        assert not rollup_builder.materialized_time_fresh(payload)
        fresh = patient_context_view.replies(store.db, 1)
        waiting = patient_context_view._open_requests(fresh)
        assert (len(fresh["items"]), len(waiting["unanswered"]), len(waiting["reply_unknown"])) == (1, 0, 1)
        after, _, _ = local_chat_view._build_replies(view, 1, {})
        assert (after["requests"], after["not_found"], after["unknown"]) == (1, 0, 1)
    finally:
        store.close()


def test_reply_counts_of_a_snapshot_without_expiry_are_not_used(tmp_path, monkeypatch):
    import time

    import local_chat_view
    import rollup_builder

    store = _seeded(tmp_path)
    try:
        with store.db:
            store.db.execute("CREATE TABLE patient_reply_counts(project_id INTEGER PRIMARY KEY,"
                             "requests INTEGER NOT NULL,not_found INTEGER NOT NULL,unknown INTEGER NOT NULL)")
            store.db.execute("INSERT INTO patient_reply_counts VALUES(1,9,9,9)")
            # The same snapshot's stored evaluations carry no expiry either.
            stale = json.dumps({"generated_at": time.time(), "items": [{"reply_state": None}] * 9,
                                "recent_requests": [{"mid": 1}] * 9})
            for table in ("patient_replies", "patient_request_rollup"):
                store.db.execute(f"CREATE TABLE {table}(project_id INTEGER PRIMARY KEY,payload TEXT NOT NULL)")
                store.db.execute(f"INSERT INTO {table} VALUES(1,?)", (stale,))
        view = type("View", (), {"db": store.db, "meta": {"generation_id": "old-snapshot"}})()
        out, _, _ = local_chat_view._build_replies(view, 1, {})
        assert out["requests"] == len(patient_context_view._replies_view(
            store.db, 1, rollup_builder._build_request_rollup(store.db, 1, cfg={}))["items"]) != 9
    finally:
        store.close()


def test_patient_list_sorts_waiting_and_name_before_paging(tmp_path):
    import ledger
    import local_chat_view
    import mcs_view

    (tmp_path / "source").mkdir()
    store = _seeded(tmp_path / "source")
    try:
        _patient(store, 2)
        rollup.rebuild(store, 1, cfg={})
        rollup.rebuild(store, 2, cfg={})
        with store.db:
            store.db.execute("UPDATE patients SET patient_name='zzz' WHERE project_id=1")
            store.db.execute("UPDATE patients SET patient_name='aaa' WHERE project_id=2")
            store.db.execute("UPDATE patient_list_stats SET not_found=5 WHERE project_id=2")
        snapshot = ledger.publish_snapshot(store.db.execute("PRAGMA database_list").fetchone()[2],
                                           str(tmp_path / "snapshots"))
    finally:
        store.close()
    view = mcs_view.View(snapshot)
    try:
        waiting = local_chat_view.patients(view, None, sort="waiting")
        assert [row["project_id"] for row in waiting["items"]][:2] == [2, 1]
        named = local_chat_view.patients(view, None, sort="name")
        assert [row["project_id"] for row in named["items"]][:2] == [2, 1]
        if named["next_cursor"]:
            following = local_chat_view.patients(view, None, sort="name", cursor=named["next_cursor"])
            assert all(row["project_id"] not in {item["project_id"] for item in named["items"]}
                       for row in following["items"])
    finally:
        view.close()


def test_waiting_sort_puts_patients_without_both_counts_after_the_confirmed_ones(tmp_path, monkeypatch):
    import sqlite3

    import ledger
    import local_chat_view
    import mcs_signals
    import mcs_view
    import signal_list_stats

    (tmp_path / "source").mkdir()
    store = _seeded(tmp_path / "source")
    try:
        for pid in (2, 3, 4):
            _patient(store, pid)
        for pid in (1, 2, 3, 4):
            rollup.rebuild(store, pid, cfg={})
        digest = signal_list_stats.settings_digest(store.db, {})
        with store.db:
            store.db.execute("UPDATE patient_list_stats SET not_found=5 WHERE project_id=2")
            store.db.execute("UPDATE patient_list_stats SET not_found=9 WHERE project_id=3")
            # Patient 3 has no signal row and patient 4 no reply row: neither total is known.
            store.db.executemany(
                "INSERT INTO patient_signal_stats(project_id,schema_version,complete_eval_at,settings_digest,"
                "open_count,built_at) VALUES(?,?,?,?,?,0)",
                [(pid, signal_list_stats.SCHEMA_VERSION, 100.0, digest, count)
                 for pid, count in ((1, 0), (2, 0), (4, 2))])
            store.db.execute("DELETE FROM patient_list_stats WHERE project_id=4")
        snapshot = ledger.publish_snapshot(store.db.execute("PRAGMA database_list").fetchone()[2],
                                           str(tmp_path / "snapshots"))
    finally:
        store.close()
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("DELETE FROM patient_reply_counts WHERE project_id=4")
    monkeypatch.setattr(local_chat_view, "_settings", lambda: ({}, "settings"))
    monkeypatch.setattr(mcs_signals, "complete_eval_at", lambda db: 100.0)
    local_chat_view._CACHE.clear()
    view = mcs_view.View(snapshot)
    try:
        waiting = local_chat_view.patients(view, None, sort="waiting")
        # A live fallback count joins the ordering too, and a confirmed 0 comes before an unknown total.
        assert [row["project_id"] for row in waiting["items"]] == [2, 4, 1, 3]
        by = {row["project_id"]: row for row in waiting["items"]}
        assert by[4]["replies"]["state"] in ("partial", "observed") and by[4]["replies"]["requests"] == 0
        assert by[2]["replies"]["not_found"] == 5
        local_chat_view._CACHE.clear()
        monkeypatch.setattr(patient_context_view, "replies",
                            lambda *a: (_ for _ in ()).throw(AssertionError("outside search")))
        assert local_chat_view.patients(view, None, query="一致しない名前", sort="waiting")["items"] == []
    finally:
        view.close()
        local_chat_view._CACHE.clear()


def test_missing_rows_are_rebuilt_latest_activity_first(tmp_path):
    store = _seeded(tmp_path)
    try:
        for pid in (2, 3):
            _patient(store, pid)
        with store.db:
            store.db.execute("UPDATE messages SET posted_at_ts=1000 WHERE project_id=1")
        store.save_messages([_message(30, pid=3)], project_id=3)
        with store.db:
            store.db.execute("UPDATE messages SET posted_at_ts=2000 WHERE project_id=3")
        for pid in (1, 2, 3):
            rollup.rebuild(store, pid, cfg={})
        # Under other settings every row is missing: the derive step's bounded rebuild
        # reaches the patients the list shows first before the rest (no post: last).
        assert patient_list_stats.projects_missing_current_rows(store.db, "other-settings") == [3, 1, 2]
    finally:
        store.close()

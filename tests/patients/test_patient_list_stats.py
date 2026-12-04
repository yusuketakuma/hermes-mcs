"""Patient-list reply stats stay bound to the rollup artifact that proved them."""
import json

import patient_context_view
import patient_list_stats
import rollup
from inference_version import CURRENT_VERSION, VERSION_KEY
from semantic_testkit import _message, _seeded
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
        out, kept = local_chat_view._build_replies(view, 1, {})
        assert kept is True and out["state"] == "observed"
        stored = patient_list_stats.current_reply_rows(store.db, [1], DIGEST)[1]
        assert (out["requests"], out["not_found"], out["unknown"]) == (
            stored["requests"], stored["not_found"], stored["unknown"])

        with store.db:
            store.db.execute("UPDATE patient_list_stats SET rollup_artifact_id=-1 WHERE project_id=1")
        view.meta["generation_id"] = "stats-test-2"
        calls = []
        monkeypatch.setattr(patient_context_view, "replies", lambda *a: calls.append(1) or {"items": []})
        out, _ = local_chat_view._build_replies(view, 1, {})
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

"""A chat page must match single-post projections without rereading unused status for every post."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import extraction_progress
from inference_version import CURRENT_VERSION, VERSION_KEY
import ledger
import local_chat_view as chat
import mcs_queries
import mcs_view
import message_observations
import patient_context_refresh_readiness as readiness
import patient_context_refresh_sources as sources
import patient_context_refresh_state as state
from patient_context import extract_context
import read_model
import self_identity
from semantic_projection import PROJECTION_VERSION

NOW = 1797559300


class ChatPageReadsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        path = root / "messages.db"
        with closing(ledger.Ledger(str(path))) as store:
            with store.db as db:
                db.executemany("INSERT INTO patients(project_id,patient_name,project_type,karte_id) "
                               "VALUES(?,'合成 試験',?,?)", [(11, "medical", 1), (22, "patient", 1), (33, "medical", 2)])
                db.execute("INSERT INTO patients(project_id,patient_name,is_archived) VALUES(44,'合成 試験',1)")
                rows = [(1, 11, None, "合成 病名: 合成疾患", "full"),
                        (2, 11, None, "合成 体温は37.1℃。看護師へ連絡。", "full"),
                        (3, 22, None, "合成 未取得", "full"),
                        (4, 11, None, "合成 非表示", "deleted"),
                        (5, 11, None, "合成 取得失敗", "full"),
                        (6, 11, 1, "合成 返信", "full"),
                        (7, 11, 1, "合成 未確認", "full"),
                        (8, 33, None, "合成 別室", "full"),
                        (9, 44, None, "合成 保存済み", "full")]
                db.executemany("""INSERT INTO messages(message_id,project_id,parent_id,sender_id,sender_name,
                                  posted_at_ts,body_text,body_state,content_hash)
                                  VALUES(?,?,?,?, '合成 職員',?,?,?,?)""",
                               [(mid, pid, parent, 8 if mid == 6 else 7, NOW + mid, body, state, f"{mid:064x}")
                                for mid, pid, parent, body, state in rows])
                self_identity.record_station_staff(db, [{"staff_id": 8, "is_self": True}, {"staff_id": 7}])
                stamp = {"value": [{"type": "viewed", "count": 2, "self_reacted": True}], "observed_at": NOW}
                captured = json.dumps({"reactions": stamp, "is_pinned": {"value": True, "observed_at": NOW}})
                db.executemany("INSERT INTO message_metadata(message_id,source,content,checked_at,last_error) "
                               "VALUES(?,?,?,?,?)", [(1, "capture", captured, NOW, None),
                                                     (2, "capture", "{}", NOW, None),
                                                     (3, "shadow", captured, NOW, None),
                                                     (5, "capture", "{}", NOW, "fetch_failed"),
                                                     (6, "capture", captured, NOW, None)])
                store.artifact_add_tx("canonical_projection", json.dumps({
                    "requests": [{"to": "看護師", "action": "連絡", "evidence": "看護師へ連絡"}],
                    "vitals": {"bt": 37.1}}), project_id=11, message_id=2,
                    meta={"hash": f"{2:064x}", "projection_version": PROJECTION_VERSION, VERSION_KEY: CURRENT_VERSION})
                for mid, project, digest in ((1, 11, 1), (8, 33, 8), (5, 11, 4)):
                    store.artifact_add_tx("extract_v1", json.dumps({"patient_context": extract_context("病名: 合成疾患")}),
                                          message_id=mid, project_id=project,
                                          meta={"hash": f"{digest:064x}", VERSION_KEY: CURRENT_VERSION})
            snapshot = ledger.publish_snapshot(str(path), str(root / "snapshots"))
        cls.view = mcs_view.View(snapshot)
        cls.addClassCleanup(cls.view.close)

    def test_multi_post_reads_match_individual_evidence_for_all_sources(self):
        for kind, args in (("timeline", {}), ("search", {"query": "合成"}),
                           ("senders", {"query": "職員"}), ("thread", {"message_id": 1})):
            with self.subTest(kind=kind):
                rows = chat.read(self.view, {11, 22}, kind, 11, **args)["items"]
                self.assertGreater(len(rows), 1)
                for row in rows:
                    self.assertIn(row["project_id"], {11, 22})
                    single = chat.read(self.view, {11, 22}, "evidence", row["project_id"],
                                       message_id=row["message_id"])["message"]
                    self.assertEqual(row, single)

    def test_feed_rows_across_rooms_match_single_post_reads(self):
        """One page read for every room must not lend a parent, reply or status to another room."""
        result = chat.chats(self.view, None)
        rows = [*result["items"], *result["replies"]]
        self.assertEqual({row["project_id"] for row in rows}, {11, 22, 33})
        self.assertTrue(result["replies"])
        for row in rows:
            single = chat.read(self.view, None, "evidence", row["project_id"], message_id=row["message_id"])["message"]
            shown = {key: value for key, value in row.items() if key not in ("patient_name", "unit_id", "unit_kind", "reply_card", "room_kind")}
            self.assertEqual(shown, {key: value for key, value in single.items() if key != "room_kind"})

    def test_a_scoped_feed_excludes_archived_rooms_while_a_direct_column_keeps_their_history(self):
        scoped = chat.chats(self.view, {11, 44})
        self.assertEqual({row["project_id"] for row in scoped["items"]}, {11})
        direct = chat.chats(self.view, {44}, project=44)
        self.assertEqual({row["project_id"] for row in direct["items"]}, {44})

    def test_page_checks_status_only_for_visible_messages_without_summary(self):
        statements = []
        self.view.db.set_trace_callback(statements.append)
        try:
            with patch.object(extraction_progress, "message_progresses", wraps=extraction_progress.message_progresses) as progress:
                result = chat.read(self.view, None, "timeline", 11)
        finally:
            self.view.db.set_trace_callback(None)
        rows = {item["message_id"]: item for item in result["items"]}
        self.assertEqual(set(rows), {1, 2, 3, 4, 5})
        self.assertTrue(rows[2]["summary_lines"])
        self.assertIsNone(rows[4]["summary_state"])
        self.assertIsNone(rows[4]["body_text"])
        self.assertTrue(rows[1]["flags"]["pinned"]["value"])
        self.assertEqual(rows[1]["stamps"]["state"], "observed")
        self.assertEqual(rows[3]["stamps"]["state"], "not_fetched")
        self.assertTrue(rows[5]["stamps"]["refresh_failed"])
        self.assertFalse(rows[3]["patient_context"])
        self.assertFalse(rows[5]["patient_context"])
        pending = [row["message_id"] for call in progress.call_args_list for row in call.args[1]]
        self.assertCountEqual(pending, [mid for mid, row in rows.items()
                                       if row["body_state"] != "deleted" and not row["summary_lines"]])
        captures = [q for q in statements if "FROM message_metadata " in q and "source='capture'" in q]
        self.assertEqual(len(captures), 1)
        self.assertIn("message_id IN (", captures[0])
        self.assertFalse(any("source='shadow'" in q for q in statements))

    def test_unprocessed_posts_need_no_checkpoint_or_final_context_hashes(self):
        import extract_llm_progress as progress
        import extract_llm_proofs as proofs
        db = self.view.db
        posts = db.execute("SELECT * FROM messages WHERE message_id IN (1,6,7) ORDER BY message_id").fetchall()
        self.assertEqual(len(posts), 3)
        with patch.object(progress, "_chunk_context", wraps=progress._chunk_context) as final, \
                patch.object(proofs, "_chunk_context", wraps=proofs._chunk_context) as checkpoint:
            page = progress.progress_for_messages(db, posts, model="synthetic")
            self.assertEqual(page, [progress.progress_for_message(db, row, model="synthetic") for row in posts])
            self.assertEqual([(p["completed"], p["total"]) for p in page], [(0, 1)] * 3)
            final.assert_not_called()
            checkpoint.assert_not_called()
        malformed = {**dict(posts[0]), "posted_at": b"invalid"}
        with self.assertRaises(TypeError):
            progress.progress_for_messages(db, [malformed], model="synthetic")
        with self.assertRaises(TypeError):
            progress.progress_for_message(db, malformed, model="synthetic")

    def test_context_checks_a_saved_scope_and_live_status_with_one_read_of_originals(self):
        db = self.view.db
        provenance = state._local_provenance({})
        doc = {"as_of": NOW + 8, "facts": [], "summary": []}
        for cfg, keys, stale in (({}, None, False), ({}, [1, 2], False), (None, [1], True)):
            saved = sources._snapshot(db, 11, {}, hydrate=False, source_keys=keys)
            meta = {"published": True, "contract": state._contract(), "provenance": provenance,
                    "model": provenance["model"], "source_scope": keys, "input_sig": saved["input_sig"],
                    "source_sig": "0" * 64 if stale else saved["source_sig"]}
            with self.subTest(cfg=cfg, keys=keys), patch.object(state, "_shown", return_value=(doc, meta)):
                separate = (readiness.context_view_input(db, 11, cfg=cfg),
                            readiness.inference_coverage(db, 11, cfg or {}))
                # Even a matching signature cannot publish a record without the underlying scans.
                self.assertIsNone(separate[0])
                self.assertFalse(separate[1]["complete"])
                with patch.object(mcs_queries, "patient_context_sources", wraps=mcs_queries.patient_context_sources) as reads:
                    for n in (1, 2):
                        self.assertEqual(readiness.context_view_read(db, 11, cfg=cfg), separate)
                        self.assertEqual(reads.call_count, n)
                        self.assertEqual(reads.call_args.args[1], 11)
                        self.assertFalse(reads.call_args.kwargs["hydrate"])

    def test_missing_extractions_skip_body_probes_without_losing_current_or_stale_evidence(self):
        statements = []
        self.view.db.set_trace_callback(statements.append)
        try:
            records, coverage, _ = read_model._records_coverage(self.view.db, "detail", 11, None)
        finally:
            self.view.db.set_trace_callback(None)
        by_id = {r["message_id"]: r for r in records}
        self.assertTrue(by_id[1]["patient_context"])
        self.assertEqual(by_id[5]["extraction"]["extract_v1"]["state"], "stale")
        self.assertEqual(by_id[4]["state"], "stale")
        self.assertEqual(coverage["collection"]["messages"], len(records))
        for mid in (6, 7):
            self.assertEqual(by_id[mid]["patient_context"], [])
            self.assertEqual(by_id[mid]["state"], "pending")
            self.assertFalse(any("SELECT body_text FROM messages" in sql and f"message_id={mid}" in sql
                                 for sql in statements))
        self.assertIsNot(by_id[6]["extraction"]["extract_llm"], by_id[7]["extraction"]["extract_llm"])

    def test_empty_inputs_share_only_signatures_and_keep_explicit_headings(self):
        with tempfile.TemporaryDirectory() as tmp, closing(ledger.Ledger(str(Path(tmp) / "messages.db"))) as store:
            db = store.db
            with db:
                db.execute("INSERT INTO patients(project_id,patient_name,project_type) VALUES(1,'合成 試験','medical')")
                db.executemany("INSERT INTO messages(message_id,project_id,body_text,body_state,content_hash) "
                               "VALUES(?,1,?,'full',?)", [(mid, f"病名: 合成疾患{mid}", f"{mid:064x}") for mid in (1, 2)])
            with patch.object(mcs_queries, "context_items_signature", wraps=mcs_queries.context_items_signature) as items, \
                    patch.object(mcs_queries, "derived_summaries_signature", wraps=mcs_queries.derived_summaries_signature) as summaries:
                full = list(mcs_queries.patient_context_sources(db, 1, cfg={}))
                self.assertEqual((items.call_count, summaries.call_count), (1, 1))
            shallow = list(mcs_queries.patient_context_sources(db, 1, cfg={}, hydrate=False))
            self.assertEqual([row["items"][0]["text"] for row in full], ["合成疾患1", "合成疾患2"])
            self.assertEqual([row["items"] for row in shallow], [[], []])
            self.assertIsNot(shallow[0]["items"], shallow[1]["items"])
            self.assertIsNot(full[0]["derived_summaries"], full[1]["derived_summaries"])
            for row in full + shallow:
                self.assertEqual(row["extraction_sig"], mcs_queries.context_items_signature([None, None, None]))
                self.assertEqual(row["derived_summary_sig"], mcs_queries.derived_summaries_signature([]))

    def test_shallow_snapshot_skips_only_missing_scan_reservations(self):
        import patient_context_artifacts
        with tempfile.TemporaryDirectory() as tmp, closing(ledger.Ledger(str(Path(tmp) / "messages.db"))) as store:
            db = store.db
            with db:
                db.execute("INSERT INTO patients(project_id,patient_name,project_type) VALUES(1,'合成 試験','medical')")
                db.executemany("INSERT INTO messages(message_id,project_id,body_text,body_state,content_hash) "
                               "VALUES(?,1,'合成 記録','full',?)", [(mid, f"{mid:064x}") for mid in range(1, 13)])
                db.execute("INSERT INTO patients(project_id,patient_name,project_type) VALUES(2,'合成 別室','medical')")
                db.execute("INSERT INTO messages(message_id,project_id,body_text,body_state,content_hash) "
                           "VALUES(21,2,'合成 別室','full',?)", (f"{21:064x}",))
            source = mcs_queries.patient_context_source(db, 1, 5, cfg={}, hydrate=True)
            occurrence = patient_context_artifacts.source_occurrence(db, 1, source)
            scan = mcs_queries.scan_input_snapshot(source, occurrence)
            for project, key, route in ((1, "5", "patient_context"), (1, "6", "other"),
                                        (1, "07", "patient_context"), (2, "8", "patient_context")):
                store.artifact_add("cloud_usage_reserve", "{}", project_id=project, message_id=5 if project == 1 else 21,
                                   meta={"route": route, "unit_key": f"scan:{key}", "scan_snapshot": scan})
            complete = {VERSION_KEY: CURRENT_VERSION, "source_sig": scan["source_sig"],
                        "source_occurrence": occurrence, "source_key": 5}
            for project, key in ((1, "5"), (2, 5)):
                store.artifact_add("patient_context_scan_v1", '{"complete":true}', project_id=project,
                                   message_id=5 if project == 1 else 21, meta={**complete, "source_key": key})
            db.execute("BEGIN")
            with patch.object(mcs_queries, "_pin_scan_summaries", wraps=mcs_queries._pin_scan_summaries) as pin, \
                    patch.object(mcs_queries, "_restore_scan_snapshot", wraps=mcs_queries._restore_scan_snapshot) as restore:
                rows = sources._source_rows(db, 1, {}, hydrate=False)
                self.assertEqual([call.args[2]["message_id"] for call in pin.call_args_list], [5])
                restore.assert_called_once()
                self.assertEqual(restore.call_args.args[2]["message_id"], 5)
                pin.reset_mock()
                self.assertEqual(rows, list(mcs_queries.patient_context_sources(db, 1, hydrate=False, cfg={})))
                self.assertEqual(pin.call_count, 12, "a public iterator can yield across a write")
                pin.reset_mock()
                sources._source_rows(db, 1, {}, hydrate=True)
                self.assertEqual(pin.call_count, 12)
                pin.reset_mock()
                db.rollback()
                self.assertEqual(rows, sources._source_rows(db, 1, {}, hydrate=False))
                self.assertEqual(pin.call_count, 12, "no reuse without a read transaction")
                store.artifact_add("patient_context_scan_v1", '{"complete":true}', project_id=1,
                                   message_id=5, meta=complete)
                db.execute("BEGIN")
                restore.reset_mock()
                self.assertEqual(sources._source_rows(db, 1, {}, hydrate=False),
                                 list(mcs_queries.patient_context_sources(db, 1, hydrate=False, cfg={})))
                restore.assert_not_called()

    def test_full_machine_read_still_includes_response_and_shadow_status(self):
        rows = self.view.read("timeline", project=22)["items"]
        self.assertEqual(rows[0]["metadata_shadow"]["state"], "observed")
        self.assertIn("response_observation", rows[0]["message_metadata"])
        self.assertEqual(rows[0]["message_metadata"]["reactions_status"], "not_fetched")
        data = read_model.read_model(self.view.db, "detail", project_id=11)
        self.assertTrue(data["records"])
        self.assertTrue(all(row["project_id"] == 11 for row in data["records"]))

    def test_page_artifacts_match_the_legacy_unscoped_rule_and_never_import_a_foreign_room(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE artifacts(artifact_id INTEGER, kind TEXT, message_id INTEGER, "
                       "project_id INTEGER, content TEXT, meta TEXT)")
            db.executemany("INSERT INTO artifacts VALUES(?,?,7,?,'{}','{}')",
                           [(1, "extract_v1", 11), (2, "extract_v1", 22), (3, "extract_v1", None),
                            (4, "canonical_projection", None)])
            rows = read_model.message_artifacts(db, [{"project_id": 11, "message_id": 7}])
            self.assertEqual([row["artifact_id"] for row in rows[7]], [3, 1])

    def test_capture_without_metadata_table_means_not_fetched(self):
        with closing(sqlite3.connect(":memory:")) as db:
            self.assertEqual(message_observations.capture_page(db, []), {})
            page = message_observations.capture_page(db, [1, 1, 3])
            self.assertEqual(set(page), {1, 3})
            self.assertIsNot(page[1], page[3])
            self.assertEqual(page[1], message_observations.get_message_metadata(db, 1))


def _feed_layout(root, rooms, per_room, attachments):
    """A published synthetic feed of ``rooms`` x ``per_room`` root posts, each with one attachment if asked."""
    path = root / "feed.db"
    with closing(ledger.Ledger(str(path))) as store:
        with store.db as db:
            db.executemany("INSERT INTO patients(project_id,patient_name) VALUES(?,'合成 試験')",
                           [(pid,) for pid in range(1, rooms + 1)])
            posts = [(pid * 1000 + n, pid) for pid in range(1, rooms + 1) for n in range(per_room)]
            db.executemany("INSERT INTO messages(message_id,project_id,parent_id,sender_id,sender_name,posted_at_ts,"
                           "body_text,body_state,content_hash) VALUES(?,?,NULL,7,'合成 職員',?,'合成 記録','full',"
                           "printf('%064x',?))", [(mid, pid, NOW + mid, mid) for mid, pid in posts])
            if attachments:
                db.executemany("INSERT INTO attachments(message_id,name,state) VALUES(?,'合成資料.pdf','failed')",
                               [(mid,) for mid, _ in posts])
    return ledger.publish_snapshot(str(path), str(root / "snapshots"))


def _reply_layout(root, rooms, per_room):
    """A published synthetic feed of ``rooms`` x ``per_room`` root posts, each answered once; every other root
    carries a current summary (a canonical projection), as a summarized page does."""
    path = root / "feed.db"
    with closing(ledger.Ledger(str(path))) as store:
        with store.db as db:
            db.executemany("INSERT INTO patients(project_id,patient_name,project_type) VALUES(?,'合成 試験','medical')",
                           [(pid,) for pid in range(1, rooms + 1)])
            roots = [(pid * 1000 + n, pid, None) for pid in range(1, rooms + 1) for n in range(per_room)]
            replies = [(mid + 500, pid, mid) for mid, pid, _ in roots]
            db.executemany("INSERT INTO messages(message_id,project_id,parent_id,sender_id,sender_name,posted_at_ts,"
                           "body_text,body_state,content_hash) VALUES(?,?,?,7,'合成 職員',?,'合成 記録','full',"
                           "printf('%064x',?))", [(mid, pid, parent, NOW + mid, mid) for mid, pid, parent in roots + replies])
            for mid, pid, _ in roots[::2]:
                store.artifact_add_tx("canonical_projection", json.dumps({"summary": "合成の要約"}), project_id=pid,
                                      message_id=mid, meta={"hash": f"{mid:064x}", "projection_version": PROJECTION_VERSION,
                                                            VERSION_KEY: CURRENT_VERSION})
    return ledger.publish_snapshot(str(path), str(root / "snapshots"))


# Statements of one patient column's read on ``_feed_layout(root, 1, 50, False)`` (S-1). The red-confirmation
# run (Actions 50504546969) measured 440 before the unit contract; the contract takes the patient names from
# the room rows the column already reads, so one statement fewer.
COLUMN_READ_STATEMENTS = 439


class ChatFeedReadsTest(unittest.TestCase):
    """#1064 F7: the same 50 posts in one room or in 50 rooms cost the same reads and the same rows."""

    def test_feed_reads_do_not_grow_with_the_number_of_rooms_and_match_single_post_reads(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        measured = {}
        for rooms, per_room in ((1, 50), (50, 1)):
            for attachments in (False, True):
                root = Path(tmp) / f"{rooms}-{attachments}"
                root.mkdir()
                view = mcs_view.View(_feed_layout(root, rooms, per_room, attachments))
                self.addCleanup(view.close)
                statements = []
                view.db.set_trace_callback(statements.append)
                try:
                    result = chat.chats(view, None)
                finally:
                    view.db.set_trace_callback(None)
                self.assertEqual(len(result["items"]), 50)
                self.assertEqual(len({row["project_id"] for row in result["items"]}), rooms)
                measured[rooms, attachments] = (len(statements), len(json.dumps(result, ensure_ascii=False).encode()))
                with self.subTest(rooms=rooms, attachments=attachments):
                    # The feed's batched reads give exactly what one post read on its own gives.
                    for row in result["items"]:
                        single = chat.read(view, None, "evidence", row["project_id"],
                                           message_id=row["message_id"])["message"]
                        self.assertEqual({key: value for key, value in row.items()
                                          if key not in ("patient_name", "unit_id", "unit_kind")}, single)
        for attachments in (False, True):
            one_room, many_rooms = measured[1, attachments], measured[50, attachments]
            # Per-room reads would add tens of statements per room (2008 against 436 before batching).
            self.assertLessEqual(many_rooms[0], one_room[0] + 10, measured)
            self.assertLess(abs(many_rooms[1] - one_room[1]), one_room[1] * 0.05, measured)

    def test_feed_and_reply_pages_with_summaries_and_replies_do_not_grow_with_rooms(self):
        """S-3 (#1064): with replies, summarized posts, a patient's column and the second reply page, one room
        and fifty rooms cost the same reads."""
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        measured = {}
        for rooms, per_room in ((1, 50), (50, 1)):
            root = Path(tmp) / f"replies-{rooms}"
            root.mkdir()
            view = mcs_view.View(_reply_layout(root, rooms, per_room))
            self.addCleanup(view.close)

            def count(**kwargs):
                statements = []
                view.db.set_trace_callback(statements.append)
                try:
                    return chat.chats(view, None, **kwargs), len(statements)
                finally:
                    view.db.set_trace_callback(None)
            first, measured[rooms, "feed"] = count()
            self.assertEqual(len(first["items"]), 50)
            self.assertEqual(len(first["replies"]), chat.CHATS_REPLIES_LIMIT)
            self.assertTrue(first["replies_next_cursor"])
            more, measured[rooms, "reply_page"] = count(replies_cursor=first["replies_next_cursor"])
            self.assertEqual(len(more["replies"]), 50 - chat.CHATS_REPLIES_LIMIT)
            column, measured[rooms, "column"] = count(project=1)
            self.assertEqual({row["project_id"] for row in [*column["items"], *column["replies"]]}, {1})
        # Before the reply cards' parents were read in one statement, fifty rooms cost 1016 vs 987 (feed) and
        # 215 vs 196 (second reply page) statements (Actions 50504546969).
        for part in ("feed", "reply_page"):
            self.assertLessEqual(measured[50, part], measured[1, part] + 10, measured)

    def test_a_column_read_adds_no_statement_for_the_unit_contract(self):
        """S-1: the column names its rooms and units from the rooms it already reads: no statement is added."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        view = mcs_view.View(_feed_layout(root, 1, 50, False))
        self.addCleanup(view.close)
        statements = []
        view.db.set_trace_callback(statements.append)
        try:
            result = chat.chats(view, None, project=1)
        finally:
            view.db.set_trace_callback(None)
        self.assertEqual(len(result["items"]), 50)
        self.assertEqual(len(statements), COLUMN_READ_STATEMENTS, statements)

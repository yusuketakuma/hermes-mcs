"""A synthetic paired MCS chart across pages, messages, the register, context and scope boundaries."""

from contextlib import closing
import dataclasses
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import attachment_ocr
import followup_items
import homecare_catalog
import homecare_links
import homecare_mcs_import
import homecare_modules
import homecare_records
import homecare_store
import homecare_visits
from inference_version import CURRENT_VERSION, VERSION_KEY
import ledger
import local_chat_homecare
import local_chat_view as chat
import mcs_local_chat as server
import mcs_view
import office_report
import patient_board
import patient_brief
import patient_channels
import patient_channel_view
from patient_context import extract_context
import patient_context_view
import patient_day_marks
import patient_directory
import patient_search

DAY = 1793631600


class PatientChannelsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        path = root / "ledger.db"
        with closing(ledger.Ledger(str(path))) as store:
            with store.db as db:
                db.executemany("""INSERT INTO patients(project_id,patient_name,project_type,karte_id,fetch_state)
                                  VALUES(?,?,?,?,?)""", [
                    (11, "合成 あお", "medical", 71, "complete"),
                    (22, "合成 あお", "patient", 71, "incomplete"),
                    (33, "合成 あお", "medical", 72, "complete"),
                    (44, "合成 施設", "group", None, "complete"),
                ])
                for mid in range(1, 57):
                    pid = 33 if mid == 56 else 11 if mid % 2 and mid != 55 else 22
                    body = f"合成記録 {mid}"
                    if mid in (1, 2):
                        body += f"\n病名: 合成疾患{mid}"
                    db.execute("""INSERT INTO messages(message_id,project_id,parent_id,sender_name,profession,
                                  posted_at_ts,body_text,body_state,content_hash,reply_count)
                                  VALUES(?,?,?,'合成 職員','合成職種',?,?,'full',?,?)""",
                               (mid, pid, 2 if mid == 55 else None, DAY + mid // 2,
                                body, f"{mid:064x}", int(mid == 2)))
                    if mid in (1, 2):
                        store.artifact_add_tx("extract_v1", json.dumps({"patient_context": extract_context(body)}),
                                              project_id=pid, message_id=mid,
                                              meta={"hash": f"{mid:064x}", VERSION_KEY: CURRENT_VERSION})
                        db.execute("""INSERT INTO requests(project_id,source_message_id,source_hash,title,status,
                                      revision,created_at,updated_at) VALUES(?,?,?,'合成依頼','open',1,1,1)""",
                                   (pid, mid, f"{mid:064x}"))
                        db.execute("""INSERT INTO followup_items(item_id,source_key,kind,project_id,message_id,
                                      priority,first_seen_at,last_seen_at,opened_at)
                                      VALUES(?,?,'urgent',?,?,3,?,?,?)""",
                                   (str(mid) * 32, f"urgent:{mid}", pid, mid, DAY + 10, DAY + 10, DAY + 10))
                db.execute("INSERT INTO attachments(message_id,name,state) VALUES(2,'合成添付.pdf','failed')")
                db.execute("""INSERT INTO attachments(attachment_id,message_id,name,state,sha256,bytes,downloaded_at)
                              VALUES(2,4,'合成資料.pdf','downloaded',?,32,1)""", ("a" * 64,))
                text = "合成添付の検索対象"
                pages = [{"page": 1, "engine": "pdf_text", "text": text, "text_hash": attachment_ocr._hash(text)}]
                document = {"schema": attachment_ocr.SCHEMA, "runtime_contract": attachment_ocr.RUNTIME_CONTRACT,
                            "engine": "yomitoku", "engine_version": attachment_ocr.ENGINE_VERSION,
                            "state": "complete", "attachment_id": 2, "input_sha256": "a" * 64,
                            "input_bytes": 32, "pages": pages,
                            "text_hash": attachment_ocr._hash(json.dumps(pages, ensure_ascii=False, sort_keys=True))}
                store.artifact_add_tx(attachment_ocr.KIND, json.dumps(document), project_id=22, message_id=4,
                                      meta={"attachment_id": 2})
                db.execute("UPDATE messages SET first_seen=posted_at_ts,updated_seen=posted_at_ts")
                patient_day_marks.sync(db, now=DAY + 3600)
            cls.snapshot = ledger.publish_snapshot(str(path), str(root / "snapshots"))
        cls.view = mcs_view.View(cls.snapshot)
        cls.addClassCleanup(cls.view.close)
        registry = homecare_catalog.registry(["pharmacy"])
        cls.hc = homecare_store.connect(root / "homecare.db", registry.modules)
        cls.addClassCleanup(cls.hc.close)
        homecare_mcs_import.sync(cls.hc, patient_channels.rooms(cls.view.db, None),
                                 registry=registry, generation="synthetic")

    def test_partial_id_is_opt_in_and_only_finds_visible_room_numbers(self):
        for sort in ("activity", "waiting", "name"):
            query = {"q": "アオ ２", "sort": sort}
            self.assertEqual(server.response(self.snapshot, None, "patients", urlencode(query))["items"], [])
            partial = urlencode({**query, "partial_id": "1"})
            page = server.response(self.snapshot, None, "patients", partial)
            self.assertEqual([p["project_ids"] for p in page["items"]], [[11, 22]])
            self.assertEqual(server.read_subject("patients", partial, page), (None, [11, 22], True))
            self.assertEqual(server.response(self.snapshot, {11}, "patients", partial)["items"], [])
        row, = patient_directory.people(self.view, None, self.hc, query="22")["items"]
        restricted = {"query": "あお ２", "partial_id": True, "patient_ids": {row["patient_id"]}}
        self.assertEqual(patient_directory.people(self.view, None, self.hc, **restricted)["items"], [row])
        self.assertEqual(patient_directory.people(self.view, {11}, self.hc, **restricted)["items"], [])
        for route, query in (("patients", "partial_id=1"), ("patients", "q=2&partial_id=0"),
                             ("people", "q=2&partial_id=1&partial_id=1"),
                             ("timeline", "project=11&q=2&partial_id=1")):
            with self.assertRaisesRegex(ValueError, "bad_arguments"):
                server.response(self.snapshot, None, route, query)

    def test_waiting_selection_uses_the_same_terms_across_both_rooms(self):
        with patch.object(chat, "_settings", return_value=({}, None)), \
                patch.object(chat, "_live_waiting_reply_table", return_value=False) as live:
            page = chat.patients(self.view, None, query="１１ ２２", sort="waiting")
        self.assertEqual([p["project_ids"] for p in page["items"]], [[11, 22]])
        self.assertEqual(live.call_args.args[1], [11, 22])

    def test_single_directory_orders_paired_rooms_without_opening_posts(self):
        with patch.object(chat, "directory_activity", side_effect=AssertionError):
            regular = patient_directory.people(self.view, None, self.hc)
        self.assertEqual(regular["counts"]["total"], 3)
        with patch.object(chat, "_patient", side_effect=AssertionError):
            rows = patient_directory.people(self.view, None, self.hc, sort="activity")["items"]
        self.assertEqual([row["project_id"] for row in rows], [33, 11, 44])
        self.assertEqual(rows[1]["activity"], {"latest_at": DAY + 27, "message_count": 55})
        self.assertEqual(rows[1]["project_ids"], [11, 22])
        for filters in (("summary_missing",), ("summary_stale",), ("waiting",)):
            actual = patient_directory.people(self.view, {11, 22, 44}, self.hc, filters=filters, sort="waiting")
            expected = chat.patients(self.view, {11, 22, 44}, filters=filters, sort="waiting", homecare_db=self.hc)
            self.assertEqual([r["project_id"] for r in actual["items"]], [r["project_id"] for r in expected["items"]])
        self.assertEqual(patient_directory.people(self.view, None, self.hc, station="合成 未登録")["items"], [])
        unlinked = patient_directory.people(self.view, None, self.hc, filters=["unlinked"])["items"]
        self.assertEqual([item["project_id"] for item in unlinked], [44])

    def test_single_directory_uses_only_authorized_room_aliases_and_assigned_people(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "care.db"
        registry = homecare_catalog.registry(["pharmacy"])
        db = self.enterContext(closing(homecare_store.connect(path, registry.modules)))
        homecare_mcs_import.sync(db, patient_channels.rooms(self.view.db, None), registry=registry, generation="fixture")
        pid = patient_directory.people(self.view, None, db, query="22")["items"][0]["patient_id"]
        with db:
            db.execute("UPDATE patients SET name='合成 変更後',kana='' WHERE patient_id=?", (pid,))
        query = urlencode({"q": "変更 アオ ２", "partial_id": "1", "sort": "activity", "filter": "mine"})
        def read(allowed):
            return server.response(self.snapshot, allowed, "people", query,
                                   homecare_path=path, patient_ids={pid})["items"]

        row, = read({11, 22})
        self.assertEqual((row["patient_id"], row["mcs_names"]), (pid, ["合成 あお"]))
        self.assertEqual(read({33}), [])
        self.assertEqual(read(set()), [])
        self.assertEqual(server.response(self.snapshot, {11, 22}, "people", "filter=mine", homecare_path=path,
                                         patient_ids=set())["items"], [])
        for args in ("filter=mine", "filter=unknown", "sort=unknown", "station=" + "x" * 121):
            with self.assertRaises(ValueError):
                server.response(self.snapshot, None, "people", args, homecare_path=path)

    def test_partial_search_cursor_cannot_resume_as_a_full_id(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "ledger.db"
        with closing(ledger.Ledger(str(path))) as store, store.db as db:
            db.executemany("INSERT INTO patients(project_id,patient_name,project_type,fetch_state) "
                           "VALUES(?,'合成 施設','group','complete')", [(pid,) for pid in range(700, 763)])
        snapshot = ledger.publish_snapshot(str(path), str(root / "snapshots"))
        page = server.response(snapshot, None, "patients", "q=7&partial_id=1")
        cursor = page["next_cursor"]
        self.assertTrue(cursor)
        query = urlencode({"cursor": cursor, "q": "7"})
        with self.assertRaisesRegex(ValueError, "cursor_scope_or_generation_changed"):
            server.response(snapshot, None, "patients", query)
        last = server.response(snapshot, None, "patients", query + "&partial_id=1")
        self.assertIsNone(last["next_cursor"])
        self.assertEqual([p["project_id"] for p in page["items"] + last["items"]], list(range(762, 699, -1)))

    def test_rows_and_counts_precede_paging_and_both_source_ids_resolve(self):
        page = chat.patients(self.view, None)
        self.assertEqual([row["project_id"] for row in page["items"]], [33, 11, 44])
        for sort in ("activity", "waiting", "name"):
            for query in ("１１", "あお 22"):
                row, = chat.patients(self.view, None, query=query, sort=sort)["items"]
                self.assertEqual(row["project_ids"], [11, 22])
                self.assertEqual(row["fetch_state"], "incomplete")
                self.assertEqual((row["message_count"], row["latest_at"]), (55, DAY + 27))
                for key in ("open_signals", "replies"):
                    self.assertEqual(row[key], chat.counts(self.view, None, 22)[key])
        self.assertEqual(server.read_subject("patients", "", page), (None, [33, 11, 22, 44], False))
        self.assertEqual(chat.patients(self.view, {11}, query="22")["items"], [])
        second, = chat.patients(self.view, {22})["items"]
        self.assertEqual((second["project_id"], second["message_count"]), (22, 28))
        self.assertNotIn("project_ids", second)

    def test_badges_never_read_rows_and_only_count_outside_within_launch_access(self):
        def badge(selected, authorized, *, mode="counts"):
            return server.response(self.snapshot, selected, "followups", f"scope=home&badge={mode}",
                                   patient_ids=set(), launch_scope=authorized)

        with patch.object(followup_items, "page", side_effect=AssertionError("badge read patient rows")), \
                patch.object(followup_items, "not_counted", side_effect=AssertionError("badge read names")):
            total = server.response(self.snapshot, None, "followups", "badge=counts")
            self.assertEqual(total, {"snapshot": self.view.meta, "computed": True, "counts": {"urgent": 2}})
            self.assertEqual(server.read_subject("followups", "badge=counts", total), (None, [], False))
            self.assertEqual(badge({11}, None)["outside"], {"urgent": 1, "incomplete": 1})
            self.assertEqual(badge({11}, {11, 33})["outside"], {"urgent": 0, "incomplete": 0})
            self.assertEqual(badge(set(), {11, 22})["outside"], {"urgent": 2, "incomplete": 1})
            self.assertEqual(badge(set(), set())["outside"], {"urgent": 0, "incomplete": 0})
            self.assertEqual(badge({22}, {11, 22})["counts"], {"urgent": 1})
            with patch.object(followup_items, "table_exists", return_value=False):
                old = badge({11}, {11, 22})
                self.assertEqual(old, {"snapshot": self.view.meta, "computed": False, "counts": {}})
        page = badge({22}, {11, 22}, mode="page")
        self.assertEqual(page["outside"], {"urgent": 1, "incomplete": 0})
        self.assertEqual([row["project_id"] for row in page["items"]], [22])
        self.assertEqual([row["project_id"] for row in page["not_counted"]], [22])
        self.assertEqual(server.read_subject("followups", "scope=home&badge=page", page), (None, [22], False))
        with patch.object(followup_items, "outside_urgent", side_effect=sqlite3.OperationalError("unavailable")):
            unavailable = badge({22}, {11, 22}, mode="page")
            self.assertIsNone(unavailable["outside"])
            self.assertEqual(unavailable["counts"], page["counts"])
            self.assertEqual([row["project_id"] for row in unavailable["items"]], [22])
        with self.assertRaisesRegex(ValueError, "bad_scope"):
            badge({22}, {11})
        with self.assertRaisesRegex(ValueError, "bad_scope"):
            server.response(self.snapshot, {11}, "followups", "scope=home&badge=counts", patient_ids=set())
        for route, query in (("followups", "badge=0"), ("followups", "badge=counts&cursor=1"),
                             ("followups", "badge=counts&kinds=urgent"), ("followups", "badge=counts&badge=page"),
                             ("patients", "badge=counts")):
            with self.subTest(route=route, query=query), self.assertRaisesRegex(ValueError, "bad_arguments"):
                server.response(self.snapshot, None, route, query)

    def test_outside_urgent_is_not_limited_by_browser_paging_or_inflated_by_closed_items(self):
        with tempfile.TemporaryDirectory() as root, closing(ledger.Ledger(str(Path(root) / "messages.db"))) as store:
            with store.db as db:
                db.executemany("INSERT INTO patients(project_id,patient_name,fetch_state,is_archived) "
                               "VALUES(?,'合成 試験','incomplete',?)", [(1, 0), (2, 1), (3, 0)])
                db.executemany("INSERT INTO followup_items(item_id,source_key,kind,project_id,priority,"
                               "first_seen_at,last_seen_at,closed_at) VALUES(?,?,'urgent',?,1,1,1,?)",
                               [(f"{i:032x}", f"urgent:{i}", 1 if i < 2202 else 3, 2 if i == 2201 else None)
                                for i in range(2203)])
            self.assertEqual(followup_items.outside_urgent(store, authorized={1, 2}, selected=set()),
                             {"urgent": 2201, "incomplete": 1})
            self.assertEqual(followup_items.outside_urgent(store, authorized=None, selected={1}),
                             {"urgent": 1, "incomplete": 1})

    def test_direct_jump_uses_one_response_preserving_page_scope_and_access_record(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "ledger.db"
        with closing(ledger.Ledger(str(path))) as store, store.db as db:
            db.executemany("""INSERT INTO patients(project_id,patient_name,project_type,karte_id,fetch_state)
                              VALUES(?,?,?,?,'complete')""",
                           [(2 * chart - offset, f"合成 {chart:03d}", role, chart)
                            for chart in range(1, 64) for offset, role in ((1, "medical"), (0, "patient"))])
        snapshot = ledger.publish_snapshot(str(path), str(root / "snapshots"))

        def read(allowed=None, **params):
            return server.response(snapshot, allowed, "patients", urlencode(params))

        page = read()
        self.assertEqual(len(page["items"]), 60)
        self.assertNotIn("focused", page)
        self.assertIsNotNone(page["next_cursor"])
        rest = read(cursor=page["next_cursor"])
        self.assertEqual([row["project_id"] for row in rest["items"]], [5, 3, 1])
        answer = read(focus=2)
        _, logged, searched = server.read_subject("patients", "focus=2", answer)
        self.assertEqual(logged, [pid for row in page["items"] for pid in row["project_ids"]] + [1, 2])
        self.assertFalse(searched)
        self.assertEqual(answer.pop("focused"), rest["items"][-1])
        self.assertEqual(answer, page)
        for target in (125, 126, 999):
            self.assertEqual(read(focus=target), {**page, "focused": None})
        restricted = read(set(range(2, 127)), focus=2)
        self.assertEqual(restricted["focused"]["project_id"], 2)
        self.assertNotIn("project_ids", restricted["focused"])
        self.assertNotIn(1, server.read_subject("patients", "focus=2", restricted)[1])

    def test_direct_jump_rejects_unauthorized_or_conflicting_targets(self):
        with self.assertRaisesRegex(ValueError, "project_not_allowed"):
            server.response(self.snapshot, {11}, "patients", "focus=22")
        for query in ("focus=11&filter=waiting", "focus=11&station=abc", "q=22&focus=11", "focus=1&focus=2",
                      "focus=1&cursor=wrong", "focus=0", "focus=１", "focus=-1", "focus=9223372036854775808",
                      "focus=1&project=11", "focus=22&message=1", "focus="):
            with self.subTest(query=query), self.assertRaisesRegex(ValueError, "bad_arguments"):
                server.response(self.snapshot, None, "patients", query)
        with self.assertRaisesRegex(ValueError, "bad_arguments"):
            server.response(self.snapshot, None, "timeline", "project=11&focus=22")

    def test_pair_index_only_contains_the_authorized_pairs_for_each_read(self):
        with closing(mcs_view.View(self.snapshot)) as view:
            scoped = chat.patients(view, {11, 22}, focus=22)
            self.assertEqual(scoped["items"][0]["project_ids"], [11, 22])
            self.assertIsNone(scoped["focused"])
            view.separate_projects = {11}
            split = chat.patients(view, {11, 22}, focus=22)
            self.assertEqual({row["project_id"] for row in split["items"]}, {11, 22})
            self.assertTrue(all("project_ids" not in row for row in split["items"]))
            view.separate_projects = set()
            self.assertEqual(chat.patients(view, {11, 22}, focus=11), scoped)

    def test_one_people_entry_per_chart_and_one_mark_per_kind(self):
        people = patient_directory.people(self.view, None, self.hc)
        self.assertEqual(people["counts"], {"total": 3, "both": 2, "ledger_only": 0, "mcs_only": 1})
        row, = patient_directory.people(self.view, None, self.hc, query="22")["items"]
        self.assertEqual((row["project_id"], row["project_ids"]), (11, [11, 22]))
        self.assertEqual(patient_directory.people(self.view, {11}, self.hc, query="22")["items"], [])
        visible, = patient_directory.people(self.view, {22}, self.hc, query="22")["items"]
        self.assertEqual(visible["linked_project_id"], 22)
        self.assertNotIn("project_ids", visible)
        board = patient_board.board(self.view, {11, 22}, homecare_db=self.hc, now=DAY + 3600)
        patient, = board["items"]
        self.assertEqual(patient["status"], "緊急2")
        self.assertEqual(patient["days"][-1]["state"], "incomplete")
        mark, = patient["days"][-1]["marks"]
        self.assertEqual((mark["kind"], mark["count"], mark["ref_count"]), ("urgent", 2, 2))
        self.assertEqual({(r["project_id"], r["message_id"]) for r in mark["refs"]}, {(11, 1), (22, 2)})
        self.assertEqual(server.read_subject("board", "", board), (None, [11, 22], False))

    def test_each_directory_checks_the_scoped_charts_and_saved_decisions_once_per_read(self):
        app, db, _ = self._sheet_app()
        for route in ("patients", "people", "board"):
            with self.subTest(route=route), \
                    patch.object(patient_channels, "charts", wraps=patient_channels.charts) as charts, \
                    patch.object(homecare_links, "_active", wraps=homecare_links._active) as decisions, \
                    patch.object(homecare_links, "_channels", wraps=homecare_links._channels) as channels:
                for allowed in ({11, 22}, {22}, set()):
                    data = server.response(app.snapshot, allowed, route, "", homecare_path=app.homecare)
                    self.assertEqual(set(server.read_subject(route, "", data)[1]), allowed)
                    visible = [row for row in data["items"] if row.get("project_id") is not None]
                    self.assertEqual(len(visible), int(bool(allowed)))
                    if allowed == {11, 22}:
                        self.assertEqual(visible[0]["project_ids"], [11, 22])
                    elif visible:
                        self.assertNotIn("project_ids", visible[0])
                self.assertEqual((charts.call_count, decisions.call_count, channels.call_count), (3, 3, 3))
        self.assertFalse(db.in_transaction)

    def test_directory_does_not_mix_a_new_staff_decision_into_an_open_read(self):
        app, writer, _ = self._sheet_app()
        original = homecare_links._active

        def change_during_read(reader, **options):
            self.assertTrue(reader.in_transaction)
            writer.execute("UPDATE mcs_patient_channels SET hold_reason='identity_changed' WHERE project_id=22")
            writer.commit()
            return original(reader, **options)

        with patch.object(homecare_links, "_active", side_effect=change_during_read):
            before = server.response(app.snapshot, None, "people", "q=22", homecare_path=app.homecare)
        self.assertEqual(before["items"][0]["project_ids"], [11, 22])
        after = server.response(app.snapshot, None, "people", "q=22", homecare_path=app.homecare)
        self.assertIsNone(after["items"][0]["patient_id"])
        self.assertNotIn("project_ids", after["items"][0])

    def test_a_publication_newer_than_the_import_never_reuses_previous_visits_or_statistics(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "care.db"
        registry = homecare_catalog.registry(["pharmacy"])
        db = self.enterContext(closing(homecare_store.connect(path, registry.modules)))
        rows = patient_channels.rooms(self.view.db, None)
        # The two patient-side rooms used to belong to the opposite charts.
        old = [{**r, "karte_id": 72} if r["project_id"] == 22 else r for r in rows]
        old.append({**next(r for r in rows if r["project_id"] == 22), "project_id": 55})
        old.append({**next(r for r in rows if r["project_id"] == 11), "project_id": 66, "karte_id": 73})
        homecare_mcs_import.sync(db, old, registry=registry, generation="old")
        pid = homecare_links.patient_of(db, 22)
        day = office_report.day_at(DAY).isoformat()
        db.execute("INSERT INTO visits(patient_id,kind,visit_date,created_at,updated_at) "
                   "VALUES(?,'pharmacy.home_visit',?,1,1)", (pid, day))
        for allowed in (None, {22}):
            with patch("homecare_visits.site_today", return_value=day):
                people = patient_directory.people(self.view, allowed, db)["items"]
            unlinked, = [r for r in people if r["project_id"] == 22]
            self.assertIsNone(unlinked["patient_id"])
            self.assertNotIn("next_visit", unlinked)
            ledger_row, = [r for r in people if r["patient_id"] == pid]
            self.assertEqual(ledger_row["next_visit"], {"visit_date": day})
            self.assertEqual(ledger_row["mcs_state"], "in_scope" if allowed is None else "on_hold")
            tiles = patient_board.board(self.view, allowed, homecare_db=db, now=DAY + 3600)["items"]
            visits = {r["project_id"] for r in tiles if "次回訪問" in r["status"]}
            self.assertEqual(visits, {33} if allowed is None else set())
        hidden = patient_directory.people(self.view, {11}, db)["items"]
        self.assertEqual(next(r for r in hidden if r["patient_id"] == pid)["mcs_state"], "out_of_scope")
        for route, query in (("patients", ""), ("timeline", "project=11"), ("timeline", "project=22")):
            result = server.response(self.snapshot, None, route, query, homecare_path=path)
            self.assertNotIn("project_ids", result)
            self.assertFalse(any("project_ids" in item for item in result["items"]))
        read = local_chat_homecare.room_posts_reader(db, self.snapshot, None)
        posts = read(pid, day, day)
        self.assertEqual(posts["state"], "partial")
        self.assertEqual([post["project_id"] for post in posts["posts"]], [33])
        query = f"start={day}&end={day}&filter=patient&value={pid}"
        report = office_report.build(self.view, path, office_report.options(query))
        self.assertEqual(report["selected"]["sections"]["投稿・削除済みを除く"][0], ("投稿", 1))
        overall = office_report.build(self.view, path, office_report.options(f"start={day}&end={day}"))
        self.assertIn(("MCS未連携", 1, "人"), overall["current"]["sections"]["利用中の患者・現在"])
        self.assertEqual(homecare_links.holds(db), {})

    def test_a_changed_chart_does_not_silently_join_the_other_patient(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "care.db"
            registry = homecare_catalog.registry(["pharmacy"])
            with closing(homecare_store.connect(path, registry.modules)) as db:
                rows = patient_channels.rooms(self.view.db, None)
                before = [{**r, "karte_id": 72} if r["project_id"] == 22 else r for r in rows]
                homecare_mcs_import.sync(db, before, registry=registry, generation="before")
                homecare_mcs_import.sync(db, rows, registry=registry, generation="after")
                self.assertEqual(homecare_links.holds(db), {22: "identity_changed"})

            def read(route, query=""):
                return server.response(self.snapshot, None, route, query, homecare_path=path)

            for route in ("patients", "board", "people"):
                items = read(route)["items"]
                self.assertEqual({row["project_id"] for row in items}, {11, 22, 33, 44})
                self.assertFalse(any("project_ids" in row for row in items))
            raw, = read("people", "q=22")["items"]
            self.assertIsNone(raw["patient_id"])
            for route in ("timeline", "search", "senders", "sources", "context", "counts", "brief", "registered"):
                params = "project=11" + ("&q=合成" if route in ("search", "senders", "sources") else "")
                answer = read(route, params)
                self.assertNotIn("project_ids", answer)
                for item in answer.get("items", []):
                    self.assertNotEqual(item.get("project_id"), 22)
            with self.assertRaisesRegex(ValueError, "message_not_found"):
                read("thread", "project=11&message=2")
            self.assertEqual(read("thread", "project=22&message=2")["items"][0]["message_id"], 55)

    def test_one_timeline_with_source_bound_replies_and_attachments(self):
        page = chat.read(self.view, None, "timeline", 22)
        self.assertEqual(server.read_subject("timeline", "project=22", page), (22, [11, 22], False))
        self.assertEqual([row["message_id"] for row in page["items"]], list(range(54, 4, -1)))
        remainder = chat.read(self.view, None, "timeline", 11, cursor=page["next_cursor"])
        self.assertEqual([row["message_id"] for row in remainder["items"]], [4, 3, 2, 1])
        self.assertIsNone(remainder["next_cursor"])
        for item in page["items"] + remainder["items"]:
            self.assertEqual(item["room_kind"], "medical" if item["project_id"] == 11 else "patient")
            self.assertEqual(item["stored_replies"], int(item["message_id"] == 2))
        for kind in ("evidence", "attachments", "thread"):
            result = chat.read(self.view, None, kind, 11, message_id=2)
            self.assertEqual(server.read_subject(kind, "project=11", result), (22, [22], False))
            with self.assertRaisesRegex(ValueError, "message_not_found"):
                chat.read(self.view, {11}, kind, 11, message_id=2)
        self.assertEqual(chat.read(self.view, None, "thread", 11, message_id=2)["items"][0]["message_id"], 55)
        self.assertEqual(chat.read(self.view, None, "attachments", 11, message_id=2)["items"][0]["name"], "合成添付.pdf")
        with self.assertRaisesRegex(ValueError, "cursor_scope_or_generation_changed"):
            chat.read(self.view, {11}, "timeline", 11, cursor=page["next_cursor"])
        with self.assertRaisesRegex(ValueError, "project_not_allowed"):
            chat.read(self.view, {11}, "timeline", 22)
        with self.assertRaisesRegex(ValueError, "bad_channel"):
            self.view.read("timeline", project=11, channel_projects=(11, 33))

    def test_chats_columns_never_lend_rooms_across_charts(self):
        """The deck's column reads are chart-bound: same names and shared rooms never mix."""
        def read(query="", allowed=None):
            return server.response(self.snapshot, allowed, "chats", query)
        # The channel resolves identically from either room — the client relies on this when
        # a column opened by one room migrates to the chart's primary key.
        first, second = read("project=11"), read("project=22")
        pair_rows = [(row["message_id"], row["project_id"], row["room_kind"]) for row in first["items"]]
        self.assertEqual([(row["message_id"], row["project_id"], row["room_kind"]) for row in second["items"]], pair_rows)
        self.assertTrue(pair_rows)
        for _, project, kind in pair_rows:
            self.assertIn(project, (11, 22), "a chart column never carries another chart's room")
            self.assertEqual(kind, "medical" if project == 11 else "patient")
        self.assertIn(54, [mid for mid, project, _ in pair_rows if project == 22],
                      "both source rooms of the chart contribute")
        reply_55 = [row for row in first["replies"] if row["message_id"] == 55]
        self.assertEqual(len(reply_55), 1, "the channel's late reply surfaces independently")
        self.assertEqual(reply_55[0]["project_id"], 22)
        # Room 33 carries the same patient name as the chart but is a different chart: its
        # post never appears in the pair's column, and its own column stays a single room.
        self.assertNotIn(56, [mid for mid, _, _ in pair_rows])
        single = read("project=33")
        self.assertEqual({row["project_id"] for row in single["items"]}, {33})
        self.assertNotIn("room_kind", single["items"][0] if single["items"] else {},
                         "a single-room read never pretends a chart pairing")
        # The feed attributes every post to its true room, never to a same-named chart.
        feed_page = read()
        feed = {row["message_id"]: row["project_id"] for row in feed_page["items"]}
        self.assertEqual(feed.get(56), 33)
        self.assertEqual(feed.get(54), 22)
        feed_replies = {row["message_id"]: row["project_id"] for row in feed_page["replies"]}
        self.assertEqual(feed_replies.get(55), 22, "the feed's reply lane attributes the true room")
        # Scope narrowing binds the channel resolution itself: an out-of-scope room never
        # leaks through the pair, and a foreign project cannot open as a column at all.
        scoped = read("project=11", allowed={11, 33})
        self.assertEqual({row["project_id"] for row in scoped["items"]}, {11})
        with self.assertRaisesRegex(ValueError, "project_not_allowed"):
            read("project=11", allowed={33})
        with self.assertRaisesRegex(ValueError, "project_not_allowed"):
            read("project=22", allowed={11})

    def test_chats_column_honors_care_board_channel_holds(self):
        """A sibling room on hold never merges into a patient chat column (P1 review)."""
        app, writer, _ = self._sheet_app()
        writer.execute("UPDATE mcs_patient_channels SET hold_reason='identity_changed' WHERE project_id=22")
        writer.commit()

        def read(query):
            return server.response(app.snapshot, None, "chats", query, homecare_path=app.homecare)
        column = read("project=11")
        self.assertTrue(column["items"], "the undisputed room still reads")
        self.assertEqual({row["project_id"] for row in column["items"]}, {11},
                         "the held sibling never lends its posts to the column")
        self.assertNotIn(22, {row["project_id"] for row in column["replies"]},
                         "the held sibling never lends its replies either")
        self.assertNotIn("room_kind", column["items"][0],
                         "a separated channel never pretends a pairing")
        # Lifting the hold restores the pair: both rooms read again, tagged by kind.
        writer.execute("UPDATE mcs_patient_channels SET hold_reason=NULL WHERE project_id=22")
        writer.commit()
        healed = read("project=11")
        self.assertEqual({row["project_id"] for row in healed["items"]}, {11, 22})

    def test_chats_column_and_patient_detail_read_the_same_rooms_under_every_channel_condition(self):
        """The column (api/chats?project=) and the patient detail resolve one room set, scoped or not."""
        registry = homecare_catalog.registry(["pharmacy"])
        rooms = patient_channels.rooms(self.view.db, None)

        def ledger_with(condition):
            path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "care.db"
            with closing(homecare_store.connect(path, registry.modules)) as db:
                homecare_mcs_import.sync(db, rooms, registry=registry, generation="synthetic")
                if condition == "held":
                    db.execute("UPDATE mcs_patient_channels SET hold_reason='ambiguous' WHERE project_id=22")
                if condition == "unsaved_discrepancy":
                    # The saved channel still pairs both rooms and holds nothing: only this read's
                    # publication disagrees with the chart the ledger last imported.
                    db.execute("UPDATE mcs_patient_channels SET karte_id=99 WHERE project_id IN (11,22)")
                db.commit()
            return path

        def shown(result):
            return {row["project_id"] for row in [*result["items"], *result.get("replies", ())]}

        for condition, allowed, expected in (("merged", None, {11, 22}), ("merged", {11, 22}, {11, 22}),
                                             ("held", None, {11}), ("held", {11, 22}, {11}),
                                             ("unsaved_discrepancy", None, {11}),
                                             ("unsaved_discrepancy", {11, 22}, {11}),
                                             ("one_room_allowed", {11}, {11})):
            with self.subTest(condition=condition, allowed=allowed):
                path = ledger_with(condition)
                column = server.response(self.snapshot, allowed, "chats", "project=11", homecare_path=path)
                detail = server.response(self.snapshot, allowed, "timeline", "project=11", homecare_path=path)
                self.assertEqual(shown(column), shown(detail))
                self.assertEqual(shown(column), expected)

    def test_chats_response_names_the_room_set_and_unit(self):
        """S-1: a column names the rooms it read and every chats row names its unit, under nine channel
        conditions. The feed's unit of a room is always the first room its own column reads, so the
        screen never has to guess a patient from the side list."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "ledger.db"
        # (room, name, room type, chart, fetch state): a pair, a facility room, a pair with a forbidden
        # room, three rooms on one chart and a room of no known type.
        layout = [(11, "合成 あお", "medical", 71, "complete"), (22, "合成 あお", "patient", 71, "complete"),
                  (44, "合成 施設", "group", None, "complete"),
                  (55, "合成 しま", "medical", 75, "complete"), (66, "合成 しま", "patient", 75, "forbidden"),
                  (77, "合成 みつ", "medical", 77, "complete"), (78, "合成 みつ", "patient", 77, "complete"),
                  (79, "合成 みつ", "medical", 77, "complete"), (88, "合成 なし", None, None, "complete")]
        kinds = {11: "patient", 22: "patient", 44: "shared", 55: "patient", 66: "patient",
                 77: "patient", 78: "patient", 79: "patient", 88: None}
        with closing(ledger.Ledger(str(path))) as store:
            with store.db as db:
                db.executemany("""INSERT INTO patients(project_id,patient_name,project_type,karte_id,fetch_state)
                                  VALUES(?,?,?,?,?)""", layout)
                posts = [(pid * 10, pid, None) for pid, *_ in layout] + [(221, 22, 220), (441, 44, 440)]
                db.executemany("""INSERT INTO messages(message_id,project_id,parent_id,sender_name,profession,
                                  posted_at_ts,body_text,body_state,content_hash,reply_count)
                                  VALUES(?,?,?,'合成 職員','合成職種',?,?,'full',?,0)""",
                               [(mid, pid, parent, DAY + mid, f"合成記録 {mid}", f"{mid:064x}") for mid, pid, parent in posts])
                db.execute("UPDATE messages SET first_seen=posted_at_ts,updated_seen=posted_at_ts")
        snapshot = ledger.publish_snapshot(str(path), str(root / "snapshots"))
        with closing(mcs_view.View(snapshot)) as view:
            rooms = patient_channels.rooms(view.db, None)
        registry = homecare_catalog.registry(["pharmacy"])

        def care(kind):
            care_path = root / f"care-{kind}.db"
            if kind == "old":
                # A care ledger from before the channel table: only the staff's links (patient_mcs_links).
                folder = root / "migrations-0041"
                folder.mkdir(exist_ok=True)
                for source in sorted(homecare_modules.CORE.migrations.glob("00*.sql"))[:41]:
                    shutil.copy(source, folder / source.name)
                with closing(homecare_store.connect(care_path, [dataclasses.replace(homecare_modules.CORE, migrations=folder)])) as db:
                    staff = homecare_records.create(db, "staff", {"name": "合成 職員"}, actor=None, registry=registry)["staff_id"]
                    patient = homecare_records.create(db, "patient", {"name": "合成 あお", "phone": "000"},
                                                      actor=staff, registry=registry)["patient_id"]
                    db.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,reason,actor_staff_id,at) "
                               "VALUES(?,11,'link','',?,1)", (patient, staff))
                    db.commit()
                return care_path
            with closing(homecare_store.connect(care_path, registry.modules)) as db:
                if kind == "explicit":
                    # Staff linked the chart's two rooms to two different patients: an explicit separation.
                    staff = homecare_records.create(db, "staff", {"name": "合成 職員"}, actor=None, registry=registry)["staff_id"]
                    first, second = (homecare_records.create(db, "patient", {"name": name, "phone": "000"}, actor=staff,
                                                             registry=registry)["patient_id"] for name in ("合成 あお", "合成 あか"))
                    homecare_links.link(db, first, 11, actor=staff)
                    homecare_links.link(db, second, 22, actor=staff)
                homecare_mcs_import.sync(db, rooms, registry=registry, generation="synthetic")
                if kind == "held":
                    db.execute("UPDATE mcs_patient_channels SET hold_reason='ambiguous' WHERE project_id=22")
                if kind == "discrepancy":
                    db.execute("UPDATE mcs_patient_channels SET karte_id=99 WHERE project_id IN (11,22)")
                db.commit()
            return care_path

        # (condition, launch scope, care ledger, the column each room opens as)
        conditions = [("merged", None, "merged", {11: [11, 22], 22: [11, 22]}),
                      ("held", None, "held", {11: [11], 22: [22]}),
                      ("discrepancy", None, "discrepancy", {11: [11]}),
                      ("one_room_allowed", {11, 44, 88}, "merged", {11: [11]}),
                      ("explicit_separation", None, "explicit", {11: [11], 22: [22]}),
                      ("facility_shared", None, "merged", {44: [44]}),
                      ("one_room_forbidden", None, "merged", {55: [55], 66: []}),
                      ("three_rooms_one_chart", None, "merged", {77: [77], 78: [78], 79: [79]}),
                      ("old_ledger", None, "old", {11: [11], 22: [22]})]
        ledgers = {}
        for condition, allowed, ledger_kind, columns in conditions:
            with self.subTest(condition=condition):
                if ledger_kind not in ledgers:
                    ledgers[ledger_kind] = care(ledger_kind)

                def read(query, route="chats"):
                    return server.response(snapshot, allowed, route, query, homecare_path=ledgers[ledger_kind])
                for project, ids in columns.items():
                    column = read(f"project={project}")
                    self.assertEqual(column["project_ids"], ids, (condition, project))
                    for row in [*column["items"], *column["replies"]]:
                        self.assertEqual((row["unit_id"], row["unit_kind"]), (ids[0], kinds[row["project_id"]]),
                                         (condition, project, row["message_id"]))
                feed = read("")
                rows = [*feed["items"], *feed["replies"]]
                self.assertTrue(feed["replies"], condition)
                self.assertNotIn("project_ids", feed, "the feed names no room set")
                for row in rows:
                    # The feed's unit of a room is the first room of that room's own column.
                    column = read(f"project={row['project_id']}")
                    self.assertEqual(row["unit_id"], column["project_ids"][0], (condition, row["project_id"]))
                    self.assertEqual(row["unit_kind"], kinds[row["project_id"]], (condition, row["project_id"]))
                if allowed is not None:
                    # Out of scope stays out: never a column, never a unit.
                    shown = {row["unit_id"] for row in rows} | {pid for project in columns for pid in read(f"project={project}")["project_ids"]}
                    self.assertLessEqual(shown, allowed, condition)
                    with self.assertRaisesRegex(ValueError, "project_not_allowed"):
                        read("project=22")
                # The changes panel names its unit by the same rule.
                for project, ids in columns.items():
                    if ids:
                        panel = read(f"project={project}&section=changes", route="panel")
                        self.assertEqual(panel["unit_kind"], kinds[ids[0]], (condition, project))
        # A room of no known type names no kind, in its column, the feed and the panel.
        column = server.response(snapshot, None, "chats", "project=88")
        self.assertEqual((column["project_ids"], column["items"][0]["unit_id"], column["items"][0]["unit_kind"]), ([88], 88, None))
        self.assertIsNone(server.response(snapshot, None, "panel", "project=88&section=changes")["unit_kind"])
        self.assertIsNone(chat.unit_kind({"project_id": 88}), "a snapshot without the type column names no kind")
        self.assertEqual([chat.unit_kind({"project_type": kind}) for kind in ("group", "medical", "patient", "other", None)],
                         ["shared", "patient", "patient", None, None])

    def test_chats_never_reads_forbidden_rooms(self):
        """Forbidden rooms stay out of scoped feeds, columns and reply lanes (Major review)."""
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(tmp)
        path = root / "ledger.db"
        with closing(ledger.Ledger(str(path))) as store:
            with store.db as db:
                db.executemany("""INSERT INTO patients(project_id,patient_name,project_type,karte_id,fetch_state,fetch_reason)
                                  VALUES(?,?,?,?,?,?)""", [
                    (11, "合成 あお", "medical", 71, "complete", None),
                    (22, "合成 あお", "patient", 71, "forbidden", None),
                    (33, "合成 たか", "medical", 72, "complete", None),
                    (44, "合成 しお", "medical", 73, "complete", "permission_denied"),
                    (55, "合成 せい", "medical", 74, "complete", "access_revoked"),
                ])
                for mid, pid in ((1, 11), (2, 22), (3, 33), (4, 22), (5, 44), (6, 55)):
                    db.execute("""INSERT INTO messages(message_id,project_id,parent_id,sender_name,profession,
                                  posted_at_ts,body_text,body_state,content_hash,reply_count)
                                  VALUES(?,?,?,'合成 職員','合成職種',?,?,'full',?,0)""",
                               (mid, pid, 1 if mid == 4 else None, DAY + mid, f"合成記録 {mid}", f"{mid:064x}"))
                db.execute("UPDATE messages SET first_seen=posted_at_ts,updated_seen=posted_at_ts")
        snapshot = ledger.publish_snapshot(str(path), str(root / "snapshots"))
        # The scoped feed takes the caller's set at face value: forbidden rooms must still stay out.
        feed = server.response(snapshot, {11, 22, 33}, "chats", "")
        self.assertNotIn(22, {row["project_id"] for row in feed["items"]}, "posts of a forbidden room never feed")
        self.assertNotIn(22, {row["project_id"] for row in feed["replies"]}, "replies of a forbidden room never feed")
        self.assertEqual({row["project_id"] for row in feed["items"]}, {11, 33})
        # A room forbidden mid-channel never opens as a column, even directly.
        direct = server.response(snapshot, None, "chats", "project=22")
        self.assertEqual(direct["items"], [])
        self.assertEqual(direct["replies"], [])
        # S-2: the column says why it is empty instead of looking like a room without posts.
        self.assertEqual((direct["project_ids"], direct["column_state"]), ([], "no_access"))
        # Revocation is not only the state spelling: the source's reason closes both feed and column too.
        for pid in (44, 55):
            direct = server.response(snapshot, None, "chats", f"project={pid}")
            self.assertEqual(direct["items"], [])
            self.assertEqual((direct["project_ids"], direct["column_state"]), ([], "no_access"))
            feed = server.response(snapshot, {11, pid, 33}, "chats", "")
            self.assertNotIn(pid, {row["project_id"] for row in feed["items"]})
        # A room the snapshot does not know is told apart from a closed one; the open room says so too.
        missing = server.response(snapshot, None, "chats", "project=999")
        self.assertEqual((missing["items"], missing["replies"], missing["project_ids"], missing["column_state"]),
                         ([], [], [999], "unknown_room"))
        opened = server.response(snapshot, None, "chats", "project=11")
        self.assertEqual((opened["project_ids"], opened["column_state"]), ([11], "ok"))
        # Outside the scope stays a refusal that names nothing, known room or not.
        for pid in (22, 999):
            with self.assertRaisesRegex(ValueError, "project_not_allowed"):
                server.response(snapshot, {11}, "chats", f"project={pid}")

    def test_requests_keep_source_room_and_scope(self):
        first = self.view.read("requests", project=11, channel_projects=(11, 22), limit=1)
        self.assertEqual(first["project_ids"], [11, 22])
        second = self.view.read("requests", project=11, channel_projects=(11, 22), limit=1,
                                cursor=first["next_cursor"])
        self.assertEqual([(row["project_id"], row["source_message_id"], row["source_state"])
                          for row in first["items"] + second["items"]], [(22, 2, "unchanged"), (11, 1, "unchanged")])
        with self.assertRaisesRegex(ValueError, "cursor_scope_or_generation_changed"):
            self.view.read("requests", project=11, cursor=first["next_cursor"])

    def test_visit_post_reader_includes_only_visible_individual_rooms_and_logs_each_once(self):
        pid = homecare_links.patient_of(self.hc, 22)
        for allowed, expected in ((None, [11, 22]), ({22}, [22]), ({11}, [11]), ({33}, [])):
            recorded = []
            read = local_chat_homecare.room_posts_reader(
                self.hc, self.snapshot, allowed, record_access=lambda room: recorded.append(room) is None)
            page = read(pid, "2026-11-03", "2026-11-03")
            self.assertEqual(page["state"], "ok" if expected else "missing")
            self.assertEqual({row["project_id"] for row in page["posts"]}, set(expected))
            self.assertEqual(len(page["posts"]), 27 * len(expected))
            self.assertEqual(read(pid, "2026-11-03", "2026-11-03"), page)
            self.assertEqual(recorded, expected)

    def test_source_search_and_sender_pages_do_not_cross_scope(self):
        for kind in ("senders", "search"):
            hits = chat.read(self.view, None, kind, 11, query="合成")["items"]
            self.assertEqual({hit["project_id"] for hit in hits}, {11, 22})
        results = chat.source_search(self.view, None, 11, "合成記録")
        self.assertEqual(results["project_ids"], [11, 22])
        self.assertEqual([hit["message_id"] for hit in results["items"]], [55, 54, 53, 52, 51])
        self.assertEqual(results["items"][0]["room_kind"], "patient")
        second = chat.source_search(self.view, None, 22, "合成記録", cursor=results["next_cursor"])
        self.assertEqual([hit["message_id"] for hit in second["items"]], [50, 49, 48, 47, 46])
        with self.assertRaisesRegex(ValueError, "search_cursor_invalid"):
            chat.source_search(self.view, {11}, 11, "合成記録", cursor=results["next_cursor"])
        with self.assertRaisesRegex(ValueError, "bad_search_scope"):
            patient_search.search(self.view.db, 11, "合成記録", channel_projects=(11, 33))
        single = chat.source_search(self.view, {11}, 11, "合成記録")
        self.assertNotIn("project_ids", single)
        self.assertTrue(all(hit["message_id"] % 2 for hit in single["items"]))

    def test_excerpt_search_binds_only_matches_but_keeps_category_and_cursor_checks(self):
        db = self.view.db
        with patch.object(patient_search, "_record", wraps=patient_search._record) as read, \
                patch.object(patient_search, "_facts", wraps=patient_search._facts) as facts:
            hit = chat.source_search(self.view, None, 11, "合成 疾患２")
            self.assertEqual([row["message_id"] for row in hit["items"]], [2])
            self.assertEqual([call.args[2] for call in read.call_args_list], [2])
            facts.assert_not_called()
            actual = chat.source_search(self.view, None, 11, "合成 分類:病名")
            self.assertEqual([row["message_id"] for row in actual["items"]], [2, 1])
            self.assertGreater(actual["skipped"]["unclassified"], 0)
            self.assertTrue(facts.called)
        full = patient_search.search(db, 22, "合成記録")
        short = patient_search.search(db, 22, "合成記録", include_facts=False)
        self.assertEqual(short["next_cursor"], full["next_cursor"])
        for entry, original in zip(short["items"], full["items"], strict=True):
            self.assertIn("facts", original)
            self.assertEqual(entry, {k: v for k, v in original.items() if k != "facts"})
            self.assertEqual(patient_search.read_source(db, 22, entry["source_ref"])["body_text"], entry["body_text"])
        with patch.object(patient_search, "SCAN_LIMIT", 2):
            page = patient_search.search(db, 11, "疾患１", include_facts=False)
            self.assertEqual((page["scanned"], page["items"], page["range_complete"]), (2, [], False))
            while page["next_cursor"]:
                cursor = page["next_cursor"]
                page = patient_search.search(db, 11, "疾患１", cursor=cursor, include_facts=False)
                self.assertNotEqual(page["next_cursor"], cursor)
            self.assertEqual([item["message_id"] for item in page["items"]], [1])

    def test_search_does_not_count_unavailable_text_as_a_non_match(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "messages.db"
        with closing(ledger.Ledger(str(path))) as store, store.db as db:
            db.execute("INSERT INTO patients(project_id,patient_name,project_type) VALUES(1,'合成 試験','medical')")
            db.executemany("INSERT INTO messages(message_id,project_id,body_state,content_hash,body_text) "
                           "VALUES(?,1,?,?,?)", [(mid, state, f"{mid:064x}", text) for mid, state, text in (
                               (1, "full", "合成 原文"), (2, "partial", "合成 原文"), (3, "deleted", "合成 原文"),
                               (4, "full", b"synthetic"), (5, "full", "別の文字列"))])
            db.commit()
            with patch.object(patient_search, "_record", wraps=patient_search._record) as read:
                result = patient_search.search(db, 1, "合成原", include_facts=False)
            self.assertEqual((result["scanned"], result["unavailable"]), (4, 2))
            self.assertEqual([call.args[2] for call in read.call_args_list], [1])
            ref = result["items"][0]["source_ref"]
            db.execute("UPDATE messages SET body_text='合成 更新' WHERE message_id=1")
            db.commit()
            with self.assertRaisesRegex(ValueError, "search_source_changed"):
                patient_search.read_source(db, 1, ref)

    def test_repeated_panel_notices_keep_differing_reasons_and_page_boundaries(self):
        panels = [{"head": ["同じ期間"], "notes": ["共通", "履歴未取得"], "empty": "判定中", "pages": 1},
                  {"head": ["同じ期間"], "notes": ["共通", "一部取得"], "empty": "判定中", "pages": 2}]
        first = patient_channel_view.combined_panel((11, 22), panels, "確認")
        self.assertEqual(first["head"], ["両室とも　同じ期間"])
        self.assertEqual(first["notes"], ["両室とも　共通", "医療者側　履歴未取得", "患者側　一部取得"])
        self.assertEqual(first["empty"], "両室とも　判定中")
        last = patient_channel_view.combined_panel((11, 22), panels, "確認", page=1)
        self.assertEqual(last["head"], ["患者側　同じ期間"])
        self.assertEqual(last["notes"], ["患者側　共通", "患者側　一部取得"])
        self.assertEqual(last["empty"], "患者側　判定中")
        panels[0]["head"].append("別の条件")
        self.assertEqual(patient_channel_view.combined_panel((11, 22), panels, "確認")["head"],
                         ["医療者側　同じ期間", "医療者側　別の条件", "患者側　同じ期間"])

    def test_two_room_measurements_keep_their_table_rows(self):
        def measured(view, project, page, cfg):
            row = {"project_id": project, "message_id": project * 10, "name": "合成 体温", "value": "36.5"}
            return {"title": "測定値", "items": [{"text": "合成 体温 36.5"}], "measurements": [row],
                    "page": 0, "pages": 1, "more": 0}
        with patch.object(chat, "_measurements_panel", side_effect=measured):
            data = chat.panel(self.view, None, 11, "measurements")["panel"]
        self.assertEqual([(row["project_id"], row["room_kind"], row["message_id"]) for row in data["measurements"]],
                         [(11, "medical", 110), (22, "patient", 220)])

    def test_ocr_search_opens_the_attachment_in_its_own_room(self):
        cfg = {"attachment_ocr": {"enabled": True, "executable": "/synthetic/yomitoku"}}
        with patch.object(chat, "_settings", return_value=(cfg, None)):
            with patch.object(patient_search, "_record", wraps=patient_search._record) as read:
                missing = chat.source_search(self.view, None, 11, "合成 不一致 資料:添付")
                self.assertFalse(missing["items"])
                read.assert_not_called()
            hit, = chat.source_search(self.view, None, 11, "検索対象 資料:添付")["items"]
            self.assertEqual((hit["project_id"], hit["room_kind"], hit["message_id"], hit["page"]),
                             (22, "patient", 4, 1))
            self.assertNotIn("source_ref", hit)
            self.assertEqual(chat.source_search(self.view, {11}, 11, "検索対象 資料:添付")["items"], [])
            answer = chat.read(self.view, None, "attachments", 11, message_id=hit["message_id"])
            self.assertEqual((answer["project_id"], answer["items"][0]["name"]), (22, "合成資料.pdf"))

    def test_brief_reads_sources_once_per_room_and_rechecks_each_request(self):
        view = self.view
        before = view.db.total_changes
        for project in (11, 22):
            for since in (None, DAY):
                expected = [patient_brief.section(view.db, project, key, cfg={}, now=view.meta["generated_at"],
                                                  since=since) for key in patient_brief.VISIT_SECTIONS]
                with patch.object(patient_context_view, "evidence", wraps=patient_context_view.evidence) as sources, \
                        patch.object(patient_context_view, "care_events", wraps=patient_context_view.care_events) as care, \
                        patch.object(patient_context_view, "replies", wraps=patient_context_view.replies) as replies:
                    for _ in range(2):
                        visit = patient_brief.visit_brief(view, project, cfg={}, since=since)
                        self.assertEqual(visit["sections"], expected)
                    self.assertEqual(sources.call_count, 2)
                    self.assertEqual(care.call_count, 2)
                    self.assertEqual([call.args[1] for call in replies.call_args_list], [project, project])
        self.assertEqual(view.db.total_changes, before)

    def test_visit_cards_recheck_expired_replies_and_keep_each_room_separate(self):
        expired = {"items": [], "generated_at": 1, "valid_until": 2, "next_planned": None}
        with patch.object(patient_context_view, "replies", return_value=expired) as replies:
            patient_brief.visit_brief(self.view, 11, cfg={}, sections=("replies", "previsit"))
        self.assertEqual([call.args[1] for call in replies.call_args_list], [11, 11])
        with patch.object(patient_context_view, "replies", wraps=patient_context_view.replies) as replies:
            chat.brief(self.view, None, 11)
            self.assertEqual([call.args[1] for call in replies.call_args_list], [11, 22])
            chat.brief(self.view, {22}, 22)
            self.assertEqual([call.args[1] for call in replies.call_args_list], [11, 22, 22])

    def test_reply_projection_reads_authors_only_for_current_requests_in_this_room(self):
        view = patient_context_view._replies_view
        requests = [{"mid": 3, "ctx": "合成 一"}, {"mid": 2, "ctx": "別の部屋"},
                    {"mid": 1, "ctx": "合成 二"}, {"mid": 3, "ctx": "合成 三"}]
        with patch.object(patient_context_view, "participants", wraps=patient_context_view.participants) as authors:
            for candidates in ([], [requests[1]], [{"mid": 99999}]):
                self.assertEqual(view(self.view.db, 11, {"recent_requests": candidates})["items"], [])
            authors.assert_not_called()
            result = view(self.view.db, 11, {"recent_requests": requests})
        self.assertEqual(authors.call_count, 1)
        self.assertEqual([item["text"] for item in result["items"]], ["合成 一", "合成 二", "合成 三"])
        self.assertTrue(all("合成 職員" in item["sender"] for item in result["items"]))

    def test_context_side_cards_reuse_only_the_current_rooms_coverage(self):
        app, _, _ = self._sheet_app()
        for allowed, project, visible in ((None, 11, [11, 22]), ({11}, 11, [11]), ({22}, 22, [22])):
            def read(route, **params):
                return server.response(app.snapshot, allowed, route, urlencode({"project": project, **params}),
                                       homecare_path=app.homecare)

            plain = read("context")
            self.assertNotIn("side", plain)
            with patch.object(patient_context_view, "evidence", wraps=patient_context_view.evidence) as evidence:
                for _ in range(2):
                    result = read("context", side="1")
                    self.assertEqual(server.read_subject("context", f"project={project}&side=1", result),
                                     (project, visible, False))
                    side = result.pop("side")
                    self.assertEqual(result, plain)
                self.assertEqual([call.args[1] for call in evidence.call_args_list], visible * 2)
            self.assertEqual(set(side), {"signals", "replies"})
            for section in side:
                panel = read("panel", section=section)["panel"]
                self.assertEqual(side[section]["items"], panel["items"][:5])
                for key in ("empty", "notes"):
                    self.assertEqual(side[section][key], panel[key])
                self.assertEqual(side[section]["more"], len(panel["items"]) > 5 or bool(panel.get("more"))
                                 or (panel.get("pages") or 1) > 1)
        for route, query in (("context", "side=0"), ("context", "side=1&side=1"), ("context", "side=1&q=x"),
                             ("timeline", "side=1"), ("panel", "section=signals&side=1")):
            with self.subTest(route=route, query=query), self.assertRaisesRegex(ValueError, "bad_arguments"):
                server.response(app.snapshot, None, route, f"project=11&{query}", homecare_path=app.homecare)
        with self.assertRaisesRegex(ValueError, "project_not_allowed"):
            server.response(app.snapshot, {11}, "context", "project=22&side=1", homecare_path=app.homecare)

    def test_side_cards_cap_rows_keep_notes_and_isolate_failures(self):
        sample = {"items": [{"text": str(i), "message_id": i} for i in range(1, 8)], "notes": ["合成 未確認"]}
        with patch.object(patient_brief, "open_signals", return_value=sample), \
                patch.object(patient_context_view, "replies", side_effect=ValueError("unavailable")):
            data = chat.read(self.view, {11}, "context", 11, side=True)
        self.assertEqual(len(data["side"]["signals"]["items"]), 5)
        self.assertTrue(data["side"]["signals"]["more"])
        self.assertEqual(data["side"]["signals"]["notes"], sample["notes"])
        self.assertIsNone(data["side"]["replies"])
        self.assertEqual(data["sections"], chat.read(self.view, {11}, "context", 11)["sections"])
        with self.assertRaisesRegex(ValueError, "bad_arguments"):
            patient_brief.section(self.view.db, 11, "replies", cfg={}, now=DAY, reply_statuses={22: {}})

    def _sheet_app(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        registry = homecare_catalog.registry(["pharmacy"])
        app = SimpleNamespace(homecare=root / "care.db", homecare_registry=registry,
                              snapshot=self.snapshot, allowed=None)
        db = self.enterContext(closing(homecare_store.connect(app.homecare, registry.modules)))
        homecare_mcs_import.sync(db, patient_channels.rooms(self.view.db, None),
                                 registry=registry, generation="synthetic")
        return app, db, homecare_links.patient_of(db, 11)

    def test_sheet_post_reads_both_origins_in_place_and_records_the_visible_channel(self):
        app, _, patient = self._sheet_app()
        clock = self.enterContext(patch.object(mcs_view, "time", wraps=mcs_view.time))
        clock.time.return_value = self.view.meta["generated_at"] + 10

        def get(part, project, message, **params):
            query = urlencode(dict(patient=patient, scope=f"person:{patient}", part=part,
                                   project=project, message=message, **params))
            result = local_chat_homecare.answer(app, "GET", "sheet-post", query)
            self.assertEqual(result["patient_id"], patient)
            self.assertEqual(result["snapshot"], result["data"]["snapshot"])
            self.assertEqual(result["warnings"], result["data"].get("warnings"))
            expected = (None, [11, 22]) if app.allowed is None else (22, [22])
            self.assertEqual(local_chat_homecare.mcs_subject("GET", "sheet-post", query, None, result), expected)
            return result["data"]

        for source, message in ((11, 1), (22, 2), (22, 4), (22, 55)):
            for part in ("evidence", "attachments", "thread"):
                data = get(part, source, message)
                self.assertEqual(data, chat.read(self.view, None, part, source, message_id=message))
            self.assertEqual(get("meds", source, message, page=0),
                             chat.panel(self.view, None, source, "meds", message_id=message))
        app.allowed = {22}
        self.assertEqual(get("thread", 22, 2)["items"][0]["message_id"], 55)
        self.assertEqual(get("attachments", 22, 4)["items"][0]["message_id"], 4)

    def test_sheet_post_rejects_stale_links_wrong_origins_unrelated_messages_and_bad_parts(self):
        app, db, patient = self._sheet_app()

        def get(**params):
            query = urlencode({"patient": patient, "project": 22, "message": 2, "part": "evidence", **params})
            return local_chat_homecare.answer(app, "GET", "sheet-post", query)

        for part in ("evidence", "thread", "attachments", "meds"):
            for source, message in ((11, 2), (22, 1), (22, 56)):
                with self.assertRaisesRegex(ValueError, "message_not_found"):
                    get(part=part, project=source, message=message)
            with self.assertRaisesRegex(ValueError, "project_not_allowed"):
                get(part=part, project=33, message=56)
        for query in ({"part": "timeline"}, {"part": "context"}, {"part": "meds", "page": -1},
                      {"part": "meds", "cursor": "abc"}, {"page": 0}, {"cursor": "abc"}, {"other": "abc"}):
            with self.assertRaisesRegex(ValueError, "bad_request|bad_arguments"):
                get(**query)
        with self.assertRaisesRegex(ValueError, "bad_scope"):
            get(scope=f"person:{homecare_links.patient_of(db, 33)}")
        app.allowed = {11}
        with self.assertRaisesRegex(ValueError, "project_not_allowed"):
            get()
        app.allowed = None
        actor = homecare_records.create(db, "staff", {"name": "合成 職員"}, actor=None, registry=app.homecare_registry)
        homecare_links.unlink(db, patient, 11, actor=actor["staff_id"])
        for part in ("evidence", "thread", "attachments", "meds"):
            with self.assertRaisesRegex(ValueError, "project_not_allowed"):
                get(part=part)

    def test_patient_timeline_checks_the_live_link_scope_cursor_and_access_log_for_each_page(self):
        app, db, patient = self._sheet_app()
        # Compare the entire response including snapshot_age_s at a fixed moment.
        clock = self.enterContext(patch.object(mcs_view, "time", wraps=mcs_view.time))
        clock.time.return_value = self.view.meta["generated_at"] + 10

        def get(**params):
            query = urlencode({"patient": patient, **params})
            return local_chat_homecare.answer(app, "GET", "sheet-timeline", query)

        first = get(scope=f"person:{patient}")
        self.assertEqual(set(first["patient"]), {"patient_id", "name", "kana", "birth_date", "status"})
        self.assertEqual(first["mcs"]["project_ids"], [11, 22])
        self.assertEqual(first["timeline"], chat.read(self.view, None, "timeline", 11))
        shortcut = get(project=11, shortcut=1, scope=f"person:{patient}")
        self.assertEqual(shortcut["patient"], {"patient_id": patient})
        self.assertEqual(shortcut["mcs"], {"project_id": 11, "project_ids": [11, 22], "kind": "patient_room"})
        self.assertEqual(shortcut["timeline"], first["timeline"])
        cursor = first["timeline"]["next_cursor"]
        self.assertTrue(cursor)
        more = get(project=11, cursor=cursor)
        self.assertEqual(more["patient"], {"patient_id": patient})
        self.assertEqual(more["timeline"], chat.read(self.view, None, "timeline", 11, cursor=cursor))
        for result in (first, shortcut, more):
            self.assertEqual(result["snapshot"], result["timeline"]["snapshot"])
            self.assertEqual(result["warnings"], result["timeline"]["warnings"])
            self.assertEqual(local_chat_homecare.mcs_subject("GET", "sheet-timeline", "", None, result),
                             (None, [11, 22]))
        self.assertNotIn("timeline", get(project=33, cursor=cursor))
        self.assertNotIn("timeline", get(project=33, shortcut=1))
        for invalid in ({"shortcut": 1}, {"project": 11, "shortcut": 0},
                        {"project": 11, "shortcut": 1, "cursor": cursor}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "bad_request"):
                get(**invalid)
        with self.assertRaisesRegex(ValueError, "bad_scope"):
            get(project=11, shortcut=1, scope=f"person:{homecare_links.patient_of(db, 33)}")
        with self.assertRaisesRegex(ValueError, "bad_scope"):
            get(scope=f"person:{homecare_links.patient_of(db, 33)}")
        with self.assertRaisesRegex(ValueError, "bad_request"):
            get(cursor=cursor)
        app.allowed = {11}
        self.assertEqual(get()["timeline"], chat.read(self.view, {11}, "timeline", 11))
        with self.assertRaisesRegex(ValueError, "cursor_scope_or_generation_changed"):
            get(project=11, cursor=cursor)
        app.allowed = {22}
        for params in ({"project": 11, "cursor": cursor}, {"project": 11, "shortcut": 1}):
            with self.subTest(params=params), self.assertRaisesRegex(ValueError, "project_not_allowed"):
                get(**params)
        self.assertEqual(get(project=22, shortcut=1)["mcs"], {"project_id": 22, "kind": "patient_room"})
        self.assertEqual(get()["timeline"], chat.read(self.view, {22}, "timeline", 22))
        app.allowed = None
        actor = homecare_records.create(db, "staff", {"name": "合成 職員"}, actor=None, registry=app.homecare_registry)
        homecare_links.unlink(db, patient, 11, actor=actor["staff_id"])
        detached = get(project=11, cursor=cursor)
        self.assertNotIn("timeline", get(project=11, shortcut=1))
        self.assertIsNone(detached["mcs"]["project_id"])
        self.assertNotIn("timeline", detached)
        self.assertIsNone(local_chat_homecare.mcs_subject("GET", "sheet-timeline", "", None, detached))

    def test_parallel_sheet_cards_resolve_patient_last_visit_and_authorized_rooms_together(self):
        app, db, patient = self._sheet_app()
        registry = app.homecare_registry
        query = f"patient={patient}&project=11"

        def cards(params=query):
            return local_chat_homecare.answer(app, "GET", "sheet-brief", params)

        self.assertIsNone(cards()["data"]["since"])
        with self.assertRaisesRegex(ValueError, "bad_scope"):
            cards(query + f"&scope=person:{homecare_links.patient_of(db, 33)}")
        staff = homecare_records.create(db, "staff", {"name": "合成 職員",
                                        "qualifications": ["pharmacy.pharmacist"]}, actor=None, registry=registry)
        homecare_visits.create(db, registry, {"patient_id": patient, "kind": "pharmacy.home_visit",
                               "staff_id": staff["staff_id"], "visit_date": "2026-11-02", "status": "done"},
                               actor=staff["staff_id"])
        sheet = local_chat_homecare.answer(app, "GET", "sheet", f"patient={patient}")
        result = cards()
        since = sheet["mcs"]["since"]
        self.assertIsInstance(since, int)
        self.assertEqual(result["mcs"], sheet["mcs"])
        self.assertEqual(result["patient_id"], patient)
        self.assertEqual(result["data"], chat.brief(self.view, None, 11, since=since))
        self.assertEqual(result["snapshot"], result["data"]["snapshot"])
        self.assertEqual(local_chat_homecare.mcs_subject("GET", "sheet-brief", query, None, result), (None, [11, 22]))
        for section in ("background", "signals"):
            follow = cards(query + f"&section={section}&page=0")
            self.assertEqual(follow["snapshot"], follow["data"]["snapshot"])
            self.assertEqual(follow["data"], chat.panel(self.view, None, 11, section,
                                                       since=None if section == "signals" else since))
        for bad in (f"patient={patient}&project=33", f"patient={patient}&project=22", query + "&section=background",
                    query + "&section=changes&page=-1", query + "&section=meds&page=1", query + "&since=0",
                    query + "&section=previsit&page=100001", query + "&project=33"):
            with self.subTest(query=bad), self.assertRaises(ValueError):
                cards(bad)
        app.allowed = {22}
        with self.assertRaisesRegex(ValueError, "project_not_allowed"):
            cards()
        restricted = cards(f"patient={patient}&project=22")
        self.assertNotIn("project_ids", restricted["mcs"])
        self.assertEqual(restricted["data"], chat.brief(self.view, {22}, 22, since=since))
        self.assertEqual(local_chat_homecare.mcs_subject("GET", "sheet-brief", "", None, restricted), (22, [22]))
        app.allowed = None
        # The chat deck's columns know the room but not the ledger patient: the project alone
        # resolves the same patient through the reserved link, and an unlinked room never guesses.
        resolved = cards("project=11")
        self.assertEqual(resolved["patient_id"], patient)
        self.assertEqual(resolved["data"], cards()["data"])
        # A sibling room resolves the patient but stays anchored exactly like the patient form.
        with self.assertRaises(ValueError):
            cards("project=22")
        with self.assertRaisesRegex(ValueError, "patient_not_linked"):
            cards("project=999")
        residents = [homecare_records.create(db, "patient", {"name": f"合成 入居者{index}", "phone": "0"},
                                             actor=staff["staff_id"], registry=registry)["patient_id"]
                     for index in range(2)]
        for resident in residents:
            homecare_links.link(db, resident, 44, actor=staff["staff_id"], kind="facility_group")
        with self.assertRaisesRegex(ValueError, "patient_link_ambiguous"):
            cards("project=44")
        with self.assertRaisesRegex(ValueError, "bad_request"):
            cards("project=abc")

    def test_context_brief_and_patient_panels_show_both_sources_in_one_patient_scope(self):
        data = chat.read(self.view, None, "context", 22)
        self.assertEqual(data["project_ids"], [11, 22])
        items = [item for section in data["sections"] for item in section["items"]]
        self.assertEqual({(i["room_kind"], i["message_id"]) for i in items}, {("medical", 1), ("patient", 2)})
        background = chat.panel(self.view, None, 11, "background")["panel"]
        self.assertEqual({i["project_id"] for i in background["items"]}, {11, 22})
        brief = chat.brief(self.view, None, 22, since=DAY)
        self.assertEqual(brief["project_ids"], [11, 22])
        self.assertEqual(next(s for s in brief["sections"] if s["key"] == "background")["items"], background["items"])
        self.assertEqual(chat.registered(self.view, None, 22)["project_id"], 11)
        only = chat.read(self.view, {22}, "context", 22)
        self.assertNotIn("project_ids", only)
        self.assertEqual({i["message_id"] for section in only["sections"] for i in section["items"]}, {2})
        self.assertNotIn("project_id", chat.registered(self.view, {22}, 22))

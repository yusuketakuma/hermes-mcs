"""Synthetic contracts for the seven-day patient board and its ingestion-time marks."""
import time

import ledger
import patient_board
import patient_day_marks
import mcs_view

JST_DAY = 1793631600  # 2026-11-03 00:00 JST


def _store(tmp_path, patients=2):
    store = ledger.Ledger(str(tmp_path / "ledger.db"))
    with store.db:
        for pid in range(1, patients + 1):
            state = "complete" if pid == 1 else "incomplete"
            store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state,last_complete_fetch) VALUES(?,?,?,?)",
                             (pid, f"合成 {pid}", state, JST_DAY + 7200 if pid == 1 else None))
        store.db.execute(
            """INSERT INTO messages(message_id,project_id,posted_at_ts,body_text,body_state,content_hash,first_seen,updated_seen)
               VALUES(100,1,?,'合成の本文','full',?,?,?)""",
            (JST_DAY + 3600, "a" * 64, JST_DAY + 3600, JST_DAY + 3600))
        store.db.execute(
            """INSERT INTO followup_items(item_id,source_key,kind,project_id,message_id,priority,first_seen_at,last_seen_at,opened_at)
               VALUES('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','urgent:100','urgent',1,100,3,?,?,?)""",
            (JST_DAY + 3600, JST_DAY + 3600, JST_DAY + 3600))
    patient_day_marks.sync(store.db, now=JST_DAY + 7200)
    store.db.commit()
    return store


def test_board_reads_ingestion_marks_and_distinguishes_incomplete_patients(tmp_path):
    store = _store(tmp_path)
    try:
        snap = ledger.publish_snapshot(str(tmp_path / "ledger.db"), str(tmp_path / "snapshots"))
        view = mcs_view.View(snap)
        try:
            found = patient_board.board(view, None, now=JST_DAY + 7200)
            assert found["computed"] is True and len(found["days"]) == 7
            first, second = found["items"]
            marks = first["days"][-1]["marks"]
            assert [(row["kind"], row["count"], row["refs"]) for row in marks] == [
                ("urgent", 1, [{"message_id": 100}])]
            assert all(not row["marks"] for row in second["days"])
            assert all(row["state"] == "incomplete" for row in second["days"])
            assert [row["state"] for row in first["days"]][:-1] == ["unverified"] * 6
            assert first["days"][-1]["state"] == "open"
            assert first["status"] == "緊急1"
            assert second["status"] == ""
            assert "合成記録" not in str(found)
        finally:
            view.close()
    finally:
        store.close()


def test_board_two_hundred_patients_is_one_bounded_read(tmp_path):
    store = _store(tmp_path, patients=200)
    try:
        snap = ledger.publish_snapshot(str(tmp_path / "ledger.db"), str(tmp_path / "snapshots"))
        view = mcs_view.View(snap)
        try:
            queries = []
            view.db.set_trace_callback(queries.append)
            started = time.monotonic()
            found = patient_board.board(view, None, now=JST_DAY + 7200)
            elapsed = time.monotonic() - started
            view.db.set_trace_callback(None)
            assert len(found["items"]) == 200
            assert len(queries) == 5
            assert elapsed < 1.0
        finally:
            view.close()
    finally:
        store.close()


def test_extraction_marks_rebuild_only_the_changed_post_day(tmp_path):
    import json

    store = _store(tmp_path)
    try:
        content = {"urgency": "high",
                   "requests": [{"kind": "request", "action": "合成の確認"}],
                   "meds": [{"name": "合成薬", "action": "start", "subject": "patient"}],
                   "events": ["admission"]}
        meta = {"hash": "a" * 64, "inference_engine_version": "1.0"}
        store.db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,meta,created_at) VALUES(?,?,?,?,?,?)",
                         ("extract_llm", 1, 100, json.dumps(content), json.dumps(meta), JST_DAY + 3700))
        patient_day_marks.sync(store.db, now=JST_DAY + 7200)
        rows = store.db.execute(
            "SELECT kind,count,source_refs,updated_at FROM patient_day_marks WHERE project_id=1 ORDER BY kind").fetchall()
        kinds = {row["kind"] for row in rows}
        assert {"post", "urgent", "task", "rx_change", "admission"} <= kinds
        assert all(row["updated_at"] == JST_DAY + 7200 for row in rows)
        assert all("合成" not in row["source_refs"] for row in rows)

        before = [tuple(row) for row in rows]
        later = JST_DAY + 10800
        patient_day_marks.sync(store.db, now=later)
        after = [tuple(row) for row in store.db.execute(
            "SELECT kind,count,source_refs,updated_at FROM patient_day_marks WHERE project_id=1 ORDER BY kind").fetchall()]
        assert after == before
    finally:
        store.close()


def test_board_marks_planned_homecare_visits_for_linked_patients(tmp_path):
    import homecare_catalog
    import homecare_records
    import homecare_store

    store = _store(tmp_path)
    registry = homecare_catalog.registry(["pharmacy"])
    hc = homecare_store.connect(tmp_path / "homecare.db", registry.modules)
    admin = homecare_records.create(hc, "staff", {"name": "合成 管理者"}, actor=None, registry=registry)
    patient = homecare_records.create(hc, "patient", {"name": "合成 両方", "phone": "000"}, actor=admin["staff_id"], registry=registry)
    day = patient_board.datetime.fromtimestamp(JST_DAY + 7200, patient_board.JST).date().isoformat()
    try:
        with hc:
            hc.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,kind,actor_staff_id,at) VALUES(?,?,?,?,?,?)",
                       (patient["patient_id"], 1, "link", "patient_room", admin["staff_id"], 1000.0))
            hc.execute("INSERT INTO visits(patient_id,kind,visit_date,status,note,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                       (patient["patient_id"], "core.visit", day, "planned", "", 1000.0, 1000.0))
        snap = ledger.publish_snapshot(str(tmp_path / "ledger.db"), str(tmp_path / "snapshots"))
        view = mcs_view.View(snap)
        try:
            found = patient_board.board(view, None, homecare_db=hc, now=JST_DAY + 7200)
            marks = found["items"][0]["days"][-1]["marks"]
            visit = next(row for row in marks if row["kind"] == "visit")
            assert visit["count"] == 1 and list(visit["refs"][0]) == ["visit_id"]
            assert found["items"][0]["status"] == "緊急1・次回訪問 11/3"
        finally:
            view.close()
    finally:
        hc.close()
        store.close()


def test_board_status_names_the_next_planned_visit_beyond_the_seven_days(tmp_path):
    import homecare_catalog
    import homecare_records
    import homecare_store

    store = _store(tmp_path)
    registry = homecare_catalog.registry(["pharmacy"])
    hc = homecare_store.connect(tmp_path / "homecare.db", registry.modules)
    admin = homecare_records.create(hc, "staff", {"name": "合成 管理者"}, actor=None, registry=registry)
    patient = homecare_records.create(hc, "patient", {"name": "合成 両方", "phone": "000"},
                                      actor=admin["staff_id"], registry=registry)
    try:
        with hc:
            hc.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,kind,actor_staff_id,at) VALUES(?,?,?,?,?,?)",
                       (patient["patient_id"], 1, "link", "patient_room", admin["staff_id"], 1000.0))
            for visit_date, status in (("2026-11-01", "planned"), ("2026-11-12", "cancelled"),
                                       ("2026-11-20", "planned"), ("2026-11-14", "planned")):
                hc.execute("INSERT INTO visits(patient_id,kind,visit_date,status,note,created_at,updated_at) "
                           "VALUES(?,?,?,?,?,?,?)",
                           (patient["patient_id"], "core.visit", visit_date, status, "", 1000.0, 1000.0))
        snap = ledger.publish_snapshot(str(tmp_path / "ledger.db"), str(tmp_path / "snapshots"))
        view = mcs_view.View(snap)
        try:
            found = patient_board.board(view, None, homecare_db=hc, now=JST_DAY + 7200)
            first = found["items"][0]
            # the past visit inside the window stays a cell mark; the status names the nearest future one
            assert [row["kind"] for row in first["days"][-3]["marks"]] == ["visit"]
            assert first["status"] == "緊急1・次回訪問 11/14"
        finally:
            view.close()
    finally:
        hc.close()
        store.close()


def test_board_caps_jump_targets_per_mark_and_keeps_the_full_count(tmp_path):
    import json
    store = _store(tmp_path)
    try:
        refs = [{"message_id": mid} for mid in range(1000, 1000 + patient_board.MAX_REFS + 5)]
        with store.db:
            store.db.execute("UPDATE patient_day_marks SET source_refs=? WHERE project_id=1 AND kind='urgent'",
                             (json.dumps(refs),))
        snap = ledger.publish_snapshot(str(tmp_path / "ledger.db"), str(tmp_path / "snapshots"))
        view = mcs_view.View(snap)
        try:
            found = patient_board.board(view, None, now=JST_DAY + 7200)
            mark = found["items"][0]["days"][-1]["marks"][0]
            assert mark["refs"] == refs[:patient_board.MAX_REFS]
            assert mark["ref_count"] == len(refs)
        finally:
            view.close()
    finally:
        store.close()


def test_sync_rebuilds_only_the_day_of_a_reextracted_post(tmp_path, monkeypatch):
    import json

    store = _store(tmp_path)
    try:
        meta = {"hash": "a" * 64, "inference_engine_version": "1.0"}
        content = json.dumps({"urgency": "high"})
        store.db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,meta,created_at) VALUES(?,?,?,?,?,?)",
                         ("extract_llm", 1, 100, content, json.dumps(meta), JST_DAY + 3700))
        patient_day_marks.sync(store.db, now=JST_DAY + 7200)
        store.db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,meta,created_at) VALUES(?,?,?,?,?,?)",
                         ("extract_llm", 1, 100, json.dumps({"urgency": "routine"}), json.dumps(meta), JST_DAY + 7300))
        store.db.commit()
        rebuilt = []
        real = patient_day_marks._rebuild_day

        def watched(db, day, *, now):
            rebuilt.append(day)
            return real(db, day, now=now)

        monkeypatch.setattr(patient_day_marks, "_rebuild_day", watched)
        patient_day_marks.sync(store.db, now=JST_DAY + 10800)
        assert rebuilt == [patient_day_marks._day(JST_DAY + 3600)]
    finally:
        store.close()


def test_fact_marks_ignore_questions_planned_negated_and_unverified_meds():
    assert patient_day_marks._fact_kinds({
        "requests": [{"kind": "question", "action": "合成の質問"},
                     {"kind": "self_plan", "action": "合成の自分の対応"}],
        "meds": [{"name": "合成薬", "action": "start", "status": "planned", "subject": "patient"},
                 {"name": "合成薬", "action": "stop", "status": "current", "subject": "patient", "negated": True},
                 {"name": "合成薬", "action": "change", "status": "current", "subject": "patient", "unverified": True}],
        "events": ["visit"]}) == set()

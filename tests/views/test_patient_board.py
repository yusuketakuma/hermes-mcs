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
            store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state) VALUES(?,?,?)",
                             (pid, f"合成 {pid}", state))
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
            started = time.monotonic()
            found = patient_board.board(view, None, now=JST_DAY + 7200)
            elapsed = time.monotonic() - started
            assert len(found["items"]) == 200
            assert elapsed < 1.0
        finally:
            view.close()
    finally:
        store.close()

"""Scaling measurements for synthetic cross-patient local-chat reads."""
import json

import pytest

import followup_items
import ledger
import local_chat_view
import mcs_view
from cross_patient_perf_kit import build_cross_patient_snapshot, measure_read


def measure_patient_list(view):
    return measure_read(view.db, lambda: local_chat_view.patients(view, None))


@pytest.mark.perf
def test_patient_list_read_scales_without_superlinear_growth(tmp_path):
    measured = []
    for patients in (120, 240):
        snapshot = build_cross_patient_snapshot(tmp_path / f"case-{patients}", patients=patients)
        view = mcs_view.View(snapshot)
        try:
            page, stats = measure_patient_list(view)
        finally:
            view.close()
        assert len(page["items"]) == 60
        measured.append((patients, stats))
        print(f"cross_patient_patient_list patients={patients} {json.dumps(stats, sort_keys=True)}")

    small, large = measured[0][1], measured[1][1]
    # The page size is fixed at 60, so the read should not scan proportionally
    # more work when the number of rooms doubles.  Wall time gets more slack
    # than VM work because CI machines are shared even when perf tests run serially.
    assert large["query_count"] <= small["query_count"] * 2.2
    assert large["sqlite_steps"] <= small["sqlite_steps"] * 2.5
    assert large["elapsed_s"] <= small["elapsed_s"] * 3.0


@pytest.mark.perf
def test_followups_first_page_read_scales_with_the_page_not_the_patient_count(tmp_path):
    measured = []
    for patients in (120, 240):
        path = tmp_path / f"followups-{patients}.db"
        store = ledger.Ledger(str(path))
        try:
            with store.db:
                store.db.executemany(
                    "INSERT INTO patients(project_id,patient_name,fetch_state) VALUES(?,?,?)",
                    [(pid, f"合成患者{pid}", "complete") for pid in range(1, patients + 1)])
                store.db.executemany(
                    "INSERT INTO followup_items(item_id,source_key,kind,project_id,priority,"
                    "first_seen_at,last_seen_at,closed_at) VALUES(?,?,?,?,?,?,?,NULL)",
                    [(f"{pid:032x}", f"synthetic:{pid}", "signal", pid, 10,
                      1000.25 + pid, 1000.25 + pid) for pid in range(1, patients + 1)])
            snapshot = ledger.publish_snapshot(str(path), str(tmp_path / f"snapshots-{patients}"))
        finally:
            store.close()
        view = mcs_view.View(snapshot)
        try:
            page, stats = measure_read(view.db, lambda: followup_items.page(view, None))
        finally:
            view.close()
        assert len(page["items"]) == 100 and page["next_cursor"]
        measured.append(stats)

    small, large = measured
    assert large["query_count"] == small["query_count"]
    assert large["sqlite_steps"] <= small["sqlite_steps"] * 1.5

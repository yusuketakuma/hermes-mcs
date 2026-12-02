"""Scaling measurements for synthetic cross-patient local-chat reads."""
import json

import pytest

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

"""The patient list reads counts built ahead: a page costs the same at twice the patients, in every sort."""
import json

import pytest

import local_chat_view
import mcs_view
import patient_context_view
from cross_patient_perf_kit import build_cross_patient_snapshot, measure_read


@pytest.fixture(autouse=True)
def _fresh_generation_cache():
    local_chat_view._CACHE.clear()
    yield
    local_chat_view._CACHE.clear()


@pytest.fixture(scope="module")
def snapshots(tmp_path_factory):
    root = tmp_path_factory.mktemp("patient-list-scale")
    return {patients: build_cross_patient_snapshot(root / f"case-{patients}", patients=patients,
                                                   min_posts=3, max_posts=8)
            for patients in (60, 120)}


@pytest.mark.parametrize("sort", ["activity", "waiting", "name"])
def test_first_list_page_builds_nothing_and_scales_with_the_page(snapshots, monkeypatch, sort):
    monkeypatch.setattr(patient_context_view, "replies",
                        lambda *a: (_ for _ in ()).throw(AssertionError("built in the request")))
    measured = []
    for patients, snapshot in sorted(snapshots.items()):
        local_chat_view._CACHE.clear()
        view = mcs_view.View(snapshot)
        try:
            page, stats = measure_read(view.db, lambda: local_chat_view.patients(view, None, sort=sort))
            counts = {pid: local_chat_view.counts(view, None, pid)
                      for pid in (page["items"][0]["project_id"], page["items"][-1]["project_id"])}
        finally:
            view.close()
        assert len(page["items"]) == 60
        # Every listed patient carries counts built at publish time, the same ones its heading shows.
        assert all(item["replies"]["state"] != "not_computed" for item in page["items"])
        for item in page["items"]:
            if item["project_id"] in counts:
                assert item["replies"] == counts[item["project_id"]]["replies"]
                assert item["open_signals"] == counts[item["project_id"]]["open_signals"]
        measured.append(stats)
        print(f"patient_list sort={sort} patients={patients} {json.dumps(stats, sort_keys=True)}")
    small, large = measured
    # Doubling the patients leaves the page's query count unchanged; the ordering itself reads every
    # patient once, so VM work may grow with them but stays well under the per-row builds it replaced.
    assert large["query_count"] <= small["query_count"] + 2
    assert large["sqlite_steps"] <= small["sqlite_steps"] * 2.5

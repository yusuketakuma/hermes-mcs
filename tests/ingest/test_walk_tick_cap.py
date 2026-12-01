"""Synthetic: self_probe and backfill visit at most WALK_TICK_CAP patients per
tick, rotate on their walk cursors, and backfill follows the probe's window."""
import time
from types import SimpleNamespace

import pytest

import collection_stages
import session_recovery
import mcs_contract
import run_check
from ingest_testkit import _ledger, _message

ROTATION = [[1, 2, 3], [4, 5, 6], [7, 1, 2]]


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(collection_stages, "WALK_TICK_CAP", 3)
    store = _ledger(tmp_path)
    for pid in range(1, 8):
        store.ensure_patient(pid)
        store.save_messages([_message(mid=pid * 10, project_id=pid)])
        store.set_coverage(pid, store.high_watermark(pid))
    yield store
    store.close()


def _adapter(visited):
    def latest(pid):
        visited.append(("probe", pid))
        return {"message_id": pid * 10, "is_self_only": False}   # already stored

    def history(pid, since, **kw):
        visited.append(("backfill", pid))
        return mcs_contract.MessageBatch([], pages=1, reached=True)
    return SimpleNamespace(fetch_latest=latest, fetch_history=history)


@pytest.mark.parametrize("stage,kind", [
    (collection_stages.stage_self_probe, "probe"),
    (collection_stages.stage_backfill, "backfill")])
def test_each_tick_visits_the_cap_and_every_patient_within_ceil_n_over_cap(db, stage, kind):
    visited = []
    ticks = []
    for run_id in (1, 2, 3):
        visited.clear()
        result = {"errors": [], "new_messages": 0, "backfilled": 0}
        stage(_adapter(visited), db, result, time.monotonic() + 300, run_id)
        assert result["errors"] == []   # the cap is not a deadline failure
        ticks.append([pid for k, pid in visited if k == kind])
    assert ticks == ROTATION


def test_backfill_walks_the_probe_window_and_keeps_its_own_cursor(db, monkeypatch):
    """Backfill stores own/other-read posts silently, so it must never reach
    a patient before this tick's probe: with self_posts on it walks the
    probe's window instead of its own cursor."""
    visited = []
    monkeypatch.setattr(collection_stages, "stage_unread", lambda *a, **k: None)
    monkeypatch.setattr(session_recovery, "outage_since", lambda: None)
    args = SimpleNamespace(mark_read=False, jobs_only=False, no_backfill=False)
    ticks = []
    for run_id in (1, 2, 3):
        visited.clear()
        result = {"errors": [], "new_messages": 0, "backfilled": 0, "run_id": run_id}
        run_check._stage_fetch(_adapter(visited), db, args, {"self_posts": True}, result,
                               time.monotonic() + 300, run_id, False, 86400)
        ticks.append(visited[:])
    assert ticks == [[("probe", p) for p in t] + [("backfill", p) for p in t] for t in ROTATION]
    assert collection_stages.walk_order(db, "backfill")[0]["project_id"] == 1


def _fetch_with_self_posts(db, monkeypatch, visited, clock, deadline):
    """Run three ticks of _stage_fetch with self_posts on and a fake clock."""
    monkeypatch.setattr(collection_stages, "stage_unread", lambda *a, **k: None)
    monkeypatch.setattr(session_recovery, "outage_since", lambda: None)
    fake_time = SimpleNamespace(monotonic=clock, time=time.time)
    monkeypatch.setattr(collection_stages, "time", fake_time)
    monkeypatch.setattr(session_recovery, "time", fake_time)  # with_relogin's stage seconds
    args = SimpleNamespace(mark_read=False, jobs_only=False, no_backfill=False)
    ticks = []
    for run_id in (1, 2, 3):
        visited.clear()
        result = {"errors": [], "new_messages": 0, "backfilled": 0, "run_id": run_id}
        run_check._stage_fetch(_adapter(visited), db, args, {"self_posts": True}, result,
                               deadline, run_id, False, 86400)
        ticks.append((visited[:], result["errors"]))
    return ticks


def test_backfill_deadline_in_the_probe_window_resumes_at_the_patient_not_reached(db, monkeypatch):
    """A backfill deadline inside the probe's window must not drop the rest
    of it: the next tick probes and backfills from the patient not reached,
    instead of moving on to the next window and starving those patients."""
    visited = []
    # every visit costs 100s: the probe (margin 60) finishes its window of 3,
    # backfill (margin 30) reaches one patient and stops at the next
    ticks = _fetch_with_self_posts(db, monkeypatch, visited, lambda: len(visited) * 100, 350)
    starts = [(1, [1, 2, 3]), (2, [2, 3, 4]), (3, [3, 4, 5])]
    for (seen, errors), (stopped_at, probed) in zip(ticks, starts):
        assert seen == [("probe", p) for p in probed] + [("backfill", stopped_at)]
        assert errors == ["deadline_exceeded"]


def test_backfill_never_walks_a_patient_the_probe_deadline_did_not_reach(db, monkeypatch):
    """Backfill stores own/other-read posts silently, so a probe deadline
    cuts the window it hands to backfill at the first patient not probed."""
    visited = []
    # only probes cost time: the probe stops at its third patient, backfill has room
    clock = lambda: 100 * sum(k == "probe" for k, _ in visited)  # noqa: E731
    ticks = _fetch_with_self_posts(db, monkeypatch, visited, clock, 250)
    for seen, errors in ticks:
        probed = [p for k, p in seen if k == "probe"]
        assert [p for k, p in seen if k == "backfill"] == probed and len(probed) == 2
        assert errors == ["self_probe: deadline_exceeded"]
    assert [[p for k, p in s if k == "probe"] for s, _ in ticks] == [[1, 2], [3, 4], [5, 6]]

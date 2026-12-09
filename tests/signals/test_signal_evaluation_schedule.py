"""Scheduled signal evaluation re-runs detectors on input changes and on the clock."""
import time
from datetime import datetime, timedelta, timezone

import mcs_signals
import signal_policy
from ops_testkit import DAY, _extract_v1, _msg
from signal_detector_testkit import _extract_doc, _req_item, _states, led as led  # noqa: F401


JST = timezone(timedelta(hours=9))
ALL = {name for name, _ in mcs_signals.DETECTORS}


def _jst(y, m, d, hh=0, minute=0):
    return datetime(y, m, d, hh, minute, tzinfo=JST).timestamp()


def _scheduled(led, now, cfg=None, **kwargs):
    return mcs_signals.evaluate(led, cfg or {}, now=now, scheduled=True, **kwargs)


def test_unchanged_inputs_skip_every_detector_until_30_minutes_pass(led):
    first = _scheduled(led, _jst(2026, 9, 21, 12))
    assert set(first["detectors_ran"]) == ALL

    early = _scheduled(led, _jst(2026, 9, 21, 12, 29))
    assert early["detectors_ran"] == []
    assert early["skipped"] == "unchanged"
    assert set(early["detectors_skipped"]) == ALL

    due = _scheduled(led, _jst(2026, 9, 21, 12, 30))
    assert set(due["detectors_ran"]) == ALL
    assert due["input_changed"] is False


def test_jst_date_change_runs_every_detector(led):
    _scheduled(led, _jst(2026, 9, 21, 23, 50))
    crossed = _scheduled(led, _jst(2026, 9, 22, 0, 10))
    assert set(crossed["detectors_ran"]) == ALL


def test_new_arrival_runs_every_detector(led):
    _scheduled(led, _jst(2026, 9, 21, 12))
    _msg(led.db, 901, ts=_jst(2026, 9, 21, 12, 5), chash="new-input")
    changed = _scheduled(led, _jst(2026, 9, 21, 12, 6))
    assert changed["input_changed"] is True
    assert set(changed["detectors_ran"]) == ALL


def test_skipped_ticks_do_not_advance_the_complete_evaluation_time(led):
    start = _jst(2026, 9, 21, 12)
    _scheduled(led, start)
    _scheduled(led, _jst(2026, 9, 21, 12, 20))
    assert mcs_signals.complete_eval_at(led.db) == start


def test_signal_whose_window_ends_by_the_clock_resolves_without_new_input(led):
    """A post leaving fyi_max_age_d resolves at the next due tick even when
    nothing new arrives: rx_request_visibility bounds its window by now."""
    start = _jst(2026, 9, 21, 23)
    th = signal_policy.resolved_thresholds(led.db)
    _msg(led.db, 1, ts=start - th["fyi_max_age_d"] * DAY + 60)
    _extract_doc(led.db, 1, "h1", requests=[_req_item("医師", "フロセミド処方")])
    key = "rx_request_visibility:1:1"

    _scheduled(led, start)
    assert _states(led.db)[key] == "open"

    # five minutes later the post is outside the window, but nothing is due yet
    _scheduled(led, start + 5 * 60)
    assert _states(led.db)[key] == "open"

    due = _scheduled(led, start + 30 * 60)
    assert due["input_changed"] is False
    assert "rx_request_visibility" in due["detectors_ran"]
    assert _states(led.db)[key] == "resolved"


def test_failed_tick_keeps_the_previous_fingerprint(led, monkeypatch):
    _scheduled(led, _jst(2026, 9, 21, 12))
    _msg(led.db, 901, ts=_jst(2026, 9, 21, 12, 1), chash="new-input")

    def broken(*args):
        raise RuntimeError("synthetic detector failure")

    detectors = tuple((name, broken if name == "rx_request_visibility" else det)
                      for name, det in mcs_signals.DETECTORS)
    with monkeypatch.context() as patch:
        patch.setattr(mcs_signals, "DETECTORS", detectors)
        failed = _scheduled(led, _jst(2026, 9, 21, 12, 5))
    assert "rx_request_visibility:RuntimeError" in failed["errors"]

    retried = _scheduled(led, _jst(2026, 9, 21, 12, 10))
    assert retried["input_changed"] is True
    assert set(retried["detectors_ran"]) == ALL


def test_deferred_tick_keeps_the_previous_fingerprint(led):
    _scheduled(led, _jst(2026, 9, 21, 12))
    _msg(led.db, 901, ts=_jst(2026, 9, 21, 12, 1), chash="new-input")
    deferred = _scheduled(led, _jst(2026, 9, 21, 12, 5), deadline=time.monotonic() - 1)
    assert set(deferred["detectors_deferred"]) == ALL

    retried = _scheduled(led, _jst(2026, 9, 21, 12, 10))
    assert retried["input_changed"] is True
    assert set(retried["detectors_ran"]) == ALL


def _broken_detector(name):
    def broken(*args):
        raise RuntimeError("synthetic detector failure")

    return tuple((stype, broken if stype == name else det)
                 for stype, det in mcs_signals.DETECTORS)


def test_partial_run_under_other_settings_drops_the_stored_fingerprint(led, monkeypatch):
    """Detectors that ran under settings B no longer reflect settings A: going back to A
    within 30 minutes must evaluate every detector, not skip them as unchanged."""
    settings = {"signals": {"self_organizations": ["合成薬局"]}}
    _scheduled(led, _jst(2026, 9, 21, 12))
    with monkeypatch.context() as patch:
        patch.setattr(mcs_signals, "DETECTORS", _broken_detector("rx_request_visibility"))
        partial = _scheduled(led, _jst(2026, 9, 21, 12, 5), settings)
    assert partial["input_changed"] is True and partial["errors"]

    back = _scheduled(led, _jst(2026, 9, 21, 12, 10))
    assert back["input_changed"] is True
    assert set(back["detectors_ran"]) == ALL


def test_partial_run_under_the_same_inputs_keeps_skipping_detectors_not_due(led, monkeypatch):
    """A failed detector under unchanged inputs leaves the others current: the next tick
    runs only the detector that is still due."""
    _scheduled(led, _jst(2026, 9, 21, 12))
    with monkeypatch.context() as patch:
        patch.setattr(mcs_signals, "DETECTORS", _broken_detector("rx_request_visibility"))
        partial = _scheduled(led, _jst(2026, 9, 21, 12, 30))
    assert partial["input_changed"] is False and partial["errors"]

    later = _scheduled(led, _jst(2026, 9, 21, 12, 35))
    assert later["input_changed"] is False
    assert later["detectors_ran"] == ["rx_request_visibility"]


def test_settings_archive_and_threshold_changes_re_evaluate(led, monkeypatch):
    _msg(led.db, 1, ts=_jst(2026, 9, 20))
    _scheduled(led, _jst(2026, 9, 21, 12))

    settings = {"signals": {"self_organizations": ["合成薬局"]}}
    changed = _scheduled(led, _jst(2026, 9, 21, 12, 1), settings)
    assert changed["input_changed"] is True
    assert set(changed["detectors_ran"]) == ALL
    assert _scheduled(led, _jst(2026, 9, 21, 12, 2), settings)["detectors_ran"] == []

    led.db.execute("UPDATE patients SET is_archived=1 WHERE project_id=1")
    archived = _scheduled(led, _jst(2026, 9, 21, 12, 3), settings)
    assert archived["input_changed"] is True
    assert set(archived["detectors_ran"]) == ALL

    # a release that changes a default threshold re-evaluates at once
    default, low, high = signal_policy.THRESHOLDS["fyi_max_age_d"]
    monkeypatch.setitem(signal_policy.THRESHOLDS, "fyi_max_age_d", (default - 1, low, high))
    threshold = _scheduled(led, _jst(2026, 9, 21, 12, 4), settings)
    assert threshold["input_changed"] is True
    assert set(threshold["detectors_ran"]) == ALL


def test_expiry_appears_at_jst_date_change_without_waiting_30_minutes(led):
    start = _jst(2026, 9, 21, 23, 50)
    _msg(led.db, 902, ts=start, chash="period-input")
    _extract_v1(led.db, 902, "period-input", [
        {"start": "2026-09-01", "end": "2026-09-25", "raw": "9/1-9/25"}])
    first = _scheduled(led, start)
    assert first["open"] == 0

    crossed = _scheduled(led, _jst(2026, 9, 22, 0, 10))
    expiry = [row for row in mcs_signals.current_open(led.db)["items"]
              if row["type"] == "rx_period_expiry"]
    assert "rx_period_expiry" in crossed["detectors_ran"]
    assert len(expiry) == 1
    assert expiry[0]["context"]["days_left"] == 3

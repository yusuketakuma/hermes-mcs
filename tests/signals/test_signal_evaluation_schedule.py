"""Scheduled signal evaluation skips only work whose inputs cannot have changed."""
from datetime import datetime, timedelta, timezone

import mcs_signals
from ops_testkit import _extract_v1, _msg
from signal_detector_testkit import led as led  # noqa: F401


JST = timezone(timedelta(hours=9))


def _jst(y, m, d, hh=0, minute=0):
    return datetime(y, m, d, hh, minute, tzinfo=JST).timestamp()


def test_unchanged_inputs_skip_input_detectors_and_time_detectors_run_after_30_minutes(led):
    first = mcs_signals.evaluate(led, {}, now=_jst(2026, 9, 21, 12), scheduled=True)
    assert len(first["detectors_ran"]) == len(mcs_signals.DETECTORS)

    early = mcs_signals.evaluate(led, {}, now=_jst(2026, 9, 21, 12, 29), scheduled=True)
    assert early["detectors_ran"] == []
    assert early["skipped"] == "unchanged"
    assert "rx_request_visibility" in early["detectors_covered"]

    due = mcs_signals.evaluate(led, {}, now=_jst(2026, 9, 21, 12, 30), scheduled=True)
    assert set(due["detectors_ran"]) == mcs_signals.TIME_DEPENDENT_DETECTORS
    assert "rx_request_visibility" not in due["detectors_ran"]
    assert "rx_request_visibility" in due["detectors_covered"]


def test_jst_date_change_forces_time_detectors(led):
    mcs_signals.evaluate(led, {}, now=_jst(2026, 9, 21, 23, 50), scheduled=True)
    crossed = mcs_signals.evaluate(led, {}, now=_jst(2026, 9, 22, 0, 10), scheduled=True)
    assert set(crossed["detectors_ran"]) == mcs_signals.TIME_DEPENDENT_DETECTORS


def test_new_arrival_runs_time_and_input_detectors(led):
    mcs_signals.evaluate(led, {}, now=_jst(2026, 9, 21, 12), scheduled=True)
    _msg(led.db, 901, ts=_jst(2026, 9, 21, 12, 5), chash="new-input")
    changed = mcs_signals.evaluate(led, {}, now=_jst(2026, 9, 21, 12, 6), scheduled=True)
    assert changed["input_changed"] is True
    assert set(changed["detectors_ran"]) == {name for name, _ in mcs_signals.DETECTORS}


def test_expiry_appears_at_jst_date_change_without_waiting_30_minutes(led):
    start = _jst(2026, 9, 21, 23, 50)
    _msg(led.db, 902, ts=start, chash="period-input")
    _extract_v1(led.db, 902, "period-input", [
        {"start": "2026-09-01", "end": "2026-09-25", "raw": "9/1-9/25"}])
    first = mcs_signals.evaluate(led, {}, now=start, scheduled=True)
    assert first["open"] == 0

    crossed = mcs_signals.evaluate(led, {}, now=_jst(2026, 9, 22, 0, 10), scheduled=True)
    expiry = [row for row in mcs_signals.current_open(led.db)["items"]
              if row["type"] == "rx_period_expiry"]
    assert "rx_period_expiry" in crossed["detectors_ran"]
    assert len(expiry) == 1
    assert expiry[0]["context"]["days_left"] == 3

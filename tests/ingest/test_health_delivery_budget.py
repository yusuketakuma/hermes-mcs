"""Delivery observation budget separation, failure reasons and windowed progress."""
from contextlib import closing
import sqlite3
from types import SimpleNamespace

import pytest

import health_delivery as delivery
import health_watch
import health_alert_text

from test_health_delivery import CFG, NOW, STARTED, _attempt, _render, _observe  # noqa: F401
from test_health_delivery import world as world  # noqa: F811,F401


def test_worker_observed_even_when_delivery_consumes_its_budget(tmp_path, monkeypatch):
    clock = 10.0
    monkeypatch.setattr(delivery, "time", SimpleNamespace(monotonic=lambda: clock))

    def slow_delivery(data, cfg, now, deadline):
        def interrupt():
            nonlocal clock
            clock = deadline
            return 1

        with closing(sqlite3.connect(":memory:")) as db:
            db.set_progress_handler(interrupt, 1)
            db.execute("SELECT 1")

    def gateway(home, cfg, now, *, deadline):
        assert clock < deadline
        return {"healthy": True, "reasons": [], "started_at": STARTED,
                "worker_started_at": STARTED}

    monkeypatch.setattr(delivery, "_delivery", slow_delivery)
    monkeypatch.setattr(delivery.health_recovery, "_gateway_observation", gateway)
    result = delivery._observe(tmp_path, CFG, NOW, clock + delivery.OBSERVATION_S - delivery._CLEANUP_S)
    assert result["delivery"]["reason"] == "observation_timeout"
    assert result["worker"]["state"] == "started"


@pytest.mark.parametrize("invalid_attempt", [False, True], ids=["missing", "future"])
def test_recent_delivery_keeps_unverified_sending_alert(world, monkeypatch, invalid_attempt):
    _render(world.db, "queued")
    _render(world.db, "complete", state="delivered", updated=NOW - 1)
    _render(world.db, "inflight", state="sending")
    if invalid_attempt:
        _attempt(world.db, "inflight", created=NOW + 1)
    snapshot = _observe(world)
    assert snapshot["delivery"]["state"] == "unknown"
    assert snapshot["delivery"]["last_progress_at"] == NOW - 1
    monkeypatch.setattr(health_watch, "_observe_delivery", lambda *args: snapshot)
    obs = {"status": "ok"}
    state = {}
    health_watch._apply_delivery_observation(obs, state, world.home, NOW, CFG, config_blocked=False)
    assert obs["status"] == "degraded"
    assert state["delivery_current_reason"] == health_watch._DELIVERY_UNVERIFIED


def test_update_marker_reports_marker_present(world):
    """A2: update/restore markers surface as their own fixed reason."""
    (world.data / "update_in_progress.marker").write_text("{}")
    result = _observe(world)["delivery"]
    assert result["state"] == "unknown" and result["reason"] == "marker_present"


def test_queue_integrity_failure_reports_queue_unverified(world):
    with sqlite3.connect(world.db) as db:
        db.execute("INSERT INTO notification_renders VALUES('bad',NULL,'slack',2,"
                   "'synthetic-profile','A_SYNTHETIC','T_SYNTHETIC',NULL,'C_SYNTHETIC',"
                   "'queued',?,?)", (NOW + 100, NOW - 1))
    result = _observe(world)["delivery"]
    assert result["reason"] == "queue_unverified"


def test_missing_database_reports_identity_failure(world):
    world.db.unlink()
    result = _observe(world)["delivery"]
    assert result["reason"] == "database_identity"


def test_evaluated_unknown_carries_no_reason(world):
    """An unknown state reached by evaluation is not an observation failure."""
    _render(world.db, "queued")
    with sqlite3.connect(world.db) as db:
        db.execute("UPDATE notification_renders SET state='unknown' WHERE delivery_id='queued'")
    result = _observe(world)["delivery"]
    assert result["state"] == "unknown" and result["reason"] is None


def test_progress_window_drops_deliveries_older_than_stall(world):
    """A3: only deliveries inside the stall window count as recent progress."""
    from health_policy import CARD_STALL_S
    _render(world.db, "queued", created=NOW - 3601, updated=NOW - 3601)
    outside = NOW - CARD_STALL_S - 10
    _render(world.db, "old", state="delivered", created=outside, updated=outside,
            delivered_at=outside)
    assert _observe(world)["delivery"]["last_progress_at"] is None
    inside = NOW - CARD_STALL_S + 10
    _render(world.db, "recent", state="delivered", created=inside, updated=inside,
            delivered_at=inside)
    observed = _observe(world)["delivery"]
    assert observed["state"] == "progressing" and observed["last_progress_at"] == inside


def test_reasoned_observation_roundtrips_through_snapshot(world):
    """A2: the watcher accepts the new reason contract and keeps it exact."""
    (world.data / "restore_pending.json").write_text("{}")
    result = _observe(world)
    assert delivery._valid_result(result, NOW)
    snapshot = health_watch._delivery_snapshot(result, NOW)
    assert snapshot is not None
    assert snapshot["delivery"]["reason"] == "marker_present"


def test_alert_lines_explain_update_window_reading(world):
    """A2: markers are explained, not hidden behind a generic unknown."""
    (world.data / "update_in_progress.marker").write_text("{}")
    result = _observe(world)
    report = {"watched_at": NOW, "delivery_observation": result}
    lines = health_alert_text._delivery_observation_lines(report)
    assert any("更新・復元中のため配送記録を読んでいません" in line for line in lines)


def test_stalled_alert_says_no_recent_progress_instead_of_unknown(world):
    """A queue stuck for an hour after a delivery two hours ago reads as "none in
    the window", not as an unreadable progress record."""
    _render(world.db, "queued", created=NOW - 3600, updated=NOW - 3600)
    _render(world.db, "old", state="delivered", created=NOW - 7200, updated=NOW - 7200,
            delivered_at=NOW - 7200)
    result = _observe(world)
    assert result["delivery"]["issues"] == ["waiting_without_progress"]
    lines = health_alert_text._delivery_observation_lines(
        {"watched_at": NOW, "delivery_observation": result})
    progress = next(line for line in lines if line.startswith("配送の時刻"))
    assert "直近の進捗 直近30分なし" in progress and "不明" not in progress

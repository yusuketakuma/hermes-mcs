"""Heartbeat integration at the shared health-write point of one tick."""
import json
from pathlib import Path

import pytest

import health_alert_text
import health_heartbeat
import health_report
import local_backup
import run_check
import scheduled_jobs
from ingest_testkit import _ledger
from mcs_standalone import runtime


def _prepare_health_write(tmp_path, monkeypatch):
    monkeypatch.setattr(health_report, "HEALTH_FILE", str(tmp_path / "health.json"))
    monkeypatch.setattr(health_report, "prev_health", lambda: {})
    monkeypatch.setattr(health_report, "attachment_free_mb", lambda path=None: 10000)
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(tmp_path / "backups"))
    ledger = _ledger(tmp_path)
    result = {"errors": [], "notify": {}, "incomplete": [], "snapshot_ts": 123}
    return ledger, result


@pytest.mark.parametrize("status", ["ok", "partial"])
def test_health_write_sends_one_configured_heartbeat_after_unread(tmp_path, monkeypatch, status):
    ledger, result = _prepare_health_write(tmp_path, monkeypatch)
    url = "https://monitor.example/synthetic-secret"
    calls = []

    def transport(endpoint, method, body, timeout, **kwargs):
        calls.append((endpoint, method, body, timeout, kwargs))
        return 200, {}, b""

    monkeypatch.setattr(health_heartbeat.bounded_http, "bounded_http_request", transport)
    cfg = {"health": {"heartbeat_url": url}, "attachment_ocr": {"enabled": False}}
    try:
        run_check._write_health(ledger, result, status, cfg=cfg)
        run_check._write_health(ledger, result, status, cfg=cfg)
    finally:
        ledger.close()

    assert len(calls) == 1
    endpoint, method, body, timeout, kwargs = calls[0]
    assert endpoint == url
    assert method == "GET"
    assert body is None
    assert 0 < timeout <= health_heartbeat.HEARTBEAT_TIMEOUT_S
    assert kwargs["api_key"] is None
    assert kwargs["allowed_endpoints"] == (url,)
    assert kwargs["allow_unauthenticated"] is True

    health = json.loads((tmp_path / "health.json").read_text(encoding="utf-8"))
    assert health["heartbeat"]["state"] == "sent"
    assert url not in json.dumps(health)
    assert "synthetic-secret" not in json.dumps(health)


@pytest.mark.parametrize(("status", "update"), [
    ("failed", {}),
    ("session_expired", {}),
    ("ok", {"jobs_only": True}),
    ("ok", {"collection_skipped": "account_mismatch"}),
    ("ok", {"snapshot_ts": None}),
])
def test_health_write_sends_no_heartbeat_without_successful_unread(
        tmp_path, monkeypatch, status, update):
    ledger, result = _prepare_health_write(tmp_path, monkeypatch)
    result.update(update)
    calls = []
    monkeypatch.setattr(health_heartbeat.bounded_http, "bounded_http_request",
                        lambda *args, **kwargs: calls.append((args, kwargs)) or (200, {}, b""))
    cfg = {"health": {"heartbeat_url": "https://monitor.example/ping"},
           "attachment_ocr": {"enabled": False}}
    try:
        run_check._write_health(ledger, result, status, cfg=cfg)
    finally:
        ledger.close()
    assert calls == []
    assert "heartbeat" not in result


def test_heartbeat_failure_is_health_reason_and_does_not_stop_write(tmp_path, monkeypatch):
    ledger, result = _prepare_health_write(tmp_path, monkeypatch)

    def refused(*args, **kwargs):
        raise ConnectionRefusedError("synthetic refused")

    monkeypatch.setattr(health_heartbeat.bounded_http, "bounded_http_request", refused)
    cfg = {"health": {"heartbeat_url": "https://monitor.example/synthetic-secret"},
           "attachment_ocr": {"enabled": False}}
    try:
        run_check._write_health(ledger, result, "ok", cfg=cfg)
    finally:
        ledger.close()

    health = json.loads((tmp_path / "health.json").read_text(encoding="utf-8"))
    assert health["heartbeat"]["state"] == "failed"
    assert health["heartbeat"]["reason"] == "connection_refused"
    assert "heartbeat_failed" in health["state_reasons"]
    assert "heartbeat_failed" in health_alert_text._REASON_JA
    assert health["overall"] == "degraded"
    assert "synthetic-secret" not in json.dumps(health)


def test_health_write_copies_only_fixed_heartbeat_fields(tmp_path, monkeypatch):
    ledger, result = _prepare_health_write(tmp_path, monkeypatch)
    result["heartbeat"] = {"state": "failed", "reason": "connection_refused",
                           "at": 123, "url": "https://monitor.example/synthetic-secret"}
    monkeypatch.setattr(health_heartbeat.bounded_http, "bounded_http_request",
                        lambda *args, **kwargs: pytest.fail("must not send again"))
    cfg = {"health": {"heartbeat_url": "https://monitor.example/synthetic-secret"},
           "attachment_ocr": {"enabled": False}}
    try:
        run_check._write_health(ledger, result, "ok", cfg=cfg)
    finally:
        ledger.close()

    health = json.loads((tmp_path / "health.json").read_text(encoding="utf-8"))
    assert health["heartbeat"] == {"state": "failed", "reason": "connection_refused", "at": 123}
    assert "synthetic-secret" not in json.dumps(health)


def test_invalid_heartbeat_config_is_url_free_failure_evidence(tmp_path, monkeypatch):
    ledger, result = _prepare_health_write(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(health_heartbeat.bounded_http, "bounded_http_request",
                        lambda *args, **kwargs: calls.append((args, kwargs)))
    secret_url = "http://monitor.example/synthetic-secret"
    cfg = {"health": {"heartbeat_url": secret_url},
           "attachment_ocr": {"enabled": False}}
    try:
        run_check._write_health(ledger, result, "ok", cfg=cfg)
    finally:
        ledger.close()

    health = json.loads((tmp_path / "health.json").read_text(encoding="utf-8"))
    assert calls == []
    assert health["heartbeat"]["state"] == "failed"
    assert health["heartbeat"]["reason"] == "invalid_config"
    assert secret_url not in json.dumps(health)


def test_hermes_and_standalone_unread_entries_share_the_same_run_check_script(tmp_path):
    hermes_jobs = [job for job in scheduled_jobs.configured_cron_jobs({})
                   if job[2] == "mcs_check.sh"]
    assert len(hermes_jobs) == 1

    host = runtime.Runtime(tmp_path, {})
    assert host.argv["mcs_check"][-1] == str(tmp_path / "scripts" / "mcs_check.sh")
    assert any(job == "mcs_check" for job, _entries in host.schedules)

    script = (Path(scheduled_jobs.__file__).resolve().parents[2]
              / "deployment" / "scripts" / "mcs_check.sh").read_text(encoding="utf-8")
    assert "__REPO__/mcs/ingest/run_check.py" in script

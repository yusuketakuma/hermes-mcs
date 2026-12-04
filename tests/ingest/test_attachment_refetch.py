"""Pruned OCR originals refetch through the existing adapter, one per local day."""
import hashlib
import json
import time
from types import SimpleNamespace

import attachment_ocr
import attachment_refetch
import mcs_contract
import mcs_util
from common_testkit import make_ledger
from extract_testkit import _message

import pytest


@pytest.fixture(autouse=True)
def _ocr_enabled(tmp_path, monkeypatch):
    # mcs_util.load_config binds CONF_PATH as a default argument at import
    # time, so per-test isolation patches the loader itself rather than
    # writing the session-wide shared config file.
    conf = tmp_path / "config.json"
    conf.write_text(json.dumps({"attachment_ocr": {"enabled": True}}))
    monkeypatch.setattr(mcs_util, "load_config",
                        lambda: json.loads(conf.read_text()))


def _row(led, attachment_id=1, *, sha256=None, state="pruned", error=None):
    led.save_messages([_message(1)])
    sha256 = sha256 or "a" * 64
    led.db.execute("""
      INSERT INTO attachments(attachment_id,message_id,file_id,name,url,local_path,bytes,sha256,
                              state,downloaded_at,created_at,error)
      VALUES(?,?,?,?,?,NULL,?,?,?,?,?,?)
    """, (attachment_id, 1, f"file{attachment_id}", "合成.pdf", "https://www.medical-care.net/file",
          4, sha256, state, time.time() - 15 * 86400, time.time() - 15 * 86400, error))
    led.db.commit()
    return sha256


def _adapter(blob):
    def download(url, dest):
        with open(dest, "wb") as stream:
            stream.write(blob)
        return {"bytes": len(blob), "sha256": hashlib.sha256(blob).hexdigest()}
    return SimpleNamespace(download=download)


def test_refetch_restores_one_pruned_original_without_notification_and_caps_the_day(tmp_path):
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    blob = b"synthetic original"
    sha = hashlib.sha256(blob).hexdigest()
    _row(led, sha256=sha)
    _row(led, attachment_id=2, sha256=sha)
    calls = []
    adapter = SimpleNamespace(download=lambda url, dest: calls.append(dest) or _adapter(blob).download(url, dest))

    outcome = attachment_refetch.run_one(adapter, led, str(attach), time.monotonic() + 60)

    assert outcome == {"refetched": 1, "attachment_id": 1}
    row = led.db.execute("SELECT state,local_path,error FROM attachments WHERE attachment_id=1").fetchone()
    assert row["state"] == "downloaded" and row["error"] is None
    assert open(row["local_path"], "rb").read() == blob
    assert led.db.execute("SELECT COUNT(*) FROM notify_outbox").fetchone()[0] == 0
    assert attachment_refetch.run_one(adapter, led, str(attach), time.monotonic() + 60) == {
        "refetched": 0, "reason": "daily_cap"}
    assert len(calls) == 1

    state = json.loads((tmp_path / attachment_refetch.STATE_NAME).read_text())
    state["last_started"] -= 86400
    (tmp_path / attachment_refetch.STATE_NAME).write_text(json.dumps(state))
    assert attachment_refetch.run_one(adapter, led, str(attach), time.monotonic() + 60) == {
        "refetched": 1, "attachment_id": 2}
    assert len(calls) == 2
    led.close()


def test_hash_mismatch_leaves_original_unavailable_and_terminal(tmp_path):
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    _row(led, sha256="a" * 64)

    outcome = attachment_refetch.run_one(_adapter(b"different"), led, str(attach), time.monotonic() + 60)

    assert outcome["reason"] == "sha256_mismatch"
    row = led.db.execute("SELECT state,local_path,error FROM attachments WHERE attachment_id=1").fetchone()
    assert row["state"] == "pruned" and row["local_path"] is None
    assert row["error"] == attachment_refetch.TERMINAL_PREFIX + "sha256_mismatch"
    assert not (attach / "1").exists()
    assert attachment_refetch.due_candidate(led.db) is None
    led.close()


def test_http_404_is_terminal_but_transient_failure_can_retry_another_day(tmp_path):
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    _row(led)
    gone = SimpleNamespace(download=lambda url, dest: (_ for _ in ()).throw(
        mcs_contract.MCSError("http_error", status=404)))
    assert attachment_refetch.run_one(gone, led, str(attach), time.monotonic() + 60)["reason"] == "http_404"
    assert led.db.execute("SELECT error FROM attachments WHERE attachment_id=1").fetchone()[0] == \
        attachment_refetch.TERMINAL_PREFIX + "http_404"
    assert attachment_refetch.due_candidate(led.db) is None

    led.db.execute("UPDATE attachments SET error=? WHERE attachment_id=1",
                   (attachment_refetch.RETRY_PREFIX + "network_error",))
    led.db.commit()
    assert attachment_refetch.due_candidate(led.db)["attachment_id"] == 1
    led.close()


def test_any_ocr_record_makes_the_pruned_original_ineligible(tmp_path):
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    _row(led)
    led.artifact_add(attachment_ocr.KIND, "{}", project_id=1, message_id=1,
                     meta={"attachment_id": 1})
    assert attachment_refetch.due_candidate(led.db) is None
    assert attachment_refetch.run_one(SimpleNamespace(), led, str(attach), time.monotonic() + 60) == {
        "refetched": 0, "reason": "none"}
    led.close()


def test_ocr_disabled_never_refetches(tmp_path, monkeypatch):
    monkeypatch.setattr(mcs_util, "load_config",
                        lambda: {"attachment_ocr": {"enabled": False}})
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    _row(led)
    outcome = attachment_refetch.run_one(_adapter(b"synthetic"), led, str(attach), time.monotonic() + 60)
    assert outcome == {"refetched": 0, "reason": "ocr_disabled"}
    assert not (attach / "1").exists()


def _unavailable(url, dest):
    raise mcs_contract.MCSError("http_error", status=503)


def test_a_retrying_original_waits_behind_fresh_candidates_and_is_never_retired(tmp_path):
    """One original that fails every day must not take every day's single download,
    and a failure that does not prove the original gone never ends its refetch."""
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    _row(led)
    _row(led, attachment_id=2)
    led.db.execute("UPDATE attachments SET downloaded_at=downloaded_at+60 WHERE attachment_id=2")
    led.db.commit()
    flaky = SimpleNamespace(download=_unavailable)
    first = attachment_refetch.run_one(flaky, led, str(attach), time.monotonic() + 60, now=0)
    assert first == {"refetched": 0, "reason": "http_503", "attachment_id": 1}
    picks = [attachment_refetch.due_candidate(led.db, now=day * 86400)["attachment_id"]
             for day in range(1, 4)]
    assert sorted(picks) == [1, 2, 2]
    led.db.execute("DELETE FROM attachments WHERE attachment_id=2")
    led.db.commit()
    for day in range(1, 30):
        assert attachment_refetch.run_one(flaky, led, str(attach), time.monotonic() + 60,
                                          now=day * 86400)["attachment_id"] == 1
    error = led.db.execute("SELECT error FROM attachments WHERE attachment_id=1").fetchone()[0]
    assert error.startswith(attachment_refetch.RETRY_PREFIX) and error.endswith("http_503")
    assert attachment_refetch.due_candidate(led.db)["attachment_id"] == 1
    led.close()


@pytest.mark.parametrize("failure", [
    mcs_contract.MCSError("network_error"), mcs_contract.MCSError("http_error", status=429),
    mcs_contract.MCSError("http_error", status=500),
    PermissionError("synthetic permission failure"), OSError("synthetic I/O failure")])
def test_failures_that_do_not_prove_the_original_gone_keep_it_due(tmp_path, failure):
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    _row(led)

    def fail(url, dest):
        raise failure
    for day in range(10):
        attachment_refetch.run_one(SimpleNamespace(download=fail, _probe_session_ok=lambda: True),
                                   led, str(attach), time.monotonic() + 60, now=day * 86400)
    error = led.db.execute("SELECT error FROM attachments WHERE attachment_id=1").fetchone()[0]
    assert error.startswith(attachment_refetch.RETRY_PREFIX)
    assert attachment_refetch.due_candidate(led.db)["attachment_id"] == 1
    led.close()


def test_failing_originals_take_turns_for_the_daily_download(tmp_path):
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    _row(led)
    _row(led, attachment_id=2)
    led.db.execute("UPDATE attachments SET downloaded_at=downloaded_at+60 WHERE attachment_id=2")
    led.db.commit()
    flaky = SimpleNamespace(download=_unavailable)
    tried = [attachment_refetch.run_one(flaky, led, str(attach), time.monotonic() + 60,
                                        now=day * 86400)["attachment_id"] for day in range(6)]
    assert tried == [1, 2, 1, 2, 1, 2]
    led.close()


def test_health_counts_failing_refetches_apart_from_untried_and_gone_originals(tmp_path):
    import health_alert_text
    import ocr_health
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    for attachment_id in (1, 2, 3, 4, 5):
        _row(led, attachment_id=attachment_id)
    with led.db:
        led.db.execute("UPDATE attachments SET error=? WHERE attachment_id IN (1,2)",
                       (attachment_refetch.RETRY_PREFIX + "7:network_error",))
        led.db.execute("UPDATE attachments SET error=? WHERE attachment_id=5",
                       (attachment_refetch.RETRY_PREFIX + "1:network_error",))
        led.db.execute("UPDATE attachments SET error=? WHERE attachment_id=3",
                       (attachment_refetch.TERMINAL_PREFIX + "http_404",))
    status = tmp_path / "attachment_ocr_status.json"
    status.write_text(json.dumps({"at": time.time(), "complete": 0, "empty": 0, "failed": 0,
                                  "unsupported": 0, "deferred": 0, "pending_failed": 0,
                                  "queue_status": "known"}))
    status.chmod(0o600)
    report = ocr_health.attachment_ocr_health(
        str(tmp_path), {"attachment_ocr": {"enabled": True, "executable": "/synthetic/ocr"}}, time.time())
    assert report["refetch_failing"] == {"count": 3, "persistent": 2, "failed_in_row": 0,
                                         "warn_retries": attachment_refetch.WARN_RETRIES}
    assert (report["state"], report["reason"]) == ("deferred", "attachment_ocr_original_refetch_failing")
    text = "\n".join(health_alert_text._reason_rows({"attachment_ocr": report}, [report["reason"]]))
    assert "再取得に失敗している原本が3件" in text and "2件" in text
    assert "合成.pdf" not in text + json.dumps(report)
    led.close()


def _ocr_status_file(tmp_path):
    status = tmp_path / "attachment_ocr_status.json"
    status.write_text(json.dumps({"at": time.time(), "complete": 0, "empty": 0, "failed": 0,
                                  "unsupported": 0, "deferred": 0, "pending_failed": 0,
                                  "queue_status": "known"}))
    status.chmod(0o600)


def test_failures_below_the_warning_count_stay_ok_and_only_show_the_count(tmp_path):
    """A transient failure or two must not raise a health alert that repeats for days."""
    import ocr_health
    led = make_ledger(tmp_path)
    _row(led, attachment_id=1, error=attachment_refetch.RETRY_PREFIX + "1:http_503")
    _row(led, attachment_id=2, error=attachment_refetch.RETRY_PREFIX + "network_error")
    _row(led, attachment_id=3,
         error=f"{attachment_refetch.RETRY_PREFIX}{attachment_refetch.WARN_RETRIES - 1}:http_503")
    _ocr_status_file(tmp_path)
    report = ocr_health.attachment_ocr_health(
        str(tmp_path), {"attachment_ocr": {"enabled": True, "executable": "/synthetic/ocr"}}, time.time())
    assert report["state"] == "ok" and "reason" not in report
    assert report["refetch_failing"] == {"count": 3, "persistent": 0, "failed_in_row": 0,
                                         "warn_retries": attachment_refetch.WARN_RETRIES}
    led.close()


def test_a_failing_original_is_retried_within_days_despite_an_untried_backlog(tmp_path):
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    blob = b"synthetic original"
    sha = hashlib.sha256(blob).hexdigest()
    _row(led, attachment_id=1, sha256=sha, error=attachment_refetch.RETRY_PREFIX + "1:http_503")
    for attachment_id in range(2, 12):
        _row(led, attachment_id=attachment_id, sha256=sha)
    restored = [attachment_refetch.run_one(_adapter(blob), led, str(attach), time.monotonic() + 60,
                                           now=day * 86400)["attachment_id"] for day in range(3)]
    assert 1 in restored and len(restored) == 3
    led.close()


def test_legacy_retry_rows_count_as_one_failure_in_order_and_record(tmp_path):
    """``refetch_retry:<kind>`` from v1.3.3 is one failure both when ordering and when counting."""
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    _row(led, attachment_id=1, error=attachment_refetch.RETRY_PREFIX + "1:http_503")
    _row(led, attachment_id=2, error=attachment_refetch.RETRY_PREFIX + "network_error")
    led.db.execute("UPDATE attachments SET downloaded_at=downloaded_at+60 WHERE attachment_id=2")
    led.db.commit()
    assert attachment_refetch.due_candidate(led.db, now=0)["attachment_id"] == 1
    led.db.execute("DELETE FROM attachments WHERE attachment_id=1")
    led.db.commit()
    attachment_refetch.run_one(SimpleNamespace(download=_unavailable), led, str(attach),
                               time.monotonic() + 60, now=0)
    assert led.db.execute("SELECT error FROM attachments WHERE attachment_id=2").fetchone()[0] == \
        attachment_refetch.RETRY_PREFIX + "2:http_503"
    led.close()


@pytest.mark.parametrize("kind", ["download_too_large", "download_empty", "url_not_allowed"])
def test_failures_the_same_url_cannot_fix_retire_the_original(tmp_path, kind):
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    _row(led)

    def fail(url, dest):
        raise mcs_contract.MCSError(kind)
    outcome = attachment_refetch.run_one(SimpleNamespace(download=fail), led, str(attach),
                                         time.monotonic() + 60, now=0)
    assert outcome["reason"] == kind
    assert led.db.execute("SELECT error FROM attachments WHERE attachment_id=1").fetchone()[0] == \
        attachment_refetch.TERMINAL_PREFIX + kind
    assert attachment_refetch.due_candidate(led.db, now=0) is None
    led.close()


def _forbidden(url, dest):
    raise mcs_contract.MCSError("http_error", status=403)


def test_forbidden_with_a_live_session_retires_the_original(tmp_path):
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    _row(led)
    adapter = SimpleNamespace(download=_forbidden, _probe_session_ok=lambda: True)
    assert attachment_refetch.run_one(adapter, led, str(attach), time.monotonic() + 60,
                                      now=0)["reason"] == "http_403"
    assert led.db.execute("SELECT error FROM attachments WHERE attachment_id=1").fetchone()[0] == \
        attachment_refetch.TERMINAL_PREFIX + "http_403"
    led.close()


@pytest.mark.parametrize("status", [401, 403])
def test_refused_with_an_expired_session_is_a_session_expiry_and_keeps_the_original(tmp_path, status):
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    _row(led)

    def refuse(url, dest):
        raise mcs_contract.MCSError("http_error", status=status)
    adapter = SimpleNamespace(download=refuse, _probe_session_ok=lambda: False)
    with pytest.raises(mcs_contract.SessionExpired):
        attachment_refetch.run_one(adapter, led, str(attach), time.monotonic() + 60, now=0)
    assert led.db.execute("SELECT error FROM attachments WHERE attachment_id=1").fetchone()[0] is None
    assert attachment_refetch.due_candidate(led.db, now=0)["attachment_id"] == 1
    led.close()


@pytest.mark.parametrize("failure", [
    *(mcs_contract.MCSError("http_error", status=status)
      for status in (400, 401, 403, 404, 405, 408, 410, 413, 425, 429, 500, 503)),
    mcs_contract.MCSError("network_error"), mcs_contract.MCSError("download_too_large"),
    mcs_contract.MCSError("download_empty"), mcs_contract.MCSError("url_not_allowed"),
    OSError("synthetic I/O failure")])
def test_refetch_retires_exactly_what_the_normal_download_gives_up_on(tmp_path, failure):
    """With a live session, a failure the normal attachment download marks failed for
    the same url at once retires the refetch, and any other failure keeps it due."""
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    _row(led, attachment_id=1)
    _row(led, attachment_id=2, state="pending")

    def fail(url, dest):
        raise failure
    adapter = SimpleNamespace(download=fail, _probe_session_ok=lambda: True)
    outcome = attachment_refetch.run_one(adapter, led, str(attach), time.monotonic() + 60, now=0)
    led.attachment_failed(2, outcome["reason"])
    given_up = led.db.execute("SELECT state FROM attachments WHERE attachment_id=2").fetchone()[0] == "failed"
    error = led.db.execute("SELECT error FROM attachments WHERE attachment_id=1").fetchone()[0]
    assert error.startswith(attachment_refetch.TERMINAL_PREFIX) is given_up
    assert (attachment_refetch.due_candidate(led.db, now=0) is None) is given_up
    led.close()


def _ocr_report(tmp_path):
    import ocr_health
    _ocr_status_file(tmp_path)
    return ocr_health.attachment_ocr_health(
        str(tmp_path), {"attachment_ocr": {"enabled": True, "executable": "/synthetic/ocr"}}, time.time())


def test_daily_refetches_failing_in_a_row_warn_while_no_original_reaches_the_count(tmp_path):
    """A long untried backlog spreads every failure over fresh originals, so no single
    original reaches WARN_RETRIES; refetches that keep failing in a row still warn."""
    import health_alert_text
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    for attachment_id in range(1, 21):
        _row(led, attachment_id=attachment_id)
    flaky = SimpleNamespace(download=_unavailable)
    for day in range(attachment_refetch.WARN_RETRIES - 1):
        attachment_refetch.run_one(flaky, led, str(attach), time.monotonic() + 60, now=day * 86400 + 1)
    report = _ocr_report(tmp_path)
    assert report["state"] == "ok"
    assert report["refetch_failing"]["failed_in_row"] == attachment_refetch.WARN_RETRIES - 1

    attachment_refetch.run_one(flaky, led, str(attach), time.monotonic() + 60,
                               now=attachment_refetch.WARN_RETRIES * 86400 + 1)
    report = _ocr_report(tmp_path)
    assert report["refetch_failing"]["persistent"] == 0
    assert report["refetch_failing"]["failed_in_row"] == attachment_refetch.WARN_RETRIES
    assert (report["state"], report["reason"]) == ("deferred", "attachment_ocr_original_refetch_failing")
    text = "\n".join(health_alert_text._reason_rows({"attachment_ocr": report}, [report["reason"]]))
    assert f"{attachment_refetch.WARN_RETRIES}回続けて失敗" in text
    led.close()


def test_a_retired_original_keeps_the_run_and_a_restore_ends_it(tmp_path):
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    blob = b"synthetic original"
    sha = hashlib.sha256(blob).hexdigest()
    for attachment_id in range(1, 6):
        _row(led, attachment_id=attachment_id, sha256=sha)
    gone = SimpleNamespace(download=lambda url, dest: (_ for _ in ()).throw(
        mcs_contract.MCSError("http_error", status=404)), _probe_session_ok=lambda: True)
    flaky = SimpleNamespace(download=_unavailable)
    for day, adapter in enumerate((flaky, flaky, gone, flaky)):
        attachment_refetch.run_one(adapter, led, str(attach), time.monotonic() + 60, now=day * 86400 + 1)
    assert _ocr_report(tmp_path)["refetch_failing"]["failed_in_row"] == 3
    attachment_refetch.run_one(_adapter(blob), led, str(attach), time.monotonic() + 60, now=4 * 86400 + 1)
    report = _ocr_report(tmp_path)
    assert report["state"] == "ok" and report.get("refetch_failing", {}).get("failed_in_row", 0) == 0
    led.close()


def test_a_run_ends_once_no_original_stays_due(tmp_path):
    """Retiring the last failing original ends the run of failed refetches: one later
    transient failure on another original stays a count, not a warning."""
    led = make_ledger(tmp_path)
    attach = tmp_path / "attachments"
    attach.mkdir()
    _row(led, attachment_id=1)
    gone = SimpleNamespace(download=lambda url, dest: (_ for _ in ()).throw(
        mcs_contract.MCSError("http_error", status=404)), _probe_session_ok=lambda: True)
    flaky = SimpleNamespace(download=_unavailable)
    days = [flaky] * attachment_refetch.WARN_RETRIES + [gone]
    for day, adapter in enumerate(days):
        attachment_refetch.run_one(adapter, led, str(attach), time.monotonic() + 60, now=day * 86400 + 1)
    assert attachment_refetch.failing_counts(led.db) == (0, 0)
    _row(led, attachment_id=2)
    attachment_refetch.run_one(flaky, led, str(attach), time.monotonic() + 60, now=len(days) * 86400 + 1)
    report = _ocr_report(tmp_path)
    assert report["refetch_failing"]["count"] == 1
    assert report["refetch_failing"]["failed_in_row"] == 1
    assert report["state"] == "ok"
    led.close()

"""Cloud validation-failure accounting waits for an overlapping ledger writer."""
import sqlite3
import threading
import time
from types import SimpleNamespace

import semantic_transport as transport
from semantic_testkit import _ledger, _message, _patient


def test_validation_failure_record_waits_for_an_overlapping_writer(tmp_path):
    led = _ledger(tmp_path)
    patient = _patient(led)
    patient.messages = [_message(1)]
    led.save_patient(patient, notify={"source": "unread"})
    started = threading.Event()
    errors = []

    def writer():
        try:
            other = sqlite3.connect(tmp_path / "ledger.db", timeout=1)
            other.execute("BEGIN IMMEDIATE")
            other.execute(
                "INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at)"
                " VALUES('synthetic_write_lock',1,1,'{}','','{}',0)")
            started.set()
            time.sleep(0.3)
            other.commit()
            other.close()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=writer)
    thread.start()
    assert started.wait(1)
    provider = SimpleNamespace(ledger=led, completed_reservations=[{
        "reservation_id": "a" * 32, "project_id": 1, "message_id": 1,
        "model": "synthetic-model", "request_fp": "b" * 64}])
    token = transport._job_model.set(provider)
    try:
        transport.record_cloud_validation_failure("length_stop")
    finally:
        transport._job_model.reset(token)
        thread.join()
    assert started.is_set() and not errors
    rows = led.artifacts("cloud_usage_validation_failure")
    led.close()
    assert len(rows) == 1

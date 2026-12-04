"""Synthetic unit index: built by the saved daily pass, used by owns_unit_request, same answers without it."""
import json
import sqlite3
import time
from contextlib import closing

import cloud_request_guard
import ledger_cloud_usage_guard
import maintenance
from ledger import Ledger

INDEX = ledger_cloud_usage_guard.CLOUD_USAGE_UNIT_INDEX
UNIT = "attachment_ocr:9001:1:cloud"


def _rows(db):
    """Reservations across two projects: a match, another route, no route, other units,
    malformed and non-object meta, and a non-reservation kind carrying the same key."""
    rows = [
        ("cloud_usage_reserve", 1, {"unit_key": UNIT, "route": "reextract"}),
        ("cloud_usage_reserve", 1, {"unit_key": "attachment_ocr:9001:2:cloud", "route": "reextract"}),
        ("cloud_usage_reserve", 1, {"unit_key": "attachment_ocr:9002:1:cloud"}),
        ("cloud_usage_reserve", 1, "{not json"),
        ("cloud_usage_reserve", 1, "[1,2]"),
        ("cloud_usage_reserve", 2, {"unit_key": UNIT, "route": "patient_context"}),
        ("cloud_usage_reserve", 2, {"unit_key": "attachment_ocr:9003:1:cloud", "route": None}),
        ("cloud_usage_result", 3, {"unit_key": UNIT, "route": "reextract"}),
    ] + [("cloud_usage_reserve", 1, {"unit_key": f"unit-{n}", "route": "reextract"}) for n in range(40)]
    with db:
        db.executemany(
            "INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at) VALUES(?,?,NULL,'','m',?,?)",
            [(kind, project, meta if isinstance(meta, str) else json.dumps(meta), 1.0) for kind, project, meta in rows])


_CASES = [(route, project, unit)
          for route in ("reextract", "patient_context")
          for project in (1, 2, 3)
          for unit in (UNIT, "attachment_ocr:9001:2:cloud", "attachment_ocr:9002:1:cloud",
                       "attachment_ocr:9003:1:cloud", "unit-7", "missing")]


def _answers(db):
    return [cloud_request_guard.owns_unit_request(db, route=route, project_id=project, unit_key=unit)
            for route, project, unit in _CASES]


def _plan(db):
    statements = []
    db.set_trace_callback(statements.append)
    try:
        cloud_request_guard.owns_unit_request(db, route="reextract", project_id=1, unit_key=UNIT)
    finally:
        db.set_trace_callback(None)
    (sql,) = statements                    # the real statement, its values inlined by the trace
    return " | ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql))


def test_owns_unit_request_uses_the_index_and_answers_the_same_without_it(tmp_path):
    with closing(Ledger(str(tmp_path / "synthetic.db"))) as ledger:
        _rows(ledger.db)
        without = _answers(ledger.db)
        assert ledger_cloud_usage_guard.cloud_usage_unit_index_state(ledger.db) == "absent"
        assert INDEX not in _plan(ledger.db)
        assert ledger_cloud_usage_guard.install_cloud_usage_unit_index(
            ledger.db, deadline=time.monotonic() + 30) == "created"
        assert ledger_cloud_usage_guard.cloud_usage_unit_index_state(ledger.db) == "present"
        assert f"USING INDEX {INDEX} (project_id=? AND <expr>=?)" in _plan(ledger.db)
        assert _answers(ledger.db) == without
        # the verdicts themselves: route bound or unproven, malformed rows never match
        assert without[_CASES.index(("reextract", 1, UNIT))] is True
        assert without[_CASES.index(("reextract", 1, "attachment_ocr:9002:1:cloud"))] is True
        assert without[_CASES.index(("reextract", 2, UNIT))] is False
        assert without[_CASES.index(("patient_context", 2, UNIT))] is True
        assert without[_CASES.index(("reextract", 3, UNIT))] is False
        assert without[_CASES.index(("reextract", 1, "missing"))] is False
        assert ledger_cloud_usage_guard.install_cloud_usage_unit_index(
            ledger.db, deadline=time.monotonic() + 30) == "present"


def test_a_different_object_with_the_name_is_kept_and_reported(tmp_path):
    with closing(Ledger(str(tmp_path / "synthetic.db"))) as ledger:
        _rows(ledger.db)
        expected = _answers(ledger.db)
        with ledger.db:
            ledger.db.execute(f"CREATE INDEX {INDEX} ON artifacts(project_id) WHERE kind='cloud_usage_reserve'")
        assert ledger_cloud_usage_guard.install_cloud_usage_unit_index(
            ledger.db, deadline=time.monotonic() + 30) == "schema_mismatch"
        assert _answers(ledger.db) == expected


def test_opening_the_ledger_never_builds_the_index(tmp_path):
    path = str(tmp_path / "synthetic.db")
    for _ in range(2):
        with closing(Ledger(path)) as ledger:
            assert ledger_cloud_usage_guard.cloud_usage_unit_index_state(ledger.db) == "absent"


def test_saved_daily_pass_builds_the_index_next_to_the_order_index(tmp_path, monkeypatch):
    path = str(tmp_path / "synthetic.db")
    Ledger(path).close()
    monkeypatch.setattr(maintenance, "DB_MAINT_STATE", str(tmp_path / "maint.json"))
    out = maintenance.db_maintenance(path, deadline=time.monotonic() + 300)
    assert out["cloud_usage_unit_index"] == "created" and out["cloud_usage_order_index"] == "created"
    with closing(sqlite3.connect(path)) as db:
        assert ledger_cloud_usage_guard.cloud_usage_unit_index_state(db) == "present"
    state = json.loads((tmp_path / "maint.json").read_text())
    later = maintenance.db_maintenance(path, deadline=time.monotonic() + 300, now=state["daily_at"] + 86400 + 1)
    assert later["cloud_usage_unit_index"] == "present"


def test_no_build_without_a_deadline_or_a_saved_state(tmp_path, monkeypatch):
    path = str(tmp_path / "synthetic.db")
    Ledger(path).close()
    monkeypatch.setattr(maintenance, "DB_MAINT_STATE", str(tmp_path / "maint.json"))
    assert maintenance.db_maintenance(path)["cloud_usage_unit_index"] == "deadline"

    def failing(*args, **kwargs):
        raise OSError("synthetic state write failure")
    monkeypatch.setattr(maintenance, "DB_MAINT_STATE", str(tmp_path / "other.json"))
    monkeypatch.setattr(maintenance, "atomic_write", failing)
    out = maintenance.db_maintenance(path, deadline=time.monotonic() + 300)
    assert out["cloud_usage_unit_index"] == "state_unpersisted"
    with closing(sqlite3.connect(path)) as db:
        assert ledger_cloud_usage_guard.cloud_usage_unit_index_state(db) == "absent"

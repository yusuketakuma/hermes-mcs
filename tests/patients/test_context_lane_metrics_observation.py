"""Regression checks for bounded patient-context lane metrics on large synthetic scans."""
import json
import time

import pytest

import health_report
import patient_context_refresh_readiness
import patient_context_refresh_state
from extract_testkit import _ledger
from patient_context_status import _object, latest_current_pred


CFG = {'extract': {'patient_context': {'enabled': True, 'publication': True}}}


@pytest.fixture
def led(tmp_path):
    db = _ledger(tmp_path)
    yield db
    db.close()


def _reference_lane_metrics(db):
    """The pre-fix counting query, kept as the oracle for output equivalence."""
    lanes = {lane: dict.fromkeys(("length_stop", "unsupported", "other_failure", "split", "repair"), 0)
             for lane in "ABC"}
    invalid_rows = 0
    valid = _object("a.content")
    state = patient_context_refresh_state
    for row in db.execute(
            "SELECT CASE WHEN a.kind=? THEN 'A' WHEN json_extract(CASE WHEN " + valid + " THEN a.content END,'$.complete') THEN 'C' "
            "ELSE 'B' END AS lane, json_extract(CASE WHEN " + valid + " THEN a.content END,'$.failure') AS failure, "
            "SUM(COALESCE(json_extract(CASE WHEN " + valid + " THEN a.content END,'$.split'),0)>0) AS split, "
            "SUM(COALESCE(json_extract(CASE WHEN " + valid + " THEN a.content END,'$.repairs'),0)>0) AS repair, "
            "COUNT(*) AS n, SUM(NOT (" + valid + ")) AS invalid "
            "FROM artifacts a JOIN patients p ON p.project_id=a.project_id "
            "WHERE a.kind IN (?,?) AND COALESCE(p.is_archived,0)=0 AND "
            + patient_context_refresh_readiness.current_meta_pred(
                "a.meta", target=state.CURRENT_VERSION)
            + " AND (a.kind!=? OR " + latest_current_pred() + ") "
            "GROUP BY 1,2", (state.PROGRESS, state.PROGRESS, state.SCAN, state.SCAN, state.SCAN)):
        invalid_rows += row[5]
        lane, failure = row[0], row[1]
        if failure:
            lanes[lane][patient_context_refresh_readiness._LANE_CODES.get(failure, "other_failure")] += row[4]
        if lane != "A":
            lanes["B"]["split"] += row[2]
            lanes["B"]["repair"] += row[3]
    published = db.execute(
        "SELECT COUNT(*) FROM artifacts a JOIN patients p ON p.project_id=a.project_id "
        "WHERE a.kind IN (?,?) AND COALESCE(p.is_archived,0)=0 AND "
        + patient_context_refresh_readiness.current_meta_pred("a.meta", target=state.CURRENT_VERSION)
        + " AND CASE WHEN json_valid(a.meta) "
        "THEN json_extract(a.meta,'$.published')=1 ELSE 0 END", (state.KIND, state.LEGACY_KIND)).fetchone()[0]
    quality = dict.fromkeys(("none", "pending", "deferred", "held", "failed",
                             "unavailable", "unknown", "budget", "disabled", "other"), 0)
    for row in db.execute(
            "SELECT json_extract(CASE WHEN " + valid + " THEN a.content END,'$.quality_state') AS qs, COUNT(*) "
            "FROM artifacts a JOIN patients p ON p.project_id=a.project_id "
            "WHERE a.kind=? AND COALESCE(p.is_archived,0)=0 AND " + latest_current_pred()
            + " AND " + valid + " GROUP BY 1", (state.SCAN, state.SCAN)):
        raw = row[0]
        quality_state = raw.partition(":")[0] if type(raw) is str and raw else "none"
        quality[quality_state if quality_state in quality else "other"] += row[1]
    return {"lanes": lanes, "quality": quality, "published": published, "invalid_rows": invalid_rows}


def _meta(source_key, **extra):
    return {"inference_engine_version": patient_context_refresh_state.CURRENT_VERSION,
            "source_key": source_key, **extra}


def _scan_content(pid, facts):
    return json.dumps({
        "complete": pid % 3 == 0,
        "failure": "patient_context_length_stop" if pid % 7 == 0 else None,
        "split": int(pid % 5 == 0),
        "repairs": int(pid % 11 == 0),
        "quality_state": "pending: synthetic" if pid % 13 == 0 else None,
        "facts": facts,
    }, ensure_ascii=False, separators=(",", ":"))


def _seed_large_lane_rows(led, count=2000):
    state = patient_context_refresh_state
    facts = [{"category": "living", "text": "合成の観測記録", "evidence": "合成の観測記録",
              "subject": "unspecified", "details": ["合成", "詳細", "値"]} for _ in range(20)]
    now = time.time()
    led.db.executemany("INSERT INTO patients(project_id,last_seen,created_at) VALUES(?,?,?)",
                       [(pid, now, now) for pid in range(1, count + 20)])
    rows = []
    for pid in range(1, count + 1):
        if pid <= 100:
            rows.append((state.SCAN, pid, json.dumps({
                "complete": True, "failure": "patient_context_unsupported_items", "split": 1,
                "repairs": 1, "quality_state": "failed", "facts": facts}, ensure_ascii=False,
                separators=(",", ":")), json.dumps(_meta(pid), separators=(",", ":")), now))
        rows.append((state.SCAN, pid, _scan_content(pid, facts),
                     json.dumps(_meta(pid), separators=(",", ":")), now))
    edge_rows = [
        (count + 1, '{"complete":true,'),
        (count + 2, '1'),
        (count + 3, '[]'),
        (count + 4, ' \t\n{"complete":true,"split":1,"quality_state":"deferred"}'),
        (count + 5, '{"complete":false,"complete":true,"split":0,"split":1,"quality_state":"held"}'),
    ]
    for pid, content in edge_rows:
        rows.append((state.SCAN, pid, content, json.dumps(_meta(pid), separators=(",", ":")), now))
    rows.append((state.PROGRESS, count + 6, json.dumps(
        {"failure": "patient_context_unsupported_items", "split": 1, "repairs": 1},
        separators=(",", ":")), json.dumps(_meta(1), separators=(",", ":")), now))
    rows.append((state.PROGRESS, count + 7, "not json",
                 json.dumps(_meta(2), separators=(",", ":")), now))
    rows.append((state.KIND, 1, "{}", json.dumps(
        {"inference_engine_version": state.CURRENT_VERSION, "published": 1}, separators=(",", ":")), now))
    rows.append((state.LEGACY_KIND, 1, "{}", json.dumps(
        {"inference_engine_version": state.CURRENT_VERSION, "published": 0}, separators=(",", ":")), now))
    led.db.executemany(
        "INSERT INTO artifacts(kind,project_id,content,meta,created_at) VALUES(?,?,?,?,?)", rows)
    led.db.commit()


def test_large_scan_observation_is_bounded_and_matches_prior_counts(led, monkeypatch):
    _seed_large_lane_rows(led)
    scan_rows, scan_bytes = led.db.execute(
        "SELECT COUNT(*),SUM(LENGTH(content)) FROM artifacts WHERE kind=?",
        (patient_context_refresh_state.SCAN,)).fetchone()
    assert scan_rows >= 2000 and scan_bytes > 4 * 1024 * 1024

    monkeypatch.setattr(health_report, "prev_health", lambda: {})
    started = time.monotonic()
    observed = health_report.patient_context_health(led.db, CFG, 1000.0, "synthetic-source")
    elapsed = time.monotonic() - started

    expected = _reference_lane_metrics(led.db)
    assert patient_context_refresh_readiness.lane_metrics(led.db) == expected
    assert observed["status"] == "recorded"
    assert {key: observed[key] for key in ("lanes", "quality", "published", "invalid_rows")} == expected
    assert observed["active_patients"] == 2000 + 19
    assert elapsed < 5.0

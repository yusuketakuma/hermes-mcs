"""候補（確認待ちの提案）の器 — 完全合成。"""
import pytest

import homecare_catalog
import homecare_records
import homecare_store
import homecare_suggestions as suggestions
import homecare_visits as visits

REGISTRY = homecare_catalog.registry(["pharmacy"])
KEY = "test-kind:patient:post-42:span-0-10"


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    actor = homecare_records.create(db, "staff", {"name": "合成 職員", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    yield db, actor, pid
    db.close()


def test_propose_dedupe_and_pending(world):
    db, actor, pid = world
    payload = {"op": "visit.create", "body": {"values": {"patient_id": pid}}}
    evidence = {"post_id": 42, "quote": "退院されました"}
    with homecare_store.transaction(db):
        made = suggestions.propose_tx(db, "absence", pid, payload, evidence, KEY, mechanism="test", actor=actor)
    assert made["reused"] is False
    with homecare_store.transaction(db):
        again = suggestions.propose_tx(db, "absence", pid, payload, evidence, KEY, mechanism="test", actor=actor)
    assert again["reused"] is True and again["record"]["suggestion_id"] == made["record"]["suggestion_id"]
    rows = suggestions.pending(db, patient_id=pid)
    assert len(rows) == 1 and rows[0]["payload"]["op"] == "visit.create"
    assert rows[0]["evidence"]["post_id"] == 42


def test_content_is_fixed_by_trigger(world):
    db, actor, pid = world
    with homecare_store.transaction(db):
        made = suggestions.propose_tx(db, "absence", pid, {"op": "x", "body": {}}, {"q": 1}, KEY, actor=actor)
    sid = made["record"]["suggestion_id"]
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE suggestions SET payload_json='{}' WHERE suggestion_id=?", (sid,))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("DELETE FROM suggestions WHERE suggestion_id=?", (sid,))


def test_reject_reasons_and_no_revival(world):
    db, actor, pid = world
    with homecare_store.transaction(db):
        made = suggestions.propose_tx(db, "absence", pid, {"op": "x", "body": {}}, {"q": 1}, KEY, actor=actor)
    sid = made["record"]["suggestion_id"]
    with pytest.raises(Exception):
        suggestions.decide_tx(db, sid, "rejected", expected_version=1, actor=actor, reason="bad")
    decided = suggestions.decide_tx(db, sid, "rejected", expected_version=1, actor=actor,
                                    reason="incorrect", note="合成の確認")
    assert decided["status"] == "rejected"
    # 不採用のあと同じ鍵では再び作らない
    with homecare_store.transaction(db):
        again = suggestions.propose_tx(db, "absence", pid, {"op": "x", "body": {}}, {"q": 1}, KEY, actor=actor)
    assert again["reused"] is True and again["record"]["status"] == "rejected"
    assert suggestions.pending(db, patient_id=pid) == []
    # 決めた候補は二度と決められない
    with pytest.raises(Exception):
        suggestions.decide_tx(db, sid, "adopted", expected_version=2, actor=actor)


def test_accept_runs_target_op_in_same_entry(world):
    """採用は homecare_api.write と同じ入口を通し、束ねられた書込みと候補の決定が同じ取引に入る。"""
    import homecare_api
    db, actor, pid = world
    payload = {"op": "visit.create",
               "body": {"values": {"patient_id": pid, "kind": "pharmacy.home_visit",
                                   "visit_date": "2026-01-12", "start_time": "10:00"}}}
    with homecare_store.transaction(db):
        made = suggestions.propose_tx(db, "house_call_visit", pid, payload, {"post_id": 42}, KEY, actor=actor)
    sid = made["record"]["suggestion_id"]
    result = homecare_api.write(db, "suggestion.accept",
                                {"id": sid, "expected_version": 1, "actor": actor,
                                 "overrides": {"values": {"patient_id": pid, "kind": "pharmacy.home_visit",
                                                          "visit_date": "2026-01-12", "start_time": "11:00",
                                                          "staff_id": actor}}},
                                registry=REGISTRY, allowed=set(), mcs_patients=[])
    assert result["record"]["status"] == "adopted"
    import json
    reference = json.loads(result["record"]["adopted_record_json"])
    assert reference["op"] == "visit.create" and reference["ids"]
    written = db.execute("SELECT * FROM visits WHERE patient_id=?", (pid,)).fetchall()
    assert len(written) == 1 and written[0]["start_time"] == "11:00"  # 人が直した値で入る
    # 同じ候補は二度採用できない
    with pytest.raises(Exception):
        homecare_api.write(db, "suggestion.accept",
                           {"id": sid, "expected_version": 2, "actor": actor},
                           registry=REGISTRY, allowed=set(), mcs_patients=[])


def test_accept_failure_writes_nothing(world):
    """採用の書込みが検査で止まったとき、候補は確認待ちのままで台帳にも何も残らない（同じ取引）。"""
    import homecare_api
    db, actor, pid = world
    payload = {"op": "visit.create",
               "body": {"values": {"patient_id": pid, "kind": "pharmacy.home_visit",
                                   "visit_date": "2026-01-12", "start_time": "10:00"}}}
    with homecare_store.transaction(db):
        made = suggestions.propose_tx(db, "house_call_visit", pid, payload, {"post_id": 42}, KEY + ":x", actor=actor)
    sid = made["record"]["suggestion_id"]
    with pytest.raises(Exception):
        homecare_api.write(db, "suggestion.accept",
                           {"id": sid, "expected_version": 1, "actor": actor,
                            "overrides": {"values": {"patient_id": pid, "kind": "pharmacy.home_visit",
                                                     "visit_date": "not-a-date"}}},
                           registry=REGISTRY, allowed=set(), mcs_patients=[])
    assert db.execute("SELECT COUNT(*) AS c FROM visits WHERE patient_id=?", (pid,)).fetchone()["c"] == 0
    row = db.execute("SELECT status FROM suggestions WHERE suggestion_id=?", (sid,)).fetchone()
    assert row["status"] == "pending"

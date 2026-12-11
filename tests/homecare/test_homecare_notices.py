"""Ledger notices: computed on read, acknowledgement suppresses the exact key until its date or a state change."""
import time

import pytest

import homecare_catalog
import homecare_notices as notices
import homecare_records as records
import homecare_store
import homecare_visits as visits

REGISTRY = homecare_catalog.registry(["pharmacy"])
TODAY = time.strftime("%Y-%m-%d", time.localtime())


@pytest.fixture
def db(tmp_path):
    connection = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield connection
    connection.close()


def _setup(db):
    actor = records.create(db, "staff", {"name": "合成 職員", "qualifications": ["pharmacy.pharmacist"]},
                           actor=None, registry=REGISTRY)["staff_id"]
    patient = records.create(db, "patient", {"name": "合成 花子", "phone": "000"}, actor=actor, registry=REGISTRY)["patient_id"]
    return actor, patient


def test_patient_without_a_next_visit_is_listed_and_disappears_when_planned(db):
    actor, patient = _setup(db)
    listed = notices.listing(db, REGISTRY, TODAY)
    keys = [row["notice_id"] for row in listed["items"]]
    assert any(row.endswith(f"patient:{patient}") and "no_next_visit" in row for row in keys)
    assert listed["counts"]["high"] == 1 and listed["counts"]["normal"] == 0
    visits.create(db, REGISTRY, {"patient_id": patient, "kind": "pharmacy.home_visit", "visit_date": "2099-01-01",
                                 "start_time": "10:00"}, actor=actor)
    assert notices.listing(db, REGISTRY, TODAY)["items"] == []


def test_overdue_planned_visit_is_listed_per_visit(db):
    actor, patient = _setup(db)
    visit = visits.create(db, REGISTRY, {"patient_id": patient, "kind": "pharmacy.home_visit",
                                         "visit_date": "2020-01-01", "start_time": "10:00"}, actor=actor)
    listed = notices.listing(db, REGISTRY, TODAY)
    overdue = [row for row in listed["items"] if row["rule"] == "core.overdue_visit"]
    assert len(overdue) == 1 and overdue[0]["visit_id"] == visit["visit_id"]
    assert overdue[0]["priority"] == "normal" and overdue[0]["due"] == "2020-01-01"
    # done or cancelled visits no longer count
    visits.update(db, REGISTRY, visit["visit_id"], {"status": "done", "staff_id": actor},
                  expected_version=1, actor=actor)
    assert [row for row in notices.listing(db, REGISTRY, TODAY)["items"] if row["rule"] == "core.overdue_visit"] == []


def test_ack_hides_the_exact_key_and_the_date_brings_it_back(db):
    actor, patient = _setup(db)
    key = f"core:core.no_next_visit:patient:{patient}"
    notices.ack(db, {"notice_id": key, "until": "2099-12-31", "_registry": REGISTRY, "today": TODAY}, actor=actor)
    listed = notices.listing(db, REGISTRY, TODAY, include_acked=True)
    assert listed["items"] == [] and len(listed["acked_items"]) == 1 and listed["counts"]["acked"] == 1
    # a past end date lets the notice out again
    notices.ack(db, {"notice_id": key, "until": "2020-01-01", "_registry": REGISTRY, "today": TODAY}, actor=actor)
    assert any(row["notice_id"] == key for row in notices.listing(db, REGISTRY, TODAY)["items"])


def test_unack_brings_the_notice_back_and_nothing_is_deleted(db):
    actor, patient = _setup(db)
    key = f"core:core.no_next_visit:patient:{patient}"
    written = notices.ack(db, {"notice_id": key, "until": "2099-12-31", "_registry": REGISTRY, "today": TODAY}, actor=actor)
    notices.unack(db, written["ack_id"], actor=actor)
    assert any(row["notice_id"] == key for row in notices.listing(db, REGISTRY, TODAY)["items"])
    row = db.execute("SELECT unacked_at FROM notice_acks WHERE ack_id=?", (written["ack_id"],)).fetchone()
    assert row["unacked_at"] is not None
    kinds = [r["kind"] for r in db.execute("SELECT kind FROM audit_events ORDER BY at").fetchall()]
    assert "notice.ack" in kinds and "notice.unack" in kinds


def test_ack_requires_until_or_a_reason_and_a_live_notice(db):
    actor, patient = _setup(db)
    key = f"core:core.no_next_visit:patient:{patient}"
    with pytest.raises(records.InvalidFields):
        notices.ack(db, {"notice_id": key, "_registry": REGISTRY, "today": TODAY}, actor=actor)
    # reason alone is enough: the key carries the state it answers
    notices.ack(db, {"notice_id": key, "note": "家族と調整中", "_registry": REGISTRY, "today": TODAY}, actor=actor)
    with pytest.raises(ValueError, match="not_found"):
        notices.ack(db, {"notice_id": "core:core.overdue_visit:visit:99999", "until": "2099-01-01",
                         "_registry": REGISTRY, "today": TODAY}, actor=actor)
    with pytest.raises(ValueError, match="not_found"):
        notices.unack(db, 99999, actor=actor)


def test_query_count_does_not_grow_with_patients(db):
    actor = records.create(db, "staff", {"name": "合成 職員"}, actor=None, registry=REGISTRY)["staff_id"]
    for n in range(50):
        records.create(db, "patient", {"name": f"合成 {n}号", "phone": "000"}, actor=actor, registry=REGISTRY)
    small = _count_queries(db)
    for n in range(50, 300):
        records.create(db, "patient", {"name": f"合成 {n}号", "phone": "000"}, actor=actor, registry=REGISTRY)
    large = _count_queries(db)
    assert small == large


def _count_queries(db):
    statements = []
    db.set_trace_callback(statements.append)
    try:
        notices.listing(db, REGISTRY, TODAY)
    finally:
        db.set_trace_callback(None)
    return len(statements)


def test_api_routes_round_trip(db):
    import homecare_api
    actor, patient = _setup(db)
    key = f"core:core.no_next_visit:patient:{patient}"
    read = homecare_api.read(db, "notices", {}, registry=REGISTRY, mcs_patients=[])
    assert any(row["notice_id"] == key for row in read["items"])
    written = homecare_api.write(db, "notice.ack",
                                 {"actor": actor, "values": {"notice_id": key, "until": "2099-12-31"}}, registry=REGISTRY, allowed=set(), mcs_patients=[])
    assert written["record"]["notice_key"] == key
    read = homecare_api.read(db, "notices", {"acked": "1"}, registry=REGISTRY, mcs_patients=[])
    assert read["items"] == [] and read["counts"]["acked"] == 1
    homecare_api.write(db, "notice.unack", {"actor": actor, "id": written["record"]["ack_id"]}, registry=REGISTRY, allowed=set(), mcs_patients=[])
    assert any(row["notice_id"] == key for row in homecare_api.read(db, "notices", {}, registry=REGISTRY,
                                                                    mcs_patients=[])["items"])


def test_a_module_rule_appears_without_touching_the_core(db):
    actor, patient = _setup(db)
    try:
        notices.register_rule("pharmacy.demo", "デモの規則", "normal", lambda db, registry, today, actives: [
            {"patient_id": patient, "key": f"demo:{patient}", "visit_id": None, "due": "", "detail": "デモ"}])
        listed = notices.listing(db, REGISTRY, TODAY)
        assert any(row["rule"] == "pharmacy.demo" for row in listed["items"])
        assert listed["rules"]["pharmacy.demo"]["label"] == "デモの規則"
    finally:
        notices._EXTRA_RULES.pop("pharmacy.demo", None)


def test_counts_are_rule_aggregates_without_patients_and_follow_the_staff_scope(db):
    actor, patient = _setup(db)
    other = records.create(db, "patient", {"name": "合成 次郎", "phone": "000"}, actor=actor, registry=REGISTRY)["patient_id"]
    out = notices.counts(db, REGISTRY, TODAY)
    assert out == [{"rule": "core.no_next_visit", "label": "次の訪問が決まっていない", "priority": "high", "count": 2}]
    assert all("patient" not in row and "patient_id" not in row for row in out)
    # the staff scope counts only the patients of the member's open care-team rows
    import homecare_team
    homecare_team.assign(db, REGISTRY, patient, actor, "pharmacy.primary_pharmacist", expected_assignments=[], actor=actor)
    mine = notices.counts(db, REGISTRY, TODAY, staff_id=actor)
    assert mine[0]["count"] == 1
    # an acked notice leaves the count
    key = f"core:core.no_next_visit:patient:{patient}"
    notices.ack(db, {"notice_id": key, "until": "2099-12-31", "_registry": REGISTRY, "today": TODAY}, actor=actor)
    assert notices.counts(db, REGISTRY, TODAY, staff_id=actor) == []

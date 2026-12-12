"""患者に結ぶ会議（退院前カンファレンス） — 完全合成。"""
import pytest

import homecare_absences as absences
import homecare_catalog
import homecare_meetings as meetings
import homecare_records
import homecare_schedule as schedule
import homecare_store

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    actor = homecare_records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    yield db, actor, pid
    db.close()


def test_create_and_kinds_validated(world):
    db, actor, pid = world
    with homecare_store.transaction(db):
        row = meetings.create_tx(db, REGISTRY, pid, {"kind": "core.discharge_conference", "meeting_date": "2026-01-10",
                                                     "start_time": "14:00", "end_time": "15:00", "place": "合成病院",
                                                     "discharge_planned_on": "2026-01-15",
                                                     "first_visit_pref_date": "2026-01-16",
                                                     "staff_ids": [actor]}, actor=actor)
    assert row["staff_ids"] == [actor]
    with pytest.raises(Exception):
        with homecare_store.transaction(db):
            meetings.create_tx(db, REGISTRY, pid, {"kind": "bogus.kind", "meeting_date": "2026-01-10"}, actor=actor)
    rows = meetings.of_patient(db, pid)
    assert len(rows) == 1 and rows[0]["kind"] == "core.discharge_conference"


def test_meeting_blocks_free_slots(world):
    db, actor, pid = world
    with homecare_store.transaction(db):
        meetings.create_tx(db, REGISTRY, pid, {"kind": "core.discharge_conference", "meeting_date": "2026-01-12",
                                               "start_time": "10:00", "end_time": "11:00", "staff_ids": [actor]}, actor=actor)
    slots = schedule.free_slots(db, REGISTRY, "2026-01-12", 90)["staff"]
    mine = slots.get(actor, [])
    for window in mine:
        overlapping = window["start"] < "11:00" and window["end"] > "10:00"
        assert not overlapping, "会議の時間は空きに出ない"
    # 会議は訪問に数えない
    assert db.execute("SELECT COUNT(*) AS c FROM visits").fetchone()["c"] == 0


def test_transfer_discharge_closes_absence(world):
    db, actor, pid = world
    absences.create(db, {"patient_id": pid, "kind": "hospital", "started_on": "2026-01-05"}, actor=actor)
    with homecare_store.transaction(db):
        meeting = meetings.create_tx(db, REGISTRY, pid, {"kind": "core.discharge_conference", "meeting_date": "2026-01-10",
                                                         "discharge_planned_on": "2026-01-15"}, actor=actor)
        result = meetings.transfer_discharge_tx(db, meeting["meeting_id"], expected_version=1, actor=actor)
    assert result["absence"]["ended_on"] == "2026-01-15"
    # 入院が開いていないときは拒む
    with pytest.raises(Exception):
        with homecare_store.transaction(db):
            meetings.transfer_discharge_tx(db, meeting["meeting_id"], expected_version=1, actor=actor)


def test_transfer_first_visit_uses_visit_path(world):
    db, actor, pid = world
    with homecare_store.transaction(db):
        meeting = meetings.create_tx(db, REGISTRY, pid, {"kind": "core.discharge_conference", "meeting_date": "2026-01-10",
                                                         "first_visit_pref_date": "2026-01-16"}, actor=actor)
        result = meetings.transfer_first_visit_tx(db, REGISTRY, meeting["meeting_id"],
                                                  {"kind": "pharmacy.transition_initial", "staff_id": actor},
                                                  expected_version=1, actor=actor)
    visit = result["visit"]
    assert visit["visit_date"] == "2026-01-16" and visit["kind"] == "pharmacy.transition_initial"
    assert "退院前カンファレンス" in (visit["note"] or "")


def test_care_team_meeting_fields(world):
    db, actor, pid = world
    with homecare_store.transaction(db):
        import homecare_organizations as organizations
        created = organizations.create_tx(db, {"name": "合成ケアマネ事業所", "kind": "caremanager"}, actor=actor)
        org_id = created["organization_id"]
        row = meetings.create_tx(db, REGISTRY, pid,
                                 {"kind": "core.care_team_meeting", "meeting_date": "2026-01-20", "meeting_reason": "renewal",
                                  "caremanager_organization_id": org_id, "attendance": "absent_with_reply",
                                  "conveyed_note": "合成の服用状況", "decided_note": "合成の決定", "careplan_received_on": "2026-01-21"},
                                 actor=actor)
    assert row["meeting_reason"] == "renewal" and row["attendance"] == "absent_with_reply"
    with pytest.raises(Exception):
        with homecare_store.transaction(db):
            meetings.create_tx(db, REGISTRY, pid, {"kind": "core.care_team_meeting", "meeting_date": "2026-01-20",
                                                   "attendance": "maybe"}, actor=actor)
    with pytest.raises(Exception):
        with homecare_store.transaction(db):
            meetings.create_tx(db, REGISTRY, pid, {"kind": "core.care_team_meeting", "meeting_date": "2026-01-20",
                                                   "meeting_reason": "bogus"}, actor=actor)


def test_meeting_answer_document_renders_and_records_the_output(world):
    db, actor, pid = world
    with homecare_store.transaction(db):
        meeting = meetings.create_tx(db, REGISTRY, pid,
                                     {"kind": "core.care_team_meeting", "meeting_date": "2026-01-08",
                                      "meeting_reason": "new", "attendance": "absent_with_reply",
                                      "conveyed_note": "合成の服薬の状況を伝えた"}, actor=actor)
    document = meetings.issue_answer_document(db, meeting["meeting_id"], actor=actor)
    assert "合成の服薬の状況を伝えた" in document["html"] and "照会回答書" in document["html"]
    rows = db.execute("SELECT * FROM output_events WHERE report='meeting-answer-document'").fetchall()
    assert len(rows) == 1
    # 読取りは何も書かない
    before = db.execute("SELECT count(*) AS n FROM output_events").fetchone()["n"]
    meetings.render_answer_html(db, meeting["meeting_id"])
    assert db.execute("SELECT count(*) AS n FROM output_events").fetchone()["n"] == before

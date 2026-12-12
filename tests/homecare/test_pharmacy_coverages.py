"""Insurance coverage: non-overlapping periods, one ongoing, unregistered days come back as unregistered."""
import pytest

import homecare_catalog
import homecare_records as records
import homecare_store
import pharmacy_coverages as coverages

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def db(tmp_path):
    connection = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield connection
    connection.close()


def _setup(db):
    actor = records.create(db, "staff", {"name": "合成 職員"}, actor=None, registry=REGISTRY)["staff_id"]
    patient = records.create(db, "patient", {"name": "合成 花子", "phone": "000"}, actor=actor, registry=REGISTRY)["patient_id"]
    return actor, patient


def _values(patient, **overrides):
    base = {"patient_id": patient, "kind": "care", "care_level": "要介護1", "started_on": "2026-10-01",
            "confirmed_on": "2026-09-30", "confirmed_method": "card", "cert_valid_until": "2027-09-30"}
    base.update(overrides)
    return base


def test_the_day_before_and_after_a_certification_boundary_resolves_right(db):
    actor, patient = _setup(db)
    first = coverages.create(db, _values(patient, ended_on="2026-12-31"), actor=actor)
    second = coverages.create(db, _values(patient, started_on="2027-01-01", care_level="要介護2"), actor=actor)
    assert coverages.on_day(db, patient, "2026-12-31")["coverage_id"] == first["coverage_id"]
    assert coverages.on_day(db, patient, "2027-01-01")["coverage_id"] == second["coverage_id"]
    assert coverages.on_day(db, patient, "2027-01-01")["care_level"] == "要介護2"


def test_overlaps_and_second_ongoing_are_refused_and_unregistered_stays_unregistered(db):
    actor, patient = _setup(db)
    assert coverages.on_day(db, patient, "2026-10-01") is None  # nothing registered: never assumed
    coverages.create(db, _values(patient), actor=actor)
    with pytest.raises(ValueError, match="coverage_overlap"):
        coverages.create(db, _values(patient, started_on="2026-11-01", ended_on="2026-11-30"), actor=actor)
    with pytest.raises(ValueError, match="coverage_overlap"):
        coverages.create(db, _values(patient, started_on="2027-06-01"), actor=actor)  # second ongoing
    # an ended first period frees the future
    row = coverages.for_patient(db, patient)[0]
    coverages.update(db, row["coverage_id"], {"ended_on": "2026-12-31"}, expected_version=row["version"], actor=actor)
    later = coverages.create(db, _values(patient, kind="medical", care_level="", started_on="2027-01-01"), actor=actor)
    assert later["kind"] == "medical"
    # a medical period takes no care level
    with pytest.raises(records.InvalidFields):
        coverages.create(db, _values(patient, kind="medical", care_level="要介護3", started_on="2020-01-01",
                                     ended_on="2020-12-31"), actor=actor)
    # corrections carry the version they edit
    with pytest.raises(ValueError, match="version_conflict"):
        coverages.update(db, later["coverage_id"], {"note": "x"}, expected_version=99, actor=actor)


def test_emergency_visits_never_count_as_regular_visits(db):
    import homecare_visits as visits
    import pharmacy_counting as counting
    import pharmacy_module
    actor, patient_id = _setup(db)
    pharmacist = records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                                actor=actor, registry=REGISTRY)["staff_id"]
    for kind, day in (("pharmacy.home_visit", "2026-11-03"), ("pharmacy.emergency_visit", "2026-11-10"),
                      ("pharmacy.emergency_visit", "2026-11-17")):
        visit = visits.create(db, REGISTRY, {"patient_id": patient_id, "kind": kind, "visit_date": day,
                                             "staff_id": pharmacist}, actor=actor)
        visits.update(db, REGISTRY, visit["visit_id"], {"status": "done"}, expected_version=visit["version"], actor=pharmacist)
    counts = counting.month_counts(db, pharmacy_module.MODULE, patient_id, "2026-11")
    assert counts["per_kind"] == {"pharmacy.home_visit": 1, "pharmacy.emergency_visit": 2}
    # 完了条件: 緊急の訪問は定期の訪問の月・週の回数に数えられない
    assert counts["groups"]["pharmacy.monthly"] == 1
    assert counts["groups"]["pharmacy.weekly"] == 1


def test_open_coverage_is_unique_at_the_ledger_level(db):
    """A second ongoing row is refused by the unique index itself, even bypassing the checked write."""
    import sqlite3
    actor, patient = _setup(db)
    coverages.create(db, _values(patient, started_on="2026-10-01"), actor=actor)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO pharmacy_patient_coverages(patient_id,kind,started_on,confirmed_on,confirmed_method) "
                   "VALUES(?,'medical','2026-11-01','2026-10-30','card')", (patient,))


def test_sheet_shows_todays_coverage_or_unregistered(db):
    import pharmacy_api
    actor, patient = _setup(db)
    sheet = pharmacy_api.sheet(db, patient)
    assert sheet["coverage"] is None  # unregistered stays unregistered, never assumed
    import datetime
    today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9))).date().isoformat()
    coverages.create(db, _values(patient, started_on="2020-01-01"), actor=actor)
    sheet = pharmacy_api.sheet(db, patient)
    assert sheet["coverage"]["kind"] == "care"
    assert sheet["coverage_on"] == today


def test_malformed_input_is_invalid_fields_not_a_crash(db):
    actor, patient = _setup(db)
    for broken in ({"started_on": None, "ended_on": "2026-12-31"}, {"started_on": "x", "ended_on": "2026-12-31"},
                   {"kind": ["care"]}, {"confirmed_method": {"card": 1}}, {"note": 5}, {"care_level": ["要介護1"]}):
        with pytest.raises(records.InvalidFields):
            coverages.create(db, {**_values(patient), **broken}, actor=actor)
    with pytest.raises(records.InvalidFields):
        coverages.create(db, ["not", "a", "dict"], actor=actor)
    created = coverages.create(db, _values(patient), actor=actor)
    with pytest.raises(records.InvalidFields):
        coverages.update(db, created["coverage_id"], ["not", "a", "dict"], expected_version=created["version"], actor=actor)

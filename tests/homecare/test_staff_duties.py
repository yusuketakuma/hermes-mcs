"""Staff on-duty windows: registration, ending, and time-of-day resolution, fully synthetic."""
import pytest

import homecare_api
import homecare_catalog
import homecare_duties
import homecare_records as records
import homecare_store

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def db(tmp_path):
    conn = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield conn
    conn.close()


def _admin(db):
    return records.create(db, "staff", {"name": "合成 管理者", "qualifications": ["pharmacy.pharmacist"]}, actor=None, registry=REGISTRY)


def _staff(db, admin, name="合成 職員"):
    return records.create(db, "staff", {"name": name, "qualifications": ["pharmacy.pharmacist"]}, actor=admin["staff_id"], registry=REGISTRY)


def test_duty_window_resolves_only_inside_the_clock_range(db):
    admin = _admin(db)
    person = _staff(db, admin)
    homecare_duties.create(db, person["staff_id"], 8 * 60, 17 * 60, actor=admin["staff_id"])
    assert homecare_duties.duty_staff_ids(db, 12 * 60) == [person["staff_id"]]
    assert homecare_duties.duty_staff_ids(db, 8 * 60) == [person["staff_id"]]
    assert homecare_duties.duty_staff_ids(db, 17 * 60) == []
    assert homecare_duties.duty_staff_ids(db, 22 * 60) == []


def test_overnight_window_spans_midnight(db):
    admin = _admin(db)
    person = _staff(db, admin)
    homecare_duties.create(db, person["staff_id"], 20 * 60, 8 * 60, actor=admin["staff_id"])
    assert homecare_duties.duty_staff_ids(db, 23 * 60) == [person["staff_id"]]
    assert homecare_duties.duty_staff_ids(db, 3 * 60) == [person["staff_id"]]
    assert homecare_duties.duty_staff_ids(db, 12 * 60) == []


def test_ended_window_never_resolves_and_audit_is_kept(db):
    admin = _admin(db)
    person = _staff(db, admin)
    row = homecare_duties.create(db, person["staff_id"], 0, 12 * 60, actor=admin["staff_id"])
    assert homecare_duties.duty_staff_ids(db, 6 * 60) == [person["staff_id"]]
    ended = homecare_duties.end(db, row["duty_id"], actor=admin["staff_id"])
    assert ended["ended_at"] is not None
    assert homecare_duties.duty_staff_ids(db, 6 * 60) == []
    kinds = [r[0] for r in db.execute(
        "SELECT kind FROM audit_events WHERE kind LIKE 'staff_duty.%' ORDER BY event_id")]
    assert kinds == ["staff_duty.create", "staff_duty.end"]


def test_equal_start_end_is_rejected(db):
    admin = _admin(db)
    person = _staff(db, admin)
    with pytest.raises(ValueError, match="invalid_fields"):
        homecare_duties.create(db, person["staff_id"], 600, 600, actor=admin["staff_id"])
    with pytest.raises(ValueError, match="invalid_fields"):
        homecare_duties.create(db, person["staff_id"], -1, 600, actor=admin["staff_id"])


def test_only_admin_registers_and_api_ops_work(db):
    admin = _admin(db)
    person = _staff(db, admin)
    with pytest.raises(ValueError):
        homecare_duties.create(db, person["staff_id"], 0, 600, actor=person["staff_id"])
    out = homecare_api.write(db, "duty.create", {
        "actor": admin["staff_id"],
        "values": {"staff_id": person["staff_id"], "start_min": 480, "end_min": 1020}},
        registry=REGISTRY, allowed=None, mcs_patients=list)
    assert out["record"]["staff_id"] == person["staff_id"]
    out = homecare_api.write(db, "duty.end", {"actor": admin["staff_id"], "id": out["record"]["duty_id"]},
                             registry=REGISTRY, allowed=None, mcs_patients=list)
    assert out["record"]["ended_at"] is not None


def test_staff_read_carries_duties(db):
    admin = _admin(db)
    person = _staff(db, admin)
    homecare_duties.create(db, person["staff_id"], 0, 600, actor=admin["staff_id"])
    items = homecare_api.read(db, "staff", {}, registry=REGISTRY, mcs_patients=list)["items"]
    row = next(item for item in items if item["staff_id"] == person["staff_id"])
    assert [d["start_min"] for d in row["duties"]] == [0]

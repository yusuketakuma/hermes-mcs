"""訪問の予定の提案 — 完全合成。外のサービスは一切使わない。"""
import pytest

import homecare_catalog
import homecare_proposals as proposals
import homecare_records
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


def _patient(db, actor, name, lat=None, lon=None):
    pid = homecare_records.create(db, "patient", {"name": name, "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    if lat is not None:
        db.execute("INSERT INTO patient_locations(patient_id,address_sha256,lon,lat,located_at) VALUES(?,?,?,?,?)",
                   (pid, "0" * 64, lon, lat, 0.0))
    return pid


def test_proposal_orders_by_distance_and_writes_nothing(world):
    db, actor, pid = world
    near = _patient(db, actor, "合成 近い", 34.01, 135.01)
    far = _patient(db, actor, "合成 遠い", 34.10, 135.10)
    mid = _patient(db, actor, "合成 中間", 34.05, 135.05)
    monday = "2026-01-12"  # 月曜
    before = db.execute("SELECT COUNT(*) AS c FROM visits").fetchone()["c"]
    result = proposals.propose(db, REGISTRY, monday, [far, near, mid], actor, "pharmacy.home_visit",
                               depart_time="09:00", origin=(34.0, 135.0))
    order = [item["patient_id"] for item in result["items"]]
    assert order == [near, mid, far]
    assert result["ordering_note"]
    times = [item["start_time"] for item in result["items"]]
    assert times == sorted(times) and times[0] >= "09:00"
    assert db.execute("SELECT COUNT(*) AS c FROM visits").fetchone()["c"] == before


def test_exclusions_carry_reasons(world):
    db, actor, pid = world
    located = _patient(db, actor, "合成 あり", 34.01, 135.01)
    unlocated = _patient(db, actor, "合成 なし")
    db.execute("INSERT INTO patient_absences(patient_id,kind,started_on,created_at,updated_at) VALUES(?,?,?,?,?)",
               (located, "hospital", "2026-01-01", 0, 0))
    monday = "2026-01-12"
    result = proposals.propose(db, REGISTRY, monday, [located, unlocated], actor, "pharmacy.home_visit",
                               depart_time="09:00", origin=(34.0, 135.0))
    assert result["items"] == []
    codes = {p["patient_id"]: [r["code"] for r in p["reasons"]] for p in result["unplaceable"]}
    assert "patient_absent" in codes[located]
    assert "no_location" in codes[unlocated]


def test_time_insufficient_overflow(world):
    db, actor, pid = world
    patients = [_patient(db, actor, f"合成 {i}", 34.0 + i * 0.01, 135.0) for i in range(1, 10)]
    monday = "2026-01-12"
    result = proposals.propose(db, REGISTRY, monday, patients, actor, "pharmacy.home_visit",
                               depart_time="16:00", origin=(34.0, 135.0))
    placed = len(result["items"])
    assert placed < len(patients)
    assert any(r["code"] == "time_insufficient" for p in result["unplaceable"] for r in p["reasons"])


def test_confirm_writes_one_batch(world):
    db, actor, pid = world
    near = _patient(db, actor, "合成 近い", 34.01, 135.01)
    far = _patient(db, actor, "合成 遠い", 34.10, 135.10)
    monday = "2026-01-12"
    result = proposals.propose(db, REGISTRY, monday, [near, far], actor, "pharmacy.home_visit",
                               depart_time="09:00", origin=(34.0, 135.0))
    written = proposals.confirm(db, REGISTRY, result, actor=actor)
    assert written["batch"]["kind"] == "core.proposal"
    assert len(written["visits"]) == 2
    for visit_row in written["visits"]:
        assert visit_row["status"] == "planned" and visit_row["visit_date"] == monday
        # 1件ずつ手で作った場合と同じ記録: 患者・職員・種類・日付・時刻が入っている
        assert visit_row["staff_id"] == actor and visit_row["kind"] == "pharmacy.home_visit"
    # 確定の後は同じ日に予定があるので再提案では外れる
    again = proposals.propose(db, REGISTRY, monday, [near, far], actor, "pharmacy.home_visit",
                              depart_time="09:00", origin=(34.0, 135.0))
    assert again["items"] == []
    assert all("already_planned" in [r["code"] for r in p["reasons"]] for p in again["unplaceable"])


def test_unqualified_staff_excludes(world):
    db, actor, pid = world
    clerical = homecare_records.create(db, "staff", {"name": "合成 事務", "qualifications": []},
                                       actor=actor, registry=REGISTRY)["staff_id"]
    located = _patient(db, actor, "合成 あり", 34.01, 135.01)
    monday = "2026-01-12"
    result = proposals.propose(db, REGISTRY, monday, [located], clerical, "pharmacy.home_visit",
                               depart_time="09:00", origin=(34.0, 135.0))
    assert result["items"] == []
    assert "staff_unqualified" in [r["code"] for r in result["unplaceable"][0]["reasons"]]

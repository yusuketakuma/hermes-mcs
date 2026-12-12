"""繰り返しの訪問の系列: 展開・生成・例外日・停止・過去の保護 — 完全合成。"""
import datetime

import pytest

import homecare_catalog
import homecare_records
import homecare_series as series
import homecare_store
import homecare_visits

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def db(tmp_path):
    conn = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield conn
    conn.close()


@pytest.fixture
def world(db):
    actor = homecare_records.create(db, "staff", {"name": "合成 職員", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    return actor, pid


def _weekly(start):
    day = datetime.date.fromisoformat(start)
    return {"rule": "weekly", "weekday": day.weekday(), "start_date": start, "end_date": "", "start_time": "10:00"}


def test_weekly_biweekly_monthly_expansion():
    monday = "2026-06-01"  # a Monday
    days = series.expand("weekly", 0, monday, "", horizon_days=21)
    assert days[0] == monday and len(days) >= 3 and all(
        datetime.date.fromisoformat(d).weekday() == 0 for d in days)
    bi = series.expand("biweekly", 0, monday, "", horizon_days=30)
    gaps = [(datetime.date.fromisoformat(b) - datetime.date.fromisoformat(a)).days for a, b in zip(bi, bi[1:])]
    assert set(gaps) == {14}
    # month-end never slides into the next month
    jan31 = series.expand("monthly", 5, "2026-01-31", "2026-05-31", horizon_days=200)
    assert jan31 == ["2026-01-31", "2026-02-28", "2026-03-31", "2026-04-30", "2026-05-31"]


def test_create_generates_future_visits_and_skips_exceptions(db, world):
    actor, pid = world
    next_monday = (datetime.date.today() + datetime.timedelta(days=(7 - datetime.date.today().weekday()) % 7 or 7)).isoformat()
    first = datetime.date.fromisoformat(next_monday)
    exception = (first + datetime.timedelta(days=7)).isoformat()
    out = series.create(db, REGISTRY, {"patient_id": pid, "kind": "pharmacy.home_visit", "staff_id": actor,
                                       **_weekly(next_monday), "exceptions": [exception]}, actor=actor)
    assert out["created"] >= 1
    visits = db.execute("SELECT visit_date,series_id,start_time FROM visits WHERE patient_id=? ORDER BY visit_date",
                        (pid,)).fetchall()
    assert len(visits) == out["created"] and all(v["series_id"] == out["series_id"] for v in visits)
    assert exception not in [v["visit_date"] for v in visits]
    assert all(v["start_time"] == "10:00" for v in visits)
    # generating again writes nothing new
    again = series.generate(db, REGISTRY, out["series_id"], actor=actor)
    assert again["created"] == 0


def test_update_moves_only_untouched_future_and_stop_protects_the_past(db, world):
    actor, pid = world
    next_monday = (datetime.date.today() + datetime.timedelta(days=(7 - datetime.date.today().weekday()) % 7 or 7)).isoformat()
    out = series.create(db, REGISTRY, {"patient_id": pid, "kind": "pharmacy.home_visit", "staff_id": actor,
                                       **_weekly(next_monday)}, actor=actor)
    visits = db.execute("SELECT visit_id,visit_date,version FROM visits WHERE series_id=? ORDER BY visit_date",
                        (out["series_id"],)).fetchall()
    assert len(visits) >= 2
    first, second = visits[0], visits[1]
    # hand-edit the first one (version 2): it must not move with the series
    homecare_visits.update(db, REGISTRY, first["visit_id"], {"start_time": "09:00"}, expected_version=1, actor=actor)
    # mark the second done: never rewritten either
    homecare_visits.update(db, REGISTRY, second["visit_id"], {"status": "done"}, expected_version=1, actor=actor)
    moved = series.update(db, REGISTRY, out["series_id"], {"start_time": "14:00"}, expected_version=1, actor=actor)
    assert moved["moved"] >= 1
    rows = {r["visit_id"]: r for r in db.execute("SELECT visit_id,start_time,status FROM visits").fetchall()}
    assert rows[first["visit_id"]]["start_time"] == "09:00"  # hand edit kept
    assert rows[second["visit_id"]]["status"] == "done"      # done never rewritten
    # stop: future planned are cancelled in one batch, the done visit stays done
    stopped = series.stop(db, REGISTRY, out["series_id"], expected_version=2, actor=actor)
    assert stopped["cancelled"] >= 1
    rows = {r["visit_id"]: r for r in db.execute("SELECT visit_id,start_time,status FROM visits").fetchall()}
    assert rows[second["visit_id"]]["status"] == "done"
    assert rows[first["visit_id"]]["status"] == "cancelled" or rows[first["visit_id"]]["start_time"] == "09:00"
    with pytest.raises(homecare_store.Conflict):
        series.stop(db, REGISTRY, out["series_id"], expected_version=3, actor=actor)


def test_generation_uses_the_batch_and_audit_links(db, world):
    actor, pid = world
    next_monday = (datetime.date.today() + datetime.timedelta(days=(7 - datetime.date.today().weekday()) % 7 or 7)).isoformat()
    out = series.create(db, REGISTRY, {"patient_id": pid, "kind": "pharmacy.home_visit", "staff_id": actor,
                                       **_weekly(next_monday)}, actor=actor)
    batch = db.execute("SELECT kind FROM visit_batches WHERE batch_id=?", (out["batch_id"],)).fetchone()
    assert batch["kind"] == "core.series"
    count = db.execute("SELECT count(*) AS n FROM visit_batch_items WHERE batch_id=?", (out["batch_id"],)).fetchone()
    assert count["n"] == out["created"]


def test_an_open_series_reaches_the_horizon_from_today_not_from_its_start():
    days = series.expand("weekly", 0, "2026-04-06", "", horizon_days=14, today="2026-06-03")
    assert days[-2:] == ["2026-06-08", "2026-06-15"] and days[0] == "2026-04-06"
    # a series starting later counts the horizon from its own start
    assert series.expand("weekly", 0, "2026-07-06", "", horizon_days=7, today="2026-06-03") == [
        "2026-07-06", "2026-07-13"]
    # the end date still stops it
    assert series.expand("weekly", 0, "2026-04-06", "2026-04-20", horizon_days=60, today="2026-06-03")[-1] == "2026-04-20"


def test_a_series_started_two_months_ago_still_generates_upcoming_visits(db, world):
    actor, pid = world
    today = datetime.date.fromisoformat(homecare_visits.site_today())
    start = (today - datetime.timedelta(days=60)).isoformat()
    out = series.create(db, REGISTRY, {"patient_id": pid, "kind": "pharmacy.home_visit", "staff_id": actor,
                                       **_weekly(start)}, actor=actor)
    assert out["created"] >= 3
    assert db.execute("SELECT min(visit_date) FROM visits WHERE patient_id=?", (pid,)).fetchone()[0] >= today.isoformat()


@pytest.mark.parametrize("values, fields", [
    ({"start_date": "2026-02-30"}, ["start_date"]), ({"end_date": "20261231"}, ["end_date"]),
    ({"start_time": "29:00"}, ["start_time"]), ({"exceptions": ["2026-13-01"]}, ["exceptions"]),
    ({"note": 5}, ["note"])])
def test_series_fields_are_checked(db, world, values, fields):
    actor, pid = world
    with pytest.raises(homecare_records.InvalidFields) as error:
        series.create(db, REGISTRY, {"patient_id": pid, "kind": "pharmacy.home_visit", "staff_id": actor,
                                     **_weekly("2026-06-01"), **values}, actor=actor)
    assert error.value.fields == fields


def test_series_writes_need_an_actor_and_existing_references(db, world):
    actor, pid = world
    values = {"patient_id": pid, "kind": "pharmacy.home_visit", "staff_id": actor, **_weekly("2026-06-01")}
    with pytest.raises(ValueError, match="actor_required"):
        series.create(db, REGISTRY, values, actor=None)
    for missing in ({"patient_id": pid + 100}, {"staff_id": actor + 100}):
        with pytest.raises(ValueError, match="not_found"):
            series.create(db, REGISTRY, {**values, **missing}, actor=actor)
    created = series.create(db, REGISTRY, values, actor=actor)
    with pytest.raises(ValueError, match="actor_required"):
        series.stop(db, REGISTRY, created["series_id"], expected_version=1, actor=None)

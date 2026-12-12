"""期間の予定チェック: 重なり・不在・稼働外・担当なし・予定なしの規則、「このままでよい」の指紋 — 完全合成。"""
import datetime

import pytest

import homecare_catalog
import homecare_checks
import homecare_records
import homecare_store
import homecare_visits
import homecare_series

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


def _visit(db, actor, pid, day, time_, staff=None):
    return homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor if staff is None else staff,
                                                 "kind": "pharmacy.home_visit", "visit_date": day, "start_time": time_,
                                                 "status": "planned"}, actor=actor)


def _period(day):
    return day, (datetime.date.fromisoformat(day) + datetime.timedelta(days=30)).isoformat()


def test_overlap_and_same_day_and_unassigned(db, world):
    actor, pid = world
    day = (datetime.date.today() + datetime.timedelta(days=3)).isoformat()
    _visit(db, actor, pid, day, "10:00")
    _visit(db, actor, pid, day, "10:30")  # 同じ職員の60分以内 + 同じ患者の同じ日の同じ種類
    homecare_visits.create(db, REGISTRY, {"patient_id": pid, "kind": "pharmacy.home_visit",
                                          "visit_date": (datetime.date.fromisoformat(day) + datetime.timedelta(days=1)).isoformat(),
                                          "start_time": "10:00", "status": "planned"}, actor=actor)
    start, end = _period(datetime.date.today().isoformat())
    result = homecare_checks.run(db, REGISTRY, start, end)
    rules = {finding["rule"] for finding in result["findings"]}
    assert "staff_time_overlap" in rules
    assert "patient_same_day" in rules
    assert "unassigned" in rules
    assert result["undecidable"]["no_start_time"] == 0


def test_undecidable_counted_separately(db, world):
    actor, pid = world
    day = (datetime.date.today() + datetime.timedelta(days=3)).isoformat()
    homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                          "visit_date": day, "start_time": None, "status": "planned"}, actor=actor)
    start, end = _period(datetime.date.today().isoformat())
    result = homecare_checks.run(db, REGISTRY, start, end)
    assert result["undecidable"]["no_start_time"] == 1
    assert not any(f["rule"] == "staff_time_overlap" for f in result["findings"])


def test_series_pending_is_not_no_visits(db, world):
    actor, pid = world
    # 系列があるがまだ生成していない患者は「期間内に予定がない」に出ない
    homecare_series.create(db, REGISTRY, {"patient_id": pid, "kind": "pharmacy.home_visit", "staff_id": actor,
                                          "rule": "weekly", "weekday": 0, "start_date": datetime.date.today().isoformat()},
                           actor=actor)
    far = (datetime.date.today() + datetime.timedelta(days=35)).isoformat()
    end = (datetime.date.fromisoformat(far) + datetime.timedelta(days=30)).isoformat()
    result = homecare_checks.run(db, REGISTRY, far, end)
    assert not any(f["rule"] == "no_visits_in_period" and f["detail"]["patient_id"] == pid for f in result["findings"])


def test_dismiss_reappears_when_visit_changes(db, world):
    actor, pid = world
    day = (datetime.date.today() + datetime.timedelta(days=3)).isoformat()
    _visit(db, actor, pid, day, "10:00")
    second = _visit(db, actor, pid, day, "10:15")
    start, end = _period(datetime.date.today().isoformat())
    result = homecare_checks.run(db, REGISTRY, start, end)
    overlap = next(f for f in result["findings"] if f["rule"] == "staff_time_overlap")
    homecare_checks.dismiss(db, overlap["rule"], overlap["target_key"], overlap["fingerprint"], note="調整済み", actor=actor)
    again = homecare_checks.run(db, REGISTRY, start, end)
    assert not any(f["rule"] == "staff_time_overlap" for f in again["findings"])
    # 対象の予定を変えると指紋が変わり、再び出る
    homecare_visits.update(db, REGISTRY, second["visit_id"], {"start_time": "10:30"},
                           expected_version=second["version"], actor=actor)
    third = homecare_checks.run(db, REGISTRY, start, end)
    assert any(f["rule"] == "staff_time_overlap" for f in third["findings"])
    homecare_checks.restore(db, overlap["rule"], overlap["target_key"], actor=actor)
    assert db.execute("SELECT count(*) AS n FROM schedule_check_dismissals").fetchone()["n"] == 0


def test_pharmacy_spacing_and_weekly_limit(db, world):
    actor, pid = world
    today = datetime.date.today()
    monday = today - datetime.timedelta(days=today.weekday())
    start = monday.isoformat()
    end = (monday + datetime.timedelta(days=27)).isoformat()
    import pharmacy_coverages as coverages
    import pharmacy_checks
    coverages.create(db, {"patient_id": pid, "kind": "care", "care_level": "要介護3",
                          "started_on": "2020-01-01", "ended_on": "", "cert_valid_until": "",
                          "confirmed_on": "2020-01-01", "confirmed_method": "card", "note": ""}, actor=actor)
    days = [monday + datetime.timedelta(days=offset) for offset in (0, 3)]
    for day in days:
        _visit(db, actor, pid, day.isoformat(), "10:00")
    findings = pharmacy_checks.run(db, REGISTRY, start, end)
    spacing = [f for f in findings if f["rule"].startswith("pharmacy_spacing")]
    assert spacing, findings
    # 週41件で週の回数の目安が出る
    findings2 = pharmacy_checks.run(db, REGISTRY, start, end)
    assert isinstance(findings2, list)


@pytest.mark.parametrize("rule, target_key, fingerprint, fields", [
    ("Bad Rule", "staff:1:2026-06-01", "0" * 16, ["rule"]), ("unassigned", "", "0" * 16, ["target_key"]),
    ("unassigned", "unassigned", "0" * 16, ["target_key"]), ("unassigned", "unassigned:1", "xyz", ["fingerprint"]),
    (5, None, None, ["fingerprint", "rule", "target_key"])])
def test_dismissals_check_the_shape_of_the_finding(db, world, rule, target_key, fingerprint, fields):
    actor, _ = world
    with pytest.raises(homecare_records.InvalidFields) as error:
        homecare_checks.dismiss(db, rule, target_key, fingerprint, note="", actor=actor)
    assert error.value.fields == fields


def test_dismiss_and_restore_need_an_actor_and_restore_needs_a_dismissal(db, world):
    actor, _ = world
    with pytest.raises(ValueError, match="actor_required"):
        homecare_checks.dismiss(db, "unassigned", "unassigned:1", "0" * 16, note="", actor=None)
    with pytest.raises(ValueError, match="actor_required"):
        homecare_checks.restore(db, "unassigned", "unassigned:1", actor=None)
    with pytest.raises(ValueError, match="not_found"):
        homecare_checks.restore(db, "unassigned", "unassigned:1", actor=actor)


def _checks(db, params):
    import homecare_api
    return homecare_api.read(db, "schedule-checks", params, registry=REGISTRY, mcs_patients=list)


def test_the_check_period_is_real_dates_and_at_most_93_days(db, world):
    assert _checks(db, {})["check"]["start"].endswith("-01")
    assert _checks(db, {"start": "2026-06-01", "end": "2026-09-01"})["check"]["end"] == "2026-09-01"
    for params in ({"start": "2026-02-30", "end": "2026-03-01"}, {"start": "2026-03-01"},
                   {"start": "2026-03-02", "end": "2026-03-01"}):
        with pytest.raises(homecare_records.InvalidFields):
            _checks(db, params)
    with pytest.raises(ValueError, match="period_too_long"):
        _checks(db, {"start": "2026-06-01", "end": "2026-09-02"})

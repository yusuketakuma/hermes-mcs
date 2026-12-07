"""Synthetic-only staff events beside visits (order, overlap warnings, delete) and the daily list output (print rows, CSV)."""
from email.message import Message
from io import BytesIO
import json
import sqlite3
from types import SimpleNamespace

import pytest

import homecare_api
import homecare_catalog
import homecare_modules
import homecare_outputs as outputs
import homecare_records as records
import homecare_schedule as schedule
import homecare_store
import homecare_visits as visits
import mcs_local_chat as chat

REGISTRY = homecare_catalog.registry(["pharmacy"])
DAY = "2026-06-16"


@pytest.fixture
def db(tmp_path):
    connection = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield connection
    connection.close()


def _staff(db, actor=None, name="合成 薬剤師"):
    return records.create(db, "staff", {"name": name, "qualifications": ["pharmacy.pharmacist"]},
                          actor=actor, registry=REGISTRY)["staff_id"]


def _patient(db, actor, name="合成 花子", **values):
    return records.create(db, "patient", {"name": name, "phone": "000-0000-0000", **values}, actor=actor,
                          registry=REGISTRY)["patient_id"]


def _write(db, op, body, registry=REGISTRY):
    return homecare_api.write(db, op, body, registry=registry, allowed=None, mcs_patients=list)


def _visit(db, actor, patient, start_time, staff_id=None, status="planned"):
    return visits.create(db, REGISTRY, {"patient_id": patient, "staff_id": staff_id or actor, "kind": "pharmacy.home_visit",
                                        "visit_date": DAY, "start_time": start_time, "status": status}, actor=actor)


def _event(db, actor, kind="core.meeting", start="10:00", end="11:00", all_day=False, title="合成会議", staff_id=None):
    values = {"staff_id": staff_id or actor, "kind": kind, "event_date": DAY, "all_day": all_day, "title": title}
    if not all_day:
        values |= {"start_time": start, "end_time": end}
    return _write(db, "staff-event.create", {"actor": actor, "values": values})


def test_for_day_lists_visits_and_events_and_events_sort_all_day_first(db):
    actor = _staff(db)
    patient = _patient(db, actor)
    late, untimed, early = _visit(db, actor, patient, "15:00"), _visit(db, actor, patient, None), _visit(db, actor, patient, "09:00")
    timed = _event(db, actor, kind="core.other", start="13:00", end="14:00", title="合成の打合せ")["record"]
    leave = _event(db, actor, kind="core.other", all_day=True, title="合成の終日")["record"]
    morning = _event(db, actor, kind="core.other", start="08:00", end="08:30", title="合成の朝礼")["record"]
    day = schedule.for_day(db, DAY)
    # One order: the screen merges these with rounds and sorts all-day first, by time, untimed last.
    assert set(day) == {"visits", "events"}
    assert [row["event_id"] for row in day["events"]] == [leave["event_id"], morning["event_id"], timed["event_id"]]
    assert [row["visit_id"] for row in day["visits"]] == [early["visit_id"], late["visit_id"], untimed["visit_id"]]


def test_an_event_saved_over_planned_visits_warns_with_the_same_overlap_rule(db):
    actor = _staff(db)
    other = _staff(db, actor, name="合成 二")
    patient = _patient(db, actor)
    at_start, at_end, untimed = _visit(db, actor, patient, "10:00"), _visit(db, actor, patient, "11:00"), _visit(db, actor, patient, None)
    _visit(db, actor, patient, "09:59")
    _visit(db, actor, patient, "10:30", status="cancelled")
    _visit(db, actor, patient, "10:30", staff_id=other)
    answer = _event(db, actor)
    # end is exclusive (11:00 is free), an untimed visit may fall anywhere, cancelled and other staff's visits do not count.
    assert [row["visit_id"] for row in answer["warnings"]] == [at_start["visit_id"], untimed["visit_id"]]
    assert answer["warnings"][0] == {"code": "visit_overlap", "visit_id": at_start["visit_id"], "start_time": "10:00",
                                     "label": "訪問薬剤管理", "title": "合成 花子"}
    assert at_end["visit_id"] not in [row["visit_id"] for row in answer["warnings"]]
    # A kind that does not block the staff member never warns.
    assert _event(db, actor, kind="core.other")["warnings"] == []
    # An all-day blocking event covers every planned visit of that staff member.
    assert len(_event(db, actor, kind="core.leave", all_day=True)["warnings"]) == 4
    moved = _write(db, "staff-event.update", {"actor": actor, "id": answer["record"]["event_id"],
                                              "expected_version": answer["record"]["version"],
                                              "values": {"start_time": "11:00", "end_time": "12:00"}})
    assert [row["visit_id"] for row in moved["warnings"]] == [at_end["visit_id"], untimed["visit_id"]]


def test_visit_update_warns_about_blocking_events_at_its_new_time(db):
    actor = _staff(db)
    patient = _patient(db, actor)
    meeting = _event(db, actor)["record"]
    visit = _visit(db, actor, patient, "09:00")
    clear = _write(db, "visit.update", {"actor": actor, "id": visit["visit_id"], "expected_version": visit["version"],
                                        "values": {"start_time": "11:00"}})
    assert clear["warnings"] == []
    moved = _write(db, "visit.update", {"actor": actor, "id": visit["visit_id"], "expected_version": clear["record"]["version"],
                                        "values": {"start_time": "10:59"}})
    assert [row["event_id"] for row in moved["warnings"]] == [meeting["event_id"]]


def test_all_day_with_times_is_refused_and_the_date_can_be_corrected(db):
    actor = _staff(db)
    with pytest.raises(records.InvalidFields) as refused:
        _write(db, "staff-event.create", {"actor": actor, "values": {
            "staff_id": actor, "kind": "core.leave", "event_date": DAY, "all_day": True,
            "start_time": "09:00", "end_time": "10:00", "title": "合成の休み"}})
    assert set(refused.value.fields) == {"start_time", "end_time"}
    made = _event(db, actor, kind="core.leave", all_day=True, title="合成の休み")["record"]
    moved = _write(db, "staff-event.update", {"actor": actor, "id": made["event_id"], "expected_version": made["version"],
                                              "values": {"event_date": "2026-06-17"}})["record"]
    assert moved["event_date"] == "2026-06-17" and schedule.for_day(db, DAY)["events"] == []


def test_an_overnight_event_is_refused_with_a_code_that_says_to_split_it_at_midnight(db):
    """22:00–07:00 is one row per day: the refusal names the crossing, not a bare invalid_fields."""
    actor = _staff(db)
    night = {"staff_id": actor, "kind": "core.other", "event_date": DAY, "start_time": "22:00", "end_time": "07:00",
             "title": "合成の夜間待機"}
    with pytest.raises(ValueError, match="event_crosses_midnight") as refused:
        _write(db, "staff-event.create", {"actor": actor, "values": night})
    assert homecare_api.error_body(refused.value) == {"error": "event_crosses_midnight",
                                                      "fields": ["end_time", "start_time"]}
    # 24:00 is not a time; the two halves are 22:00–23:59 and 00:00–07:00 the next day.
    with pytest.raises(records.InvalidFields):
        _write(db, "staff-event.create", {"actor": actor, "values": night | {"end_time": "24:00"}})
    first = _write(db, "staff-event.create", {"actor": actor, "values": night | {"end_time": "23:59"}})["record"]
    second = _write(db, "staff-event.create", {"actor": actor, "values": night | {
        "event_date": "2026-06-17", "start_time": "00:00"}})["record"]
    assert (first["start_time"], first["end_time"], second["start_time"], second["end_time"]) == \
        ("22:00", "23:59", "00:00", "07:00")
    with pytest.raises(ValueError, match="event_crosses_midnight"):
        _write(db, "staff-event.update", {"actor": actor, "id": first["event_id"], "expected_version": 1,
                                          "values": {"end_time": "06:00"}})
    # An empty span and another bad field stay plain invalid_fields, naming every field to correct.
    with pytest.raises(records.InvalidFields):
        _write(db, "staff-event.create", {"actor": actor, "values": night | {"end_time": "22:00"}})
    with pytest.raises(records.InvalidFields) as both:
        _write(db, "staff-event.create", {"actor": actor, "values": night | {"title": ""}})
    assert set(both.value.fields) == {"end_time", "start_time", "title"}


def test_an_event_of_a_switched_off_module_kind_can_still_be_saved(db):
    actor = _staff(db)
    shift = _event(db, actor, kind="pharmacy.counter_shift", title="合成の当番")["record"]
    core_only = homecare_modules.Registry([])
    saved = _write(db, "staff-event.update", {"actor": actor, "id": shift["event_id"], "expected_version": shift["version"],
                                              "values": {"title": "合成の当番（変更）"}}, registry=core_only)["record"]
    assert saved["kind"] == "pharmacy.counter_shift" and saved["title"] == "合成の当番（変更）"
    with pytest.raises(records.InvalidFields):
        _write(db, "staff-event.create", {"actor": actor, "values": {
            "staff_id": actor, "kind": "pharmacy.counter_shift", "event_date": DAY, "start_time": "10:00",
            "end_time": "11:00", "title": "合成"}}, registry=core_only)


def test_a_wrong_event_is_deleted_at_the_version_seen_and_audited(db):
    actor = _staff(db)
    made = _event(db, actor)["record"]
    changed = _write(db, "staff-event.update", {"actor": actor, "id": made["event_id"], "expected_version": made["version"],
                                                "values": {"title": "合成会議（変更）"}})["record"]
    with pytest.raises(homecare_store.Conflict, match="version_conflict"):
        _write(db, "staff-event.delete", {"actor": actor, "id": made["event_id"], "expected_version": made["version"]})
    with pytest.raises(records.InvalidFields):
        _write(db, "staff-event.delete", {"actor": actor, "id": made["event_id"]})
    with pytest.raises(ValueError, match="actor_required"):
        _write(db, "staff-event.delete", {"actor": None, "id": made["event_id"], "expected_version": changed["version"]})
    gone = _write(db, "staff-event.delete", {"actor": actor, "id": made["event_id"], "expected_version": changed["version"]})
    assert gone["deleted"]["event_id"] == made["event_id"] and schedule.for_day(db, DAY)["events"] == []
    audit = db.execute("SELECT actor_staff_id,before_json,after_json FROM audit_events WHERE kind='staff_event.delete'").fetchone()
    assert audit["actor_staff_id"] == actor and json.loads(audit["before_json"])["title"] == "合成会議（変更）"
    assert audit["after_json"] is None
    with pytest.raises(ValueError, match="not_found"):
        _write(db, "staff-event.delete", {"actor": actor, "id": made["event_id"], "expected_version": changed["version"]})


def _output(db, actor, **body):
    return _write(db, "output", {"actor": actor, "report": "daily-visits", "scope": {"date": DAY}, **body})


def test_output_follows_the_staff_filter_and_records_it(db):
    actor = _staff(db)
    other = _staff(db, actor, name="合成 二")
    _visit(db, actor, _patient(db, actor, name="合成 一郎"), "10:00")
    _visit(db, actor, _patient(db, actor, name="合成 二郎"), "11:00", staff_id=other)
    printed = _output(db, actor, format="print", scope={"date": DAY, "staff_id": other})
    assert printed["count"] == 1 and printed["rows"][0][1] == "合成 二郎"
    assert len(_output(db, actor, format="print")["rows"]) == 2
    scopes = [json.loads(row[0]) for row in db.execute("SELECT scope_json FROM output_events ORDER BY output_id")]
    assert scopes == [{"date": DAY, "staff_id": other}, {"date": DAY, "staff_id": None}]


def test_contact_fields_carry_the_preferred_contact(db):
    actor = _staff(db)
    patient = _patient(db, actor, preferred_contact="facility", contact_phone="+81-3-0000-0000")
    _visit(db, actor, patient, "10:00")
    printed = _output(db, actor, format="print", fieldset="contact")
    assert printed["columns"][-4:] == ["電話", "優先連絡先", "優先連絡先の電話", "キーパーソン"]
    assert printed["rows"][0][-4:-1] == ["000-0000-0000", "施設", "+81-3-0000-0000"]


def test_csv_keeps_phone_numbers_and_guards_formulas_and_encodes_shift_jis(db):
    assert outputs._safe("+81-3-0000-0000") == "+81-3-0000-0000"
    assert outputs._safe("+81 (3) 0000 0000") == "+81 (3) 0000 0000"
    for formula in ("=1+1", "+SUM(A1)", "-1+1", "@A1", "+81=1", "\t1", "\r1", "+"):
        assert outputs._safe(formula) == "'" + formula
    actor = _staff(db)
    patient = _patient(db, actor, name="=合成 花子", preferred_contact="other", contact_phone="+81-3-0000-0000")
    _visit(db, actor, patient, "10:00")
    answer = _output(db, actor, format="csv", fieldset="contact", encoding="cp932")
    text = answer.data.decode("cp932")
    assert answer.mime == "text/csv; charset=shift_jis" and "'=合成 花子" in text and ",+81-3-0000-0000," in text


def test_output_records_are_append_only(db):
    actor = _staff(db)
    _output(db, actor, format="print")
    for statement in ("UPDATE output_events SET row_count=5", "DELETE FROM output_events"):
        with pytest.raises(sqlite3.IntegrityError, match="append_only"):
            with db:
                db.execute(statement)
    assert db.execute("SELECT count(*) FROM output_events").fetchone()[0] == 1


@pytest.fixture
def server(tmp_path):
    path = tmp_path / "homecare.db"
    homecare_store.connect(path, REGISTRY.modules).close()
    return SimpleNamespace(server_port=8765, token="synthetic-capability", csrf="synthetic-csrf", snapshot="unused",
                           allowed={1}, homecare=path, homecare_registry=REGISTRY, route_settings=None,
                           tailnet_host=None, cmd_int=None, denials=chat.DenialRecords())


def _post(server, body, op):
    """A POST through the real sender, so the answer's headers are the ones a browser gets."""
    obj = chat.ChatHandler.__new__(chat.ChatHandler)
    obj.server, obj.path, obj.headers = server, "/synthetic-capability/api/hc/" + op, Message()
    data = json.dumps(body).encode()
    for name, value in (("Host", "127.0.0.1:8765"), ("Origin", "http://127.0.0.1:8765"), ("Sec-Fetch-Site", "same-origin"),
                        ("Content-Type", "application/json"), ("Content-Length", str(len(data))), ("X-MCS-CSRF", "synthetic-csrf")):
        obj.headers[name] = value
    obj.rfile, obj.wfile = BytesIO(data), BytesIO()
    status, headers = [], {}
    obj.send_response, obj.send_header, obj.end_headers = status.append, headers.__setitem__, lambda: None
    obj.do_POST()
    return status[0], headers, obj.wfile.getvalue()


@pytest.mark.parametrize("fmt", ["print", "csv"])
def test_output_answers_carry_the_page_policy_headers(server, fmt):
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    actor = _staff(db)
    _visit(db, actor, _patient(db, actor), "10:00")
    db.close()
    status, headers, data = _post(server, {"actor": actor, "report": "daily-visits", "format": fmt, "scope": {"date": DAY}}, "output")
    assert status == 200 and headers["Cache-Control"] == "no-store" and headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"] and headers["X-Content-Type-Options"] == "nosniff"
    if fmt == "print":
        assert headers["Content-Type"] == "application/json" and json.loads(data)["count"] == 1
    else:
        assert headers["Content-Type"].startswith("text/csv") and "Content-Disposition" in headers

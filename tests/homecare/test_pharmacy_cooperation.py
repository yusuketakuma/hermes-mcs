"""Synthetic-only cooperative-pharmacy records, template import, settlement and API routes."""
import sqlite3
import time
from types import SimpleNamespace

import pytest

import homecare_api
import homecare_catalog
import homecare_links as links
import homecare_records as records
import homecare_store
import pharmacy_api
import pharmacy_cooperation as cooperation
import pharmacy_cooperation_import as importing
import pharmacy_cooperation_templates as templates

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def db(tmp_path):
    connection = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield connection
    connection.close()


@pytest.fixture
def ledger():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("CREATE TABLE messages(message_id INTEGER PRIMARY KEY,project_id INTEGER,sender_name TEXT,"
                       "organization TEXT,posted_at TEXT,posted_at_ts INTEGER,body_text TEXT)")
    yield connection
    connection.close()


def pharmacist(db):
    return records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                          actor=None, registry=REGISTRY)


def patient(db, actor, name="合成 花子"):
    return records.create(db, "patient", {"name": name, "kana": "ゴウセイ ハナコ", "phone": "000-0000-0000"},
                          actor=actor, registry=REGISTRY)


def add_message(ledger, message_id, project_id, body, posted_at="2028-01-03T10:00:00+09:00"):
    ledger.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?)",
                   (message_id, project_id, "合成 送信者", "合成薬局", posted_at, time.time(), body))


REQUEST = """患者: 合成 花子 様（生年月日: 1930年1月1日）

■ 依頼の理由（緊急その他やむを得ない事由）
基幹薬局が休日で対応できないため

■ お願いしたい内容
状態確認と服薬状況の確認

■ 希望日時
1月4日 午前
"""
ACCEPT = """患者: 合成 花子 様

■ 回答
対応できます

・訪問予定: 1月4日 10時
・訪問者: 合成 次郎（薬剤師）
・患者・家族への連絡: 当薬局から行います
"""
REPORT = """患者: 合成 花子 様
訪問日時: 1月4日 10時
訪問者: 合成 次郎（八幡薬剤師会薬局）

■ 実施した内容
状態確認と服薬状況の確認

■ 患者の状態
いつもどおり。残薬なし。

■ 医師への報告が必要な事項
なし

■ 処方箋を受け付けて調剤した場合
なし

■ 次回への申し送り
特になし

薬剤服用歴への記載は完了しています。
"""


def test_manual_enrollment_case_and_settlement_are_validated_versioned_and_audited(db):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    enrollment = cooperation.save_enrollment(db, {"patient_id": row["patient_id"], "status": "preparing"},
                                             actor=actor["staff_id"])
    assert enrollment["backup_pharmacy_name"] == "八幡薬剤師会薬局" and enrollment["version"] == 1
    with pytest.raises(records.InvalidFields) as error:
        cooperation.save_enrollment(db, {"patient_id": row["patient_id"], "status": "active",
                                         "note": "x" * 501}, actor=actor["staff_id"], expected_version=1)
    assert error.value.fields == ["note"]
    case = cooperation.create_case(db, {"patient_id": row["patient_id"], "reason": "合成の事情", "base_amount": 2000,
                                        "transport_amount": 300}, actor=actor["staff_id"])
    assert case["settlement_amount"] == 3300
    with pytest.raises(homecare_store.Conflict):
        cooperation.update_case(db, case["case_id"], {"status": "accepted"}, expected_version=999,
                                actor=actor["staff_id"])
    updated = cooperation.update_case(db, case["case_id"], {"status": "reported", "reported_at": "2028-01-04T11:00:00+09:00"},
                                      expected_version=case["version"], actor=actor["staff_id"])
    assert updated["status"] == "reported" and updated["settlement_month"] == "2028-01"
    month = cooperation.settlement_rows(db, "2028-01")
    assert month["case_count"] == 1 and month["settlement_total"] == 3300 and month["unconfirmed"] == 1
    paid = cooperation.update_case(db, case["case_id"], {"settlement_status": "paid"}, expected_version=updated["version"],
                                   actor=actor["staff_id"])
    assert paid["status"] == "settled" and paid["settlement_status"] == "paid"
    kinds = [row["kind"] for row in db.execute("SELECT kind FROM audit_events WHERE actor_staff_id=? ORDER BY event_id",
                                               (actor["staff_id"],))]
    assert "pharmacy.cooperation.enrollment.create" in kinds
    assert "pharmacy.cooperation.case.create" in kinds
    assert kinds[-1] == "pharmacy.cooperation.case.update" and kinds.count("pharmacy.cooperation.case.update") == 2


def test_template_classifier_recognizes_all_shared_templates():
    examples = {
        1: "■ 開始手続きの完了状況\n・患者との契約: 済\n\n■ 薬学的管理指導計画\n計画",
        2: REQUEST,
        3: ACCEPT,
        4: REPORT,
        5: "■ 変更の内容\n訪問日変更\n共有中の薬学的管理指導計画は更新済みです。",
        6: "急変・異常のご連絡\n患者: 合成 花子 様\n\n■ 状況\n発熱",
        7: "1月分の代行案件について\n合計 1件\nこの内容で請求書を発行します（支払期限: 翌月15日）。",
    }
    assert [(importing.classify(body)) for body in examples.values()] == [
        (1, "plan_share"), (2, "request"), (3, "availability"), (4, "report"),
        (5, "plan_change"), (6, "urgent"), (7, "settlement_confirmation")]
    assert importing.classify(" ordinary post ") == (None, None)


def test_report_parser_leaves_unedited_alternative_choices_unknown():
    parsed = importing.parse_message(REPORT.replace("なし\n\n■ 処方箋", "なし／あり（内容: ＿＿＿、緊急性: 高／中／低）\n\n■ 処方箋", 1))
    assert parsed["doctor_report_needed"] is None and parsed["urgency"] == "unknown"
    decided = importing.parse_message(REPORT.replace("なし\n\n■ 処方箋", "あり（内容: 合成の変化、緊急性: 中）\n\n■ 処方箋", 1))
    assert decided["doctor_report_needed"] is True and decided["urgency"] == "medium"


def test_scan_advances_through_ordinary_posts_in_bounded_id_order(db, ledger):
    add_message(ledger, 1, 99, "普通の投稿")
    add_message(ledger, 2, 99, REQUEST)
    add_message(ledger, 3, 99, "別の普通の投稿")
    first = importing.scan_messages(ledger, db, REGISTRY, limit=2, now=1700000000)
    assert first["done"] == 2 and first["imported"] == 1 and first["last_message_id"] == 2 and first["left"] == 1
    second = importing.scan_messages(ledger, db, REGISTRY, limit=2, now=1700000001)
    assert second["done"] == 1 and second["imported"] == 0 and second["last_message_id"] == 3 and second["left"] == 0


def test_scan_imports_a_request_answer_report_sequence_only_for_a_confirmed_patient_room(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    add_message(ledger, 1, 11, REQUEST)
    add_message(ledger, 2, 11, ACCEPT)
    add_message(ledger, 3, 11, REPORT, posted_at="2028-01-04T11:00:00+09:00")
    add_message(ledger, 4, 99, REQUEST)  # no human-confirmed room link: preserved but never guessed from the name
    outcome = importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    assert outcome == {"done": 4, "imported": 4, "unlinked": 1, "relinked": 0, "last_message_id": 4, "left": 0}
    cases = cooperation.list_cases(db, patient_id=row["patient_id"])
    assert len(cases) == 1
    case = cases[0]
    assert case["status"] == "reported" and case["reason"] == "基幹薬局が休日で対応できないため"
    assert case["visitor_name"] == "合成 次郎" and case["settlement_month"] == "2028-01"
    events = cooperation.events_for_case(db, case["case_id"])
    assert [event["template_no"] for event in events] == [2, 3, 4]
    assert all(event["match_state"] == "linked" for event in events)
    unlinked = db.execute("SELECT * FROM pharmacy_cooperation_events WHERE match_state='unlinked'").fetchone()
    assert unlinked["message_id"] == 4 and unlinked["patient_id"] is None and unlinked["case_id"] is None
    waiting = pharmacy_api.read(db, "cooperation/events/unlinked", {})
    assert waiting["items"][0]["message_id"] == 4 and "body_text" not in waiting["items"][0]
    assert "合成 花子" in waiting["items"][0]["body_excerpt"]
    again = importing.scan_messages(ledger, db, REGISTRY, now=1700000001)
    assert again["done"] == 0 and db.execute("SELECT COUNT(*) FROM pharmacy_cooperation_events").fetchone()[0] == 4
    systems = db.execute("SELECT COUNT(*) FROM audit_events WHERE system_code='pharmacy.cooperation_import'").fetchone()[0]
    assert systems >= 6


def test_settlement_confirmation_is_kept_out_of_the_patient_linking_queue(db, ledger):
    add_message(ledger, 1, 77, "1月分の代行案件について\n合計 0件\nこの内容で請求書を発行します（支払期限: 翌月15日）。")
    outcome = importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    assert outcome["imported"] == 1 and outcome["unlinked"] == 0
    row = db.execute("SELECT match_state FROM pharmacy_cooperation_events").fetchone()
    assert row["match_state"] == "not_patient"
    assert pharmacy_api.read(db, "cooperation/events/unlinked", {})["items"] == []


def test_scan_checkpoint_processes_limited_batches_without_repeating(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    add_message(ledger, 1, 11, REQUEST)
    add_message(ledger, 2, 11, ACCEPT)
    first = importing.scan_messages(ledger, db, REGISTRY, limit=1, now=1700000000)
    second = importing.scan_messages(ledger, db, REGISTRY, limit=1, now=1700000001)
    assert (first["done"], first["left"], second["done"], second["left"]) == (1, 1, 1, 0)
    case = cooperation.list_cases(db, patient_id=row["patient_id"])[0]
    assert case["status"] == "accepted"
    assert [event["template_no"] for event in cooperation.events_for_case(db, case["case_id"])] == [2, 3]


def test_urgent_template_without_an_open_case_stays_visible_on_the_patient(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    add_message(ledger, 1, 11, "急変・異常のご連絡\n患者: 合成 花子 様\n発生・発見日時: 1月4日 8時\n\n■ 状況\n合成の状況")
    importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    events = pharmacy_api.read(db, "cooperation/events", {"patient": str(row["patient_id"])})["items"]
    assert len(events) == 1 and events[0]["event_kind"] == "urgent" and events[0]["case_id"] is None
    assert cooperation.list_cases(db, patient_id=row["patient_id"]) == []


def test_unedited_availability_alternatives_do_not_mark_a_case_declined(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    add_message(ledger, 1, 11, REQUEST)
    add_message(ledger, 2, 11, ACCEPT.replace("対応できます\n", "対応できます／対応できません\n", 1))
    importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    case = cooperation.list_cases(db, patient_id=row["patient_id"])[0]
    assert case["status"] == "requested"
    assert [event["template_no"] for event in cooperation.events_for_case(db, case["case_id"])] == [2, 3]


def test_reposted_identical_request_and_report_do_not_create_duplicate_cases(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    add_message(ledger, 1, 11, REQUEST)
    add_message(ledger, 2, 11, REQUEST, posted_at="2028-01-03T10:05:00+09:00")
    add_message(ledger, 3, 11, REPORT, posted_at="2028-01-04T11:00:00+09:00")
    add_message(ledger, 4, 11, REPORT, posted_at="2028-01-04T11:05:00+09:00")
    importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    cases = cooperation.list_cases(db, patient_id=row["patient_id"])
    assert len(cases) == 1 and cases[0]["status"] == "reported"
    assert [event["message_id"] for event in cooperation.events_for_case(db, cases[0]["case_id"])] == [1, 2, 3, 4]


def test_scan_uses_the_timestamp_when_the_ledger_posted_at_is_blank(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    add_message(ledger, 1, 11, REQUEST, posted_at=None)
    importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    case = cooperation.list_cases(db, patient_id=row["patient_id"])[0]
    event = cooperation.events_for_case(db, case["case_id"])[0]
    assert case["requested_at"].endswith("+09:00") and event["posted_at"] == case["requested_at"]


def test_an_identical_resend_does_not_open_a_second_concurrent_case(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    add_message(ledger, 1, 11, REQUEST, posted_at="2028-01-03T10:00:00+09:00")
    add_message(ledger, 2, 11, REQUEST, posted_at="2028-01-04T10:00:00+09:00")
    importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    cases = cooperation.list_cases(db, patient_id=row["patient_id"])
    assert len(cases) == 1 and len(cooperation.events_for_case(db, cases[0]["case_id"])) == 2


def test_reports_for_different_visit_times_remain_separate_cases(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    first = REPORT
    second = REPORT.replace("1月4日 10時", "1月5日 10時")
    add_message(ledger, 1, 11, first, posted_at="2028-01-04T11:00:00+09:00")
    add_message(ledger, 2, 11, first, posted_at="2028-01-04T11:05:00+09:00")
    add_message(ledger, 3, 11, second, posted_at="2028-01-05T11:00:00+09:00")
    importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    cases = cooperation.list_cases(db, patient_id=row["patient_id"])
    assert len(cases) == 2 and {case["planned_visit_at"] for case in cases} == {"1月4日 10時", "1月5日 10時"}


def test_events_waiting_in_an_unlinked_room_are_applied_after_the_human_link(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    add_message(ledger, 1, 11, REQUEST)
    add_message(ledger, 2, 11, ACCEPT)
    first = importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    assert first["unlinked"] == 2 and cooperation.list_cases(db, patient_id=row["patient_id"]) == []
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    # Even when no newer MCS post exists, the next derive pass revisits events waiting for this manual link.
    second = importing.scan_messages(ledger, db, REGISTRY, now=1700000001)
    assert second["done"] == 0 and second["relinked"] == 2
    case = cooperation.list_cases(db, patient_id=row["patient_id"])[0]
    assert case["status"] == "accepted"
    events = cooperation.events_for_case(db, case["case_id"])
    assert [event["template_no"] for event in events] == [2, 3]
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE pharmacy_cooperation_events SET body_text='edited' WHERE message_id=1")


def test_derive_stage_scans_an_initialized_homecare_ledger(db, ledger, tmp_path, monkeypatch):
    import run_derive
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    db.close()
    # Move the fixture's initialized ledger into the temporary MCS root the derive stage will open.
    target = homecare_store.default_path(tmp_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target != tmp_path / "homecare.db":
        target.write_bytes((tmp_path / "homecare.db").read_bytes())
    add_message(ledger, 1, 11, REQUEST)
    monkeypatch.setattr(run_derive, "HOME", str(tmp_path))
    path, names, skipped = run_derive._homecare_cooperation_target({"homecare": {"modules": ["pharmacy"]}})
    assert skipped is None and path == homecare_store.default_path(tmp_path) and names == ("pharmacy",)
    outcome = run_derive._derive_homecare_cooperation(
        SimpleNamespace(db=ledger), {"homecare": {"modules": ["pharmacy"]}}, time.monotonic() + 30,
        homecare_store.default_path(tmp_path), ("pharmacy",))
    assert outcome["imported"] == 1 and outcome["unlinked"] == 0


def test_copy_ready_templates_and_api_routes_keep_personal_review_before_mcs(db):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"], name="合成 利用")
    enrollment = cooperation.save_enrollment(db, {"patient_id": row["patient_id"], "patient_explained": True},
                                             actor=actor["staff_id"])
    case = cooperation.create_case(db, {"patient_id": row["patient_id"], "reason": "合成の理由",
                                        "request_details": "合成の依頼"}, actor=actor["staff_id"])
    text = templates.render(db, "request", patient_id=row["patient_id"], case_id=case["case_id"])
    assert "合成 利用 様" in text and "合成の理由" in text and "対応可否のご回答" in text
    read = pharmacy_api.read(db, "cooperation/template", {"kind": "request", "patient": str(row["patient_id"]),
                                                         "case": str(case["case_id"])})
    assert read["label"] == "緊急代行のお願い" and "合成の依頼" in read["text"]
    write = pharmacy_api.write(db, "cooperation/enrollment.save", {"values": {"patient_id": row["patient_id"],
                                                                              "professions_explained": True},
                                                                  "expected_version": enrollment["version"]},
                               actor=actor["staff_id"])
    assert write["record"]["professions_explained"] == 1 and write["record"]["patient_explained"] == 1
    detail = homecare_api.read(db, "pharmacy/cooperation/case", {"id": str(case["case_id"])}, registry=REGISTRY,
                               mcs_patients=lambda: [])
    assert detail["record"]["case_id"] == case["case_id"] and detail["events"] == []
    with pytest.raises(ValueError, match="bad_request"):
        pharmacy_api.read(db, "cooperation/template", {"kind": "unknown", "patient": str(row["patient_id"])})


def test_plan_share_updates_the_start_checklist_without_guessing_the_contract_date(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    add_message(ledger, 1, 11, """患者: 合成 花子 様

■ 開始手続きの完了状況
・患者との契約: 済
・患者・家族への説明と事前同意: 済
・関係職種への説明: 済
・初回交付文書（連絡先・緊急時注意事項）: 交付済

■ 薬学的管理指導計画
訪問頻度: 週1回
""")
    outcome = importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    assert outcome["imported"] == 1
    enrollment = cooperation.enrollment_of(db, row["patient_id"])
    assert enrollment["status"] == "active" and enrollment["contracted"] == 1
    assert enrollment["contracted_on"] is None


def test_generated_settlement_confirmation_is_recognized_by_the_importer(db):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    case = cooperation.create_case(db, {"patient_id": row["patient_id"], "status": "reported",
                                        "reported_at": "2028-01-04T11:00:00+09:00", "base_amount": 1000},
                                   actor=actor["staff_id"])
    text = templates.render(db, "settlement", patient_id=None, month="2028-01")
    parsed = importing.parse_message(text)
    assert parsed["event_kind"] == "settlement_confirmation" and parsed["month_number"] == 1 and parsed["case_count"] == 1
    assert str(case["case_id"]) in text

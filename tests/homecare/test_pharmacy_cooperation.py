"""Synthetic-only cooperative-pharmacy records, template import, settlement and API routes."""
import dataclasses
import shutil
import sqlite3
import time
from types import SimpleNamespace

import pytest

import homecare_api
import homecare_catalog
import homecare_links as links
import homecare_modules
import homecare_records as records
import homecare_store
import pharmacy_api
import pharmacy_cooperation as cooperation
import pharmacy_cooperation_import as importing
import pharmacy_cooperation_templates as templates
import pharmacy_module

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
    connection.execute("CREATE TABLE messages(message_id INTEGER PRIMARY KEY,project_id INTEGER,parent_id INTEGER,sender_name TEXT,"
                       "organization TEXT,posted_at TEXT,posted_at_ts INTEGER,body_text TEXT,body_state TEXT)")
    yield connection
    connection.close()


def pharmacist(db):
    return records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                          actor=None, registry=REGISTRY)


def patient(db, actor, name="合成 花子"):
    return records.create(db, "patient", {"name": name, "kana": "ゴウセイ ハナコ", "phone": "000-0000-0000"},
                          actor=actor, registry=REGISTRY)


def add_message(ledger, message_id, project_id, body, posted_at="2028-01-03T10:00:00+09:00",
                *, parent_id=None, body_state="full"):
    ledger.execute("INSERT INTO messages(message_id,project_id,parent_id,sender_name,organization,posted_at,posted_at_ts,body_text,body_state) "
                   "VALUES(?,?,?,?,?,?,?,?,?)",
                   (message_id, project_id, parent_id, "合成 送信者", "合成薬局", posted_at, time.time(), body, body_state))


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
        7: "【1月分 代行案件の照合】\n合計 1件（うち算定できない対応 0件）",
        8: "【当薬局へ直接ご連絡がありました】\n患者: 合成 花子 様（管理番号: A001）",
        9: "【連携終了のお知らせ】\n患者: 合成 花子 様（管理番号: A001）",
    }
    assert [(importing.classify(body)) for body in examples.values()] == [
        (1, "plan_share"), (2, "request"), (3, "availability"), (4, "report"),
        (5, "plan_change"), (6, "urgent"), (7, "settlement_confirmation"), (8, "direct_contact"), (9, "termination")]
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
    assert outcome == {"done": 4, "imported": 4, "unlinked": 1, "relinked": 0, "pending": 0, "last_message_id": 4, "left": 0}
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
    assert read["label"] == "代行のお願い" and "合成の依頼" in read["text"]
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


def test_generated_settlement_confirmation_is_recognized_by_the_importer_and_uses_only_management_numbers(db):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    cooperation.save_profile(db, {"patient_id": row["patient_id"], "management_no": "A001"}, actor=actor["staff_id"])
    cooperation.create_case(db, {"patient_id": row["patient_id"], "status": "reported",
                                 "reported_at": "2028-01-04T11:00:00+09:00", "base_amount": 1000},
                            actor=actor["staff_id"])
    text = templates.render(db, "settlement", patient_id=None, month="2028-01")
    parsed = importing.parse_message(text)
    assert parsed["event_kind"] == "settlement_confirmation" and parsed["month_number"] == 1 and parsed["case_count"] == 1
    assert "管理番号A001" in text and "合成 花子" not in text and "生年月日" not in text


def test_latest_plan_share_populates_the_profile_and_core_patient_blanks_only_after_confirmation(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    add_message(ledger, 1, 11, """【患者登録のお願い】
患者: 合成 花子 様（生年月日: 1930年1月1日）
住所: 北九州市八幡西区合成町1-2-3
保険区分: 介護保険（要介護度: 要介護2）
主治医: 合成 一郎（医療機関: 合成医院）
主治医の夜間・休日の連絡方法: 合成医院の時間外電話
関係職種: 訪問看護 合成訪問看護／ケアマネジャー 合成 ケア／その他 なし

■ 開始手続きの完了状況
・患者との契約: 済（1月2日）
・患者・家族への説明と事前同意（代行訪問・MCS共有）: 済
・関係職種への説明: 済（説明した職種: 訪問看護）
・初回交付文書（連絡先・緊急時注意事項）: 交付済（1月2日）

■ 薬学的管理指導計画
週1回の服薬確認を行う
訪問頻度: 週1回
服薬管理で特に注意する点: 朝薬の飲み忘れ

■ 注意事項
・アレルギー／副作用歴: ペニクリン
・末期の悪性腫瘍／注射による麻薬投与: あり
・医療用麻薬: あり（注意点: 増量時は眠気確認）
・PCAポンプ等: なし
・訪問時の注意（感染症対策、家族の状況、鍵・駐車場所等）: インターホンで連絡

ご確認のうえ、管理番号をお知らせください。""")
    outcome = importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    assert outcome["imported"] == 1
    profile = cooperation.profile_of(db, row["patient_id"])
    assert profile["shared_address"] == "北九州市八幡西区合成町1-2-3"
    assert profile["insurance_type"] == "care" and profile["care_level"] == "要介護2"
    assert profile["primary_doctor_after_hours"] == "合成医院の時間外電話"
    assert profile["terminal_cancer_or_injectable_narcotics"] == 1
    assert profile["medical_narcotics"] == 1 and profile["pca"] == 0
    enrollment = cooperation.enrollment_of(db, row["patient_id"])
    assert enrollment["status"] == "active" and enrollment["professions_explained"] == 1
    assert enrollment["contracted_on"] == "2028-01-02" and enrollment["initial_document_delivered_on"] == "2028-01-02"
    assert enrollment["professions_explained_detail"] == "訪問看護"
    assert records.get(db, "patient", row["patient_id"])["address"] == ""
    proposals = cooperation.patient_blank_proposals(db, row["patient_id"])
    assert [item["field"] for item in proposals] == ["address", "caution_note"]
    applied = cooperation.apply_profile_to_patient(db, row["patient_id"], expected_version=row["version"],
                                                   expected_profile_version=profile["version"],
                                                   actor=actor["staff_id"])
    assert applied["address"] == "北九州市八幡西区合成町1-2-3" and applied["caution_note"] == "インターホンで連絡"


def test_a_stale_profile_or_patient_version_blocks_the_blank_fill(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    cooperation.save_profile(db, {"patient_id": row["patient_id"], "shared_address": "合成市1-1-1",
                                  "visit_caution": "合成の注意"}, actor=actor["staff_id"])
    profile = cooperation.profile_of(db, row["patient_id"])
    shown_patient = records.get(db, "patient", row["patient_id"])
    # a newer shared profile arrives after the screen was read
    cooperation.save_profile(db, {"patient_id": row["patient_id"], "shared_address": "合成市9-9-9",
                                  "visit_caution": "合成の注意"}, actor=actor["staff_id"],
                             expected_version=profile["version"])
    with pytest.raises(homecare_store.Conflict, match="version_conflict"):
        cooperation.apply_profile_to_patient(db, row["patient_id"], expected_version=shown_patient["version"],
                                             expected_profile_version=profile["version"], actor=actor["staff_id"])
    current = cooperation.profile_of(db, row["patient_id"])
    with pytest.raises(homecare_store.Conflict, match="version_conflict"):
        cooperation.apply_profile_to_patient(db, row["patient_id"], expected_version=shown_patient["version"] + 99,
                                             expected_profile_version=current["version"], actor=actor["staff_id"])
    with pytest.raises(homecare_store.Conflict, match="version_conflict"):
        cooperation.apply_profile_to_patient(db, row["patient_id"], expected_version=shown_patient["version"],
                                             expected_profile_version=None, actor=actor["staff_id"])
    # none of the refused attempts wrote anything
    assert records.get(db, "patient", row["patient_id"])["address"] == ""
    applied = cooperation.apply_profile_to_patient(db, row["patient_id"], expected_version=shown_patient["version"],
                                                   expected_profile_version=current["version"], actor=actor["staff_id"])
    assert applied["address"] == "合成市9-9-9"


def test_unedited_latest_template_choices_remain_unknown_and_do_not_enter_the_profile(db):
    parsed = importing.parse_message("""【患者登録のお願い】
患者: 合成 花子 様（生年月日: ＿＿年＿月＿日）
住所: ＿＿＿＿
保険区分: 医療保険／介護保険（要介護度: ＿＿）
主治医: ＿＿＿＿（医療機関: ＿＿＿＿）
主治医の夜間・休日の連絡方法: ＿＿＿＿
関係職種: 訪問看護 ＿＿＿＿／ケアマネジャー ＿＿＿＿／その他 ＿＿＿＿

■ 開始手続きの完了状況
・患者との契約: 済（＿月＿日）
・患者・家族への説明と事前同意（代行訪問・MCS共有）: 済
・関係職種への説明: 済（説明した職種: ＿＿＿＿）
・初回交付文書（連絡先・緊急時注意事項）: 交付済（＿月＿日）

■ 薬学的管理指導計画
（計画の要点、またはファイルを添付）
訪問頻度: ＿＿＿＿
服薬管理で特に注意する点: ＿＿＿＿

■ 注意事項
・アレルギー／副作用歴: ＿＿＿＿
・末期の悪性腫瘍／注射による麻薬投与: あり／なし
・医療用麻薬: あり／なし（注意点: ＿＿＿＿）
・PCAポンプ等: あり／なし
・訪問時の注意（感染症対策、家族の状況、鍵・駐車場所等）: ＿＿＿＿""")
    assert parsed["insurance_type"] == "unknown"
    assert parsed["terminal_cancer_or_injectable_narcotics"] is None
    assert parsed["medical_narcotics"] is None and parsed["pca"] is None
    assert parsed["shared_address"] == "" and parsed["primary_doctor_name"] == ""


def test_direct_contact_import_is_structured_deduplicated_and_copyable(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    body = """【当薬局へ直接ご連絡がありました】
患者: 合成 花子 様（管理番号: A001）
受付: 1月4日 9時30分（受けた者: 合成 次郎）
連絡してきた方: 家族（息子）

■ 用件
食欲低下がある

■ 貴局への連絡
9時40分に電話しましたが、つながりませんでした

■ 当薬局の対応
主治医へ連絡するよう案内

至急、ご確認をお願いいたします。"""
    add_message(ledger, 1, 11, body)
    add_message(ledger, 2, 11, body, posted_at="2028-01-04T09:50:00+09:00")
    outcome = importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    assert outcome["imported"] == 2
    contacts = cooperation.list_contacts(db, patient_id=row["patient_id"])
    assert len(contacts) == 1
    contact = contacts[0]
    assert contact["caller_kind"] == "family" and contact["response_kind"] == "doctor_guidance"
    assert contact["subject"] == "食欲低下がある"
    profile = cooperation.profile_of(db, row["patient_id"])
    assert profile["management_no"] == "A001"
    text = templates.render(db, "direct_contact", patient_id=row["patient_id"], contact_id=contact["contact_id"])
    assert "【当薬局へ直接ご連絡がありました】" in text and "家族" in text
    read = pharmacy_api.read(db, "cooperation/contacts", {"patient": str(row["patient_id"])})
    assert len(read["items"]) == 1


def test_termination_import_ends_enrollment_and_blocks_later_requests(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    cooperation.save_enrollment(db, {"patient_id": row["patient_id"], "status": "active"}, actor=actor["staff_id"])
    add_message(ledger, 1, 11, """【連携終了のお知らせ】
患者: 合成 花子 様（管理番号: A001）
終了日: 1月3日
理由: 入院（長期）

本日をもって登録の解除をお願いします。""")
    add_message(ledger, 2, 11, REQUEST)
    outcome = importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    assert outcome["imported"] == 2
    enrollment = cooperation.enrollment_of(db, row["patient_id"])
    assert enrollment["status"] == "ended" and enrollment["ended_on"] == "2028-01-03"
    assert cooperation.list_cases(db, patient_id=row["patient_id"]) == []
    with pytest.raises(ValueError, match="bad_request"):
        cooperation.create_case(db, {"patient_id": row["patient_id"], "reason": "終了後"}, actor=actor["staff_id"])


def test_profile_contact_incident_and_performance_api_roundtrip(db):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    cooperation.save_enrollment(db, {"patient_id": row["patient_id"], "status": "active"}, actor=actor["staff_id"])
    profile = cooperation.save_profile(db, {"patient_id": row["patient_id"], "management_no": "A001", "insurance_type": "medical",
                                            "primary_doctor_name": "合成 一郎", "primary_doctor_after_hours": "時間外電話",
                                            "visit_frequency": "週1回", "medication_management_note": "朝薬",
                                            "allergy_side_effect": "なし"}, actor=actor["staff_id"])
    assert cooperation.missing_profile_items(profile) == []
    cooperation.save_contact(db, {"patient_id": row["patient_id"], "received_at": "1月4日 9時",
                                            "caller_kind": "patient", "subject": "頭痛", "response_kind": "advice"},
                                       actor=actor["staff_id"])
    incident = cooperation.save_incident(db, {"patient_id": row["patient_id"], "incident_kind": "near_miss",
                                              "occurred_at": "1月4日 10時", "scene": "mcs",
                                              "summary": "合成 花子の文面として確認"},
                                         actor=actor["staff_id"])
    month = time.strftime("%Y-%m")
    requested_at = time.strftime("%Y-%m-04T09:00:00+09:00")
    reported_at = time.strftime("%Y-%m-04T11:00:00+09:00")
    cooperation.create_case(db, {"patient_id": row["patient_id"], "status": "reported", "requested_at": requested_at,
                                 "reported_at": reported_at, "service_category": "emergency_1",
                                 "time_band": "night", "physician_requested": True, "physician_name": "合成",
                                 "base_amount": 5000}, actor=actor["staff_id"])
    profile_read = pharmacy_api.read(db, "cooperation/profile", {"patient": str(row["patient_id"])})
    assert profile_read["record"]["management_no"] == "A001" and profile_read["missing"] == []
    incident_text = cooperation.incident_report_text(db, incident["incident_id"])
    assert "患者（管理番号）: A001" in incident_text and "合成 花子" not in incident_text and "A001の文面として確認" in incident_text
    report = cooperation.performance_report(db, month, months=1)
    assert report["request_count"] == 1 and report["category_counts"]["emergency_1"]["count"] == 1
    assert report["active_patients"] == 1 and report["medical_patients"] == 1
    assert report["time_band_counts"]["night"] == 1 and report["direct_contact_count"] == 1
    assert report["incident_counts"]["near_miss"] == 1 and report["same_day_report_rate"] == 100
    text = cooperation.performance_text(report)
    assert "合成 花子" not in text and "緊急訪問1: 1件" in text
    api_report = pharmacy_api.read(db, "cooperation/performance", {"month": month, "months": "1"})
    assert api_report["record"]["request_count"] == 1 and "緊急訪問1: 1件" in api_report["text"]
    template = pharmacy_api.read(db, "cooperation/template", {"kind": "incident_report", "incident": str(incident["incident_id"])})
    assert "ヒヤリハット" in template["text"]


def test_cooperation_rows_survive_upgrade_to_profiles(tmp_path):
    folder = tmp_path / "pharmacy-0003"
    folder.mkdir()
    for source in sorted(pharmacy_module.MODULE.migrations.glob("000*.sql"))[:3]:
        shutil.copy(source, folder / source.name)
    path = tmp_path / "homecare.db"
    old_module = dataclasses.replace(pharmacy_module.MODULE, migrations=folder)
    old = homecare_store.connect(path, [homecare_modules.CORE, old_module])
    actor = pharmacist(old)
    row = patient(old, actor["staff_id"])
    now = time.time()
    old.execute("INSERT INTO pharmacy_cooperation_enrollments(patient_id,status,created_at,updated_at) VALUES(?,?,?,?)",
                (row["patient_id"], "active", now, now))
    old.execute("INSERT INTO pharmacy_cooperation_cases(patient_id,status,created_at,updated_at) VALUES(?,?,?,?)",
                (row["patient_id"], "reported", now, now))
    case_id = old.execute("SELECT case_id FROM pharmacy_cooperation_cases").fetchone()[0]
    old.execute("INSERT INTO pharmacy_cooperation_events(case_id,patient_id,project_id,message_id,template_no,event_kind,match_state,"
                "body_text,parsed_json,imported_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (case_id, row["patient_id"], 11, 501, 4, "report", "linked", "合成の報告", "{}", now))
    old.close()
    db = homecare_store.connect(path, REGISTRY.modules)
    try:
        assert db.execute("SELECT 1 FROM schema_migrations WHERE module='pharmacy' AND number=4").fetchone() is not None
        enrollment = db.execute("SELECT * FROM pharmacy_cooperation_enrollments").fetchone()
        assert enrollment["status"] == "active" and enrollment["ended_on"] is None
        case = db.execute("SELECT * FROM pharmacy_cooperation_cases").fetchone()
        assert case["status"] == "reported" and case["service_category"] == "unknown"
        event = db.execute("SELECT * FROM pharmacy_cooperation_events WHERE message_id=501").fetchone()
        assert event["template_no"] == 4 and event["body_text"] == "合成の報告"
        db.execute("INSERT INTO pharmacy_cooperation_events(patient_id,project_id,message_id,template_no,event_kind,match_state,"
                   "body_text,parsed_json,imported_at) VALUES(?,?,?,?,?,?,?,?,?)",
                   (row["patient_id"], 11, 502, 8, "direct_contact", "linked", "合成の直接連絡", "{}", now))
        with pytest.raises(sqlite3.IntegrityError, match="append_only"):
            db.execute("UPDATE pharmacy_cooperation_events SET body_text='書換え' WHERE message_id=501")
    finally:
        db.close()


def test_generated_latest_templates_remain_recognizable_and_do_not_mix_patients(db):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    other = patient(db, actor["staff_id"], name="合成 別人")
    cooperation.save_enrollment(db, {"patient_id": row["patient_id"], "status": "active", "contracted": True,
                                     "patient_explained": True, "professions_explained": True,
                                     "initial_document_delivered": True}, actor=actor["staff_id"])
    cooperation.save_profile(db, {"patient_id": row["patient_id"], "management_no": "A001", "insurance_type": "medical",
                                  "primary_doctor_name": "合成 一郎", "primary_doctor_after_hours": "時間外電話",
                                  "visit_frequency": "週1回", "medication_management_note": "朝薬",
                                  "allergy_side_effect": "なし"}, actor=actor["staff_id"])
    case = cooperation.create_case(db, {"patient_id": row["patient_id"], "reason": "合成の理由", "service_category": "emergency_1",
                                        "physician_requested": True, "physician_name": "合成", "physician_requested_at": "9時30分"},
                                   actor=actor["staff_id"])
    contact = cooperation.save_contact(db, {"patient_id": row["patient_id"], "caller_kind": "family", "subject": "相談",
                                            "response_kind": "advice"}, actor=actor["staff_id"])
    for kind, kwargs in (("plan_share", {}), ("request", {"case_id": case["case_id"]}),
                         ("availability", {"case_id": case["case_id"]}), ("report", {"case_id": case["case_id"]}),
                         ("plan_change", {}), ("urgent", {}), ("direct_contact", {"contact_id": contact["contact_id"]}),
                         ("termination", {})):
        text = templates.render(db, kind, patient_id=row["patient_id"], **kwargs)
        assert importing.parse_message(text) is not None, kind
    request = importing.parse_message(templates.render(db, "request", patient_id=row["patient_id"], case_id=case["case_id"]))
    assert request["physician_requested"] is True and request["physician_name"] == "合成"
    with pytest.raises(ValueError, match="bad_request"):
        templates.render(db, "request", patient_id=other["patient_id"], case_id=case["case_id"])
    with pytest.raises(ValueError, match="bad_request"):
        templates.render(db, "direct_contact", patient_id=other["patient_id"], contact_id=contact["contact_id"])


def test_emergency_and_time_band_classification_are_validated(db):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    with pytest.raises(records.InvalidFields) as error:
        cooperation.create_case(db, {"patient_id": row["patient_id"], "service_category": "emergency_1"},
                                actor=actor["staff_id"])
    assert {"physician_requested", "physician_name"} <= set(error.value.fields)
    with pytest.raises(records.InvalidFields) as error:
        cooperation.create_case(db, {"patient_id": row["patient_id"], "service_category": "regular_medical_1",
                                     "time_band": "night"}, actor=actor["staff_id"])
    assert "time_band" in error.value.fields
    valid = cooperation.create_case(db, {"patient_id": row["patient_id"], "service_category": "emergency_1", "time_band": "night",
                                         "physician_requested": True, "physician_name": "合成"},
                                    actor=actor["staff_id"])
    assert valid["suggested_base_amount"] == 9000


def test_unedited_direct_contact_choices_remain_unknown():
    parsed = importing.parse_message("""【当薬局へ直接ご連絡がありました】
患者: 合成 花子 様（管理番号: A001）
受付: ＿月＿日 ＿時＿分（受けた者: ＿＿＿＿）
連絡してきた方: 本人／家族（＿＿）／訪問看護／医師／その他

■ 用件
＿＿＿＿

■ 貴局への連絡
＿時＿分に電話しましたが、つながりませんでした／＿＿様と話しました

■ 当薬局の対応
助言のみ／主治医へ連絡するよう案内／代行訪問を実施（報告はテンプレート4で送ります）／その他""")
    assert parsed["caller_kind"] == "unknown" and parsed["response_kind"] == "unknown"
    assert parsed["received_at"] == "" and parsed["receiver_name"] == ""


def test_unedited_request_physician_choice_remains_unknown():
    parsed = importing.parse_message("""【代行のお願い】
患者: 合成 花子 様（管理番号: A001）

■ 依頼の理由（緊急その他やむを得ない事由）
状態悪化

■ お願いしたい内容
状態確認

■ 主治医の求め
あり（＿＿医師、＿時＿分に連絡あり）／なし（定期訪問の代行）

■ 希望日時
できるだけ早く""")
    assert parsed["physician_requested"] is None and parsed["physician_name"] == ""


PLAN_SHARE = """【患者登録のお願い】
患者: 合成 花子 様（生年月日: 1930年1月1日）
住所: {address}
保険区分: 医療保険

■ 開始手続きの完了状況
・患者との契約: 済
・患者・家族への説明と事前同意（代行訪問・MCS共有）: 済
・関係職種への説明: 済（説明した職種: 訪問看護）
・初回交付文書（連絡先・緊急時注意事項）: 交付済

■ 薬学的管理指導計画
{plan}
訪問頻度: 週1回
"""


def test_an_over_long_shared_value_is_clipped_and_does_not_stall_the_scan(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    add_message(ledger, 1, 11, PLAN_SHARE.format(address="合" * 300, plan="計" * 1200))
    add_message(ledger, 2, 11, REQUEST.replace("基幹薬局が休日で対応できないため", "理" * 700))
    outcome = importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    assert outcome["imported"] == 2 and outcome["unlinked"] == 0 and outcome["last_message_id"] == 2
    profile = cooperation.profile_of(db, row["patient_id"])
    assert profile["shared_address"] == "合" * 200 and profile["plan_summary"] == "計" * 1000
    assert cooperation.list_cases(db, patient_id=row["patient_id"])[0]["reason"] == "理" * 500


def test_a_post_that_cannot_be_applied_is_kept_for_review_and_the_checkpoint_advances(db, ledger, monkeypatch):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    add_message(ledger, 1, 11, PLAN_SHARE.format(address="合成町1", plan="計画"))
    add_message(ledger, 2, 11, REQUEST)
    original = importing._apply_case_event

    def failing(db_, registry, patient_id, parsed, source, now):
        if source["message_id"] == 1:
            raise records.InvalidFields(["shared_address"])
        return original(db_, registry, patient_id, parsed, source, now)

    monkeypatch.setattr(importing, "_apply_case_event", failing)
    outcome = importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    assert outcome["imported"] == 2 and outcome["unlinked"] == 1 and outcome["last_message_id"] == 2
    # None of the failed post's writes survive: the profile and enrollment it would have created are absent.
    assert cooperation.profile_of(db, row["patient_id"]) is None and cooperation.enrollment_of(db, row["patient_id"]) is None
    failed = db.execute("SELECT * FROM pharmacy_cooperation_events WHERE message_id=1").fetchone()
    assert failed["match_state"] == "unlinked" and failed["patient_id"] == row["patient_id"] and failed["case_id"] is None
    assert len(cooperation.list_cases(db, patient_id=row["patient_id"])) == 1
    assert [item["message_id"] for item in pharmacy_api.read(db, "cooperation/events/unlinked", {})["items"]] == [1]
    audits = db.execute("SELECT entity_id,after_json FROM audit_events WHERE kind='pharmacy.cooperation.event.apply_failed'").fetchall()
    assert [audit["entity_id"] for audit in audits] == [failed["event_id"]] and "InvalidFields" in audits[0]["after_json"]
    # A later tick does not retry the failed post forever.
    importing.scan_messages(ledger, db, REGISTRY, now=1700000001)
    assert db.execute("SELECT COUNT(*) FROM audit_events WHERE kind='pharmacy.cooperation.event.apply_failed'").fetchone()[0] == 1


def test_a_post_that_cannot_be_recorded_is_audited_and_skipped(db, ledger):
    add_message(ledger, 1, None, REQUEST)
    add_message(ledger, 2, 11, REQUEST)
    outcome = importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    assert outcome["imported"] == 1 and outcome["last_message_id"] == 2
    assert [row["message_id"] for row in db.execute("SELECT message_id FROM pharmacy_cooperation_events")] == [2]
    failed = db.execute("SELECT entity_id FROM audit_events WHERE kind='pharmacy.cooperation.event.import_failed'").fetchall()
    assert [row["entity_id"] for row in failed] == [1]


def test_events_in_rooms_that_stay_unlinked_do_not_starve_newly_linked_rooms(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    for message_id in range(1, importing.RELINK_LIMIT + 2):
        add_message(ledger, message_id, 99, REQUEST)
    add_message(ledger, importing.RELINK_LIMIT + 2, 11, REQUEST)
    importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    second = importing.scan_messages(ledger, db, REGISTRY, now=1700000001)
    assert second["relinked"] == 1
    assert cooperation.list_cases(db, patient_id=row["patient_id"])[0]["status"] == "requested"


def test_settlement_amount_truncates_the_yen_fraction_with_integer_arithmetic():
    assert cooperation.settlement_amount({"base_amount": 5180, "rate_percent": 133, "transport_amount": 0}) == 6889
    assert cooperation.settlement_amount({"base_amount": 5180, "rate_percent": 133, "transport_amount": 120}) == 7009


def test_unedited_request_placeholders_are_not_imported_as_the_case_text(db):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    parsed = importing.parse_message(templates.render(db, "request", patient_id=row["patient_id"]))
    assert (parsed["reason"], parsed["request_details"], parsed["needed_by"]) == ("", "", "")
    filled = importing.parse_message(REQUEST.replace("状態確認と服薬状況の確認", "（例: 服薬指導／状態確認）\n合成の確認"))
    assert filled["request_details"] == "合成の確認"


def test_report_template_leaves_the_performed_section_for_the_visitor(db):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    case = cooperation.create_case(db, {"patient_id": row["patient_id"], "request_details": "合成の依頼内容"},
                                   actor=actor["staff_id"])
    text = templates.render(db, "report", patient_id=row["patient_id"], case_id=case["case_id"])
    assert "■ 実施した内容\n＿＿＿＿\n" in text and "合成の依頼内容" not in text


def test_settlement_counts_every_case_of_the_month_and_reads_profiles_once(db):
    actor = pharmacist(db)
    first = patient(db, actor["staff_id"])
    second = patient(db, actor["staff_id"], name="合成 次郎")
    cooperation.save_profile(db, {"patient_id": first["patient_id"], "management_no": "A001"}, actor=actor["staff_id"])
    with homecare_store.transaction(db):
        for index in range(1001):
            cooperation.create_case_tx(db, {"patient_id": (first, second)[index % 2]["patient_id"], "status": "reported",
                                            "reported_at": "2028-01-04T11:00:00+09:00", "base_amount": 1000,
                                            "transport_amount": 0, "rate_percent": 100}, actor=actor["staff_id"])
    statements = []
    db.set_trace_callback(statements.append)
    try:
        month = cooperation.settlement_rows(db, "2028-01")
    finally:
        db.set_trace_callback(None)
    assert month["case_count"] == 1001 and month["settlement_total"] == 1001000
    assert sum("pharmacy_cooperation_patient_profiles" in statement for statement in statements) == 1
    assert {item["management_no"] for item in month["items"] if item["patient_id"] == first["patient_id"]} == {"A001"}
    assert {item["management_no"] for item in month["items"] if item["patient_id"] == second["patient_id"]} == {""}


def test_report_physician_blank_or_unfilled_name_is_no_request():
    # 空欄: a filler-only physician name is not evidence of a physician request
    for filler in ("＿＿", "〜〜"):
        body = REPORT + f"\n区分: 緊急訪問1（主治医の求め: {filler}医師）\n"
        parsed = importing.parse_message(body)
        assert parsed["physician_requested"] is None and parsed["physician_name"] == ""
    named = importing.parse_message(REPORT + "\n区分: 緊急訪問1（主治医の求め: 合成 太郎医師）\n")
    assert named["physician_requested"] is True and named["physician_name"] == "合成 太郎"


def test_a_label_at_end_of_line_never_captures_the_next_line():
    body = REPORT.replace("訪問日時: 1月4日 10時\n", "訪問日時:\n", 1)
    parsed = importing.parse_message(body)
    assert parsed["visit_at"] == ""




def test_a_snippet_template_waits_for_the_complete_body_behind_the_checkpoint(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    partial = REQUEST.split("■ 希望日時", 1)[0]
    add_message(ledger, 1, 11, partial, body_state="snippet")

    first = importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    assert first["last_message_id"] == 1 and first["imported"] == 0 and first["pending"] == 1
    pending = db.execute("SELECT * FROM pharmacy_cooperation_pending_messages").fetchall()
    assert [dict(item) for item in pending] == [
        {"message_id": 1, "project_id": 11, "first_seen_at": 1700000000, "last_seen_at": 1700000000}]
    assert cooperation.list_cases(db, patient_id=row["patient_id"]) == []

    ledger.execute("UPDATE messages SET body_text=?,body_state='full' WHERE message_id=1", (REQUEST,))
    second = importing.scan_messages(ledger, db, REGISTRY, now=1700000001)
    assert second["done"] == 1 and second["imported"] == 1 and second["pending"] == 0
    assert db.execute("SELECT COUNT(*) FROM pharmacy_cooperation_pending_messages").fetchone()[0] == 0
    cases = cooperation.list_cases(db, patient_id=row["patient_id"])
    assert len(cases) == 1 and cases[0]["needed_by"] == "1月4日 午前"




def test_a_complete_answer_does_not_overtake_an_incomplete_request(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    add_message(ledger, 1, 11, REQUEST.split("■ 希望日時", 1)[0], body_state="snippet")
    add_message(ledger, 2, 11, ACCEPT)

    first = importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    assert first["imported"] == 0 and first["pending"] == 2
    assert cooperation.list_cases(db, patient_id=row["patient_id"]) == []
    assert {item["message_id"] for item in db.execute("SELECT message_id FROM pharmacy_cooperation_pending_messages")} == {1, 2}

    ledger.execute("UPDATE messages SET body_text=?,body_state='full' WHERE message_id=1", (REQUEST,))
    second = importing.scan_messages(ledger, db, REGISTRY, now=1700000001)
    assert second["imported"] == 2 and second["pending"] == 0
    cases = cooperation.list_cases(db, patient_id=row["patient_id"])
    assert len(cases) == 1 and cases[0]["status"] == "accepted"
    assert db.execute("SELECT COUNT(*) FROM pharmacy_cooperation_pending_messages").fetchone()[0] == 0


def test_an_unfetched_reply_body_is_retried_after_the_reply_job_upgrades_it(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    add_message(ledger, 1, 11, "", parent_id=99, body_state="unknown")

    first = importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    assert first["imported"] == 0 and first["pending"] == 1
    ledger.execute("UPDATE messages SET body_text=?,body_state='full' WHERE message_id=1", (REQUEST,))
    second = importing.scan_messages(ledger, db, REGISTRY, now=1700000001)
    assert second["imported"] == 1
    assert len(cooperation.list_cases(db, patient_id=row["patient_id"])) == 1


def test_new_posts_queue_behind_events_still_waiting_for_relink(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    # RELINK_LIMIT prior posts plus the request, all before the room is linked
    for message_id in range(1, importing.RELINK_LIMIT + 1):
        add_message(ledger, message_id, 11, REQUEST,
                    posted_at=f"2028-01-03T10:{message_id % 60:02d}:00+09:00")
    add_message(ledger, importing.RELINK_LIMIT + 1, 11, REQUEST)
    first = importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    assert first["imported"] == importing.RELINK_LIMIT + 1
    assert cooperation.list_cases(db, patient_id=row["patient_id"]) == []
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    # the answer arrives while earlier events are still waiting: it must not overtake them
    add_message(ledger, importing.RELINK_LIMIT + 2, 11, ACCEPT)
    second = importing.scan_messages(ledger, db, REGISTRY, now=1700000001)
    assert second["relinked"] == importing.RELINK_LIMIT
    answer = db.execute("SELECT patient_id,match_state FROM pharmacy_cooperation_events WHERE message_id=?",
                        (importing.RELINK_LIMIT + 2,)).fetchone()
    assert answer["patient_id"] is None and answer["match_state"] == "unlinked"
    third = importing.scan_messages(ledger, db, REGISTRY, now=1700000002)
    assert third["relinked"] == 2
    cases = cooperation.list_cases(db, patient_id=row["patient_id"])
    assert len(cases) == 1 and cases[0]["status"] == "accepted"
    waiting = db.execute("SELECT COUNT(*) FROM pharmacy_cooperation_events "
                         "WHERE match_state='unlinked' AND patient_id IS NULL").fetchone()[0]
    assert waiting == 0


def test_a_broken_stored_event_does_not_stop_the_relink_of_later_events(db, ledger):
    actor = pharmacist(db)
    row = patient(db, actor["staff_id"])
    add_message(ledger, 1, 11, REQUEST)
    add_message(ledger, 2, 11, ACCEPT)
    importing.scan_messages(ledger, db, REGISTRY, now=1700000000)
    # one stored event is damaged beyond reading, e.g. by a partial migration experiment;
    # the append-only trigger is removed only inside this synthetic database to create it
    broken = db.execute("SELECT event_id FROM pharmacy_cooperation_events WHERE message_id=1").fetchone()
    trigger = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' "
                         "AND name='coop_events_append_only_update'").fetchone()["sql"]
    db.execute("DROP TRIGGER coop_events_append_only_update")
    db.execute("UPDATE pharmacy_cooperation_events SET parsed_json='{broken' WHERE event_id=?",
               (broken["event_id"],))
    db.execute(trigger)
    links.link(db, row["patient_id"], 11, actor=actor["staff_id"])
    outcome = importing.scan_messages(ledger, db, REGISTRY, now=1700000001)
    assert outcome["relinked"] == 1
    rows = {r["message_id"]: r for r in db.execute(
        "SELECT message_id,patient_id,match_state FROM pharmacy_cooperation_events")}
    # the broken event left the retry queue with its failure audited; the intact answer still linked
    assert rows[1]["patient_id"] == row["patient_id"] and rows[1]["match_state"] == "unlinked"
    assert rows[2]["match_state"] == "linked"
    failures = db.execute("SELECT COUNT(*) FROM audit_events WHERE kind='pharmacy.cooperation.event.apply_failed'").fetchone()[0]
    assert failures == 1
    case = cooperation.list_cases(db, patient_id=row["patient_id"])[0]
    assert case["status"] == "accepted"

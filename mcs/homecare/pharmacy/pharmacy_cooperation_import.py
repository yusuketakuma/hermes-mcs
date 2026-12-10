"""Rule-based import of the cooperative-pharmacy MCS templates into the pharmacy ledger."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone

import homecare_links
from homecare_store import system_audit, transaction
import pharmacy_cooperation as cooperation

SYSTEM_ACTOR = "pharmacy.cooperation_import"
JST = timezone(timedelta(hours=9))
SCAN_LIMIT = 200

_MARKERS = (
    "開始手続きの完了状況", "【患者登録のお願い】",
    "依頼の理由（緊急その他やむを得ない事由）", "【代行のお願い】",
    "対応できます", "対応できません", "【代行可否のご回答】",
    "薬剤服用歴への記載は完了しています", "【代行訪問のご報告】",
    "共有中の薬学的管理指導計画は更新済みです", "【変更のお知らせ】",
    "急変・異常のご連絡", "【急変・異常のご連絡】",
    "支払期限: 翌月15日", "代行案件の照合",
    "【当薬局へ直接ご連絡がありました】", "【連携終了のお知らせ】",
)


def _section(body, title):
    match = re.search(rf"■\s*{re.escape(title)}\s*\n(.*?)(?=\n■\s*|\Z)", body, re.S)
    return "" if match is None else match.group(1).strip()


def _line_value(body, label):
    match = re.search(rf"^{re.escape(label)}\s*(.+)$", body, re.M)
    return "" if match is None else match.group(1).strip()


def _first_content_line(text):
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def classify(body):
    """``(template number, event kind)`` for one of the shared MCS templates, or ``(None, None)``."""
    if not isinstance(body, str) or not body.strip():
        return None, None
    if "【当薬局へ直接ご連絡がありました】" in body:
        return 8, "direct_contact"
    if "【連携終了のお知らせ】" in body:
        return 9, "termination"
    if "急変・異常のご連絡" in body:
        return 6, "urgent"
    if "開始手続きの完了状況" in body and "薬学的管理指導計画" in body:
        return 1, "plan_share"
    if "依頼の理由（緊急その他やむを得ない事由）" in body:
        return 2, "request"
    if "■ 回答" in body and ("対応できます" in body or "対応できません" in body):
        return 3, "availability"
    if "薬剤服用歴への記載は完了しています" in body and "訪問日時" in body:
        return 4, "report"
    if "共有中の薬学的管理指導計画は更新済みです" in body:
        return 5, "plan_change"
    if "代行案件の照合" in body or ("支払期限: 翌月15日" in body and "代行案件について" in body):
        return 7, "settlement_confirmation"
    return None, None


def _yes_no_choice(text):
    """A template's なし／あり choice: ``None`` while the alternatives are still ambiguous."""
    value = (text or "").strip()
    if not value:
        return None
    first = next((line.strip() for line in value.splitlines() if line.strip()), "")
    if "／" in first:
        return None
    if first.startswith("なし"):
        return False
    if first.startswith("あり"):
        return True
    return None


def _filled(value):
    value = (value or "").strip()
    if not value or re.fullmatch(r"[＿_\s／/（）()日月時分頃:：]+", value):
        return ""
    return value


def _clean_line(body, label):
    return _filled(_line_value(body, label).lstrip("・ "))


def _management_no(body):
    match = re.search(r"管理番号\s*[:：]\s*([^）\s]+)", body)
    return _filled(match.group(1)) if match else ""


def _insurance(body):
    line = _line_value(body, "保険区分:")
    care = re.search(r"要介護度\s*[:：]\s*([^）\n]+)", line)
    care_level = _filled(care.group(1)) if care else ""
    head = line.split("（", 1)[0].strip()
    insurance = "unknown"
    if "／" not in head:
        if head.startswith("医療保険"):
            insurance = "medical"
        elif head.startswith("介護保険"):
            insurance = "care"
    return insurance, care_level


def _parse_professions(body):
    line = _line_value(body, "関係職種:")
    values = {"nursing_contact": "", "caremanager_contact": "", "other_professions_contact": ""}
    nursing = re.search(r"訪問看護\s+([^／]+)", line)
    caremanager = re.search(r"ケアマネジャー\s+([^／]+)", line)
    other = re.search(r"その他\s+(.+)$", line)
    if nursing:
        values["nursing_contact"] = _filled(nursing.group(1))
    if caremanager:
        values["caremanager_contact"] = _filled(caremanager.group(1))
    if other:
        values["other_professions_contact"] = _filled(other.group(1))
    return values


def _parse_doctor(body):
    line = _line_value(body, "主治医:")
    match = re.match(r"(.+?)（医療機関\s*[:：]\s*(.+?)）\s*$", line)
    if match:
        return _filled(match.group(1)), _filled(match.group(2))
    return _filled(line), ""


def _choice_after_label(body, label):
    return _yes_no_choice(_line_value(body, label))


def _parse_physician_request(body):
    section = _section(body, "主治医の求め")
    first = _first_content_line(section)
    if "／" in first:
        return {"physician_requested": None, "physician_name": "", "physician_requested_at": ""}
    if first.startswith("なし"):
        return {"physician_requested": False, "physician_name": "", "physician_requested_at": ""}
    if first.startswith("あり"):
        doctor = re.search(r"あり（([^、）]+)医師", first)
        at = re.search(r"医師、([^）]+)に連絡あり", first)
        return {"physician_requested": True,
                "physician_name": _filled(doctor.group(1)) if doctor else "",
                "physician_requested_at": _filled(at.group(1)) if at else ""}
    return {"physician_requested": None, "physician_name": "", "physician_requested_at": ""}


def _japanese_date(value, posted_at):
    match = re.search(r"(\d{1,2})月(\d{1,2})日", value or "")
    year = re.match(r"^(\d{4})-", posted_at or "")
    if not match or not year:
        return None
    try:
        posted_month = int((posted_at or "")[5:7])
        year_number = int(year.group(1)) - (1 if posted_month and int(match.group(1)) > posted_month else 0)
        return datetime(year_number, int(match.group(1)), int(match.group(2))).date().isoformat()
    except ValueError:
        return None


def parse_message(body):
    """The facts the template states; blank or unfilled parts stay blank rather than being guessed."""
    template_no, kind = classify(body)
    if template_no is None:
        return None
    parsed = {"template_no": template_no, "event_kind": kind, "management_no": _management_no(body)}
    if kind == "plan_share":
        parsed["checklist"] = {
            "contracted": bool(re.search(r"患者との契約:\s*済", body)),
            "patient_explained": bool(re.search(r"患者・家族への説明と事前同意(?:（代行訪問・MCS共有）)?:\s*済", body)),
            "professions_explained": bool(re.search(r"関係職種への説明:\s*済", body)),
            "initial_document_delivered": bool(re.search(r"初回交付文書（連絡先・緊急時注意事項）:\s*交付済", body)),
        }
        insurance, care_level = _insurance(body)
        doctor, institution = _parse_doctor(body)
        plan = _section(body, "薬学的管理指導計画").split("\n訪問頻度:", 1)[0].strip()
        if plan == "（計画の要点、またはファイルを添付）":
            plan = ""
        narcotics = _line_value(body, "・医療用麻薬:")
        narcotics_note = re.search(r"注意点\s*[:：]\s*([^）\n]+)", narcotics)
        contract_date = re.search(r"患者との契約:\s*済（([^）]+)）", body)
        document_date = re.search(r"初回交付文書（連絡先・緊急時注意事項）:\s*交付済（([^）]+)）", body)
        professions_detail = re.search(r"関係職種への説明:\s*済（説明した職種\s*[:：]\s*([^）]+)）", body)
        parsed.update({
            "contracted_on_text": contract_date.group(1) if contract_date else "",
            "initial_document_delivered_on_text": document_date.group(1) if document_date else "",
            "professions_explained_detail": _filled(professions_detail.group(1)) if professions_detail else "",
            "shared_address": _clean_line(body, "住所:"),
            "shared_contact": _clean_line(body, "連絡先:"),
            "emergency_contact": _clean_line(body, "緊急連絡先:"),
            "insurance_type": insurance,
            "care_level": care_level,
            "primary_doctor_name": doctor,
            "primary_doctor_institution": institution,
            "primary_doctor_after_hours": _clean_line(body, "主治医の夜間・休日の連絡方法:"),
            **_parse_professions(body),
            "visit_frequency": _clean_line(body, "訪問頻度:"),
            "plan_summary": plan,
            "medication_history_summary": _clean_line(body, "薬剤服用歴の要点:"),
            "medication_management_note": _clean_line(body, "服薬管理で特に注意する点:"),
            "allergy_side_effect": _clean_line(body, "・アレルギー／副作用歴:"),
            "interaction_note": _clean_line(body, "注意すべき相互作用:"),
            "terminal_cancer_or_injectable_narcotics": _choice_after_label(body, "・末期の悪性腫瘍／注射による麻薬投与:"),
            "medical_narcotics": _yes_no_choice(narcotics),
            "narcotics_note": _filled(narcotics_note.group(1)) if narcotics_note else "",
            "pca": _choice_after_label(body, "・PCAポンプ等:"),
            "sterile": _choice_after_label(body, "・無菌調剤:"),
            "visit_caution": _clean_line(body, "・訪問時の注意（感染症対策、家族の状況、鍵・駐車場所等）:") or
                             _clean_line(body, "・訪問時の注意（感染症対策、家族の状況等）:"),
        })
    elif kind == "request":
        parsed.update({
            "reason": _section(body, "依頼の理由（緊急その他やむを得ない事由）"),
            "request_details": _section(body, "お願いしたい内容"),
            "needed_by": "" if "／" in _first_content_line(_section(body, "希望日時")) else _section(body, "希望日時").replace("\n", " "),
            **_parse_physician_request(body),
        })
    elif kind == "availability":
        answer = _first_content_line(_section(body, "回答"))
        positive = "対応できます" in answer
        negative = "対応できません" in answer
        parsed["accepted"] = True if positive and not negative else False if negative and not positive else None
        parsed["answer"] = answer
        parsed["planned_visit_at"] = _filled(_line_value(body, "・訪問予定:").lstrip("・ "))
        parsed["visitor_name"] = _filled(re.sub(r"（薬剤師）\s*$", "", _line_value(body, "・訪問者:").lstrip("・ ")).strip())
    elif kind == "report":
        report_needed = _section(body, "医師への報告が必要な事項")
        prescription = _section(body, "処方箋を受け付けて調剤した場合")
        urgency = "unknown"
        urgency_match = re.search(r"緊急性\s*[:：]\s*([^）\n]+)", report_needed)
        urgency_value = urgency_match.group(1).strip() if urgency_match else ""
        if "／" not in urgency_value:
            if urgency_value.startswith("高"):
                urgency = "high"
            elif urgency_value.startswith("中"):
                urgency = "medium"
            elif urgency_value.startswith("低"):
                urgency = "low"
        distinction = _line_value(body, "区分:")
        service_category = "unknown"
        if "緊急訪問1" in distinction:
            service_category = "emergency_1"
        elif "緊急訪問2" in distinction:
            service_category = "emergency_2"
        physician = re.search(r"主治医の求め\s*[:：]\s*([^（）]+)医師", distinction)
        parsed.update({
            "visit_at": _filled(_line_value(body, "訪問日時:")),
            "visitor_name": _filled(re.sub(r"（八幡薬剤師会薬局）\s*$", "", _line_value(body, "訪問者:")).strip()),
            "service_category": service_category,
            "physician_requested": True if physician else None,
            "physician_name": _filled(physician.group(1)) if physician else "",
            "performed": _section(body, "実施した内容"),
            "patient_state": _section(body, "患者の状態"),
            "doctor_report_needed": _yes_no_choice(report_needed),
            "doctor_report": report_needed,
            "urgency": urgency,
            "prescription_accepted": _yes_no_choice(prescription),
            "handover": _section(body, "次回への申し送り"),
        })
    elif kind == "plan_change":
        parsed["change"] = _section(body, "変更の内容")
    elif kind == "urgent":
        parsed.update({"situation": _section(body, "状況"), "action_taken": _section(body, "すでに行った対応"),
                       "request": _section(body, "お願いしたいこと"), "occurred_at": _filled(_line_value(body, "発生・発見日時:"))})
    elif kind == "settlement_confirmation":
        month = re.search(r"(?:【|^)(\d{1,2})月分\s+代行案件の照合", body) or re.search(r"(\d{1,2})月分の代行案件について", body)
        parsed["month_number"] = int(month.group(1)) if month else None
        count = re.search(r"合計\s*(\d+)件", body)
        parsed["case_count"] = int(count.group(1)) if count else None
        nonbillable = re.search(r"算定できない対応\s*(\d+)件", body)
        parsed["nonbillable_count"] = int(nonbillable.group(1)) if nonbillable else None
    elif kind == "direct_contact":
        received = _line_value(body, "受付:")
        received_match = re.match(r"(.+?)（受けた者\s*[:：]\s*(.+?)）\s*$", received)
        caller = _line_value(body, "連絡してきた方:")
        caller_kind = "unknown" if "／" in caller else "other"
        if caller_kind == "other":
            for prefix, code in (("本人", "patient"), ("家族", "family"), ("訪問看護", "nursing"), ("医師", "doctor")):
                if caller.startswith(prefix):
                    caller_kind = code
                    break
        response = _section(body, "当薬局の対応").split("\n\n至急", 1)[0]
        response_first = _first_content_line(response)
        response_kind = "unknown" if "／" in response_first else "other"
        if response_kind == "other":
            if response_first.startswith("助言のみ"):
                response_kind = "advice"
            elif response_first.startswith("主治医へ連絡するよう案内"):
                response_kind = "doctor_guidance"
            elif response_first.startswith("代行訪問を実施"):
                response_kind = "substitute_visit"
        parsed.update({
            "received_at": _filled(received_match.group(1)) if received_match else _filled(received),
            "receiver_name": _filled(received_match.group(2)) if received_match else "",
            "caller_kind": caller_kind,
            "caller_detail": _filled(caller),
            "subject": _section(body, "用件"),
            "core_contact_result": _section(body, "貴局への連絡"),
            "response_kind": response_kind,
            "response_detail": response,
        })
    elif kind == "termination":
        end_reason = _filled(_line_value(body, "理由:"))
        parsed.update({"ended_on_text": _line_value(body, "終了日:"), "end_reason": "" if "／" in end_reason else end_reason})
    return parsed


def _message_posted_at(row):
    if row["posted_at"]:
        return row["posted_at"]
    if type(row["posted_at_ts"]) in (int, float):
        return datetime.fromtimestamp(row["posted_at_ts"], JST).isoformat(timespec="seconds")
    return ""


def _linked_patient(db, project_id):
    return homecare_links.patient_of(db, project_id)


def _insert_event(db, row, parsed, patient_id, case_id, now):
    cursor = db.execute(
        "INSERT INTO pharmacy_cooperation_events(case_id,patient_id,project_id,message_id,template_no,event_kind,"
        "match_state,sender_name,organization,posted_at,posted_at_ts,body_text,parsed_json,imported_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (case_id, patient_id, row["project_id"], row["message_id"], parsed["template_no"], parsed["event_kind"],
         "not_patient" if parsed["event_kind"] == "settlement_confirmation" else "linked" if patient_id is not None else "unlinked",
         row["sender_name"] or "", row["organization"] or "",
         _message_posted_at(row), row["posted_at_ts"], row["body_text"],
         json.dumps(parsed, ensure_ascii=False, sort_keys=True), now))
    return cursor.lastrowid


def _enrollment_row(db, patient_id):
    row = db.execute("SELECT * FROM pharmacy_cooperation_enrollments WHERE patient_id=?", (patient_id,)).fetchone()
    return None if row is None else dict(row)


def _apply_plan_share(db, registry, patient_id, parsed, source, now):
    checklist = parsed.get("checklist") or {}
    complete = all(checklist.get(key) for key in
                   ("contracted", "patient_explained", "professions_explained", "initial_document_delivered"))
    before = _enrollment_row(db, patient_id)
    if before is None:
        contracted_on = _japanese_date(parsed.get("contracted_on_text"), source.get("posted_at") or "")
        delivered_on = _japanese_date(parsed.get("initial_document_delivered_on_text"), source.get("posted_at") or "")
        enrollment_id = db.execute(
            "INSERT INTO pharmacy_cooperation_enrollments(patient_id,status,contracted,contracted_on,patient_explained,"
            "professions_explained,initial_document_delivered,initial_document_delivered_on,professions_explained_detail,"
            "backup_pharmacy_name,note,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (patient_id, "active" if complete else "preparing", int(bool(checklist.get("contracted"))), contracted_on,
             int(bool(checklist.get("patient_explained"))), int(bool(checklist.get("professions_explained"))),
             int(bool(checklist.get("initial_document_delivered"))), delivered_on,
             (parsed.get("professions_explained_detail") or "")[:200], "八幡薬剤師会薬局", "MCSの共有から取り込み", now, now)).lastrowid
        after = _enrollment_row(db, patient_id)
        system_audit(db, registry, SYSTEM_ACTOR, "pharmacy.cooperation.enrollment.create", enrollment_id,
                     None, after, source=source)
        return
    changes = {}
    for field in ("contracted", "patient_explained", "professions_explained", "initial_document_delivered"):
        if checklist.get(field) and not before[field]:
            changes[field] = 1
    contracted_on = _japanese_date(parsed.get("contracted_on_text"), source.get("posted_at") or "")
    delivered_on = _japanese_date(parsed.get("initial_document_delivered_on_text"), source.get("posted_at") or "")
    if contracted_on and not before["contracted_on"]:
        changes["contracted_on"] = contracted_on
    if delivered_on and not before["initial_document_delivered_on"]:
        changes["initial_document_delivered_on"] = delivered_on
    if parsed.get("professions_explained_detail") and not before["professions_explained_detail"]:
        changes["professions_explained_detail"] = parsed["professions_explained_detail"][:200]
    if complete and before["status"] == "preparing":
        changes["status"] = "active"
    if not changes:
        return
    db.execute("UPDATE pharmacy_cooperation_enrollments SET " + ",".join(f"{field}=?" for field in changes) +
               ",version=version+1,updated_at=? WHERE enrollment_id=?",
               (*changes.values(), now, before["enrollment_id"]))
    after = _enrollment_row(db, patient_id)
    system_audit(db, registry, SYSTEM_ACTOR, "pharmacy.cooperation.enrollment.update", before["enrollment_id"],
                 before, after, source=source)


def _apply_termination(db, registry, patient_id, parsed, source, now):
    ended_on = _japanese_date(parsed.get("ended_on_text"), source.get("posted_at") or "")
    reason = (parsed.get("end_reason") or "")[:100]
    before = _enrollment_row(db, patient_id)
    if before is None:
        enrollment_id = db.execute(
            "INSERT INTO pharmacy_cooperation_enrollments(patient_id,status,contracted,contracted_on,patient_explained,"
            "professions_explained,initial_document_delivered,backup_pharmacy_name,note,ended_on,end_reason,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (patient_id, "ended", 0, None, 0, 0, 0, "八幡薬剤師会薬局", "MCSの終了連絡から取り込み",
             ended_on, reason, now, now)).lastrowid
        after = _enrollment_row(db, patient_id)
        system_audit(db, registry, SYSTEM_ACTOR, "pharmacy.cooperation.enrollment.create", enrollment_id,
                     None, after, source=source)
        return
    changes = {"status": "ended"}
    if ended_on and before["ended_on"] != ended_on:
        changes["ended_on"] = ended_on
    if reason and before["end_reason"] != reason:
        changes["end_reason"] = reason
    if before["status"] == "ended" and len(changes) == 1:
        return
    db.execute("UPDATE pharmacy_cooperation_enrollments SET " + ",".join(f"{field}=?" for field in changes) +
               ",version=version+1,updated_at=? WHERE enrollment_id=?",
               (*changes.values(), now, before["enrollment_id"]))
    after = _enrollment_row(db, patient_id)
    system_audit(db, registry, SYSTEM_ACTOR, "pharmacy.cooperation.enrollment.update", before["enrollment_id"],
                 before, after, source=source)


def _case_row(db, case_id):
    row = db.execute("SELECT * FROM pharmacy_cooperation_cases WHERE case_id=?", (case_id,)).fetchone()
    return None if row is None else dict(row)


def _latest_open_case(db, patient_id, statuses):
    marks = ",".join("?" for _ in statuses)
    row = db.execute(
        f"SELECT * FROM pharmacy_cooperation_cases WHERE patient_id=? AND status IN ({marks}) "
        "ORDER BY case_id DESC LIMIT 1", (patient_id, *statuses)).fetchone()
    return None if row is None else dict(row)


def _insert_case(db, registry, patient_id, values, source, now):
    row = {"patient_id": patient_id, "status": "requested", "requested_at": "", "needed_by": "", "reason": "",
           "request_details": "", "visitor_name": "", "planned_visit_at": "", "reported_at": "", "report_summary": "",
           "doctor_report_needed": None, "urgency": "unknown", "prescription_accepted": None,
           "settlement_month": "", "base_amount": None, "transport_amount": 0, "rate_percent": 150,
           "settlement_status": "unconfirmed", "mcs_project_id": source["project_id"], "request_message_id": None,
           "response_message_id": None, "report_message_id": None, "service_category": "unknown", "time_band": "unknown",
           "physician_requested": None, "physician_name": "", "physician_requested_at": "", "nonbillable_reason": "",
           "note": "", **values}
    case_id = db.execute(
        f"INSERT INTO pharmacy_cooperation_cases({','.join(row)},created_at,updated_at) VALUES"
        f"({','.join('?' * len(row))},?,?)", (*row.values(), now, now)).lastrowid
    after = _case_row(db, case_id)
    system_audit(db, registry, SYSTEM_ACTOR, "pharmacy.cooperation.case.create", case_id, None, after, source=source)
    return after


def _update_case(db, registry, before, changes, source, now):
    if not changes:
        return before
    db.execute("UPDATE pharmacy_cooperation_cases SET " + ",".join(f"{field}=?" for field in changes) +
               ",version=version+1,updated_at=? WHERE case_id=?", (*changes.values(), now, before["case_id"]))
    after = _case_row(db, before["case_id"])
    system_audit(db, registry, SYSTEM_ACTOR, "pharmacy.cooperation.case.update", before["case_id"],
                 before, after, source=source)
    return after


def _latest_case(db, patient_id, status):
    row = db.execute("SELECT * FROM pharmacy_cooperation_cases WHERE patient_id=? AND status=? "
                     "ORDER BY case_id DESC LIMIT 1", (patient_id, status)).fetchone()
    return None if row is None else dict(row)


def _report_summary(parsed):
    parts = [part for part in (parsed.get("performed"), parsed.get("patient_state"), parsed.get("handover")) if part]
    return "\n".join(parts)[:1000]


def _month_of(timestamp):
    return timestamp[:7] if isinstance(timestamp, str) and re.match(r"^\d{4}-\d{2}", timestamp) else ""


def _clip(value, size):
    return (value or "")[:size]


def _apply_case_event(db, registry, patient_id, parsed, source, now):
    kind = parsed["event_kind"]
    if kind == "request":
        enrollment = _enrollment_row(db, patient_id)
        if enrollment and enrollment["status"] == "ended":
            return None
        values = {"needed_by": _clip(parsed.get("needed_by"), 80), "reason": parsed.get("reason", "")[:500],
                  "request_details": parsed.get("request_details", "")[:500],
                  "physician_requested": parsed.get("physician_requested"),
                  "physician_name": _clip(parsed.get("physician_name"), 60),
                  "physician_requested_at": _clip(parsed.get("physician_requested_at"), 40)}
        # A re-posted identical request is evidence of the same open case, not a second concurrent visit.
        before = _latest_open_case(db, patient_id, ("requested", "accepted"))
        if before is not None and all(before[field] == values[field] for field in values):
            return before["case_id"]
        row = _insert_case(db, registry, patient_id, {
            "status": "requested", "requested_at": source.get("posted_at") or "", **values,
            "request_message_id": source["message_id"]}, source, now)
        return row["case_id"]
    if kind == "availability":
        accepted = parsed.get("accepted")
        before = _latest_open_case(db, patient_id, ("requested", "accepted"))
        if accepted is None:
            # An unedited できます／できません line is evidence to review, never a refusal.
            return None if before is None else before["case_id"]
        status = "accepted" if accepted else "declined"
        changes = {"status": status, "response_message_id": source["message_id"],
                   "planned_visit_at": _clip(parsed.get("planned_visit_at"), 80), "visitor_name": _clip(parsed.get("visitor_name"), 60)}
        if before is None:
            enrollment = _enrollment_row(db, patient_id)
            if enrollment and enrollment["status"] == "ended":
                return None
            before = _insert_case(db, registry, patient_id, {**changes, "requested_at": source.get("posted_at") or ""}, source, now)
            return before["case_id"]
        # A re-sent or corrected answer may refine the schedule, but never resurrects a finished case.
        merged = dict(changes)
        if before["status"] == "accepted" and not accepted:
            merged["status"] = "declined"
        elif before["status"] != "requested" and accepted:
            merged.pop("status")
        return _update_case(db, registry, before, merged, source, now)["case_id"]
    if kind == "report":
        before = _latest_open_case(db, patient_id, ("requested", "accepted"))
        reported_at = source.get("posted_at") or ""
        summary = _report_summary(parsed)
        if before is None:
            # Re-sent reports must not become a second case merely because the first report already closed it.
            reported = _latest_case(db, patient_id, "reported")
            if (reported is not None and parsed.get("visit_at") and reported["planned_visit_at"] == parsed["visit_at"]
                    and reported["report_summary"] == summary
                    and (not parsed.get("visitor_name") or reported["visitor_name"] == parsed["visitor_name"])):
                return reported["case_id"]
        changes = {"status": "reported", "reported_at": reported_at, "report_message_id": source["message_id"],
                   "report_summary": summary,
                   "doctor_report_needed": None if parsed.get("doctor_report_needed") is None else int(bool(parsed.get("doctor_report_needed"))),
                   "urgency": parsed.get("urgency", "unknown"),
                   "prescription_accepted": None if parsed.get("prescription_accepted") is None else int(bool(parsed.get("prescription_accepted"))),
                   "settlement_month": _month_of(reported_at)}
        if parsed.get("service_category") != "unknown":
            changes["service_category"] = parsed["service_category"]
        if parsed.get("physician_name") and not (before or {}).get("physician_name"):
            changes["physician_name"] = _clip(parsed["physician_name"], 60)
        if parsed.get("physician_requested") is not None and (before or {}).get("physician_requested") is None:
            changes["physician_requested"] = int(bool(parsed["physician_requested"]))
        if parsed.get("visitor_name") and not (before or {}).get("visitor_name"):
            changes["visitor_name"] = _clip(parsed["visitor_name"], 60)
        if parsed.get("visit_at"):
            changes["planned_visit_at"] = _clip(parsed["visit_at"], 80)
        if before is None:
            enrollment = _enrollment_row(db, patient_id)
            if enrollment and enrollment["status"] == "ended":
                return None
            before = _insert_case(db, registry, patient_id, {**changes, "requested_at": reported_at}, source, now)
            return before["case_id"]
        return _update_case(db, registry, before, changes, source, now)["case_id"]
    if kind == "urgent":
        before = _latest_open_case(db, patient_id, ("requested", "accepted"))
        if before is not None and before["urgency"] != "high":
            return _update_case(db, registry, before, {"urgency": "high"}, source, now)["case_id"]
    return None


def _apply_linked_event(db, registry, patient_id, parsed, source, now):
    def audit_write(kind, entity_id, before, after):
        system_audit(db, registry, SYSTEM_ACTOR, kind, entity_id, before, after, source=source)
    profile_values = {"source_message_id": source["message_id"], "source_posted_at": source.get("posted_at") or ""}
    if parsed.get("management_no"):
        profile_values["management_no"] = parsed["management_no"]
    if parsed["event_kind"] == "plan_share":
        for field in cooperation.PROFILE_FIELDS:
            if field in parsed:
                profile_values[field] = parsed[field]
    if len(profile_values) > 2:
        cooperation.merge_imported_profile_tx(db, patient_id, profile_values, audit_write)
    if parsed["event_kind"] == "plan_share":
        _apply_plan_share(db, registry, patient_id, parsed, source, now)
    elif parsed["event_kind"] == "direct_contact":
        contact_values = {"patient_id": patient_id, "received_at": _clip(parsed.get("received_at"), 40),
                          "receiver_name": _clip(parsed.get("receiver_name"), 60),
                          "caller_kind": parsed.get("caller_kind", "unknown"),
                          "caller_detail": _clip(parsed.get("caller_detail"), 100),
                          "subject": (parsed.get("subject") or "")[:1000],
                          "core_contact_result": _clip(parsed.get("core_contact_result"), 200),
                          "response_kind": parsed.get("response_kind", "unknown"),
                          "response_detail": (parsed.get("response_detail") or "")[:500],
                          "message_id": source["message_id"], "note": "MCSの直接連絡報告から取り込み"}
        cooperation.import_contact_tx(db, contact_values, audit_write)
    elif parsed["event_kind"] == "termination":
        _apply_termination(db, registry, patient_id, parsed, source, now)
    return _apply_case_event(db, registry, patient_id, parsed, source, now)


def _relink_unlinked(db, registry, now, limit=50):
    """Apply already imported events whose room was linked after the first scan.

    Only the internal association columns change; the trigger keeps the copied post itself immutable.
    The ascending order preserves request → answer → report transitions.
    """
    relinked = 0
    rows = db.execute(
        "SELECT event_id,project_id,message_id,posted_at,parsed_json FROM pharmacy_cooperation_events "
        "WHERE match_state='unlinked' ORDER BY event_id LIMIT ?", (limit,)).fetchall()
    for row in rows:
        patient_id = _linked_patient(db, row["project_id"])
        if patient_id is None:
            continue
        parsed = json.loads(row["parsed_json"])
        source = {"project_id": row["project_id"], "message_id": row["message_id"], "posted_at": row["posted_at"] or ""}
        case_id = _apply_linked_event(db, registry, patient_id, parsed, source, now)
        db.execute("UPDATE pharmacy_cooperation_events SET patient_id=?,case_id=?,match_state='linked' WHERE event_id=?",
                   (patient_id, case_id, row["event_id"]))
        system_audit(db, registry, SYSTEM_ACTOR, "pharmacy.cooperation.event.link", row["event_id"],
                     {"match_state": "unlinked"}, {"patient_id": patient_id, "case_id": case_id, "match_state": "linked"},
                     source=source)
        relinked += 1
    return relinked


def scan_messages(ledger_db, homecare_db, registry, *, limit=SCAN_LIMIT, now=None):
    """Import newly collected MCS template posts; returns counts and the checkpoint.

    Patient association uses only the human-confirmed patient-room link in the home-care ledger. Posts in
    unlinked or shared rooms are preserved as unlinked events for review rather than guessed from names.
    """
    now = time.time() if now is None else now
    state = homecare_db.execute("SELECT last_message_id FROM pharmacy_cooperation_import_state WHERE state_id=1").fetchone()
    last = 0 if state is None else state["last_message_id"]
    maximum = ledger_db.execute("SELECT COALESCE(MAX(message_id),0) FROM messages").fetchone()[0]
    if last >= maximum:
        with transaction(homecare_db):
            relinked = _relink_unlinked(homecare_db, registry, now)
        return {"done": 0, "imported": 0, "unlinked": 0, "relinked": relinked, "last_message_id": last, "left": 0}
    # Scan a bounded slice of every new message in Python. A SQL LIKE prefilter would still
    # have to inspect the same unindexed bodies without limiting how much history one tick reads.
    rows = ledger_db.execute(
        "SELECT message_id,project_id,sender_name,organization,posted_at,posted_at_ts,body_text FROM messages "
        "WHERE message_id>? AND COALESCE(body_text,'')<>'' ORDER BY message_id LIMIT ?",
        (last, limit)).fetchall()
    imported = unlinked = 0
    with transaction(homecare_db):
        relinked = _relink_unlinked(homecare_db, registry, now)
        for row in rows:
            if homecare_db.execute("SELECT 1 FROM pharmacy_cooperation_events WHERE message_id=?",
                                   (row["message_id"],)).fetchone():
                continue
            if not any(marker in row["body_text"] for marker in _MARKERS):
                continue
            parsed = parse_message(row["body_text"])
            if parsed is None:
                continue
            patient_id = _linked_patient(homecare_db, row["project_id"])
            source = {"project_id": row["project_id"], "message_id": row["message_id"], "posted_at": _message_posted_at(row)}
            case_id = None
            if patient_id is not None:
                case_id = _apply_linked_event(homecare_db, registry, patient_id, parsed, source, now)
            stored_patient_id = None if parsed["event_kind"] == "settlement_confirmation" else patient_id
            event_id = _insert_event(homecare_db, row, parsed, stored_patient_id, case_id, now)
            match_state = "not_patient" if parsed["event_kind"] == "settlement_confirmation" else "linked" if patient_id else "unlinked"
            system_audit(homecare_db, registry, SYSTEM_ACTOR, "pharmacy.cooperation.event.import", event_id,
                         None, {"template_no": parsed["template_no"], "event_kind": parsed["event_kind"],
                                "patient_id": stored_patient_id, "case_id": case_id, "match_state": match_state},
                         source=source)
            imported += 1
            unlinked += patient_id is None and parsed["event_kind"] != "settlement_confirmation"
        checkpoint = rows[-1]["message_id"] if len(rows) == limit else maximum
        homecare_db.execute(
            "INSERT INTO pharmacy_cooperation_import_state(state_id,last_message_id,updated_at) VALUES(1,?,?) "
            "ON CONFLICT(state_id) DO UPDATE SET last_message_id=excluded.last_message_id,updated_at=excluded.updated_at",
            (checkpoint, now))
    return {"done": len(rows), "imported": imported, "unlinked": unlinked, "relinked": relinked,
            "last_message_id": checkpoint, "left": max(0, maximum - checkpoint)}

"""Copy-ready cooperative-pharmacy documents filled from ledger records."""
from __future__ import annotations

import re

from homecare_records import get
import pharmacy_cooperation as cooperation


def _birth(value):
    if not value:
        return "＿＿年＿月＿日"
    year, month, day = value.split("-")
    return f"{int(year)}年{int(month)}月{int(day)}日"


def _date_jp(value):
    if isinstance(value, str) and re.match(r"^\d{4}-\d{2}-\d{2}", value):
        return f"{int(value[5:7])}月{int(value[8:10])}日"
    return "＿月＿日"


def _case_or_none(db, case_id):
    return None if case_id is None else cooperation.case(db, case_id)


def _yes_no(value):
    if value in (1, True):
        return "あり"
    if value in (0, False):
        return "なし"
    return "あり／なし"


def _management(profile):
    return (profile or {}).get("management_no") or "＿＿＿"


def _insurance(profile):
    care_level = (profile or {}).get("care_level") or "＿＿"
    if (profile or {}).get("insurance_type") == "medical":
        return "医療保険"
    if (profile or {}).get("insurance_type") == "care":
        return f"介護保険（要介護度: {care_level}）"
    return f"医療保険／介護保険（要介護度: {care_level}）"


def _category_text(case):
    labels = {
        "regular_medical_1": "定期訪問の代行（医療）", "regular_medical_2": "定期訪問の代行（医療）",
        "regular_medical_3": "定期訪問の代行（医療）", "regular_care_1": "定期訪問の代行（介護）",
        "regular_care_2": "定期訪問の代行（介護）", "regular_care_3": "定期訪問の代行（介護）",
        "emergency_1": "緊急訪問1", "emergency_2": "緊急訪問2", "nonbillable": "算定できない対応",
    }
    return labels.get((case or {}).get("service_category"), "定期訪問の代行／緊急訪問")


def _physician_request(case):
    case = case or {}
    if case.get("physician_requested") == 1:
        doctor = case.get("physician_name") or "＿＿"
        at = case.get("physician_requested_at") or "＿時＿分"
        return f"あり（{doctor}医師、{at}に連絡あり）"
    if case.get("physician_requested") == 0:
        return "なし（定期訪問の代行）"
    return "あり（＿＿医師、＿時＿分に連絡あり）／なし（定期訪問の代行）"


def _caller_text(contact):
    labels = {"patient": "本人", "family": "家族", "nursing": "訪問看護", "doctor": "医師", "other": "その他"}
    label = labels.get((contact or {}).get("caller_kind"))
    detail = (contact or {}).get("caller_detail") or ""
    if label and detail:
        return detail if detail.startswith(label) else f"{label}（{detail}）"
    return label or "本人／家族（＿＿）／訪問看護／医師／その他"


def _contact_response_text(value):
    labels = {"advice": "助言のみ", "doctor_guidance": "主治医へ連絡するよう案内",
              "substitute_visit": "代行訪問を実施（報告はテンプレート4で送ります）", "other": "その他"}
    return labels.get(value, "助言のみ／主治医へ連絡するよう案内／代行訪問を実施（報告はテンプレート4で送ります）／その他")


def render(db, kind, *, patient_id=None, case_id=None, month=None, contact_id=None, incident_id=None, months=3):
    """One copy-ready document. It never sends anything; a person reviews and pastes or submits it."""
    patientless = {"settlement", "performance_report", "incident_report"}
    patient = None if kind in patientless else get(db, "patient", patient_id)
    enrollment = {} if patient is None else cooperation.enrollment_of(db, patient_id) or {}
    profile = {} if patient is None else cooperation.profile_of(db, patient_id) or {}
    case = _case_or_none(db, case_id)
    if patient is not None and case is not None and case["patient_id"] != patient["patient_id"]:
        raise ValueError("bad_request")
    management = _management(profile)
    if kind == "plan_share":
        contracted = "＿＿"
        if enrollment.get("contracted") or enrollment.get("contracted_on"):
            contracted = "済"
            if enrollment.get("contracted_on"):
                contracted += f"（{_date_jp(enrollment['contracted_on'])}）"
        document = "＿＿"
        if enrollment.get("initial_document_delivered") or enrollment.get("initial_document_delivered_on"):
            document = "交付済"
            if enrollment.get("initial_document_delivered_on"):
                document += f"（{_date_jp(enrollment['initial_document_delivered_on'])}）"
        professions = "済" if enrollment.get("professions_explained") else "＿＿"
        profession_detail = enrollment.get("professions_explained_detail") or "＿＿＿＿"
        doctor = profile.get("primary_doctor_name") or "＿＿＿＿"
        institution = profile.get("primary_doctor_institution") or "＿＿＿＿"
        narcotics_note = profile.get("narcotics_note") or "＿＿＿＿"
        return f"""【患者登録のお願い】
患者: {patient['name']} 様（生年月日: {_birth(patient['birth_date'])}）
住所: {profile.get('shared_address') or patient['address'] or '＿＿＿＿'}
保険区分: {_insurance(profile)}
主治医: {doctor}（医療機関: {institution}）
主治医の夜間・休日の連絡方法: {profile.get('primary_doctor_after_hours') or '＿＿＿＿'}
関係職種: 訪問看護 {profile.get('nursing_contact') or '＿＿＿＿'}／ケアマネジャー {profile.get('caremanager_contact') or '＿＿＿＿'}／その他 {profile.get('other_professions_contact') or '＿＿＿＿'}

■ 開始手続きの完了状況
・患者との契約: {contracted}
・患者・家族への説明と事前同意（代行訪問・MCS共有）: {'済' if enrollment.get('patient_explained') else '＿＿'}
・関係職種への説明: {professions}（説明した職種: {profession_detail}）
・初回交付文書（連絡先・緊急時注意事項）: {document}

■ 薬学的管理指導計画
{profile.get('plan_summary') or '（計画の要点、またはファイルを添付）'}
訪問頻度: {profile.get('visit_frequency') or '＿＿＿＿'}
服薬管理で特に注意する点: {profile.get('medication_management_note') or '＿＿＿＿'}

■ 注意事項
・アレルギー／副作用歴: {profile.get('allergy_side_effect') or '＿＿＿＿'}
・末期の悪性腫瘍／注射による麻薬投与: {_yes_no(profile.get('terminal_cancer_or_injectable_narcotics'))}
・医療用麻薬: {_yes_no(profile.get('medical_narcotics'))}（注意点: {narcotics_note}）
・PCAポンプ等: {_yes_no(profile.get('pca'))}
・訪問時の注意（感染症対策、家族の状況、鍵・駐車場所等）: {profile.get('visit_caution') or patient['caution_note'] or '＿＿＿＿'}

ご確認のうえ、管理番号をお知らせください。"""
    if kind == "request":
        case = case or {}
        return f"""【代行のお願い】
患者: {patient['name']} 様（管理番号: {management}）

■ 依頼の理由（緊急その他やむを得ない事由）
{case.get('reason') or '＿＿＿＿'}

■ お願いしたい内容
（例: 服薬指導／状態確認／薬剤の交付／機器の確認）
{case.get('request_details') or '＿＿＿＿'}

■ 主治医の求め
{_physician_request(case)}

■ 希望日時
{case.get('needed_by') or '＿月＿日 ＿時頃まで／できるだけ早く'}

■ 直近の状況
・直近の訪問: ＿月＿日（内容: ＿＿＿＿）
・現在の状態で注意する点: {profile.get('visit_caution') or patient['caution_note'] or '＿＿＿＿'}

対応可否のご回答をお願いいたします。"""
    if kind == "availability":
        case = case or {}
        accepted = case.get("status") != "declined"
        answer = "対応できます" if accepted else "対応できません"
        detail = (f"・訪問予定: {case.get('planned_visit_at') or '＿月＿日 ＿時頃'}\n"
                  f"・訪問者: {case.get('visitor_name') or '＿＿＿＿'}（薬剤師）\n"
                  "・患者・家族への連絡: 当薬局から行います／基幹薬局からお願いします") if accepted else \
                 "・理由: ＿＿＿＿\n・主担当として、主治医・訪問看護と代わりの方法のご検討をお願いします"
        return f"""【代行可否のご回答】
患者: {patient['name']} 様（管理番号: {management}）

■ 回答
{answer}

{detail}"""
    if kind == "report":
        case = case or {}
        return f"""【代行訪問のご報告】
患者: {patient['name']} 様（管理番号: {management}）
訪問日時: {case.get('planned_visit_at') or '＿月＿日 ＿時＿分〜＿時＿分'}
訪問者: {case.get('visitor_name') or '＿＿＿＿'}（八幡薬剤師会薬局）
区分: {_category_text(case)}（主治医の求め: {case.get('physician_name') or '＿＿'}医師）

■ 実施した内容
{case.get('request_details') or '＿＿＿＿'}

■ 患者の状態
＿＿＿＿
（服薬状況・残薬: ＿＿＿＿）

■ 医師への報告が必要な事項
なし／あり（内容: ＿＿＿＿、緊急性: 高／中／低）

■ 処方箋を受け付けて調剤した場合
なし／あり（内容: ＿＿＿＿）

■ 次回への申し送り
＿＿＿＿

薬剤服用歴への記載は完了しています。医師へのご報告をお願いいたします。"""
    if kind == "plan_change":
        return f"""【変更のお知らせ】
患者: {patient['name']} 様（管理番号: {management}）

■ 変更の内容
（処方変更／計画の変更／状態の変化／入院・退院／関係職種の変更／連絡先の変更 等）
＿＿＿＿

■ 変更日・適用開始
＿月＿日から

■ 代行時に影響する点
なし／あり（内容: ＿＿＿＿）

共有中の薬学的管理指導計画は更新済みです。ご確認をお願いいたします。"""
    if kind == "urgent":
        return f"""【急変・異常のご連絡】
患者: {patient['name']} 様（管理番号: {management}）
発生・発見日時: ＿月＿日 ＿時＿分

■ 状況
＿＿＿＿

■ すでに行った対応
（主治医への連絡: 済／未、訪問看護への連絡: 済／未、救急要請: あり／なし）
＿＿＿＿

■ お願いしたいこと
＿＿＿＿

電話でもご連絡しています。詳細は追ってお知らせします。"""
    if kind == "settlement":
        rows = cooperation.settlement_rows(db, month or "")
        month_number = int(month.split("-")[1]) if month else "＿"
        lines = []
        for index, row in enumerate(rows["items"], 1):
            visited = row.get("reported_at") or row.get("requested_at") or ""
            day = str(int(visited[8:10])) if re.match(r"^\d{4}-\d{2}-\d{2}", visited) else "＿"
            lines.append(f"{index}. {month_number}月{day}日 管理番号{row.get('management_no') or '＿＿＿'} 区分: {_category_text(row)}")
        count = len(lines)
        return f"""【{month_number}月分 代行案件の照合】
以下の内容で請求書を発行します。相違がないかご確認ください。

{chr(10).join(lines) if lines else '（対象案件をここに記入）'}

合計 {count}件（うち算定できない対応 {rows['nonbillable_count']}件）
相違がある場合は、＿月＿日までにご連絡ください。"""
    if kind == "direct_contact":
        contact = None if contact_id is None else cooperation.contact(db, contact_id)
        if contact is not None and contact["patient_id"] != patient["patient_id"]:
            raise ValueError("bad_request")
        contact = contact or {}
        return f"""【当薬局へ直接ご連絡がありました】
患者: {patient['name']} 様（管理番号: {management}）
受付: {contact.get('received_at') or '＿月＿日 ＿時＿分'}（受けた者: {contact.get('receiver_name') or '＿＿＿＿'}）
連絡してきた方: {_caller_text(contact)}

■ 用件
{contact.get('subject') or '＿＿＿＿'}

■ 貴局への連絡
{contact.get('core_contact_result') or '＿時＿分に電話しましたが、つながりませんでした／＿＿様と話しました'}

■ 当薬局の対応
{contact.get('response_detail') or _contact_response_text(contact.get('response_kind'))}

至急、ご確認をお願いいたします。"""
    if kind == "termination":
        return f"""【連携終了のお知らせ】
患者: {patient['name']} 様（管理番号: {management}）
終了日: {_date_jp(enrollment.get('ended_on'))}
理由: {enrollment.get('end_reason') or '契約終了／入院（長期）／施設入所／転居／死亡／その他（＿＿）'}

本日をもって登録の解除をお願いします。グループからの退出もお願いいたします。"""
    if kind == "performance_report":
        report = cooperation.performance_report(db, month or "", months=months)
        return cooperation.performance_text(report)
    if kind == "incident_report":
        if incident_id is None:
            raise ValueError("bad_request")
        return cooperation.incident_report_text(db, incident_id)
    raise ValueError("bad_request")


KINDS = {
    "plan_share": "患者登録・計画の共有",
    "request": "代行のお願い",
    "availability": "代行可否の返信",
    "report": "代行訪問の報告",
    "plan_change": "計画・状態の変更共有",
    "urgent": "急変・異常の連絡",
    "settlement": "精算対象案件の照合",
    "direct_contact": "直接連絡の受付報告",
    "termination": "連携終了のお知らせ",
    "performance_report": "実績報告の下書き",
    "incident_report": "事故・ヒヤリハット・苦情報告",
}

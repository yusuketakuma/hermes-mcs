"""Copy-ready cooperative-pharmacy MCS templates filled from ledger records."""
from __future__ import annotations

from homecare_records import get
import pharmacy_cooperation as cooperation


def _birth(value):
    if not value:
        return "＿＿年＿月＿日"
    year, month, day = value.split("-")
    return f"{int(year)}年{int(month)}月{int(day)}日"


def _case_or_none(db, case_id):
    return None if case_id is None else cooperation.case(db, case_id)


def render(db, kind, *, patient_id, case_id=None, month=None):
    """One copy-ready template. It never sends anything; a person reviews and pastes it into MCS."""
    patient = None if kind == "settlement" else get(db, "patient", patient_id)
    enrollment = {} if patient is None else cooperation.enrollment_of(db, patient_id) or {}
    case = _case_or_none(db, case_id)
    if kind == "plan_share":
        contracted = "＿＿"
        if enrollment.get("contracted") or enrollment.get("contracted_on"):
            contracted = "済"
            if enrollment.get("contracted_on"):
                _, month, day = enrollment["contracted_on"].split("-")
                contracted += f"（{int(month)}月{int(day)}日）"
        checks = {
            "contracted": contracted,
            "patient": "済" if enrollment.get("patient_explained") else "＿＿",
            "professions": "済" if enrollment.get("professions_explained") else "＿＿",
            "document": "交付済" if enrollment.get("initial_document_delivered") else "＿＿",
        }
        return f"""患者: {patient['name']} 様（生年月日: {_birth(patient['birth_date'])}）
住所: {patient['address'] or '＿＿＿＿'}
主治医: ＿＿＿＿（医療機関: ＿＿＿＿）
関係職種: 訪問看護 ＿＿＿＿／ケアマネジャー ＿＿＿＿／その他 ＿＿＿＿

■ 開始手続きの完了状況
・患者との契約: {checks['contracted']}
・患者・家族への説明と事前同意: {checks['patient']}
・関係職種への説明: {checks['professions']}
・初回交付文書（連絡先・緊急時注意事項）: {checks['document']}

■ 薬学的管理指導計画
（計画の要点、またはファイルを添付）
訪問頻度: ＿＿＿＿
服薬管理で特に注意する点: ＿＿＿＿

■ 注意事項
・アレルギー／副作用歴: ＿＿＿＿
・医療用麻薬: あり／なし（ある場合の注意点: ＿＿＿＿）
・PCAポンプ等: あり／なし
・訪問時の注意（感染症対策、家族の状況等）: {patient['caution_note'] or '＿＿＿＿'}

ご確認をお願いいたします。"""
    if kind == "request":
        case = case or {}
        return f"""患者: {patient['name']} 様（生年月日: {_birth(patient['birth_date'])}）
住所: {patient['address'] or '＿＿＿＿'}

■ 依頼の理由（緊急その他やむを得ない事由）
{case.get('reason') or '＿＿＿＿'}

■ お願いしたい内容
{case.get('request_details') or '＿＿＿＿'}

■ 希望日時
{case.get('needed_by') or '＿＿＿＿'}

■ 直近の状況
・直近の訪問: ＿＿＿＿
・現在の状態で注意する点: {patient['caution_note'] or '＿＿＿＿'}

対応可否のご回答をお願いいたします。
緊急度が高い場合は、このメッセージのほかに電話でも連絡します。"""
    if kind == "availability":
        case = case or {}
        accepted = case.get("status") != "declined"
        answer = "対応できます" if accepted else "対応できません"
        detail = (f"・訪問予定: {case.get('planned_visit_at') or '＿＿＿＿'}\n"
                  f"・訪問者: {case.get('visitor_name') or '＿＿＿＿'}（薬剤師）\n"
                  "・患者・家族への連絡: 当薬局から行います／基幹薬局からお願いします") if accepted else \
                 "・理由: ＿＿＿＿\n・代替案の相談: ＿＿＿＿"
        return f"""患者: {patient['name']} 様

■ 回答
{answer}

{detail}"""
    if kind == "report":
        case = case or {}
        return f"""患者: {patient['name']} 様
訪問日時: {case.get('planned_visit_at') or '＿＿＿＿'}
訪問者: {case.get('visitor_name') or '＿＿＿＿'}（八幡薬剤師会薬局）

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

薬剤服用歴への記載は完了しています。"""
    if kind == "plan_change":
        return f"""患者: {patient['name']} 様

■ 変更の内容
（処方変更／計画の変更／状態の変化／関係職種の変更／連絡先の変更 等）
＿＿＿＿

■ 変更日・適用開始
＿月＿日から

■ 代行時に影響する点
なし／あり（内容: ＿＿＿＿）

共有中の薬学的管理指導計画は更新済みです。ご確認をお願いいたします。"""
    if kind == "urgent":
        return f"""急変・異常のご連絡
患者: {patient['name']} 様
発生・発見日時: ＿月＿日 ＿時＿分

■ 状況
＿＿＿＿

■ すでに行った対応
（主治医への連絡: 済／未、訪問看護への連絡: 済／未、救急要請: あり／なし）
＿＿＿＿

■ お願いしたいこと
＿＿＿＿

詳細は追ってご連絡します。まず電話でもご連絡します。"""
    if kind == "settlement":
        rows = cooperation.settlement_rows(db, month or "")
        month_number = int(month.split("-")[1]) if month else "＿"
        lines = []
        for index, row in enumerate(rows["items"], 1):
            day = (row.get("reported_at") or row.get("requested_at") or "")[8:10] or "＿"
            lines.append(f"{index}. {month_number}月{day}日 {row['patient_name']} 様（管理番号: {row['case_id']}）区分: 訪問／緊急")
        count = len(lines)
        return f"""{month_number}月分の代行案件について
患者・案件の一覧は以下のとおりです。内容に相違がないかご確認ください。

{chr(10).join(lines) if lines else '（対象案件をここに記入）'}

合計 {count}件
この内容で請求書を発行します（支払期限: 翌月15日）。
相違がある場合は、月末までにご連絡ください。"""
    raise ValueError("bad_request")


KINDS = {
    "plan_share": "患者情報・計画の共有",
    "request": "緊急代行のお願い",
    "availability": "代行可否の返信",
    "report": "代行訪問の報告",
    "plan_change": "計画・状態の変更共有",
    "urgent": "急変・異常の連絡",
    "settlement": "精算対象案件の確認",
}

"""構造化薬歴と医師・ケアマネジャーへの報告（#439・#794）。

薬歴は訪問中の下書き入力を許し、確定は薬剤師だけ。確定後の訂正は上書きせず理由つきの訂正版として残す。
定型文だけの記録を避けるため、患者個別の確認結果（patient_specific）を確定の必須にする。残薬なしも明示できる。
報告は確定した薬歴から内容の写しを作り、提供の事実（方法・日・確認）だけを記録する。送信は人が行う。
保存は少なくとも最終記入日から3年: 削除の機能は作らない。"""
import html
import json
import time

import homecare_records as records
from homecare_store import Conflict, audit
from pharmacy_staff import require_pharmacist

# Each field's limit, matching the CHECKs of migration 0012; the order is the record's field order.
TEXT_LIMITS = {"adherence": 1000, "storage": 500, "leftover": 500, "concurrent": 500, "condition_change": 1000,
               "interactions": 500, "support": 500, "guidance": 1000, "consultation": 500, "points": 1000,
               "patient_specific": 1000}
RECORD_FIELDS = tuple(TEXT_LIMITS)
RECIPIENT_LIMIT = 100
METHODS = {"hand": "手渡し", "fax": "FAX", "mail": "郵送", "electronic": "電磁的方法", "other": "その他"}


def _clean_texts(values):
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    bad = []
    row = {}
    for field, limit in TEXT_LIMITS.items():
        value = values.get(field) or ""
        if not isinstance(value, str) or len(value) > limit:
            bad.append(field)
        row[field] = value if isinstance(value, str) else ""
    if bad:
        raise records.InvalidFields(bad)
    return row


def _record(db, record_id):
    row = db.execute("SELECT * FROM pharmacy_visit_records WHERE record_id=?", (record_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return row


def create_tx(db, values, *, actor):
    """Start the structured record of one visit as a draft; drafts are open during the visit."""
    if not db.in_transaction:
        raise RuntimeError("visit record write outside transaction")
    records.require_actor(db, actor)
    row = _clean_texts(values)
    visit_id, patient_id = values.get("visit_id"), values.get("patient_id")
    # The record belongs to a pharmacy visit of that very patient.
    if type(visit_id) is not int or type(patient_id) is not int or db.execute(
            "SELECT 1 FROM visits WHERE visit_id=? AND patient_id=? AND kind GLOB 'pharmacy.*'",
            (visit_id, patient_id)).fetchone() is None:
        raise records.InvalidFields(["visit_id"])
    leftover_none = 1 if values.get("leftover_none") else 0
    now = time.time()
    cursor = db.execute(
        "INSERT INTO pharmacy_visit_records(visit_id,patient_id,leftover_none,created_at,updated_at,"
        + ",".join(RECORD_FIELDS) + ") VALUES(?,?,?,?,?" + ",?" * len(RECORD_FIELDS) + ")",
        (visit_id, patient_id, leftover_none, now, now, *[row[field] for field in RECORD_FIELDS]))
    audit(db, actor, "visit_record.create", cursor.lastrowid, None, {"visit_id": visit_id})
    return {"record_id": cursor.lastrowid, "visit_id": visit_id, "patient_id": patient_id, "status": "draft",
            "version": 1, **row, "leftover_none": leftover_none}


def update_tx(db, record_id, values, *, expected_version, actor):
    records.require_actor(db, actor)
    row = _record(db, record_id)
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    if row["status"] != "draft":
        raise Conflict("already_confirmed")
    cleaned = _clean_texts(values)
    assignments = ",".join(f"{field}=?" for field in RECORD_FIELDS)
    db.execute(f"UPDATE pharmacy_visit_records SET {assignments},leftover_none=?,version=version+1,updated_at=? "
               "WHERE record_id=?",
               (*[cleaned[field] for field in RECORD_FIELDS], 1 if values.get("leftover_none") else 0,
                time.time(), record_id))
    audit(db, actor, "visit_record.update", record_id, None, {"version": expected_version + 1})
    return dict(db.execute("SELECT * FROM pharmacy_visit_records WHERE record_id=?", (record_id,)).fetchone())


def confirm_tx(db, registry, record_id, *, expected_version, actor):
    """Confirm a draft: pharmacists only, and a patient-specific finding is required so the record
    is never boilerplate-only."""
    require_pharmacist(db, actor, registry)
    row = _record(db, record_id)
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    if row["status"] != "draft":
        raise Conflict("already_confirmed")
    if not (row["patient_specific"] or "").strip():
        raise records.InvalidFields(["patient_specific"])
    now = time.time()
    db.execute("UPDATE pharmacy_visit_records SET status='confirmed',confirmed_by=?,confirmed_at=?,version=version+1,"
               "updated_at=? WHERE record_id=?", (actor, now, now, record_id))
    audit(db, actor, "visit_record.confirm", record_id, {"status": "draft"}, {"status": "confirmed"})
    return dict(db.execute("SELECT * FROM pharmacy_visit_records WHERE record_id=?", (record_id,)).fetchone())


def correct_tx(db, record_id, values, *, reason, expected_version, actor):
    """Correct a confirmed record: the correction never overwrites — the previous version is kept
    as a reasoned revision row first, then the fields change."""
    records.require_actor(db, actor)
    row = _record(db, record_id)
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    if row["status"] != "confirmed":
        raise Conflict("not_confirmed")
    if not isinstance(reason, str) or not reason.strip():
        raise records.InvalidFields(["reason"])
    cleaned = _clean_texts(values)
    if not cleaned["patient_specific"].strip():
        raise records.InvalidFields(["patient_specific"])  # a confirmed record keeps what made it confirmable
    snapshot = {field: row[field] for field in RECORD_FIELDS}
    snapshot["leftover_none"] = row["leftover_none"]
    db.execute("INSERT INTO pharmacy_visit_record_revisions(record_id,version,reason,snapshot_json,actor,created_at) "
               "VALUES(?,?,?,?,?,?)",
               (record_id, row["version"], reason, json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
                actor, time.time()))
    assignments = ",".join(f"{field}=?" for field in RECORD_FIELDS)
    db.execute(f"UPDATE pharmacy_visit_records SET {assignments},leftover_none=?,version=version+1,updated_at=? "
               "WHERE record_id=?",
               (*[cleaned[field] for field in RECORD_FIELDS], 1 if values.get("leftover_none") else 0,
                time.time(), record_id))
    audit(db, actor, "visit_record.correct", record_id, None, {"reason": reason})
    return dict(db.execute("SELECT * FROM pharmacy_visit_records WHERE record_id=?", (record_id,)).fetchone())


def of_patient(db, patient_id):
    return [dict(row) for row in db.execute(
        "SELECT * FROM pharmacy_visit_records WHERE patient_id=? ORDER BY created_at DESC", (patient_id,))]


def revisions(db, record_id):
    return [dict(row) for row in db.execute(
        "SELECT revision_id,version,reason,actor,created_at FROM pharmacy_visit_record_revisions WHERE record_id=? "
        "ORDER BY version", (record_id,))]


# --- 報告（医師・ケアマネジャー。表は1つで相手の区分を持つ: #794 の決定） ---

def draft_report_tx(db, registry, record_id, recipient_kind, *, recipient="", actor):
    """Draft a report from a confirmed record: the content snapshot is taken at confirmation time."""
    bad = []
    if recipient_kind not in ("physician", "caremanager"):
        bad.append("recipient_kind")
    recipient = records.text_field({"recipient": recipient}, bad, "recipient", RECIPIENT_LIMIT)
    if bad:
        raise records.InvalidFields(bad)
    row = _record(db, record_id)
    if row["status"] != "confirmed":
        raise Conflict("not_confirmed")
    records.require_actor(db, actor)
    snapshot = {field: row[field] for field in RECORD_FIELDS}
    snapshot["leftover_none"] = row["leftover_none"]
    now = time.time()
    cursor = db.execute(
        "INSERT INTO pharmacy_reports(record_id,patient_id,recipient_kind,recipient,snapshot_json,created_by,created_at,"
        "updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (record_id, row["patient_id"], recipient_kind, recipient,
         json.dumps(snapshot, ensure_ascii=False, sort_keys=True), actor, now, now))
    audit(db, actor, "report.draft", cursor.lastrowid, None, {"recipient_kind": recipient_kind})
    return {"report_id": cursor.lastrowid, "record_id": record_id, "recipient_kind": recipient_kind,
            "status": "draft", "version": 1}


def confirm_report_tx(db, registry, report_id, *, expected_version, actor):
    require_pharmacist(db, actor, registry)
    row = db.execute("SELECT * FROM pharmacy_reports WHERE report_id=?", (report_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    if row["status"] != "draft":
        raise Conflict("already_confirmed")
    now = time.time()
    db.execute("UPDATE pharmacy_reports SET status='confirmed',confirmed_by=?,confirmed_at=?,version=version+1,"
               "updated_at=? WHERE report_id=?", (actor, now, now, report_id))
    audit(db, actor, "report.confirm", report_id, {"status": "draft"}, {"status": "confirmed"})
    return dict(db.execute("SELECT * FROM pharmacy_reports WHERE report_id=?", (report_id,)).fetchone())


def record_provided_tx(db, report_id, values, *, expected_version, actor):
    """The fact of provision: method and day. Sending itself is done by people — never 'received' or 'read'."""
    row = db.execute("SELECT * FROM pharmacy_reports WHERE report_id=?", (report_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    method = values.get("provided_method")
    if method not in METHODS:
        raise records.InvalidFields(["provided_method"])
    provided_on = values.get("provided_on") or ""
    import datetime
    try:
        datetime.date.fromisoformat(provided_on)
    except ValueError:
        raise records.InvalidFields(["provided_on"]) from None
    note = values.get("provided_note") or ""
    if len(note) > 200:
        raise records.InvalidFields(["provided_note"])
    db.execute("UPDATE pharmacy_reports SET provided_method=?,provided_on=?,provided_note=?,version=version+1,"
               "updated_at=? WHERE report_id=?", (method, provided_on, note, time.time(), report_id))
    audit(db, actor, "report.provided", report_id, None, {"method": method, "on": provided_on})
    return dict(db.execute("SELECT * FROM pharmacy_reports WHERE report_id=?", (report_id,)).fetchone())


def reports_of_patient(db, patient_id):
    return [dict(row) for row in db.execute(
        "SELECT * FROM pharmacy_reports WHERE patient_id=? ORDER BY created_at DESC", (patient_id,))]


LABELS = {"adherence": "服用の状況", "storage": "保管の状況", "leftover": "残薬の状況", "concurrent": "併用薬・併診",
          "condition_change": "体調の変化", "interactions": "重複・相互作用の確認", "support": "服薬支援の措置",
          "guidance": "指導の内容", "consultation": "相談の事項", "points": "今後の留意点",
          "patient_specific": "患者個別の確認結果"}


def render_report_html(db, report_id):
    """The printable report document; a draft is watermarked. HTML only — no PDF library."""
    row = db.execute("SELECT * FROM pharmacy_reports WHERE report_id=?", (report_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    snapshot = json.loads(row["snapshot_json"])
    patient = db.execute("SELECT name FROM patients WHERE patient_id=?", (row["patient_id"],)).fetchone()
    watermark = "" if row["status"] == "confirmed" else "下書き"
    recipient_label = {"physician": "医師", "caremanager": "ケアマネジャー"}[row["recipient_kind"]]
    rows_html = []
    for field in RECORD_FIELDS:
        value = snapshot.get(field) or ""
        if field == "leftover" and snapshot.get("leftover_none"):
            value = "残薬なし"
        rows_html.append(f"<tr><th>{LABELS[field]}</th><td>{html.escape(value) or '—'}</td></tr>")
    doc = f"""<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8"><title>訪問結果の報告</title>
<style>body{{font-family:sans-serif;margin:2em}}table{{border-collapse:collapse;width:100%}}td,th{{border:1px solid #888;padding:.4em;text-align:left;vertical-align:top}}.watermark{{position:fixed;top:40%;left:30%;font-size:4em;color:#e0b0b0;transform:rotate(-20deg);z-index:-1}}</style>
</head><body>{f'<div class="watermark">{watermark}</div>' if watermark else ''}
<h1>訪問結果の報告（{recipient_label}宛）</h1>
<p>患者: {html.escape(patient['name'] if patient else '')}　宛先: {html.escape(row['recipient'])}</p>
<table>{''.join(rows_html)}</table>
</body></html>"""
    return {"html": doc, "watermark": watermark, "status": row["status"]}

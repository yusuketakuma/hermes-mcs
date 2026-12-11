"""処方の内容を決まった書式の文字にする。同じ処方からは同じ文字が出る。推論は使わない。"""
from __future__ import annotations


from homecare_records import InvalidFields, require_actor
from homecare_store import transaction
import homecare_outputs
import pharmacy_prescriptions as prescriptions

FORMATS = {"full": "処方の全体", "diff": "前回との違い", "line": "1行だけ"}
_VOID_KINDS = {"wrong_patient": "患者の取り違え", "entry_error": "入力の誤り", "reissued": "出し直しで不要",
               "duplicate": "二重の登録", "other": "その他"}


def _line_text(line):
    parts = [line["drug_name"]]
    for value in (line["dose"], line["usage"]):
        if value:
            parts.append(value)
    if line["days"]:
        parts.append(f"{line['days']}日分")
    return " ".join(parts)


def full_text(rx):
    """The whole prescription as copyable text; a voided one says so first. Names and birthdates stay out."""
    lines = []
    if rx["voided_at"] is not None:
        lines.append(f"取消し済み（{_VOID_KINDS.get(rx['void_kind'], rx['void_kind'])}）")
    lines.append(f"処方日 {rx['issued_on']}")
    source = "　".join(part for part in (rx["institution"], rx["department"], rx["prescriber"]) if part)
    if source:
        lines.append(source)
    for line in rx["lines"]:
        lines.append(_line_text(line))
    if rx["note"]:
        lines.append(f"メモ {rx['note']}")
    return "\n".join(lines)


def line_text(rx, position):
    """One drug line of the prescription as copyable text."""
    for line in rx["lines"]:
        if line.get("position") == position or rx["lines"].index(line) + 1 == position:
            return _line_text(line)
    raise ValueError("not_found")


def compare_lines(previous, current):
    """Line-level difference by drug name: added / not written this time / changed (before → after)."""
    before = {line["drug_name"]: line for line in previous}
    after = {line["drug_name"]: line for line in current}
    out = []
    for name, line in after.items():
        if name not in before:
            out.append(f"追加 {_line_text(line)}")
        else:
            old = before[name]
            changes = []
            for field, label in (("dose", "用量"), ("usage", "用法"), ("days", "日数")):
                if (old[field] or "") != (line[field] or "") and (field != "days" or old[field] != line[field]):
                    changes.append(f"{label} {old[field] if old[field] not in (None, '') else '（空）'} → {line[field] if line[field] not in (None, '') else '（空）'}")
            if changes:
                out.append(f"変更 {name}（{'、'.join(changes)}）")
    for name, line in before.items():
        if name not in after:
            out.append(f"今回の処方に記載なし {_line_text(line)}")
    return out


def diff_text(db, rx):
    """The difference from the previous effective prescription of the same source (or patient) as copyable text."""
    query = db.execute(
        "SELECT prescription_id FROM pharmacy_prescriptions WHERE patient_id=? AND voided_at IS NULL "
        "AND prescription_id<>? AND (issued_on<? OR (issued_on=? AND prescription_id<?)) "
        "AND (? IS NULL OR source_id=?) ORDER BY issued_on DESC, prescription_id DESC LIMIT 1",
        (rx["patient_id"], rx["prescription_id"], rx["issued_on"], rx["issued_on"], rx["prescription_id"],
         rx["source_id"], rx["source_id"])).fetchone() if rx["source_id"] else None
    if query is None:
        query = db.execute(
            "SELECT prescription_id FROM pharmacy_prescriptions WHERE patient_id=? AND voided_at IS NULL "
            "AND prescription_id<>? AND (issued_on<? OR (issued_on=? AND prescription_id<?)) "
            "ORDER BY issued_on DESC, prescription_id DESC LIMIT 1",
            (rx["patient_id"], rx["prescription_id"], rx["issued_on"], rx["issued_on"], rx["prescription_id"])).fetchone()
    head = []
    if rx["voided_at"] is not None:
        head.append(f"取消し済み（{_VOID_KINDS.get(rx['void_kind'], rx['void_kind'])}）")
    head.append(f"処方日 {rx['issued_on']} の前回との違い")
    if query is None:
        return "\n".join(head + ["比べる前回の処方はありません。"])
    previous = prescriptions.prescription(db, query["prescription_id"])
    rows = compare_lines(previous["lines"], rx["lines"])
    return "\n".join(head + (rows or ["前回から変わりはありません。"]))


def copy_text_tx(db, prescription_id, fmt, position=None, *, actor):
    """The copyable text inside a caller's transaction, written only with its output record."""
    if not db.in_transaction:
        raise RuntimeError("copy outside transaction")
    if fmt not in FORMATS:
        raise InvalidFields(["format"])
    require_actor(db, actor)
    rx = prescriptions.prescription(db, prescription_id)
    if fmt == "full":
        text = full_text(rx)
    elif fmt == "line":
        text = line_text(rx, position or 1)
    else:
        text = diff_text(db, rx)
    # The record writes the patient, prescription, format, actor and time; the text itself is not kept.
    homecare_outputs.record_output(db, actor, "pharmacy.prescription.copy-text",
                                   {"patient_id": rx["patient_id"], "prescription_id": prescription_id, "copy_format": fmt},
                                   "print", fmt, len(rx["lines"]))
    return {"text": text, "format": fmt, "prescription_id": prescription_id}


def copy_text(db, prescription_id, fmt, position=None, *, actor):
    """Copyable text of one prescription; if the output record cannot be written, no text comes back."""
    with transaction(db):
        return copy_text_tx(db, prescription_id, fmt, position, actor=actor)

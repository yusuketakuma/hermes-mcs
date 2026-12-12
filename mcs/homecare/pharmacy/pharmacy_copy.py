"""処方の内容を決まった書式の文字にする。同じ処方からは同じ文字が出る。推論は使わない。"""
from __future__ import annotations


from homecare_records import InvalidFields, require_actor
from homecare_store import transaction
import homecare_outputs
import pharmacy_prescriptions as prescriptions

FORMATS = {"full": "処方の全体", "diff": "前回との違い", "line": "1行だけ"}


def _voided_head(rx):
    return f"取消し済み（{prescriptions.VOID_KINDS.get(rx['void_kind'], rx['void_kind'])}）"


def _line_text(line):
    parts = [line["drug_name"]]
    for value in (line["dose"], line["usage"]):
        if value:
            parts.append(value)
    if line["days"]:
        parts.append(f"{line['days']}日分")
    return " ".join(parts)


def full_text(rx):
    """The whole prescription as copyable text; a voided one says so first. The patient's name is added at the copy boundary."""
    lines = []
    if rx["voided_at"] is not None:
        lines.append(_voided_head(rx))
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
    """One drug line of the prescription as copyable text; ``position`` counts the lines from 1."""
    if type(position) is not int or not 1 <= position <= len(rx["lines"]):
        raise ValueError("not_found")
    return _line_text(rx["lines"][position - 1])


def _by_drug(lines):
    """Lines keyed by drug name and its occurrence, so two lines of the same drug stay two lines."""
    keyed, seen = {}, {}
    for line in lines:
        occurrence = seen.get(line["drug_name"], 0)
        seen[line["drug_name"]] = occurrence + 1
        keyed[(line["drug_name"], occurrence)] = line
    return keyed


def _shown(value):
    return value if value not in (None, "") else "（空）"


def compare_lines(previous, current):
    """Line-level difference by drug name: added / not written this time / changed (before → after)."""
    before, after = _by_drug(previous), _by_drug(current)
    out = []
    for key, line in after.items():
        if key not in before:
            out.append(f"追加 {_line_text(line)}")
            continue
        old = before[key]
        changes = [f"{label} {_shown(old[field])} → {_shown(line[field])}"
                   for field, label in (("dose", "用量"), ("usage", "用法"), ("days", "日数"))
                   if _shown(old[field]) != _shown(line[field])]
        if changes:
            out.append(f"変更 {key[0]}（{'、'.join(changes)}）")
    for key, line in before.items():
        if key not in after:
            out.append(f"今回の処方に記載なし {_line_text(line)}")
    return out


def _previous(db, rx, *, same_source):
    """The effective prescription issued just before this one, of the same source when asked."""
    source = " AND source_id=?" if same_source else ""
    return db.execute(
        f"SELECT prescription_id FROM pharmacy_prescriptions WHERE patient_id=? AND {prescriptions.EFFECTIVE} "
        f"AND prescription_id<>? AND (issued_on<? OR (issued_on=? AND prescription_id<?)){source} "
        "ORDER BY issued_on DESC, prescription_id DESC LIMIT 1",
        (rx["patient_id"], rx["prescription_id"], rx["issued_on"], rx["issued_on"], rx["prescription_id"],
         *((rx["source_id"],) if same_source else ()))).fetchone()


def diff_text(db, rx):
    """The difference from the previous effective prescription of the same source (or patient) as copyable text."""
    query = (_previous(db, rx, same_source=True) if rx["source_id"] else None) or _previous(db, rx, same_source=False)
    head = []
    if rx["voided_at"] is not None:
        head.append(_voided_head(rx))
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
    patient = db.execute("SELECT name FROM patients WHERE patient_id=?", (rx["patient_id"],)).fetchone()
    text = f"患者名 {patient['name']}\n" + text
    # The record writes the patient, prescription, copy format (as the fieldset), actor and time; the text itself
    # is not kept. The output format column only knows print and csv: a copy is a print-like output.
    homecare_outputs.record_output(db, actor, "pharmacy.prescription.copy-text",
                                   {"patient_id": rx["patient_id"], "prescription_id": prescription_id, "copy_format": fmt},
                                   "print", fmt, len(rx["lines"]))
    return {"text": text, "format": fmt, "prescription_id": prescription_id}


def copy_text(db, prescription_id, fmt, position=None, *, actor):
    """Copyable text of one prescription; if the output record cannot be written, no text comes back."""
    with transaction(db):
        return copy_text_tx(db, prescription_id, fmt, position, actor=actor)

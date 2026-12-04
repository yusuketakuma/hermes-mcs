"""Format grounded clinical values without database or transport operations."""

import re

import clinical_values
import clinical_medication_text
from mcs_util import search_fold


def medication_display_name(item, *, body=None):
    """Medication name and dose wording shared by legacy and grouped summaries."""
    name, dose = str(item["name"]), item.get("dose")
    if not isinstance(dose, str) or not dose.strip():
        return name + (f" {dose}" if dose else "")
    span = item.get("evidence_span")
    if isinstance(item.get("span"), dict):
        span = [item["span"].get("start"), item["span"].get("end")]
    if clinical_medication_text.medication_source_dose_unrecorded(
            body, name, evidence=item.get("evidence"), evidence_span=span):
        return f"{name}（用量要確認: {dose}）"
    folded_name, folded_dose = search_fold(name), search_fold(dose)
    if not re.search(r"(?<![0-9.])" + re.escape(folded_dose) + r"(?![0-9.a-z])", folded_name):
        return f"{name} {dose}"
    return f"{name}（用量要確認: {dose}）"


def item_scope(item, context, surface=None):
    body, name, default = context
    if body is None:
        return default  # retained parsed-only callers have no original body
    return clinical_values.patient_item_scope(item, body, patient_name=name, surface=surface, default=default)


def room_subject(item, context, surface=None, subject="patient"):
    """A group room never proves the patient by default: an unattributed record reads as its source scope."""
    if subject == "patient" and context[2] != "patient" \
            and (scope := item_scope(item, context, surface)) in ("family", "other", "unknown"):
        return scope
    return subject


def scoped_vitals(values, context):
    """The rollup's current-reading filter, so a changed value (98%から88%) shows its current side."""
    body, name, default = context
    if body is None:
        return values
    # a card shows only readings its own body supports
    values = clinical_values.patient_current_vitals(values, body, patient_name=name, unmentioned=False)
    if default != "patient":
        values = {key: value for key, value in values.items()
                  if item_scope({}, context, str(value)) == "patient"}
    return values


def vital_line(llm: dict | None, v1: dict, body=None, *, patient_name=None, default="patient"):
    selected = llm is not None
    llm = llm or {}
    lv = llm.get("vitals") if isinstance(llm.get("vitals"), dict) else {}
    vv = v1.get("vitals") if isinstance(v1.get("vitals"), dict) else {}
    # A missing LLM key may be an intentional subject/time exclusion.
    # Keep a reading intact; never construct a BP pair across sources.
    vit = lv if selected else vv
    vit = scoped_vitals(vit, (body, patient_name, default))
    if not vit:
        return None
    parts = []
    if vit.get("sbp") is not None or vit.get("dbp") is not None:
        # a half-extracted pair renders its known side only — never
        # the literal "None" in a clinical line
        sbp, dbp = vit.get("sbp"), vit.get("dbp")
        parts.append(f"BP {'?' if sbp is None else sbp}"
                     f"/{'?' if dbp is None else dbp}")
    for k, lab in (("bt", "BT"), ("hr", "HR"), ("rr", "RR"),
                   ("spo2", "SpO2"), ("bs", "BS")):
        if vit.get(k) is not None:
            parts.append(f"{lab} {vit[k]}")
    return "バイタル: " + "  ".join(parts) if parts else None

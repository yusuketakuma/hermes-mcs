"""ルール抽出（extract_v1）の信号を、LLM 抽出と同じ正規化経路へ入れる候補項目と必須カテゴリに変換する。"""
from __future__ import annotations

import re


# extract_v1 fields that signal a mandatory category inside one text
# span.  Used to catch a model verdict of "none" that deterministic
# evidence contradicts.
_V1_CATEGORY_FIELDS = {
    "medication": ("medications", "rx_actions", "med_periods"),
    "adherence_administration": ("adherence_flags",),
    "vital_lab": ("vitals",),
    "request_pending": ("requests",),
    "care_event": ("events", "visit_date", "next_planned"),
}


def _symptom_names(source, names):
    """Keep symptom reports; an explicit PRN instruction alone is not a symptom report."""
    import rules_message
    result = []
    for name in names:
        if not isinstance(name, str) or not name:
            continue
        for match in re.finditer(re.escape(name), source):
            if rules_message.symptom_is_drug_class(source, match.end()):
                continue
            tail = re.split(r"[。！？!?;；\n]", source[match.end():], maxsplit=1)[0]
            contingency = re.match(
                r"\s*(?:(?:の)?(?:時(?!間|刻|期|点|々)|とき(?!どき))(?:に|には|は|のみ|だけ)?|"
                r"が(?:出た|ある|生じた)(?:場合|とき|時)(?:に|は)?)", tail)
            medicine = re.search(r"使用|服用|内服|服薬|頓服|投与|飲(?:む|ん|み)", tail)
            reported = re.search(
                r"(?:使用|服用|内服|頓服|投与)(?:した|しました|済)|飲んだ|飲みました|"
                r"現在|持続|続いて|悪化|強い|ない|ありません|不明", tail)
            if contingency and medicine and not reported:
                continue
            result.append(name)
            break
    return result


def _v1_hint_items(source: str, posted_at: str) -> list:
    """Deterministic extract_v1 signals converted to candidate items.

    They enter the same normalisation path as model output with
    provenance ``extract_v1`` — union, never replacement.
    """
    import rules_message
    hints = rules_message.extract_message(source, posted_at or "")
    if not isinstance(hints, dict):
        return []
    items = []

    def add(kind, statement, quote):
        if isinstance(statement, str) and statement.strip():
            items.append({"kind": kind, "statement": statement.strip(),
                          "evidence_quote": quote
                          if isinstance(quote, str) else None})

    for med in hints.get("medications") or []:
        if isinstance(med, dict):
            add("medication_exposure",
                " ".join(p for p in (str(med.get("name") or ""),
                                     str(med.get("dose") or "")) if p),
                med.get("name"))
    for name in _symptom_names(source, list(rules_message.symptom_matches(source))):
        add("symptom_state", str(name), name)
    vit = hints.get("vitals")
    if isinstance(vit, dict):
        for key, value in vit.items():
            add("vital_lab", f"{key} {value}", str(value))
    for flag in hints.get("adherence_flags") or []:
        add("adherence_administration", str(flag), flag)
    for req in hints.get("requests") or []:
        if isinstance(req, dict):
            add("request_pending", str(req.get("kind") or "request"),
                req.get("ctx"))
    return items


def _v1_category_signals(source: str, posted_at: str) -> set:
    """Mandatory categories with a deterministic extract_v1 signal."""
    import rules_message
    hints = rules_message.extract_message(source, posted_at or "")
    if not isinstance(hints, dict):
        return set()
    signals = {category for category, fields in _V1_CATEGORY_FIELDS.items()
            if any(hints.get(field) for field in fields)}
    if _symptom_names(source, list(rules_message.symptom_matches(source))):
        signals.add("symptom_state")
    return signals

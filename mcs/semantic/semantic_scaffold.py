"""Extraction-layer facts as candidate scaffolding for semantic fact extraction.

The local model produces the concrete extraction buckets (meds/symptoms/
requests/patient_context/labs) nearly as well as cloud did, while the
abstract epistemic fact schema starves it.  Handing the model the concrete
candidates to verify and convert is a much easier task than generating
from nothing, so a message with a current extraction offers its bucket
items as one-line candidates — without their evidence quotes, whose
re-derivation from the source text the extraction validation enforces.
"""
from __future__ import annotations

import hashlib
import json

# Candidates are a hint, not the payload: cap them so a dense extraction
# cannot inflate the prompt beyond the local context or generation budget.
# The provenance hash recorded in producer_evidence is taken after truncation.
MAX_CANDIDATES = 12


def _medline(item):
    name = item.get("name")
    if not isinstance(name, str) or not name:
        return None
    parts = [f"薬剤 {name}"]
    if item.get("dose"):
        parts.append(str(item["dose"]))
    if item.get("action") and item["action"] != "none":
        parts.append(str(item["action"]))
    if item.get("status"):
        parts.append(str(item["status"]))
    if item.get("negated"):
        parts.append("否定の文脈かもしれない")
    return " ".join(parts)


def _symptomline(item):
    text = item.get("text")
    if not isinstance(text, str) or not text:
        return None
    parts = [f"症状・状態 {text}"]
    if item.get("status"):
        parts.append(str(item["status"]))
    if item.get("negated"):
        parts.append("否定の文脈かもしれない")
    return " ".join(parts)


def _requestline(item):
    action = item.get("action")
    if not isinstance(action, str) or not action:
        return None
    parts = [f"依頼・問い合わせ {action}"]
    if item.get("to") and item["to"] != "不明":
        parts.append(f"宛先{item['to']}")
    if item.get("due_text"):
        parts.append(str(item["due_text"]))
    elif item.get("due"):
        parts.append(str(item["due"]))
    return " ".join(parts)


def _contextline(item):
    text = item.get("text")
    if not isinstance(text, str) or not text:
        return None
    cat = item.get("category")
    parts = [f"背景・経過 {text}"]
    if isinstance(cat, str) and cat:
        parts.insert(0, f"[{cat}]")
    return " ".join(parts)


def _labline(item):
    name = item.get("name")
    if not isinstance(name, str) or not name:
        return None
    parts = [f"検査値 {name}"]
    if item.get("value") is not None:
        parts.append(str(item["value"]))
    if item.get("unit"):
        parts.append(str(item["unit"]))
    return " ".join(parts)


def scaffold_lines(extract_content) -> list:
    """One-line candidate statements from the extraction buckets, capped.

    Evidence quotes are deliberately not carried: subject and polarity
    hints are marked uncertain so the model judges them from the source.
    """
    if not isinstance(extract_content, dict):
        return []
    def own(item):
        # Non-patient subjects (a family member's medication, say) must not
        # surface as candidate lines at all: offered to the model they leak
        # into the patient's own facts regardless of the re-derivation rules.
        return isinstance(item, dict) and item.get("subject") in (None, "patient")
    lines = []
    for item in extract_content.get("meds") or []:
        if own(item):
            line = _medline(item)
            if line:
                lines.append(line)
    for item in extract_content.get("symptoms") or []:
        if own(item):
            line = _symptomline(item)
            if line:
                lines.append(line)
    for item in extract_content.get("requests") or []:
        if own(item):
            line = _requestline(item)
            if line:
                lines.append(line)
    for item in extract_content.get("patient_context") or []:
        if own(item):
            line = _contextline(item)
            if line:
                lines.append(line)
    for item in extract_content.get("labs") or []:
        if own(item):
            line = _labline(item)
            if line:
                lines.append(line)
    return lines[:MAX_CANDIDATES]


def lines_hash(lines: list) -> str:
    """Canonical hash of the capped candidate list, recorded as provenance only."""
    # Never an input identity: the fingerprint and input generation do not change
    # when extraction-layer candidates do — the hash only says what was offered.
    return hashlib.sha256(json.dumps(
        lines, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()


def message_scaffold(db, message_id: int):
    """(lines, hash) of the current extraction's candidates for one message.

    (None, "none") when there is no usable extraction — no artifact, an
    unreadable one, or buckets all empty; the caller falls back to the
    plain prompt. The hash is provenance for producer_evidence — never
    part of the fingerprint or input generation."""
    from mcs_queries import current_extract_pred
    row = db.execute(
        "SELECT a.content FROM artifacts a JOIN messages m ON m.message_id=a.message_id "
        "WHERE a.kind='extract_llm' AND a.message_id=? "
        f"{current_extract_pred()} ORDER BY a.artifact_id DESC LIMIT 1",
        (message_id,)).fetchone()
    if row is None:
        return None, "none"
    try:
        content = json.loads(row["content"] or "{}")
    except (ValueError, TypeError, RecursionError):
        return None, "none"
    lines = scaffold_lines(content)
    if not lines:
        return None, "none"
    return lines, lines_hash(lines)


def scaffold_section(lines: list) -> str:
    """The prompt section presenting the candidates, with the re-derivation rules."""
    body = "\n".join(f"- {line}" for line in lines)
    return (
        "参考候補（別の抽出器の未検証の結果です）:\n"
        f"{body}\n"
        "上記は未検証の候補です。各行について原文と照合し、正しければ事実候補へ変換してください。\n"
        "証拠引用は必ず本文から一字一句そのまま取り直し、候補の文言を引用に使わないでください。\n"
        "主体（本人か家族か）と否定か肯定かは候補から写さず、必ず原文の文脈から判断してください"
        "（候補は家族の薬を本人のものと取り違えたり、否定文脈を肯定としたりすることがあります）。\n"
        "候補に無い事実も本文から抽出し、原文と食い違う候補は無視してください。\n")

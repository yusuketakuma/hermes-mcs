"""抽出項目の許容値・自由文の上限・出来事の手がかりなど、検証が共有する語彙を定める。"""
import re

import rules_message

_VITAL_KEYS = {"bt", "hr", "rr", "sbp", "dbp", "spo2", "bs"}


# Free-text fields (summary/points): the model sometimes parrots JSON
# fragments or slips into another language's output — structural
# characters never belong in a Japanese one-liner.
_BAD_TEXT = re.compile(r'[{}\[\]"\n\r\t]')
SUMMARY_MAX_CHARS = 60
POINT_MAX_CHARS = 40


def _cap(v, maxlen: int):
    """Length-bound an optional string field; non-strings pass as-is
    (type checks happen at the call site)."""
    return v[:maxlen] if isinstance(v, str) else v


def _clean_text(v, maxlen: int) -> str | None:
    """Reject invalid or overlength free text without cutting off its qualifiers."""
    if not isinstance(v, str):
        return None
    s = v.strip()
    if not s or len(s) > maxlen or _BAD_TEXT.search(s):
        return None
    return s


_RX_ACTS = {"start", "stop", "change", "decrease", "increase", "none", None}

_EVENTS = {"visit", "exam", "admission", "discharge", "transfer", "fall",
           "eol", "care", "family_contact", "prescription_inquiry", "other"}

# Discrete clinical events must be grounded in the target body — the
# model sometimes lifts an event from thread context or invents one
# (Jev audit: events are the largest NO_MATCH class). Unlisted kinds
# (care/family_contact/other) stay ungrounded: their cues are too
# broad for a keyword check to falsify.
EVENT_CUES = {
    "eol": re.compile(
        r"看取り|逝去|死去|永眠|お亡くなり|亡くな(?:っ|り)|死亡|息を引き取|"
        r"心肺停止|心停止|呼吸停止|終末期|臨終|旅立|安らか|緩和ケア|"
        r"ACP|モルヒネ|オピオイド"),
    "fall": re.compile(r"転倒|転落|滑落|落ち(?:た|て|る)|倒れ"),
    "admission": re.compile(r"入院|搬送|救急|急性期"),
    "discharge": re.compile(r"退院|出院|退所|退館"),
    "transfer": re.compile(r"転院|転棟|転所|搬送|施設間|移動|移り"),
    "exam": re.compile(
        r"外来|" + rules_message.ENCOUNTER_CUE + r"|受診|検査|採血|レントゲン|エコー|心電図|"
        r"CT|MRI|血液検査|尿検査|処置"),
    "visit": re.compile(r"訪問|往診|来訪|訪れ|伺|参り|到着|向かい|家に来"),
    # A bare 照会/疑義 is mostly not about a prescription (T9: 3/3 false cues);
    # only 疑義照会, 処方提案 or an inquiry in the same clause as 処方/薬 counts.
    "prescription_inquiry": re.compile(
        # clause spans are bounded so one long clause cannot scan quadratically
        r"疑義照会|処方提案|(?:処方|薬(?!剤師|局|師))[^。、，,;；！？!?\n]{0,200}照会"
        r"|照会[^。、，,;；！？!?\n]{0,200}(?:処方|薬(?!剤師|局|師))"),
}

_MED_STATUSES = {"current", "past", "planned"}

_MED_SUBJECTS = {"patient", "family", "other"}

_SYM_STATUSES = {"new", "ongoing", "resolved", "past"}

# schema v4 detail fields — present-but-invalid enum drops the ITEM
# (never normalize a guess); absent stays absent.
_RX_ROUTES = {"oral", "topical", "injection", "infusion",
              "inhalation", "tube", "other"}

_SYM_SEVERITY = {"mild", "moderate", "severe"}

# descriptive, not safety-bearing: an invalid kind omits the KEY, the
# request item survives (unlike status/negated, which drop the item)
_REQ_KINDS = {"request", "question", "self_plan"}

_REPLY_KINDS = {"ack", "intent", "progress", "answer", "done", "cancel"}

_LAB_FLAGS = {"high", "low"}

_DUE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _valid_date(text: str) -> bool:
    if not _DUE_RE.match(text):
        return False
    from datetime import date
    try:
        date.fromisoformat(text)
        return True
    except ValueError:
        return False

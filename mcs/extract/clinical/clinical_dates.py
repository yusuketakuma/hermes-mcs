"""投稿本文に書かれた日付を読み取り、測定日として使えるかを判定する。"""
import re
import unicodedata
from datetime import date


_DATE = re.compile(r"(?<!\d)(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?(?!\d)")


_MONTH_DAY = re.compile(r"(?<![\d/年-])(\d{1,2})[/月](\d{1,2})日?(?![\d/])")


_BP_DATE_LABEL = re.compile(r"(?:BP|血圧)", re.I)
_BP_DATE_LETTER = re.compile(r"[A-Za-z]", re.I)


def _has_bp_date_prefix(text: str, start: int) -> bool:
    # Candidate prefixes have disjoint trailing whitespace runs, so walking
    # backward avoids repeatedly scanning and copying the entire source.
    pos = start
    while pos and text[pos - 1].isspace():
        pos -= 1
    if pos and text[pos - 1] in ":：は":
        pos -= 1
    label_start = pos - 2
    return (label_start >= 0 and _BP_DATE_LABEL.fullmatch(text, label_start, pos) is not None
            and (label_start == 0 or _BP_DATE_LETTER.fullmatch(text, label_start - 1, label_start) is None))


def _is_unambiguous_bp_date_marker(text: str, start: int, end: int) -> bool:
    # Only exclude a labelled pair that cannot also be a calendar date.
    pair = unicodedata.normalize("NFKC", text[start:end])
    if (not re.fullmatch(r"[0-9]{2}/[0-9]{2}", pair)
            or not _has_bp_date_prefix(text, start)
            or end < len(text) and unicodedata.normalize("NFKC", text[end]) in "0123456789/日月"):
        return False
    month, day = map(int, pair.split("/"))
    try:
        date(2000, month, day)
    except ValueError:
        return True
    return False


def written_day(text) -> tuple | None:
    """A comparable key for the one date a text writes: ("ymd", date) for a full
    date (2026-10-01, 2026/10/1 and 2026年10月1日 are one day) or ("md", month,
    day) for a date written without its year. 不明/未確認, an impossible date or
    two dates give None. A year is never guessed, so the two kinds never match."""
    if not isinstance(text, str):
        return None
    text = unicodedata.normalize("NFKC", text)
    full = list(_DATE.finditer(text))
    spans = [match.span() for match in _MONTH_DAY.finditer(text)
             if _is_unambiguous_bp_date_marker(text, match.start(), match.end())]
    # Keep offsets and surrounding text intact; removing dates first could
    # join an unrelated BP label and a later date-like fragment.
    masked, pos = [], 0
    for start, end in spans:
        masked.extend((text[pos:start], " " * (end - start)))
        pos = end
    masked.append(text[pos:])
    short = list(_MONTH_DAY.finditer(_DATE.sub("", "".join(masked))))
    try:
        if len(full) == 1 and not short:
            return ("ymd", date(*map(int, full[0].groups())))
        if len(short) == 1 and not full:
            month, day = map(int, short[0].groups())
            date(2000, month, day)          # a leap year: only checks the month/day exists
            return ("md", month, day)
    except ValueError:
        return None
    return None


_NON_MEASUREMENT_DAY = re.compile(
    r"(?:作成|発行|記載|入力|登録|投稿|送信|印刷|報告|予約|予定)(?:年月日|日時|日)"
    r"|生年月日|誕生日|出生(?:年月日|日時|日)"
)


def measurement_day(text) -> tuple | None:
    """Keep a single written date unless its quote also names a nonmeasurement date role."""
    # A mixed quote stays unresolved even when another date could be the measurement date.
    if not isinstance(text, str) or _NON_MEASUREMENT_DAY.search(unicodedata.normalize("NFKC", text)):
        return None
    return written_day(text)


def absolute_date(text: str) -> str | None:
    """occurred_at only when the original expression already carries an
    absolute date — relative/ambiguous text stays null and the raw
    time_text preserves it (spec §15.2)."""
    if not isinstance(text, str):
        return None
    m = re.match(r"^\s*(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", text)
    if not m:
        return None
    y, mo, d = int(m[1]), int(m[2]), int(m[3])
    if not (2000 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31):
        return None
    from datetime import date
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None

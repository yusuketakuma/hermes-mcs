"""Patient-scoped stored items and quote-bound vital candidates."""

import re
import unicodedata
import clinical_scope

from mcs_util import locate_quote_span
# patient_context_projection (owned elsewhere) still imports these names from here.
from clinical_dates import _is_unambiguous_bp_date_marker as _is_unambiguous_bp_date_marker, written_day as written_day
from clinical_medication_text import medication_source_dose_unrecorded as medication_source_dose_unrecorded


def patient_item_scope(item, body, *, patient_name=None, surface=None, default="patient"):
    """Resolve one stored item's original span before using it as patient current data."""
    if not isinstance(item, dict) or not isinstance(body, str):
        return "unknown"
    quote = item.get("evidence")
    if not isinstance(quote, str) or not quote.strip():
        quote = surface
    span = locate_quote_span(body, quote) if isinstance(quote, str) and quote.strip() else None
    if span is None:
        # Older parsed artifacts did not require a literal quote. Preserve
        # that contract only when the source has no explicit other-person
        # or noncurrent scope; a mixed source cannot prove an unlocated item.
        if not body:
            return "unknown"  # no clause end to check (a non-empty body always has `$`)
        scopes = (clinical_scope.patient_source_scope(body, max(0, m.start() - 1), m.start(),
                                               patient_name=patient_name, default=default)
                  for m in re.finditer(r"[。！？!?;；、,\n]|$", body) if m.start() > 0)
        return "patient" if all(scope == "patient" for scope in scopes) else "unknown"
    # A full-sentence quote may start before its explicit subject. Locate the
    # item's own surface inside that quote, while retaining surrounding scope.
    anchors = (surface, item.get("value"))
    if surface and body[span[0]:span[1]].count(str(surface)) > 1:
        if item.get("value") is None or locate_quote_span(body[span[0]:span[1]], str(item["value"])) is None:
            return "unknown"
        anchors = (item.get("value"), surface)
    for anchor in anchors:
        inner = locate_quote_span(body[span[0]:span[1]], str(anchor)) if anchor is not None else None
        if inner is not None:
            span = (span[0] + inner[0], span[0] + inner[1])
            break
    return clinical_scope.patient_source_scope(body, *span, patient_name=patient_name, default=default)


def patient_current_vitals(values, body, *, patient_name=None, unmentioned=True):
    """Keep source-consistent vitals and the trusted unscoped legacy contract.
    ``unmentioned=False`` (the card) drops fields the body never names."""
    if isinstance(body, str):
        body, patient_name = fold_width(body), fold_width(patient_name)
    kept = _patient_vitals(values, body, patient_name)
    if isinstance(values, dict) and patient_item_scope({}, body, patient_name=patient_name) == "patient":
        # A source-labelled measurement overrides unscoped parsed compatibility.
        # Unmentioned/legacy fields keep their existing trusted-output contract.
        observed, grounded = set(), {}
        for match in _vital_numbers(body):
            label = _nearest_vital_label(body, *match.span())
            if label == "bp":
                side = _bp_side(body, *match.span())
                observed.update((side,) if side else ("sbp", "dbp"))
            elif label:
                observed.add(label)
                # The writer guard's label grammar (P72, 体温が36.5℃) also confirms an equal patient reading;
                # scope from the label start so an owner before it (ご家族のP72) is seen.
                starts = [m.start() for m, cls in _labels_before(body, match.start() - _VITAL_WIN_BACK, match.start())
                          if cls == label]
                if (type(values.get(label)) in (int, float) and values[label] == _bp_number(match[0])
                        and not _FLOW_AFTER.match(body, match.end())
                        and clinical_scope.patient_source_scope(body, max(starts) if starts else match.start(),
                                                         match.end(), patient_name=patient_name,
                                                         measurement=True) == "patient"):
                    grounded[label] = values[label]
            else:
                # A symptom whose place another vital's label took (脈拍 発熱 38.5) names no value, but the body
                # does mention its vital there: that field is not an unmentioned legacy one, so it is not kept.
                symptom = _SYMPTOM_BEFORE.search(body, max(0, match.start() - _VITAL_WIN_BACK), match.start())
                if symptom is not None:
                    observed.add(symptom.lastgroup)
        legacy = ({key: value for key, value in values.items() if key not in observed}
                  if unmentioned else {})
        return _possible({**legacy, **_current_only(grounded, body, patient_name), **kept})
    return _possible(kept)


# The one width normalization every vital reading uses. Full-width ASCII (U+FF01-FF5E) and the ideographic
# space become their half-width forms one character for one, so a position in the folded text is the same
# position in the original and a quote is cut from the original there. Circled, superscript and subscript
# digits (①, ², ₂) stay as written: they are no part of a reading.
_WIDTH = {code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)} | {0x3000: 0x20}


def fold_width(text):
    """Text with full-width ASCII and the ideographic space in half width, character for character."""
    return text.translate(_WIDTH) if isinstance(text, str) else text


# The values each vital can physiologically take: a value outside them is a number of something else, never
# that vital's reading. Blood pressure keeps vital_match_values' range (a 40/20 shock reading stays).
_POSSIBLE = {"bt": (30, 45), "hr": (20, 300), "rr": (4, 80), "spo2": (50, 100),
             "sbp": (30, 300), "dbp": (10, 200), "bs": (10, 2000)}


def _possible(vitals: dict) -> dict:
    """The vitals whose value lies inside its vital's physiological range."""
    return {key: value for key, value in vitals.items()
            if key not in _POSSIBLE or type(value) not in (int, float)
            or _POSSIBLE[key][0] <= value <= _POSSIBLE[key][1]}


def _current_only(vitals: dict, body: str, patient_name=None) -> dict:
    """Leave out oxygen-flow numbers and readings superseded by explicitly current ones."""
    def superseded(key, value):
        if key not in _VITAL_CLASS or type(value) not in (int, float):
            return False
        spans = [m.span() for m in _vital_numbers(body) if _bp_number(m[0]) == value]
        return bool(spans) and (all(_FLOW_AFTER.match(body, end) for _, end in spans)
                                or _vital_superseded(body, _VITAL_CLASS[key], spans, patient_name))
    return {key: value for key, value in vitals.items() if not superseded(key, value)}


def request_action_key(value):
    """Normalize request inflections and particles without replacing its object or clinical action."""
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", value).casefold())
    for old, new in (("ご確認", "確認"), ("確かめ", "確認"), ("知らせ", "連絡")):
        text = text.replace(old, new)
    text = re.sub(r"(?:を|の|について)(?=確認|連絡|中止|開始|提出|送付|教え|調べ|報告|処方|服用|投与)", "", text)
    return re.sub(r"してください|して下さい|ください|下さい|を?お願いします|を?お願い|します$|する$|[、,]", "", text)


# Explicit clinical findings whose counts are not measurements, matched in any case (PVC, pvc, ＰＶＣ). Half-width
# katakana is not folded (ﾊﾞ is two characters for one), so its spelling is listed as written (ｼｮｰﾄﾗﾝ).
_FINDING_WORDS = ("不整脈", "期外収縮", "pvc", "pac", "vpc", "apc", "short run", "shortrun",
                  "ショートラン", "ｼｮｰﾄﾗﾝ", "結滞", "欠滞", "段脈")
_FINDING = re.compile("|".join(map(re.escape, _FINDING_WORDS)), re.I)
# Words that only contain a label (期外収縮's 収縮, 二段脈's 脈, 頻脈's 脈, 低血糖's 血糖) never name a reading.
_NOT_LABEL_WORDS = (*_FINDING_WORDS, "静脈", "動脈", "整脈", *clinical_scope.SYMPTOMS)


def _outside_words(pattern: str, words=_NOT_LABEL_WORDS) -> str:
    """The label grammar outside the given words that only contain it."""
    plain = re.compile(pattern)
    inside = sorted({(rf"(?<={re.escape(word[:m.start()])})" if m.start() else "") + re.escape(word[m.start():])
                     for word in words for m in plain.finditer(word)})
    return rf"(?!{'|'.join(inside)})(?:{pattern})" if inside else pattern


# A vital's label is written before its value (脈は48 / 血圧120/80); a unit after it (98℃, 120/80mmHg) is no
# label, see _VITAL_UNITS. sbp/dbp share the 血圧 class — position inside the N/M pair decides which.
# A unit of no vital after a number (25mg, 20G, 20mL): that number is a dose or a device size, not a reading.
_OTHER_UNIT = r"[ \t]*(?:(?:mg|μg|mcg|g|G|mL|ml|kg|cm|mm(?!Hg)|Fr|cc)(?![A-Za-z])|単位|錠|包|本|枚|滴)"
_LABEL_GRAMMAR = {
    # Bare T and R (T36.8 P72 R18) only right before a reading of their own: not T-Bil, T4, T 25mg, R 20G or a
    # right arm's R132/78.
    "bt":   rf"体温|BT|Bt|bt|KT|(?<![A-Za-z])T(?=[ \t:：]?\d{{2}}(?:[.．]\d)?(?![\d.．]|[/／]\d)(?!{_OTHER_UNIT}))",
    # Bare P (BT36.5 P72) — not the P of BP/SpO2/PM.
    "hr":   r"脈拍|脈|心拍|HR|Hr|hr|(?<![A-Za-z])P(?![A-Za-z])",
    "rr":   rf"呼吸|RR|Rr|rr|(?<![A-Za-z])R(?=[ \t:：]?\d{{1,2}}(?![\d.．]|[/／]\d)(?!{_OTHER_UNIT}))",
    "bp":   r"血圧|BP|Bp|bp|収縮|拡張",
    # SpO₂ keeps its subscript two: only full-width letters are folded, never a subscript into a digit.
    "spo2": r"SpO[2₂]|Spo[2₂]|SPO[2₂]|spo[2₂]|酸素飽和|酸素",
    "bs":   r"血糖|BS|Bs|bs|Glu|glu|血糖値",
}
_VITAL_LABELS = {cls: re.compile(_outside_words(pattern)) for cls, pattern in _LABEL_GRAMMAR.items()}
# A word written with a label (頻脈, 段脈, 低血糖, 期外収縮) mentions that vital without labelling a value; the
# 脈 of a vein, an artery or a rhythm (静脈, 動脈, 不整脈) mentions no pulse.
_VITAL_MENTIONS = {cls: re.compile(_outside_words(pattern, ("静脈", "動脈", "整脈")))
                   for cls, pattern in _LABEL_GRAMMAR.items()}
# A symptom of one vital written right before a value, with only the separators rules reads (頻脈 120,
# 発熱:38.5, 低血糖54), names that vital when no label does; with other words between (脈拍 発熱あり 72) it
# names nothing. Findings (段脈, 不整脈) and symptoms of no one vital (呼吸困難) are not here.
_VITAL_SYMPTOMS = {"bt": ("発熱", "高熱", "微熱"), "hr": ("頻脈", "徐脈", "頻脈傾向", "徐脈傾向"), "rr": ("頻呼吸",),
                   "spo2": ("低酸素",),
                   "bs": ("低血糖",)}
_SYMPTOM_BEFORE = re.compile(
    "(?:" + "|".join(rf"(?P<{cls}>{'|'.join(words)})" for cls, words in _VITAL_SYMPTOMS.items()) + r")[:：は]?\s*$")
_LABEL_SYMPTOM_GAP = re.compile(r"[\s:は]*")
# Units right after a value (98℃, 120/80mmHg): the vital of an unlabelled number for _nearest_vital_label.
_VITAL_UNITS = {"bt": re.compile(r"℃|°C"), "bp": re.compile(r"mmHg")}
# The unit written right after a reading in validation (_written_as): it confirms a key of its own vital where no
# label precedes the reading, and contradicts a key of another vital wherever it is. 回/分 is a pulse's or a
# respiration's alike: the model's key decides which.
_UNIT_AFTER = re.compile(
    r"[ \t]*(?:(?P<bt>℃|°C)|(?P<bp>mmHg)|(?P<rate>(?:回|拍)?[ \t]*[/／][ \t]*分|bpm)|(?P<spo2>[%％]))")
_UNIT_CLASSES = {"bt": {"bt"}, "bp": {"bp"}, "rate": {"hr", "rr"}, "spo2": {"spo2"}}
# The only words that may sit between a finding and a number for the number to be another label's
# reading (脈拍 不整脈なし 72, 脈拍 不整脈あり 88). Anything else, including nothing (PVC 40) and a
# denied or questioned absence (不整脈なしではない 20, 不整脈なしか 40), keeps the number the finding's.
_FINDING_ABSENT = re.compile(
    r"\s*(?:[はも:][ \t]*)?(?:な[しく]|ない|無[しく]|認め(?:ず|ない|ません)|[み見]られ(?:ず|ない|ません)|ありません|\([ \t]*[-−ー][ \t]*\))[\s、,:]*")
_FINDING_PRESENT = re.compile(r"\s*(?:[はが:][ \t]*)?(?:あり|有り|\([ \t]*\+[ \t]*\))[\s、,:]*")
# A count, a run, a rate, a range or a duration after the number (20回, 40個, 40拍/分, 3連発, 50発/分,
# 40/h, 60～70回, 20秒) is a finding's. After an absent finding a pulse rate (72/分, 72回/分, 72bpm) is not.
_FINDING_COUNT_AFTER = re.compile(
    r"[ \t]*(?:回|個|拍|連発|発|beats?|/[ \t]*(?:分|min|h|hr|時)|[~〜\-]|秒|分間)", re.I)
_PULSE_RATE_AFTER = re.compile(r"[ \t]*(?:(?:回|拍)?[ \t]*/[ \t]*(?:分|min)|bpm)", re.I)
# The finding's own count before the number (PVC 2回 72): the later number is not the finding's.
_FINDING_OWN_COUNT = re.compile(r"\s*(?:[がは:][ \t]*)?[0-9]+[ \t]*(?:回|個|連発|発|拍)[\s、,:]*")
# A finding and its own count between a label and its value (脈拍 PVC 2回 72) leave the label the value's.
_FINDING_WITH_COUNT = re.compile(rf"(?:{_FINDING.pattern})(?:{_FINDING_OWN_COUNT.pattern})?", re.I)
_VITAL_CLASS = {"bt": "bt", "hr": "hr", "rr": "rr",
                "sbp": "bp", "dbp": "bp", "spo2": "spo2", "bs": "bs"}
_VITAL_WIN_BACK = 14
_VITAL_WIN_FWD = 8
# How far after a label search ends the text stays in view: T and R are labels only with their reading after
# them (R 18, not R 20G), so a search that ends at a reading must not cut the body there.
_LABEL_VIEW = 2 * _VITAL_WIN_FWD


def _labels_before(body: str, start: int, end: int):
    """(match, class) of each vital label between start and end, read with the body after end in view."""
    return [(m, cls) for cls, rx in _VITAL_LABELS.items()
            for m in rx.finditer(body, max(0, start), end + _LABEL_VIEW) if m.end() <= end]


def _reading_span(body: str, s: int, e: int):
    """The whole written reading of a number: its 120/80 pair, else the number itself."""
    for m in _BP_PAIR.finditer(body, max(0, s - 2 * _VITAL_WIN_FWD), min(len(body), e + 2 * _VITAL_WIN_FWD)):
        if (s, e) in (m.span(1), m.span(2)):
            return m.start(), m.end()
    return s, e


def _label_before(body: str, s: int):
    """Class of the label nearest before the reading starting at s, or None.

    A finding and its own count may stand between them (脈拍 PVC 2回 72), and so may the label's earlier
    values (SpO2 98%から88%, 朝BP180/100、夕120/80). A value written before a finding there has taken the
    label (脈拍72、不整脈なし 20), and a word naming another vital (血圧低下 頻脈 130, SpO2 90%台 発熱38.5)
    leaves the reading's vital undecided: either way this reading has none."""
    # search the window inside the body, not a slice of it: a slice cuts
    # 'BP' to a bare 'P' whose look-behind can no longer see the 'B', and
    # a bare 'T' whose look-ahead can no longer see its reading (T36.8)
    best = max(((m.end(), cls) for m, cls in _labels_before(body, s - _VITAL_WIN_BACK, s)),
               key=lambda label: label[0], default=None)
    if best is None:
        return None
    findings = list(_FINDING_WITH_COUNT.finditer(body[best[0]:s]))
    gap = _FINDING_WITH_COUNT.sub(lambda m: " " * len(m[0]), body[best[0]:s])
    if (findings and next(_vital_numbers(gap[:findings[-1].start()]), None)
            or any(rx.search(gap) or any(word in gap for word in _VITAL_SYMPTOMS.get(cls, ()))
                   for cls, rx in _VITAL_MENTIONS.items() if cls != best[1])):
        return None
    return best[1]


def _named_before(body: str, s: int):
    """Class of the label before the reading starting at s, else of a symptom right before it (頻脈 120)."""
    label = _label_before(body, s)
    if label is not None:
        return label
    symptom = _SYMPTOM_BEFORE.search(body, max(0, s - _VITAL_WIN_BACK), s)
    # A symptom right after another vital's label stands in that label's place (脈拍 発熱 72, HR 発熱 120): it names
    # no value. After the label's own value or a comma it still does (BP 132/78 発熱 38.5, 脈拍、発熱38.5).
    if symptom is None or any(_LABEL_SYMPTOM_GAP.fullmatch(body, m.end(), symptom.start())
                              for m, _ in _labels_before(body, symptom.start() - _VITAL_WIN_BACK, symptom.start())):
        return None
    return symptom.lastgroup


def _nearest_vital_label(body: str, s: int, e: int):
    """Label class of the number — the label or symptom before its reading, else a unit right after it (a
    label after the number belongs to the NEXT reading: 血圧120/80 脈60)."""
    s, e = _reading_span(body, s, e)
    label = _named_before(body, s)
    if label is not None:
        return label
    best = None
    for cls, rx in _VITAL_UNITS.items():
        fm = rx.search(body[e:e + _VITAL_WIN_FWD])
        if fm is not None and (best is None or fm.start() < best[0]):
            best = (fm.start(), cls)
    return best[1] if best else None


_BP_SLASH_AFTER = re.compile(r"\s*[/／]")
_BP_SLASH_BEFORE = re.compile(r"[/／]\s*$")


def _bp_side(body: str, s: int, e: int):
    """120/80: before the slash is systolic, after is diastolic."""
    # the same slash grammar as _BP_PAIR: blanks around the slash are allowed
    if _BP_SLASH_AFTER.match(body, e):
        return "sbp"
    if _BP_SLASH_BEFORE.search(body, max(0, s - _VITAL_WIN_BACK), s):
        return "dbp"
    return None


# One blood-pressure reading is a written 'A/B' whose nearest label is a
# blood-pressure label (BP/血圧/mmHg — never inferred from the values, so
# an unlabelled date such as 10/12 is not one) or an explicitly
# side-labelled single value.
# numbers follow the guard's own grammar (\d+ with an optional ./． decimal)
VITAL_NUMBER_TOKEN = r"\d+(?:[.．]\d+)?"
_BP_PAIR = re.compile(rf"(?<![\d.．])({VITAL_NUMBER_TOKEN})\s*[/／]\s*({VITAL_NUMBER_TOKEN})(?!\d)(?![.．]\d)")
_BP_SIDE_WORD = re.compile(r"(収縮期|拡張期)(?:血圧)?[^0-9]*$")


def _bp_readings(body: str, keep=None):
    """(pairs, side-labelled values) of the body's blood pressures; spans
    keep(start, end) rejects — another person's, say — are left out."""
    accept = keep or (lambda s, e: True)
    pairs = set()
    for m in _BP_PAIR.finditer(body):
        if _nearest_vital_label(body, m.start(1), m.end(1)) == "bp" \
                and accept(m.start(), m.end()):
            pairs.add((_bp_number(m[1]), _bp_number(m[2])))
    sides = {"sbp": set(), "dbp": set()}
    for m in re.finditer(rf"(?<![\d.．/／]){VITAL_NUMBER_TOKEN}(?![\d.．/／])", body):
        word = _BP_SIDE_WORD.search(body[max(0, m.start() - _VITAL_WIN_BACK):m.start()])
        if word and accept(*m.span()):
            sides["sbp" if word[1] == "収縮期" else "dbp"].add(_bp_number(m[0]))
    return pairs, sides


def _bp_number(text: str) -> float:
    """The guard's token value (full-width point folded, no rounding)."""
    return float(text.replace("．", "."))


def _bp_pair_unproven(body: str, sbp, dbp, keep=None) -> bool:
    """True when sbp and dbp come from the body's blood-pressure readings
    but no single reading carries both: a side holds several different
    values and this combination is never written as one reading. Values
    with no such structure keep the existing per-value contract."""
    pairs, sides = _bp_readings(body, keep)
    if (sbp, dbp) in pairs:
        return False
    systolic = {upper for upper, _ in pairs} | sides["sbp"]
    diastolic = {lower for _, lower in pairs} | sides["dbp"]
    if sbp not in systolic and dbp not in diastolic:
        return False
    return len(systolic) > 1 or len(diastolic) > 1


# A model's flat vitals carry no person or time: a reading that is another
# person's, conditional or planned is never the patient's current value.
_NOT_PATIENT_CURRENT = ("family", "other", "conditional", "planned", "past")


# Other times a reading can be written at; the nearest mark before it decides.
_OTHER_TIME = rf"午前|午後|朝|昼|夕方?|夜|{clinical_scope.PAST_MARK}|以前|過去|先週|先月|昨年"


def _vital_current(body: str, pos: int) -> bool:
    """Whether the nearest time mark before pos in its sentence is an explicitly current one."""
    left = max(body.rfind(mark, 0, pos) for mark in "。！？!?\n") + 1
    last = None
    for last in re.finditer(rf"{clinical_scope.CURRENT_MARK.pattern}|{_OTHER_TIME}", body[left:pos]):
        pass
    return last is not None and clinical_scope.CURRENT_MARK.fullmatch(last[0]) is not None


def _non_measure_hit(body: str, s: int, e: int) -> bool:
    """Whether the number is a clinical finding's count rather than a measurement."""
    # A pair (120/80) is judged as one reading, from where it starts to where it ends.
    s, e = _reading_span(body, s, e)
    findings = list(_FINDING.finditer(body, max(0, s - _VITAL_WIN_BACK), s))
    if not findings:
        return False
    finding = findings[-1]
    # Sentence-final punctuation ends the finding's noun phrase. A newline does
    # not: clinical notes often write 「不整脈:」 and its count on the next line.
    if re.search(r"[。!?]", body[finding.end():s]):
        return False
    # A label written after the finding names the number (不整脈あり、HR 88).
    if _labels_before(body, finding.end(), s):
        return False
    absent = _FINDING_ABSENT.fullmatch(body, finding.end(), s) is not None
    if (not absent or not _PULSE_RATE_AFTER.match(body, e)) and _FINDING_COUNT_AFTER.match(body, e):
        return True
    # A count is never written as a pair (BP 期外収縮多発 132/78); after an absent or present finding, or
    # after the finding's own count, the number is not the finding's (脈拍 不整脈あり 88, 脈拍 PVC 2回 72).
    return not ("/" in body[s:e] or absent or _FINDING_OWN_COUNT.fullmatch(body, finding.end(), s)
                or _FINDING_PRESENT.fullmatch(body, finding.end(), s))


def _vital_superseded(body: str, cls: str, spans, patient_name=None) -> bool:
    """True when the patient's same vital is explicitly reported as current and none of spans is that report."""

    def patient(start, end):
        return clinical_scope.patient_source_scope(body, start, end, patient_name=patient_name) == "patient"

    # Only the value's own same-vital readings of the patient count, never another person's equal value.
    own = [(s, e) for s, e in spans if _nearest_vital_label(body, s, e) == cls
           and patient(s, e)]
    if not own or any(_vital_current(body, s) for s, _ in own):
        return False
    # The patient's current report: a current reading (血圧は現在90/60), or a current
    # mention without one (現在の血圧は測定できませんでした, 現在 頻脈あり).
    return (any(not _non_measure_hit(body, *m.span())
                and _nearest_vital_label(body, *m.span()) == cls
                and _vital_current(body, m.start()) and patient(*m.span())
                for m in _vital_numbers(body))
            or any(_vital_current(body, m.start()) and patient(*m.span())
                   for m in _VITAL_MENTIONS[cls].finditer(body)))


_NON_VITAL_AFTER = re.compile(r"[ \t　]*(?:名|人|歳|才|か?月|ヶ月|年|日|時|分|回目|件|階|号|番|代)")


def _vital_numbers(body):
    # The 2 in SpO2 is part of the label, not a measurement.
    return (m for m in re.finditer(r"SpO2|(?P<number>\d+(?:[.．]\d+)?)", body, re.I)
            if m["number"] is not None and not _NON_VITAL_AFTER.match(body, m.end()))


_FLOW_AFTER = re.compile(r"[ \t　]*(?:[LＬlℓ](?![A-Za-z])|リットル)")


def grounded_vitals(body: str | None, vit: dict,
                  drops: dict | None = None) -> dict:
    """Keep each vital only where the body writes its value as that same vital, else drop it.

    A key is never moved to another vital ('脈は48' extracted as bs:48 is dropped, not made hr:48):
    a mislabelled vital shown as another one is clinically dangerous, and a value whose vital the
    body does not decide is left out. See _written_as for what decides it."""
    if not body or not vit:
        return vit
    # The person, labels, units and numbers are all read on one width-folded body (ＨＲ 72, １３２／７８).
    body = fold_width(body)
    toks = [(m.start(), m.end(), float(m.group().replace("．", ".")))
            for m in _vital_numbers(body)]
    issues = drops.setdefault("vitals", []) if drops is not None else []

    def note(s):
        if len(issues) < 6:
            issues.append(s)

    out, paired = {}, {}
    for k, val in vit.items():
        hits = [(s, e) for s, e, num in toks if num == val]
        if not hits:
            note(f"vitals.{k}={val:g} は本文に数値がありません")
            continue
        if not _possible({k: val}):
            note(f"vitals.{k}={val:g} は{k}としてありえない値です")
            continue
        # 酸素2L: a number followed by a flow unit is oxygen delivery, never a vital
        hits = [(s, e) for s, e in hits if not _FLOW_AFTER.match(body, e)]
        hits = [(s, e) for s, e in hits
                if clinical_scope.patient_source_scope(body, s, e) not in _NOT_PATIENT_CURRENT]
        if not hits:
            note(f"vitals.{k}={val:g} は本文では本人以外・条件付き・予定・過去の記述です")
            continue
        # Judge hit by hit, so the same value can still be a real pulse elsewhere in the body
        # (脈拍72。不整脈が72回…).
        hits = [(s, e) for s, e in hits if _written_as(body, s, e, k)]
        if not hits:
            note(f"vitals.{k}={val:g} は本文で{k}の測定として書かれていません")
            continue
        if _vital_superseded(body, _VITAL_CLASS[k], hits):
            note(f"vitals.{k}={val:g} は本文の現在の測定ではありません")
            continue
        out[k] = val
        paired[k] = all(_reading_span(body, s, e) != (s, e) for s, e in hits)
    # The two sides of a written pair are one measurement: never keep half of it (BP 132/78 given as
    # 132/80 keeps neither side).
    half = [k for k in ("sbp", "dbp") if k in out and paired[k]]
    if half and "sbp" in vit and "dbp" in vit and not ("sbp" in out and "dbp" in out):
        note("vitals.sbp/dbp は本文の同じ組の片方だけを確認できます")
        del out[half[0]]
    if "sbp" in out and "dbp" in out \
            and _bp_pair_unproven(body, out["sbp"], out["dbp"]):
        note(f"vitals.sbp/dbp={out['sbp']:g}/{out['dbp']:g} は"
             "本文で同じ測定ではありません")
        del out["sbp"], out["dbp"]
    return out


def _written_as(body: str, s: int, e: int, key: str) -> bool:
    """Whether the number at s:e is written as a reading of vital key.

    The label (or the symptom, 頻脈 120) nearest before its reading must name key's vital or, with no label
    before it at all, the unit right after it must (36.8℃, 120/80mmHg, 72/分, 92%). A 120/80 pair is
    key's only on key's side, a unit after it must not name another vital, and it must not be a clinical
    finding's count (PVC 40)."""
    cls = _VITAL_CLASS[key]
    start, end = _reading_span(body, s, e)
    if (start, end) != (s, e) and (cls != "bp" or _bp_side(body, s, e) != key):
        return False
    unit = _UNIT_AFTER.match(body, end)
    if unit is not None and cls not in _UNIT_CLASSES[unit.lastgroup]:
        return False
    named = _named_before(body, start)
    if named is None and unit is not None and not _labels_before(body, start - _VITAL_WIN_BACK, start):
        named = cls
    return named == cls and not _non_measure_hit(body, s, e)


def patient_vitals(values, body, *, patient_name=None):
    """Filter flat cached vital values against original patient spans without reinterpreting other-person measurements."""
    if not isinstance(values, dict) or not isinstance(body, str):
        return {}
    return _possible(_patient_vitals(values, fold_width(body), fold_width(patient_name)))


def _patient_vitals(values, body, patient_name):
    """patient_vitals on a width-folded body and patient name."""
    if not isinstance(values, dict) or not isinstance(body, str):
        return {}
    kept = {}
    for key, pattern in VITAL_PATTERNS.items():
        for match in re.finditer(pattern, body):
            if clinical_scope.patient_source_scope(body, match.start(), match.end(), patient_name=patient_name,
                                    measurement=True) != "patient":
                continue
            actual = vital_match_values(key, match)
            present = [field for field in actual if type(values.get(field)) in (int, float)]
            if len(present) == 2 and any(values[field] != actual[field] for field in present):
                continue            # both sides cached: only this whole reading may match
            for field in present:
                if values[field] == actual[field]:
                    kept[field] = actual[field]
    # Partial LLM blood pressures still need their own label, side and patient span.
    partial = {key: values[key] for key in ("sbp", "dbp")
               if key not in kept and type(values.get(key)) in (int, float)}
    grounded = grounded_vitals(body, partial)
    for match in re.finditer(r"\d+(?:[.．]\d+)?", body):
        start, end = match.span()
        if _nearest_vital_label(body, start, end) != "bp":
            continue
        side = _bp_side(body, start, end)
        label = _BP_SIDE_WORD.search(body[max(0, start - _VITAL_WIN_BACK):start])
        if side is None and label is not None:
            side = "sbp" if label[1] == "収縮期" else "dbp"
        if side is None or clinical_scope.patient_source_scope(body, start, end, patient_name=patient_name,
                                                measurement=True) != "patient":
            continue
        if side in partial and grounded.get(side) == partial[side] == float(match[0].replace("．", ".")):
            kept[side] = partial[side]
    if "sbp" in kept and "dbp" in kept and _bp_pair_unproven(
            body, kept["sbp"], kept["dbp"],
            keep=lambda s, e: clinical_scope.patient_source_scope(
                body, s, e, patient_name=patient_name) == "patient"):
        del kept["sbp"], kept["dbp"]  # two readings never make one pair
    return _current_only(kept, body, patient_name)  # an earlier reading is not the current one

VITAL_PATTERNS = {
    "bt":   r"(?:体温|BT)[:：は]?\s*(\d{2}(?:[.．]\d)?)(?![\d.．])\s*[℃度]?",
    # 不整脈 is a finding, not a pulse label ("不整脈は20回" ≠ HR 20)
    "hr":   r"(?:脈拍|(?<!静)(?<!動)(?<!整)脈|HR|心拍数?)[:：は]?\s*(\d{2,3})(?![\d.．])",
    "rr":   r"(?:呼吸(?:数)?|RR)[:：は]?\s*(\d{1,2})(?![\d.．])",
    # 血圧 10/15 132/80: a month/day written between the label and the reading is not the reading
    "sbp":  r"(?:血圧|BP)[:：は]?\s*(?:(?:1[0-2]|0?[1-9])[/／](?:3[01]|[12]\d|0?[1-9])"
            r"(?:\s*[（(][月火水木金土日][）)])?\s*(?:は|に|の|で)?\s*(?=\d{2,3}\s*[/／]\s*\d{2,3}(?!\d)(?![.．]\d)))?"
            r"(\d{2,3})\s*[/／]\s*(\d{2,3})(?!\d)(?![.．]\d)",
    # a number followed by a flow unit is oxygen delivery (酸素10L),
    # never a saturation reading
    "spo2": r"(?:SpO2|Spo2|SPO2|spo2|酸素)[:：は]?\s*(\d{2,3})(?![\d.．])"
            r"(?!\s*(?:[LＬlℓ]|リットル))\s*[%％]?",
    "bs":   r"(?:血糖|BS|Glu)[:：は]?\s*(\d{2,3})(?![\d.．])",
}


def vital_match_values(key: str, match) -> dict:
    """Values one VITAL_PATTERNS match reads: both blood-pressure sides, else one int or float."""
    if key == "sbp":
        sbp, dbp = int(match[1]), int(match[2])
        # a pair outside physiological range (a date, a ratio) is not a blood pressure;
        # the floor stays above any month (M/D dates) but keeps shock readings such as 40/20
        pair = {"sbp": sbp, "dbp": dbp}
        return pair if _possible(pair) == pair and sbp > dbp else {}
    value = match[1].replace("．", ".")  # int/float take full-width digits
    return {key: float(value) if "." in value else int(value)}


_VITAL_UNMEASURED = re.compile(r"測定不能|測れ(?:な|ませ|ず)|測定でき(?:な|ませ|ず)|未測定")


def vital_threshold_flags(vit: dict, body: str | None,
                           thresholds: dict) -> list[dict]:
    """Deterministic threshold crossings on validated vitals.

    Returns [{key, value, rule, evidence}] — the reading's own body
    span (±20 chars) as the verbatim quote. A crossing whose reading
    cannot be anchored to its label, is not the patient's current reading
    in its own source clause, or is bound to an unmeasurable marker in that
    clause, does not flag."""
    if not body or not vit:
        return []
    folded = fold_width(body)  # the body grounded_vitals reads (ＳｐＯ２ 88); the evidence stays the original's
    toks = [(m.start(), m.end(), float(m.group().replace("．", ".")))
            for m in re.finditer(r"\d+(?:[.．]\d+)?", folded)]
    rules = (("spo2", "lte", thresholds.get("spo2_lte")),
             ("sbp", "lte", thresholds.get("sbp_lte")),
             ("sbp", "gte", thresholds.get("sbp_gte")),
             ("bs", "lte", thresholds.get("bs_lte")))
    out = []
    for key, op, limit in rules:
        if limit is None or key not in vit:
            continue
        val = vit[key]
        if not ((op == "lte" and val <= limit)
                or (op == "gte" and val >= limit)):
            continue
        span = None
        for s, e, num in toks:
            if num != val:
                continue
            cls = _nearest_vital_label(folded, s, e)
            if cls == "bp":
                cls = _bp_side(folded, s, e) or cls
            if cls == key:
                span = (s, e)
                break
        if span is None:
            continue
        s, e = span
        clause = clinical_scope.source_assertion_span(folded, folded[s:e], anchor=(s, e))
        text = folded[clause[0]:clause[1]] if clause else ""
        if (clinical_scope.patient_source_scope(folded, s, e, measurement=True) != "patient"
                or _VITAL_UNMEASURED.search(text)):
            continue
        out.append({"key": key, "value": val,
                    "rule": f"{key}_{op}_{limit:g}",
                    "evidence": body[max(0, s - 20):min(len(body), e + 20)]
                    .strip()})
    return out


def prose_preserves_current_readings(text: str, body) -> bool:
    """Do not present a source's explicitly noncurrent reading without its qualifier."""
    if not isinstance(body, str):
        return True
    text, body = fold_width(text), fold_width(body)
    # Only explicit measurement syntax is checked, never a nearby drug dose or body weight.
    readings = [(m.start(group), m.end(group))
                for pattern in (*VITAL_PATTERNS.values(),
                                r"(?:収縮期|拡張期)(?:血圧)?[:：はが=\s]*(\d+(?:[.．]\d+)?)")
                for m in re.finditer(pattern, text) for group in range(1, (m.lastindex or 0) + 1)]
    for start, end in readings:
        cls = _nearest_vital_label(text, start, end)
        if cls is None or clinical_scope.patient_source_scope(text, start, end) != "patient":
            continue
        left = max(text.rfind(mark, 0, start) for mark in "。！？!?\n") + 1
        if (re.search(_OTHER_TIME, text[left:start])
                and not _vital_current(text, start)):
            continue
        hits = [m.span() for m in re.finditer(r"\d+(?:[.．]\d+)?", body)
                if _bp_number(m[0]) == _bp_number(text[start:end])
                and _nearest_vital_label(body, *m.span()) == cls]
        if hits and (all(clinical_scope.patient_source_scope(body, s, e)
                         in _NOT_PATIENT_CURRENT for s, e in hits)
                     or _vital_superseded(body, cls, hits)):
            return False
    return True

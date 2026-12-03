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
    kept = patient_vitals(values, body, patient_name=patient_name)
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
                starts = [m.start() for m in _VITAL_LABELS[label].finditer(
                    body, max(0, match.start() - _VITAL_WIN_BACK), match.start())]
                if (type(values.get(label)) in (int, float) and values[label] == _bp_number(match[0])
                        and not _FLOW_AFTER.match(body, match.end())
                        and clinical_scope.patient_source_scope(body, starts[-1] if starts else match.start(),
                                                         match.end(), patient_name=patient_name,
                                                         measurement=True) == "patient"):
                    grounded[label] = values[label]
        legacy = ({key: value for key, value in values.items() if key not in observed}
                  if unmentioned else {})
        return {**legacy, **_current_only(grounded, body, patient_name), **kept}
    return kept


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


# Explicit clinical findings whose counts are not measurements, matched on case- and width-folded
# text (PVC, pvc, ＰＶＣ).
_FINDING_WORDS = ("不整脈", "期外収縮", "pvc", "pac", "vpc", "apc", "short run", "shortrun",
                  "ショートラン", "結滞", "欠滞", "段脈")
_FINDING = re.compile("|".join(map(re.escape, _FINDING_WORDS)))
# Words that only contain a label (期外収縮's 収縮, 二段脈's 脈) never name a reading.
_NOT_LABEL_WORDS = (*_FINDING_WORDS, "静脈", "動脈", "整脈")


def _vital_labels(pattern: str):
    """The label grammar outside the words that only contain it, and the symptoms written with it.

    A symptom written with a vital's label (頻脈, 低血糖, 呼吸困難) is no label of its own: it names that
    vital only as a weaker label, see _nearest_vital_label."""
    plain = re.compile(pattern)
    inside = sorted({(rf"(?<={re.escape(word[:m.start()])})" if m.start() else "") + re.escape(word[m.start():])
                     for word in (*_NOT_LABEL_WORDS, *clinical_scope.SYMPTOMS) for m in plain.finditer(word)})
    symptoms = [word for word in clinical_scope.SYMPTOMS
                if plain.search(word) and not any(other in word for other in _NOT_LABEL_WORDS)]
    return (re.compile(rf"(?!{'|'.join(inside)})(?:{pattern})" if inside else pattern),
            re.compile("|".join(map(re.escape, symptoms))) if symptoms else None)


# Vital keys anchor to the measurement label NEAREST their value in the
# body — labels precede the number (脈は48 / 血圧120/80), units follow
# (48回／分, 98℃). A bare 回/分 or % is shared between vitals, so it is
# not a distinguishing label. sbp/dbp share the 血圧 class — position
# inside the N/M pair decides which.
_VITAL_LABELS, _SYMPTOM_LABELS = {}, {}
for _cls, _pattern in {
    "bt":   r"体温|BT|Bt|bt|℃",
    # Bare P (BT36.5 P72) — not the P of BP/SpO2/PM.
    "hr":   r"脈拍|脈|心拍|HR|Hr|hr|(?<![A-Za-z])P(?![A-Za-z])",
    "rr":   r"呼吸|RR|Rr|rr",
    "bp":   r"血圧|BP|Bp|bp|収縮|拡張|mmHg",
    "spo2": r"SpO2|Spo2|SPO2|spo2|酸素飽和|酸素",
    "bs":   r"血糖|BS|Bs|bs|Glu|glu|血糖値",
}.items():
    _VITAL_LABELS[_cls], _symptoms = _vital_labels(_pattern)
    if _symptoms is not None:
        _SYMPTOM_LABELS[_cls] = _symptoms
del _cls, _pattern, _symptoms
# Forward window: only units that sit right after the number. A label
# word after it (P72 SpO2…) names the NEXT reading, not this one.
_VITAL_UNITS = {"bt": re.compile(r"℃"), "bp": re.compile(r"mmHg")}
# The only words that may sit between a finding and a number for the number to be another label's
# reading (脈拍 不整脈なし 72, 脈拍 不整脈あり 88). Anything else, including nothing (PVC 40) and a
# denied or questioned absence (不整脈なしではない 20, 不整脈なしか 40), keeps the number the finding's.
_FINDING_ABSENT = re.compile(
    r"[ \t]*(?:[はも:][ \t]*)?(?:な[しく]|ない|無[しく]|認め(?:ず|ない|ません)|[み見]られ(?:ず|ない|ません)|ありません|\([ \t]*[-−ー][ \t]*\))[ \t、,:]*")
_PAIR_FIRST = re.compile(r"(?<![0-9.])[0-9]+(?:\.[0-9]+)?[ \t]*/[ \t]*$")
_PAIR_SECOND = re.compile(r"[ \t]*/[ \t]*[0-9]+(?:\.[0-9]+)?")
_FINDING_PRESENT = re.compile(r"[ \t]*(?:[はが:][ \t]*)?(?:あり|有り|\([ \t]*\+[ \t]*\))[ \t、,:]*")
# A count, a run, a rate, a range or a duration after the number (20回, 40個, 40拍/分, 3連発, 50発/分,
# 40/h, 60～70回, 20秒) is a finding's. After an absent finding a pulse rate (72/分, 72回/分, 72bpm) is not.
_FINDING_COUNT_AFTER = re.compile(
    r"[ \t]*(?:回|個|拍|連発|発|beats?|/[ \t]*(?:分|min|h|hr|時)|[~〜\-]|秒|分間)")
_PULSE_RATE_AFTER = re.compile(r"[ \t]*(?:(?:回|拍)?[ \t]*/[ \t]*(?:分|min)|bpm)")
# The finding's own count before the number (PVC 2回 72): the later number is not the finding's.
_FINDING_OWN_COUNT = re.compile(r"[ \t]*(?:[がは:][ \t]*)?[0-9]+[ \t]*(?:回|個|連発|発|拍)[ \t、,:]*")
_VITAL_CLASS = {"bt": "bt", "hr": "hr", "rr": "rr",
                "sbp": "bp", "dbp": "bp", "spo2": "spo2", "bs": "bs"}
_VITAL_WIN_BACK = 14
_VITAL_WIN_FWD = 8


def _nearest_vital_label(body: str, s: int, e: int):
    """Label class closest to the number — a preceding label beats
    a following unit (a label after the number belongs to the NEXT
    reading: 血圧120/80 脈60)."""
    best = None
    # search the window inside the body, not a slice of it: a slice cuts
    # 'BP' to a bare 'P' whose look-behind can no longer see the 'B'
    start = max(0, s - _VITAL_WIN_BACK)
    for cls, rx in _VITAL_LABELS.items():
        m_end = None
        for m in rx.finditer(body, start, s):
            m_end = m.end()
        if m_end is not None:
            dist = s - m_end
            if best is None or dist < best[0]:
                best = (dist, cls)
    # A symptom nearer than every label names its own vital (頻脈 120, BP 130/80 頻脈 120), unless the
    # label before it still waits for its value (血圧 頻脈なし 120/80).
    for cls, rx in _SYMPTOM_LABELS.items():
        m = None
        for m in rx.finditer(body, start, s):
            pass
        if m is not None and (best is None or (s - m.end() < best[0]
                                               and re.search(r"[0-9]", body[s - best[0]:m.start()]))):
            best = (s - m.end(), cls)
    for cls, rx in _VITAL_UNITS.items():
        fm = rx.search(body[e:e + _VITAL_WIN_FWD])
        if fm is not None:
            dist = 100 + fm.start()
            if best is None or dist < best[0]:
                best = (dist, cls)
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


def _fold_chars(text: str) -> str:
    """Case- and width-folded text with the same character positions."""
    return "".join(c if len(f := unicodedata.normalize("NFKC", c).casefold()) != 1 else f for c in text)


def _non_measure_hit(body: str, s: int, e: int) -> bool:
    """Whether the number is a clinical finding's count rather than the reading of a vital label."""
    folded = _fold_chars(body[:e + 2 * _VITAL_WIN_FWD])
    # A label names the number only where _nearest_vital_label sees it from the number itself; a label
    # beyond that would leave the number unlabelled, kept under whatever key the model gave it.
    label_start = max(0, s - _VITAL_WIN_BACK)
    # A pair (120/80) is judged as one reading, from where it starts to where it ends.
    first = _PAIR_FIRST.search(folded, label_start, s)
    second = None if first else _PAIR_SECOND.match(folded, e)
    if first is not None:
        s = first.start()
    elif second is not None:
        e = second.end()
    start = max(0, s - _VITAL_WIN_BACK)
    findings = list(_FINDING.finditer(folded, start, s))
    if not findings:
        return False
    # An explicit measurement unit after the number is stronger evidence than
    # the finding word before it (不整脈あり、120/80mmHg).
    if any(rx.search(body[e:e + _VITAL_WIN_FWD]) for rx in _VITAL_UNITS.values()):
        return False
    finding = findings[-1]
    # Sentence-final punctuation ends the finding's noun phrase. A newline does
    # not: clinical notes often write 「不整脈:」 and its count on the next line.
    if re.search(r"[。!?]", folded[finding.end():s]):
        return False
    absent = _FINDING_ABSENT.fullmatch(folded, finding.end(), s) is not None
    if (not absent or not _PULSE_RATE_AFTER.match(folded, e)) and _FINDING_COUNT_AFTER.match(folded, e):
        return True
    labels = [(cls, m) for cls, rx in _VITAL_LABELS.items() for m in rx.finditer(body, label_start, s)]
    # A label written after the finding names the number (不整脈あり、HR 88).
    if any(m.end() > finding.end() for _, m in labels):
        return False
    label_end, label_cls = max(((m.end(), cls) for cls, m in labels if m.end() <= finding.start()),
                               default=(None, None))
    # Without a label still waiting for its value (脈拍72、不整脈なし 20 has its own) no vital is named:
    # 回/分 is shared between pulse and respiration, and a pair is a blood pressure only after its
    # label (不整脈なし 72/分, PVC 120/80).
    if label_end is None or re.search(r"[0-9]", folded[label_end:finding.start()]):
        return True
    # The waiting label names a pair after a blood-pressure label whatever the finding's words (BP
    # 期外収縮多発 132/78), and a number after an absent or present finding or after the finding's own
    # count (脈拍：不整脈なし、72/分, 脈拍 不整脈あり 88, 脈拍 PVC 2回 72).
    own_count = _FINDING_OWN_COUNT.fullmatch(folded, finding.end(), s) is not None
    if (first or second) and label_cls == "bp" and (own_count or not re.search(r"[0-9]", folded[finding.end():s])):
        return False
    return not (absent or own_count or _FINDING_PRESENT.fullmatch(folded, finding.end(), s))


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
    # mention without one (現在の血圧は測定できませんでした).
    return (any(not _non_measure_hit(body, *m.span())
                and _nearest_vital_label(body, *m.span()) == cls
                and _vital_current(body, m.start()) and patient(*m.span())
                for m in _vital_numbers(body))
            or any(_vital_current(body, m.start()) and patient(*m.span())
                   for m in _VITAL_LABELS[cls].finditer(body)))


_NON_VITAL_AFTER = re.compile(r"[ \t　]*(?:名|人|歳|才|か?月|ヶ月|年|日|時|分|回目|件|階|号|番|代)")


def _vital_numbers(body):
    # The 2 in SpO2 is part of the label, not a measurement.
    return (m for m in re.finditer(r"SpO2|(?P<number>\d+(?:[.．]\d+)?)", body, re.I)
            if m["number"] is not None and not _NON_VITAL_AFTER.match(body, m.end()))


_FLOW_AFTER = re.compile(r"[ \t　]*(?:[LＬlℓ](?![A-Za-z])|リットル)")


def grounded_vitals(body: str | None, vit: dict,
                  drops: dict | None = None) -> dict:
    """Anchor each vital to the label nearest its value in the body.

    A mislabelled key ('脈は48' extracted as bs:48 — pulse shown as
    blood sugar) is clinically dangerous: when the label nearest the
    number names a different vital, remap to it; when the value is
    absent or the nearest labels disagree, drop the key. A verbatim
    value with no nearby label is kept — unverifiable, not contradicted
    (same policy as evidence)."""
    if not body or not vit:
        return vit
    toks = [(m.start(), m.end(), float(m.group().replace("．", ".")))
            for m in _vital_numbers(body)]
    issues = drops.setdefault("vitals", []) if drops is not None else []

    def note(s):
        if len(issues) < 6:
            issues.append(s)

    out = {}
    for k, val in vit.items():
        hits = [(s, e) for s, e, num in toks if num == val]
        if not hits:
            note(f"vitals.{k}={val:g} は本文に数値がありません")
            continue
        # 酸素2L: a number followed by a flow unit is oxygen delivery, never a vital
        hits = [(s, e) for s, e in hits if not _FLOW_AFTER.match(body, e)]
        hits = [(s, e) for s, e in hits
                if clinical_scope.patient_source_scope(body, s, e) not in _NOT_PATIENT_CURRENT]
        if not hits:
            note(f"vitals.{k}={val:g} は本文では本人以外・条件付き・予定・過去の記述です")
            continue
        kcls = _VITAL_CLASS[k]
        # A count nearest to a clinical finding (不整脈は20回) is not a
        # measurement; judge hit-by-hit so the same value can still be a real
        # pulse elsewhere in the body (脈拍72。不整脈が72回…).
        measure_hits = []
        for s, e in hits:
            if not _non_measure_hit(body, s, e):
                measure_hits.append((s, e))
        if len(measure_hits) != len(hits):
            hits = measure_hits
            if not hits:
                note(f"vitals.{k}={val:g} は本文では測定値ではありません")
                continue
        winners = {_nearest_vital_label(body, s, e) for s, e in hits}
        if kcls in winners:
            tgt = k
            if kcls == "bp":
                sides = [_bp_side(body, s, e) for s, e in hits]
                # BP80/80: the value also stands on its own side
                if k not in sides:
                    tgt = next((side for side in sides if side), k)
        else:
            winners.discard(None)
            if len(winners) != 1:
                if len(winners) > 1:
                    note(f"vitals.{k}={val:g} の測定名が本文で"
                         "一意に特定できません")
                else:
                    out[k] = val    # verbatim, unlabelled — keep
                continue
            tgt = winners.pop()
            if tgt == "bp":
                tgt = next((_bp_side(body, s, e) for s, e in hits
                            if _bp_side(body, s, e)), None)
                if tgt is None:
                    note(f"vitals.{k}={val:g} の測定名が本文で"
                         "一意に特定できません")
                    continue
        if _vital_superseded(body, _VITAL_CLASS[tgt], hits):
            note(f"vitals.{k}={val:g} は本文の現在の測定ではありません")
            continue
        if tgt != k:
            if tgt in vit or tgt in out:
                note(f"vitals.{k}={val:g} は本文では{tgt}の記述です")
                continue
            out[tgt] = val          # relabel, e.g. bs -> hr
        else:
            out[k] = val
    if "sbp" in out and "dbp" in out \
            and _bp_pair_unproven(body, out["sbp"], out["dbp"]):
        note(f"vitals.sbp/dbp={out['sbp']:g}/{out['dbp']:g} は"
             "本文で同じ測定ではありません")
        del out["sbp"], out["dbp"]
    return out


def patient_vitals(values, body, *, patient_name=None):
    """Filter flat cached vital values against original patient spans without reinterpreting other-person measurements."""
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
        return {"sbp": sbp, "dbp": dbp} if 30 <= sbp <= 300 and 10 <= dbp <= 200 and sbp > dbp else {}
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
    toks = [(m.start(), m.end(), float(m.group().replace("．", ".")))
            for m in re.finditer(r"\d+(?:[.．]\d+)?", body)]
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
            cls = _nearest_vital_label(body, s, e)
            if cls == "bp":
                cls = _bp_side(body, s, e) or cls
            if cls == key:
                span = (s, e)
                break
        if span is None:
            continue
        s, e = span
        clause = clinical_scope.source_assertion_span(body, body[s:e], anchor=(s, e))
        text = body[clause[0]:clause[1]] if clause else ""
        if (clinical_scope.patient_source_scope(body, s, e, measurement=True) != "patient"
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

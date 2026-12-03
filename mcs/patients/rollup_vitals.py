"""患者ロールアップに載せるバイタル値を、測定日・本人の現在値かどうかとともに原文から読む。"""
import re
from datetime import date, datetime

import clinical_scope
import patient_context_projection as context_state
from clinical_dates import written_day
from clinical_values import VITAL_PATTERNS, vital_match_values
from mcs_queries import JST


_DATED_MEASUREMENT = re.compile(
    r"(?<!\d)(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?)(?!\d)\s*"
    r"(?:に|の)?\s*(?:測定|検査|採血)(?:で|の結果|結果|時|に|は|：|:|\s)"
)


_VITAL_UNCERTAIN_TAIL = re.compile(
    # the optional lead owns its trailing blanks, so a run of blanks is read once
    r"^\s*(?:(?:(?:は|が|も)(?:現在|本日)?|現在|本日)\s*)?"
    r"(?:(?:では|じゃ|で)?(?:ありません|ない|なかった|なく|なし)|"
    r"(?:は|が)?(?:未確認|不明|未測定|未実施)|"
    r"(?:かもしれ|の可能性|と推測|と思われ|と推定)|"
    r"(?:です|でした)?(?:という|との)?(?:記載|数値|値)?(?:は|が)?(?:誤り|訂正|撤回)|"
    r"(?:の)?測定(?:は|を)?(?:していない|していません|せず|しない|予定))"
)


_VITAL_UNCERTAIN_PREFIX = re.compile(r"(?:未測定|未確認|推定|推測)(?:の|された)?\s*$")


# Match the writer's standalone pulse label without treating BP or SpO2 as P.
_PULSE_LABEL = r"(?<![A-Za-z])P(?![A-Za-z])[:：は]?\s*(\d{2,3})(?![\d.．])"


def _note_post_day(m):
    """投稿日(JST, ISO)。投稿がそれより後の測定を伝えることはない上限。"""
    ts = m["posted_at_ts"]
    if type(ts) not in (int, float):
        return None
    try:
        return datetime.fromtimestamp(ts, JST).date().isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _posted_measurement_day(m, value):
    if not isinstance(value, str) or type(m["posted_at_ts"]) not in (int, float):
        return None
    try:
        date.fromisoformat(value)
        posted = _note_post_day(m)
        return value if posted is not None and value <= posted else None
    except (ValueError, OverflowError, OSError):
        return None


def _dated_vitals(m, values, patient_name):
    """Return (source_bound, date) for a single panel; date may be unknown."""
    from measurement_sources import _adjacent_measurement_retraction

    body = m["body_text"]
    if not isinstance(body, str) or not values:
        return False, None
    spans = []
    for key, value in values.items():
        pattern_key = "sbp" if key == "dbp" else key
        pattern = VITAL_PATTERNS.get(pattern_key)
        if pattern is None:
            return False, None
        patterns = (pattern, _PULSE_LABEL) if key == "hr" else (pattern,)
        matches = [match for candidate in patterns for match in re.finditer(candidate, body, re.I)
                   if vital_match_values(pattern_key, match).get(key) == value
                   and clinical_scope.patient_source_scope(body, *match.span(), patient_name=patient_name,
                                                           measurement=True) == "patient"]
        if len(matches) != 1:
            return False, None
        assertion = clinical_scope.source_assertion_span(body, matches[0].group())
        if assertion is None:
            return False, None
        left, right = assertion
        if (_VITAL_UNCERTAIN_PREFIX.search(body[left:matches[0].start()])
                or _VITAL_UNCERTAIN_TAIL.search(body[matches[0].end():right])
                or _adjacent_measurement_retraction(body, assertion, target=key)):
            return False, None
        spans.append(matches[0].span())
    start = max((body.rfind(mark, 0, min(s for s, _ in spans)) for mark in "。！？!?;；\n"), default=-1) + 1
    end_match = re.search(r"[。！？!?;；\n]", body[max(e for _, e in spans):])
    end = max(e for _, e in spans) + end_match.start() if end_match else len(body)
    clause = body[start:end]
    if any(not start <= s < e <= end for s, e in spans):
        return False, None
    marker = list(_DATED_MEASUREMENT.finditer(clause))
    day = written_day(clause)
    if (len(marker) != 1 or day is None or day[0] != "ymd"
            or clause[marker[0].end():min(s for s, _ in spans) - start].strip()
            or written_day(marker[0].group(1)) != day
            or context_state.paired_date_conflict(clause, m["posted_at_ts"])):
        return True, None
    # The date can carry a different owner from the measurement label:
    # "家族の2026-09-19測定でP72" must not become the patient's pulse.
    date_start = start + marker[0].start(1)
    date_end = start + marker[0].end(1)
    if clinical_scope.patient_source_scope(body, date_start, date_end,
                                            patient_name=patient_name, measurement=True) != "patient":
        return False, None
    return True, _posted_measurement_day(m, day[1].isoformat())


def _has_patient_vital(body, patient_name):
    if not isinstance(body, str):
        return False

    def written(key, match):
        values = vital_match_values(key, match)
        if values or key != "sbp":
            return bool(values)
        # 「血圧 11/20.」は月/日の日付であって測定値ではない。日付になり得ない
        # ペア（80/80 など）も書かれた読み値として残す: 抽出が落とした記載を
        # 「記載なし」と扱うと、古い確定パネルが最新のように見えてしまう。
        sbp, dbp = int(match[1]), int(match[2])
        try:
            date(2000, sbp, dbp)
        except ValueError:
            return True
        return False

    return any(clinical_scope.patient_source_scope(body, *match.span(), patient_name=patient_name,
                                                    measurement=True) == "patient"
               for key, pattern in (*VITAL_PATTERNS.items(), ("pulse", _PULSE_LABEL))
               for match in re.finditer(pattern, body, re.I)
               if written(key, match))


def _noncurrent_vital_reference(body, values):
    """Classify only unambiguous single-sentence owner, plan or past cues."""
    if not isinstance(body, str) or not isinstance(values, dict) or set(values) != {"bt"}:
        return None
    text = body.strip()
    if re.search(r"[。！？!?;；\n]\s*\S", text):
        return None
    matches = list(re.finditer(VITAL_PATTERNS["bt"], text, re.I))
    if len(matches) != 1 or vital_match_values("bt", matches[0]).get("bt") != values["bt"]:
        return None
    # A second person or second measurement makes the sentence ambiguous.
    if len([match for pattern in (*VITAL_PATTERNS.values(), _PULSE_LABEL)
            for match in re.finditer(pattern, text, re.I)]) != 1:
        return None
    if re.match(r"^家族の\d{4}[-/年]", text) and not re.search(r"本人|患者|利用者", text):
        return "other"
    if not re.match(r"^本人(?:は|の)", text) or re.search(r"家族|他者|他人", text):
        return None
    if re.search(r"(?:以前|過去|既往)", text[:matches[0].start()]):
        return "historical_unknown"
    if ("測定" not in text[:matches[0].start()]
            and re.fullmatch(r"\s*の測定を予定しています[。\s]*", text[matches[0].end():])):
        return "planned"
    return None

"""投稿の要約を「することと変わったこと」と「本人以外・伝聞・未確認」に分けて並べる。"""
from __future__ import annotations

from dataclasses import dataclass, replace
import re
import unicodedata

from post_summary import _VITAL_LABEL, _field_text, _within_budget, hearsay_source

# parting line inside the summary, above the original-check rows. It must never
# equal notify_render.SECTION_RULE: notify_parts.py partitions the card body on the
# first SECTION_RULE line and adapters/lineworks treat that exact line as the
# structural boundary, so reusing it would split the summary itself. The dashed
# glyph also reads as a lighter, inner parting next to the solid structural rules.
SUMMARY_RULE = '\u2508' * 8


@dataclass(frozen=True)
class TierItem:
    text: str
    rows: tuple          # the SummaryRow records this one line stands for
    inline: bool = False


@dataclass(frozen=True)
class TierZone:
    key: str
    label: str
    items: tuple[TierItem, ...]
    more: int = 0        # items past the zone's cap, counted but not listed
    total: int | None = None   # pre-consolidation item count when the screen needs it


# Zones in reading order: what to do, what changed, then what is not a confirmed statement about the patient.
_ACTION, _CONDITIONAL = 'action', 'conditional'
_CHANGE_ZONES = (
    ('medication', '💊 薬', ('medication_adherence_adverse_effect',)),
    ('measurements', '🌡 測定', ('vitals_measurement_labs',)),
    ('condition', '🩺 状態', (
        'symptom_condition_pain', 'diagnosis_history_allergy', 'adl_iadl_rehabilitation',
        'nutrition_hydration_swallowing_oral', 'excretion',
        'sleep_cognition_psychological_communication', 'skin_wound_accident',
        'medical_device_procedure')),
    ('services', '📅 予定・出来事', ('care_service_plan', 'appointment_schedule_transition')),
    ('life', '🏠 生活・意向', ('life_family_intention_contact_document',)),
)
_CHANGE_KEYS = tuple(key for key, _, _ in _CHANGE_ZONES)
_ASIDE_ZONES = (('hearsay', '🗣 伝聞'), ('others', '👪 ご家族・ほかの方'), ('unverified', '❔ 原文で確かめる'))
_CLARITY_UNVERIFIED_LABEL = '🔎 本文で確認が必要'
ASIDE_CAP = 3            # asides list their first rows and count the rest; the original keeps all of them
_MED_SIGN = {'start': '＋', 'stop': '－', 'increase': '↑', 'decrease': '↓', 'change': '→'}
_HEARSAY_KINDS = ('patient_context', 'symptom', 'event', 'event_record')
_HEARSAY_MARK = '（伝聞）'
# Dosing times a medication row writes. The marks are drawn only when every word of the
# written frequency and timing is one of these, so a time the reader cannot place is never guessed.
_DOSE_TIMES = (('朝', '朝'), ('昼', '昼'), ('夕', '夕'), ('寝', '眠前|就寝前|就寝時|寝る前'))
_DOSE_FILLER = re.compile(r'食(?:直?[前後間])?|[1１一2２二3３三4４四]日?回|1日|１日|分[1-4１-４]|[・、,／/\s　とに]|服用|内服')
_WEEKDAYS = '月火水木金土日'
_BARS = '▁▂▃▄▅▆▇█'
_WRITTEN_WEEKDAY = re.compile(r'[（(]([月火水木金土日])(?:曜日?)?[）)]')
_INLINE_KINDS = ('measurement', 'lab', 'symptom', 'event', 'event_record', 'appointment')
_INLINE_MAX = 24
_NUMBER = re.compile(r'[0-9０-９]')
_SUBJECT_MARK = '(対象:未確認)'
_OTHER_SUBJECT = {'family': '(対象:家族)', 'other': '(対象:本人以外)'}
_EVENT_DETAIL_FIELDS = ('date_text', 'actor', 'service_actor', 'care_detail', 'workflow_status')
_POINT_HEADING = '要点: '
_POINT_SEPARATOR = ' / '
_COMPARE_DROP = re.compile(r'[\s　、。・()（）:：\[\]「」]+')
_NEGATED_WORD = re.compile(r'(なし|ない|ありません|ません|消失)(?:[。、）)]|$)')
_FAMILY_WORD = re.compile(r'長女|長男|次女|次男|息子|娘|妻|夫|母|父|家族|親族|兄弟|姉|妹')
_OTHER_SUBJECT_WORD = re.compile(r'本人以外|ほかの方|他人')
_UNKNOWN_SUBJECT_WORD = re.compile(r'対象不明|未確認|誰か')


def _zone_labels(clarity=False, concise=False):
    """Every zone's label, in reading order."""
    labels = {_ACTION: '📌', _CONDITIONAL: '⏳', **{key: label for key, label, _ in _CHANGE_ZONES},
              **dict(_ASIDE_ZONES)}
    if clarity:
        # ⚠ already means the card's whole state in its heading; the check section gets
        # the inspect mark instead, so one mark never carries both meanings.
        labels['unverified'] = _CLARITY_UNVERIFIED_LABEL
    if concise:
        labels.update({'services': '📅 予定/記録', 'others': '👪 家族・他者', 'unverified': '🔎 要確認'})
    return labels


def _aside(row):
    if row.state.get('verification') == 'candidate':
        return 'unverified'
    if row.domain == 'request_instruction_progress':
        return None          # a relayed request is still something to do
    if row.subject in ('family', 'other'):
        return 'others'
    # only a described state or event moves aside; a relayed medication change or reading keeps its zone
    return 'hearsay' if row.kind in _HEARSAY_KINDS and hearsay_source(row)[0] else None


def _change_zone(row):
    # an observation without a measured value is a described state, not a measurement
    if row.kind == 'patient_context' and row.fields.get('category') == 'observations' \
            and not _NUMBER.search(str(row.fields.get('statement') or '')):
        return 'condition'
    return next(key for key, _, domains in _CHANGE_ZONES if row.domain in domains)


def _blood_pressure(rows):
    """One 血圧 row for a systolic and diastolic pair read from the same post."""
    pair = {row.fields.get('name'): row for row in rows if row.kind == 'measurement'}
    high, low = pair.get('収縮期血圧'), pair.get('拡張期血圧')
    if high is None or low is None:
        return rows
    merged = replace(high, fields={**high.fields, 'name': '血圧',
                                   'value': f"{high.fields['value']}/{low.fields['value']}"},
                     evidence_refs=high.evidence_refs + low.evidence_refs)
    return [merged if row is high else row for row in rows if row is not low]


def _dose_times(row):
    """``朝●昼○夕●寝○`` for a medication being taken whose written times are all known words, else ''."""
    if row.fields.get('action') == 'stop' or row.fields.get('prn') is True:
        return ''
    rest = ''.join(str(row.fields.get(key) or '') for key in ('freq', 'timing'))
    taken = set()
    if '毎食' in rest:
        taken.update('朝昼夕')
        rest = rest.replace('毎食', '食')
    for mark, words in _DOSE_TIMES:
        if re.search(words, rest):
            taken.add(mark)
            rest = re.sub(words, '', rest)
    if not taken or _DOSE_FILLER.sub('', rest):
        return ''
    return ''.join(mark + ('●' if mark in taken else '○') for mark, _ in _DOSE_TIMES)


def _week_mark(row):
    """``・・水・・・・`` (Monday first) for a planned row whose date writes one weekday, else ''."""
    if row.state.get('status') != 'planned':
        return ''
    days = set(_WRITTEN_WEEKDAY.findall(str(row.fields.get('date_text') or row.fields.get('date') or '')))
    return ''.join(day if day in days else '・' for day in _WEEKDAYS) if len(days) == 1 else ''


def _day(text, year):
    """A written measurement day as ``M/D``, with its year when the series spans more than one."""
    y, m, d = (int(part) for part in text.split('-'))
    return f'{y}/{m}/{d}' if year else f'{m}/{d}'


def trend_lines(found):
    """``推移 血糖値（空腹時）▇▄▁ 11/6 132 → 12/4 118 mg/dL`` for each series of a post's readings.

    A systolic and diastolic series over the same days read as one 血圧 line."""
    by_key = {(series['key'], series['condition']): series for series in found if series['kind'] == 'vital'}
    lines = []
    for series in found:
        points = series['points']
        values = [point['value'] for point in points]
        name = series['name'] if series['kind'] == 'lab' else _VITAL_LABEL.get(series['key'])
        if series['kind'] == 'vital' and series['key'] in ('sbp', 'dbp'):
            other = by_key.get(('dbp' if series['key'] == 'sbp' else 'sbp', series['condition']))
            paired = (other is not None and other['unit'] == series['unit']
                      and [point['day'] for point in other['points']] == [point['day'] for point in points])
            if paired and series['key'] == 'dbp':
                continue            # drawn with its systolic series
            if paired:
                name = '血圧'
                values = [f"{high}/{low['value']}" for high, low in zip(values, other['points'])]
        if not name:
            continue
        numbers = [float(point['value']) for point in points]
        low, span = min(numbers), max(numbers) - min(numbers)
        bars = ''.join(_BARS[round((number - low) / span * (len(_BARS) - 1))] if span else _BARS[3]
                       for number in numbers)
        years = points[0]['day'][:4] != points[-1]['day'][:4]
        course = ' → '.join(f"{_day(point['day'], years)} {value}" for point, value in zip(points, values))
        lines.append(f"推移 {name}（{series['condition']}）{bars} {course} {series['unit']}")
    return lines


def _text(row, zone):
    if zone == _CONDITIONAL:
        plain = replace(row, fields={key: value for key, value in row.fields.items() if key != 'condition'})
        return f"{row.fields['condition']} → {_field_text(plain)}"
    text = _field_text(row)
    if zone == 'medication' and row.kind == 'medication':
        if row.fields.get('action') in _MED_SIGN:
            text = f"{_MED_SIGN[row.fields['action']]} {text}"
        text = ' '.join(filter(None, (text, _dose_times(row))))
    if zone == 'services':
        text = ' '.join(filter(None, (text, _week_mark(row))))
    if zone == 'unverified':
        if row.domain == 'request_instruction_progress':
            text = '依頼候補 ' + text
        if row.subject in _OTHER_SUBJECT:
            text += _OTHER_SUBJECT[row.subject]
    if row.state.get('condition') and row.domain != 'request_instruction_progress':
        text += f"(条件:{row.state['condition']})"
    if zone in _CHANGE_KEYS and hearsay_source(row)[0]:
        text += _HEARSAY_MARK
    return text


def _labelish_event(found):
    """Whether every row is an event with no detail fields, including rows with status marks."""
    return all(
        row.kind in ('event', 'event_record')
        and not any(row.fields.get(field) for field in _EVENT_DETAIL_FIELDS)
        for row in found)


def _label_only_event(found, zone):
    """Whether one displayed line is exactly the event kind label in that zone."""
    return _labelish_event(found) and all(
        row.subject != 'unknown' and _text(row, zone) == str(row.fields.get('label') or '')
        for row in found)


def _type_label(row):
    label = str(row.fields.get('label') or row.fields.get('event') or '出来事')
    return label.removesuffix('の記載').removesuffix('記載')


def _compare_text(text):
    return _COMPARE_DROP.sub('', unicodedata.normalize('NFKC', str(text))).lower()


def _point_subject(text):
    if _UNKNOWN_SUBJECT_WORD.search(text):
        return None
    if _OTHER_SUBJECT_WORD.search(text):
        return 'other'
    if _FAMILY_WORD.search(text):
        return 'family'
    return 'patient'


def _point_covered(point, rows):
    """Whether one point only restates a zone row for the same subject and polarity."""
    subject = _point_subject(point)
    normalized = _compare_text(point)
    if subject is None or not normalized:
        return False
    negated = bool(_NEGATED_WORD.search(point))
    for row in rows:
        if row.subject != subject:
            continue
        if bool((row.state or {}).get('negated')) != negated:
            continue
        text = _compare_text(_field_text(row))
        at = text.find(normalized) if text else -1
        while at >= 0:
            left = text[at - 1:at] if at else ''
            following = text[at + len(normalized):at + len(normalized) + 1]
            inside = (normalized[:1].isdigit() and left in '.0123456789') or (
                normalized[-1:].isdigit() and following and following in '.0123456789')
            if not inside:
                return True
            at = text.find(normalized, at + 1)
    return False


def _filtered_point_headline(headline, zones, point_items=None):
    """Drop only the point items whose wording a zone row already carries."""
    if not headline or not headline[0].startswith(_POINT_HEADING):
        return headline
    points = point_items if point_items is not None else headline[0][len(_POINT_HEADING):].split(_POINT_SEPARATOR)
    rows = [row for zone in zones if zone.key not in dict(_ASIDE_ZONES) for item in zone.items for row in item.rows]
    kept = [point for point in points if not _point_covered(point, rows)]
    if kept == points:
        return headline
    return ([_POINT_HEADING + _POINT_SEPARATOR.join(kept)] if kept else []) + list(headline[1:])


def _consolidate_label_only_events(items, zone, concise=False):
    """Order content rows, status-marked bare event rows, then one aggregate.

    Returns ``(visible_items, hidden_detail_count)``; one slot is reserved for
    the aggregate when the detailed rows alone would fill the aside cap."""
    detailed, marked, label_only = [], [], []
    for item in items:
        if _label_only_event(item[1], zone):
            label_only.append(item)
        elif _labelish_event(item[1]):
            marked.append(item)
        else:
            detailed.append(item)
    if not label_only:
        return detailed + marked, 0
    labels = []
    rows = []
    for _, found in label_only:
        rows.extend(found)
        for row in found:
            label = _type_label(row)
            if label not in labels:
                labels.append(label)
    count = len(label_only)
    if count == 1:
        aggregate = label_only[0]
    else:
        text = (f"ほか: {'・'.join(sorted(labels))} {count}件" if concise
                else f"ほか: {'・'.join(sorted(labels))}の記載 {count}件")
        aggregate = ((text, False), tuple(rows))
    visible_details = detailed + marked
    detail_cap = ASIDE_CAP - 1 if len(visible_details) + 1 > ASIDE_CAP else len(visible_details)
    visible = visible_details[:detail_cap] + [aggregate]
    return visible, len(visible_details) - detail_cap


def tiers(frame, carried=None, clarity=False, concise=False):
    """Sort the frame's rows into zones; rows that read the same in a zone are one item.

    ``carried`` maps a zone to detail lines the frame cannot represent; they close that zone unchanged."""
    carried = carried or {}
    placed = {}
    rows = _blood_pressure([row for group in frame.groups for row in group.rows])
    statements = set()
    for row in sorted(rows, key=lambda row: -row.priority):
        aside = _aside(row)
        if aside:
            zone = aside
        elif row.domain == 'request_instruction_progress':
            zone = _CONDITIONAL if row.fields.get('condition') else _ACTION
        else:
            zone = _change_zone(row)
        text = _text(row, zone)
        if not text:
            continue
        if row.kind == 'patient_context':
            # one quoted statement filed under two categories reads once
            if (text, row.subject) in statements:
                continue
            statements.add((text, row.subject))
        unknown = row.subject == 'unknown'
        placed.setdefault(zone, {}).setdefault((text, unknown), []).append(row)
    shown = {(_field_text(row), row.subject) for zone, items in placed.items() if zone != 'unverified'
             for found in items.values() for row in found}
    zones = []
    labels = _zone_labels(clarity, concise)
    for key in labels:
        items = placed.get(key, {})
        if key == 'unverified':
            # a candidate that repeats a confirmed line adds nothing to check
            items = {item: found for item, found in items.items()
                     if not all((_field_text(row), row.subject) in shown for row in found)}
        extra = tuple(TierItem(line, ()) for line in carried.get(key, ()))
        if not items:
            if extra:
                zones.append(TierZone(key, labels[key], extra))
            continue
        # the count tells how much is actually listed, including rows one aggregate line stands for
        item_count = len(items)
        label = labels[key] + (f' {item_count}件' if key == 'unverified' else '')
        # a zone whose every row lacks a named subject says so once, on its label
        unnamed = all(unknown for _, unknown in items)
        if unnamed:
            label += '（対象未確認）'
        capped = key in dict(_ASIDE_ZONES)
        ordered = list(items.items())
        hidden_details = 0
        if clarity and key in ('unverified', 'others'):
            ordered, hidden_details = _consolidate_label_only_events(ordered, key, concise)
        listed = ordered[:ASIDE_CAP] if capped else ordered
        zones.append(TierZone(key, label, tuple(
            TierItem((text.replace('(対象:未確認)', '(対象不明)').replace('(対象:家族)', '(家族)')
                      .replace('(対象:本人以外)', '(本人以外)') if concise else text)
                     + (('(対象不明)' if concise else _SUBJECT_MARK) if unknown and not unnamed else ''), tuple(found),
                     inline=(found[0].kind in _INLINE_KINDS and len(text) <= _INLINE_MAX
                             and not text.startswith('ほか: ')
                             and not (clarity and key in ('unverified', 'others') and _label_only_event(found, key))))
            for (text, unknown), found in listed) + extra,
            more=hidden_details + len(ordered) - len(listed),
            total=item_count + len(extra)))
    return tuple(zones)


def zone_lines(zones, clarity=False):
    """The zones as summary lines: one line per request, one block per other zone."""
    lines = []
    for zone in zones:
        if clarity and zone.key == 'unverified' and lines:
            # the confirmed output sits above one rule line; the original-check rows below it
            lines.append(SUMMARY_RULE)
        if zone.key in (_ACTION, _CONDITIONAL):
            lines.extend(f'{zone.label} {item.text}' for item in zone.items)
            continue
        inline = ' ・ '.join(item.text for item in zone.items if item.inline)
        listed = [item for item in zone.items if not item.inline]
        # rows the frame holds come first, then the count of unlisted ones, then carried detail lines
        rows = ([inline] if inline else []) + [item.text for item in listed if item.rows]
        if zone.more:
            rows.append(f'ほか{zone.more}件')
        rows.extend(item.text for item in listed if not item.rows)
        lines.append(f'{zone.label}: {rows[0]}' if len(rows) == 1
                     else f'{zone.label}:\n' + '\n'.join('　・' + row for row in rows))
    return lines


def render_tiered(frame, headline=(), *, carried=None, max_chars=None, max_bytes=None, clarity=False, point_items=None,
                  point_headline=True, concise=False):
    """``(lines, zones)`` of the tiered summary: the headline, then the zones' lines.

    Returns the frame's legacy lines and no zones when it holds no rows or a line exceeds the budget."""
    if not frame.fits or not frame.groups:
        return list(frame.legacy_lines), ()
    zones = tiers(frame, carried, clarity, concise)
    if clarity and point_headline:
        headline = _filtered_point_headline(headline, zones, point_items)
    lines = [*headline, *zone_lines(zones, clarity)]
    if not _within_budget(lines, max_chars=max_chars, max_bytes=max_bytes):
        return list(frame.legacy_lines), ()
    return lines, zones

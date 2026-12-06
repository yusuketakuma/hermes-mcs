"""投稿の要約を「することと変わったこと」と「本人以外・伝聞・未確認」に分けて並べる。"""
from __future__ import annotations

from dataclasses import dataclass, replace
import re

from post_summary import _field_text, _within_budget, hearsay_source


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
ASIDE_CAP = 3            # asides list their first rows and count the rest; the original keeps all of them
_MED_SIGN = {'start': '＋', 'stop': '－', 'increase': '↑', 'decrease': '↓', 'change': '→'}
_HEARSAY_KINDS = ('patient_context', 'symptom', 'event', 'event_record')
_HEARSAY_MARK = '（伝聞）'
_INLINE_KINDS = ('measurement', 'lab', 'symptom', 'event', 'event_record', 'appointment')
_INLINE_MAX = 24
_NUMBER = re.compile(r'[0-9０-９]')
_SUBJECT_MARK = '(対象:未確認)'
_OTHER_SUBJECT = {'family': '(対象:家族)', 'other': '(対象:本人以外)'}


def _zone_labels():
    """Every zone's label, in reading order."""
    return {_ACTION: '📌', _CONDITIONAL: '⏳', **{key: label for key, label, _ in _CHANGE_ZONES},
            **dict(_ASIDE_ZONES)}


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


def _text(row, zone):
    if zone == _CONDITIONAL:
        plain = replace(row, fields={key: value for key, value in row.fields.items() if key != 'condition'})
        return f"{row.fields['condition']} → {_field_text(plain)}"
    text = _field_text(row)
    if zone == 'medication' and row.kind == 'medication' and row.fields.get('action') in _MED_SIGN:
        text = f"{_MED_SIGN[row.fields['action']]} {text}"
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


def tiers(frame):
    """Sort the frame's rows into zones; rows that read the same in a zone are one item."""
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
    labels = _zone_labels()
    for key in labels:
        items = placed.get(key, {})
        if key == 'unverified':
            # a candidate that repeats a confirmed line adds nothing to check
            items = {item: found for item, found in items.items()
                     if not all((_field_text(row), row.subject) in shown for row in found)}
        if not items:
            continue
        # the count tells how much the original holds beyond the listed rows
        label = labels[key] + (f' {len(items)}件' if key == 'unverified' else '')
        # a zone whose every row lacks a named subject says so once, on its label
        unnamed = all(unknown for _, unknown in items)
        if unnamed:
            label += '（対象未確認）'
        capped = key in dict(_ASIDE_ZONES)
        listed = list(items.items())[:ASIDE_CAP] if capped else list(items.items())
        zones.append(TierZone(key, label, tuple(
            TierItem(text + (_SUBJECT_MARK if unknown and not unnamed else ''), tuple(found),
                     inline=found[0].kind in _INLINE_KINDS and len(text) <= _INLINE_MAX)
            for (text, unknown), found in listed), more=len(items) - len(listed)))
    return tuple(zones)


def render_tiered(frame, headline=(), *, carried=None, max_chars=None, max_bytes=None):
    """Lines for the tiered summary: the headline, one line per request, one block per zone.

    ``carried`` maps a zone to detail lines the frame cannot represent; they close that zone unchanged.
    Returns the frame's legacy lines when it holds no rows or a line exceeds the budget."""
    if not frame.fits or not frame.groups:
        return list(frame.legacy_lines)
    lines = list(headline)
    zones = {zone.key: zone for zone in tiers(frame)}
    carried = carried or {}
    for key, label in _zone_labels().items():
        zone = zones.get(key, TierZone(key, label, ()))
        if key in (_ACTION, _CONDITIONAL):
            lines.extend(f'{zone.label} {item.text}' for item in zone.items)
            continue
        inline = ' ・ '.join(item.text for item in zone.items if item.inline)
        rows = ([inline] if inline else []) + [item.text for item in zone.items if not item.inline]
        if zone.more:
            rows.append(f'ほか{zone.more}件')
        rows.extend(carried.get(key, ()))
        if not rows:
            continue
        lines.append(f'{zone.label}: {rows[0]}' if len(rows) == 1
                     else f'{zone.label}:\n' + '\n'.join('　・' + row for row in rows))
    if not _within_budget(lines, max_chars=max_chars, max_bytes=max_bytes):
        return list(frame.legacy_lines)
    return lines

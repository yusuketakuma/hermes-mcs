"""Evidence-oriented intermediate representation for post summaries."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
import re

import clinical_dates
import clinical_labs
from clinical_display import item_scope, medication_display_name, room_subject, scoped_vitals
from clinical_scope import source_axes, source_polarity
from patient_context import noncurrent_detail
from medication_queries import item_unverified
from mcs_util import locate_quote_span
from structured_view import (
    RX_LABEL as _RX_LABEL, REQ_LABEL as _REQ_LABEL, _FINDING_LABEL, _LAB_FLAG_JP as _LAB_FLAG_LABEL,
    _ROUTE_JP as _ROUTE_LABEL, _SEVERITY_JP as _SEVERITY_LABEL, _TIME_SCOPE_JP as _TIME_SCOPE_LABEL,
    _CARD_DETAIL_LABEL, _empty_field, med_in_patient_scope, rx_action_shown)


DISPLAY_GROUPS = (
    ('requests', '依頼・指示', ('request_instruction_progress',)),
    ('measurements', 'バイタル・測定', ('vitals_measurement_labs',)),
    ('condition', '状態変化', (
        'symptom_condition_pain', 'diagnosis_history_allergy', 'adl_iadl_rehabilitation',
        'nutrition_hydration_swallowing_oral', 'excretion',
        'sleep_cognition_psychological_communication', 'skin_wound_accident',
        'medical_device_procedure')),
    ('medication', '薬剤', ('medication_adherence_adverse_effect',)),
    ('services', 'サービス・予定・移行', ('care_service_plan', 'appointment_schedule_transition')),
    ('life', '生活・家族・連絡', ('life_family_intention_contact_document',)),
)

_EVENT_DOMAIN = {
    'fall': 'skin_wound_accident',
    'family_contact': 'life_family_intention_contact_document',
    'prescription_inquiry': 'medication_adherence_adverse_effect',
    'medication': 'medication_adherence_adverse_effect',
    'adherence': 'medication_adherence_adverse_effect',
    'media_ref': 'life_family_intention_contact_document',
    'care': 'care_service_plan',
}
_EVENT_LABEL = {
    'admission': '入院', 'discharge': '退院', 'exam': '受診/検査', 'visit': '訪問',
    'medication': '投薬', 'adherence': '服薬', 'care': '介護', 'eol': '看取り',
    'media_ref': '添付', 'transfer': '転院/移動', 'fall': '転倒', 'family_contact': '家族連絡',
    'prescription_inquiry': '処方の照会・提案の記載', 'other': 'その他',
}
_CANONICAL_DOMAIN = {
    'allergy_intolerance': 'diagnosis_history_allergy',
    'adverse_drug_event': 'medication_adherence_adverse_effect',
    'vital_lab': 'vitals_measurement_labs',
    'preference': 'life_family_intention_contact_document',
    'other_observation': 'symptom_condition_pain',
}
_VITAL_LABEL = {'bt': '体温', 'hr': '心拍数', 'rr': '呼吸数', 'spo2': 'SpO2', 'bs': '血糖値',
                'sbp': '収縮期血圧', 'dbp': '拡張期血圧'}
_VITAL_UNIT = {'bt': '℃', 'hr': '回/分', 'rr': '回/分', 'spo2': '%', 'bs': 'mg/dL',
               'sbp': 'mmHg', 'dbp': 'mmHg'}
_WORKFLOW_LABEL = {'performed': '実施済み', 'done': '実施済み', 'in_progress': '実施中',
                   'completed': '完了', 'planned': '予定', 'ordered': '指示済み',
                   'pending': '未実施', 'considering': '検討中', 'on_hold': '保留',
                   'cancelled': '取消', 'unknown': '時期・状態不明'}
_CARE_DETAIL_LABEL = {
    'intervention_start': '介入開始', 'intervention_pause': '介入中断',
    'intervention_resume': '介入再開', 'intervention_end': '介入終了',
    'service_contract_start': 'サービス契約開始', 'pre_discharge_conference': '退院前カンファレンス',
    'discharge_joint_guidance': '退院時共同指導', 'care_team_conference': 'ケアチーム会議',
    'care_plan_change': 'ケアプラン変更', 'monitoring': 'モニタリング',
    'care_need_certification_change': '要介護認定変更', 'respite': 'レスパイト',
    'facility_entry': '施設入所', 'facility_exit': '施設退所', 'death': '死亡',
    'acp_discussion': 'ACP・意向確認', 'care_policy_change': 'ケア方針変更',
}
# Categories shared cards may show. owner 2026-10-14: 基本情報 (demographics)
# and 連絡先 (contacts) stay in the private summary and detail reads.
_CONTEXT_DOMAIN = {
    'diagnoses': 'diagnosis_history_allergy', 'history': 'diagnosis_history_allergy',
    'course': 'symptom_condition_pain', 'services_provided': 'care_service_plan',
    'incidents': 'skin_wound_accident', 'adl': 'adl_iadl_rehabilitation',
    'living': 'life_family_intention_contact_document', 'care_level': 'care_service_plan',
    'care_services': 'care_service_plan', 'care_team': 'life_family_intention_contact_document',
    'allergies': 'diagnosis_history_allergy',
    'devices': 'medical_device_procedure', 'preferences': 'life_family_intention_contact_document',
    'medication_management': 'medication_adherence_adverse_effect',
    'nutrition': 'nutrition_hydration_swallowing_oral', 'excretion': 'excretion',
    'skin_wound': 'skin_wound_accident', 'oral_health': 'nutrition_hydration_swallowing_oral',
    'cognition': 'sleep_cognition_psychological_communication',
    'adverse_events': 'medication_adherence_adverse_effect',
    'observations': 'vitals_measurement_labs', 'plan_goals': 'care_service_plan',
    'orders_documents': 'life_family_intention_contact_document',
    'followup': 'request_instruction_progress',
}
_FACT_ATTRIBUTE_LABELS = (('quantity', '量'), ('polarity', '極性'), ('epistemic', '確度'),
                          ('workflow_status', '状態'), ('action', '行為'), ('valid_time', '有効時点'),
                          ('actor', '記録者'))


@dataclass(frozen=True)
class EvidenceRef:
    surface: str
    quote: str
    start: int | None = None
    end: int | None = None


@dataclass(frozen=True)
class SummaryRow:
    id: str
    domain: str
    kind: str
    fields: dict = field(default_factory=dict)
    subject: str = 'patient'
    time: str | None = None
    state: dict = field(default_factory=dict)
    attribution: dict = field(default_factory=dict)
    evidence_refs: tuple[EvidenceRef, ...] = ()
    priority: int = 50


@dataclass(frozen=True)
class SummaryGroup:
    key: str
    label: str
    rows: tuple[SummaryRow, ...]


@dataclass(frozen=True)
class PostSummary:
    groups: tuple[SummaryGroup, ...]
    legacy_lines: tuple[str, ...] = ()
    fits: bool = True


def _items(doc, key):
    value = doc.get(key) if isinstance(doc, dict) else None
    return value if isinstance(value, list) else []


def _refs(body, *quotes):
    refs = []
    for quote in quotes:
        if not isinstance(quote, str) or not quote.strip():
            continue
        quote = quote.strip()
        span = locate_quote_span(body or '', quote)
        ref = EvidenceRef('body', body[span[0]:span[1]], span[0], span[1]) if span is not None \
            else EvidenceRef('body', quote)
        if ref not in refs:
            refs.append(ref)
    return tuple(refs)


def _state(status=None, negated=False, condition=None, verification='confirmed'):
    return {'status': status, 'negated': bool(negated), 'condition': condition,
            'verification': verification}


def _row(index, domain, kind, fields, body, quotes, *, subject='patient', time=None,
         state=None, attribution=None, priority=50, row_id=None):
    return SummaryRow(row_id or f'{domain}-{kind}-{index}', domain, kind, fields,
                      subject=subject, time=time, state=state or _state(),
                      attribution=attribution or {'directness': 'direct', 'observer': None,
                                                   'instructor': None},
                      evidence_refs=_refs(body, *quotes), priority=priority)



def _recheck(item, body, surface, subject, check_polarity=True):
    """``(status, negated)`` resolved from the current body when a stored candidate
    re-proves itself at read time, else None.

    Every axis must come out of the text through the existing scope readers:
    the evidence quote locates uniquely, the row's display surface locates inside
    it, a definite person axis agrees with the row's subject (an unattributed
    clause keeps the room's default reading), the period is not uncertain, a
    stored period agrees, and the target-bound polarity reads definite and agrees
    with a stored negation. Anything missing, ambiguous or disagreeing fails closed.
    ``check_polarity=False`` (relayed requests) proves only that the written action is
    really written: an imperative's surface is the content itself, so the assertion
    polarity scan does not apply. A surface the scan still reads as negated fails
    closed, since a negation cannot be shown on a request line."""
    evidence = item.get('evidence') if isinstance(item.get('evidence'), str) else ''
    if not evidence.strip() or not body:
        return None
    span = locate_quote_span(body, evidence)
    if span is None:
        return None
    target_end = span[1]
    if isinstance(surface, str) and surface.strip():
        inner = locate_quote_span(body[span[0]:span[1]], surface.strip())
        if inner is None:
            return None
        target_end = span[0] + inner[1]
    source_subject, source_status = source_axes(body, span[0], span[1], default='unknown')
    if source_subject in ('patient', 'family', 'other') and source_subject != subject:
        return None
    if source_status == 'unknown':
        return None
    stored = item.get('status')
    if stored in ('current', 'past', 'planned', 'conditional') and stored != source_status:
        return None
    polarity = source_polarity(body, span[0], span[1], target_end=target_end)
    if polarity is True and not check_polarity:
        return None
    if polarity is True and 'negated' in item and not item.get('negated'):
        return None
    if check_polarity and (polarity is None or ('negated' in item and bool(item.get('negated')) != (polarity is True))):
        return None
    return source_status, polarity is True


def _request_rows(llm, v1, body, clarity=False):
    rows = []
    for index, item in enumerate(_items(llm, 'requests')):
        if not isinstance(item, dict) or not (item.get('to') or item.get('action')):
            continue
        verification = 'candidate' if item_unverified(item) else 'confirmed'
        fields = {key: item.get(key) for key in ('to', 'from', 'action', 'due', 'due_text', 'condition')
                  if item.get(key) not in (None, '')}
        if clarity and verification == 'candidate' and _recheck(item, body, item.get('action'), 'patient', check_polarity=False) is not None:
            verification = 'confirmed'
        rows.append(_row(index, 'request_instruction_progress', str(item.get('kind') or 'request'),
                         fields, body, (item.get('evidence'), item.get('action'), item.get('condition'), item.get('due_text')),
                         time=item.get('due') or item.get('due_text'),
                         state=_state('requested', False, item.get('condition'), verification),
                         attribution={'directness': 'direct', 'observer': item.get('from'),
                                      'instructor': item.get('from')}, priority=90))
    if not _items(llm, 'requests'):
        for offset, item in enumerate(_items(v1, 'requests')):
            if not isinstance(item, dict) or not isinstance(item.get('ctx'), str) or not item['ctx']:
                continue
            rows.append(_row(1000 + offset, 'request_instruction_progress',
                             str(item.get('kind') or 'request'), {'text': item['ctx']}, body, (item['ctx'],),
                             state=_state('requested', verification='candidate'), priority=45))
    return rows


def _vital_rows(llm, v1, context, selected_facts=False):
    body = context[0]
    source = llm if selected_facts or isinstance(llm.get('vitals'), dict) else v1
    vitals = source.get('vitals') if isinstance(source.get('vitals'), dict) else {}
    vitals = scoped_vitals(vitals, context)
    rows = []
    for index, (key, value) in enumerate(vitals.items()):
        if key not in _VITAL_LABEL or type(value) not in (int, float):
            continue
        rows.append(_row(index, 'vitals_measurement_labs', 'measurement',
                         {'name': _VITAL_LABEL[key], 'value': value, 'unit': _VITAL_UNIT[key]},
                         body, (str(value),), priority=80))
    return rows


def _lab_rows(llm, context):
    body, patient_name, _ = context
    rows = []
    for index, item in enumerate(_items(llm, 'labs')):
        if not isinstance(item, dict) or not item.get('name') or type(item.get('value')) not in (int, float, str):
            continue
        scope = item_scope(item, context, item['name'])
        subject = room_subject(item, context, item['name'], item.get('subject')
                               or (scope if scope in ('family', 'other', 'unknown') else 'patient'))
        status = item.get('status') or (scope if scope in _TIME_SCOPE_LABEL else None)
        contextual = (subject in ('family', 'other') or status in ('planned', 'conditional')
                      or scope not in ('patient', 'past') or bool(item.get('condition')))
        evidence = item.get('evidence') if isinstance(item.get('evidence'), str) else None
        located = evidence is not None and locate_quote_span(body, evidence) is not None
        fields = {'name': item['name'], 'value': item['value']}
        if isinstance(item.get('unit'), str) and item['unit']:
            fields['unit'] = item['unit']
        if item.get('flag') in _LAB_FLAG_LABEL:
            fields['flag'] = item['flag']
        # the legacy card's judgment: a quote cut from a longer source value,
        # a unit or flag mismatch, or a salt stem never reads as a confirmed result
        normalized = clinical_labs.lab_candidate(
            item['name'], item['value'], item.get('unit') if isinstance(item.get('unit'), str) else None,
            evidence if located else None,
            unverified=item_unverified(item) or contextual,
            flag=item.get('flag') if item.get('flag') in _LAB_FLAG_LABEL else None,
            subject=subject if subject in ('patient', 'family', 'other') else None,
            status=status if status in ('current', 'past', 'planned') else None,
            measured_on=item.get('measured_on'), condition=item.get('condition'),
            patient_name=patient_name, source_body=body)
        verification = 'candidate' if normalized['confirmation'] == 'unverified' else 'confirmed'
        measured_on = normalized.get('measured_on')
        raw_measured_on = item.get('measured_on')
        evidence_text = item.get('evidence') or ''
        raw_pos = evidence_text.find(raw_measured_on) if isinstance(raw_measured_on, str) else -1
        report_role = raw_pos >= 0 and re.match(r'(?:の|に(?:は)?)?(?:報告|記載|作成|発行|登録|入力|送信)', evidence_text[raw_pos + len(raw_measured_on):])
        if measured_on is None and isinstance(raw_measured_on, str) and raw_measured_on \
                and (clinical_dates.measurement_day(raw_measured_on) is not None
                     or re.fullmatch(r'本日|今日|昨日|一昨日|[0-9０-９]+日前', raw_measured_on)) \
                and raw_pos >= 0 and not report_role:
            measured_on = raw_measured_on
        rows.append(_row(index, 'vitals_measurement_labs', 'lab', fields, body,
                         (item.get('evidence'), item['name']), subject=subject,
                         time=measured_on,
                         state=_state(status, False, item.get('condition'), verification),
                         priority=80))
    return rows


def _symptom_rows(llm, v1, context, clarity=False):
    body = context[0]
    rows = []
    if not _items(llm, 'symptoms'):
        for index, text in enumerate(_items(v1, 'symptoms')):
            if isinstance(text, str) and text \
                    and item_scope({}, context, text) == 'patient':
                rows.append(_row(1000 + index, 'symptom_condition_pain', 'symptom', {'text': text},
                                 body, (text,), state=_state('mentioned'), priority=45))
    for index, item in enumerate(_items(llm, 'symptoms')):
        if not isinstance(item, dict) or not isinstance(item.get('text'), str) or not item['text']:
            continue
        if item.get('subject') in ('family', 'other') or item_scope(item, context, item['text']) != 'patient':
            continue
        verification = 'candidate' if item_unverified(item) else 'confirmed'
        fields = {'text': item['text']}
        for key in ('severity', 'onset', 'duration'):
            if isinstance(item.get(key), str) and item[key]:
                fields[key] = item[key]
        subject = item.get('subject') or 'patient'
        status, negated = item.get('status'), bool(item.get('negated'))
        if clarity and verification == 'candidate':
            resolved = _recheck(item, body, item['text'], subject)
            if resolved is not None:
                status, negated = resolved[0] or status, resolved[1]
                verification = 'confirmed'
        rows.append(_row(index, 'symptom_condition_pain', 'symptom', fields, body, (item.get('evidence'), item['text']),
                         subject=subject, time=item.get('onset'),
                         state=_state(status, negated, None, verification),
                         priority=70))
    return rows


def _medication_display(item, body):
    return medication_display_name(item, body=body)


def _med_rows(llm, v1, context):
    body = context[0]
    rows = []
    for index, item in enumerate(_items(llm, 'meds')):
        if not isinstance(item, dict) or not item.get('name') or not med_in_patient_scope(item, context):
            continue
        fields = {key: item[key] for key in ('name', 'dose', 'route', 'freq', 'form', 'timing', 'days', 'period')
                  if item.get(key) not in (None, '')}
        if item.get('prn') is True:
            fields['prn'] = True
        fields['display_name'] = _medication_display(item, body)
        action = item.get('action') if isinstance(item.get('action'), str) else 'none'
        if action in _RX_LABEL:
            fields['action'] = action
        rows.append(_row(index, 'medication_adherence_adverse_effect', 'medication', fields, body,
                         (item.get('evidence'), item.get('name')), subject=item.get('subject') or 'patient',
                         state=_state(item.get('status') or action, bool(item.get('negated')),
                                      item.get('condition')),
                         priority=75))
    if _empty_field(llm, 'meds'):
        for offset, item in enumerate(_items(v1, 'medications')):
            if not isinstance(item, dict) or not item.get('name') \
                    or item_scope(item, context, str(item['name'])) != 'patient':
                continue
            rows.append(_row(1000 + offset, 'medication_adherence_adverse_effect', 'medication',
                             {**{key: item[key] for key in ('name', 'dose') if item.get(key)},
                              'display_name': _medication_display(item, body)},
                             body, (item.get('name'),), state=_state('candidate', verification='candidate'),
                             priority=40))
        for offset, item in enumerate(_items(v1, 'rx_actions')):
            if not rx_action_shown(item, context):
                continue
            rows.append(_row(1100 + offset, 'medication_adherence_adverse_effect', 'medication_action',
                             {'action': item.get('action'), 'text': item['ctx']}, body, (item['ctx'],),
                             state=_state(item.get('action'), verification='candidate'), priority=40))
    return rows


def _event_rows(llm, v1, context, selected_facts=False, clarity=False):
    body = context[0]
    rows = []
    records = _items(llm, 'event_records')
    for index, item in enumerate(records):
        if not isinstance(item, dict) or item.get('kind') not in _EVENT_LABEL:
            continue
        domain = _EVENT_DOMAIN.get(item['kind'], 'appointment_schedule_transition')
        detail = item.get('care_detail') if isinstance(item.get('care_detail'), dict) else {}
        fields = {'event': item['kind'], 'label': _EVENT_LABEL[item['kind']]}
        for key in ('date_text', 'actor'):
            if isinstance(item.get(key), str) and item[key]:
                fields[key] = item[key]
        if detail.get('event_type'):
            fields['care_detail'] = detail['event_type']
        for key in ('workflow_status', 'date_text', 'service_actor'):
            if isinstance(detail.get(key), str) and detail[key] and key not in fields:
                fields['date_text' if key == 'date_text' else key] = detail[key]
        verification = 'candidate' if item_unverified(item) else 'confirmed'
        subject = room_subject(item, context, subject=item.get('subject') or 'patient')
        status, negated = item.get('status'), item.get('negated') is True
        if clarity and verification == 'candidate':
            label = _EVENT_LABEL[item['kind']]
            surface = (label if '/' not in label else '')                 or item.get('date_text') or detail.get('date_text') or item.get('actor') or detail.get('service_actor')
            resolved = _recheck(item, body, surface, subject)
            if resolved is not None:
                status, negated = resolved[0] or status, resolved[1]
                verification = 'confirmed'
        row = _row(index, domain, 'event_record', fields, body, (item.get('evidence'),),
                   subject=subject,
                   time=item.get('date_text') or detail.get('date_text'),
                   state=_state(status, negated, None, verification),
                   priority=60)
        span = item.get('span')
        evidence = item.get('evidence')
        if isinstance(span, dict) and type(span.get('start')) is type(span.get('end')) is int \
                and 0 <= span['start'] < span['end'] <= len(body) \
                and isinstance(evidence, str) and body[span['start']:span['end']] == evidence:
            row = replace(row, evidence_refs=(EvidenceRef('body', evidence, span['start'], span['end']),))
        rows.append(row)
    if records:
        if selected_facts and 'media_ref' in _items(v1, 'events') \
                and not any(row.fields.get('event') == 'media_ref' for row in rows):
            rows.append(_row(999, 'life_family_intention_contact_document', 'event',
                             {'event': 'media_ref', 'label': _EVENT_LABEL['media_ref']}, body,
                             (_EVENT_LABEL['media_ref'],), subject=room_subject({}, context),
                             state=_state('mentioned'), priority=45))
        return rows
    events = list(_items(llm, 'events'))
    if selected_facts:
        events += [event for event in _items(v1, 'events') if event == 'media_ref' and event not in events]
    elif not events or events == ['media_ref']:
        events += [event for event in _items(v1, 'events') if event not in events]
    for index, event in enumerate(events):
        if not isinstance(event, str) or event not in _EVENT_LABEL:
            continue
        domain = _EVENT_DOMAIN.get(event, 'appointment_schedule_transition')
        rows.append(_row(index, domain, 'event', {'event': event, 'label': _EVENT_LABEL[event]}, body,
                         (_EVENT_LABEL[event],), subject=room_subject({}, context),
                         state=_state('mentioned'), priority=45))
    return rows


def _patient_context_rows(llm, context):
    body = context[0]
    rows = []
    for index, item in enumerate(_items(llm, 'patient_context')):
        if not isinstance(item, dict) or item.get('category') not in _CONTEXT_DOMAIN:
            continue
        evidence = item.get('evidence') if isinstance(item.get('evidence'), str) else ''
        span = locate_quote_span(body or '', evidence) if evidence.strip() else None
        text = evidence.strip() or (item.get('text') if isinstance(item.get('text'), str) else '')
        if not text:
            continue
        # A current approved detail puts the post on the legacy card, which shows it on its own line.
        # A past or negated one withholds the whole statement, which quotes the same source.
        if any(isinstance(detail, dict) and detail.get('key') in _CARD_DETAIL_LABEL
               and isinstance(detail.get('value'), str) and detail['value'].strip()
               and noncurrent_detail(body, detail.get('evidence'), detail['value'],
                                     key=detail['key'], subject=item.get('subject'))
               for detail in (item.get('details') if isinstance(item.get('details'), list) else [])):
            continue
        subject = room_subject(item, context, text, item.get('subject')
                               if item.get('subject') in ('patient', 'family', 'other') else 'patient')
        status, negated = 'unknown', False
        if span is not None:
            source_subject, source_status = source_axes(body, span[0], span[1], default='unknown')
            if subject != source_subject and source_subject in ('patient', 'family', 'other') \
                    and item.get('category') not in ('medication_management', 'care_team'):
                item = {**item, 'unverified': True}
            status = source_status
            surface = item.get('text') if isinstance(item.get('text'), str) else ''
            inner = locate_quote_span(body[span[0]:span[1]], surface) if surface else None
            if inner is not None:
                polarity = source_polarity(body, span[0], span[1], target_end=span[0] + inner[1])
                negated = polarity is True
        fields = {'statement': text, 'category': item['category']}
        verification = 'candidate' if item_unverified(item) or span is None else 'confirmed'
        rows.append(_row(2000 + index, _CONTEXT_DOMAIN[item['category']], 'patient_context', fields, body,
                         (evidence,), subject=subject,
                         state=_state(status, negated, None, verification), priority=42))
    return rows


def _plan_rows(v1, context):
    body = context[0]
    rows = []
    for index, item in enumerate(_items(v1, 'med_periods')):
        if not isinstance(item, dict) or not item.get('raw') \
                or item_scope(item, context, item['raw']) != 'patient':
            continue
        rows.append(_row(index, 'medication_adherence_adverse_effect', 'medication_period',
                         {'start': item.get('start'), 'end': item.get('end'), 'text': item['raw']},
                         body, (item['raw'],), time=item.get('start'), state=_state(item.get('status') or 'current'),
                         priority=55))
    if isinstance(v1.get('next_planned'), str) and v1['next_planned']:
        rows.append(_row(0, 'appointment_schedule_transition', 'appointment',
                         {'date': v1['next_planned'], 'label': '次回予定'}, body, (v1['next_planned'],),
                         time=v1['next_planned'], state=_state('planned'), priority=60))
    return rows


def _canonical_rows(llm, context):
    body = context[0]
    rows = []
    seen = set()
    for index, fact in enumerate(_items(llm, 'canonical_facts')):
        if not isinstance(fact, dict) or fact.get('kind') not in _CANONICAL_DOMAIN:
            continue
        statement, fid = fact.get('statement'), fact.get('fact_id')
        if not isinstance(statement, str) or not statement.strip() or not isinstance(fid, str) \
                or not fid.strip() or fid in seen:
            continue
        seen.add(fid)
        scope = item_scope({'evidence': fact.get('evidence_quote')}, context, statement)
        scoped_subject = scope if scope in ('family', 'other', 'unknown') else 'patient'
        fields = {'statement': statement.strip(), 'finding_label': _FINDING_LABEL[fact['kind']]}
        if isinstance(fact.get('subject'), str) and fact['subject'].strip():
            fields['subject_text'] = fact['subject'].strip()
        elif scoped_subject != 'patient':
            fields['subject_text'] = {'family': '家族', 'other': '本人以外', 'unknown': '未確認'}[scoped_subject]
        for key, _label_text in _FACT_ATTRIBUTE_LABELS:
            if isinstance(fact.get(key), str) and fact[key] not in ('', 'unknown'):
                fields[key] = fact[key]
        if isinstance(fact.get('event_time'), str) and fact['event_time'].strip():
            fields['event_time'] = fact['event_time'].strip()
        temporal_scope = scope if scope in _TIME_SCOPE_LABEL else None
        state = _state(fact.get('workflow_status') or temporal_scope,
                       fact.get('polarity') == 'negated', None)
        rows.append(_row(index, _CANONICAL_DOMAIN[fact['kind']], fact['kind'],
                         fields, body, (fact.get('evidence_quote') or statement,),
                         subject=scoped_subject, time=fact.get('event_time'),
                         state=state, priority=65, row_id=fid))
    return rows


def hearsay_source(row):
    """``(hearsay, relative)``: whether the row's quote words a report from someone else, and the relative it names."""
    quote = row.evidence_refs[0].quote if row.evidence_refs else ''
    hearsay = bool(re.search(r'そうです|とのこと|という話|聞いた話|伝聞', quote))
    source = re.search(r'長女|長男|次女|次男|息子|娘|妻|夫|母|父|家族', quote)
    return hearsay, source.group() if source else None


def post_summary_from_documents(v1=None, llm=None, *, body='', patient_name=None, default_subject='patient',
                                legacy_lines=(), selected_facts=None, sender=None, clarity=False):
    """Build the grouped summary IR from already selected synthetic or current artifacts."""
    v1, llm = v1 or {}, llm or {}
    if selected_facts is None:
        selected_facts = bool(llm)
    context = (body or '', patient_name, default_subject)
    rows = [*_request_rows(llm, v1, body, clarity), *_vital_rows(llm, v1, context, selected_facts), *_lab_rows(llm, context),
            *_symptom_rows(llm, v1, context, clarity), *_med_rows(llm, v1, context), *_event_rows(llm, v1, context, selected_facts, clarity),
            *_plan_rows(v1, context), *_canonical_rows(llm, context), *_patient_context_rows(llm, context)]
    if isinstance(sender, str) and sender.strip():
        sender = sender.strip()
        attributed = []
        for row in rows:
            hearsay, source = hearsay_source(row)
            attribution = dict(row.attribution)
            attribution['observer'] = attribution.get('observer') or (source if hearsay and source else sender)
            if row.domain == 'request_instruction_progress' and row.kind in ('request', 'question', 'self_plan'):
                attribution['instructor'] = attribution.get('instructor') or sender
            attribution['directness'] = 'hearsay' if hearsay else 'direct'
            attributed.append(replace(row, attribution=attribution))
        rows = attributed
    groups = []
    for key, label, domains in DISPLAY_GROUPS:
        selected = tuple(row for row in rows if row.domain in domains)
        if selected:
            groups.append(SummaryGroup(key, label, selected))
    return PostSummary(tuple(groups), tuple(legacy_lines), fits=bool(groups))


def _field_text(row):
    fields = row.fields
    if row.domain == 'request_instruction_progress' and row.kind in ('request', 'question', 'self_plan', *_REQ_LABEL):
        to = fields.get('to')
        target = '' if to in (None, '', '不明', 'unknown', '-') else f'{to}へ'
        prefix = {'self_plan': '予定:', 'question': '確認依頼:'}.get(row.kind, '')
        if not prefix and row.kind in _REQ_LABEL and row.kind != 'request':
            prefix = _REQ_LABEL[row.kind] + ':'
        sender = fields.get('from')
        if sender not in (None, '', '不明', 'unknown', '-'):
            prefix += f'{sender}→'
        action = str(fields.get('action') or fields.get('text') or '')
        due = fields.get('due') or fields.get('due_text')
        suffix = f'(期限:{due})' if due else ''
        if fields.get('condition'):
            suffix += f"(条件:{fields['condition']})"
        return prefix + target + action + suffix
    if row.kind in ('measurement', 'lab'):
        value = f"{fields.get('name')} {fields.get('value')}"
        if fields.get('unit'):
            value += str(fields['unit'])
        if fields.get('flag') in _LAB_FLAG_LABEL:
            value += f"({_LAB_FLAG_LABEL[fields['flag']]})"
        if row.time:
            value += f'(測定時期:{row.time})'
        if row.state.get('status') in _TIME_SCOPE_LABEL:
            value += f"({_TIME_SCOPE_LABEL[row.state['status']]})"
        return value
    if row.kind == 'symptom':
        value = str(fields.get('text') or '')
        detail = []
        if fields.get('severity') in _SEVERITY_LABEL:
            detail.append(_SEVERITY_LABEL[fields['severity']])
        detail.extend(str(fields[key]) for key in ('onset', 'duration') if fields.get(key))
        if detail:
            value += '(' + '・'.join(detail) + ')'
        if row.state.get('negated'):
            value += 'なし'
        elif row.state.get('status') == 'resolved':
            value += '(消失)'
        elif row.state.get('status') == 'past':
            value += '(過去)'
        return value
    if row.kind == 'medication_action':
        return str(fields.get('text') or '')
    if row.kind == 'medication_period':
        return f"服薬期間: {fields.get('start') or ''}〜{fields.get('end') or '?'}"
    if row.kind == 'appointment':
        return f"次回予定: {fields.get('date')}"
    if row.kind == 'medication':
        value = str(fields.get('display_name') or fields.get('name') or '')
        action = _RX_LABEL.get(fields.get('action'))
        if action and action != '変更なし':
            value += f"[{action}]"
        if row.state.get('status') == 'planned':
            value += '[予定]'
        detail = []
        if fields.get('route'):
            detail.append(_ROUTE_LABEL.get(fields['route'], str(fields['route'])))
        if fields.get('freq'):
            detail.append(str(fields['freq']))
        detail.extend(str(fields[key]) for key in ('form', 'timing', 'days', 'period') if fields.get(key))
        if fields.get('prn') is True:
            detail.append('頓服')
        if detail:
            value += '（' + '・'.join(detail) + '）'
        return value
    if row.kind == 'event_record':
        value = str(fields.get('label') or '')
        if fields.get('care_detail'):
            value += f"({_CARE_DETAIL_LABEL.get(fields['care_detail'], fields['care_detail'])})"
        if fields.get('workflow_status') in _WORKFLOW_LABEL and fields['workflow_status'] != 'unknown':
            value += f"[{_WORKFLOW_LABEL[fields['workflow_status']]}]"
        if fields.get('date_text'):
            value += f"({fields['date_text']})"
        actor = fields.get('service_actor') or fields.get('actor')
        if actor:
            value += f"({actor})"
        cancelled = row.state.get('negated') and row.state.get('status') in ('planned', 'conditional')
        if row.state.get('status') in _TIME_SCOPE_LABEL and not cancelled:
            value += f"({_TIME_SCOPE_LABEL[row.state['status']]})"
        if cancelled:
            value += '(取消)'
        elif row.state.get('negated'):
            value += 'なし'
        return value
    if row.kind == 'event':
        return str(fields.get('label') or '')
    if row.kind == 'patient_context':
        value = str(fields.get('statement') or '')
        if row.state.get('status') in _TIME_SCOPE_LABEL:
            value += f"({_TIME_SCOPE_LABEL[row.state['status']]})"
        return value
    if fields.get('finding_label'):
        attrs = []
        if fields.get('subject_text'):
            attrs.append('対象:' + str(fields['subject_text']))
        attrs.extend(f'{label}:{fields[key]}' for key, label in _FACT_ATTRIBUTE_LABELS if fields.get(key))
        if fields.get('event_time'):
            attrs.append('時点:' + str(fields['event_time']))
        if row.state.get('status') in _TIME_SCOPE_LABEL and not fields.get('workflow_status'):
            attrs.append('原文:' + _TIME_SCOPE_LABEL[row.state['status']])
        qualifier = f"（{'、'.join(attrs)}）" if attrs else ''
        value = f"{fields['finding_label']}｜{qualifier}{fields.get('statement') or ''}"
        if row.evidence_refs and row.evidence_refs[0].quote and row.evidence_refs[0].quote != fields.get('statement'):
            value += f"（根拠:{row.evidence_refs[0].quote}）"
        return value
    return str(fields.get('statement') or '')


def _within_budget(lines, *, max_chars=None, max_bytes=None):
    visual_lines = [part for line in lines for part in line.splitlines()]
    if max_chars is not None and any(len(line) > max_chars for line in visual_lines):
        return False
    if max_bytes is not None and any(len(line.encode('utf-8')) > max_bytes for line in visual_lines):
        return False
    return True


def render_post_summary(frame, *, max_chars=None, max_bytes=None):
    """Render grouped rows within a shared budget, falling back when it does not fit."""
    if not frame.fits or not frame.groups:
        return list(frame.legacy_lines)
    lines = []
    for group in frame.groups:
        rows = []
        for row in group.rows:
            text = _field_text(row)
            if not text:
                continue
            if row.state.get('verification') == 'candidate':
                text += '（未確認）'
            if row.subject in ('family', 'other', 'unknown'):
                text += {'family': '(対象:家族)', 'other': '(対象:本人以外)', 'unknown': '(対象:未確認)'}[row.subject]
            if row.state.get('condition') and row.domain != 'request_instruction_progress':
                text += f"(条件:{row.state['condition']})"
            rows.append(text)
        if len(rows) == 1:
            lines.append(f'{group.label}: {rows[0]}')
        elif rows:
            lines.append(f'{group.label}:\n' + '\n'.join('　・' + row for row in rows))
    if not lines or not _within_budget(lines, max_chars=max_chars, max_bytes=max_bytes):
        return list(frame.legacy_lines)
    return lines


def frame_json(frame):
    """Stable JSON representation for adapter tests and future transport contracts."""
    def default(value):
        if isinstance(value, (PostSummary, SummaryGroup, SummaryRow, EvidenceRef)):
            return value.__dict__
        if isinstance(value, tuple):
            return list(value)
        raise TypeError(type(value).__name__)
    return json.dumps(frame, ensure_ascii=False, sort_keys=True, default=default)

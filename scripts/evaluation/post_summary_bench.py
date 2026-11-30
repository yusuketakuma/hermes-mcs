"""Offline 15-domain benchmark for evidence-bound post-summary claims.

Evaluation only: nothing here is imported by periodic jobs.  The harness
scores already-produced claims; it does not call a model, open a ledger, or
connect to a service.  A producer writes normalized extraction, validation,
and display claims as JSON, and this module scores the three stages apart.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

DOMAINS = (
    'request_instruction_progress',
    'vitals_measurement_labs',
    'symptom_condition_pain',
    'diagnosis_history_allergy',
    'adl_iadl_rehabilitation',
    'nutrition_hydration_swallowing_oral',
    'excretion',
    'sleep_cognition_psychological_communication',
    'skin_wound_accident',
    'medical_device_procedure',
    'medication_adherence_adverse_effect',
    'care_service_plan',
    'appointment_schedule_transition',
    'life_family_intention_contact_document',
    'unclassified_provenance',
)

DOMAIN_LABELS = {
    'request_instruction_progress': '依頼・指示・進捗',
    'vitals_measurement_labs': 'バイタル・測定・検査',
    'symptom_condition_pain': '症状・全身状態・疼痛',
    'diagnosis_history_allergy': '診断・既往・アレルギー',
    'adl_iadl_rehabilitation': 'ADL・IADL・リハビリ',
    'nutrition_hydration_swallowing_oral': '食事・水分・嚥下・口腔',
    'excretion': '排泄',
    'sleep_cognition_psychological_communication': '睡眠・認知・心理・意思疎通',
    'skin_wound_accident': '皮膚・創傷・事故',
    'medical_device_procedure': '医療機器・処置',
    'medication_adherence_adverse_effect': '薬剤・服薬・副作用',
    'care_service_plan': '医療・介護サービス・ケアプラン',
    'appointment_schedule_transition': '受診・予定・移行',
    'life_family_intention_contact_document': '生活・家族・意向・連絡・書類',
    'unclassified_provenance': '未分類・出典',
}

DISPLAY_GROUPS = (
    ('requests', '依頼・指示', ('request_instruction_progress',)),
    ('measurements', 'バイタル・測定', ('vitals_measurement_labs',)),
    ('condition', '状態変化', (
        'symptom_condition_pain',
        'diagnosis_history_allergy',
        'adl_iadl_rehabilitation',
        'nutrition_hydration_swallowing_oral',
        'excretion',
        'sleep_cognition_psychological_communication',
        'skin_wound_accident',
        'medical_device_procedure',
    )),
    ('medication', '薬剤', ('medication_adherence_adverse_effect',)),
    ('services', 'サービス・予定・移行', (
        'care_service_plan',
        'appointment_schedule_transition',
    )),
    ('life', '生活・家族・連絡', ('life_family_intention_contact_document',)),
)

DOMAIN_TO_GROUP = {domain: group for group, _label, domains in DISPLAY_GROUPS for domain in domains}

# How the current extraction surfaces overlap the 15 evaluation domains.  A
# missing entry is an explicit gap, not evidence that the post lacks the fact.
CURRENT_FIELD_DOMAINS = {
    'requests': ('request_instruction_progress',),
    'vitals': ('vitals_measurement_labs',),
    'labs': ('vitals_measurement_labs',),
    'symptoms': ('symptom_condition_pain',),
    'meds': ('medication_adherence_adverse_effect',),
    'events': (
        'appointment_schedule_transition',
        'skin_wound_accident',
        'life_family_intention_contact_document',
        'care_service_plan',
    ),
    'event_records': (
        'appointment_schedule_transition',
        'skin_wound_accident',
        'life_family_intention_contact_document',
        'care_service_plan',
        'medical_device_procedure',
    ),
}

PATIENT_CONTEXT_CATEGORY_DOMAINS = {
    'adl': 'adl_iadl_rehabilitation',
    'adverse_events': 'medication_adherence_adverse_effect',
    'allergies': 'diagnosis_history_allergy',
    'care_level': 'care_service_plan',
    'care_services': 'care_service_plan',
    'care_team': 'life_family_intention_contact_document',
    'cognition': 'sleep_cognition_psychological_communication',
    'contacts': 'life_family_intention_contact_document',
    'course': 'symptom_condition_pain',
    'demographics': 'life_family_intention_contact_document',
    'devices': 'medical_device_procedure',
    'diagnoses': 'diagnosis_history_allergy',
    'excretion': 'excretion',
    'followup': 'request_instruction_progress',
    'history': 'diagnosis_history_allergy',
    'incidents': 'skin_wound_accident',
    'living': 'life_family_intention_contact_document',
    'medication_management': 'medication_adherence_adverse_effect',
    'nutrition': 'nutrition_hydration_swallowing_oral',
    'observations': 'vitals_measurement_labs',
    'oral_health': 'nutrition_hydration_swallowing_oral',
    'orders_documents': 'life_family_intention_contact_document',
    'plan_goals': 'care_service_plan',
    'preferences': 'life_family_intention_contact_document',
    'services_provided': 'care_service_plan',
    'skin_wound': 'skin_wound_accident',
}

DIRECTNESSES = ('direct', 'hearsay', 'unknown')
STAGES = ('extraction', 'validation', 'display')
SURFACES = ('summary', 'detail', 'provenance')
_STATUSES = {'current', 'past', 'planned', 'conditional', 'completed', 'cancelled', 'unknown'}
_CLAIM_KEYS = {
    'id', 'domain', 'kind', 'fields', 'subject', 'time', 'state', 'attribution',
    'evidence_refs', 'priority', 'surfaces', 'safety_critical', 'verification',
}
_STATE_KEYS = {'status', 'negated', 'condition'}
_ATTRIBUTION_KEYS = {'directness', 'observer', 'instructor'}
_EVIDENCE_KEYS = {'surface', 'quote', 'start', 'end', 'artifact', 'page', 'version'}


def display_group(domain):
    """Ordered display group for a domain, or None for provenance-only rows."""
    return DOMAIN_TO_GROUP.get(domain)


def corpus_digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_cases(path):
    raw = json.loads(Path(path).read_text(encoding='utf-8'))
    cases = raw.get('cases')
    if not isinstance(cases, list):
        raise ValueError('cases_file_invalid')
    for case in cases:
        validate_case(case)
    return cases


def validate_case(case):
    """Validate one frozen synthetic gold case, including evidence offsets."""
    if not isinstance(case, dict) or not isinstance(case.get('id'), str) or not case['id']:
        raise ValueError('case_id_invalid')
    body = case.get('body')
    if not isinstance(body, str) or not body.strip():
        raise ValueError(f'{case["id"]}:body_invalid')
    claims = case.get('claims')
    if not isinstance(claims, list) or not claims:
        raise ValueError(f'{case["id"]}:claims_invalid')
    ids = set()
    for claim in claims:
        claim_id = claim.get('id')
        if not isinstance(claim_id, str) or claim_id in ids:
            raise ValueError(f'{case["id"]}:claim_id_invalid')
        ids.add(claim_id)
        normalized = normalize_claim(claim, require_id=True)
        if not isinstance(claim.get('surfaces'), list) or not claim['surfaces'] \
                or set(claim['surfaces']) - set(SURFACES):
            raise ValueError(f'{case["id"]}:{claim_id}:surfaces_invalid')
        for ref in normalized['evidence_refs']:
            if ref.get('surface') != 'body':
                continue
            start, end = ref.get('start'), ref.get('end')
            if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(body):
                raise ValueError(f'{case["id"]}:{claim_id}:evidence_span_invalid')
            if body[start:end] != ref.get('quote'):
                raise ValueError(f'{case["id"]}:{claim_id}:evidence_quote_mismatch')
    return True


def normalize_claim(claim, *, require_id=False):
    """Return a canonical claim or raise ValueError with a stable reason."""
    if not isinstance(claim, dict) or set(claim) - _CLAIM_KEYS:
        raise ValueError('claim_shape_invalid')
    if require_id and not isinstance(claim.get('id'), str):
        raise ValueError('claim_id_invalid')
    if claim.get('domain') not in DOMAINS:
        raise ValueError('domain_invalid')
    if not isinstance(claim.get('kind'), str) or not claim['kind'].strip():
        raise ValueError('kind_invalid')
    fields = claim.get('fields')
    if not isinstance(fields, dict) or any(not isinstance(key, str) or not key for key in fields):
        raise ValueError('fields_invalid')
    if not isinstance(claim.get('subject'), str) or not claim['subject'].strip():
        raise ValueError('subject_invalid')
    if claim.get('time') is not None and not isinstance(claim.get('time'), str):
        raise ValueError('time_invalid')
    state = claim.get('state')
    if not isinstance(state, dict) or set(state) - _STATE_KEYS:
        raise ValueError('state_invalid')
    if state.get('status') not in _STATUSES:
        raise ValueError('status_invalid')
    if type(state.get('negated')) is not bool:
        raise ValueError('negated_invalid')
    if state.get('condition') is not None and not isinstance(state.get('condition'), str):
        raise ValueError('condition_invalid')
    attribution = claim.get('attribution')
    if not isinstance(attribution, dict) or set(attribution) - _ATTRIBUTION_KEYS \
            or attribution.get('directness') not in DIRECTNESSES:
        raise ValueError('attribution_invalid')
    for key in ('observer', 'instructor'):
        if attribution.get(key) is not None and not isinstance(attribution.get(key), str):
            raise ValueError('attribution_invalid')
    refs = claim.get('evidence_refs')
    if not isinstance(refs, list) or not refs:
        raise ValueError('evidence_invalid')
    for ref in refs:
        if not isinstance(ref, dict) or set(ref) - _EVIDENCE_KEYS \
                or not isinstance(ref.get('quote'), str) or not ref['quote']:
            raise ValueError('evidence_invalid')
    if type(claim.get('priority')) is not int:
        raise ValueError('priority_invalid')
    verification = claim.get('verification', 'confirmed')
    if verification not in ('confirmed', 'candidate'):
        raise ValueError('verification_invalid')
    return {
        **{key: claim.get(key) for key in ('id', 'domain', 'kind', 'subject', 'time', 'priority')},
        'fields': dict(fields),
        'state': dict(state),
        'attribution': dict(attribution),
        'evidence_refs': [dict(ref) for ref in refs],
        'surfaces': list(claim.get('surfaces') or []),
        'safety_critical': claim.get('safety_critical') is True,
        'verification': verification,
    }


def _valid_evidence(ref, body):
    """Whether one output evidence reference is internally source-bound."""
    if ref.get('surface') != 'body':
        return bool(ref.get('quote'))
    start, end = ref.get('start'), ref.get('end')
    return type(start) is type(end) is int and 0 <= start < end <= len(body) \
        and body[start:end] == ref.get('quote')


def _same_evidence(expected, actual):
    if expected.get('surface') != actual.get('surface'):
        return False
    if expected.get('quote') and expected.get('quote') == actual.get('quote'):
        return True
    if all(type(ref.get('start')) is int and type(ref.get('end')) is int
           for ref in (expected, actual)):
        return expected['start'] < actual['end'] and actual['start'] < expected['end']
    return False


def _evidence_match(expected, actual, body):
    """One actual reference must be both source-bound and overlapping gold."""
    any_grounded = False
    for got in actual['evidence_refs']:
        if not _valid_evidence(got, body):
            continue
        any_grounded = True
        if any(_same_evidence(want, got) for want in expected['evidence_refs']):
            return None
    return 'ungrounded' if not any_grounded else 'wrong_evidence'


def _axis_mismatch(expected, actual):
    reasons = []
    if expected['subject'] != actual['subject']:
        reasons.append('wrong_subject')
    if expected['time'] != actual['time']:
        reasons.append('wrong_time')
    for key in ('status', 'negated', 'condition'):
        if expected['state'].get(key) != actual['state'].get(key):
            reasons.append('wrong_negation_condition' if key in ('negated', 'condition') else 'wrong_state')
    for key in ('directness', 'observer', 'instructor'):
        if expected['attribution'].get(key) != actual['attribution'].get(key):
            reasons.append('wrong_attribution')
    for key, value in expected['fields'].items():
        if actual['fields'].get(key) != value:
            if key in ('value', 'unit'):
                reasons.append('wrong_value_unit')
            else:
                reasons.append('wrong_field')
    return sorted(set(reasons))


def _numeric_grounded(value, actual, body):
    """A numeric value must fit inside one cited body span as a complete token."""
    text = str(value)
    forms = {text, text.removesuffix('.0')}
    patterns = [re.compile(rf'(?<![0-9.]){re.escape(form)}(?![0-9.])') for form in forms]
    for ref in actual['evidence_refs']:
        if ref.get('surface') == 'body':
            start, end = ref.get('start'), ref.get('end')
            if type(start) is type(end) is int and 0 <= start < end <= len(body) \
                    and body[start:end] == ref.get('quote'):
                for pattern in patterns:
                    if any(match.start() >= start and match.end() <= end
                           for match in pattern.finditer(body)):
                        return True
        elif any(pattern.search(ref.get('quote') or '') for pattern in patterns):
            return True
    return False


def _unsupported_attributes(expected, actual, body):
    """Added attributes whose scalar value is absent from the cited evidence."""
    evidence_text = '\n'.join(ref.get('quote') or '' for ref in actual['evidence_refs'])
    unsupported = []
    for key, value in actual['fields'].items():
        if key in expected['fields'] or value in (None, ''):
            continue
        if isinstance(value, bool):
            unsupported.append(key)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            if not _numeric_grounded(value, actual, body):
                unsupported.append(key)
        elif isinstance(value, str) and value not in evidence_text:
            unsupported.append(key)
    return unsupported


def claim_match(expected, actual, body):
    """Whether actual satisfies the gold claim, with machine-readable miss reasons."""
    if expected['domain'] != actual['domain'] or expected['kind'] != actual['kind']:
        return False, ['wrong_domain_or_kind']
    if (evidence_problem := _evidence_match(expected, actual, body)) is not None:
        return False, [evidence_problem]
    reasons = _axis_mismatch(expected, actual)
    if _unsupported_attributes(expected, actual, body):
        reasons.append('unsupported_attribute')
    return not reasons, sorted(set(reasons))


def _match_pairs(expected, actual, body):
    pairs = {}
    used = set()
    reasons = {}
    for index, want in enumerate(expected):
        best = None
        best_reasons = ['missing']
        near_misses = []
        for got_index, got in enumerate(actual):
            if got_index in used:
                continue
            ok, why = claim_match(want, got, body)
            if ok:
                best = got_index
                break
            if 'wrong_domain_or_kind' not in why:
                near_misses.append(why)
        if best is None and near_misses:
            near_misses.sort(key=lambda reasons: (
                bool({'wrong_evidence', 'ungrounded'} & set(reasons)), len(reasons), reasons))
            best_reasons = near_misses[0]
        if best is not None:
            pairs[index] = best
            used.add(best)
        else:
            reasons[index] = best_reasons
    return pairs, reasons


def score_stage(cases, outputs, stage):
    """Score normalized claims of one stage without network, ledger, or model calls.

    ``outputs`` is ``{case_id: [claim]}``.  Candidate rows are not true
    positives at any stage.  They are not false positives in extraction or
    validation, but showing one in display is a false assertion.
    """
    if stage not in STAGES:
        raise ValueError('stage_invalid')
    rows = []
    for case in cases:
        expected_all = [normalize_claim(claim, require_id=True) for claim in case['claims']]
        expected = ([claim for claim in expected_all if 'summary' in claim['surfaces']]
                    if stage == 'display' else expected_all)
        raw_actual = outputs.get(case['id'], [])
        actual, invalid = [], []
        for item in raw_actual if isinstance(raw_actual, list) else []:
            try:
                actual.append(normalize_claim(item))
            except ValueError as error:
                invalid.append(str(error))
        candidates = [claim for claim in actual if claim['verification'] == 'candidate']
        confirmed = [claim for claim in actual if claim['verification'] != 'candidate']
        # Display-stage output is the list the producer selected for the summary.
        # A provenance-only row placed there is therefore a false display, while
        # the gold side scores only rows permitted for the summary surface.
        shown = confirmed
        pairs, miss_reasons = _match_pairs(expected, shown, case['body'])
        matched_actual = set(pairs.values())
        violations = []
        fp = 0
        for index, claim in enumerate(shown):
            if index in matched_actual:
                continue
            fp += 1
            reason = 'unverified_shown' if claim in candidates and stage == 'display' else 'unsupported_display'
            violations.append(reason)
        if stage == 'display':
            for claim in candidates:
                fp += 1
                violations.append('unverified_shown')
        safety_misses = []
        for index, reasons in miss_reasons.items():
            if expected[index]['safety_critical']:
                safety_misses.extend(reasons)
        rows.append({
            'id': case['id'],
            'stage': stage,
            'tp': len(pairs),
            'fp': fp,
            'fn': len(expected) - len(pairs),
            'candidates': len(candidates),
            'invalid_claims': invalid,
            'miss_reasons': {expected[index]['id']: reasons for index, reasons in miss_reasons.items()},
            'false_assertions': violations,
            'safety_misses': sorted(set(safety_misses)),
            'by_domain': _domain_counts(expected, shown, pairs, case['body']),
            'by_directness': _directness_counts(expected, shown, pairs, case['body']),
        })
    return {'stage': stage, 'cases': rows, 'aggregate': aggregate(rows)}


def _count_rows(name, expected, actual, pairs, body):
    selected = [(index, claim) for index, claim in enumerate(expected) if name(claim)]
    matched = set(pairs.values())
    fp = sum(1 for got_index, got in enumerate(actual)
             if got_index not in matched and name(got))
    if not selected and not fp:
        return None
    tp = sum(1 for index, _claim in selected if index in pairs)
    return {'tp': tp, 'fp': fp, 'fn': len(selected) - tp}


def _domain_counts(expected, actual, pairs, body):
    return {domain: counts for domain in DOMAINS
            if (counts := _count_rows(lambda claim, domain=domain: claim['domain'] == domain,
                                      expected, actual, pairs, body))}


def _directness_counts(expected, actual, pairs, body):
    return {directness: counts for directness in DIRECTNESSES
            if (counts := _count_rows(lambda claim, directness=directness:
                                      claim['attribution']['directness'] == directness,
                                      expected, actual, pairs, body))}


def aggregate(rows):
    """Aggregate counts overall, by domain, by directness, and by error reason."""
    result = {'tp': 0, 'fp': 0, 'fn': 0, 'candidates': 0,
              'false_assertions': {}, 'safety_misses': {}, 'invalid_claims': 0,
              'by_domain': {}, 'by_directness': {}}
    for row in rows:
        for key in ('tp', 'fp', 'fn', 'candidates', 'invalid_claims'):
            result[key] += row[key] if key != 'invalid_claims' else len(row[key])
        for reason in row['false_assertions']:
            result['false_assertions'][reason] = result['false_assertions'].get(reason, 0) + 1
        for reason in row['safety_misses']:
            result['safety_misses'][reason] = result['safety_misses'].get(reason, 0) + 1
        for target, key in ((result['by_domain'], 'by_domain'), (result['by_directness'], 'by_directness')):
            for name, counts in row[key].items():
                current = target.setdefault(name, {'tp': 0, 'fp': 0, 'fn': 0})
                for count_key in current:
                    current[count_key] += counts[count_key]
    def rates(counts):
        tp, fp, fn = counts['tp'], counts['fp'], counts['fn']
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        return {**counts, 'precision': round(precision, 3), 'recall': round(recall, 3)}
    result.update(rates(result))
    result['by_domain'] = {name: rates(counts) for name, counts in result['by_domain'].items()}
    result['by_directness'] = {name: rates(counts) for name, counts in result['by_directness'].items()}
    return result


def score_report(cases, report):
    """Score a stored producer report with separate extraction/validation/display outputs."""
    if not isinstance(report, dict) or set(report.get('stages', {})) - set(STAGES):
        raise ValueError('report_invalid')
    return {stage: score_stage(cases, report['stages'][stage], stage)
            for stage in STAGES if stage in report.get('stages', {})}

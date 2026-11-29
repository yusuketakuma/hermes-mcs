"""Synthetic 15-domain post-summary benchmark contracts."""
import copy
import importlib.util
import json
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "post_summary_bench", Path(__file__).resolve().parents[3] / "scripts" / "evaluation" / "post_summary_bench.py")
bench = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bench)

CASES_PATH = Path('evaluation/post_summary_cases.json')


def cases():
    return bench.load_cases(CASES_PATH)


def perfect_outputs(rows):
    return {case['id']: copy.deepcopy(case['claims']) for case in rows}


def test_gold_covers_all_15_domains_and_display_groups_are_ordered():
    rows = cases()
    assert len(rows) == 21
    assert {claim['domain'] for case in rows for claim in case['claims']} == set(bench.DOMAINS)
    assert [label for _key, label, _domains in bench.DISPLAY_GROUPS] == [
        '依頼・指示', 'バイタル・測定', '状態変化', '薬剤', 'サービス・予定・移行', '生活・家族・連絡']
    assert bench.display_group('unclassified_provenance') is None
    assert all(bench.display_group(domain) for domain in bench.DOMAINS if domain != 'unclassified_provenance')


def test_gold_tracks_minimal_pairs_and_evidence_offsets():
    rows = {case['id']: case for case in cases()}
    for cid in ('ps-pair-family-hearsay-vital', 'ps-pair-request-and-decision',
                'ps-pair-service-completed-and-planned', 'ps-pair-negated-and-unobtained',
                'ps-pair-appointment-cancelled', 'ps-pair-other-person-measurement'):
        assert cid in rows
    other = rows['ps-pair-other-person-measurement']
    assert [claim['subject'] for claim in other['claims']] == ['family', 'patient']
    negated = rows['ps-pair-negated-and-unobtained']['claims'][0]
    assert negated['state']['negated'] is True
    assert '呼吸困難' in rows['ps-pair-negated-and-unobtained']['body']
    assert all('呼吸困難' not in json.dumps(rows['ps-pair-negated-and-unobtained']['claims'], ensure_ascii=False)
               for _ in [0])


def test_current_field_mapping_names_the_overlap_and_gaps():
    assert bench.CURRENT_FIELD_DOMAINS['meds'] == ('medication_adherence_adverse_effect',)
    assert bench.PATIENT_CONTEXT_CATEGORY_DOMAINS['nutrition'] == 'nutrition_hydration_swallowing_oral'
    assert 'adl_iadl_rehabilitation' not in bench.CURRENT_FIELD_DOMAINS.get('symptoms', ())
    assert len(bench.PATIENT_CONTEXT_CATEGORY_DOMAINS) >= 20


def test_perfect_outputs_have_full_recall_by_domain_and_directness():
    rows = cases()
    scored = bench.score_stage(rows, perfect_outputs(rows), 'extraction')
    aggregate = scored['aggregate']
    assert (aggregate['tp'], aggregate['fp'], aggregate['fn']) == (37, 0, 0)
    assert aggregate['precision'] == aggregate['recall'] == 1.0
    assert len(aggregate['by_domain']) == len(bench.DOMAINS)
    assert aggregate['by_directness']['direct']['recall'] == 1.0
    assert aggregate['by_directness']['hearsay']['recall'] == 1.0
    assert not aggregate['false_assertions'] and not aggregate['safety_misses']


def one_case(cid='ps-pair-negated-and-unobtained'):
    return next(case for case in cases() if case['id'] == cid)


def test_wrong_negation_is_a_safety_miss_not_a_true_positive():
    case = one_case()
    actual = copy.deepcopy(case['claims'])
    actual[0]['state']['negated'] = False
    scored = bench.score_stage([case], {case['id']: actual}, 'validation')
    row = scored['cases'][0]
    assert (row['tp'], row['fp'], row['fn']) == (0, 1, 1)
    assert row['miss_reasons']['c1'] == ['wrong_negation_condition']
    assert row['safety_misses'] == ['wrong_negation_condition']
    assert scored['aggregate']['safety_misses']['wrong_negation_condition'] == 1


def test_wrong_subject_and_value_unit_are_reported_separately():
    case = one_case('ps-pair-other-person-measurement')
    actual = copy.deepcopy(case['claims'])
    actual[0]['subject'] = 'patient'
    actual[1]['fields']['unit'] = 'mmhg'
    row = bench.score_stage([case], {case['id']: actual}, 'validation')['cases'][0]
    assert row['miss_reasons']['c1'] == ['wrong_subject']
    assert row['miss_reasons']['c2'] == ['wrong_value_unit']
    assert row['tp'] == 0 and row['fn'] == 2


def test_candidate_is_not_counted_as_confirmed_until_display_shows_it():
    case = one_case('ps-vitals-measurement')
    actual = copy.deepcopy(case['claims'])
    actual[0]['verification'] = 'candidate'
    extraction = bench.score_stage([case], {case['id']: actual}, 'extraction')['cases'][0]
    assert (extraction['tp'], extraction['fp'], extraction['fn'], extraction['candidates']) == (0, 0, 1, 1)
    display = bench.score_stage([case], {case['id']: actual}, 'display')['cases'][0]
    assert display['fp'] == 1 and display['false_assertions'] == ['unverified_shown']


def test_ungrounded_or_mismatched_evidence_cannot_satisfy_a_claim():
    case = one_case('ps-vitals-measurement')
    actual = copy.deepcopy(case['claims'])
    actual[0]['evidence_refs'][0]['start'] += 1
    actual[0]['evidence_refs'][0]['end'] += 1
    row = bench.score_stage([case], {case['id']: actual}, 'validation')['cases'][0]
    assert row['miss_reasons']['c1'] == ['ungrounded']
    assert row['tp'] == 0


def test_invalid_output_claim_is_reported_without_crashes_or_false_tp():
    case = one_case('ps-vitals-measurement')
    bad = copy.deepcopy(case['claims'])
    bad[0]['domain'] = 'not-a-domain'
    row = bench.score_stage([case], {case['id']: bad}, 'extraction')['cases'][0]
    assert row['invalid_claims'] == ['domain_invalid']
    assert row['tp'] == 0 and row['fn'] == 1


def test_stage_report_scores_extraction_validation_and_display_apart():
    rows = cases()[:3]
    outputs = perfect_outputs(rows)
    display_outputs = {case['id']: [claim for claim in claims if 'summary' in claim['surfaces']]
                       for case, claims in ((row, outputs[row['id']]) for row in rows)}
    report = {'stages': {'extraction': outputs, 'validation': outputs, 'display': display_outputs}}
    scored = bench.score_report(rows, report)
    assert set(scored) == {'extraction', 'validation', 'display'}
    assert all(scored[stage]['aggregate']['recall'] == 1.0 for stage in scored)


def test_evidence_must_be_grounded_and_overlapping_in_the_same_reference():
    case = one_case('ps-vitals-measurement')
    actual = copy.deepcopy(case['claims'])
    unrelated = case['body'][:5]
    gold_ref = copy.deepcopy(actual[0]['evidence_refs'][0])
    actual[0]['evidence_refs'] = [
        {'surface': 'body', 'quote': unrelated, 'start': 0, 'end': len(unrelated)},
        dict(gold_ref, quote='根拠にない合成文'),
    ]
    row = bench.score_stage([case], {case['id']: actual}, 'validation')['cases'][0]
    assert row['miss_reasons']['c1'] == ['wrong_evidence']
    assert row['tp'] == 0


def test_unsupported_added_attribute_prevents_a_true_positive():
    case = one_case('ps-medication-change')
    actual = copy.deepcopy(case['claims'])
    actual[0]['fields']['dose'] = '5mg'
    row = bench.score_stage([case], {case['id']: actual}, 'display')['cases'][0]
    assert row['miss_reasons']['c1'] == ['unsupported_attribute']
    assert row['tp'] == len(case['claims']) - 1 and row['fp'] == 1


def test_numeric_added_attribute_is_not_grounded_as_a_digit_substring():
    case = one_case('ps-vitals-measurement')
    actual = copy.deepcopy(case['claims'])
    actual[0]['fields']['threshold'] = 12
    row = bench.score_stage([case], {case['id']: actual}, 'display')['cases'][0]
    assert row['miss_reasons']['c1'] == ['unsupported_attribute']


def test_numeric_added_attribute_cannot_use_a_truncated_quote():
    case = one_case('ps-request-conditional')
    claim = next(claim for claim in case['claims'] if claim['domain'] == 'vitals_measurement_labs')
    actual = copy.deepcopy(case['claims'])
    target = next(item for item in actual if item['id'] == claim['id'])
    target['fields']['repeat_value'] = 37.0
    ref = target['evidence_refs'][0]
    cut = ref['quote'].index('37') + 2
    ref['quote'] = ref['quote'][:cut]
    ref['end'] = ref['start'] + cut
    row = bench.score_stage([case], {case['id']: actual}, 'display')['cases'][0]
    assert 'unsupported_attribute' in row['miss_reasons'][claim['id']]


def test_numeric_added_attribute_ignores_a_body_mismatched_reference():
    case = one_case('ps-vitals-measurement')
    actual = copy.deepcopy(case['claims'])
    actual[0]['fields']['unrelated_value'] = 112.0
    good = actual[0]['evidence_refs'][0]
    good['quote'] = '朝食前の血糖値は'
    good['end'] = good['start'] + len(good['quote'])
    number_start = case['body'].index('112')
    actual[0]['evidence_refs'].append({'surface': 'body', 'quote': '本文と一致しない引用',
                                       'start': number_start, 'end': number_start + 3})
    row = bench.score_stage([case], {case['id']: actual}, 'display')['cases'][0]
    assert row['miss_reasons']['c1'] == ['unsupported_attribute']


def test_numeric_added_attribute_accepts_equivalent_decimal_notation():
    case = one_case('ps-vitals-measurement')
    actual = copy.deepcopy(case['claims'])
    actual[0]['fields']['repeat_value'] = 112.0
    row = bench.score_stage([case], {case['id']: actual}, 'display')['cases'][0]
    assert row['tp'] == 1 and row['fp'] == 0


def test_provenance_only_gold_is_not_display_recall_but_showing_it_is_false():
    case = next(case for case in cases()
                if any(claim['surfaces'] == ['provenance'] for claim in case['claims']))
    provenance = copy.deepcopy(next(claim for claim in case['claims']
                                    if claim['surfaces'] == ['provenance']))
    row = bench.score_stage([case], {case['id']: [provenance]}, 'display')['cases'][0]
    assert (row['tp'], row['fp'], row['fn']) == (0, 1, 0)
    assert row['false_assertions'] == ['unsupported_display']


def test_wrong_domain_false_positive_is_counted_in_domain_breakdown():
    case = one_case('ps-vitals-measurement')
    actual = copy.deepcopy(case['claims'])
    actual[0]['domain'] = 'medication_adherence_adverse_effect'
    row = bench.score_stage([case], {case['id']: actual}, 'validation')['cases'][0]
    assert row['by_domain']['medication_adherence_adverse_effect']['fp'] == 1



@pytest.mark.parametrize('change', [
    lambda case: case['claims'][0]['evidence_refs'][0].update(quote='別の合成文'),
    lambda case: case['claims'][0].update(domain='unknown-domain'),
    lambda case: case['claims'][0]['state'].update(negated=None),
])
def test_frozen_gold_validation_rejects_unanchored_or_untyped_claims(change):
    case = copy.deepcopy(one_case('ps-vitals-measurement'))
    change(case)
    with pytest.raises(ValueError):
        bench.validate_case(case)


_PRODUCER_SPEC = importlib.util.spec_from_file_location(
    "post_summary_producer", Path(__file__).resolve().parents[3] / "scripts" / "evaluation" / "post_summary_producer.py")
producer = importlib.util.module_from_spec(_PRODUCER_SPEC)
_PRODUCER_SPEC.loader.exec_module(producer)


def test_producer_normalizes_validated_rows_with_source_offsets_and_safe_status():
    body = '本日CRP 5.2mg/dL高値。'
    extraction = {'labs': [{'name': 'CRP', 'value': 5.2, 'unit': 'mg/dL', 'flag': 'high',
                            'measured_on': '本日', 'status': 'current', 'evidence': '本日CRP 5.2mg/dL高値。'}]}
    claims = producer.claims_from_documents({}, extraction, body)
    assert len(claims) == 1
    normalized = bench.normalize_claim(claims[0])
    assert normalized['domain'] == 'vitals_measurement_labs'
    assert normalized['kind'] == 'lab'
    assert normalized['state'] == {'status': 'current', 'negated': False, 'condition': None}
    assert normalized['verification'] == 'confirmed'
    assert normalized['evidence_refs'][0]['quote'] == body
    assert body[normalized['evidence_refs'][0]['start']:normalized['evidence_refs'][0]['end']] == body


def test_producer_separates_extraction_validation_and_display_fallback():
    case = {'id': 'synthetic-case', 'body': '本日CRP 5.2mg/dL高値。', 'claims': [
        {'id': 'c1', 'domain': 'vitals_measurement_labs', 'kind': 'lab',
         'fields': {'name': 'CRP', 'value': '5.2'}, 'subject': 'patient', 'time': '本日',
         'state': {'status': 'current', 'negated': False, 'condition': None},
         'attribution': {'directness': 'direct', 'observer': None, 'instructor': None},
         'evidence_refs': [{'surface': 'body', 'quote': '本日CRP 5.2mg/dL高値。', 'start': 0, 'end': 20}],
         'priority': 80, 'surfaces': ['summary']}]}
    validated = {'labs': [{'name': 'CRP', 'value': 5.2, 'unit': 'mg/dL', 'flag': 'high',
                           'measured_on': '本日', 'status': 'current', 'evidence': '本日CRP 5.2mg/dL高値。'}]}
    report = producer.report_from_predictions([case], {'synthetic-case': {'validation': validated}})
    assert report['stages']['extraction']['synthetic-case'] == []
    assert len(report['stages']['validation']['synthetic-case']) == 1
    assert len(report['stages']['display']['synthetic-case']) == 1
    assert producer.display_claims_from_documents({}, validated, case['body'], legacy_lines=['legacy'], max_chars=3) == []


def test_producer_marks_unverified_rows_as_candidates_for_display_scoring():
    body = 'CRP 5.2mg/dL高値。'
    extraction = {'labs': [{'name': 'CRP', 'value': 5.2, 'unit': 'mg/dL', 'unverified': True,
                            'evidence': 'CRP 5.2mg/dL高値。'}]}
    claims = producer.display_claims_from_documents({}, extraction, body)
    assert len(claims) == 1
    assert bench.normalize_claim(claims[0])['verification'] == 'candidate'
    scored = bench.score_stage([{'id': 'x', 'body': body, 'claims': []}], {'x': claims}, 'display')
    assert scored['cases'][0]['fp'] == 1
    assert scored['cases'][0]['false_assertions'] == ['unverified_shown']


def test_producer_specializes_adl_and_empty_legacy_fallback_is_not_displayed():
    body = '移乗は一部介助です。'
    extraction = {'patient_context': [{'category': 'adl', 'text': '移乗は一部介助です。', 'subject': 'patient',
                                       'evidence': '移乗は一部介助です。'}]}
    claims = producer.claims_from_documents({}, extraction, body)
    assert claims[0]['kind'] == 'adl_level'
    assert claims[0]['fields'] == {'activity': '移乗', 'level': '一部介助です'}
    assert producer.display_claims_from_documents({}, extraction, body, legacy_lines=[], max_chars=3) == []

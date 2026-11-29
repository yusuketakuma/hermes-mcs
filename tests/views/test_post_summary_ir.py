"""Synthetic contracts for the grouped post-summary IR."""
import json

import ledger
import post_summary
import structured_view
from inference_version import CURRENT_VERSION, VERSION_KEY


def test_grouped_ir_preserves_axes_and_omits_empty_groups():
    body = '看護師へ血圧が160を超えるようなら連絡。体温は37.1℃。アムロジピンを中止。'
    frame = post_summary.post_summary_from_documents({}, {
        'summary': '根拠範囲のない自由文',
        'points': ['同じく自由文'],
        'requests': [{'to': '看護師', 'action': '連絡', 'condition': '血圧が160を超えるようなら'}],
        'vitals': {'bt': 37.1},
        'meds': [{'name': 'アムロジピン', 'action': 'stop', 'evidence': 'アムロジピンを中止'}],
    }, body=body, legacy_lines=['legacy'])
    assert [group.label for group in frame.groups] == ['依頼・指示', 'バイタル・測定', '薬剤']
    request = frame.groups[0].rows[0]
    assert request.fields['condition'] == '血圧が160を超えるようなら'
    assert request.evidence_refs[0].quote == '連絡'
    vital = frame.groups[1].rows[0]
    assert vital.fields['value'] == 37.1 and vital.fields['unit'] == '℃'
    med = frame.groups[2].rows[0]
    assert med.state['status'] == 'stop' and med.fields['action'] == 'stop'
    rendered = post_summary.render_post_summary(frame)
    assert rendered[0].startswith('依頼・指示: 看護師へ連絡(条件:血圧が160を超えるようなら)')
    assert '根拠範囲のない自由文' not in '\n'.join(rendered)
    assert '同じく自由文' not in '\n'.join(rendered)


def test_free_text_only_extraction_falls_back_to_legacy_summary():
    frame = post_summary.post_summary_from_documents({}, {'summary': '自由文', 'points': ['要点']},
                                                     body='合成', legacy_lines=['自由文', '要点: 要点'])
    assert not frame.fits and frame.groups == ()
    assert post_summary.render_post_summary(frame) == ['自由文', '要点: 要点']


def test_frame_json_is_stable_and_machine_readable():
    frame = post_summary.post_summary_from_documents({}, {
        'requests': [{'to': '医師', 'action': '確認'}]}, body='確認', legacy_lines=[])
    data = json.loads(post_summary.frame_json(frame))
    row = data['groups'][0]['rows'][0]
    assert set(row) >= {'id', 'domain', 'kind', 'fields', 'subject', 'time', 'state',
                        'attribution', 'evidence_refs', 'priority'}


def test_grouped_render_falls_back_when_the_shared_budget_does_not_fit():
    frame = post_summary.post_summary_from_documents({}, {
        'vitals': {'bt': 37.1}}, body='体温は37.1℃', legacy_lines=['legacy'])
    assert post_summary.render_post_summary(frame, max_chars=5) == ['legacy']
    assert post_summary.render_post_summary(frame, max_bytes=5) == ['legacy']


def test_ir_preserves_subject_planning_kind_and_source_evidence():
    body = 'CRP 0.4mg/dL。アムロジピン増量予定。ケアマネは明日訪問予定。'
    frame = post_summary.post_summary_from_documents({}, {
        'labs': [{'name': 'CRP', 'value': 0.4, 'unit': 'mg/dL', 'subject': 'family', 'evidence': 'CRP 0.4mg/dL'}],
        'meds': [{'name': 'アムロジピン', 'action': 'increase', 'status': 'planned'}],
        'requests': [{'kind': 'self_plan', 'from': 'ケアマネ', 'action': '明日訪問',
                      'evidence': 'ケアマネは明日訪問予定'}],
    }, body=body)
    text = '\n'.join(post_summary.render_post_summary(frame))
    assert 'CRP 0.4mg/dL（未確認）(対象:家族)' in text
    assert 'アムロジピン[増量][予定]' in text
    assert '予定:ケアマネ→明日訪問' in text
    request = frame.groups[0].rows[0]
    assert request.evidence_refs[0].quote == 'ケアマネは明日訪問予定'


def test_lab_subject_heading_marks_the_row_family_and_unverified():
    frame = post_summary.post_summary_from_documents({}, {
        'labs': [{'name': 'CRP', 'value': 0.4, 'unit': 'mg/dL', 'evidence': 'CRP 0.4mg/dL'}]},
        body='家族の検査。CRP 0.4mg/dL。')
    row = frame.groups[0].rows[0]
    assert row.subject == 'family' and row.state['verification'] == 'candidate'


def test_selected_empty_facts_do_not_restore_rule_vitals_or_events():
    frame = post_summary.post_summary_from_documents(
        {'vitals': {'bt': 37.1}, 'events': ['fall']}, {'vitals': {}, 'events': []},
        body='体温37.1 転倒', selected_facts=True)
    assert frame.groups == ()


def test_normalized_evidence_quote_is_the_verbatim_body_slice():
    frame = post_summary.post_summary_from_documents({}, {'vitals': {'bt': 37.1}},
                                                     body='体温は３７．１℃')
    row = frame.groups[0].rows[0]
    assert row.evidence_refs[0].quote == '３７．１'


def test_default_structured_summary_is_unchanged_when_ir_exists(tmp_path):
    store = ledger.Ledger(str(tmp_path / 'ledger.db'))
    try:
        with store.db:
            store.db.execute("INSERT INTO messages(message_id,project_id,body_state,content_hash,body_text) "
                             "VALUES(1,1,'full','synthetic-hash','体温は37.1℃')")
        content = {'vitals': {'bt': 37.1}}
        store.artifact_add('extract_llm', json.dumps(content), project_id=1, message_id=1,
                           meta={'hash': 'synthetic-hash', VERSION_KEY: CURRENT_VERSION})
        legacy = structured_view.structured_lines(store.db, 1)
        frame = post_summary.build_post_summary(store.db, 1, legacy_lines=legacy)
        assert legacy == ['バイタル: BT 37.1']
        assert post_summary.render_post_summary(frame) == ['バイタル・測定: 体温 37.1℃']
        assert structured_view.structured_lines(store.db, 1, grouped=True) == ['バイタル・測定: 体温 37.1℃']
    finally:
        store.close()


def test_grouped_rows_preserve_dose_uncertainty_prn_symptom_resolution_and_lab_time():
    body = 'アムロジピン錠5mgを必要時。発熱は消失。昨日CRP 5.2mg/dL高値。'
    frame = post_summary.post_summary_from_documents({}, {
        'meds': [{'name': 'アムロジピン錠5mg', 'dose': '5mg', 'prn': True,
                  'evidence': 'アムロジピン錠5mgを必要時'}],
        'symptoms': [{'text': '発熱', 'status': 'resolved', 'evidence': '発熱は消失'}],
        'labs': [{'name': 'CRP', 'value': 5.2, 'unit': 'mg/dL', 'flag': 'high',
                  'measured_on': '昨日', 'status': 'past', 'evidence': '昨日CRP 5.2mg/dL高値'}],
    }, body=body)
    text = '\n'.join(post_summary.render_post_summary(frame))
    assert 'アムロジピン錠5mg（用量要確認: 5mg）（頓服）' in text
    assert '発熱(消失)' in text
    assert 'CRP 5.2mg/dL(高)(測定時期:昨日)(過去の報告)' in text


def test_canonical_findings_preserve_polarity_certainty_time_and_evidence():
    frame = post_summary.post_summary_from_documents({}, {
        'canonical_facts': [{
            'fact_id': 'f1', 'kind': 'other_observation', 'statement': '胸痛',
            'polarity': 'negated', 'epistemic': 'reported', 'event_time': '昨夜',
            'evidence_quote': '胸痛はない'}]}, body='胸痛はない。')
    text = '\n'.join(post_summary.render_post_summary(frame))
    assert '所見｜（極性:negated、確度:reported、時点:昨夜）胸痛（根拠:胸痛はない）' in text


def test_grouped_structured_summary_preserves_free_text_above_detail_rows(tmp_path):
    store = ledger.Ledger(str(tmp_path / 'ledger.db'))
    try:
        with store.db:
            store.db.execute("INSERT INTO messages(message_id,project_id,body_state,content_hash,body_text) "
                             "VALUES(1,1,'full','synthetic-hash','体温は37.1℃')")
        content = {'summary': '自由文概要', 'points': ['自由文要点'], 'vitals': {'bt': 37.1}}
        store.artifact_add('extract_llm', json.dumps(content), project_id=1, message_id=1,
                           meta={'hash': 'synthetic-hash', VERSION_KEY: CURRENT_VERSION})
        assert structured_view.structured_lines(store.db, 1, grouped=True) == [
            '自由文概要', '要点: 自由文要点', 'バイタル・測定: 体温 37.1℃']
    finally:
        store.close()


def test_rule_medication_fallback_keeps_dose_and_report_time_is_not_measurement_time():
    frame = post_summary.post_summary_from_documents(
        {'medications': [{'name': '合成薬エス錠5mg', 'dose': '1錠'}]}, {},
        body='合成薬エス錠5mgを1錠服用。')
    assert '合成薬エス錠5mg 1錠' in '\n'.join(post_summary.render_post_summary(frame))

    frame = post_summary.post_summary_from_documents({}, {
        'labs': [{'name': 'CRP', 'value': 5.2, 'unit': 'mg/dL', 'measured_on': '本日',
                  'evidence': '昨日採血。本日報告。CRP 5.2mg/dL。'}]},
        body='昨日採血。本日報告。CRP 5.2mg/dL。')
    assert '測定時期' not in '\n'.join(post_summary.render_post_summary(frame))


def test_grouped_summary_does_not_repeat_the_legacy_event_category(tmp_path):
    store = ledger.Ledger(str(tmp_path / 'ledger.db'))
    try:
        with store.db:
            store.db.execute("INSERT INTO messages(message_id,project_id,body_state,content_hash,body_text) "
                             "VALUES(1,1,'full','synthetic-hash','転倒しました。')")
        content = {'events': ['fall']}
        store.artifact_add('extract_llm', json.dumps(content), project_id=1, message_id=1,
                           meta={'hash': 'synthetic-hash', VERSION_KEY: CURRENT_VERSION})
        lines = structured_view.structured_lines(store.db, 1, grouped=True)
        assert '状態変化: 転倒' in lines
        assert not any(line.startswith('区分:') for line in lines)
    finally:
        store.close()

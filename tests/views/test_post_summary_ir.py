"""Synthetic contracts for the grouped post-summary IR."""
import json

import ledger
import notify_render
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


def test_grouped_render_puts_each_item_on_its_own_line_without_slash():
    frame = post_summary.post_summary_from_documents({}, {
        'requests': [{'to': '医師', 'action': '確認'}, {'to': '看護師', 'action': '連絡'}],
        'symptoms': [{'text': '痒み'}, {'text': '発疹'}],
    }, body='確認と連絡。痒みと発疹。', legacy_lines=[])
    rendered = post_summary.render_post_summary(frame)
    text = '\n'.join(rendered)
    assert ' / '.join(('確認', '連絡')) not in text
    assert '依頼・指示:\n　・医師へ確認\n　・看護師へ連絡' in text
    assert '状態変化:\n　・痒み\n　・発疹' in text


def test_multiline_group_budget_applies_to_visual_lines():
    frame = post_summary.post_summary_from_documents({}, {
        'requests': [{'to': '医師', 'action': 'あ' * 450}, {'to': '看護師', 'action': 'い' * 450}],
    }, body='確認と連絡', legacy_lines=['legacy'])
    rendered = post_summary.render_post_summary(frame, max_chars=1000)
    assert rendered != ['legacy']
    assert '\n　・' in rendered[0]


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
        assert structured_view.structured_lines(store.db, 1) == ['バイタル: BT 37.1']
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


def test_grouped_summary_keeps_free_text_in_the_fixed_request_medication_slot(tmp_path):
    store = ledger.Ledger(str(tmp_path / 'ledger.db'))
    try:
        with store.db:
            store.db.execute("INSERT INTO messages(message_id,project_id,body_state,content_hash,body_text) "
                             "VALUES(1,1,'full','synthetic-hash','看護師へ連絡。アムロジピンを中止。体温は37.1℃。')")
        content = {
            'summary': '自由文概要', 'points': ['自由文要点'],
            'requests': [{'to': '看護師', 'action': '連絡', 'evidence': '看護師へ連絡'}],
            'meds': [{'name': 'アムロジピン', 'action': 'stop', 'evidence': 'アムロジピンを中止'}],
            'vitals': {'bt': 37.1},
        }
        store.artifact_add('extract_llm', json.dumps(content), project_id=1, message_id=1,
                           meta={'hash': 'synthetic-hash', VERSION_KEY: CURRENT_VERSION})
        lines = structured_view.structured_lines(store.db, 1, plain=True, request_first=True, grouped=True)
        assert lines.index('依頼・指示: 看護師へ連絡') < lines.index('自由文概要')
        assert lines.index('薬剤: アムロジピン[中止]') < lines.index('自由文概要')
        assert lines.index('自由文概要') + 1 == lines.index('要点: 自由文要点')
    finally:
        store.close()


def test_notification_summary_block_passes_grouped_ir_through(tmp_path):
    store = ledger.Ledger(str(tmp_path / 'ledger.db'))
    try:
        with store.db:
            store.db.execute("INSERT INTO messages(message_id,project_id,body_state,content_hash,body_text) "
                             "VALUES(1,1,'full','synthetic-hash','体温は37.1℃')")
        store.artifact_add('extract_llm', json.dumps({'vitals': {'bt': 37.1}}), project_id=1, message_id=1,
                           meta={'hash': 'synthetic-hash', VERSION_KEY: CURRENT_VERSION})
        block = notify_render.structured_block(store.db, 1, plain=True, request_first=True, grouped=True)
        assert block['text'] == '📋 要約\n・バイタル・測定: 体温 37.1℃'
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


def test_event_records_preserve_workflow_time_actor_subject_and_polarity():
    body = '6月1日から訪問看護を開始。7月1日の退院前カンファレンスは中止。'
    frame = post_summary.post_summary_from_documents({}, {
        'event_records': [
            {'kind': 'visit', 'subject': 'patient', 'status': 'current', 'negated': False,
             'evidence': '6月1日から訪問看護を開始。', 'span': {'start': 0, 'end': 16},
             'date_text': '6月1日', 'actor': '訪問看護',
             'care_detail': {'event_type': 'intervention_start', 'workflow_status': 'done',
                              'date_text': '6月1日', 'service_actor': '訪問看護'}},
            {'kind': 'other', 'subject': 'patient', 'status': 'planned', 'negated': True,
             'evidence': '7月1日の退院前カンファレンスは中止。', 'span': {'start': 16, 'end': 38},
             'care_detail': {'event_type': 'pre_discharge_conference', 'workflow_status': 'cancelled',
                              'date_text': '7月1日', 'service_actor': '病院'}},
        ]}, body=body)
    rows = [row for group in frame.groups for row in group.rows if row.kind == 'event_record']
    assert rows[0].subject == 'patient'
    assert rows[0].state == {'status': 'current', 'negated': False, 'condition': None,
                             'verification': 'confirmed'}
    assert rows[0].evidence_refs[0].start == 0
    text = '\n'.join(post_summary.render_post_summary(frame))
    assert '訪問(介入開始)[実施済み](6月1日)(訪問看護)' in text
    assert 'その他(退院前カンファレンス)[取消](7月1日)' in text


def test_patient_context_rows_use_verified_evidence_details_subject_time_and_negation():
    body = 'ペニシリンアレルギーはない。昼食は半分程度。食形態は刻み食。'
    frame = post_summary.post_summary_from_documents({}, {
        'patient_context': [
            {'category': 'allergies', 'text': 'ペニシリンアレルギー', 'subject': 'patient',
             'evidence': 'ペニシリンアレルギーはない。'},
            {'category': 'nutrition', 'text': '昼食は半分程度。食形態は刻み食。', 'subject': 'patient',
             'evidence': '昼食は半分程度。食形態は刻み食。',
             'details': [{'key': 'food_texture', 'value': '刻み食', 'evidence': '食形態は刻み食。'}]},
        ]}, body=body)
    rows = [row for group in frame.groups for row in group.rows if row.kind == 'patient_context']
    by_category = {row.fields['category']: row for row in rows}
    assert by_category['allergies'].domain == 'diagnosis_history_allergy'
    assert by_category['allergies'].state['negated'] is True
    assert by_category['allergies'].state['verification'] == 'confirmed'
    assert by_category['nutrition'].domain == 'nutrition_hydration_swallowing_oral'
    assert by_category['nutrition'].evidence_refs[0].quote == '昼食は半分程度。食形態は刻み食。'
    text = '\n'.join(post_summary.render_post_summary(frame))
    assert 'ペニシリンアレルギーはない。' in text
    # food texture is not an owner-approved card detail: the quoted statement carries it
    assert '昼食は半分程度。食形態は刻み食。' in text and '（食形態:刻み食）' not in text


def test_reported_lab_date_without_sampling_date_is_not_measurement_time():
    frame = post_summary.post_summary_from_documents({}, {
        'labs': [{'name': 'CRP', 'value': 5.2, 'unit': 'mg/dL', 'measured_on': '11月29日',
                  'evidence': '11月29日に報告された採血結果。CRP 5.2mg/dL。'}]},
        body='11月29日に報告された採血結果。CRP 5.2mg/dL。')
    assert '測定時期' not in '\n'.join(post_summary.render_post_summary(frame))



def test_medication_fields_preserve_form_timing_days_and_period():
    body = '合成薬A 5mg錠剤を朝食後に7日分、7日間服用。'
    frame = post_summary.post_summary_from_documents({}, {
        'meds': [{'name': '合成薬A', 'dose': '5mg', 'action': 'start', 'status': 'planned',
                  'subject': 'patient', 'form': '錠剤', 'timing': '朝食後', 'days': '7日分',
                  'period': '7日間', 'evidence': '合成薬A 5mg錠剤を朝食後に7日分、7日間服用。'}]}, body=body)
    text = '\n'.join(post_summary.render_post_summary(frame))
    assert '錠剤' in text and '朝食後' in text and '7日分' in text and '7日間' in text


def test_sender_attribution_and_duplicate_detail_evidence_are_normalized():
    body = '家族からの連絡。昨夜は4時間程度眠れたそうです。食形態は刻み食。'
    frame = post_summary.post_summary_from_documents({}, {
        'patient_context': [
            {'category': 'living', 'text': '昨夜は4時間程度眠れたそうです。', 'subject': 'patient',
             'evidence': '昨夜は4時間程度眠れたそうです。'},
            {'category': 'nutrition', 'text': '食形態は刻み食。', 'subject': 'patient',
             'evidence': '食形態は刻み食。',
             'details': [{'key': 'food_texture', 'value': '刻み食', 'evidence': '食形態は刻み食。'}]},
        ]}, body=body, sender='訪問看護師')
    rows = [row for group in frame.groups for row in group.rows if row.kind == 'patient_context']
    living = next(row for row in rows if row.fields['category'] == 'living')
    nutrition = next(row for row in rows if row.fields['category'] == 'nutrition')
    assert living.attribution == {'directness': 'hearsay', 'observer': '訪問看護師', 'instructor': None}
    assert nutrition.attribution['directness'] == 'direct'
    assert len(nutrition.evidence_refs) == 1


def test_cancelled_event_followup_and_family_medication_management_are_not_misstated():
    body = '本人は明日の入院を中止しました。家族が本人の服薬を管理しています。残薬は来週看護師が再確認。'
    frame = post_summary.post_summary_from_documents({}, {
        'event_records': [{'kind': 'admission', 'subject': 'patient', 'status': 'planned', 'negated': True,
                           'evidence': '本人は明日の入院を中止しました。'}],
        'patient_context': [
            {'category': 'medication_management', 'text': '家族が本人の服薬を管理しています。', 'subject': 'patient',
             'evidence': '家族が本人の服薬を管理しています。'},
            {'category': 'followup', 'text': '残薬は来週看護師が再確認。', 'subject': 'patient',
             'evidence': '残薬は来週看護師が再確認。',
             'details': [{'key': 'assignee', 'value': '看護師', 'evidence': '残薬は来週看護師が再確認。'},
                         {'key': 'due_text', 'value': '来週', 'evidence': '残薬は来週看護師が再確認。'}]},
        ]}, body=body)
    rows = [row for group in frame.groups for row in group.rows]
    med = next(row for row in rows if row.fields.get('category') == 'medication_management')
    assert med.subject == 'patient'
    assert med.state['verification'] == 'confirmed'
    text = '\n'.join(post_summary.render_post_summary(frame))
    assert '入院(取消)' in text
    assert '残薬は来週看護師が再確認。（' not in text


def test_event_record_keeps_validated_span_and_media_ref_is_not_dropped():
    body = '本人:入院。\n家族:入院。\n写真を添付します。'
    frame = post_summary.post_summary_from_documents(
        {'events': ['media_ref']},
        {'event_records': [{'kind': 'admission', 'subject': 'patient', 'status': 'current', 'negated': False,
                            'evidence': '入院。', 'span': {'start': 3, 'end': 6}}]},
        body=body, selected_facts=True)
    rows = [row for group in frame.groups for row in group.rows]
    record = next(row for row in rows if row.kind == 'event_record')
    assert (record.evidence_refs[0].start, record.evidence_refs[0].end) == (3, 6)
    assert any(row.fields.get('event') == 'media_ref' for row in rows)


def test_grouped_ir_preserves_rule_request_kind_and_patient_scope():
    frame = post_summary.post_summary_from_documents(
        {'requests': [{'kind': 'confirm', 'ctx': '残薬を確認'}],
         'symptoms': ['家族の発熱', '本人の咳'],
         'med_periods': [{'start': '昨日', 'end': '今日', 'raw': '家族の薬は昨日から今日まで'}]},
        {'vitals': {'bt': 37.1}},
        body='残薬を確認。家族の発熱。本人の咳。家族の薬は昨日から今日まで。体温は37.1℃。')
    text = '\n'.join(post_summary.render_post_summary(frame))
    assert '依頼・指示: 確認:残薬を確認' in text
    assert '本人の咳' in text
    assert '家族の発熱' not in text
    assert '服薬期間' not in text


def test_summary_block_caller_enables_grouped_ir(tmp_path):
    store = ledger.Ledger(str(tmp_path / 'ledger.db'))
    try:
        with store.db:
            store.db.execute("INSERT INTO messages(message_id,project_id,body_state,content_hash,body_text) "
                             "VALUES(1,1,'full','synthetic-hash','体温は37.1℃')")
        store.artifact_add('extract_llm', json.dumps({'vitals': {'bt': 37.1}}), project_id=1, message_id=1,
                           meta={'hash': 'synthetic-hash', VERSION_KEY: CURRENT_VERSION})
        block = notify_render._summary_block(store.db, 1, cfg={})
        assert 'バイタル・測定: 体温 37.1℃' in block['text']
    finally:
        store.close()


def test_grouped_summary_falls_back_when_only_unconfirmed_request_candidates(tmp_path):
    store = ledger.Ledger(str(tmp_path / 'ledger.db'))
    try:
        with store.db:
            store.db.execute("INSERT INTO messages(message_id,project_id,body_state,content_hash,body_text) "
                             "VALUES(1,1,'full','synthetic-hash','看護師へ連絡かもしれない。体温は37.1℃')")
        content = {'requests': [{'to': '看護師', 'action': '連絡', 'unverified': True}],
                   'vitals': {'bt': 37.1}}
        store.artifact_add('extract_llm', json.dumps(content), project_id=1, message_id=1,
                           meta={'hash': 'synthetic-hash', VERSION_KEY: CURRENT_VERSION})
        legacy = structured_view.structured_lines(store.db, 1, plain=True, request_first=True)
        grouped = structured_view.structured_lines(store.db, 1, plain=True, request_first=True, grouped=True)
        assert grouped == legacy
    finally:
        store.close()


def _grouped_lines(tmp_path, body, llm, *, v1=None, project_type=None):
    store = ledger.Ledger(str(tmp_path / 'ledger.db'))
    try:
        with store.db:
            store.db.execute("INSERT INTO messages(message_id,project_id,body_state,content_hash,body_text) "
                             "VALUES(1,1,'full','synthetic-hash',?)", (body,))
            if project_type is not None:
                store.db.execute("INSERT INTO patients(project_id,patient_name,project_type,created_at) "
                                 "VALUES(1,'合成患者',?,0)", (project_type,))
        if v1 is not None:
            store.artifact_add('extract_v1', json.dumps(v1), project_id=1, message_id=1,
                               meta={'hash': 'synthetic-hash', VERSION_KEY: CURRENT_VERSION})
        if llm is not None:
            store.artifact_add('extract_llm', json.dumps(llm), project_id=1, message_id=1,
                               meta={'hash': 'synthetic-hash', VERSION_KEY: CURRENT_VERSION})
        return structured_view.structured_lines(store.db, 1, plain=True, request_first=True, grouped=True)
    finally:
        store.close()


def test_grouped_card_never_confirms_a_lab_value_cut_from_a_longer_source_number(tmp_path):
    lines = _grouped_lines(tmp_path, '採血 クレアチニン 12.7。体温は37.1℃。', {
        'labs': [{'name': 'クレアチニン', 'value': '1', 'evidence': 'クレアチニン 1'}],
        'vitals': {'bt': 37.1}})
    text = '\n'.join(lines)
    assert 'バイタル・測定:' in text
    assert 'クレアチニン 1（未確認）' in text


def test_grouped_card_in_a_group_room_does_not_claim_an_unattributed_reading(tmp_path):
    lines = _grouped_lines(tmp_path, '本日の訪問。SpO2 88%。昼食は半分程度。', {
        'vitals': {'spo2': 88},
        'patient_context': [{'category': 'nutrition', 'text': '昼食は半分程度。', 'evidence': '昼食は半分程度。'}]},
        project_type='group')
    text = '\n'.join(lines)
    assert 'SpO2 88' not in text
    assert '昼食は半分程度。' in text and '昼食は半分程度。（' not in text.replace('（未確認）', '')
    assert '(対象:未確認)' in text


def test_grouped_card_drops_a_planned_start_whose_status_is_not_planned(tmp_path):
    lines = _grouped_lines(tmp_path, '体温は37.1℃。\n予定：アムロジピン開始。', {
        'meds': [{'name': 'アムロジピン', 'action': 'start', 'status': 'current',
                  'evidence': 'アムロジピン開始'}],
        'vitals': {'bt': 37.1}})
    text = '\n'.join(lines)
    assert 'バイタル・測定:' in text
    assert 'アムロジピン[開始]' not in text.replace('[開始][予定]', '')


def test_grouped_card_rule_actions_keep_the_label_and_patient_scope_filters(tmp_path):
    lines = _grouped_lines(tmp_path, '体温は37.1℃。合成薬を中止。\n夫：合成薬Bを中止。', {'vitals': {'bt': 37.1}},
                           v1={'rx_actions': [{'action': 'stop', 'ctx': '合成薬Bを中止'},
                                              {'action': 'unlabeled', 'ctx': '合成薬を中止'}]})
    text = '\n'.join(lines)
    assert 'バイタル・測定:' in text
    assert '合成薬Bを中止' not in text
    assert '合成薬を中止（未確認）' not in text


def test_grouped_card_treats_a_non_false_unverified_flag_as_unconfirmed(tmp_path):
    lines = _grouped_lines(tmp_path, '頭痛がある。体温は37.1℃。', {
        'symptoms': [{'text': '頭痛', 'unverified': None, 'evidence': '頭痛がある'}],
        'vitals': {'bt': 37.1}})
    text = '\n'.join(lines)
    assert 'バイタル・測定:' in text
    assert '頭痛' not in text.replace('頭痛（未確認）', '')


def test_grouped_card_shows_a_repeated_canonical_fact_once(tmp_path):
    fact = {'fact_id': 'f1', 'kind': 'other_observation', 'statement': '合成所見',
            'evidence_quote': '合成所見あり'}
    lines = _grouped_lines(tmp_path, '合成所見あり。', {'canonical_facts': [fact, dict(fact)]})
    assert '\n'.join(lines).count('合成所見（根拠') == 1


def test_grouped_card_keeps_contacts_demographics_and_noncurrent_storage_private(tmp_path):
    body = '長女の連絡先は合成番号。年齢は合成歳。以前は冷蔵庫で保管していた。体温は37.1℃。'
    lines = _grouped_lines(tmp_path, body, {
        'vitals': {'bt': 37.1},
        'patient_context': [
            {'category': 'contacts', 'text': '長女の連絡先は合成番号。', 'subject': 'patient',
             'evidence': '長女の連絡先は合成番号。'},
            {'category': 'demographics', 'text': '年齢は合成歳。', 'subject': 'patient',
             'evidence': '年齢は合成歳。'},
            {'category': 'medication_management', 'text': '以前は冷蔵庫で保管していた。', 'subject': 'patient',
             'evidence': '以前は冷蔵庫で保管していた。',
             'details': [{'key': 'storage_place', 'value': '冷蔵庫', 'evidence': '以前は冷蔵庫で保管していた。'}]},
        ]})
    text = '\n'.join(lines)
    assert 'バイタル・測定:' in text
    assert '連絡先' not in text and '合成歳' not in text
    assert '冷蔵庫' not in text


def test_grouped_card_in_a_group_room_marks_an_event_without_a_named_subject(tmp_path):
    body = '昨日転倒されました。'
    llm = {'event_records': [{'kind': 'fall', 'date_text': '昨日', 'evidence': body}],
           'events': ['fall']}
    (tmp_path / 'group').mkdir()
    (tmp_path / 'patient').mkdir()
    group = _grouped_lines(tmp_path / 'group', body, llm, project_type='group')
    fall = [line for line in group if '転倒' in line]
    assert fall and all('(対象:未確認)' in line for line in fall)
    patient = _grouped_lines(tmp_path / 'patient', body, llm, project_type='patient')
    assert any('転倒' in line for line in patient)
    assert not any('(対象:' in line for line in patient)


def _room_lines(tmp_path, body, llm):
    lines = {}
    for room in ('group', 'patient'):
        (tmp_path / room).mkdir()
        lines[room] = _grouped_lines(tmp_path / room, body, llm, project_type=room)
    return lines


def test_legacy_card_in_a_group_room_marks_a_storage_detail_and_an_event_without_a_named_subject(tmp_path):
    # an allowed medication detail keeps the post on the legacy one-line card
    body = '薬は薬箱で保管している。昨日転倒された。'
    lines = _room_lines(tmp_path, body, {'events': ['fall'], 'patient_context': [{
        'category': 'medication_management', 'text': '薬は薬箱で保管している。', 'subject': 'patient',
        'evidence': '薬は薬箱で保管している。',
        'details': [{'key': 'storage_place', 'value': '薬箱', 'evidence': '薬は薬箱で保管している。'}]}]})
    assert lines['group'] == ['服薬管理（保管場所）: 「薬箱」(対象:未確認)', '区分: 転倒(対象:未確認)']
    assert lines['patient'] == ['服薬管理（保管場所）: 「薬箱」', '区分: 転倒']


def test_legacy_card_in_a_group_room_marks_an_event_beside_an_unconfirmed_request(tmp_path):
    # an unconfirmed request candidate keeps the post on the legacy one-line card
    lines = _room_lines(tmp_path, '看護師へ連絡かもしれない。昨日転倒された。', {
        'events': ['fall'], 'requests': [{'to': '看護師', 'action': '連絡', 'unverified': True}]})
    assert lines['group'] == ['依頼候補（未確認）: 看護師へ連絡', '区分: 転倒(対象:未確認)']
    assert lines['patient'] == ['依頼候補（未確認）: 看護師へ連絡', '区分: 転倒']


def test_grouped_card_in_a_group_room_marks_a_lab_the_extractor_stored_as_the_patients(tmp_path):
    # the field validator stores subject=patient whatever the room
    lines = _room_lines(tmp_path, '採血でCr 1.2。', {
        'labs': [{'name': 'Cr', 'value': 1.2, 'subject': 'patient', 'evidence': 'Cr 1.2'}]})
    assert lines['group'] == ['バイタル・測定: Cr 1.2（未確認）(対象:未確認)']
    assert lines['patient'] == ['バイタル・測定: Cr 1.2（未確認）']


def test_grouped_card_never_attaches_a_detail_the_validated_context_reader_rejects(tmp_path):
    # the detail quote lies outside its statement's quote, so no legacy detail line is built
    body = '服薬管理: 一包化済み。薬は薬箱で保管している。'
    lines = _grouped_lines(tmp_path, body, {'patient_context': [{
        'category': 'medication_management', 'text': '一包化済み。', 'subject': 'patient',
        'evidence': '服薬管理: 一包化済み。',
        'details': [{'key': 'storage_place', 'value': '薬箱', 'evidence': '薬は薬箱で保管している。'}]}]})
    assert lines == ['薬剤: 服薬管理: 一包化済み。']


def test_grouped_render_shows_rows_that_read_the_same_once():
    body = '合成家族より。架空の訪問がありました。架空の訪問の後に受診。家族と受診しました。'
    frame = post_summary.post_summary_from_documents({}, {'event_records': [
        {'kind': 'visit', 'subject': 'family', 'unverified': True, 'evidence': '架空の訪問がありました'},
        {'kind': 'visit', 'subject': 'family', 'evidence': '架空の訪問の後に受診'},
        {'kind': 'visit', 'subject': 'family', 'unverified': True, 'evidence': '架空の訪問の後に受診'},
        {'kind': 'exam', 'subject': 'family', 'unverified': True, 'evidence': '架空の訪問の後に受診'},
        {'kind': 'exam', 'subject': 'family', 'unverified': True, 'evidence': '家族と受診しました'},
        {'kind': 'exam', 'subject': 'unknown', 'unverified': True, 'evidence': '家族と受診しました'},
    ]}, body=body, legacy_lines=['legacy'])
    assert len(frame.groups[0].rows) == 6  # the IR keeps every record and its evidence
    assert post_summary.render_post_summary(frame) == [
        'サービス・予定・移行:\n'
        '　・訪問(対象:家族)\n'
        '　・受診/検査（未確認）(対象:家族)\n'
        '　・受診/検査（未確認）(対象:未確認)']


def test_observation_without_a_measured_value_reads_as_a_described_state():
    body = '合成家族より。今日は穏やかに眠っていた。体重は41kgでした。'
    frame = post_summary.post_summary_from_documents({}, {'patient_context': [
        {'category': 'observations', 'text': '今日は穏やかに眠っていた', 'evidence': '今日は穏やかに眠っていた',
         'subject': 'patient'},
        {'category': 'observations', 'text': '体重は41kgでした', 'evidence': '体重は41kgでした',
         'subject': 'patient'},
    ]}, body=body, legacy_lines=['legacy'])
    rendered = post_summary.render_post_summary(frame)
    assert rendered == ['バイタル・測定: 体重は41kgでした', '状態変化: 今日は穏やかに眠っていた']


def test_observation_with_a_value_detail_stays_a_measurement():
    body = '合成看護師より。体重はいつも通りでした。'
    frame = post_summary.post_summary_from_documents({}, {'patient_context': [
        {'category': 'observations', 'text': '体重はいつも通り', 'evidence': '体重はいつも通りでした',
         'subject': 'patient', 'details': [
             {'key': 'observation_name', 'value': '体重', 'evidence': '体重はいつも通りでした'},
             {'key': 'value', 'value': 'いつも通り', 'evidence': '体重はいつも通りでした'}]},
    ]}, body=body, legacy_lines=['legacy'])
    assert [group.label for group in frame.groups] == ['バイタル・測定']


def test_one_quote_filed_under_two_context_categories_is_one_row():
    body = '合成看護師より。穏やかに過ごせた。'
    frame = post_summary.post_summary_from_documents({}, {'patient_context': [
        {'category': 'preferences', 'text': '穏やかに過ごせた', 'evidence': '穏やかに過ごせた', 'subject': 'patient'},
        {'category': 'course', 'text': '穏やかに過ごせた', 'evidence': '穏やかに過ごせた', 'subject': 'patient'},
    ]}, body=body, legacy_lines=['legacy'])
    assert post_summary.render_post_summary(frame) == ['生活・家族・連絡: 穏やかに過ごせた']


def test_repeated_point_is_listed_once(tmp_path):
    store = ledger.Ledger(str(tmp_path / 'ledger.db'))
    try:
        with store.db:
            store.db.execute("INSERT INTO messages(message_id,project_id,body_state,content_hash,body_text) "
                             "VALUES(1,1,'full','synthetic-hash','体温は37.1℃')")
        content = {'points': ['合成要点', '別の要点', '合成要点'], 'vitals': {'bt': 37.1}}
        store.artifact_add('extract_llm', json.dumps(content), project_id=1, message_id=1,
                           meta={'hash': 'synthetic-hash', VERSION_KEY: CURRENT_VERSION})
        assert '要点: 合成要点 / 別の要点' in structured_view.structured_lines(store.db, 1, grouped=True)
    finally:
        store.close()

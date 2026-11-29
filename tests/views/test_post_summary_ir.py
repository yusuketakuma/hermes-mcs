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

"""v4 (extract_llm) vitals guard and thin-check regressions (synthetic)."""
import extract_llm_runner
import clinical_values
import extract_quality
import extract_validation
import json

import pytest

import extract_llm
import inference_dependency_loss
from extract_testkit import _hash, _ledger, _message
from inference_version import CURRENT_VERSION, VERSION_KEY


# v4 vitals guard accepts a full-width decimal point (synthetic).
@pytest.mark.parametrize('body', ['体温３６．５℃', '体温36.5℃'])
def test_full_width_decimal_vital_kept(body):
    out = extract_validation.validate({'vitals': {'bt': 36.5}, 'summary': 's'}, body)
    assert out.get('vitals') == {'bt': 36.5}


# v4 vitals guard: a label after the number names the NEXT reading (synthetic).
@pytest.mark.parametrize('body, vit', [
    ('P72 SpO2測定不可', {'hr': 72}),
    ('P88 BS測定せず', {'hr': 88}),
    ('P72 SpO2 97%', {'hr': 72, 'spo2': 97}),
    ('KT36.5 SpO2 97', {'bt': 36.5}),
    ('KT36.5 BP120/80', {'bt': 36.5}),
    ('体温36.5℃', {'bt': 36.5}),
    ('36.5℃', {'bt': 36.5}),
    ('120/80mmHg', {'sbp': 120, 'dbp': 80}),
])
def test_following_label_does_not_relabel(body, vit):
    assert clinical_values.grounded_vitals(body, dict(vit)) == vit


def test_unit_after_number_still_remaps():
    assert clinical_values.grounded_vitals('36.5℃', {'hr': 36.5}) == {'bt': 36.5}


# v4: bare 'P' pulse label and SQL thin check counting reply (synthetic).
@pytest.mark.parametrize('body, vit', [
    ('BT36.5 P72', {'bt': 36.5, 'hr': 72}),
    ('BP120/70 P88', {'sbp': 120, 'dbp': 70, 'hr': 88}),
    ('血糖180 P90', {'bs': 180, 'hr': 90}),
    ('BT 36.5 P 72 SpO2 97', {'bt': 36.5, 'hr': 72, 'spo2': 97}),
])
def test_bare_p_is_pulse(body, vit):
    assert clinical_values.grounded_vitals(body, dict(vit)) == vit


def test_pulse_not_relabelled_as_temperature():
    assert clinical_values.grounded_vitals('BT36.5 P72', {'hr': 72}) == {'hr': 72}


def test_arrhythmia_count_is_not_pulse_rate():
    assert clinical_values.grounded_vitals('不整脈は20回程度', {'hr': 20}) == {}
    assert clinical_values.grounded_vitals('本日不整脈は20回程度みられた', {'hr': 20}) == {}
    assert clinical_values.grounded_vitals('脈拍72。不整脈が72回みられた。', {'hr': 72}) == {'hr': 72}
    assert clinical_values.grounded_vitals('血糖65。現在、不整脈が20回', {'bs': 65}) == {'bs': 65}
    assert clinical_values.grounded_vitals('血圧は不整脈あり。現在120/80', {'sbp': 120, 'dbp': 80}) == {'sbp': 120, 'dbp': 80}
    assert clinical_values.grounded_vitals('不整脈が60～70回', {'hr': 60}) == {}
    assert clinical_values.grounded_vitals('脈拍72。現在、不整脈が20秒持続', {'hr': 72}) == {'hr': 72}
    assert clinical_values.grounded_vitals('不整脈:\n60回', {'hr': 60}) == {}
    assert clinical_values.grounded_vitals('不整脈あり、120/80mmHg', {'sbp': 120, 'dbp': 80}) == {'sbp': 120, 'dbp': 80}


# A negated finding names no count, and a vital label that names the number across the
# finding (脈拍 不整脈あり 88) is the reading's label (synthetic).
@pytest.mark.parametrize('body, vit', [
    ('脈拍：不整脈なし、72回/分', {'hr': 72}),
    ('P 不整脈(-) 72', {'hr': 72}),
    ('HR:不整脈なし 64', {'hr': 64}),
    ('脈拍は不整脈なく72', {'hr': 72}),
    ('脈拍 不整脈あり 88', {'hr': 88}),
    ('脈拍 不整脈は認めず 70', {'hr': 70}),
    ('血圧130/80。現在不整脈なし、120/70', {'sbp': 120, 'dbp': 70}),
])
def test_a_reading_beside_a_negated_or_crossed_arrhythmia_is_kept(body, vit):
    assert clinical_values.grounded_vitals(body, dict(vit)) == vit


@pytest.mark.parametrize('body, vit', [
    ('不整脈は20回程度', {'hr': 20}),
    ('不整脈が60～70回', {'hr': 60}),
    ('不整脈:\n60回', {'hr': 60}),
    # A label already followed by its own value does not name the later count.
    ('脈拍72、不整脈20回', {'hr': 20}),
    # A count or a duration after the number stays the finding's, even after a label.
    ('脈拍：不整脈が20回', {'hr': 20}),
    ('脈拍 不整脈あり 20秒持続', {'hr': 20}),
])
def test_an_arrhythmia_count_stays_no_reading(body, vit):
    assert clinical_values.grounded_vitals(body, dict(vit)) == {}


# A denied absence still asserts the finding, and a count, a run or a per-minute rate after a
# finding name is the finding's, also after a finding written as absent (synthetic).
@pytest.mark.parametrize('body, value', [
    ('脈拍 不整脈ないとは言えず 20回', 20),
    ('不整脈なし、PVC 20回', 20),
    ('HR 不整脈あり PVC 12/分', 12),
    ('脈拍 不整脈 3連発', 3),
    ('脈拍 不整脈多発 50発/分', 50),
    ('脈拍 不整脈なし 期外収縮 8回', 8),
])
def test_a_finding_count_never_becomes_a_validated_pulse(body, value):
    out = extract_validation.validate({'vitals': {'hr': value}, 'summary': 's'}, body)
    assert 'hr' not in (out.get('vitals') or {})


@pytest.mark.parametrize('body, vit', [
    ('脈拍：不整脈なし、72回/分', {'hr': 72}),
    ('脈拍 不整脈は認めず 70', {'hr': 70}),
])
def test_a_validated_pulse_beside_an_absent_finding_is_kept(body, vit):
    assert extract_validation.validate({'vitals': dict(vit), 'summary': 's'}, body).get('vitals') == vit


def test_reply_counts_as_fact_in_sql_thin_check(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    try:
        body = '咳が続いています。承知しました。' + '背景を共有します。' * 35
        root_body = '咳の状況をご連絡ください。'
        db.save_messages([_message(mid=1, body=root_body),
                          _message(mid=2, parent_id=1, body=body)])
        content = extract_validation.validate(
            {'symptoms': [{'text': '咳', 'status': 'ongoing', 'negated': False,
                           'evidence': '咳が続いています'}],
             'reply': {'kind': 'ack', 'evidence': '承知しました'}}, body, ctx=True)
        assert content['symptoms'][0]['evidence'] == '咳が続いています'
        assert content['symptoms'][0]['unverified'] is True
        assert content['reply'] == {'kind': 'ack', 'evidence': '承知しました'}
        assert len(extract_quality.facts(content)) == 2
        assert not extract_quality.is_thin(content, body)
        db.artifact_add('extract_llm', json.dumps({'summary': root_body}), project_id=1, message_id=1,
                        meta={VERSION_KEY: CURRENT_VERSION, 'hash': _hash(db, 1),
                              'extract_version': extract_llm.EXTRACT_VERSION,
                              'source_binding': inference_dependency_loss.source_binding(db.db, 1, 1)})
        aid = db.artifact_add('extract_llm', json.dumps(content), project_id=1, message_id=2,
                        meta={VERSION_KEY: CURRENT_VERSION, 'hash': _hash(db, 2), 'ctx': True,
                              'extract_version': extract_llm.EXTRACT_VERSION,
                              'source_binding': inference_dependency_loss.source_binding(db.db, 1, 2)})
        sql = 'SELECT (' + extract_llm._thin_pending_sql(db.db) + ') FROM messages m WHERE m.message_id=2'
        assert db.db.execute(sql).fetchone()[0] is None
        without_reply = {key: value for key, value in content.items() if key != 'reply'}
        assert extract_quality.is_thin(without_reply, body)
        with db.db:
            db.db.execute('UPDATE artifacts SET content=? WHERE artifact_id=?', (json.dumps(without_reply), aid))
        assert db.db.execute(sql).fetchone()[0] == aid
        with db.db:
            db.db.execute('UPDATE artifacts SET content=? WHERE artifact_id=?', (json.dumps(content), aid))
        calls = []
        monkeypatch.setattr(extract_llm, 'llm_extract',
                            lambda *a, **kw: calls.append(1))
        monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
        monkeypatch.setattr(extract_llm, '_llm_up', lambda **kw: True)
        monkeypatch.setattr(extract_llm_runner, '_llm_up', extract_llm._llm_up)
        extract_llm.run_pending(db, limit=10, budget_s=30)
        assert calls == []
        assert json.loads(db.db.execute('SELECT content FROM artifacts WHERE artifact_id=?', (aid,)).fetchone()[0]) == content
    finally:
        db.close()

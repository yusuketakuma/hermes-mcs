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
    ('体温36.5℃', {'bt': 36.5}),
])
def test_following_label_does_not_relabel(body, vit):
    assert clinical_values.grounded_vitals(body, dict(vit)) == vit


# KT names a temperature, and a value with no label before it is kept on a unit of its own vital right
# after it (36.5℃, 120/80mmHg) (synthetic).
@pytest.mark.parametrize('body, vit', [
    ('KT36.5 SpO2 97', {'bt': 36.5}),
    ('KT36.5 BP120/80', {'bt': 36.5}),
    ('36.5℃', {'bt': 36.5}),
    ('120/80mmHg', {'sbp': 120, 'dbp': 80}),
])
def test_a_temperature_label_or_an_own_unit_keeps_the_value(body, vit):
    assert clinical_values.grounded_vitals(body, dict(vit)) == vit


# Without a label or a unit of its own vital, a value is dropped: a unit of another vital and a following
# label never decide its vital (synthetic).
@pytest.mark.parametrize('body, vit', [
    ('36.5 SpO2 97', {'bt': 36.5}),
    ('36.5℃', {'hr': 36.5}),
    ('120/80', {'sbp': 120, 'dbp': 80}),
])
def test_an_unlabelled_value_without_its_own_unit_is_dropped(body, vit):
    assert clinical_values.grounded_vitals(body, dict(vit)) == {}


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


# A finding written as absent names no count, so a pulse rate after it (72/分, 72回/分, 72bpm) is the
# waiting label's reading; so is a number after a present finding (脈拍 不整脈あり 88) (synthetic).
@pytest.mark.parametrize('body, vit', [
    ('脈拍：不整脈なし、72回/分', {'hr': 72}),
    ('脈拍：不整脈なし、72/分', {'hr': 72}),
    ('脈拍 不整脈なし 72/分', {'hr': 72}),
    ('脈拍 不整脈なし 72 /分', {'hr': 72}),
    ('脈拍 不整脈なし 72／分', {'hr': 72}),
    ('脈拍 不整脈なし 72bpm', {'hr': 72}),
    ('脈拍 不整脈なし 72回/分 PVC 3回', {'hr': 72}),
    ('P 不整脈(-) 72', {'hr': 72}),
    ('HR:不整脈なし 64', {'hr': 64}),
    ('脈拍は不整脈なく72', {'hr': 72}),
    ('脈拍 不整脈あり 88', {'hr': 88}),
    ('脈拍 不整脈は認めず 70', {'hr': 70}),
    ('血圧 不整脈なし 120/80', {'sbp': 120, 'dbp': 80}),
    ('心拍数 Af 110', {'hr': 110}),
])
def test_a_reading_beside_a_negated_or_crossed_arrhythmia_is_kept(body, vit):
    assert clinical_values.grounded_vitals(body, dict(vit)) == vit


# A blood-pressure pair after its label is no finding's count, whatever words the finding has (BP
# 期外収縮多発 132/78); a finding with its own count (PVC 2回) leaves the later number to the waiting label;
# a label written after the finding names the number (不整脈あり、HR 88) (synthetic, from review).
@pytest.mark.parametrize('body, vit', [
    ('BP 期外収縮多発 132/78', {'sbp': 132, 'dbp': 78}),
    ('BP 期外収縮多発 132/78 P 80', {'sbp': 132, 'dbp': 78, 'hr': 80}),
    ('血圧 PVC散発 120/80', {'sbp': 120, 'dbp': 80}),
    ('血圧 不整脈軽度 120/80', {'sbp': 120, 'dbp': 80}),
    ('BP 不整脈時々 132/78', {'sbp': 132, 'dbp': 78}),
    ('血圧 PVC 2回 120/80', {'sbp': 120, 'dbp': 80}),
    ('脈拍 PVC 2回 72', {'hr': 72}),
    ('脈拍 不整脈 2回 72', {'hr': 72}),
    ('脈拍 不整脈あり、HR 88', {'hr': 88}),
    ('血圧 不整脈あり 脈拍 72', {'hr': 72}),
    ('BP 不整脈多発 P 72', {'hr': 72}),
])
def test_a_reading_after_a_finding_with_other_words_or_its_own_count_is_kept(body, vit):
    assert clinical_values.grounded_vitals(body, dict(vit)) == vit
    assert extract_validation.validate({'vitals': dict(vit), 'summary': 's'}, body).get('vitals') == vit


# With no label before it, a pulse or respiration rate after an absent finding (72/分, 40回/分) is kept under
# the model's key: 回/分 is either vital's, and the key decides which (synthetic).
# Known limitation, the same as main: 脈拍 PVCなし、PACなし、72/分 given as a respiration rate is kept, because
# 脈拍 is too far from 72 to name it and /分 is a respiration's unit too. It pins current behavior, not a
# correct reading.
@pytest.mark.parametrize('body, vit', [
    ('不整脈なし 72/分', {'hr': 72}),
    ('不整脈は認めず 40回/分', {'hr': 40}),
    ('PVC(-) 40/分', {'hr': 40}),
    ('PVCなし 40/分', {'hr': 40}),
    ('血圧 不整脈なし、PVCなし、72/分', {'hr': 72}),
    ('脈拍 PVCなし、PACなし、72/分', {'rr': 72}),
])
def test_a_rate_after_an_absent_finding_with_no_label_keeps_the_model_key(body, vit):
    assert clinical_values.grounded_vitals(body, dict(vit)) == vit
    assert extract_validation.validate({'vitals': dict(vit), 'summary': 's'}, body).get('vitals') == vit


# With no label waiting for it and no unit of the model's vital, a number after a finding is never a
# reading: a pair is a blood pressure only after its label or with mmHg.
# A count after a pair, or another label before it, keeps the pair the finding's (synthetic, from review).
@pytest.mark.parametrize('body, vit', [
    ('不整脈なし 72', {'hr': 72}),
    ('PVC 2回 72', {'hr': 72}),
    ('PVC 120/80', {'sbp': 120, 'dbp': 80}),
    ('PVC 120/80', {'hr': 80}),
    ('不整脈 120/80', {'sbp': 120, 'dbp': 80}),
    ('不整脈 120/80', {'hr': 80}),
    ('血圧130/80。現在不整脈なし、120/70', {'sbp': 120, 'dbp': 70}),
    ('PVC 3/40回', {'hr': 40}),
    ('血圧 PVC 3/40回', {'sbp': 3, 'dbp': 40}),
    ('脈拍 PVC 2/60', {'hr': 60}),
    # A label farther back than the number's own label window names nothing, and no unit names the
    # model's vital: 78 as a pulse, 80 as a pulse, 72 as a blood sugar.
    ('BP 期外収縮多発あり 132/78', {'hr': 78}),
    ('血圧 不整脈なしPVCなし 120/80', {'hr': 80}),
    ('脈拍 不整脈なし 期外収縮なし 72', {'bs': 72}),
])
def test_a_number_after_a_finding_without_a_waiting_label_is_no_reading(body, vit):
    assert clinical_values.grounded_vitals(body, dict(vit)) == {}
    assert not extract_validation.validate({'vitals': dict(vit), 'summary': 's'}, body).get('vitals')


@pytest.mark.parametrize('body, vit', [
    ('不整脈は20回程度', {'hr': 20}),
    ('不整脈が60～70回', {'hr': 60}),
    ('不整脈:\n60回', {'hr': 60}),
    # A label already followed by its own value does not name the later number.
    ('脈拍72、不整脈20回', {'hr': 20}),
    ('脈拍72、不整脈なし 20', {'hr': 20}),
    # A count or a duration after the number stays the finding's, even after a label.
    ('脈拍：不整脈が20回', {'hr': 20}),
    ('脈拍 不整脈あり 20秒持続', {'hr': 20}),
])
def test_an_arrhythmia_count_stays_no_reading(body, vit):
    assert clinical_values.grounded_vitals(body, dict(vit)) == {}


# The number stays a finding's unless only an absence or a presence word sits between the finding and
# it: nothing between (PVC 40), a count, a rate or a duration after it (40個, 40/h, 40拍/分, 72回/分 after
# a present finding), and a denied or questioned absence (なしではない, なしか) all keep it from the
# pulse. Finding words are matched in any case and width (pvc, ＰＶＣ, ｼｮｰﾄﾗﾝ) (synthetic, from review).
@pytest.mark.parametrize('body, value', [
    ('脈拍 不整脈ないとは言えず 20回', 20),
    ('不整脈なし、PVC 20回', 20),
    ('HR 不整脈あり PVC 12/分', 12),
    ('脈拍 不整脈 3連発', 3),
    ('脈拍 不整脈多発 50発/分', 50),
    ('脈拍 不整脈多発 50 発/分', 50),
    ('脈拍 不整脈なし 期外収縮 8回', 8),
    ('脈拍 不整脈なし PVC 40', 40),
    ('脈拍 不整脈あり PVC 40', 40),
    ('不整脈あり PVC 40', 40),
    ('脈拍 PVC 40個', 40),
    ('脈拍 不整脈あり PVC 40個', 40),
    ('脈拍 不整脈あり 40個/分', 40),
    ('HR PVC 40/時', 40),
    ('HR 不整脈あり 40/h', 40),
    ('HR PVC 40/min', 40),
    ('HR 不整脈あり PVC 40拍/分', 40),
    ('HR 不整脈あり PVC 40 beats', 40),
    ('PVC 40', 40),
    ('PAC 12', 12),
    ('PVC 40回', 40),
    ('pvc 40', 40),
    ('pvc 40回', 40),
    ('Pvc 40回', 40),
    ('ＰＶＣ 40回', 40),
    ('期外収縮 40回', 40),
    ('心室性期外収縮 40回', 40),
    ('脈拍 心室性期外収縮 40', 40),
    ('脈拍 VPC頻発 40', 40),
    ('脈拍 ショートラン 40', 40),
    ('脈拍 ｼｮｰﾄﾗﾝ 40', 40),
    ('脈拍 不整脈あり 3段脈 40', 40),
    ('脈拍 二段脈 40', 40),
    ('脈拍 結滞 40回', 40),
    ('脈拍 欠滞 40/分', 40),
    ('不整脈 40回', 40),
    ('脈拍 不整脈 40 回', 40),
    ('脈拍 不整脈 40　回', 40),
    ('脈拍 不整脈 72回/分', 72),
    ('脈拍 不整脈あり 72回/分', 72),
    ('不整脈 散発 50', 50),
    ('脈拍 期外収縮が1分間に10', 10),
    ('脈拍 不整脈 1分間に 50', 50),
    ('脈拍 不整脈ないとは言えない 40', 40),
    ('脈拍 不整脈なしとは言えない 40', 40),
    ('脈拍 不整脈なしではない 40', 40),
    ('脈拍 不整脈なしかは不明 40', 40),
    ('脈拍 不整脈なしか 40', 40),
    ('脈拍 不整脈は認めないが PVC 40', 40),
    ('脈拍72、不整脈なしではない 20', 20),
    ('脈拍72、不整脈ないとは言えず 20', 20),
    ('脈拍 不整脈ないとは言えず 20', 20),
])
def test_a_finding_count_never_becomes_a_validated_pulse(body, value):
    out = extract_validation.validate({'vitals': {'hr': value}, 'summary': 's'}, body)
    assert 'hr' not in (out.get('vitals') or {})


@pytest.mark.parametrize('body, vit', [
    ('脈拍：不整脈なし、72回/分', {'hr': 72}),
    ('脈拍：不整脈なし、72/分', {'hr': 72}),
    ('脈拍 不整脈は認めず 70', {'hr': 70}),
])
def test_a_validated_pulse_beside_an_absent_finding_is_kept(body, vit):
    assert extract_validation.validate({'vitals': dict(vit), 'summary': 's'}, body).get('vitals') == vit


# The 収縮 of 期外収縮 is a finding's word, no blood-pressure label: the pulse after it stays a pulse and
# is never shown as a systolic pressure: named one by the model, it is dropped (synthetic, from review).
@pytest.mark.parametrize('body', ['HR 期外収縮なし 68/分', '脈拍 心室性期外収縮なし 68'])
def test_the_contraction_of_an_extrasystole_names_no_blood_pressure(body):
    assert extract_validation.validate({'vitals': {'hr': 68}, 'summary': 's'}, body).get('vitals') == {'hr': 68}
    assert clinical_values.grounded_vitals(body, {'sbp': 68}) == {}


# A label written inside a finding's or a symptom's word (二段脈's 脈, 頻脈's 脈, 低血糖's 血糖, 呼吸困難's 呼吸)
# names no reading and never moves a value to its vital. A finding may stand between a label and its value
# (血圧 二段脈なし 120/80); a symptom naming another vital leaves the value's vital undecided (synthetic).
@pytest.mark.parametrize('body, vit, kept', [
    ('血圧 二段脈なし 120/80', {'sbp': 120, 'dbp': 80}, {'sbp': 120, 'dbp': 80}),
    ('血圧 三段脈なし 120/80', {'sbp': 120, 'dbp': 80}, {'sbp': 120, 'dbp': 80}),
    ('血圧 頻脈なし 120/80', {'sbp': 120, 'dbp': 80}, {}),
    ('血圧 徐脈なし 130/70', {'sbp': 130, 'dbp': 70}, {}),
    ('脈拍 低血糖なし 72', {'hr': 72}, {}),
    ('SpO2 呼吸困難なし 95', {'spo2': 95}, {}),
    ('SpO2 呼吸停止なし 96', {'spo2': 96}, {}),
])
def test_a_label_inside_a_finding_word_names_no_reading(body, vit, kept):
    assert clinical_values.grounded_vitals(body, dict(vit)) == kept
    first = next(iter(vit))
    wrong = {'rr' if first == 'spo2' else 'bs' if first == 'hr' else 'hr': vit[first]}
    assert clinical_values.grounded_vitals(body, dict(wrong)) == {}
    out = extract_validation.validate({'vitals': dict(wrong), 'summary': 's'}, body).get('vitals') or {}
    assert not out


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

"""A vital the model gives is kept under its own key or dropped, never moved to another vital (synthetic).

The rows are the fourth review's reproductions: a pulse after a temperature (体温38.2℃、頻脈112回/分), a
respiration after an SpO2 drop (SpO2低下し呼吸困難あり 28回), a pair after a pulse label (脈拍 不整脈なし
120/80) and a pulse after a temperature unit (36.8℃ 不整脈なし 72/分) were moved to another vital. Now each
is dropped or kept under the model's own key where the body confirms that key (頻脈112回/分, 72/分).
"""
import pytest

import clinical_values
import extract_validation


# (body, the model's vitals, what validation keeps)
VALIDATED = [
    ('血圧 不整脈あり 120/80', {'sbp': 120, 'dbp': 80}, {'sbp': 120, 'dbp': 80}),
    ('BP 不整脈なし 132/78', {'sbp': 132, 'dbp': 78}, {'sbp': 132, 'dbp': 78}),
    ('BP 期外収縮多発 132/78', {'sbp': 132, 'dbp': 78}, {'sbp': 132, 'dbp': 78}),
    ('BP 期外収縮多発あり 132/78', {'sbp': 132, 'dbp': 78}, {'sbp': 132, 'dbp': 78}),
    ('HR 期外収縮なし 68/分', {'hr': 68}, {'hr': 68}),
    ('HR 期外収縮なし 68/分', {'sbp': 68}, {}),
    ('脈拍 PVC 2回 72', {'hr': 72}, {'hr': 72}),
    ('不整脈なし 72/分', {'hr': 72}, {'hr': 72}),
    ('PVC 120/80', {'sbp': 120, 'dbp': 80}, {}),
    ('PVC 120/80', {'hr': 80}, {}),
    ('頻脈 120', {'hr': 120}, {'hr': 120}),
    ('頻脈 120', {'sbp': 120}, {}),
    ('頻脈 120/80', {'sbp': 120, 'dbp': 80}, {}),
    ('頻脈 120/80', {'hr': 120}, {}),
    ('血圧 頻脈 120/80', {'sbp': 120, 'dbp': 80}, {}),
    ('血圧 頻脈 120/80', {'hr': 120}, {}),
    ('BP 130/80 頻脈 120', {'hr': 120}, {'hr': 120}),
    ('BP 130/80 頻脈 120', {'sbp': 130, 'dbp': 80, 'hr': 120}, {'sbp': 130, 'dbp': 80, 'hr': 120}),
    ('BT 38.5℃ 頻脈 120', {'hr': 120}, {'hr': 120}),
    ('BT 38.5℃ 頻脈 120', {'bt': 38.5, 'hr': 120}, {'bt': 38.5, 'hr': 120}),
    ('38.5℃ 頻脈 120', {'hr': 120}, {'hr': 120}),
    ('36.8℃ 徐脈 48', {'hr': 48}, {'hr': 48}),
    ('36.8℃ 徐脈 48', {'bt': 36.8, 'hr': 48}, {'bt': 36.8, 'hr': 48}),
    ('BP 130/80mmHg 頻脈 120', {'hr': 120}, {'hr': 120}),
    ('BP 130/80mmHg 頻脈 120', {'sbp': 130, 'dbp': 80, 'hr': 120}, {'sbp': 130, 'dbp': 80, 'hr': 120}),
    ('130/80mmHg 頻脈 120', {'hr': 120}, {'hr': 120}),
    ('130/80mmHg 頻脈 120', {'sbp': 120}, {}),
    ('36.8℃ 不整脈あり 88', {'hr': 88}, {}),
    ('36.8℃ 不整脈あり 88', {'bt': 36.8, 'hr': 88}, {'bt': 36.8}),
    ('130/80mmHg 不整脈あり 88', {'hr': 88}, {}),
    ('130/80mmHg 不整脈あり 88', {'sbp': 88}, {}),
    ('130/80mmHg 期外収縮なし 72/分', {'hr': 72}, {'hr': 72}),
    ('36.8℃ 不整脈なし 72/分', {'hr': 72}, {'hr': 72}),
    ('血圧低下 頻脈 130', {'hr': 130}, {'hr': 130}),
    ('血圧低下 頻脈 130', {'sbp': 130}, {}),
    ('血圧低下、頻脈130', {'hr': 130}, {'hr': 130}),
    ('血圧低下、頻脈130', {'sbp': 130}, {}),
    ('体温上昇 頻脈 120', {'hr': 120}, {'hr': 120}),
    ('SpO2低下 呼吸困難 30', {'rr': 30}, {}),
    ('SpO2低下 呼吸困難 30', {'spo2': 30}, {}),
    ('血糖不安定 低血糖 54', {'bs': 54}, {'bs': 54}),
    ('SpO2 呼吸困難あり 88', {'spo2': 88}, {}),
    ('SpO2 呼吸困難あり 88', {'rr': 88}, {}),
    ('SpO2 88 呼吸困難 24', {'rr': 24}, {}),
    ('SpO2 88 呼吸困難 24', {'spo2': 24}, {}),
    ('呼吸困難 SpO2 88%', {'spo2': 88}, {'spo2': 88}),
    ('呼吸困難 SpO2 88%', {'rr': 88}, {}),
    ('低血糖 54', {'bs': 54}, {'bs': 54}),
    ('低血糖 54', {'hr': 54}, {}),
    ('頻脈なし 72', {'hr': 72}, {}),
    ('頻脈 血圧 100/60', {'sbp': 100, 'dbp': 60}, {'sbp': 100, 'dbp': 60}),
    ('頻脈 血圧 100/60', {'hr': 100}, {}),
    ('呼吸困難時 SpO2 85 呼吸数 28', {'spo2': 85, 'rr': 28}, {'spo2': 85, 'rr': 28}),
    ('体温38.2℃、頻脈112回/分', {'bt': 38.2, 'hr': 112}, {'bt': 38.2, 'hr': 112}),
    ('体温38.2℃、頻脈112回/分', {'hr': 112}, {'hr': 112}),
    ('BT37.8℃ 頻脈あり 脈拍112', {'bt': 37.8, 'hr': 112}, {'bt': 37.8, 'hr': 112}),
    ('血圧は保たれているが頻脈 120', {'hr': 120}, {'hr': 120}),
    ('発熱あり 体温上昇、頻脈 118', {'hr': 118}, {'hr': 118}),
    ('呼吸状態悪化 呼吸困難 SpO2 89%', {'spo2': 89}, {'spo2': 89}),
    ('SpO2低下、呼吸困難 呼吸数30', {'rr': 30}, {'rr': 30}),
    ('SpO2低下し呼吸困難あり 28回', {'rr': 28}, {}),
    ('血糖測定 低血糖 52', {'bs': 52}, {'bs': 52}),
    ('体温 37.0 低血糖 52', {'bs': 52}, {'bs': 52}),
    ('体温 37.0 低血糖 52', {'bt': 52}, {}),
    ('二段脈 72', {'hr': 72}, {}),
    ('三段脈 60', {'hr': 60}, {}),
    ('段脈 66', {'hr': 66}, {}),
    ('徐脈 48', {'hr': 48}, {'hr': 48}),
    ('不整脈 72', {'hr': 72}, {}),
    ('期外収縮 68', {'hr': 68}, {}),
    ('脈拍：不整脈あり（心房細動）、88/分', {'hr': 88}, {}),
    ('脈拍 不整脈あり（Af）88', {'hr': 88}, {}),
    ('脈拍 不整脈なし、リズム整 72', {'hr': 72}, {}),
    ('血圧（右上腕）不整脈あり 128/76', {'sbp': 128, 'dbp': 76}, {'sbp': 128, 'dbp': 76}),
    ('血圧 不整脈のため自動測定不可 手動 128/76', {'sbp': 128, 'dbp': 76}, {}),
    ('BP 期外収縮散発あり 132/78', {'sbp': 132, 'dbp': 78}, {'sbp': 132, 'dbp': 78}),
    ('BP 期外収縮多発あり 132/78', {'dbp': 78}, {'dbp': 78}),
    ('血圧 期外収縮が時々あり 128/70', {'sbp': 128, 'dbp': 70}, {'sbp': 128, 'dbp': 70}),
    ('脈拍 期外収縮が時々あり 76', {'hr': 76}, {}),
    ('HR 不整脈あり 92 BP 130/80', {'hr': 92, 'sbp': 130, 'dbp': 80}, {'sbp': 130, 'dbp': 80, 'hr': 92}),
    ('BP 130/80 不整脈なし P 72', {'hr': 72, 'sbp': 130, 'dbp': 80}, {'sbp': 130, 'dbp': 80, 'hr': 72}),
    ('BP 130/80 不整脈なし 72/分', {'hr': 72}, {'hr': 72}),
    ('SpO2 不整脈なし 96%', {'spo2': 96}, {'spo2': 96}),
    ('SpO2 96% 不整脈あり 88', {'hr': 88}, {}),
    ('SpO2 96% 不整脈あり 88', {'spo2': 88}, {}),
    ('体温 36.5 PVC 2回 脈拍 72', {'hr': 72}, {'hr': 72}),
    ('脈拍 PVC 2回 72 血圧 120/80', {'hr': 72, 'sbp': 120, 'dbp': 80}, {'sbp': 120, 'dbp': 80, 'hr': 72}),
    ('血圧 PVC 2回 120/80', {'sbp': 120, 'dbp': 80}, {'sbp': 120, 'dbp': 80}),
    ('血圧 PVC 3/40回', {'sbp': 3, 'dbp': 40}, {}),
    ('血圧 PVC 3/40回', {'hr': 40}, {}),
    ('脈拍 不整脈あり 120/80', {'sbp': 120, 'dbp': 80}, {}),
    ('脈拍 不整脈あり 120/80', {'hr': 120}, {}),
    ('BP 不整脈あり 132/78 脈拍 70', {'sbp': 132, 'dbp': 78, 'hr': 70}, {'sbp': 132, 'dbp': 78, 'hr': 70}),
    ('血圧 二段脈なし 120/80', {'sbp': 120, 'dbp': 80}, {'sbp': 120, 'dbp': 80}),
    ('血圧 二段脈なし 120/80', {'hr': 120}, {}),
    ('血圧 不整脈あり 120/80 頻脈 110', {'sbp': 120, 'dbp': 80, 'hr': 110}, {'sbp': 120, 'dbp': 80, 'hr': 110}),
    ('SpO2 95 頻脈なし 脈拍 88', {'spo2': 95, 'hr': 88}, {'hr': 88, 'spo2': 95}),
    ('BT 37.2 頻脈あり HR 112', {'bt': 37.2, 'hr': 112}, {'bt': 37.2, 'hr': 112}),
    ('PVC 40', {'hr': 40}, {}),
    ('PVC 40回', {'hr': 40}, {}),
    ('脈拍 PVC 2/60', {'hr': 60}, {}),
    ('PVC(-) 40/分', {'hr': 40}, {'hr': 40}),
    ('PVC 2回 72', {'hr': 72}, {}),
    ('脈拍 PVCなし、PACなし、72/分', {'hr': 72}, {'hr': 72}),
    ('脈拍：不整脈なし、72/分', {'hr': 72}, {'hr': 72}),
    ('脈拍 不整脈あり 88', {'hr': 88}, {'hr': 88}),
    ('脈拍 不整脈 2回 72', {'hr': 72}, {'hr': 72}),
    ('血圧 不整脈軽度 120/80', {'sbp': 120, 'dbp': 80}, {'sbp': 120, 'dbp': 80}),
    ('不整脈あり、HR 88', {'hr': 88}, {'hr': 88}),
    ('脈拍 VPC頻発 40', {'hr': 40}, {}),
    ('脈拍 不整脈なしではない 20', {'hr': 20}, {}),
    ('脈拍 不整脈なしか 40', {'hr': 40}, {}),
    ('脈拍72、不整脈なし 20', {'hr': 20}, {}),
    ('不整脈 120/80', {'sbp': 120, 'dbp': 80}, {}),
    ('PVC 3/40回', {'hr': 40}, {}),
    ('脈拍 不整脈なし 72/分', {'hr': 72}, {'hr': 72}),
    ('脈拍 不整脈なし 72回/分', {'hr': 72}, {'hr': 72}),
    ('脈拍 PVC(-) 72bpm', {'hr': 72}, {'hr': 72}),
    ('脈拍 不整脈なし 72回', {'hr': 72}, {}),
    ('朝 脈拍 80。現在 頻脈あり', {'hr': 80}, {}),
    ('脈拍 80。現在も徐脈傾向', {'hr': 80}, {}),
    ('脈拍 不整脈なし 120/80', {'sbp': 120, 'dbp': 80}, {}),
    ('HR PVC 2回 120/80', {'sbp': 120, 'dbp': 80}, {}),
    ('P 不整脈あり 130/80', {'sbp': 130, 'dbp': 80}, {}),
    ('呼吸 不整脈なし 18', {'rr': 18}, {'rr': 18}),
    ('SpO2 不整脈あり 120/80', {'sbp': 120, 'dbp': 80}, {}),
]


@pytest.mark.parametrize('body, given, kept', VALIDATED)
def test_validation_keeps_or_drops_each_vital_and_never_moves_it(body, given, kept):
    out = extract_validation.validate({'vitals': dict(given), 'summary': 's'}, body).get('vitals') or {}
    assert out == kept
    assert out.items() <= given.items()


# A body that confirms the model's own vital keeps it: a unit of that vital right after the value with no
# label before it (36.8℃, 120/80mmHg, 72/分, 92%), a symptom of that vital right before it (頻脈 120,
# 発熱 38.5, 低血糖 54), and KT, the temperature label (KT36.5). A label or a symptom of another vital
# before the value (脈拍 発熱あり 72 is neither a pulse nor a temperature), or a finding's count, still drops it. (body, the model's vitals, what validation keeps)
CONFIRMED = [
    ('36.8℃', {'bt': 36.8}, {'bt': 36.8}),
    ('36.8 ℃', {'bt': 36.8}, {'bt': 36.8}),
    ('36.8℃', {'hr': 36.8}, {}),
    ('120/80mmHg', {'sbp': 120, 'dbp': 80}, {'sbp': 120, 'dbp': 80}),
    ('120/80', {'sbp': 120, 'dbp': 80}, {}),
    ('120/80mmHg', {'hr': 120}, {}),
    ('72/分', {'hr': 72}, {'hr': 72}),
    ('72回/分', {'hr': 72}, {'hr': 72}),
    ('18回/分', {'rr': 18}, {'rr': 18}),
    ('72/分', {'bt': 72}, {}),
    ('92%', {'spo2': 92}, {'spo2': 92}),
    ('92%', {'hr': 92}, {}),
    ('脈拍 36.8℃', {'bt': 36.8}, {}),
    ('血圧低下 36.8℃', {'bt': 36.8}, {}),
    ('SpO2低下し呼吸困難あり 28回/分', {'rr': 28}, {}),
    ('PVC 40/分', {'hr': 40}, {}),
    ('PVCなし 40/分', {'hr': 40}, {'hr': 40}),
    ('頻脈120', {'hr': 120}, {'hr': 120}),
    ('現在頻脈 120', {'hr': 120}, {'hr': 120}),
    ('発熱 38.5', {'bt': 38.5}, {'bt': 38.5}),
    ('低酸素 88', {'spo2': 88}, {'spo2': 88}),
    ('頻呼吸 28', {'rr': 28}, {'rr': 28}),
    ('頻脈 120', {'bs': 120}, {}),
    ('発熱 38.5', {'hr': 38.5}, {}),
    ('脈拍 発熱あり 72', {'hr': 72}, {}),
    ('脈拍 発熱あり 72', {'bt': 72}, {}),
    ('脈拍 低血糖なし 72', {'bs': 72}, {}),
    ('頻脈なし 72/分', {'hr': 72}, {'hr': 72}),
    ('二段脈 120', {'hr': 120}, {}),
    ('呼吸困難 28', {'rr': 28}, {}),
    ('KT36.5', {'bt': 36.5}, {'bt': 36.5}),
    ('KT 36.5', {'bt': 36.5}, {'bt': 36.5}),
    ('KT36.5', {'hr': 36.5}, {}),
]


@pytest.mark.parametrize('body, given, kept', CONFIRMED)
def test_a_unit_symptom_or_label_of_the_model_s_vital_keeps_it(body, given, kept):
    out = extract_validation.validate({'vitals': dict(given), 'summary': 's'}, body).get('vitals') or {}
    assert out == kept
    assert out.items() <= given.items()


# (body, the reading's name, its value, what validation keeps)
READINGS = [
    ('頻脈 120', '頻脈', 120, {}),
    ('頻脈 120', '脈拍', 120, {'hr': 120}),
    ('低血糖 54', '低血糖', 54, {}),
    ('呼吸困難 24', '呼吸困難', 24, {}),
    ('期外収縮 68', '期外収縮', 68, {}),
    ('HR 期外収縮なし 68/分', 'HR', 68, {'hr': 68}),
    ('BT 38.5℃ 頻脈 120', '脈拍', 120, {'hr': 120}),
    ('二段脈 72', '二段脈', 72, {}),
]


@pytest.mark.parametrize('body, name, value, kept', READINGS)
def test_a_reading_named_only_by_a_symptom_or_far_from_its_value_is_dropped(body, name, value, kept):
    reading = {'name': name, 'value': value, 'evidence': body}
    out = extract_validation.validate({'vital_readings': [reading], 'summary': 's'}, body).get('vitals') or {}
    assert out == kept


# (body, stored vitals, what the patient's current vitals keep)
CURRENT = [
    ('二段脈 72', {'hr': 72}, {'hr': 72}),
    ('体温上昇 頻脈 120', {'hr': 120}, {'hr': 120}),
    ('BT 38.5℃ 頻脈 120', {'bt': 38.5, 'hr': 120}, {'hr': 120, 'bt': 38.5}),
    ('血圧 頻脈 120/80', {'sbp': 120, 'dbp': 80}, {'sbp': 120, 'dbp': 80}),
]


@pytest.mark.parametrize('body, stored, kept', CURRENT)
def test_current_vitals_keep_only_stored_values(body, stored, kept):
    out = clinical_values.patient_current_vitals(dict(stored), body)
    assert out == kept
    assert out.items() <= stored.items()


# The fifth review's reproductions (synthetic). Full-width labels, units and numbers read as their half-width
# forms (ＨＲ 72, ＢＰ １３２／７８, SpO₂ 95, 36.8°C); a temperature symptom names another vital for a value
# after another label (SpO2 90%台 発熱38.5 is no SpO2); a finding's count on its own line, a trend after a
# symptom (徐脈傾向 48) and the T/P/R notation keep the model's own vital. (body, the model's vitals, what
# validation keeps)
FIFTH_REVIEW = [
    ('ＢＴ36.8 Ｐ72 ＢＰ120/80', {'bt': 36.8, 'hr': 72, 'sbp': 120, 'dbp': 80},
     {'bt': 36.8, 'hr': 72, 'sbp': 120, 'dbp': 80}),
    ('ＨＲ 72', {'hr': 72}, {'hr': 72}),
    ('ＨＲ 72', {'bt': 72}, {}),
    ('ＢＰ 期外収縮多発 １３２／７８', {'sbp': 132, 'dbp': 78}, {'sbp': 132, 'dbp': 78}),
    ('SpO₂ 95', {'spo2': 95}, {'spo2': 95}),
    ('36.8°C', {'bt': 36.8}, {'bt': 36.8}),
    ('36.8°C', {'hr': 36.8}, {}),
    ('ｐ 72', {'hr': 72}, {}),
    ('脈拍、発熱38.5', {'hr': 38.5}, {}),
    ('脈拍、発熱38.5', {'bt': 38.5}, {'bt': 38.5}),
    ('SpO2 90%台 発熱38.5', {'spo2': 38.5}, {}),
    ('SpO2 95% 発熱38.5℃', {'spo2': 95, 'bt': 38.5}, {'spo2': 95, 'bt': 38.5}),
    ('微熱 37.4', {'bt': 37.4}, {'bt': 37.4}),
    ('脈拍\nPVC 2回\n72', {'hr': 72}, {'hr': 72}),
    ('徐脈傾向 48', {'hr': 48}, {'hr': 48}),
    ('頻脈傾向 120', {'hr': 120}, {'hr': 120}),
    ('徐脈傾向 48', {'bt': 48}, {}),
    ('T36.8 P72 R18', {'bt': 36.8, 'hr': 72, 'rr': 18}, {'bt': 36.8, 'hr': 72, 'rr': 18}),
    ('T 36.8 P 72 R 18 BP 120/80', {'bt': 36.8, 'hr': 72, 'rr': 18, 'sbp': 120, 'dbp': 80},
     {'bt': 36.8, 'hr': 72, 'rr': 18, 'sbp': 120, 'dbp': 80}),
    ('T36.8/P72/R18', {'bt': 36.8, 'rr': 18}, {'bt': 36.8, 'rr': 18}),
    ('T36.8・P72・R18', {'bt': 36.8, 'rr': 18}, {'bt': 36.8, 'rr': 18}),
    ('T36.8 P72 R18', {'hr': 18}, {}),
    # T and R are labels only right before a reading of their own: not T-Bil, T4 or a right arm's pair.
    ('T-Bil 36.8', {'bt': 36.8}, {}),
    ('T4 1.2', {'bt': 1.2}, {}),
    ('BP R132/78', {'sbp': 132, 'dbp': 78}, {'sbp': 132, 'dbp': 78}),
    ('BP(R)132/78', {'sbp': 132, 'dbp': 78}, {'sbp': 132, 'dbp': 78}),
]


@pytest.mark.parametrize('body, given, kept', FIFTH_REVIEW)
def test_width_temperature_symptoms_newlines_trends_and_tpr_keep_or_drop_the_model_s_vital(body, given, kept):
    out = extract_validation.validate({'vitals': dict(given), 'summary': 's'}, body).get('vitals') or {}
    assert out == kept
    assert out.items() <= given.items()


def test_a_full_width_label_confirms_a_reading_s_name():
    reading = {'name': 'HR', 'value': 72, 'evidence': 'ＨＲ 72'}
    out = extract_validation.validate({'vital_readings': [reading], 'summary': 's'}, 'ＨＲ 72').get('vitals')
    assert out == {'hr': 72}


# A temperature after an SpO2 label is no SpO2 reading, so it raises no low-SpO2 alert (synthetic).
def test_a_temperature_after_an_spo2_label_raises_no_spo2_alert():
    body = 'SpO2 90%台 発熱38.5'
    assert clinical_values.vital_threshold_flags({'spo2': 38.5}, body, {'spo2_lte': 90}) == []
    flags = clinical_values.vital_threshold_flags({'spo2': 88}, 'ＳｐＯ２ 88％', {'spo2_lte': 90})
    assert [(f['key'], f['rule'], f['evidence']) for f in flags] == [('spo2', 'spo2_lte_90', 'ＳｐＯ２ 88％')]

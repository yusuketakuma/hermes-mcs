"""Synthetic contracts for the tiered wording of one post's summary."""
import json

import ledger
import post_summary
import post_summary_tiers
import structured_view
from inference_version import CURRENT_VERSION, VERSION_KEY
from semantic_projection import PROJECTION_VERSION


def _frame(llm, body, **kwargs):
    return post_summary.post_summary_from_documents({}, llm, body=body, legacy_lines=['legacy'], **kwargs)


def _tiered(llm, body, **kwargs):
    return post_summary_tiers.render_tiered(_frame(llm, body), **kwargs)[0]


def _lines(tmp_path, body, llm, *, project_type=None, **kwargs):
    store = ledger.Ledger(str(tmp_path / 'ledger.db'))
    try:
        with store.db:
            store.db.execute("INSERT INTO messages(message_id,project_id,body_state,content_hash,body_text) "
                             "VALUES(1,1,'full','synthetic-hash',?)", (body,))
            if project_type is not None:
                store.db.execute("INSERT INTO patients(project_id,patient_name,project_type,created_at) "
                                 "VALUES(1,'合成患者',?,0)", (project_type,))
        store.artifact_add('extract_llm', json.dumps(llm), project_id=1, message_id=1,
                           meta={'hash': 'synthetic-hash', VERSION_KEY: CURRENT_VERSION})
        return structured_view.structured_lines(store.db, 1, plain=True, request_first=True, **kwargs)
    finally:
        store.close()


_BODY = ('合成の看護師です。本日14時に訪問しました。体温37.8℃、血圧102/58、SpO2 93%、脈拍96。'
         '昨夜から咳と痰が増え、食事は半分ほどです。主治医の指示で合成薬エー500mgを発熱時頓用で開始、'
         '合成薬ビーは血圧低めのため本日から中止です。'
         '薬剤師さんへ：一包化から合成薬ビーを抜く対応を明日の配薬までにお願いします。'
         '長女さんより夜間に2回起きてトイレに行ったとのこと。長女さん自身も腰痛で通院中だそうです。'
         '次回訪問は12/9（水）10時、採血予定です。熱が38.5℃を超えたら主治医へ連絡します。')
_POST = {
    'summary': '発熱と咳・痰の増加。合成薬エー開始、合成薬ビー中止',
    'points': ['一包化から合成薬ビーを抜く', '12/9 採血'],
    'vitals': {'bt': 37.8, 'sbp': 102, 'dbp': 58, 'spo2': 93, 'hr': 96},
    'symptoms': [{'text': '咳', 'evidence': '咳と痰が増え'}, {'text': '痰', 'evidence': '咳と痰が増え'}],
    'meds': [{'name': '合成薬エー', 'dose': '500mg', 'action': 'start', 'prn': True, 'status': 'current',
              'evidence': '合成薬エー500mgを発熱時頓用で開始'},
             {'name': '合成薬ビー', 'action': 'stop', 'status': 'current',
              'evidence': '合成薬ビーは血圧低めのため本日から中止'}],
    'requests': [{'to': '薬剤師', 'kind': 'request', 'action': '一包化から合成薬ビーを抜く',
                  'due_text': '明日の配薬まで',
                  'evidence': '一包化から合成薬ビーを抜く対応を明日の配薬までにお願いします'},
                 {'to': '医師', 'kind': 'self_plan', 'action': '連絡', 'condition': '熱が38.5℃を超えたら',
                  'evidence': '熱が38.5℃を超えたら主治医へ連絡します'}],
    'event_records': [
        {'kind': 'visit', 'subject': 'patient', 'status': 'current', 'date_text': '本日14時',
         'evidence': '本日14時に訪問しました'},
        {'kind': 'exam', 'subject': 'patient', 'status': 'planned', 'date_text': '12/9（水）10時',
         'evidence': '次回訪問は12/9（水）10時、採血予定'},
        {'kind': 'exam', 'subject': 'family', 'unverified': True, 'evidence': '腰痛で通院中'},
        {'kind': 'exam', 'subject': 'family', 'unverified': True, 'evidence': '腰痛で通院中'}],
    'patient_context': [
        {'category': 'nutrition', 'text': '食事は半分ほどです', 'evidence': '食事は半分ほどです',
         'subject': 'patient'},
        {'category': 'observations', 'text': '夜間に2回起きてトイレに行った',
         'evidence': '夜間に2回起きてトイレに行ったとのこと', 'subject': 'patient'},
        {'category': 'excretion', 'text': '夜間に2回起きてトイレに行った',
         'evidence': '夜間に2回起きてトイレに行ったとのこと', 'subject': 'patient'},
        {'category': 'living', 'text': '腰痛で通院中', 'evidence': '長女さん自身も腰痛で通院中',
         'subject': 'family'}],
}


def _axis_lines(tmp_path, version, *, canonical=False):
    body = '次回の訪問診療予定日：12/10\n体温は36.5℃です。'
    item = {'category': 'nutrition', 'text': '体温は36.5℃です。',
            'evidence': '体温は36.5℃です。', 'subject': 'patient'}
    _axis_lines.count = getattr(_axis_lines, "count", 0) + 1
    store = ledger.Ledger(str(tmp_path / f"axis-{_axis_lines.count}.db"))
    try:
        with store.db:
            store.db.execute("INSERT INTO messages(message_id,project_id,body_state,content_hash,body_text) "
                             "VALUES(1,1,'full','synthetic-hash',?)", (body,))
        meta = {'hash': 'synthetic-hash', VERSION_KEY: CURRENT_VERSION}
        if version is not None:
            meta['extract_version'] = version
        store.artifact_add('extract_llm', json.dumps({'patient_context': [item]}),
                           project_id=1, message_id=1, meta=meta)
        if canonical:
            store.artifact_add('canonical_projection', json.dumps({'patient_context': [item], 'canonical_facts': []}),
                               project_id=1, message_id=1,
                               meta={'hash': 'synthetic-hash', VERSION_KEY: CURRENT_VERSION,
                                     'projection_version': PROJECTION_VERSION})
        return structured_view.structured_lines(store.db, 1, plain=True, tiered=True)
    finally:
        store.close()


def test_generation11_cards_are_byte_identical_and_generation12_narrows_the_plan_scope(tmp_path):
    missing = _axis_lines(tmp_path, None)
    gen11 = _axis_lines(tmp_path, 11)
    gen12 = _axis_lines(tmp_path, 12)
    assert gen11 == missing
    assert gen12 != gen11
    assert not any('体温は36.5℃です。(予定)' in line for line in gen12)
    assert any('体温は36.5℃です。(予定)' in line for line in gen11)


def test_canonical_projection_keeps_the_source_extract_generation_axis(tmp_path):
    gen12 = _axis_lines(tmp_path, 12, canonical=True)
    plain = _axis_lines(tmp_path, 12)
    assert gen12 == plain
    assert not any('体温は36.5℃です。(予定)' in line for line in gen12)


def test_noninteger_or_missing_generation_falls_back_to_legacy_axis(tmp_path):
    assert _axis_lines(tmp_path, '12') == _axis_lines(tmp_path, None)
    assert _axis_lines(tmp_path, 12.0) == _axis_lines(tmp_path, None)


def test_a_post_reads_summary_then_actions_then_changes_then_asides(tmp_path):
    assert _lines(tmp_path, _BODY, _POST, tiered=True) == [
        '発熱と咳・痰の増加。合成薬エー開始、合成薬ビー中止',
        '📌 薬剤師へ一包化から合成薬ビーを抜く(期限:明日の配薬まで)',
        '⏳ 熱が38.5℃を超えたら → 予定:医師へ連絡',
        '💊 薬:\n　・＋ 合成薬エー 500mg[開始]（頓服）\n　・－ 合成薬ビー[中止]',
        '🌡 測定: 体温 37.8℃ ・ 心拍数 96回/分 ・ 血圧 102/58mmHg ・ SpO2 93%',
        '🩺 状態:\n　・咳 ・ 痰\n　・食事は半分ほどです',
        '📅 予定・出来事:\n　・訪問(本日14時)\n　・受診/検査(12/9（水）10時)(予定) ・・水・・・・',
        '🗣 伝聞: 夜間に2回起きてトイレに行ったとのこと',
        '👪 ご家族・ほかの方: 長女さん自身も腰痛で通院中',
        '❔ 原文で確かめる 1件: 受診/検査(対象:家族)']


def test_the_grouped_wording_of_earlier_cards_is_untouched(tmp_path):
    grouped = _lines(tmp_path, _BODY, _POST, grouped=True)
    # earlier card layouts keep every line they were posted with, repeated rows included
    assert '　・収縮期血圧 102mmHg\n　・拡張期血圧 58mmHg' in grouped[1]
    assert grouped[1].count('夜間に2回起きてトイレに行ったとのこと') == 1 and '状態変化:' in grouped[2]
    assert '要点: 一包化から合成薬ビーを抜く / 12/9 採血' in grouped
    assert not any(line.startswith(('📌', '💊', '🌡')) for line in grouped)


def test_rows_that_read_the_same_are_one_item_and_a_confirmed_reading_drops_its_candidate():
    body = '合成家族より。架空の訪問がありました。架空の訪問の後に受診。家族と受診しました。'
    frame = _frame({'event_records': [
        {'kind': 'visit', 'subject': 'family', 'unverified': True, 'evidence': '架空の訪問がありました'},
        {'kind': 'visit', 'subject': 'family', 'evidence': '架空の訪問の後に受診'},
        {'kind': 'visit', 'subject': 'family', 'unverified': True, 'evidence': '架空の訪問の後に受診'},
        {'kind': 'exam', 'subject': 'family', 'unverified': True, 'evidence': '架空の訪問の後に受診'},
        {'kind': 'exam', 'subject': 'family', 'unverified': True, 'evidence': '家族と受診しました'},
        {'kind': 'exam', 'subject': 'unknown', 'unverified': True, 'evidence': '家族と受診しました'},
    ]}, body)
    assert len(frame.groups[0].rows) == 6  # the IR keeps every record and its evidence
    assert post_summary_tiers.render_tiered(frame)[0] == [
        '👪 ご家族・ほかの方: 訪問',
        '❔ 原文で確かめる 2件: 受診/検査(対象:家族) ・ 受診/検査(対象:未確認)']
    zones = {zone.key: zone for zone in post_summary_tiers.tiers(frame)}
    # one line still stands for each record it merged
    assert [len(item.rows) for item in zones['unverified'].items] == [2, 1]


def test_a_candidate_about_another_person_stays_beside_the_confirmed_reading():
    body = '頭痛がある。長女さんも頭痛があるかもしれない。'
    assert _tiered({'event_records': [
        {'kind': 'exam', 'subject': 'patient', 'evidence': '頭痛がある'},
        {'kind': 'exam', 'subject': 'family', 'unverified': True, 'evidence': '長女さんも頭痛があるかもしれない'},
    ]}, body) == ['📅 予定・出来事: 受診/検査', '❔ 原文で確かめる 1件: 受診/検査(対象:家族)']


def test_an_observation_without_a_measured_value_reads_as_a_state():
    body = '合成家族より。今日は穏やかに眠っていた。体重は41kgでした。'
    assert _tiered({'patient_context': [
        {'category': 'observations', 'text': '今日は穏やかに眠っていた', 'evidence': '今日は穏やかに眠っていた',
         'subject': 'patient'},
        {'category': 'observations', 'text': '体重は41kgでした', 'evidence': '体重は41kgでした',
         'subject': 'patient'},
    ]}, body) == ['🌡 測定: 体重は41kgでした', '🩺 状態: 今日は穏やかに眠っていた']


def test_one_quote_filed_under_two_context_categories_reads_once():
    body = '合成看護師より。穏やかに過ごせた。'
    assert _tiered({'patient_context': [
        {'category': 'preferences', 'text': '穏やかに過ごせた', 'evidence': '穏やかに過ごせた', 'subject': 'patient'},
        {'category': 'course', 'text': '穏やかに過ごせた', 'evidence': '穏やかに過ごせた', 'subject': 'patient'},
    ]}, body) == ['🩺 状態: 穏やかに過ごせた']


def test_an_aside_lists_three_rows_and_counts_the_rest():
    body = '合成看護師より。' + ''.join(f'長女さんは合成の用事{n}があるとのこと。' for n in range(1, 6))
    frame = _frame({'patient_context': [
        {'category': 'living', 'text': f'合成の用事{n}がある', 'evidence': f'長女さんは合成の用事{n}があるとのこと',
         'subject': 'family'} for n in range(1, 6)]}, body)
    assert post_summary_tiers.render_tiered(frame)[0] == [
        '👪 ご家族・ほかの方:\n　・長女さんは合成の用事1があるとのこと\n　・長女さんは合成の用事2があるとのこと\n'
        '　・長女さんは合成の用事3があるとのこと\n　・ほか2件']
    zone, = post_summary_tiers.tiers(frame)
    assert (len(zone.items), zone.more) == (post_summary_tiers.ASIDE_CAP, 2)


def test_each_medication_change_carries_its_sign_and_its_word():
    words = (('start', '開始'), ('stop', '中止'), ('increase', '増量'), ('decrease', '減量'), ('change', '変更'),
             ('continue', '継続'))
    body = ''.join(f'合成薬エーを{word}。' for _, word in words)
    assert _tiered({'meds': [{'name': '合成薬エー', 'action': action, 'status': 'current',
                              'evidence': f'合成薬エーを{word}'} for action, word in words]}, body) == [
        '💊 薬:\n　・＋ 合成薬エー[開始]\n　・－ 合成薬エー[中止]\n　・↑ 合成薬エー[増量]\n　・↓ 合成薬エー[減量]\n'
        '　・→ 合成薬エー[変更]\n　・合成薬エー']


def test_a_blood_pressure_pair_is_one_reading_with_both_quotes():
    frame = _frame({'vitals': {'sbp': 120, 'dbp': 70, 'bt': 36.5}}, '血圧は120/70、体温は36.5℃でした。')
    assert post_summary_tiers.render_tiered(frame)[0] == ['🌡 測定: 体温 36.5℃ ・ 血圧 120/70mmHg']
    zone, = post_summary_tiers.tiers(frame)
    pressure = next(item for item in zone.items if item.text.startswith('血圧'))
    assert len(pressure.rows[0].evidence_refs) == 2


def test_a_group_room_names_the_unconfirmed_subject_once_on_the_zone(tmp_path):
    body = '昼食は半分程度。'
    llm = {'patient_context': [{'category': 'nutrition', 'text': '昼食は半分程度。', 'evidence': '昼食は半分程度。'}]}
    (tmp_path / 'group').mkdir()
    (tmp_path / 'patient').mkdir()
    assert _lines(tmp_path / 'group', body, llm, project_type='group', tiered=True) == [
        '🩺 状態（対象未確認）: 昼食は半分程度。']
    assert _lines(tmp_path / 'patient', body, llm, project_type='patient', tiered=True) == ['🩺 状態: 昼食は半分程度。']


def test_an_unconfirmed_request_is_a_candidate_to_check_never_an_action(tmp_path):
    lines = _lines(tmp_path, '看護師へ連絡かもしれない。昨日転倒された。', {
        'events': ['fall'], 'requests': [{'to': '看護師', 'action': '連絡', 'unverified': True}]}, tiered=True)
    assert lines == ['🩺 状態: 転倒', '❔ 原文で確かめる 1件: 依頼候補 看護師へ連絡']
    assert not any(line.startswith('📌') for line in lines)


def test_a_detail_line_the_frame_cannot_hold_closes_its_zone(tmp_path):
    body = '薬は薬箱で保管している。昨日転倒された。'
    assert _lines(tmp_path, body, {'events': ['fall'], 'patient_context': [{
        'category': 'medication_management', 'text': '薬は薬箱で保管している。', 'subject': 'patient',
        'evidence': '薬は薬箱で保管している。',
        'details': [{'key': 'storage_place', 'value': '薬箱', 'evidence': '薬は薬箱で保管している。'}]}]},
        tiered=True) == ['💊 薬:\n　・薬は薬箱で保管している。\n　・服薬管理（保管場所）: 「薬箱」', '🩺 状態: 転倒']
    frame = _frame({'symptoms': [{'text': '咳', 'evidence': '咳がある'}]}, '咳がある。')
    assert post_summary_tiers.render_tiered(frame, carried={'measurements': ['閾値超過の測定値: SpO2 88']})[0] == [
        '🌡 測定: 閾値超過の測定値: SpO2 88', '🩺 状態: 咳']


def test_points_stand_in_only_for_a_missing_summary_and_repeat_once(tmp_path):
    (tmp_path / 'summary').mkdir()
    (tmp_path / 'points').mkdir()
    content = {'points': ['合成要点', '別の要点', '合成要点'], 'vitals': {'bt': 37.1}}
    assert _lines(tmp_path / 'points', '体温は37.1℃', content, tiered=True) == [
        '要点: 合成要点 / 別の要点', '🌡 測定: 体温 37.1℃']
    assert _lines(tmp_path / 'summary', '体温は37.1℃', {**content, 'summary': '合成の概要'}, tiered=True) == [
        '合成の概要', '🌡 測定: 体温 37.1℃']


def test_a_summary_that_itself_starts_with_the_points_heading_is_not_dropped(tmp_path):
    body = '合成です。咳があります。'
    llm = {'summary': '要点: 咳', 'symptoms': [{'text': '咳', 'evidence': '咳があります'}]}
    lines = _lines(tmp_path, body, llm, tiered=True, clarity=True)
    assert lines[0] == '要点: 咳'
    assert any(line.startswith('🩺 状態') and '咳' in line for line in lines)


def test_the_same_post_keeps_layout_9_wording_and_uses_clarity_wording_on_layout_11(tmp_path):
    body = '合成です。受診かもしれません。'
    llm = {'event_records': [{'kind': 'exam', 'evidence': '受診かもしれません', 'unverified': True}]}
    (tmp_path / 'nine').mkdir()
    (tmp_path / 'eleven').mkdir()
    assert _lines(tmp_path / 'nine', body, llm, tiered=True) == ['❔ 原文で確かめる 1件: 受診/検査']
    assert _lines(tmp_path / 'eleven', body, llm, tiered=True, clarity=True) == [
        '🔎 本文で確認が必要 1件: 受診/検査']


def test_clarity_points_drop_only_items_the_zones_already_read(tmp_path):
    body = '合成です。薬剤師へ残薬を確認してください。'
    llm = {'points': ['残薬を確認', '食事の確認'],
           'requests': [{'to': '薬剤師', 'kind': 'request', 'action': '残薬を確認',
                         'evidence': '残薬を確認してください'}]}
    assert _lines(tmp_path, body, llm, tiered=True, clarity=True) == [
        '要点: 食事の確認', '📌 薬剤師へ残薬を確認']


def test_a_post_without_rows_or_over_the_line_budget_keeps_its_legacy_lines(tmp_path):
    assert _lines(tmp_path, '合成の本文', {'summary': '合成の概要', 'points': ['合成要点']}, tiered=True) == [
        '合成の概要', '要点: 合成要点']
    frame = _frame({'symptoms': [{'text': '咳', 'evidence': '咳がある'}]}, '咳がある。')
    assert post_summary_tiers.render_tiered(frame, ['合成の概要' * 3], max_chars=10)[0] == ['legacy']
    assert post_summary_tiers.render_tiered(frame, max_chars=10)[0] == ['🩺 状態: 咳']


def test_a_relayed_request_medication_change_and_reading_keep_their_zone():
    body = ('主治医より残薬を確認してほしいとのことです。合成薬ビーは中止になったとのことです。'
            '体温は37.2℃。咳が出ているとのこと。')
    assert _tiered({
        'requests': [{'to': '薬剤師', 'kind': 'request', 'action': '残薬を確認',
                      'evidence': '主治医より残薬を確認してほしいとのことです'}],
        'meds': [{'name': '合成薬ビー', 'action': 'stop', 'status': 'current',
                  'evidence': '合成薬ビーは中止になったとのことです'}],
        'vitals': {'bt': 37.2},
        'symptoms': [{'text': '咳', 'evidence': '咳が出ているとのこと'}]}, body) == [
        '📌 薬剤師へ残薬を確認', '💊 薬: － 合成薬ビー[中止]（伝聞）', '🌡 測定: 体温 37.2℃', '🗣 伝聞: 咳']


def test_screen_zones_point_at_the_source_in_utf16_offsets():
    import local_chat_view
    body = '🙂合成の看護師です。咳がある。体温は37.1℃。'
    frame = _frame({'symptoms': [{'text': '咳', 'evidence': '咳がある'}], 'vitals': {'bt': 37.1}}, body)
    _, zones = post_summary_tiers.render_tiered(frame, carried={'measurements': ['閾値超過の測定値: 合成']})
    records = local_chat_view._summary_zones(zones, body)
    assert [(zone['key'], zone['label'], zone['more']) for zone in records] == [
        ('measurements', '🌡 測定', 0), ('condition', '🩺 状態', 0)]
    cough = records[1]['items'][0]
    # the emoji before the quote is two UTF-16 units, as in the browser's string
    start, end = cough['spans'][0]
    assert (cough['text'], body.encode('utf-16-le')[start * 2:end * 2].decode('utf-16-le')) == ('咳', '咳がある')
    assert [item['spans'] for item in records[0]['items']][-1] == []      # a carried line quotes nothing
    # a body that no longer holds the quote at that place gets no highlight
    assert local_chat_view._summary_zones(zones, '別の本文')[1]['items'][0]['spans'] == []


def test_screen_zones_use_the_filtered_point_headline(tmp_path):
    store = ledger.Ledger(str(tmp_path / 'ledger.db'))
    try:
        body = '合成です。薬剤師へ残薬を確認してください。'
        llm = {'points': ['残薬を確認', '食事の確認'],
               'requests': [{'to': '薬剤師', 'kind': 'request', 'action': '残薬を確認',
                             'evidence': '残薬を確認してください'}]}
        with store.db:
            store.db.execute("INSERT INTO messages(message_id,project_id,body_state,content_hash,body_text) "
                             "VALUES(1,1,'full','synthetic-hash',?)", (body,))
        store.artifact_add('extract_llm', json.dumps(llm), project_id=1, message_id=1,
                           meta={'hash': 'synthetic-hash', VERSION_KEY: CURRENT_VERSION})
        lines, _, zones = structured_view.tiered_summary(store.db, 1, clarity=True)
        assert lines[0] == '要点: 食事の確認'
        headline = next(zone for zone in zones if zone.key == 'headline')
        assert [item.text for item in headline.items] == ['要点: 食事の確認']
    finally:
        store.close()


def test_dosing_times_are_drawn_only_when_every_written_word_is_a_known_time():
    written = {'朝夕食後': ' 朝●昼○夕●寝○', '毎食後': ' 朝●昼●夕●寝○', '夕食後と眠前': ' 朝○昼○夕●寝●',
               '1日1回朝食後': ' 朝●昼○夕○寝○', '就寝前': ' 朝○昼○夕○寝●',
               # a count without times, a word the reader cannot place, clock times: no marks
               '1日3回': '', '朝のみ': '', '8時と20時': ''}
    body = ''.join(f'合成薬{index}を{text}で継続。' for index, text in enumerate(written))
    meds = [{'name': f'合成薬{index}', 'action': 'none', 'status': 'current', 'freq': text,
             'evidence': f'合成薬{index}を{text}で継続'} for index, text in enumerate(written)]
    assert _tiered({'meds': meds}, body) == ['💊 薬:\n' + '\n'.join(
        f'　・合成薬{index}（{text}）{marks}' for index, (text, marks) in enumerate(written.items()))]
    # a stopped or as-needed medication has no times to draw
    body = '合成薬エーの朝食後は中止。合成薬ビーを朝食後に頓用。'
    assert _tiered({'meds': [
        {'name': '合成薬エー', 'action': 'stop', 'status': 'current', 'timing': '朝食後', 'evidence': '合成薬エーの朝食後は中止'},
        {'name': '合成薬ビー', 'action': 'none', 'status': 'current', 'timing': '朝食後', 'prn': True,
         'evidence': '合成薬ビーを朝食後に頓用'}]}, body) == [
        '💊 薬:\n　・－ 合成薬エー[中止]（朝食後）\n　・合成薬ビー（朝食後・頓服）']


def test_a_planned_date_marks_its_weekday_only_when_the_weekday_is_written():
    body = '次回訪問は12/9（水）10時、採血予定です。12/11に訪問予定です。12/2（水）に訪問しました。'
    assert _tiered({'event_records': [
        {'kind': 'exam', 'subject': 'patient', 'status': 'planned', 'date_text': '12/9（水）10時',
         'evidence': '次回訪問は12/9（水）10時、採血予定'},
        {'kind': 'visit', 'subject': 'patient', 'status': 'planned', 'date_text': '12/11', 'evidence': '12/11に訪問予定'},
        {'kind': 'visit', 'subject': 'patient', 'status': 'current', 'date_text': '12/2（水）',
         'evidence': '12/2（水）に訪問しました'}]}, body) == [
        '📅 予定・出来事:\n　・訪問(12/11)(予定) ・ 訪問(12/2（水）)\n　・受診/検査(12/9（水）10時)(予定) ・・水・・・・']


def test_layout13_concise_wording_keeps_facts_and_layout11_wording(tmp_path):
    (tmp_path / 'old').mkdir()
    (tmp_path / 'new').mkdir()
    old = _lines(tmp_path / 'old', _BODY, _POST, tiered=True, clarity=True)
    concise = _lines(tmp_path / 'new', _BODY, _POST, tiered=True, clarity=True, concise=True)
    assert any(line.startswith('📅 予定・出来事') for line in old)
    assert any(line.startswith('👪 ご家族・ほかの方') for line in old)
    assert any(line.startswith('🔎 本文で確認が必要') and '(対象:家族)' in line for line in old)
    assert any(line.startswith('📅 予定/記録') for line in concise)
    assert any(line.startswith('👪 家族・他者') for line in concise)
    assert any(line.startswith('🔎 要確認 1件') and '(家族)' in line for line in concise)
    assert not any('本文で確認が必要' in line or '(対象:家族)' in line for line in concise)
    # values, dates, drug names, plans and hearsay marks survive the shorter labels
    assert any('体温 37.8℃' in line and '血圧 102/58mmHg' in line for line in concise)
    assert any('12/9（水）10時' in line for line in concise)
    assert any('合成薬エー 500mg[開始]' in line and '合成薬ビー[中止]' in line for line in concise)
    assert any(line.startswith('⏳') and '熱が38.5℃を超えたら' in line for line in concise)
    assert any(line.startswith('🗣 伝聞') and '夜間に2回起きてトイレに行ったとのこと' in line for line in concise)


def test_concise_label_only_aggregate_drops_the_filler_words():
    post = {'event_records': [
        {'kind': 'care', 'unverified': True, 'evidence': '介護かもしれない'},
        {'kind': 'exam', 'unverified': True, 'evidence': '受診かもしれない'},
        {'kind': 'visit', 'unverified': True, 'evidence': '訪問かもしれない'}]}
    frame = _frame(post, '合成です。介護かもしれない。受診かもしれない。訪問かもしれない。')
    _, zones = post_summary_tiers.render_tiered(frame, clarity=True, concise=True)
    zone = next(zone for zone in zones if zone.key == 'unverified')
    assert [item.text for item in zone.items] == ['ほか: 介護・受診/検査・訪問 3件']


def test_concise_legacy_prefixes_keep_their_facts_and_drop_filler():
    examples = {
        '薬剤候補（未確認）: 合成薬エー': '薬剤候補・未確認: 合成薬エー',
        '依頼候補（未確認）: 薬剤師へ確認': '依頼候補・未確認: 薬剤師へ確認',
        '急ぎの確認依頼（本人の緊急状態とは別）': '急ぎの確認依頼（緊急状態とは別）',
        '緊急度: 要確認（対象人物・時点の根拠を確認）': '緊急度: 要確認（対象・時点）',
        '緊急度: 要確認（対象人物・時点の根拠を確認。元の判定は高）': '緊急度: 要確認（対象・時点・元判定高）',
        '閾値超過の測定値: SpO2 88': '閾値超過: SpO2 88',
    }
    for before, after in examples.items():
        assert structured_view._concise_line(before) == after
    assert structured_view._concise_line('合成の概要') == '合成の概要'

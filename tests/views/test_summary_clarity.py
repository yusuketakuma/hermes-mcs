"""Synthetic contracts for the layout-10/11 summary clarity wording: the check
section's label and parting line, counted label-only rows, duplicate suppression,
and 要点 deduplication. Fully synthetic fixtures only."""
import post_summary
import post_summary_tiers
from post_summary_tiers import SUMMARY_RULE


def _frame(llm, body, **kwargs):
    return post_summary.post_summary_from_documents({}, llm, body=body, legacy_lines=['legacy'], **kwargs)


def _tiered(llm, body, **kwargs):
    return post_summary_tiers.render_tiered(_frame(llm, body), clarity=True, **kwargs)[0]


def _unverified_zone(llm, body, **kwargs):
    _, zones = post_summary_tiers.render_tiered(_frame(llm, body), clarity=True, **kwargs)
    return next((zone for zone in zones if zone.key == 'unverified'), None)


_BODY = ('合成の看護師です。本日14時に訪問しました。体温37.8℃。'
         '昨夜から咳があります。頭痛はありません。12/10に受診予定です。'
         '薬剤師さんへ：一包化の確認をお願いします。')


def _post(**overrides):
    post = {
        'summary': '合成の記録です',
        'symptoms': [{'text': '咳', 'evidence': '昨夜から咳があります'}],
    }
    post.update(overrides)
    return post


def test_verbatim_symptom_candidate_is_never_promoted_at_read_time():
    lines = _tiered({'symptoms': [{'text': '咳', 'evidence': '昨夜から咳があります', 'unverified': True}]}, _BODY)
    assert any('本文で確認が必要' in line and '咳' in line for line in lines)
    assert not any('状態' in line and '咳' in line for line in lines)


def test_generator_shaped_key_omission_is_never_promoted():
    # validator key deletion and model omission have the same stored shape; neither is re-judged here
    lines = _tiered({'symptoms': [
        {'text': '発熱', 'evidence': '発熱しないか心配しています', 'unverified': True}]},
        '合成です。発熱しないか心配しています。')
    assert any('本文で確認が必要' in line for line in lines)
    assert not any('発熱なし' in line for line in lines)


def test_generator_shown_unknown_event_state_is_never_promoted():
    lines = _tiered({'event_records': [
        {'kind': 'discharge', 'status': 'unknown', 'negated': None,
         'evidence': 'ご本人は本日退院しました。上記の記載は誤りです', 'unverified': True}]},
        '合成です。ご本人は本日退院しました。上記の記載は誤りです。')
    assert any('本文で確認が必要' in line for line in lines)
    assert not any(line.startswith('📅') and '退院' in line for line in lines)


def test_verbatim_event_candidate_is_never_promoted_at_read_time():
    lines = _tiered({'event_records': [
        {'kind': 'visit', 'date_text': '本日14時', 'evidence': '本日14時に訪問しました', 'unverified': True}]}, _BODY)
    assert any('本文で確認が必要' in line for line in lines)


def test_rule_line_parts_confirmed_output_from_check_zone():
    post = _post()
    post['symptoms'].append({'text': 'めまい', 'evidence': '昨夜から咳があります', 'unverified': True})
    lines = _tiered(post, _BODY)
    assert SUMMARY_RULE in lines
    rule = lines.index(SUMMARY_RULE)
    assert any('本文で確認が必要' in line for line in lines[rule + 1:])
    assert not any('本文で確認が必要' in line for line in lines[:rule])


def test_no_rule_line_without_check_zone():
    lines = _tiered(_post(), _BODY)
    assert SUMMARY_RULE not in lines


def test_no_rule_line_or_clarity_label_without_clarity():
    post = _post()
    post['symptoms'].append({'text': 'めまい', 'evidence': '昨夜から咳があります', 'unverified': True})
    lines, _ = post_summary_tiers.render_tiered(_frame(post, _BODY), clarity=False)
    assert SUMMARY_RULE not in lines
    assert any('原文で確かめる' in line for line in lines)
    assert not any('本文で確認が必要' in line for line in lines)


def test_candidate_same_kind_time_subject_and_polarity_as_confirmed_line_drops_out():
    post = {'symptoms': [
        {'text': '咳', 'evidence': '昨夜から咳があります'},
        {'text': '咳', 'evidence': '昨夜から咳があります', 'unverified': True, 'subject': 'patient'}]}
    assert _unverified_zone(post, _BODY) is None


def test_candidate_with_another_time_stays_in_the_check_zone():
    post = {'symptoms': [
        {'text': '咳', 'evidence': '昨夜から咳があります', 'onset': '本日'},
        {'text': '咳', 'evidence': '昨夜から咳があります', 'onset': '昨日', 'unverified': True}]}
    zone = _unverified_zone(post, _BODY)
    assert zone is not None and any('咳' in item.text for item in zone.items)


def test_exactly_duplicated_candidates_do_not_count_when_hidden():
    post = {'symptoms': [
        {'text': '咳', 'evidence': '昨夜から咳があります'},
        {'text': '咳', 'evidence': '昨夜から咳があります', 'unverified': True},
        {'text': 'めまい', 'evidence': 'めまいがあります', 'unverified': True}]}
    zone = _unverified_zone(post, '合成です。昨夜から咳があります。めまいがあります。')
    assert zone is not None
    assert zone.label.startswith('🔎 本文で確認が必要 1件')
    assert [item.text for item in zone.items] == ['めまい']


def test_request_candidate_is_never_suppressed_by_a_confirmed_event():
    body = '合成です。訪問しました。ケアマネへ訪問日の変更をお願いします。'
    post = {'event_records': [{'kind': 'visit', 'evidence': '訪問しました'}],
            'requests': [{'to': 'ケアマネ', 'kind': 'request', 'action': '訪問日の変更',
                          'evidence': '訪問日の変更をお願いします', 'unverified': True}]}
    zone = _unverified_zone(post, body)
    assert zone is not None and any('訪問日の変更' in item.text for item in zone.items)


def test_label_only_rows_close_the_check_listing_as_one_counted_line():
    post = {'symptoms': [{'text': 'めまい', 'evidence': '昨夜から咳があります', 'unverified': True}],
            'event_records': [
                {'kind': 'care', 'status': 'planned', 'evidence': '12/10に受診予定です', 'unverified': True},
                {'kind': 'exam', 'evidence': '昨夜から咳があります', 'unverified': True}]}
    zone = _unverified_zone(post, _BODY)
    assert zone is not None
    assert zone.label.startswith('🔎 本文で確認が必要 3件')
    assert [item.text for item in zone.items] == ['めまい', '介護(予定)', '受診/検査']


def test_aggregation_reserve_slot_keeps_hidden_count_and_total_count_aligned():
    events = [{'kind': kind, 'evidence': '昨夜から咳があります', 'unverified': True}
              for kind in ('exam', 'visit', 'care')]
    symptoms = [{'text': f'症状{n}', 'evidence': '昨夜から咳があります', 'unverified': True} for n in range(4)]
    zone = _unverified_zone({'symptoms': symptoms, 'event_records': events}, _BODY)
    assert zone.label.startswith('🔎 本文で確認が必要 7件')
    assert [item.text for item in zone.items] == ['症状0', '症状1', 'ほか: 介護・受診/検査・訪問の記載 3件']
    assert zone.more == 2


def test_label_only_rows_also_consolidate_in_the_others_zone():
    body = '合成です。長女が受診したそうです。長女の介護の話です。'
    frame = _frame({'event_records': [
        {'kind': 'exam', 'subject': 'family', 'evidence': '長女が受診したそうです'},
        {'kind': 'care', 'subject': 'family', 'evidence': '長女の介護の話です'}]}, body)
    _, zones = post_summary_tiers.render_tiered(frame, clarity=True)
    zone = next(zone for zone in zones if zone.key == 'others')
    assert [item.text for item in zone.items] == ['ほか: 介護・受診/検査の記載 2件']


def test_status_marked_bare_events_do_not_hide_detailed_rows_under_the_cap():
    post = {'event_records': [
        {'kind': 'visit', 'status': 'planned', 'evidence': '昨夜から咳があります', 'unverified': True},
        {'kind': 'exam', 'status': 'planned', 'evidence': '昨夜から咳があります', 'unverified': True},
        {'kind': 'care', 'status': 'planned', 'evidence': '昨夜から咳があります', 'unverified': True},
        {'kind': 'discharge', 'date_text': '本日', 'evidence': '昨夜から咳があります', 'unverified': True}]}
    zone = _unverified_zone(post, _BODY)
    assert zone is not None
    assert zone.items[0].text == '退院(本日)'
    assert [item.text for item in zone.items[1:]] == ['訪問(予定)', '受診/検査(予定)']
    assert zone.more == 1


def test_point_matching_does_not_stop_inside_a_number():
    body = '合成です。体温は37.8℃です。'
    lines = _headline_lines({'vitals': {'bt': 37.8}}, body, ['体温37'])
    assert lines[0] == '要点: 体温37'


def test_point_dates_keep_their_slash_in_duplicate_matching():
    body = '合成です。12/3に訪問予定です。'
    lines = _headline_lines({'event_records': [
        {'kind': 'visit', 'status': 'planned', 'date_text': '12/3', 'evidence': '12/3に訪問予定です'}]},
        body, ['訪問 1/23'])
    assert lines[0] == '要点: 訪問 1/23'


def test_fraction_dose_is_not_covered_by_a_whole_tablet_count():
    body = '合成です。薬剤師へ合成薬エーを12錠調剤してください。'
    lines = _headline_lines({'requests': [
        {'to': '薬剤師', 'kind': 'request', 'action': '合成薬エーを12錠調剤',
         'evidence': '合成薬エーを12錠調剤してください'}]}, body, ['1/2錠'])
    assert lines[0] == '要点: 1/2錠'


def test_numeric_point_matching_checks_the_left_boundary():
    body = '合成です。薬剤師へ合成薬エーを12錠調剤してください。'
    lines = _headline_lines({'requests': [
        {'to': '薬剤師', 'kind': 'request', 'action': '合成薬エーを12錠調剤',
         'evidence': '合成薬エーを12錠調剤してください'}]}, body, ['2錠'])
    assert lines[0] == '要点: 2錠'


def test_exact_point_ending_in_digits_is_covered():
    body = '合成です。薬剤師へ連絡先を確認: 1234。'
    lines = _headline_lines({'requests': [
        {'to': '薬剤師', 'kind': 'request', 'action': '連絡先を確認: 1234',
         'evidence': '連絡先を確認: 1234'}]}, body, ['連絡先を確認: 1234'])
    assert not any(line.startswith('要点:') for line in lines)


def test_same_fraction_dose_is_covered():
    body = '合成です。薬剤師へ合成薬エーを1/2錠調剤してください。'
    lines = _headline_lines({'requests': [
        {'to': '薬剤師', 'kind': 'request', 'action': '合成薬エーを1/2錠調剤',
         'evidence': '合成薬エーを1/2錠調剤してください'}]}, body, ['1/2錠'])
    assert not any(line.startswith('要点:') for line in lines)


def _headline_lines(llm, body, points, clarity=True):
    headline = ['要点: ' + ' / '.join(points)]
    return post_summary_tiers.render_tiered(_frame(llm, body), headline, clarity=clarity)[0]


def test_point_items_read_in_zones_drop_out_but_unlisted_items_stay():
    body = '合成です。薬剤師へ残薬を確認してください。'
    lines = _headline_lines({'requests': [
        {'to': '薬剤師', 'kind': 'request', 'action': '残薬を確認', 'evidence': '残薬を確認してください'}]},
        body, ['残薬を確認', '食事の確認'])
    assert lines[0] == '要点: 食事の確認'
    assert any(line.startswith('📌') and '残薬を確認' in line for line in lines)


def test_point_item_stays_when_the_zone_row_is_negated():
    body = '合成です。発熱はありません。'
    lines = _headline_lines({'symptoms': [
        {'text': '発熱', 'evidence': '発熱はありません', 'negated': True}]}, body, ['発熱'])
    assert lines[0] == '要点: 発熱'


def test_point_item_stays_when_the_subject_does_not_match():
    body = '合成です。頭痛があります。'
    lines = _headline_lines({'symptoms': [
        {'text': '頭痛', 'evidence': '頭痛があります', 'subject': 'patient'}]}, body, ['長女の頭痛'])
    assert lines[0] == '要点: 長女の頭痛'


def test_point_line_disappears_when_every_item_is_read_in_zones():
    body = '合成です。発熱はありません。薬剤師へ残薬を確認してください。'
    lines = _headline_lines({
        'symptoms': [{'text': '発熱', 'evidence': '発熱はありません', 'negated': True}],
        'requests': [{'to': '薬剤師', 'kind': 'request', 'action': '残薬を確認',
                      'evidence': '残薬を確認してください'}]}, body, ['発熱なし', '残薬を確認'])
    assert not any(line.startswith('要点:') for line in lines)
    assert lines[0].startswith('📌')


def test_point_headline_is_untouched_without_clarity():
    body = '合成です。薬剤師へ残薬を確認してください。'
    lines = _headline_lines({'requests': [
        {'to': '薬剤師', 'kind': 'request', 'action': '残薬を確認', 'evidence': '残薬を確認してください'}]},
        body, ['残薬を確認'], clarity=False)
    assert lines[0] == '要点: 残薬を確認'


def _padded_post(pad):
    filler = 'あ' * pad
    return {'symptoms': [
        {'text': '咳', 'evidence': '昨夜から咳があります'},
        {'text': 'めまい' + filler, 'evidence': '昨夜から咳があります', 'unverified': True}]}


def test_over_budget_still_falls_back_to_legacy_with_rule_line():
    # the rule line counts toward the same 1000 budget: over it, the post keeps legacy lines
    lines, zones = post_summary_tiers.render_tiered(_frame(_padded_post(990), _BODY), clarity=True, max_chars=1000)
    assert zones == ()
    assert lines == ['legacy']


def test_within_budget_keeps_tiered_with_rule_line():
    lines, zones = post_summary_tiers.render_tiered(_frame(_padded_post(10), _BODY), clarity=True, max_chars=1000)
    assert zones != ()
    assert SUMMARY_RULE in lines


def test_negation_mismatch_candidate_survives_next_to_confirmed_negation():
    post = {'symptoms': [
        {'text': '発熱', 'evidence': '発熱はありません', 'negated': True},
        {'text': '発熱', 'unverified': True}]}
    lines = _tiered(post, '合成です。発熱はありません。')
    assert any('発熱なし' in line for line in lines)
    assert any('本文で確認が必要' in line for line in lines)


def test_summary_rule_never_collides_with_structural_section_split():
    # notify_parts.py partitions the card body on the first SECTION_RULE line and
    # adapters/lineworks/cards.py matches that exact line: the in-summary parting
    # line must be a different string, and the original body must stay whole on its side
    import notify_render  # noqa: PLC0415
    assert SUMMARY_RULE != notify_render.SECTION_RULE
    post = _post()
    post['symptoms'].append({'text': 'めまい', 'evidence': '昨夜から咳があります', 'unverified': True})
    lines = _tiered(post, _BODY)
    assert SUMMARY_RULE in lines
    assert notify_render.SECTION_RULE not in lines
    original = 'ここから原文です。昨夜から咳があります。頭痛はありません。'
    body = '\n'.join(lines) + '\n' + notify_render.SECTION_RULE + '\n' + original
    header, divider, original_side = body.partition('\n' + notify_render.SECTION_RULE + '\n')
    assert divider
    assert original_side == original
    assert SUMMARY_RULE in header
    assert '本文で確認が必要' in header
    structural = [line for line in body.split('\n') if line == notify_render.SECTION_RULE]
    assert len(structural) == 1


def test_longer_points_and_aside_rows_never_drop_out():
    body = '合成です。痛みがあります。薬剤師へ残薬を確認してください。めまいかもしれません。'
    llm = {'symptoms': [
        {'text': '痛み', 'evidence': '痛みがあります'},
        {'text': 'めまい', 'evidence': 'めまいかもしれません', 'unverified': True}],
        'requests': [{'to': '薬剤師', 'kind': 'request', 'action': '残薬を確認',
                      'evidence': '残薬を確認してください'}]}
    lines = _headline_lines(llm, body, ['痛み止めを増量', '残薬を確認し医師へ報告', 'めまいで転倒し救急搬送'])
    assert lines[0] == '要点: 痛み止めを増量 / 残薬を確認し医師へ報告 / めまいで転倒し救急搬送'


def test_screen_zone_total_counts_items_before_consolidation():
    body = '合成です。受診かもしれません。介護かもしれません。訪問かもしれません。'
    frame = _frame({'event_records': [
        {'kind': 'exam', 'evidence': '受診かもしれません', 'unverified': True},
        {'kind': 'care', 'evidence': '介護かもしれません', 'unverified': True},
        {'kind': 'visit', 'evidence': '訪問かもしれません', 'unverified': True}]}, body)
    _, zones = post_summary_tiers.render_tiered(frame, clarity=True)
    zone = next(zone for zone in zones if zone.key == 'unverified')
    assert len(zone.items) == 1 and zone.total == 3
    import local_chat_view  # noqa: PLC0415
    record = next(row for row in local_chat_view._summary_zones(zones, body) if row['key'] == 'unverified')
    assert len(record['items']) == 1 and record['total'] == 3

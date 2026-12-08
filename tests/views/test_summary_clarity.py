"""Synthetic contracts for the layout-10/11 summary clarity wording: read-time
re-verification of candidate rows, the ❔ zone cleanup and the rule line parting
it from the confirmed output. Fully synthetic fixtures only."""
import post_summary
import post_summary_tiers
from post_summary_tiers import SUMMARY_RULE


def _frame(llm, body, **kwargs):
    return post_summary.post_summary_from_documents({}, llm, body=body, legacy_lines=['legacy'], **kwargs)


def _tiered(llm, body, **kwargs):
    return post_summary_tiers.render_tiered(_frame(llm, body, clarity=kwargs.pop('clarity', True)), clarity=True, **kwargs)[0]


def _unverified_zone(llm, body, **kwargs):
    _, zones = post_summary_tiers.render_tiered(_frame(llm, body, clarity=True), clarity=True, **kwargs)
    return next((zone for zone in zones if zone.key == 'unverified'), None)


_BODY = ('合成の看護師です。本日14時に訪問しました。体温37.8℃。'
         '昨夜から咳があります。頭痛はありません。12/10に受診予定です。'
         '薬剤師さんへ：一包化の確認をお願いします。')


def _post(**overrides):
    post = {
        'summary': '合成の記録です',
        'symptoms': [{'text': '咳', 'evidence': '昨夜から咳があります', 'unverified': True}],
    }
    post.update(overrides)
    return post


def test_verbatim_symptom_with_clear_assertion_confirms():
    lines = _tiered(_post(), _BODY)
    assert any('咳' in line and '状態' in line for line in lines)
    assert not any('本文で確認が必要' in line for line in lines)


def test_same_row_stays_candidate_without_clarity():
    frame = _frame(_post(), _BODY, clarity=False)
    lines, _ = post_summary_tiers.render_tiered(frame, clarity=True)
    assert any('本文で確認が必要' in line for line in lines)


def test_negated_symptom_confirms_with_negation_shown():
    post = _post(symptoms=[{'text': '頭痛', 'evidence': '頭痛はありません', 'unverified': True}])
    lines = _tiered(post, _BODY)
    assert any('頭痛なし' in line for line in lines)
    assert not any('本文で確認が必要' in line for line in lines)


def test_surface_outside_evidence_stays_candidate():
    post = _post(symptoms=[{'text': 'めまい', 'evidence': '昨夜から咳があります', 'unverified': True}])
    assert any('本文で確認が必要' in line for line in _tiered(post, _BODY))


def test_missing_evidence_stays_candidate():
    post = _post(symptoms=[{'text': '咳', 'unverified': True}])
    assert any('本文で確認が必要' in line for line in _tiered(post, _BODY))


def test_uncertain_wording_never_resolves():
    body = '合成です。咳があるかもしれません。'
    item = {'text': '咳', 'evidence': '咳があるかもしれません', 'unverified': True}
    assert post_summary._recheck(item, body, '咳', 'patient') is None


def test_subject_mismatch_never_resolves():
    body = '合成です。長女が咳がありますと言っていました。'
    item = {'text': '咳', 'evidence': '長女が咳があります', 'subject': 'patient', 'unverified': True}
    assert post_summary._recheck(item, body, '咳', 'patient') is None


def test_definite_family_scope_matching_row_subject_resolves():
    body = '合成です。長女が咳がありますと言っていました。'
    item = {'text': '咳', 'evidence': '長女が咳があります', 'unverified': True}
    resolved = post_summary._recheck(item, body, '咳', 'family')
    assert resolved is not None and resolved[1] is False


def test_stored_period_mismatch_stays_candidate():
    post = _post(symptoms=[{'text': '咳', 'evidence': '昨夜から咳があります', 'status': 'planned', 'unverified': True}])
    assert any('本文で確認が必要' in line for line in _tiered(post, _BODY))


def test_completed_visit_event_confirms():
    post = _post(symptoms=[], event_records=[
        {'kind': 'visit', 'date_text': '本日14時', 'evidence': '本日14時に訪問しました', 'unverified': True}])
    lines = _tiered(post, _BODY)
    assert not any('本文で確認が必要' in line for line in lines)


def test_label_only_event_stays_candidate():
    post = _post(symptoms=[], event_records=[
        {'kind': 'care', 'evidence': '12/10に受診予定です', 'unverified': True}])
    assert any('本文で確認が必要' in line for line in _tiered(post, _BODY))


def test_verbatim_request_stays_candidate_even_when_fully_written():
    # requests are outside read-time re-verification: the validator's reasons
    # (foreign target, wording mismatch, adjacent cancellation, condition/due
    # mismatch) cannot be re-judged from the surface alone
    post = _post(symptoms=[], requests=[
        {'to': '薬剤師', 'kind': 'request', 'action': '一包化の確認',
         'evidence': '一包化の確認をお願いします', 'unverified': True}])
    lines = _tiered(post, _BODY)
    assert any('本文で確認が必要' in line for line in lines)


def test_rule_line_parts_confirmed_output_from_check_zone():
    post = _post()  # one confirming symptom; add a staying candidate
    post['symptoms'].append({'text': 'めまい', 'evidence': '昨夜から咳があります', 'unverified': True})
    lines = _tiered(post, _BODY)
    assert SUMMARY_RULE in lines
    rule = lines.index(SUMMARY_RULE)
    assert any('本文で確認が必要' in line for line in lines[rule + 1:])
    assert not any('本文で確認が必要' in line for line in lines[:rule])


def test_no_rule_line_without_check_zone():
    lines = _tiered(_post(), _BODY)
    assert SUMMARY_RULE not in lines


def test_no_rule_line_without_clarity():
    post = _post()
    post['symptoms'].append({'text': 'めまい', 'evidence': '昨夜から咳があります', 'unverified': True})
    frame = _frame(post, _BODY, clarity=False)
    lines, _ = post_summary_tiers.render_tiered(frame, clarity=False)
    assert SUMMARY_RULE not in lines
    assert any('原文で確かめる' in line for line in lines)
    assert not any('本文で確認が必要' in line for line in lines)


def test_candidate_contained_in_confirmed_line_drops_out():
    # the confirmed row shows the same wording; the candidate repeat adds nothing to check
    post = _post(symptoms=[
        {'text': '咳', 'evidence': '昨夜から咳があります'},
        {'text': '咳', 'evidence': '昨夜から咳があります', 'unverified': True, 'subject': 'patient'}])
    zone = _unverified_zone(post, _BODY)
    assert zone is None


def test_label_only_rows_close_the_check_listing_as_one_counted_line():
    post = _post(symptoms=[
        {'text': 'めまい', 'evidence': '昨夜から咳があります', 'unverified': True}],
        event_records=[
            {'kind': 'care', 'status': 'planned', 'evidence': '12/10に受診予定です', 'unverified': True},
            {'kind': 'exam', 'evidence': '昨夜から咳があります', 'unverified': True}])
    zone = _unverified_zone(post, _BODY)
    assert zone is not None
    assert zone.label.startswith('🔎 本文で確認が必要 3件')
    assert [item.text for item in zone.items] == ['めまい', 'ほか: 介護・受診の記載 2件']
    assert len(zone.items[-1].rows) == 2


def test_label_only_rows_also_consolidate_in_the_others_zone():
    body = '合成です。長女が受診したそうです。長女の介護の話です。'
    frame = _frame({'event_records': [
        {'kind': 'exam', 'subject': 'family', 'evidence': '長女が受診したそうです'},
        {'kind': 'care', 'subject': 'family', 'evidence': '長女の介護の話です'}]}, body, clarity=True)
    _, zones = post_summary_tiers.render_tiered(frame, clarity=True)
    zone = next(zone for zone in zones if zone.key == 'others')
    assert [item.text for item in zone.items] == ['ほか: 介護・受診の記載 2件']


def _headline_lines(llm, body, points, clarity=True):
    frame = _frame(llm, body, clarity=clarity)
    headline = ['要点: ' + ' / '.join(points)]
    return post_summary_tiers.render_tiered(frame, headline, clarity=clarity)[0]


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
    return _post(symptoms=[
        {'text': '咳', 'evidence': '昨夜から咳があります'},
        {'text': 'めまい' + filler, 'evidence': '昨夜から咳があります', 'unverified': True}])


def test_over_budget_still_falls_back_to_legacy_with_rule_line():
    # the rule line counts toward the same 1000 budget: over it, the post keeps legacy lines
    lines, zones = post_summary_tiers.render_tiered(
        _frame(_padded_post(990), _BODY, clarity=True), clarity=True, max_chars=1000)
    assert zones == ()
    assert lines == ['legacy']


def test_within_budget_keeps_tiered_with_rule_line():
    lines, zones = post_summary_tiers.render_tiered(
        _frame(_padded_post(10), _BODY, clarity=True), clarity=True, max_chars=1000)
    assert zones != ()
    assert SUMMARY_RULE in lines


def test_negation_mismatch_candidate_survives_next_to_confirmed_negation():
    # candidate 発熱 (not negated) inside confirmed 発熱なし is a contradiction cue, never suppressed
    post = _post(symptoms=[
        {'text': '発熱', 'evidence': '発熱はありません', 'negated': True},
        {'text': '発熱', 'unverified': True}])
    lines = _tiered(post, _BODY)
    assert any('発熱なし' in line for line in lines)
    assert any('本文で確認が必要' in line for line in lines)


def test_summary_rule_never_collides_with_structural_section_split():
    # notify_parts.py partitions the card body on the first SECTION_RULE line and
    # adapters/lineworks/cards.py matches that exact line: the in-summary parting
    # line must be a different string, and the original body must stay whole on its side
    import notify_render  # noqa: PLC0415
    assert SUMMARY_RULE != notify_render.SECTION_RULE
    lines = _tiered(_post(), _BODY)  # confirming symptom only; add a staying candidate for the parting line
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

"""完全合成の予定欄について、世代ごとの範囲判定を固定する。"""
import clinical_scope


def _axes(body, surface, version):
    start = body.index(surface)
    return clinical_scope.source_axes(body, start, start + len(surface), axis_version=version)


def test_value_carrying_planned_field_does_not_mark_the_next_line_in_gen12():
    body = '次回の訪問診療予定日：12/10\n体温は36.5℃です。'
    assert _axes(body, '体温', 11) == ('patient', 'planned')
    assert _axes(body, '体温', 12) == ('patient', 'current')


def test_value_carrying_planned_field_does_not_mark_a_later_same_line_field_in_gen12():
    body = '次回の訪問診療予定日：12/10、体温は36.5℃です。'
    assert _axes(body, '体温', 11) == ('patient', 'planned')
    assert _axes(body, '体温', 12) == ('patient', 'current')


def test_empty_planned_heading_still_marks_the_following_block_in_gen12():
    body = '次回の訪問診療予定日：\n12/10に受診します。'
    assert _axes(body, '受診', 12) == ('patient', 'planned')


def test_direct_next_planned_field_marks_its_own_value_in_gen12():
    body = '次回予定: 来週受診します。'
    assert _axes(body, '受診', 12) == ('patient', 'planned')


def test_bracketed_planned_heading_still_marks_the_following_block_in_gen12():
    body = '【予定】\n来週受診します。'
    assert _axes(body, '受診', 12) == ('patient', 'planned')


def test_target_modifier_planned_wording_stays_planned_in_gen12():
    body = '来週受診予定です。'
    assert _axes(body, '受診', 12) == ('patient', 'planned')


def test_later_planned_field_does_not_reach_back_in_gen12():
    body = '体温は36.5℃です。\n次回の訪問診療予定日：12/10'
    assert _axes(body, '体温', 12) == ('patient', 'current')


def test_current_wording_wins_over_a_prior_planned_field_in_gen12():
    body = '次回の訪問診療予定日：12/10\n現在、体温は36.5℃です。'
    assert _axes(body, '体温', 12) == ('patient', 'current')


def test_family_subject_is_unchanged_by_gen12_planned_scope():
    body = '【予定】\n母が来週受診します。'
    assert _axes(body, '受診', 11) == ('family', 'planned')
    assert _axes(body, '受診', 12) == ('family', 'planned')


def test_conditional_context_still_wins_in_gen12():
    body = '次回予定: もし来週受診したら連絡します。'
    assert _axes(body, '受診', 11)[1] == 'conditional'
    assert _axes(body, '受診', 12)[1] == 'conditional'


def test_time_ratio_and_url_colons_are_not_field_boundaries_in_gen12():
    for body in ('予定 10:30、体温は36.5℃です。',
                 '予定 1:2、体温は36.5℃です。',
                 '予定 http://example.invalid/、体温は36.5℃です。'):
        assert _axes(body, '体温', 12) == ('patient', 'planned')


def test_inline_enumeration_inside_a_planned_field_stays_planned_in_gen12():
    body = '今後の予定: 採血、点滴交換、家族面談'
    for surface in ('採血', '点滴交換', '家族面談'):
        assert _axes(body, surface, 12) == ('patient', 'planned')


def test_later_action_inside_a_planned_field_stays_planned_in_gen12():
    body = '処方変更予定: アムロジピン5mgへ増量、次回から開始'
    assert _axes(body, '次回から開始', 12) == ('patient', 'planned')


def test_bullet_continuation_of_a_planned_field_stays_planned_in_gen12():
    body = '今後の予定: 以下のとおり\n・採血\n・点滴交換'
    assert _axes(body, '採血', 12) == ('patient', 'planned')
    assert _axes(body, '点滴交換', 12) == ('patient', 'planned')


def test_indented_continuation_of_a_planned_field_stays_planned_in_gen12():
    body = '今後の予定: 採血\n　点滴交換'
    assert _axes(body, '点滴交換', 12) == ('patient', 'planned')


def test_same_line_labeled_field_still_ends_a_planned_field_in_gen12():
    body = '訪問予定: 12月15日、体温: 36.5度'
    assert _axes(body, '36.5度', 12) == ('patient', 'current')


def test_clinical_event_validation_accepts_the_axis_version_without_changing_default():
    import clinical_events

    body = '次回の訪問診療予定日：12/10\n本人は退院しました。'
    item = {'kind': 'discharge', 'subject': 'patient', 'status': 'current',
            'negated': False, 'evidence': '本人は退院しました。'}
    legacy = clinical_events.validate_record(item, body)
    gen11 = clinical_events.validate_record(item, body, axis_version=11)
    gen12 = clinical_events.validate_record(item, body, axis_version=12)
    assert legacy == gen11
    assert gen11['status'] == 'planned' and gen11['unverified'] is True
    assert gen12['status'] == 'current' and 'unverified' not in gen12


def test_planned_field_ends_after_a_bullet_continuation_in_gen12():
    body = '今後の予定: 以下のとおり\n・採血\n体温は36.5℃です。'
    assert _axes(body, '採血', 12) == ('patient', 'planned')
    assert _axes(body, '体温', 12) == ('patient', 'current')


def test_same_line_spaced_labelled_field_ends_a_planned_field_in_gen12():
    body = '訪問予定: 12月15日、血圧 測定値: 150/80mmHg'
    assert _axes(body, '150/80mmHg', 12) == ('patient', 'current')

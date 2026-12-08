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

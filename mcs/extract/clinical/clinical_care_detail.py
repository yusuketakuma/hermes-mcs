"""ケア詳細（介入・サービス・会議などの種別）が原文の同じ出来事に結び付くかを確かめる。"""
import re

from clinical_dates import written_day


# Optional care_detail.event_type values on event_records. The enumeration
# contract lives in docs/specs/care-intervention-events.md; legacy EVENT_KINDS
# stay unchanged and a record may carry at most one care_detail.
CARE_DETAIL_TYPES = (
    'intervention_start', 'intervention_pause', 'intervention_resume',
    'intervention_end', 'service_contract_start', 'pre_discharge_conference',
    'discharge_joint_guidance', 'care_team_conference', 'care_plan_change',
    'monitoring', 'care_need_certification_change', 'respite',
    'facility_entry', 'facility_exit', 'death', 'acp_discussion',
    'care_policy_change')

# Per-type source cues aggregated in the shared verification path: a
# care_detail claim is kept only when its own vocabulary appears inside the
# evidence quote (docs/specs/care-intervention-events.md §2). These are
# recall cues for meaning support; subject/polarity/status axes are still
# verified by the shared record path, and generic verbs without the type's
# distinctive noun (e.g. a bare 開始 for a meeting) do not qualify.
_SERVICE_HEAD = (r'(?:サービス|介護|支援|訪問看護|訪問介護|訪問|看護|'
                 r'リハビリ|ケア|介入)')
_SERVICE_CUE = _SERVICE_HEAD + r'(?:サービス|ステーション|事業所)?'
# Event nouns shared by the recall gap, the bind spine and instance counts.
_DETAIL_EVENT_NOUN = (
    r'開催|実施|話し合い|話合い|指導|面談|確認|表明|意向'
    r'|決定|変更|見直し|撤回|聴取')
# Words that can complete a care event. The gap between a service word and
# its transition verb may hold a date or adverb but never crosses a
# sentence end, an event-completing word or another action's object —
# 「訪問看護について資料作成を開始」 binds 開始 to the material work, not
# to the service, so the match stops before it.
_DETAIL_EVENT_WORD = (
    _DETAIL_EVENT_NOUN
    + r'|開始|スタート|始め|中断|休止|一時停止|おやすみ|お休み|再開'
    + r'|終了|終結|卒業|打ち切り|締結|結ぶ|結んだ|成立|契約開始'
    + r'|区分変更|更新|結果|修正|改訂|利用|入所|入居|退所|退去'
    + r'|説明|受け')
_DETAIL_OBJECT = r'[^\sをがはのにへとで、。，,;；！？!?\n]{2,}[をが]'
# A verb termination followed by a comma ends the act: 「…を訪問し、開始」
# makes the start a separate act, so the gap never borrows the predicate
# across the boundary. A comma after a date or particle (「9月1日、開始」)
# stays inside the same act.
_ACT_END = re.compile(r'(?:て|で|し|た|ました|する|します)(?=、)')
_GAP = (r'(?:(?!' + _DETAIL_EVENT_WORD + r'|' + _DETAIL_OBJECT
        + r'|(?:て|で|し|た|ました|する|します)(?=、)'
        + r')[^。！？!?\n]){0,20}')
CARE_DETAIL_CUES = {
    'intervention_start': re.compile(
        _SERVICE_CUE + r'(?:を|の|は)?' + _GAP + r'(?:開始|スタート|始め)'),
    'intervention_pause': re.compile(
        _SERVICE_CUE + r'(?:を|の|は)?' + _GAP
        + r'(?:中断|休止|一時停止|おやすみ|お休み)'),
    'intervention_resume': re.compile(
        _SERVICE_CUE + r'(?:を|の|は)?' + _GAP + r'再開'),
    'intervention_end': re.compile(
        _SERVICE_CUE + r'(?:を|の|は)?' + _GAP
        + r'(?:終了|終結|卒業|打ち切り)'),
    'service_contract_start': re.compile(
        r'契約(?:を|の|は)?' + _GAP
        + r'(?:開始|締結|結ぶ|結んだ|成立)'
        r'|契約(?:を|の|は)?し(?:ました|ている|する)|契約開始'),
    'pre_discharge_conference': re.compile(
        r'(?:退院前|退院に向けた)(?:の|に)?'
        r'(?:カンファレンス|会議|検討会|話し合い)|退院前カンファレンス'),
    'discharge_joint_guidance': re.compile(
        r'退院時共同指導|退院時の共同指導|退院に際しての共同指導'
        r'|退院前の共同指導'),
    'care_team_conference': re.compile(
        r'サービス担当者会議|担当者会議|ケア会議|検討会|担当者会'),
    'care_plan_change': re.compile(
        r'(?:ケアプラン|介護計画|計画|プラン)(?:の|を|は)?' + _GAP
        + r'(?:変更|見直し|修正|改訂)|計画変更'),
    'monitoring': re.compile(
        r'モニタリング|経過観察|フォローアップ|目標達成'
        r'|(?:計画|プラン)(?:の|を|は)?' + _GAP + r'見直し'),
    'care_need_certification_change': re.compile(
        r'(?:要介護|要支援|介護度|認定|区分)(?:の|が|を|は)?' + _GAP
        + r'(?:変更|区分変更|更新|結果|決定)'
        r'|認定(?:の|が|は)?' + _GAP + r'(?:変更|結果|更新|決定)'),
    'respite': re.compile(r'レスパイト|短期入所|ショートステイ|短期利用'),
    'facility_entry': re.compile(
        r'(?:施設|ホーム|サ高住|グループホーム|特養|老健)(?:へ|に|への)?' + _GAP
        + r'(?:入所|入居)'
        r'|(?<!短期)(?<!ショートステイ)入所(?:しました|する|した|している)'
        r'|(?<!短期)(?<!ショートステイ)入居(?:しました|する|した|している)'),
    'facility_exit': re.compile(
        r'(?:施設|ホーム|サ高住|グループホーム|特養|老健)(?:を|から|へ)?' + _GAP
        + r'(?:退所|退去)'
        r'|退所(?:しました|する|した|している)'
        r'|退去(?:しました|する|した|している)'),
    'death': re.compile(r'死亡|亡くな|お亡くなり|他界|永眠|死去|急逝'),
    'acp_discussion': re.compile(
        r'ACP|人生会議|アドバンス・ケア|終末期(?:の|に関する)?話し合い'
        r'|意向(?:の|を)?(?:確認|表明|変化)'),
    'care_policy_change': re.compile(
        r'(?:療養|治療|ケア|看取り|延命)(?:の|に関する)?方針'
        r'(?:を|の|は)?' + _GAP + r'(?:変更|決定|見直し|撤回)'
        r'|方針(?:を|の|は)?' + _GAP + r'(?:変更|決定|撤回)'),
}

# For cue patterns that continue past the event noun through a gap into
# the predicate, the instance head is the leading noun only — the anchor
# must sit inside it to share the instance (「訪問看護を開始」 anchors a
# visit record; 「サービスを訪問後、開始」 does not). Types absent here
# keep the whole cue match as the head (noun-only cues like 会議).
_DETAIL_HEAD = {
    'intervention_start': _SERVICE_CUE,
    'intervention_pause': _SERVICE_CUE,
    'intervention_resume': _SERVICE_CUE,
    'intervention_end': _SERVICE_CUE,
    'service_contract_start': r'契約',
    'care_plan_change': r'(?:ケアプラン|介護計画|計画|プラン)',
    'monitoring': r'(?:モニタリング|経過観察|フォローアップ|目標達成'
                  r'|計画|プラン)',
    'care_need_certification_change': r'(?:要介護|要支援|介護度|認定|区分)',
    'facility_entry': r'(?:グループホーム|サ高住|特養|老健|施設|ホーム'
                      r'|入所|入居)',
    'facility_exit': r'(?:グループホーム|サ高住|特養|老健|施設|ホーム'
                     r'|退所|退去)',
    'care_policy_change': r'(?:(?:療養|治療|ケア|看取り|延命)'
                          r'(?:の|に関する)?方針|方針)',
}
_DETAIL_HEAD = {kind: re.compile(pattern)
                for kind, pattern in _DETAIL_HEAD.items()}

# Vocabulary co-occurrence alone does not establish the event: a contract
# start is not a service-provision start, a short stay is not facility
# entry, and DNAR/a bare "joint guidance" mention is not a held conference
# or guidance session. Matches whose own span carries the veto are dropped
# before uniqueness/anchor checks, so the rejected reading cannot anchor.
_DETAIL_VETOES = {
    'intervention_start': re.compile(r'契約'),
    'intervention_pause': re.compile(r'契約'),
    'intervention_resume': re.compile(r'契約'),
    'intervention_end': re.compile(r'契約'),
    'facility_entry': re.compile(r'短期|ショートステイ|レスパイト'),
}

# For event types whose cue is only a noun, the cue must bind to the
# event's own predicate — vocabulary presence alone is not a held
# conference, a conducted guidance session, a held discussion, an
# implemented respite stay, an updated certification, or a decided policy
# change. care_policy_change needs no entry: its cue already ends in the
# change word itself.
_DETAIL_PREDICATES = {
    'pre_discharge_conference': re.compile(
        r'開催|実施|行(?:った|う|います|われ)|開(?:いた|かれ|きた)|決ま'),
    'discharge_joint_guidance': re.compile(
        r'実施|行(?:った|う|います|われ)|指導(?:した|します|している)'
        r'|説明(?:した|します)|受け|決ま'),
    'care_team_conference': re.compile(
        r'開催|実施|行(?:った|う|います|われ)|開(?:いた|かれ|きた)|決ま'),
    'acp_discussion': re.compile(
        r'話し合い|話合い|面談|確認|表明|意向|実施|聴取|決ま'),
    'care_need_certification_change': re.compile(
        r'変更|区分変更|更新|結果|決定'),
    'respite': re.compile(r'利用|入所|泊'),
}

# A noun cue heads the event only through an object/topic particle or a
# nominalised event noun (「会議を開催」「会議の開催」「指導について実施」).
# 「会議の資料」「指導の説明」 bind の+non-event noun and never qualify.
_DETAIL_BIND = re.compile(
    r'(?:を|が|は|も|について|に関して)'
    r'|の(?=' + _DETAIL_EVENT_NOUN + r')')

_WORKFLOW_PLANNED = frozenset(
    ('planned', 'ordered', 'pending', 'considering', 'on_hold'))
_WORKFLOW_DONE = frozenset(('performed', 'done', 'in_progress'))


def _workflow_family(value):
    if value in _WORKFLOW_PLANNED:
        return 'planned'
    if value in _WORKFLOW_DONE:
        return 'performed'
    return None


_SENTENCE_ENDS = '。！？!?;；\n'


def _detail_cue_matches(quote, event_type, left=0, right=None):
    cue = CARE_DETAIL_CUES.get(event_type)
    if cue is None or not isinstance(quote, str):
        return []
    veto = _DETAIL_VETOES.get(event_type)
    end = len(quote) if right is None else right
    return [m for m in cue.finditer(quote, left, end)
            if veto is None or not veto.search(m.group())]


def _sentence_bounds(text, pos):
    left = max(text.rfind(mark, 0, pos) for mark in _SENTENCE_ENDS) + 1
    right = min((p for mark in _SENTENCE_ENDS
                 if (p := text.find(mark, pos)) >= 0), default=len(text))
    return left, right


# After the cue's own bind particle, only event nouns, their particles and
# topic markers may stand between the cue and the event predicate —
# 「会議の開催を実施」 qualifies while 「会議について資料作成を実施」 does
# not, because 資料作成 is not part of the event spine.
_DETAIL_SPINE = re.compile(
    r'について|に関して|として|における|を|が|は|も|に|へ|と|で'
    r'|の(?=' + _DETAIL_EVENT_NOUN + r')'
    r'|(?:\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}月\d{1,2}日|\d{1,2}/\d{1,2})'
    r'(?:\([^)]*\)|（[^）]*）)?(?:に|の|から|より|、)?'
    r'|(?:' + _DETAIL_EVENT_NOUN + r')')


def _detail_event_target(quote, match, event_type):
    """Quote offset where this detail event's own predicate ends.

    A noun-only cue qualifies only when it heads the event predicate inside
    its own event spine (「会議を開催」「会議の開催を実施」「指導を受け」),
    or when the cue match itself already ends in the predicate
    (「意向を確認」「短期入所」). 「会議の資料を作成」「会議について資料
    作成を実施」 describe related material, not the event, and return
    None — the predicate search never crosses a clause boundary or another
    action's object. Non-predicate types keep the cue end as the target.
    """
    if event_type not in _DETAIL_PREDICATES:
        return match.end()
    predicate = _DETAIL_PREDICATES[event_type]
    if re.search(r'(?:' + predicate.pattern + r')$', match.group()):
        return match.end()
    _, sent_right = _sentence_bounds(quote, match.start())
    rest = quote[match.end():sent_right]
    bind = _DETAIL_BIND.match(rest)
    pos = bind.end() if bind is not None else 0
    while True:
        found = predicate.match(rest, pos)
        if found is not None:
            return match.end() + found.end()
        token = _DETAIL_SPINE.match(rest, pos)
        if token is None:
            return None
        pos = token.end()


def _detail_clause_left(quote, pos, floor):
    """Start of the act clause holding ``pos``.

    The clause begins after the last verb+、 boundary before ``pos``, or
    at ``floor`` when none exists — attributes inside one act never bind
    to an event in another.
    """
    left = floor
    for marker in _ACT_END.finditer(quote, floor, pos):
        left = marker.end() + 1
    return left


def _detail_event_instances(quote, event_type, left, right):
    """Predicate-bound same-type instances in ``quote[left:right]``.

    Each entry is ``(cue_match, head_end, target_end)`` — the head is the
    leading event noun region the anchor must share. A compound cue
    absorbed into a wider same-type mention is the same instance, not a
    second one.
    """
    head = _DETAIL_HEAD.get(event_type)
    found = []
    for match in _detail_cue_matches(quote, event_type, left, right):
        target = _detail_event_target(quote, match, event_type)
        if target is None:
            continue
        if any(match.start() < host[2] for host in found):
            continue
        head_end = match.end()
        if head is not None:
            leading = head.match(quote, match.start())
            if leading is not None:
                head_end = leading.end()
        found.append((match, head_end, target))
    if event_type == 'acp_discussion' and len(found) > 1:
        # A compound cue (意向を確認, 終末期の話し合い…) is the same mention
        # as a bare ACP/人生会議 anchor only when it sits inside the bare
        # instance's span or shares its predicate end — a compound with its
        # own predicate is an independent instance and stays counted.
        predicate = _DETAIL_PREDICATES[event_type]
        bare = [entry for entry in found
                if not re.search(r'(?:' + predicate.pattern + r')$',
                                 entry[0].group())]
        if bare:
            found = [entry for entry in found if entry in bare or not any(
                host[0].start() <= entry[0].start() < host[2]
                or entry[2] == host[2] for host in bare)]
    return found


def _care_detail_workflow(detail, *, status=None, negated=None,
                          fact_workflow=None):
    """Demote detail.workflow_status to 'unknown' when axes conflict.

    A performed-family claim cannot ride a planned/negated record, a
    planned-family claim cannot ride an affirmed current/past record, and a
    fact-level workflow_status that disagrees is also a conflict. The detail
    itself stays — only the disputed axis becomes unknown.
    """
    workflow = detail.get('workflow_status')
    family = _workflow_family(workflow)
    if family is None:
        return detail
    conflict = negated is True
    other = _workflow_family(fact_workflow)
    if other is not None and other != family:
        conflict = True
    if status is not None:
        if family == 'performed' and status in ('planned', 'conditional'):
            conflict = True
        if family == 'planned' and status in ('current', 'past') \
                and negated is False:
            conflict = True
    if conflict:
        detail = dict(detail, workflow_status='unknown')
    return detail


def _attribute_bound(quote, value, event_type, *, actor=False, bound=None):
    """True when ``value`` binds to this event type's own instance.

    Without ``bound`` the occurrence's own act clause — bounded by
    sentence ends and verb+、 boundaries — must hold exactly one
    predicate-bound instance of this event type: a date or provider in a
    different act (「開始し、9月1日に記録」), a neighbouring event, or a
    clause with two same-type instances is never adopted. With ``bound``
    the occurrence must sit inside the selected instance's
    ``(clause_left, target_end)`` span, so every attribute is proven
    against the one instance the record anchors. ``actor`` occurrences
    marked as a transfer/referral source (から/より) describe the
    predecessor, not the provider, and never bind.
    """
    if not isinstance(value, str) or not value.strip():
        return False
    pos = 0
    while True:
        i = quote.find(value, pos)
        if i < 0:
            return False
        end = i + len(value)
        if actor and quote[end:end + 2] in ('から', 'より'):
            pos = i + 1
            continue
        sent_left, sent_right = _sentence_bounds(quote, i)
        if bound is not None:
            left, right = bound
        else:
            left = _detail_clause_left(quote, i, sent_left)
            marker = _ACT_END.search(quote, i)
            right = min(marker.end() + 1, sent_right) if marker is not None \
                else sent_right
            if len(_detail_event_instances(
                    quote, event_type, left, right)) != 1:
                pos = i + 1
                continue
        if not (left <= i and end <= right):
            pos = i + 1
            continue
        candidates = []
        for other_type, cue in CARE_DETAIL_CUES.items():
            candidates.extend((other_type, m) for m in cue.finditer(
                quote, left, right))
        if candidates:
            distance = min(abs(end - m.end()) for _, m in candidates)
            nearest = [(t, m) for t, m in candidates
                       if abs(end - m.end()) == distance]
            if len(nearest) == 1:
                other_type, match = nearest[0]
                veto = _DETAIL_VETOES.get(other_type)
                if (other_type == event_type
                        and (veto is None or not veto.search(match.group()))):
                    return True
        pos = i + 1


def _detail_shared_instance(detail, quote, anchor):
    """Return the shared cue/target span, or None when binding is unproved.

    The anchor's sentence must hold exactly one predicate-bound instance
    of the detail's event type, and the anchor must be that instance's
    own cue (kind=other records) or sit inside its head noun — a visit
    record anchored on 訪問 shares 「訪問看護を開始」 but never
    「サービスを訪問後、開始」 or a neighbouring act's mention. Every
    explicit attribute must bind inside the selected instance's own act
    clause — a date or provider belonging to a different act is a crossed
    pair and does not attach.
    """
    sent_left, sent_right = _sentence_bounds(quote, anchor.start())
    instances = _detail_event_instances(
        quote, detail['event_type'], sent_left, sent_right)
    if len(instances) != 1:
        return None
    cue_match, head_end, target_end = instances[0]
    own = (anchor.start() == cue_match.start()
           and anchor.end() == cue_match.end())
    inside_head = (cue_match.start() <= anchor.start()
                   and anchor.end() <= head_end)
    if not (own or inside_head):
        return None
    clause_left = _detail_clause_left(quote, cue_match.start(), sent_left)
    for field, actor in (('date_text', False), ('service_actor', True)):
        value = detail.get(field)
        if not isinstance(value, str) or value in ('', 'unknown'):
            continue
        if not _attribute_bound(quote, value, detail['event_type'],
                                actor=actor, bound=(clause_left, target_end)):
            return None
    return cue_match.start(), target_end


def verify_care_detail(detail, quote):
    """Return a normalized care_detail bound to the evidence quote, or None.

    event_type must be one of CARE_DETAIL_TYPES, its own cue must appear
    inside the quote, and for noun-only types the cue must head the
    event's own predicate — a held conference, a conducted guidance, a
    respite stay actually used, an updated certification — not merely a
    related noun like meeting materials or a plan sheet. date_text and
    service_actor must occur verbatim and bind to this event type's
    nearest predicate instance — attributes from other sentences,
    neighbouring events or ambiguous same-type pairs are not adopted.
    Axes that are not explicit stay 'unknown' — nothing is inferred or
    normalized.
    """
    if not isinstance(detail, dict) or not isinstance(quote, str):
        return None
    event_type = detail.get('event_type')
    if event_type not in CARE_DETAIL_TYPES:
        return None
    matches = _detail_cue_matches(quote, event_type)
    if not matches:
        return None
    if event_type in _DETAIL_PREDICATES and not any(
            _detail_event_target(quote, m, event_type) is not None
            for m in matches):
        return None
    from semantic_facts import WORKFLOW_STATUSES
    workflow = detail.get('workflow_status', 'unknown')
    if workflow not in WORKFLOW_STATUSES:
        workflow = 'unknown'
    date_text = detail.get('date_text')
    # 'unknown' is this contract's own absent sentinel: a normalized detail
    # re-verified downstream must stay idempotent, not fail the body check.
    if date_text == 'unknown':
        date_text = None
    if date_text is not None and not _attribute_bound(
            quote, date_text, event_type):
        return None
    service_actor = detail.get('service_actor')
    if service_actor == 'unknown':
        service_actor = None
    if service_actor is not None and not _attribute_bound(
            quote, service_actor, event_type, actor=True):
        return None
    return {'event_type': event_type, 'workflow_status': workflow,
            'date_text': date_text if isinstance(date_text, str) and date_text.strip() else 'unknown',
            'service_actor': service_actor if isinstance(service_actor, str) and service_actor.strip() else 'unknown'}


def care_detail_event_day(detail, quote):
    """Written event day for a detail's bound ``date_text``, or None.

    The verbatim ``date_text`` must bind to this event type's own instance
    under the same rule as ``_attribute_bound``, and ``written_day`` must
    resolve it to one full date — a month/day without a year, a relative
    expression or the absent sentinel never becomes an event day.
    """
    if not isinstance(detail, dict) or not isinstance(quote, str):
        return None
    date_text = detail.get('date_text')
    if (not isinstance(date_text, str) or not date_text.strip()
            or date_text == 'unknown'):
        return None
    if re.search(r'本日|今日|昨日|明日|翌日', quote):
        return None
    if not _attribute_bound(quote, date_text, detail.get('event_type')):
        return None
    day = written_day(date_text)
    return day[1].isoformat() if day is not None and day[0] == 'ymd' else None


def care_detail_service(detail, quote):
    """Return an explicitly written service class; generic support stays unknown."""
    if not isinstance(detail, dict) or not isinstance(quote, str):
        return None
    if detail.get('event_type') not in (
            'intervention_start', 'intervention_pause', 'intervention_resume', 'intervention_end'):
        return None
    matches = _detail_cue_matches(quote, detail['event_type'])
    if len(matches) != 1:
        return None
    service = re.match(r'訪問看護|訪問介護|リハビリ', matches[0].group())
    return service.group() if service is not None else None

"""Preserve source-bound event axes and safely project the legacy event labels."""
import itertools
import json
import re

from clinical_scope import NAMED_PERSON, REPORTED_ABSENCE, source_axes, source_polarity
from clinical_dates import written_day
from mcs_util import locate_quote_span
from clinical_care_detail import (CARE_DETAIL_CUES, _ACT_END, _SENTENCE_ENDS, _SERVICE_HEAD, _care_detail_workflow,
                                  _detail_clause_left, _detail_cue_matches, _detail_event_target,
                                  _detail_shared_instance, _sentence_bounds, verify_care_detail)

EVENT_KINDS = ('visit', 'exam', 'admission', 'discharge', 'transfer', 'fall',
               'eol', 'care', 'family_contact', 'prescription_inquiry', 'other')
SUBJECTS = ('patient', 'family', 'other', 'unknown')
STATUSES = ('current', 'past', 'planned', 'conditional', 'unknown')


ENCOUNTER_CUE = (r"(?:診察|往診|診療)(?!医|所|科|機関|方針|報酬|体制|契約|情報|録|券|室|"
                 r"の(?:説明|方針|契約|案内|資料)|について(?:の)?(?:説明|案内|資料)|"
                 r"に関する(?:説明|案内|資料))|診て(?:くれ|いただ|もら)")
OUTPATIENT_CUE = r'外来(?:に|へ)行(?:ってきました|きました)'

# Broad recall cues supplied by the caller may nominate a candidate. These
# direct event cues alone can establish the kind; medication is never EOL proof.
_DIRECT = {
    'admission': r'入院', 'discharge': r'退院|出院|退所|退館',
    'transfer': r'転院|転棟|転所', 'fall': r'転倒|転落|滑落',
    'eol': r'看取り|逝去|死去|永眠|お亡くなり|亡くな(?:っ|り)|死亡|終末期|臨終',
    'visit': r'訪問|往診|来訪',
    'exam': ENCOUNTER_CUE + r'|受診|検査|採血|レントゲン|エコー|心電図|CT|MRI|' + OUTPATIENT_CUE,
    'prescription_inquiry': r'疑義照会|処方提案',
    'care': r'介助|ケア|処置', 'family_contact': r'家族(?:に|へ|と)(?:連絡|相談)|家族連絡',
}
_DIRECT = {kind: re.compile(pattern) for kind, pattern in _DIRECT.items()}
_EVENT_IDENTITY = {'退院': '退院', '出院': '退院'}
_EVENT_CANDIDATE_LIMIT = 64
_BREAK = re.compile(r'[。！？!?;；\n、,]')
_UNCERTAIN = re.compile(r'否定でき|かもしれ|疑い|不明|未確認|未確定|未定|可能性|ない(?:こと|わけ|訳)はない')
_NEGATED = re.compile(r'^(?:では(?:ありません|ない|なく)|じゃない|(?:の)?(?:予定|計画)(?:は|が|も)?(?:なし|ない|ありません))')
_QUESTION = re.compile(r'(?:か|でしょうか)[。！？!?\s]*$|[?？][。！？!?\s]*$|かどうか|'
                       r'とは[^。！？!?\n]{0,80}(?:記載なし|書かれていません|報告されていません)|' + REPORTED_ABSENCE)
_AFFIRMED = re.compile(r'^(?:は|が|を)?(?:現在|今は)?(?:しました|した|しています|している|し(?=[、,]|$)|中|済み|です|となり|となった|となりました|されました|された|を受けました|を実施しました|ました|りました|なりました|なった|になりました|になった)')
_CORRECTION_TAIL = (r'[^。！？!?;；\n]{0,24}(?:'
                    r'(?:誤り|誤記)(?!では(?:ない|ありません|なく)|じゃない)|'
                    r'間違(?!いでは(?:ない|ありません|なく)|って(?:いない|いません|ない|おらず))|'
                    r'(?:訂正|撤回|取り消|取消)(?!\s*(?:し|す|され)?\s*(?:は|が|を)?\s*'
                    r'(?:不要|必要(?:は|が)?(?:ない|ありません)|ない|ません))|'
                    r'事実(?:ではない|ではありません|と異なる)|正しく(?:ない|ありません)|'
                    r'違(?:います|いました|う|った)|異な(?:ります|りました|る|った)|'
                    r'なしで(?!は(?:ない|ありません)))')
_CORRECTED_FORWARD = re.compile(r'(?:次|下記|以下)(?:の)?(?:記載|内容|報告|文章|投稿|情報|件)' + _CORRECTION_TAIL)
_CORRECTED_BACKWARD = re.compile(
    r'(?:(?:上記|前記|前述|先ほど|その|この)(?:の)?|という|との)'
    r'(?:記載|内容|報告|文章|投稿|情報|件)' + _CORRECTION_TAIL)
_CONTRADICTED_EVENT = re.compile(r'(?:実際(?:には|は)?|事実(?:は|としては)?)\s*'
                                 r'(?:違(?:います|いました|う|った)|異な(?:ります|りました|る|った))')
_OTHER_TOPIC = re.compile(
    r'(?:家族|ご家族|母|父|娘|息子|夫|妻|他者|他人|別の患者|別患者)'
    r'(?:本人|自身)?(?:の(?:話|件|こと|記録|状態|情報)|について)')
_EXPLICIT_PATIENT = re.compile(r'(?:ご本人|患者本人|本人|患者(?:さん|様)?)')


def _span(body, item):
    quote = item.get('evidence')
    if not isinstance(body, str) or not isinstance(quote, str) or not quote.strip():
        return None
    span = item.get('span')
    if isinstance(span, dict):
        start, end = span.get('start'), span.get('end')
        if (type(start) is int and type(end) is int and 0 <= start < end <= len(body)
                and body[start:end] == quote):
            return start, end
    return locate_quote_span(body, quote)


def _clause(body, start, end):
    left = max((m.end() for m in _BREAK.finditer(body, 0, start)), default=0)
    right = _BREAK.search(body, end)
    return left, right.end() if right else len(body)


def _polarity(body, start, end, target_end, status):
    value = source_polarity(body, start, end, target_end=target_end)
    tail = body[target_end:end]
    if (_UNCERTAIN.search(tail) or _QUESTION.search(tail)
            or tail.rstrip().endswith(('、', ',')) and re.match(r'\s*' + REPORTED_ABSENCE, body[end:])):
        return None
    cue = body[start:target_end]
    if value is None and cue and cue in tail:
        return None
    if _NEGATED.search(tail):
        return True
    if value is not None:
        return value
    if ((cue in ('お亡くなり', '亡くなり') and re.fullmatch(r'(?:になりました|になった|ました)[。;；\n\s]*', tail))
            or cue == '亡くなっ' and re.fullmatch(r'た[。;；\n\s]*', tail)):
        return False
    if _AFFIRMED.search(tail) or status in ('planned', 'conditional'):
        return False
    return None


def _ambiguous_context(body, anchor, target_end, subject):
    """Find references that make an event or its subject uncertain.

    Correction references are directional and local: a forward announcement
    ("次の記載は誤り") covers the previous and own sentence, a backward
    reference ("その記載は誤り") covers the own and following sentence, and
    an explicit contradiction only tails the own sentence. Corrections about
    unrelated records elsewhere in the body belong to the projection-level
    ``context_clean`` gate, not to this record's evidence check. The
    topic-shift check stays adjacent: only a neighbouring other-person
    frame can rebind a bare patient mention.
    """
    left = max(body.rfind(mark, 0, anchor) for mark in _SENTENCE_ENDS) + 1
    right = min((position for mark in _SENTENCE_ENDS
                 if (position := body.find(mark, target_end)) >= 0),
                default=len(body))
    previous_end = left - 1 if left else 0
    previous_left = max(body.rfind(mark, 0, previous_end)
                        for mark in _SENTENCE_ENDS) + 1
    following_start = right + 1 if right < len(body) else len(body)
    following_end = min((position for mark in _SENTENCE_ENDS
                         if (position := body.find(mark, following_start)) >= 0),
                        default=len(body))
    previous, sentence = body[previous_left:previous_end], body[left:right]
    following = body[following_start:following_end]
    correction = (_CORRECTED_FORWARD.search(previous)
                  or _CORRECTED_FORWARD.search(sentence)
                  or _CORRECTED_BACKWARD.search(sentence)
                  or _CORRECTED_BACKWARD.search(following)
                  or _CONTRADICTED_EVENT.search(body[target_end:right]))
    ambiguous_subject = (subject == 'patient' and _OTHER_TOPIC.search(previous)
                         and _EXPLICIT_PATIENT.search(body[left:anchor]))
    return bool(correction), bool(ambiguous_subject)


def _contradictory_event(body, anchor, target_end, subject, kind, *, axis_version=11):
    """Hold opposing assertions in one sentence or an explicit adjacent contrast."""
    if subject == 'unknown' or kind not in _DIRECT:
        return False
    left = max(body.rfind(mark, 0, anchor) for mark in _SENTENCE_ENDS) + 1
    right = min((pos for mark in _SENTENCE_ENDS
                 if (pos := body.find(mark, target_end)) >= 0), default=len(body))
    contrast = r'\s*(?:しかし|ところが|だが|ただし|実際(?:には|は)?)'
    if left and re.match(contrast, body[left:anchor]):
        left = max(body.rfind(mark, 0, left - 1) for mark in _SENTENCE_ENDS) + 1
    if right < len(body) and re.match(contrast, body[right + 1:]):
        right = min((pos for mark in _SENTENCE_ENDS
                     if (pos := body.find(mark, right + 1)) >= 0), default=len(body))
    cue = body[anchor:target_end]
    candidates = list(itertools.islice(_DIRECT[kind].finditer(body, left, right), _EVENT_CANDIDATE_LIMIT + 1))
    if len(candidates) > _EVENT_CANDIDATE_LIMIT:
        return True  # A bounded scan cannot establish absence of a contradiction.
    identity = _EVENT_IDENTITY.get(cue, cue)
    matches = [m for m in candidates if _EVENT_IDENTITY.get(m.group(), m.group()) == identity]
    phases = {}
    for index, match in enumerate(matches):
        owner, phase = source_axes(body, match.start(), match.end(), default='unknown', axis_version=axis_version)
        if owner != subject or phase not in ('current', 'past'):
            continue
        _, stop = _clause(body, match.start(), match.end())
        if index + 1 < len(matches):
            stop = min(stop, matches[index + 1].start())
        polarity = _polarity(body, match.start(), stop, match.end(), phase)
        if polarity is not None:
            phases.setdefault(phase, set()).add(polarity)
            if len(phases[phase]) > 1:
                return True
    return False


def candidate_span(item, body):
    """Return a nomination's source-bound cue span without confirming its unknown axes."""
    if not isinstance(item, dict) or not isinstance(item.get('kind'), str):
        return None
    span = _span(body, item)
    cue = _DIRECT.get(item.get('kind'))
    return span if span is not None and cue is not None and len(list(cue.finditer(body[span[0]:span[1]]))) == 1 else None


# Quote-level context markers shared by timeline projection: corrections,
# retractions, quotations, suppositions, hearsay and contrastive endings
# disqualify the surrounding assertion context (moved from
# care_event_timeline so detail and plain records share one gate).
_UNCERTAIN_CONTEXT = re.compile(
    r"訂正|撤回|誤り|誤記|間違|取り消|取消|引用|仮定|仮に|"
    r"違(?:う|い|った|わ)|事実では|実際には|"
    r"(?:ました|した|です|予定)(?:が|けれど|けど|ものの|、|,)|"
    r"(?:という|との)(?:記載|報告|話)|と(?:聞き|聞いた|書かれ)")
_QUOTE_MARKS = re.compile(r'[「」『』"]')

# Markers that can retract or reframe an assertion at any distance, so the
# whole bounded body is scanned for them: corrections, retractions,
# quotations and third-party attribution. Local-only markers (contrastive
# endings, uncertainty wording, questions, quotation marks) stay scoped to
# the quote's own sentences — distant occurrences cannot be proven
# unrelated only for the classes listed here.
_GLOBAL_CONTEXT = re.compile(
    r"訂正|撤回|誤り|誤記|間違|取り消|取消|引用|仮定|仮に|"
    r"違(?:う|い|った|わ)|事実では|実際には|"
    r"(?:という|との|の|からの)(?:記載|報告|話|伝聞)|"
    r"と(?:聞き|聞いた|書かれ)|によると|いわく")


def context_clean(body, start, end, *, kind=None, subject=None,
                  status=None, negated=None, detail=None, axis_version=11):
    """True when the quote's whole context is a clean assertion.

    The sentences the quote touches — plus one neighbour sentence on each
    side — must carry no correction/uncertainty/hearsay marker, quotation
    marks, uncertainty wording or questions, so a correction, denial or
    third-party framing in the immediate context still fails closed. The
    entire bounded body is then scanned for markers that retract or
    reframe an assertion at a distance (corrections, quotations,
    attribution), and for another mention of the same cue with an
    opposing polarity for the same subject and phase — relevance cannot
    be proven otherwise, so the scan is bounded and an exhausted bound
    fails closed. ``kind='other'`` detail anchors compare only mentions
    sharing the same service head, so a different provider's denial stays
    independent.
    """
    if not isinstance(body, str) or not (0 <= start < end <= len(body)):
        return False
    sent_left, _ = _sentence_bounds(body, start)
    _, sent_right = _sentence_bounds(body, end - 1)
    left = sent_left
    right = sent_right
    if left > 0:
        left = _sentence_bounds(body, left - 1)[0]
    if right < len(body) and right + 1 < len(body):
        right = _sentence_bounds(body, right + 1)[1]
    region = body[left:right]
    if (_UNCERTAIN_CONTEXT.search(region) or _QUOTE_MARKS.search(region)
            or _UNCERTAIN.search(region) or _QUESTION.search(region)):
        return False
    if _GLOBAL_CONTEXT.search(body):
        return False
    if subject is None or negated is None or status not in ('current', 'past'):
        return True
    head = None
    if kind == 'other':
        event_type = (detail or {}).get('event_type')
        cue = CARE_DETAIL_CUES.get(event_type)
        anchor = next((m for m in cue.finditer(body, start, end)), None) \
            if cue is not None else None
        if anchor is None:
            return True
        service = re.search(_SERVICE_HEAD, anchor.group())
        head = service.group() if service else anchor.group()
    else:
        cue = _DIRECT.get(kind)
        if cue is None:
            return True
    scanned = 0
    for match in cue.finditer(body):
        if start <= match.start() < end:
            continue
        if head is not None:
            service = re.search(_SERVICE_HEAD, match.group())
            other_head = service.group() if service else match.group()
            if other_head != head:
                continue
        scanned += 1
        if scanned > _EVENT_CANDIDATE_LIMIT:
            return False
        owner, phase = source_axes(body, match.start(), match.end(),
                                   default='unknown', axis_version=axis_version)
        if owner != subject or phase != status:
            continue
        _, clause_end = _clause(body, match.start(), match.end())
        polarity = _polarity(body, match.start(), clause_end, match.end(),
                             phase)
        if polarity is not None and polarity != negated:
            return False
    return True


# Top-level date_text/actor keep only values written in their own role:
# a date expression for date_text, a person or role for actor. A source
# substring in the wrong role — a provider stored as a date, a body part
# stored as a provider — never binds even when it sits in the act clause.
_DATEISH = re.compile(
    r"[0-9０-９]{1,4}\s*[年/.-]|[0-9０-９]{1,2}\s*月|[0-9０-９]{1,2}\s*日"
    r"|今日|昨日|明日|先日|昨夜|今朝|一昨日|明後日|先週|今週|来週|先月|今月|来月"
    r"|前年|今年|来年|当日|翌日|前日|次回|前回|午前|午後|朝|昼|夜|夕方|早朝|深夜|未明|正午")
_ACTOR_ROLE = re.compile(
    r"看護師|介護士|ヘルパー|ケアマネ|医師|歯科|薬剤師|スタッフ|職員|担当者|管理者|"
    r"責任者|先生|本人|患者|利用者|入所者|入居者|デイサービス|ショートステイ|"
    r"グループホーム|施設|病院|クリニック|診療所|訪問介護|訪問看護|訪問リハ|"
    r"ケアプラン|ソーシャル|MSW|心理|カウンセラー|牧師|神父|僧侶|運転|送迎|"
    r"救急|救命|消防|警察|巡回|緊急|往診|主治医|担当医|セラピスト|リハビリ|"
    r"栄養士|調理|清掃|洗濯|買い物|同行|付き添い|コーディネーター|ナース|ドクター|"
    r"家族|娘|息子|妻|夫|母|父|姉|妹|兄|弟|祖父|祖母|義父|義母|同居|ご家族")


def _date_text_supported(value) -> bool:
    return written_day(value) is not None or bool(_DATEISH.search(value))


# An actor must stand in agent position — による/が/は — at the same
# occurrence inside the record's own act clause. A location noun followed
# by で (病院で), a transfer source (から/より) or an agent marker on an
# unrelated sentence's occurrence never confirms the provider.
_ACTOR_AGENT = re.compile(r"(?:による|が|は)")

# An actor value naming the patient themself is the recipient — never the
# provider — when its occurrence sits in a receive clause
# (「ご本人は…を受けました」「受診しました」); active self-performance
# (「ご本人が…しました」) still binds.
_SELF_ACTOR_VALUE = re.compile(
    r"(?:ご本人|患者本人|本人|患者(?:さん|様)?|利用者(?:さん|様)?)(?:自身)?")
_PATIENT_RECEIVE = re.compile(
    r"を受け|受診(?:し|する|した|して|ます|され|なさ|いた|頂)")


def _actor_is_recipient(quote, left, right, value):
    return bool(
        _SELF_ACTOR_VALUE.fullmatch(value.strip())
        and _PATIENT_RECEIVE.search(quote, left, right))


def _actor_supported(value) -> bool:
    return bool(re.fullmatch(NAMED_PERSON, value) or _ACTOR_ROLE.search(value))


def _record_attribute_bound(quote, value, kind, match, target_end, *, actor=False):
    """True when a top-level ``date_text``/``actor`` binds to this record.

    Same rule as ``_attribute_bound``: the occurrence must sit inside the
    act clause holding the record's own cue — after the previous verb+、
    boundary and before the next one or the sentence end — where exactly
    one same-kind cue stands, so an attribute of a neighbouring act or a
    second same-kind mention never attaches. ``actor`` occurrences marked
    as a transfer/referral source (から/より) describe the predecessor,
    not the provider, and never bind; an actor occurrence must also stand
    in agent position (による/が/は) inside that same clause.
    """
    if not isinstance(value, str) or not value.strip():
        return False
    sent_left, sent_right = _sentence_bounds(quote, match.start())
    left = _detail_clause_left(quote, match.start(), sent_left)
    marker = _ACT_END.search(quote, target_end)
    right = min(marker.end() + 1, sent_right) if marker is not None else sent_right
    cue = _DIRECT.get(kind)
    if cue is not None and sum(1 for _ in cue.finditer(quote, left, right)) != 1:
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
        if left <= i and end <= right:
            if not actor:
                return True
            if (_ACTOR_AGENT.match(quote, end)
                    and not _actor_is_recipient(quote, left, right, value)):
                return True
        pos = i + 1


def validate_record(item, body, *, axis_version=11):
    """Keep a typed candidate even when its semantic or quotation support is unresolved."""
    if not isinstance(item, dict) or item.get('kind') not in EVENT_KINDS:
        return None
    subject = item.get('subject', 'unknown')
    status = item.get('status', 'unknown')
    negated = item.get('negated')
    if (subject not in SUBJECTS or status not in STATUSES
            or negated is not None and type(negated) is not bool
            or 'unverified' in item and type(item['unverified']) is not bool):
        return None
    result = {'kind': item['kind'], 'subject': subject, 'status': status,
              'negated': negated, 'evidence': '', 'span': None}
    located = _span(body, item)
    unresolved = item.get('unverified') is True
    if located is None:
        result['unverified'] = True
        return result
    start, end = located
    quote = body[start:end]
    result.update(evidence=quote, span={'start': start, 'end': end})
    detail = verify_care_detail(item['care_detail'], quote) if 'care_detail' in item else None
    if item['kind'] == 'other':
        # A detail that does not fit a legacy kind carries its own cue as the
        # anchor instead of depending on _DIRECT (spec §1).
        matches = _detail_cue_matches(quote, detail['event_type']) \
            if detail is not None else []
        matches = matches if len(matches) == 1 else []
    else:
        cue = _DIRECT.get(item['kind'])
        matches = list(cue.finditer(quote)) if cue is not None else []
    if len(matches) != 1:
        result['unverified'] = True
        return result
    match = matches[0]
    shared = _detail_shared_instance(detail, quote, match) if detail is not None else None
    anchor = start + match.start()
    target_end = start + match.end()
    if item['kind'] == 'other' and detail is not None:
        # Noun-only detail cues anchor on the event's own predicate, not
        # the bare noun — polarity and status bind to what was done.
        extended = _detail_event_target(quote, match, detail['event_type'])
        if extended is None:
            result['unverified'] = True
            return result
        target_end = start + extended
    if shared is not None:
        target_end = start + shared[1]
    # Top-level date_text/actor are optional annotations like care_detail:
    # only a value bound to this record's own act instance is kept; an
    # unbound or absent claim simply leaves the field out.
    for field, actor in (('date_text', False), ('actor', True)):
        value = item.get(field)
        if value == 'unknown':
            value = None
        if not isinstance(value, str) or not value.strip():
            continue
        if actor:
            if not _actor_supported(value.strip()):
                continue
        elif not _date_text_supported(value.strip()):
            continue
        if _record_attribute_bound(quote, value, item['kind'], match,
                                   target_end - start, actor=actor):
            result[field] = value.strip()
    _, clause_end = _clause(body, anchor, target_end)
    actual_subject, actual_status = source_axes(body, anchor, target_end, default='unknown', axis_version=axis_version)
    actual_negated = _polarity(body, anchor, clause_end, target_end, actual_status)
    if item['kind'] == 'exam' and re.fullmatch(OUTPATIENT_CUE, match.group()):
        # Arrival alone does not prove that an examination took place.
        unresolved = True
    correction, ambiguous_subject = _ambiguous_context(body, anchor, target_end, actual_subject)
    if correction or _contradictory_event(body, anchor, target_end, actual_subject, item['kind'], axis_version=axis_version):
        actual_status, actual_negated, unresolved = 'unknown', None, True
    if ambiguous_subject:
        actual_subject, unresolved = 'unknown', True
    # Explicit wrong attributes do not become verified facts on revalidation.
    if subject not in ('unknown', actual_subject):
        unresolved = True
    if status not in ('unknown', actual_status):
        unresolved = True
    if negated is not None and negated != actual_negated:
        unresolved = True
    result.update(subject=actual_subject, status=actual_status, negated=actual_negated)
    if unresolved or actual_subject == 'unknown' or actual_status == 'unknown' or actual_negated is None:
        result['unverified'] = True
    elif shared is not None:
        # The detail claim must share the verified event's own instance:
        # one predicate-bound same-type instance in the anchor's sentence,
        # with every explicit attribute bound inside that same sentence.
        result['care_detail'] = _care_detail_workflow(
            detail, status=actual_status, negated=actual_negated)
    return result


def normalize_events(events, records, body, *, cues, axis_version=11):
    """Return safe enum projection, retained records and malformed-item count."""
    clean, dropped = [], 0
    if records is not None and not isinstance(records, list):
        dropped += 1
        records = []
    for item in records or []:
        record = validate_record(item, body, axis_version=axis_version)
        if record is None:
            dropped += 1
        else:
            clean.append(record)
    if events is not None and not isinstance(events, list):
        dropped += 1
        events = []
    for kind in dict.fromkeys(e for e in events or [] if isinstance(e, str) and e in EVENT_KINDS):
        # A supplied record is the authoritative interpretation of this kind;
        # a parallel old enum must not bypass its unresolved attributes.
        if any(record['kind'] == kind for record in clean):
            continue
        cue = _DIRECT.get(kind) or cues.get(kind)
        matches = list(cue.finditer(body)) if cue is not None and isinstance(body, str) else []
        if not matches:
            if isinstance(body, str) and kind in cues:
                matches = list(cues[kind].finditer(body))
        if not matches:
            clean.append({'kind': kind, 'subject': 'unknown', 'status': 'unknown',
                          'negated': None, 'evidence': '', 'span': None, 'unverified': True})
        for match in matches:
            start, end = _clause(body, match.start(), match.end())
            record = validate_record({'kind': kind, 'evidence': body[start:end],
                                      'span': {'start': start, 'end': end}}, body, axis_version=axis_version)
            if record is not None:
                clean.append(record)
    unique, seen = [], set()
    for record in clean:
        key = json.dumps(record, sort_keys=True, ensure_ascii=False)
        if key not in seen:
            unique.append(record)
            seen.add(key)
    legacy = list(dict.fromkeys(record['kind'] for record in unique
        if record['subject'] == 'patient' and record['status'] == 'current'
        and record['negated'] is False and not record.get('unverified')))
    return legacy, unique, dropped


def project_piece_records(document, records, piece, body, source_offset=None):
    """Bind core-located event quotes to the actual source occurrence before global validation."""
    if source_offset is None:
        offset = body.find(piece) if piece and body.count(piece) == 1 else None
    else:
        offset = source_offset if (type(source_offset) is int and source_offset >= 0
            and body[source_offset:source_offset + len(piece)] == piece) else None
    raw = document.get('event_records')
    raw = raw if isinstance(raw, list) else []
    projected = []
    for record in records:
        local = record.get('span')
        located = (local['start'], local['end']) if isinstance(local, dict) else None
        # Re-evaluate the original proposed axes in the full source context.
        # A core beginning after its owner must not permanently erase that owner.
        candidates = [item for item in raw if isinstance(item, dict)
                      and item.get('kind') == record['kind'] and _span(piece, item) == located]
        item = dict(candidates[0]) if len(candidates) == 1 else {'kind': record['kind']}
        item.update(evidence=record['evidence'], span=None)
        if offset is not None and located is not None:
            item['span'] = {'start': offset + located[0], 'end': offset + located[1]}
        else:
            item['unverified'] = True
        projected.append(item)
    return projected


def canonical_record(fact, evidence, *, disputed=False, axis_version=11):
    """Project canonical event axes using existing evidence coordinates, without a source body."""
    statement = fact.get('statement') or ''
    kinds = [kind for kind, cue in _DIRECT.items() if cue.search(statement)]
    kind = kinds[0] if len(kinds) == 1 else 'other'
    quote = evidence.get('quote') if isinstance(evidence, dict) else ''
    quote = quote if isinstance(quote, str) else ''
    identity = fact.get('subject')
    subject = ('patient' if isinstance(identity, str) and identity.startswith('patient:')
               else 'family' if identity == 'role:family'
               else 'unknown' if not identity or 'unknown' in identity else 'other')
    polarity = fact.get('polarity')
    negated = True if polarity == 'negated' else False if polarity == 'affirmed' else None
    workflow = fact.get('workflow_status')
    status = 'planned' if workflow in ('planned', 'ordered', 'pending', 'considering', 'on_hold') else 'unknown'
    cue = _DIRECT.get(kind)
    detail = verify_care_detail(fact.get('care_detail'), quote) \
        if isinstance(fact.get('care_detail'), dict) else None
    if kind == 'other' and detail is not None:
        # kind=other carries the detail's own cue as the anchor (spec §1),
        # extended through the event's own predicate for noun-only cues.
        detail_matches = _detail_cue_matches(quote, detail['event_type'])
        match = detail_matches[0] if len(detail_matches) == 1 else None
    else:
        match = cue.search(quote) if cue is not None else None
    target_end = match.end() if match is not None else None
    shared = (_detail_shared_instance(detail, quote, match)
              if detail is not None and match is not None else None)
    if kind == 'other' and detail is not None and match is not None:
        extended = _detail_event_target(quote, match, detail['event_type'])
        if extended is not None:
            target_end = extended
    if shared is not None:
        target_end = shared[1]
    # A different cue in the quote cannot establish examination for an
    # arrival-only statement.
    mismatch = kind == 'exam' and bool(re.search(OUTPATIENT_CUE, statement))
    if match is not None:
        if kind == 'exam' and re.fullmatch(OUTPATIENT_CUE, match.group()):
            mismatch = True
        source_subject, source_status = source_axes(quote, match.start(), target_end, default='unknown', axis_version=axis_version)
        if source_subject != subject:
            subject = 'unknown'
        source_negated = _polarity(quote, match.start(), len(quote), target_end, source_status)
        mismatch = mismatch or source_negated is None or source_negated != negated
        if _contradictory_event(quote, match.start(), target_end, source_subject, kind, axis_version=axis_version):
            status, negated, mismatch = 'unknown', None, True
        elif source_status == 'unknown':
            status, mismatch = 'unknown', True
        elif status == 'planned' and source_status != 'planned':
            mismatch = True
        elif source_status in ('past', 'planned', 'conditional'):
            status = source_status
        elif re.search(r'本日|今日|現在|今は|今も', quote):
            status = 'current'
        valid_time = fact.get('valid_time')
        if valid_time in STATUSES and valid_time != 'unknown' and valid_time != status:
            mismatch = True
    start = evidence.get('start') if isinstance(evidence, dict) else None
    end = evidence.get('end') if isinstance(evidence, dict) else None
    span = ({'start': start, 'end': end}
            if type(start) is int and type(end) is int and 0 <= start < end
            and end - start == len(quote) else None)
    record = {'kind': kind, 'subject': subject, 'status': status,
              'negated': negated, 'evidence': quote, 'span': span}
    if (disputed or mismatch or match is None or span is None or subject == 'unknown'
            or negated is None or fact.get('epistemic') not in ('asserted', 'reported')
            or workflow not in ('performed', 'done', 'reported', 'in_progress',
                                'planned', 'ordered', 'pending', 'considering', 'on_hold')):
        record['unverified'] = True
    if shared is not None and 'unverified' not in record:
        # The detail claim must share the verified event's own instance,
        # and its workflow axis must not contradict the fact-level workflow.
        record['care_detail'] = _care_detail_workflow(
            detail, status=status, negated=negated,
            fact_workflow=workflow)
    return record

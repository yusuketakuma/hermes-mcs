"""Resolve source person and period scope with bounded, process-local parse caches."""
import bisect
import functools
import re

from mcs_util import locate_quote_span

REPORTED_ABSENCE = r'(?:という|との)(?:報告|記録|記載|連絡)(?:は|が|も)?(?:ない|ありません|なし|未確認)'

FAMILY_PERSON = (r"ご家族|家族|ご主人|主人|旦那(?:さん|様)?|奥(?:さん|様)|お?嫁(?:さん)?|配偶者|"
                 r"お母(?:さん|様)|お父(?:さん|様)|母親|父親|祖母|祖父|義母|義父|(?<!分)母|父|"
                 r"(?:長男|長女|次男|次女)(?:さん|様)?|娘(?:さん|様)?|息子(?:さん|様)?|(?<![丈工])夫|妻|"
                 r"お?兄(?:さん|様)?|お?姉(?:さん|様)?|(?:弟|妹|孫)(?:さん|様)?|同居者")

CARE_WORKER = r"(?:ヘルパー|介護士|介護職員?)(?:さん|様)?"

STAFF_PERSON = r"(?:職員|スタッフ|看護師|医師|薬剤師|ケアマネ|ヘルパー|介護士|介護職員?)(?:さん|様)?"

OTHER_PERSON = rf"本人以外|他者|他人|第三者|他の(?:患者|利用者)|他患者|別の(?:患者|利用者)|別患者|{STAFF_PERSON}"

PAST_MARK = r"昨日|前回|先日|入院中|入院時"

SYMPTOMS = ("発熱", "お熱", "高熱", "血尿", "疼痛", "痛み", "嘔気", "吐き気",
             "嘔吐", "下痢", "便秘", "発疹", "めまい", "転倒", "むくみ", "浮腫",
             "咳", "痰", "喘鳴", "息苦し", "呼吸困難", "呼吸停止",
             "意識消失", "意識障害", "意識低下", "意識がない", "意識なし",
             "意識不明", "反応がない", "食欲低下", "食欲不振", "不眠", "せん妄",
             # 嚥下/皮膚 alone are a function and a site (嚥下良好・皮膚状態良好), not symptoms
             "誤嚥", "嚥下困難", "嚥下障害", "出血", "褥瘡", "倦怠", "疲労", "脱水",
             "低血糖",
             # care/nursing wording: excretion, swallowing, skin, behaviour, incidents
             "失禁", "尿閉", "頻尿", "血便", "下血", "むせ", "口腔乾燥", "口内炎", "しびれ", "麻痺",
             "振戦", "ふらつき", "傾眠", "意欲低下", "不安", "抑うつ", "不穏", "興奮", "幻覚", "妄想",
             "徘徊", "帰宅願望", "介護抵抗", "拒薬", "拒食", "掻痒", "かゆみ", "発赤", "発汗", "冷汗",
             "チアノーゼ", "頻脈", "徐脈", "不整脈", "体重減少", "転落", "誤薬")

URGENT_REQUEST = re.compile(r"ください|下さい|お願い|ほしい|欲しい|願います")

_SELF_PERSON = r"(?:ご本人|患者本人|本人|患者(?:さん|様)?|利用者(?:さん|様)?)(?:自身)?"


_CLINICAL_OWNER = (r"症状|状態|体調|意識|呼吸|体温|血圧|収縮期|拡張期|容態|病歴|入院|退院|搬送|死亡|脈拍|酸素|薬|服薬|Cr|eGFR|AST|ALT|BUN|HbA1c|Hb|Na|K|血糖|採血|検査|BP|SpO2|熱|体重|身長|weight|height|BS|Glu|glucose|BNP|INR|CRP|Alb|[胸腹頭背腰]痛|"
                   + "|".join(map(re.escape, SYMPTOMS)))

NAMED_PERSON = r"[ぁ-んァ-ヶ一-龥A-Za-z0-9]{1,16}(?:さん|様)"

_COMPOUND_PERSON = rf"(?:{FAMILY_PERSON}|{OTHER_PERSON}|{NAMED_PERSON})(?:(?:ご本人|本人)(?:自身)?|自身)"

_OWNER_MODIFIER = r"(?:(?:現在|以前|過去|本日)の|強い|弱い|激しい|軽い)*"

_VITAL_OWNER = (r"(?:体温|BT|KT|脈拍?|心拍|HR|(?<![A-Za-z])P(?![A-Za-z])|呼吸|RR|血圧|BP|"
                r"SpO2|SPO2|Spo2|酸素|血糖|BS|Glu)")

_READING_OWNER = r"[0-9０-９]+(?:[.．][0-9０-９]+)?(?![0-9０-９.．]|[ \t　]*(?:名|人|歳|才|か?月|ヶ月|年|日|時|分|回目|件|階|号|番|代))"

_PERSON = re.compile(
    rf"(?P<person>{_COMPOUND_PERSON}|{_SELF_PERSON}|{FAMILY_PERSON}|{OTHER_PERSON}|私|自分|{NAMED_PERSON})"
    rf"(?P<link>について|の{_OWNER_MODIFIER}(?:{_CLINICAL_OWNER}|{_VITAL_OWNER})|[ \t　]+(?={_CLINICAL_OWNER})"
    rf"|に対して|に対し|への|には|に(?={_CLINICAL_OWNER})|は|が|も|を|から|より|[:：])", re.I)

_BARE_OWNER = re.compile(
    rf"(?P<person>{_COMPOUND_PERSON}|{_SELF_PERSON}|{FAMILY_PERSON}|{OTHER_PERSON}|{NAMED_PERSON})"
    rf"[ \t　]*(?={_VITAL_OWNER}|{_READING_OWNER})", re.I)

_DIRECT_OWNER = re.compile(rf"(?P<person>{_COMPOUND_PERSON}|{_SELF_PERSON}|{FAMILY_PERSON}|{OTHER_PERSON}|{NAMED_PERSON})の{_OWNER_MODIFIER}[ \t　]*$")

_CLINICAL_ACTOR = re.compile(r"(?:が|は)[、,\s]*[^。！？!?;；\n、,]*?を(?:開始|中止|増量|減量|変更|処方|投与|測定)")

_CLINICAL_RECIPIENT = re.compile(rf"(?:{_COMPOUND_PERSON}|{_SELF_PERSON}|{FAMILY_PERSON}|{OTHER_PERSON}|{NAMED_PERSON})(?:に対して|に対し|への)")

_CARE_ACTOR = re.compile(
    r"(?:が|は)[ \t　]*(?:(?:入浴|排泄|食事|更衣|移乗|歩行)?介助|訪問"
    r"|(?:体温|血圧|脈拍|SpO2)(?:を)?(?:測定|測っ|測り|計測)|検温)"
    r"(?:しました|した|しています|している|た|ました)?[ \t　]*(?=$|[。！？!?;；\n])", re.I)

_SCOPE_HEADING = re.compile(
    rf"(?m)^[ \t　]*(?:[【［\[](.*?)[】］\]]|([^\n:：]{{1,24}})[:：]|"
    rf"({_COMPOUND_PERSON}|{_SELF_PERSON}|{FAMILY_PERSON}|{OTHER_PERSON}|過去|既往|現在|予定|目標|参考|基準)[ \t　]*$)[ \t　]*")

_REPORTING = re.compile(r"(?:より|から|が(?:報告|連絡|説明|相談|話)|は(?:報告|連絡|説明|相談|話))")

NOW_MARK = r"現在|今も|今は|本日|今日"
CURRENT_MARK = re.compile(rf"{NOW_MARK}|(?<!に)(?<!に引き)続いて|持続|(?:昨日|先週|先月)から|(?:昨日|先週|先月)より")
_CONTINUING = re.compile(r"持続|続いて|残って")
# Closed forms of the target's own predicate: a time word right before it, or right after it a
# time word and/or an affirmative presence/continuation that ends the predicate. Another noun or
# predicate in between never lends its time, and any other ending (はいません, おりません) is unknown.
_LEADING_CURRENT = re.compile(rf"(?:{CURRENT_MARK.pattern})(?:は|も|に|の)?[、,\s　]*$")
_TARGET_PREDICATE = re.compile(
    rf"(?:は|が|も)?[\s　]*(?:(?:いたしました|しました|した|して|し)(?:が|けど|けれど(?:も)?)?[、,\s　]*)?"
    rf"(?P<now>{CURRENT_MARK.pattern})?(?:は|も)?[\s　]*"
    rf"(?:(?P<cont>(?:{_CONTINUING.pattern})(?:して)?(?:いる|います|おり(?:ます)?)?)"
    rf"|あり(?:ます)?|ある|(?:みられ|見られ)(?:る|ます)?)"
    rf"(?=[。！？!?;；\n、,]|$|が|けど|けれど)")

HISTORICAL_MARK = r"過去|既往|以前(?!から|より)|先月(?!から|より)|先週(?!から|より)|昨年|一昨年"
_NONCURRENT_MARK = re.compile(HISTORICAL_MARK)

_MEASURED_PAST_MARK = re.compile(rf"(?:{PAST_MARK})(?!から|より)")

_SENTENCE_PAST_LEAD = re.compile(rf"[ \t　]*(?:{PAST_MARK})(?!から|より)(?:は|に|の|も)?[、,]")

_CONDITIONAL_MARK = re.compile(
    r"もし(?!ま(?:した|す|せん|しょう)|"
    r"て(?:いる|います|いない|いません|いた|いました|おり|おら|もら|下さい|ください|頂|いただ|ほしい|欲しい|くれ|しま|(?=$|[。！？!?、,\s]))|"
    r"た(?:い|が|こと|ため|為|ので|後|と(?:報告|連絡|記載)|(?=$|[。！？!?、,\s]))|"
    r"ない|なく(?!ても)|なかった|よう|ろ|もら(?:う|い|った)|らせ|らべ|っかり)|"
    r"万一|万が一|(?:場合|とき|(?<![0-9０-９一二三四五六七八九十])(?<!採血)(?<!測定)(?<!検査)(?<!服用)(?<!投与)(?<!訪問)(?<!往診)時)(?:は|には|に)|"
    r"なら(?!ない|なく|なかった|れ|ず|ぬ)|たら(?!しい)|れば")

# A standing order's comparator on a number (SpO2 90%以下で酸素開始) is a threshold, not a reading;
# 以下で推移/経過/安定 still reports the patient's own course. It conditions only its own clause
# (no break between it and the span), never a later measured value or request after a 、.
_THRESHOLD_MARK = re.compile(
    r"(?<=[0-9０-９%％℃度台LgＬ分回])[ \t　]*(?:(?:以上|以下|未満|超)"
    r"(?:で(?!推移|経過|安定|維持|続|変動|あ|し|す)|は|なら|の?(?:場合|時|とき))"
    r"|(?:を超え|を下回|を切)(?:る|た|った)?(?:と(?!の|こ)|なら|場合|時|とき))")

_UNCERTAIN_ADDITIVE = re.compile(
    r"もし(?:て(?:下さい|ください|頂|いただ|ほしい|欲しい|くれ)|たい|たこと|"
    r"なくては(?:ならない|いけない|だめ|ダメ|駄目)|ないと(?:ならない|いけない|だめ|ダメ|駄目)|"
    r"ま(?:した|す|せん(?:でした)?)(?:か|でしょうか))")

# Causal から is not a question; indirect questions (したか確認) still are.
_QUESTION = re.compile(r"(?:しました|した|します|していました|している|しています|しません|しませんでした|です|でした)"
                       r"(?:か|でしょうか)(?!ら)|かどうか")

# A bare もし stays conditional unless it is visibly additive も＋し after a noun
# (清拭もし、 / 採血もしておき / もしくは) with no consequent anywhere later in the sentence.
_ADDITIVE_MOSHI = re.compile(r"(?<=[一-龥々ァ-ヶーA-Za-z0-9])もし(?=[、,]|て|た|ま|くは|ながら|つつ)")
_CONSEQUENT = re.compile(r"[^。！？!?\n]*?(?:れば|ければ|たら|なら|ても|場合|とき|際)")


def _has_condition(body, start, end, span=None):
    for match in _CONDITIONAL_MARK.finditer(body, start, end):
        if (not match.group().startswith("もし") or not _ADDITIVE_MOSHI.match(body, match.start())
                or _CONSEQUENT.match(body, match.end())):
            return True
    for match in _THRESHOLD_MARK.finditer(body, start, end):
        if span is None:
            return True
        gap = body[span:match.start()] if match.start() >= span else body[match.end():span]
        if _SCOPE_BREAK.search(gap) is None:
            return True
    return False


# A period ends a clause only when it closes a value, so 120/80. ends its
# sentence while 80.5, a.m. and ... stay inside the clause they belong to.
# 「昨日、1. 体温38.5℃」's 1. is a list number, not a value end: a period does
# not break when its 1-2 digit run opens right after a hard separator (with
# optional spacing) — but 「血圧 80.」's space before a value is ordinary
# spacing. Widths are enumerated because look-behind must be fixed width.
_PERIOD_BREAK = (
    r"(?<=\d)"
    r"(?<![、,。:：;；！？!?\n]\d)(?<![、,。:：;；！？!?\n][\s　]\d)"
    r"(?<![、,。:：;；！？!?\n][\s　][\s　]\d)"
    r"(?<![、,。:：;；！？!?\n]\d\d)(?<![、,。:：;；！？!?\n][\s　]\d\d)"
    r"(?<![、,。:：;；！？!?\n][\s　][\s　]\d\d)"
    r"[.．](?!\d)"
)
_SCOPE_BREAK = re.compile(rf"[。！？!?;；\n、,]|{_PERIOD_BREAK}|しかし|ただし|だが|けれど(?:も)?|(?<![一-龥ぁ-んァ-ヶ])一方(?:で)?(?=$|[、, \t　])")

_REASON_CUE = re.compile(r"至急|緊急|救急|搬送|急変|意識|反応|呼吸|SpO2|血圧|体温|発熱|高熱|疼痛|痛み|[胸腹頭背腰]痛|苦し|出血|転倒|死亡|逝去|心肺|酸素|けいれん|痙攣|脱水|嘔吐|吐血|血尿|冷汗|(?:BP|BS|Glu)\s*\d", re.I)

def person_scope(person, patient_name):
    # 「同居の娘さん」: _NAMED_PERSON also takes の, so read its relation tail, not the whole as a name.
    if re.fullmatch(rf"(?:.+の)?(?:{FAMILY_PERSON})(?:ご本人|本人)?(?:自身)?", person):
        return "family"
    if re.fullmatch(rf"(?:{OTHER_PERSON})(?:ご本人|本人)?(?:自身)?", person):
        return "other"
    alias = person.removesuffix("自身").removesuffix("ご本人").removesuffix("本人").removesuffix("さん").removesuffix("様")
    alias = re.sub(r"\s+", "", alias)
    name = re.sub(r"\s+", "", patient_name) if isinstance(patient_name, str) else ""
    # Strip an explicit time modifier, never a の inside another person's name.
    known_name = bool(name) and (alias == name or re.fullmatch(
        rf"(?:{CURRENT_MARK.pattern})の{re.escape(name)}", alias) is not None)
    return "patient" if re.fullmatch(_SELF_PERSON, person) or known_name else "unknown"

@functools.lru_cache(maxsize=32)
def _scope_puncts(body):
    """Positions of the single-character _SCOPE_BREAK marks, cached per body."""
    return tuple(m.start() for m in re.finditer(rf"[。！？!?;；、,\n]|{_PERIOD_BREAK}", body))

def _axis12_invalid_colon_label(label, after):
    """Numeric time/ratio and URL colons are not conservative field labels."""
    return bool(re.search(r"(?:^|[\s　])[0-9０-９]+(?:[./-][0-9０-９]+)*$", label.strip())
                or label.strip().casefold() in ("http", "https") or after.lstrip().startswith("//"))


def _axis12_colon_heading(body, match):
    """(valid, has_inline_value) for a gen12 colon heading candidate."""
    if match[2] is None:
        return True, False
    colon = re.search(r"[:：]", body[match.start():match.end()])
    if colon is None:
        return True, False
    label = match[2].strip()
    colon_end = match.start() + colon.end()
    line_end = body.find("\n", colon_end)
    if line_end < 0:
        line_end = len(body)
    value = body[colon_end:line_end]
    if _axis12_invalid_colon_label(label, value):
        return False, bool(value.strip())
    return True, bool(value.strip())



_AXIS12_FIELD_LABEL = re.compile(r"([^\n、,。:：]{1,24})[:：]")
_AXIS12_MEASUREMENT_START = re.compile(rf"(?:{_VITAL_OWNER})\s*(?:は|が|[0-9０-９])", re.I)
_AXIS12_LIST_START = re.compile(r"(?:[・●◦◆◇*-]|[①-⑳]|\(?\d{1,2}\)|\d{1,2}[.)])")


def _axis12_field_label_at(body, pos):
    """Whether pos starts a conservative field label followed by a colon."""
    match = _AXIS12_FIELD_LABEL.match(body, pos)
    if match is None:
        return False
    label = match[1]
    after = body[pos + match.end():]
    return not _axis12_invalid_colon_label(label, after)


def _axis12_measurement_at(body, pos):
    return _AXIS12_MEASUREMENT_START.match(body, pos) is not None


def _axis12_continuation_line(line):
    stripped = line.lstrip(" \t　")
    return bool(stripped) and (len(stripped) != len(line)
                               or _AXIS12_LIST_START.match(stripped) is not None)


def _axis12_planned_field_end(body, match):
    """End of a gen12 planned field with an inline value; commas enumerate inside the field."""
    colon = re.search(r"[:：]", body[match.start():match.end()])
    if colon is None:
        return match.end()
    content = match.start() + colon.end()
    line_end = body.find("\n", content)
    if line_end < 0:
        line_end = len(body)
    for delimiter in re.finditer(r"[、,]", body[content:line_end]):
        pos = content + delimiter.end()
        while pos < line_end and body[pos] in " \t　":
            pos += 1
        if _axis12_field_label_at(body, pos) or _axis12_measurement_at(body, pos):
            return pos
    pos = line_end
    while pos < len(body):
        next_start = pos + 1
        next_end = body.find("\n", next_start)
        if next_end < 0:
            next_end = len(body)
        if not _axis12_continuation_line(body[next_start:next_end]):
            return next_start
        pos = next_end
    return len(body)


@functools.lru_cache(maxsize=32)
def _axis12_planned_ranges(body):
    """(start, end) spans covered by gen12 planned fields with inline values."""
    ranges = []
    for match in _SCOPE_HEADING.finditer(body):
        label = (match[1] or match[2] or match[3] or "").strip()
        valid, inline_value = _axis12_colon_heading(body, match)
        if valid and inline_value and re.search(r"予定|目標|参考|基準", label):
            ranges.append((match.start(), _axis12_planned_field_end(body, match)))
    return tuple(ranges)


def _axis12_planned_time_applies(body, mark_start, target_start):
    """Whether a planned word in a gen12 value-carrying field still covers target_start."""
    containing = next((span for span in _axis12_planned_ranges(body) if span[0] <= mark_start < span[1]), None)
    return containing is None or containing[0] <= target_start < containing[1]


@functools.lru_cache(maxsize=32)
def _scope_events(body, patient_name, provider_fields, axis_version=11):
    """Collect span-independent person/period events once per body, sorted by position, for patient_source_scope."""
    events, assignments = [], []
    # _REPORTING/_CLINICAL_ACTOR are matched in place (pos), never on a copied tail.
    stops = [m.start() for m in re.finditer(rf"[。！？!?;；\n]|{_PERIOD_BREAK}", body)]
    for match in _SCOPE_HEADING.finditer(body):
        label = (match[1] or match[2] or match[3] or "").strip()
        valid_heading, inline_value = _axis12_colon_heading(body, match) if axis_version >= 12 else (True, False)
        if not valid_heading:
            continue
        if (provider_fields and (
                re.fullmatch(r"(?:.*(?:担当(?:医師|看護師|薬剤師|ケアマネ|スタッフ|職員)|主治医|診療医)(?:名|氏名|名前)?"
                             r"|(?:医師|看護師|薬剤師|ケアマネ)(?:名|氏名|名前))", label)
                or (match[2] is not None and re.fullmatch(r".+(?:医師|看護師|薬剤師|ケアマネ)", label)))
                and not re.search(rf"{FAMILY_PERSON}|本人|自身|自分|症状|状態|体調|既往|病歴|受診|入院|退院|体温|血圧|服薬", label)):
            assignments.append(match.span())
            continue  # Provider assignment/signature fields do not own the patient's schedule.
        # A report-source heading is not the clinical subject below it.
        if re.fullmatch(rf"(?:{FAMILY_PERSON}|{OTHER_PERSON}|{NAMED_PERSON})(?:から|より)", label):
            continue
        # 【ヘルパー報告】: a staff report heading names its writer, not the subject.
        if re.fullmatch(rf"(?:{STAFF_PERSON})(?:から|より)?の?(?:報告|記録|連絡|申し送り)", label):
            continue
        if re.fullmatch(rf"{_COMPOUND_PERSON}|{NAMED_PERSON}", label):
            events.append((match.start(), person_scope(label, patient_name), None))
        elif re.search(OTHER_PERSON, label):
            events.append((match.start(), "other", None))
        elif re.search(FAMILY_PERSON, label):
            events.append((match.start(), "family", None))
        elif re.search(_SELF_PERSON, label):
            events.append((match.start(), "patient", None))
        if re.search(r"過去|既往|以前", label):
            events.append((match.start(), None, "past"))
        elif re.search(r"予定|目標|参考|基準", label):
            if not (axis_version >= 12 and match[2] is not None and inline_value):
                events.append((match.start(), None, "planned"))
        elif re.search(r"現在|現状|本日|本人|患者", label):
            events.append((match.start(), None, "current"))
    for match in _PERSON.finditer(body):
        if any(left <= match.start() < right for left, right in assignments):
            continue
        person = match["person"]
        tail = match.start() + len(person)
        if _REPORTING.match(body, tail) and not re.fullmatch(_SELF_PERSON, person) and not re.fullmatch(_COMPOUND_PERSON, person):
            continue
        if (re.fullmatch(STAFF_PERSON, person)
                and _CLINICAL_ACTOR.match(body, tail)):
            k = bisect.bisect_left(stops, match.start())
            before = body[stops[k - 1] + 1 if k else 0:match.start()]
            k = bisect.bisect_left(stops, tail)
            after = body[tail:stops[k] if k < len(stops) else len(body)]
            if _CLINICAL_RECIPIENT.search(before) and not re.search(r"自身|自分", after):
                continue  # A prescribing/measuring clinician is the actor, not the recipient.
        # Only a complete care/measurement action names the actor rather than the owner.
        # Self-measurement, illness and modified/ambiguous clauses keep the staff owner.
        if re.fullmatch(CARE_WORKER, person) and _CARE_ACTOR.match(body, tail):
            continue
        subject = person_scope(person, patient_name)
        events.append((match.start(), subject, None))
    for match in _BARE_OWNER.finditer(body):
        if not any(left <= match.start() < right for left, right in assignments):
            events.append((match.start(), person_scope(match["person"], patient_name), None))
    return tuple(sorted(events, key=lambda event: event[0]))

def _source_scope_axes(body, start, end, *, patient_name=None, default="patient", provider_fields=False,
                         measurement=False, axis_version=11):
    """Parse the existing person and period axes without collapsing either one."""
    if not isinstance(body, str) or not 0 <= start < end <= len(body):
        return "unknown", "unknown"
    # Non-str names never match (_person_scope), so None keeps the cache key hashable.
    events = list(_scope_events(body, patient_name if isinstance(patient_name, str) else None,
                                bool(provider_fields), axis_version))  # already sorted by position
    # Owner phrases and break words never span these marks, so only the span's own clause is scanned.
    puncts = _scope_puncts(body)
    marks = bisect.bisect_left(puncts, start - 1)  # `$` may sit before a trailing newline at start-1
    owner = _DIRECT_OWNER.search(body, puncts[marks - 1] + 1 if marks else 0, start)
    if owner is not None:  # after equal positions, as a stable sort of an appended event
        bisect.insort_right(events, (owner.start(), person_scope(owner["person"], patient_name), None),
                            key=lambda event: event[0])
    scope, period = default, "current"
    for position, subject, phase in events[:bisect.bisect_right(events, start, key=lambda event: event[0])]:
        if subject is not None:
            scope = subject
        if phase is not None:
            period = phase
    if axis_version >= 12 and any(left <= start < right for left, right in _axis12_planned_ranges(body)):
        period = "planned"
    # Qualifiers are evaluated in the span's own source clause, not from an
    # unrelated patient's/history sentence elsewhere in the same message.
    marks = bisect.bisect_left(puncts, start)
    left = puncts[marks - 1] + 1 if marks else 0
    left = max((m.end() for m in _SCOPE_BREAK.finditer(body, left, start)), default=left)
    right = _SCOPE_BREAK.search(body, end)
    clause = body[left:right.start() if right else len(body)]
    sentence = max((m.end() for m in re.finditer(rf"[。！？!?;；\n]|{_PERIOD_BREAK}", body[:start])), default=0)
    condition_start = max((m.end() for m in _SCOPE_BREAK.finditer(body, sentence, start)
                           if m.group() not in "、,"), default=sentence)
    if _has_condition(body, condition_start, right.start() if right else len(body), start):
        return scope, "conditional"
    if (_QUESTION.search(clause) or right is not None and body[right.start()] in "？?"):
        return scope, "unknown"
    if _UNCERTAIN_ADDITIVE.search(clause):
        return scope, "unknown"
    if period != "current" and not CURRENT_MARK.search(clause):
        return scope, period
    sentence = max((m.end() for m in re.finditer(rf"[。！？!?\n]|{_PERIOD_BREAK}", body[:start])), default=0)
    if measurement and CURRENT_MARK.search(clause) and (
            _NONCURRENT_MARK.search(clause) or _MEASURED_PAST_MARK.search(clause)):
        # 「昨日の体温38.5℃と本日の体温36.5℃」: one clause with both times — each reading
        # takes the nearest time word written before it within the clause
        before = body[left:start]
        nearest = max([(m.end(), "past") for rx in (_NONCURRENT_MARK, _MEASURED_PAST_MARK)
                       for m in rx.finditer(before)]
                      + [(m.end(), "current") for m in CURRENT_MARK.finditer(before)], default=None)
        if nearest is not None:
            return scope, nearest[1]
    if (_NONCURRENT_MARK.search(clause)
            or (measurement and (_MEASURED_PAST_MARK.search(clause)
                                 or _SENTENCE_PAST_LEAD.match(body, sentence, start)))) \
            and not (CURRENT_MARK.search(clause) or URGENT_REQUEST.search(clause)):
        return scope, "past"
    if re.search(r"(?:予定|目標|参考|基準)(?:の|は|値|:|：)", clause) and not CURRENT_MARK.search(clause):
        return scope, "planned"
    return scope, "current"

def patient_source_scope(body, start, end, *, patient_name=None, default="patient", provider_fields=False,
                         measurement=False):
    """Preserve the legacy scope projection for existing current-state consumers."""
    subject, period = _source_scope_axes(body, start, end, patient_name=patient_name, default=default,
                                        provider_fields=provider_fields, measurement=measurement)
    return subject if subject != "patient" or period == "current" else period


def assertion_start(body, start):
    """Start of the target's own assertion: its sentence part, from the nearest explicit owner."""
    left = max(body.rfind(mark, 0, start) for mark in "。！？!?;；\n") + 1
    left = max((m.end() for m in _SCOPE_BREAK.finditer(body, left, start)
                if m.group() not in "、,"), default=left)
    # A later explicit owner begins a new assertion, not the earlier person's time.
    owners = list(_PERSON.finditer(body, left, start))
    return owners[-1].start() if owners else left


def assertion_stop(body, end, limit):
    """End of the target's own assertion before ``limit``: a later explicit owner starts another one."""
    owner = _PERSON.search(body, end, limit)
    return owner.start() if owner else limit


def _target_predicate(body, end, limit):
    return _TARGET_PREDICATE.match(body, end, assertion_stop(body, end, limit))


def target_continuing(body, end, limit):
    """Whether the target's own predicate states that it continues."""
    match = _target_predicate(body, end, limit)
    return bool(match and match["cont"])


def source_current(body, start, end, limit):
    """Whether the target's own predicate states it as current; an unknown form is not current."""
    if _LEADING_CURRENT.search(body[assertion_start(body, start):start]):
        return True
    match = _target_predicate(body, end, limit)
    return bool(match and (match["now"] or match["cont"]))


def axis_version_for_extraction(extract_version):
    """Map a stored extraction generation to the source-axis rules used when it was made."""
    return extract_version if type(extract_version) is int and extract_version >= 12 else 11


def source_axes(body, start, end, *, default="patient", axis_version=11):
    """Return independent reported person and period axes for a grounded assertion."""
    subject, period = _source_scope_axes(body, start, end, default=default, axis_version=axis_version)
    if period in ("conditional", "unknown"):
        return subject, period
    left = assertion_start(body, start)
    before = body[left:start]
    if _has_condition(body, left, start, start):
        return subject, "conditional"
    times = [(m.end(), "current") for m in CURRENT_MARK.finditer(before)]
    times += [(m.end(), "past") for rx in (_NONCURRENT_MARK, _MEASURED_PAST_MARK)
              for m in rx.finditer(before)]
    times += [(m.end(), "planned") for m in re.finditer(r"明日|翌日|来週|来月|予定|計画", before)
              if axis_version < 12 or _axis12_planned_time_applies(body, m.start(), start)]
    if times:
        period = max(times)[1]
    stop = _SCOPE_BREAK.search(body, end)
    tail = body[start:stop.start() if stop else len(body)]
    if re.search(r"予定|計画|検討中|見込み", tail) and not CURRENT_MARK.search(tail):
        period = "planned"
    return subject, period


def source_assertion_span(body, surface, *, anchor=None):
    """Locate a unique or explicitly bound target and its existing source-clause boundaries."""
    if not isinstance(body, str) or not isinstance(surface, str):
        return None
    if anchor is None:
        span = locate_quote_span(body, surface)
    else:
        if (not isinstance(anchor, (list, tuple)) or len(anchor) != 2
                or any(type(n) is not int for n in anchor)
                or not 0 <= anchor[0] < anchor[1] <= len(body)):
            return None
        text = body[anchor[0]:anchor[1]]
        span = anchor if locate_quote_span(text, surface) == (0, len(text)) else None
    if span is None:
        return None
    start, end = span
    marks = _scope_puncts(body)
    before = bisect.bisect_left(marks, start)
    left = marks[before - 1] + 1 if before else 0
    left = max((m.end() for m in _SCOPE_BREAK.finditer(body, left, start)), default=left)
    right = _SCOPE_BREAK.search(body, end)
    return left, right.start() if right else len(body)


def source_resolution(body, start, end, *, target_end=None):
    """Read explicit target-bound symptom resolution independently of negation and time."""
    if (not isinstance(body, str) or any(type(v) is not int for v in (start, end, target_end))
            or not 0 <= start < target_end <= end <= len(body)):
        return None
    tail = body[target_end:end]
    if (re.search(REPORTED_ABSENCE, tail)
            or re.match(r"[、,]?\s*" + REPORTED_ABSENCE, body[end:])):
        return None
    if re.search(r"[?？]|かどうか|(?:か|でしょうか)[。\s]*$|予定|計画|見込み|なら|場合|たら|とき|れば|"
                 r"かもしれ|疑い|不明|未確認|ではない|じゃない|ない(?:こと|わけ|訳)はない", tail):
        return None
    lead = r"^(?:は|が|も|を)?(?:現在|今は|本日|今日|まだ|既に|すでに)?\s*"
    not_resolved = (r"(?:(?:消失|消退|解消)(?:して(?:いない|いません|おらず|いなかった)|し(?:ない|ません)|"
                    r"(?:を|は|が|も)?認め(?:ず|ない|ません))|治ま(?:って(?:いない|いません|おらず)|らない|りません))")
    if re.search(lead + not_resolved, tail):
        return False
    resolved = (r"(?:(?:消失|消退|解消)(?:しました|した|しています|している|済み|を認めました|を認めた)|"
                r"治ま(?:りました|った|っています|っている))(?=$|[。．！!、,\s])")
    return True if re.search(lead + resolved, tail) else None


def current_medication_continuation(tail):
    """Recognize a complete affirmative current-use continuation after a medication action."""
    return re.fullmatch(r"し(?:て)?(?:服用|内服|使用|投与)(?:しています|している|中(?:です)?)[。．\s]*", tail) is not None


def source_polarity(body, start, end, *, target_end=None, medication=False):
    """Return direct target-bound negation, affirmation or unknown without defaulting omitted polarity."""
    if (not isinstance(body, str) or type(target_end) is not int
            or not 0 <= start < target_end <= end <= len(body)):
        return None
    tail = body[target_end:end]
    sentence_end = re.search(r"[。！？!?;；\n]", tail)
    if sentence_end is not None:
        end = target_end + sentence_end.start()
        tail = body[target_end:end]
    first_clause = re.split(r"[、,]", tail, maxsplit=1)[0]
    if (_QUESTION.search(first_clause)
            or "," not in tail and "、" not in tail and end < len(body) and body[end] in "？?"):
        return None
    if re.search(r"ではない|じゃない|ない(?:こと|わけ|訳)はない|かもしれ|不明|疑い", tail):
        return None
    lead = r"^(?:は|が|も|を)?(?:現在|今は|特に|全く)?"
    negative = r"(?:なし|無し|ない|なく|ありません|認めず|認めません|認められない|見られない|みられません|して(?:いない|いません)|されて(?:いない|いません)|しない|しません|せず)"
    positive = r"(?:あり|有り|ある|出現|持続|続いて|認める|しています|している|しました|した(?!い|ら|場合|とき|予定|つもり)|済み)"
    if medication:
        from extract_schema import RX_DOSE, RX_PARTICLE
        lead = "^" + RX_PARTICLE + RX_DOSE + RX_PARTICLE + r"(?:で)?"
        negative = r"(?:(?:服用|内服|使用|投与)(?:は|を|も)?(?:して(?:いない|いません)|せず|しない|しません)|飲(?:んで(?:いない|いません)|まず|まない|みません)|使(?:わず|わない|って(?:いない|いません)))"
        positive = r"(?:服用|内服|使用|投与)(?:中|しています|している|した|しました)"
    value = True if re.search(lead + negative, tail) else False if re.search(lead + positive, tail) else None
    if value is None:
        return None
    # Only repeat statements about the same named clinical target can conflict.
    target = re.search(rf"(?:{_CLINICAL_OWNER})$", body[start:target_end], re.I)
    if target is not None:
        original_owner = _source_scope_axes(body, start + target.start(), target_end)[0]
        for index, occurrence in enumerate(re.finditer(re.escape(target.group()), tail, re.I)):
            if index >= 64:
                return None
            other_start = target_end + occurrence.start()
            other_end = target_end + occurrence.end()
            other_owner = _source_scope_axes(body, other_start, other_end)[0]
            if (original_owner in ("patient", "family", "other") and other_owner in ("patient", "family", "other")
                    and original_owner != other_owner):
                continue
            later = tail[occurrence.end():]
            other = True if re.search(lead + negative, later) else False if re.search(lead + positive, later) else None
            if other is not None and other != value:
                return None
    return value


def patient_urgency_quotes(body, quotes, *, patient_name=None, default="patient"):
    """Keep only source-located patient quotes; another person's urgency remains in the original record."""
    kept, scopes = [], []
    for quote in quotes:
        span = locate_quote_span(body, quote) if isinstance(quote, str) and quote.strip() else None
        if span is None:
            scopes.append("unknown")
            continue
        cuts = sorted({span[0], span[1], *[m.end() for m in _SCOPE_BREAK.finditer(body, *span)],
                       *[m.start() for m in _PERSON.finditer(body, *span)]})
        pieces = [(left, right, patient_source_scope(body, left, right, patient_name=patient_name, default=default))
                  for left, right in zip(cuts, cuts[1:]) if body[left:right].strip()]
        if pieces and all(scope == "patient" for _, _, scope in pieces):
            text = body[span[0]:span[1]]
            scopes.append("patient")
            if text not in kept:
                kept.append(text)
            continue
        for left, right, scope in pieces:
            text = body[left:right].strip()
            if not text or (len(cuts) > 2 and not _REASON_CUE.search(text)):
                continue
            scopes.append(scope)
            if scope == "patient" and text not in kept:
                kept.append(text)
    return kept, scopes

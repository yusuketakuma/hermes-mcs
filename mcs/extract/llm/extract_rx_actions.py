"""本文の処方変更（開始・中止・増減量など）の語と薬剤名の結び付きを読み、抽出の欠落を見つける。"""
import re

import clinical_scope
import rules_message
import extract_schema
from extract_request_cues import _CLAUSE_MARK, _clause_start


# v1 rx_actions' own change words. Each is met by its own action only: a generic
# 変更 states no direction, and an increase or decrease keeps its direction.
_RX_WORDS = {"start": "開始|追加|再開|導入", "stop": "中止|停止|終了|中断|休薬", "decrease": "減量",
             "increase": "増量", "change": "変更(?!なし)"}

_RX_ANY = "|".join(_RX_WORDS.values())

# 変更なし states no change: never a change to cover, but kept as a position so an
# extracted change of that drug has nothing to rest on (Aは変更なし beside A/change)
_RX_NO_CHANGE = r"変更(?:なし|無し)"

# A non-current change is denied, done, planned or weighed right at its own word:
# 中止しません, 中止しなかった, 中止はしない, 変更無し, 中止済み, 開始予定, 中止は見送り.
# A later predicate (中止し経過観察予定) or earlier text (副作用なしで) is something else.
# いたし/致し (開始いたします) is a polite form of し: it keeps the meaning that follows
_RX_VERB = r"(?:を|は|も|が|の)?\s*(?:いた|致)?(?:し|する|して|され)?"

_RX_NOT_CURRENT = (_RX_VERB +
                   r"(?:ない|なく|なかっ|ません|せず|無し|なし|不要|予定|検討|見送|拒否|ありません"
                   # 中止を撤回, 開始を取り消し, 中止を取りやめ: the change is withdrawn
                   r"|撤回|取り?消|取消|取り?やめ|とりやめ|白紙"
                   # 中止していません, 中止されていない (not 開始しています: ongoing, current)
                   r"|て?い(?:ない|ません|なかっ)"
                   # できる/出来る states no done change (中止できません, できるか確認中, できます,
                   # できましたか, できたら) except its plain affirmative past (中止できました, できた)
                   r"|(?:でき|出来)(?!ました(?!か)|た(?!か|ら|ろう))"
                   # a question asks nothing either: 開始しますか, 中止しましたか
                   r"|ますか|ましたか|たか|でしょうか|か[？?])")

# 開始予定, 開始を検討: not done, but no denial either (a planned item may state it)
_RX_UNDECIDED = _RX_VERB + r"(?:予定|検討)"
# 中止する予定はありません, 中止を検討していません: a denied plan is no plan.  Each optional part owns its
# trailing blanks, so a run of blanks before the sentence mark is read once.
_RX_PLAN_DENIED = re.compile(
    r"\s*(?:(?:は|も|が)\s*)?(?:(?:あり|し|して|され)\s*)?(?:ない|ません|なし|無し|て?い(?:ない|ません|なかっ))")

# A requested, consulted or not yet done change is checked as planned, never as done:
# 開始してください, 追加を相談, 開始します
_RX_PLANNED = (_RX_VERB + r"(?:(?:主治医|処方医|医師|薬剤師|看護師)(?:へ|に)\s*)?"
               r"(?:ください|下さい|ほしい|欲しい|お願い|相談|依頼|(?:処方)?提案|ます(?!た|か))")

# 明日から架空薬Aを開始: a future time in the change's own clause
_RX_FUTURE = r"明日|明後日|来週|来月|今後|次回|後日|翌日|今度|週明け"

# 明日の退院に備えて本日開始しました: a nearer current time decides
_RX_NOW = r"本日|今日|昨日|昨夜|今朝|先ほど|先程|現在|先日|今回"

# 中止薬, 開始薬, 追加薬: the word is part of a noun, not a change
_RX_NOUN_AFTER = r"薬|剤"

# a name inside a longer one (架空薬A in 架空薬AA, 薬ZA in 架空薬ZA) is no occurrence of it;
# a form after it (アムロジピン錠) is
_RX_NAME_CHAR = r"[A-Za-zＡ-Ｚａ-ｚ0-9０-９ァ-ヶー一-龠々]"


# a class label before the product (降圧薬アムロジピン, 抗菌薬セフトリアキソン)
_RX_CLASS = (r"(?:降圧|抗菌|抗生|睡眠|鎮痛|解熱鎮痛|解熱|抗凝固|抗血小板|利尿|緩下|抗精神病|抗うつ"
             r"|抗不安|抗てんかん|抗アレルギー|糖尿病|整腸|制吐)(?:薬|剤)")


def _rx_bounded(name, text):
    """``name`` occurs in ``text`` as itself, not only inside a longer word."""
    return any(not re.match(_RX_NAME_GOES_ON, text[m.end():]) and not _rx_glued(text[:m.start()])
               for m in re.finditer(re.escape(name), text))


def _rx_glued(before):
    """The text before a name runs into it (架空 before 薬ZA); a time word written
    straight before a drug (本日架空薬A) does not."""
    return bool(re.search(_RX_NAME_CHAR + "$", before) and not re.search(
        rf"(?:{_RX_NOW}|{_RX_FUTURE}|当日|毎日|同日|{_RX_CLASS})$", before))

# AとBを開始, A5mgと架空薬Bを開始: a listing particle beside a known drug (and its dose)
_RX_LIST = r"(?:と|や|・|及び|および)"

_RX_NAME_GOES_ON = (rf"(?!錠|散|液|軟膏|テープ|カプセル|注|点眼|貼付|{extract_schema.RX_DOSE_ONE}|{_RX_ANY}|内服|服用|投与"
                    r"|及び)" + _RX_NAME_CHAR)

_RX_ADMIN = r"(?:の(?:投与|内服|服用|使用|投薬|処方)\s*(?:を|は|も|が)?\s*)?"

_RX_ACTOR = (r"(?:(?:主治医|医師|先生|看護師|薬剤師|訪問医|母|父|妻|夫|娘|息子|家族|本人)"
             r"(?:が|より|の判断で)\s*)?")

_RX_ADVERB = (r"(?:(?:(?:本日|今日|昨日|今朝|明日|明後日|来週|来月|今後|次回|後日|翌日|今度|週明け)"
              r"(?:から|より|に)?|先ほど|先程|いったん|一旦|一時|再度|再び|すぐに?|直ちに"
              r"|既に|すでに|新たに|新規に)\s*(?:[、，,]\s*)?)?")

# Aは副作用のため中止, Aは発疹が出たので中止: the reason sits between the drug and its change
_RX_CAUSE = r"(?:[^\s。！？、を]{1,12}?(?:のため|ため|ので)\s*、?\s*)?"

_RX_BETWEEN = _RX_ADMIN + _RX_CAUSE + _RX_ACTOR + _RX_ADVERB

# 2.5mgから5mgへ増量, 1日2回から1回へ減量: a regimen range between the drug and its word
_RX_AMOUNT = r"(?:1日|一日)?\s*[0-9０-９.．]+\s*(?:mg|μg|mcg|g|mL|ml|錠|%|単位|回|包|枚|滴|カプセル)"

_RX_RANGE = rf"(?:(?:{_RX_AMOUNT})\s*から\s*)?(?:{_RX_AMOUNT})\s*(?:へ|に|まで)?\s*"

# AとB, A、B: a listing separator between two named drugs
_RX_SEP = r"(?:と|や|・|及び|および|、|，|,)"

# 服薬指導, 投薬管理: medication services, not drugs
_RX_SERVICE = r"(?:服薬|投薬|薬剤|与薬|薬)(?:指導|管理|支援|確認|相談|説明|調整|カレンダー)"

_RX_WORD_CODE = {w.split("(")[0]: c for c, rx in _RX_WORDS.items() for w in rx.split("|")}

_RX_CONFLICT = {"start", "stop", "decrease", "increase", "change"}

# Aと共に運動療法を開始: A accompanies; the change's object is what follows
_RX_ALONG = r"と(?:共に|ともに|同時に|一緒に|いっしょに|併せて|あわせて)"

# an unnamed object reads as a medication only with v1's own medication words
_RX_MED_WORD = r"薬|処方|内服|外用|点眼|貼付|錠|剤|坐薬|座薬|注射"


def _rx_med_like(text):
    """An unnamed object reads as a medication: v1's medication words or a dose."""
    text = re.sub(_RX_SERVICE, "", text)
    return bool(re.search(_RX_MED_WORD, text) or re.search(extract_schema.RX_DOSE_ONE, text))


def _rx_objects(region, spans, code):
    """The change word's objects among named drug spans, right to left, with each
    one's role: None, "from" (AからB / AをBに変更) or "to". A drug under another
    predicate (Aを継続しBを中止) is no object. Also returns the region spans of
    listed neighbours that are no known drug but read as a medication (架空薬Aと架空薬Bを)."""
    objects, missed = [], []
    for s, e in reversed(spans):
        rest = region[e:]
        if not objects:
            to = code == "change" and re.fullmatch(extract_schema.RX_DOSE + r"\s*[へに]\s*", rest)
            listed = re.match(extract_schema.RX_DOSE + r"\s*" + _RX_LIST + r"\s*", rest)
            if to or re.fullmatch(extract_schema.RX_DOSE + extract_schema.RX_PARTICLE + _RX_BETWEEN + f"(?:{_RX_RANGE})?", rest):
                objects.append((s, e, "to" if to else None))
            elif listed:
                # Aと<unknown>(と<unknown>…)を開始: A is listed; each unknown member is
                # a drug only if it reads as one
                tail = e + listed.end()
                missed += [(tail + m.start(), tail + m.end())
                           for m in re.finditer(r"(?:(?!" + _RX_LIST + r").)+", region[tail:])
                           if _rx_med_like(m.group(0))]
                objects.append((s, e, None))
            continue
        ns, _, role = objects[-1]
        between = region[e:ns]
        # AとBを, A、Bを, 本人のAと母のBを: the next drug's own owner may follow the separator
        if re.fullmatch(extract_schema.RX_DOSE + r"\s*" + _RX_SEP + r"\s*(?:[^\s、，,をはもがのと]{1,10}の)?\s*", between):
            objects.append((s, e, role))
        elif role == "to" and re.fullmatch(extract_schema.RX_DOSE + r"\s*(?:から|を)\s*", between):
            objects.append((s, e, "from"))
    if objects:
        first = objects[-1][0]
        before = re.search(_RX_LIST + r"\s*$", region[:first])
        if before:
            # <unknown>とAを開始
            word = re.search(r"[^、をはもがの\s]*$", region[:before.start()])
            if _rx_med_like(word.group(0)):
                missed.append(word.span())
    return objects, missed


def _named_in(text, names):
    """Names written in ``text``, longest first, so 架空薬A inside 架空薬AA is not a second drug."""
    found, taken = [], []
    for name in sorted(names, key=len, reverse=True):
        for m in re.finditer(re.escape(name), text):
            if not any(m.start() < e and s < m.end() for s, e in taken):
                taken.append(m.span())
                if name not in found:
                    found.append(name)
    return found


def _rx_positions(hints, names, body):
    """Change words to check, as (start, end, code, unknown): every v1 rx_action
    located in the body, plus a known drug written directly before a change word that
    v1 did not hint (本人のカロナールを中止: no medication keyword beside the brand).
    ``unknown`` marks a fallback whose source word is longer than the known name
    (ロナール in カロナール, カロナールA in カロナールAA): a drug never extracted."""
    seen = set()
    for act in hints.get("rx_actions") or []:
        code = act.get("action") if isinstance(act, dict) else None
        ctx = act.get("ctx") if isinstance(act, dict) else None
        word = _RX_NO_CHANGE if code == "no_change" else _RX_WORDS.get(code)
        if not word or not isinstance(ctx, str) or not ctx:
            continue
        # v1 cuts ctx RX_CTX_BACK characters before its change word
        words = [m for m in re.finditer(word, ctx) if m.start() <= rules_message.RX_CTX_BACK]
        for found in re.finditer(re.escape(ctx), body) if words else ():
            start = found.start() + words[-1].start()
            if re.match(_RX_NOUN_AFTER, body[found.start() + words[-1].end():]):
                continue
            if start not in seen:
                seen.add(start)
                yield start, found.start() + words[-1].end(), code, False
    for name in sorted(names, key=len, reverse=True):
        rx = (re.escape(name) + f"((?:{_RX_NAME_GOES_ON})*)" + extract_schema.RX_DOSE + extract_schema.RX_PARTICLE + _RX_BETWEEN
              + f"(?:{_RX_RANGE})?" + r"(" + _RX_NO_CHANGE + "|" + _RX_ANY + r")")
        for m in re.finditer(rx, body):
            code = "no_change" if re.fullmatch(_RX_NO_CHANGE, m.group(2)) else _RX_WORD_CODE.get(m.group(2))
            if code and m.start(2) not in seen and not re.match(_RX_NOUN_AFTER, body[m.end(2):]):
                seen.add(m.start(2))
                yield m.start(2), m.end(2), code, bool(m.group(1)) or _rx_glued(body[:m.start()])


def _rx_bindings(hints, names, body, *, every=False, ground=False):
    """Each patient-current rule change word's objects, as (name, allowed actions,
    (clause start, clause end, planned)); a planned change (requested, consulted,
    future) is met by a planned med, a done one by a current or past med. A name of None is an unnamed object; a listed neighbour that reads
    as a medication but is no known drug yields ("?", ...), a drug never extracted.
    With ``every`` the denied, past and other-person changes are kept too, so a
    caller can count every change the source states for a drug. With ``ground`` the
    patient's past and undecided (予定, 検討) changes are kept, as planned for the
    latter, to support an extracted action; denials, conditions and other people's
    changes never do. The span also carries the change word's own position."""
    # The shared scope reads 時に in と同時に as a condition; for the change's own
    # scope it accompanies like と一緒に (same length, so positions hold)
    scoped = body.replace("と同時に", "と一緒に")
    # 入院時に開始しました: an event time of a done change reads as a condition (時に) to the
    # shared scope; it is the day of that event (same length, so positions hold)
    scoped = re.sub(r"(?<=入院|退院|転院|来院|受診|往診|訪問|手術|診察)時に(?=[^。！？]*?(?:しました|した[。、]|しています))",
                    "当日", scoped)
    carry = {}      # sentence head -> (end of its last change word, that change's drugs)
    for start, end, code, unknown in sorted(_rx_positions(hints, names, body)):
        if code == "no_change" and not every:
            continue        # no change asks nothing and supports no extracted change
        head = max(body.rfind(c, 0, start) for c in "。！？!?;；\r\n") + 1
        tail = re.search(r"[。！？!?;；\r\n]", body[end:])
        tail = end + tail.start() if tail else len(body)
        mark = re.search(_CLAUSE_MARK, body[end:tail])
        lead = head + _clause_start(body[head:start])
        close = end + mark.start() if mark else tail
        while True:
            # から and 、 are no clause break inside AからBへ変更, 2.5mgから5mgへ増量,
            # 明日から開始 or A5mg、Bを開始: the drug before them belongs to this change
            joined = (re.search(extract_schema.RX_DOSE + "から$", body[head:lead]) if code == "change" else None)
            joined = (joined if joined and body[head:head + joined.start()].endswith(tuple(names))
                      else re.search(f"(?:{_RX_AMOUNT}|{_RX_FUTURE}|{_RX_NOW})\\s*から$", body[head:lead])
                      or re.search(extract_schema.RX_DOSE + (
                          extract_schema.RX_PARTICLE + _RX_BETWEEN if re.fullmatch(_RX_BETWEEN, body[lead:start]) else "")
                          + r"\s*[、，,]$", body[head:lead])
                      # 副作用のため中止: a reason followed directly by the change (an actor or
                      # adverb at most) keeps the drug before it; an object after the reason
                      # (架空薬Bを, 運動療法を) is that change's own
                      or (re.search(r"(?:のため|ため|ので)\s*、?$", body[head:lead])
                          if re.fullmatch(r"\s*" + _RX_ACTOR + _RX_ADVERB, body[lead:start]) else None))
            if not joined or not (re.search(r"(?:から|ため|ので)\s*、?$", joined.group(0))
                                  or body[head:head + joined.start()].endswith(tuple(names))):
                break
            previous = lead
            lead = head + _clause_start(body[head:head + joined.start()])
            if lead >= previous:
                break
        # a condition, history or plan qualifies the whole clause (もし…場合, 以前に…);
        # whose drug it is, is decided per drug below (本人のAと母のBを開始)
        clause_scope = clinical_scope.patient_source_scope(scoped, start, end)
        not_current = bool(re.match(_RX_NOT_CURRENT, body[end:close]))
        weighed = re.match(_RX_UNDECIDED, body[end:close])
        undecided = bool(weighed) and not _RX_PLAN_DENIED.match(body, end + weighed.end(), close)
        denied = not_current and not undecided
        if ground and (denied or clause_scope in ("conditional", "unknown")):
            continue            # history and 予定 may support an item; a denial or condition not
        if not (every or ground) and (not_current or clause_scope in ("conditional", "past", "unknown")):
            continue
        # から is no break for a time (明日から), but 通院予定ですが、 is another clause
        breaks = list(re.finditer(r"ので|ため|けど|けれど|が、|、", body[head:start]))
        asked = re.match(_RX_PLANNED, body[end:close])
        # "consult" (追加を相談) is no instruction: it is checked but never repaired
        when = body[head + (breaks[-1].end() if breaks else 0):start]
        future = [m.start() for m in re.finditer(_RX_FUTURE, when)]
        now = [m.start() for m in re.finditer(_RX_NOW, when)]
        planned = ("consult" if asked and re.search(r"相談|提案", asked.group(0)) else bool(
            asked or undecided or clause_scope == "planned" or (future and (not now or future[-1] > now[-1]))))
        # this change word's objects: AとBを開始 names two, Aを開始しBも開始 one each
        prior = list(re.finditer(_RX_ANY, body[lead:start]))
        base = lead + (prior[-1].end() if prior else 0)
        region = body[base:start]
        if not every and re.search(r"の\s*" + _RX_SERVICE + extract_schema.RX_PARTICLE + "$", region):
            continue            # A5mgの服薬指導を開始: the service starts, not the drug (still counted,
                                # so an extracted start of the drug finds no ground)
        along = list(re.finditer(_RX_ALONG, region))
        if along:
            base, region = base + along[-1].end(), region[along[-1].end():]
        spans = []
        for name in _named_in(region, names):
            spans += [(m.start(), m.end(), name) for m in re.finditer(re.escape(name), region)
                      if not _rx_glued(body[:base + m.start()])]
        spans = sorted({(s, e) for s, e, _ in spans if not any(
            s2 <= s and e <= e2 and (s2, e2) != (s, e) for s2, e2, _ in spans)})
        objects, missed = _rx_objects(region, spans, code)
        # a missed neighbour counts only as the patient's (本人のAと母のBを開始: B is the mother's)
        if any(every or clinical_scope.patient_source_scope(scoped, base + max(
                [ms] + [ms + m.end() for m in re.finditer(r"の[ \t　]*", region[ms:me])]), base + me) == "patient"
               for ms, me in missed):
            yield "?", set(), (lead, close, planned, denied, start)
        # Aを開始後、中止 / Aを開始し、その後中止: the same sentence's last drugs carry over
        before = carry.get(head)
        carried = (not objects and not along and before and before[0] <= start and re.fullmatch(
            r"(?:後|し|して|した後)?\s*[、,]?\s*(?:その後|そののち|後に|のち|続けて|続いて)?\s*[、,]?\s*",
            body[before[0]:start]) and before[1])
        if carried:
            for name in carried:
                yield name, {code}, (lead, close, planned, denied, start)
            carry[head] = (end, carried)
            continue
        if not objects and unknown:
            # only a fragment of a longer source word is known: that drug was never extracted
            if every or clinical_scope.patient_source_scope(scoped, start, end) == "patient":
                yield "?", set(), (lead, close, planned, denied, start)
            continue
        if not objects:
            if along:
                # 本人Aと共に架空薬Bを開始 asks for B; Aと共に運動療法を開始 asks nothing
                if _rx_med_like(region) and (every or clinical_scope.patient_source_scope(
                        scoped, base, start) == "patient"):
                    yield "?", set(), (lead, close, planned, denied, start)
                continue
            if not every and not _rx_med_like(body[lead:close]):
                continue    # リハビリを開始, or a neighbouring clause's drug (…内服中。心停止)
            objects = [(None, None, None)]
        kept = []
        for s, e, role in objects:
            name = region[s:e] if s is not None else None
            # each drug's own owner decides it: the nearest の before it, read up to the
            # drug itself (本人の架空薬Aと母の架空薬Bを開始 keeps A, 母の付き添いで本人の架空薬A keeps A)
            at, until = (base + s, base + e) if name else (start, end)
            last = list(re.finditer(r"の[ \t　]*", body[lead:at]))
            # the patient's own past (以前にAを開始) may support an item, never another person's
            if not every and any(clinical_scope.patient_source_scope(scoped, a, until) not in (
                    ("patient", "past", "planned") if ground else ("patient",))
                                 for a in ([lead + last[-1].end()] if last else []) + [at]):
                continue
            if name:
                kept.append(name)
            # AからBへ / AをBに変更: the source drug stops and the destination starts;
            # a generic change on either would leave the replaced drug active
            allowed = {"from": {"stop"}, "to": {"start"}}.get(role, {code})
            yield name, allowed, (lead, close, planned, denied, start)
        carry[head] = (end, kept)


def _rx_names(v, hints):
    """Candidate names from rules and the model, without confirming their drug category.

    A rule's class label (降圧薬アムロジピン) never outranks the product name."""
    def named(items):
        return [m["name"] for m in items or [] if isinstance(m, dict) and isinstance(m.get("name"), str) and m["name"]]
    return {re.sub("^" + _RX_CLASS + "(?=.)", "", n) for n in named(hints.get("medications"))} | set(named(v.get("meds")))


def _rx_action_names(names, hints, body):
    """Names with independent medication cues for adding or replacing an action."""
    rule_names = _rx_names({}, hints if isinstance(hints, dict) else {})
    # A model-only name may invite review, but cannot justify a new medication action.
    return {name for name in names if _rx_bounded(name, body) and (
        name in rule_names or _rx_med_like(name) or any(
            not _rx_glued(body[:m.start()]) and (
                re.match(extract_schema.RX_DOSE_ONE, body[m.end():]) or re.search(_RX_CLASS + r"\s*$", body[:m.start()]))
            for m in re.finditer(re.escape(name), body)))}


def _rx_covering(v, planned=False):
    """Meds that may state a change: verified, explicitly the patient's, not denied,
    and done (current or past) or, for a planned change, planned."""
    return [med for med in v.get("meds") or [] if isinstance(med, dict)
            and med.get("subject") == "patient" and not med.get("negated")
            and not med.get("unverified")
            and med.get("status") in (("planned",) if planned else ("current", "past"))
            and isinstance(med.get("name"), str) and med["name"]
            and isinstance(med.get("evidence"), str) and med["evidence"]]


def _rx_grounds(hints, names, body):
    """Named patient changes an extracted action may rest on (history and 予定 count;
    denials, withdrawals, conditions and other people's changes do not)."""
    return [(t, ok, lead, close, pl) for t, ok, (lead, close, pl, *_) in _rx_bindings(
        hints, names, body, ground=True) if t not in (None, "?")]


def _rx_grounded(med, grounds, body):
    """The med's action rests on a named change of that drug in a fitting state: planned
    for a planned one, and a done (even historical) stop is past (以前に中止: stop/past)."""
    return any(
        med["action"] in ok and t == med["name"]
        and (med.get("status") == "planned") == bool(pl)
        and (pl or med["action"] != "stop" or med.get("status") == "past")
        and any(m.start() < close and m.end() > lead for m in re.finditer(re.escape(med["evidence"]), body))
        for t, ok, lead, close, pl in grounds)


def _rx_action_gaps(v, hints, body):
    """Patient-current rule change words whose clause no extracted patient med states.

    A name alone never covers a change: every drug named since the clause's
    previous change word needs its own verified patient med with the matching
    action, quoted over the clause, and no action its sentence never states.
    A listed drug the extraction never named keeps the gap open. Other people,
    past, planned and denied changes ask nothing."""
    names = _rx_names(v, hints)
    bindings = list(_rx_bindings(hints, names, body))
    # every extracted action needs a change the source states for that drug and does
    # not deny (Bは内服中 beside Aを中止 grounds no stop of B); history still counts,
    # but a denial (中止しません) or no change word at all grounds nothing
    # only a named patient object proves its action: an unnamed one (心停止 beside the
    # drug) or another person's or a conditional change proves nothing
    stated_any = list(_rx_bindings(hints, names, body, every=True))
    grounds = _rx_grounds(hints, names, body)
    if stated_any and any(
            med.get("action") in _RX_CONFLICT and not _rx_grounded(med, grounds, body)
            for planned in (False, True) for med in _rx_covering(v, planned)):
        return ["本文の薬剤の開始・中止・変更候補が未収載か異なる操作です。原文で再確認してください"]
    # a repair keeping a fragment (ロナール beside カロナール) beside the right name
    # still names a drug the source never writes on its own
    if bindings and any(med.get("action") in _RX_CONFLICT and med["name"] in body
                        and not _rx_bounded(med["name"], body)
                        for planned in (False, True) for med in _rx_covering(v, planned)):
        return ["本文の薬剤の開始・中止・変更候補が未収載か異なる操作です。原文で再確認してください"]
    # 架空薬Aを開始し、架空薬Aを中止: every action the source binds to that same drug,
    # done and planned apart, so a requested stop never excuses a recorded done stop
    stated = {}
    for target, allowed, (_, _, planned, _, _) in bindings:
        stated.setdefault((target, bool(planned)), set()).update(allowed)
    for target, allowed, (lead, close, planned, _, at) in bindings:
        # an unnamed object (Aを内服中に心停止) is matched to no drug: fail closed
        mine = [med for med in _rx_covering(v, planned) if target is not None
                and med["name"] == target
                and any(m.start() < close and m.end() > lead
                        for m in re.finditer(re.escape(med["evidence"]), body))]
        # an item of the other state (done beside a planned change, or planned beside a
        # done one) contradicts unless the source states that action in that state too
        others = [med for med in _rx_covering(v, not planned)
                  if target is not None and med["name"] == target
                  and any(m.start() < close and m.end() > lead
                          for m in re.finditer(re.escape(med["evidence"]), body))]
        if any(med.get("action") in _RX_CONFLICT - stated.get((med["name"], not planned), set())
               for med in others):
            return ["本文の薬剤の開始・中止・変更候補が未収載か異なる操作です。原文で再確認してください"]
        if planned == "consult":
            # 追加を相談: a planned item is enough, with no action; a planned action the
            # consultation does not name (相談した追加に中止) still contradicts it
            if not mine or any(med.get("action") in _RX_CONFLICT - allowed
                               - stated.get((med["name"], True), set()) for med in mine):
                return ["本文の薬剤の開始・中止・変更候補が未収載か異なる操作です。原文で再確認してください"]
            continue
        # a wrong action kept beside the right one is a contradiction, not a repair;
        # a done stop is past (中止しました), so a stop still current contradicts it.
        # An item wrong here may be right for another change of the same drug
        # (開始し、中止し、その後開始: one start past, one current), so it contradicts
        # only when no change of that drug and action takes it
        def right_somewhere(med):
            # the other change must be one the item's own quote covers: a narrow quote of
            # 再開 never borrows the earlier occurrence's past start
            return any(t == target and med.get("action") in ok and pl == planned
                       and _rx_right(med, ok, pl, _rx_later(bindings, t, pl, st))
                       and any(m.start() < cl and m.end() > ld
                               for m in re.finditer(re.escape(med["evidence"]), body))
                       for t, ok, (ld, cl, pl, _, st) in bindings)
        right = [_rx_right(med, allowed, planned, _rx_later(bindings, target, planned, at)) for med in mine]
        if (not any(right)
                or any(med.get("action") in allowed and not ok and not right_somewhere(med)
                       for med, ok in zip(mine, right))
                # 中止しました beside a neutral current item: readers take the last item of a
                # drug, so the neutral one would keep the stopped drug current
                or (not planned and "stop" in allowed and any(
                    med.get("action") in (None, "none") and med.get("status") == "current" for med in mine))
                or any(med.get("action") in _RX_CONFLICT - allowed - stated.get((med["name"], bool(planned)), set())
                       for med in mine)):
            return ["本文の薬剤の開始・中止・変更候補が未収載か異なる操作です。原文で再確認してください"]
    return []


def _rx_later(bindings, target, planned, at):
    """{"stop"} when the source stops ``target`` after the change at ``at``
    (開始し、その後中止: the start may be past); 中止し、その後開始 restarts it."""
    return {"stop"} if any(t == target and "stop" in ok and pl == planned and st > at
                           for t, ok, (_, _, pl, _, st) in bindings) else set()


def _rx_right(med, allowed, planned, later=()):
    """The med states the bound change: its action, and for a done change its status:
    a stop is past; a start or a dose change current unless ``later`` holds a stop the
    source states after it (架空薬Aを開始し、その後中止: both past)."""
    action, status = med.get("action"), med.get("status")
    return action in allowed and (planned or (
        status == "past" if action == "stop"
        else status == "current" or (status == "past" and "stop" in later)))

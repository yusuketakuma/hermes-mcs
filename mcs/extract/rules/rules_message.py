"""投稿本文を規則で読み、extract_v1 の構造化結果（症状・依頼・予定・服薬期間など）を作る。"""
import re
from datetime import datetime

import clinical_events
import clinical_scope
import clinical_urgency
import clinical_values
import extract_schema
from patient_context import extract_context

# ---------- patterns ----------

# Only particles, fillers, time words or further listed symptoms may sit between a
# symptom and its negation, so 「発熱・疼痛なし」「発熱は本日はなし」 are negated while
# 「痛みが取れない」「食欲不振で食べられない」「発熱あり、疼痛なし」 keep 発熱 positive, and
# a negated negation (「ないわけではない」) stays positive.
_LISTED_SYMPTOM = "|".join(map(re.escape, sorted(clinical_scope.SYMPTOMS, key=len, reverse=True)))
_SYMPTOM_NEGATION = re.compile(
    r"さ?(?:[はもがの]|の?訴え|症状|等|など|特に|本日|今日|今回|現在|今朝|夜間|日中|明らかな|[ \t　]"
    r"|[・/／、とや](?:" + _LISTED_SYMPTOM + r"))*"
    r"(?:なし|無し|なく|無く|ありません|ない|なかった|無かった|無い|ございません"
    r"|認めず|認めない|認めません|認めなかった|認められず|認められない|認められません|認められなかった"
    r"|[見み]られず|[見み]られない|[見み]られません|[見み]られなかった|見受けられ(?:ず|ない|ません)|見当たらない"
    r"|出て(?:いない|いません|おらず)"
    r"|否定(?!でき|しきれ|し(?:難|がた|ない|ません)|されない|されず)|[(（][-−－][)）])"
    # 「なくはない」「なくもない」 negate the negation: the symptom stays
    r"(?!(?:では|じゃ)(?:ない|ありません)|わけ(?:では|じゃ)(?:ない|ありません)|[はも](?:ない|ありません))")
_SYMPTOM_DRUG_CLASS = re.compile(r"止め|薬")
# Same contingency reading as semantic_extraction._symptom_names: a PRN condition
# in a medication sentence that reports no current use or course.
_SYMPTOM_CONTINGENCY = re.compile(r"\s*(?:の)?(?:時(?!間|刻|期|点|々)|とき(?!どき))(?:に|には|は|のみ|だけ)?")
_SYMPTOM_PRN_MED = re.compile(r"薬|処方|内服|服用|服薬|使用|頓用|頓服|投与|mg|錠|包|坐薬|座薬|外用|貼付|飲(?:む|ん|み)")
# a use that already happened, or an injury at the event (転倒時に打撲), reports the symptom
_SYMPTOM_REPORTED = re.compile(
    r"(?:使用|服用|内服|頓服|投与|貼付|塗布|挿入|吸入)"
    r"(?:した|しました|済|して(?:い|お)|中|あり|し(?=[、,。]|解熱|効果|軽快|改善|$))"
    r"|効果(?:あり|あっ|なし|乏し)|奏効|解熱(?!剤|薬)|(?:軽快|改善)(?:し|あり)"
    r"|飲んだ|飲みました|飲んで(?:い|お)|現在|持続|続いて|悪化|強い"
    r"|打撲|受傷|骨折|出血|負傷|外傷|怪我|けが|ケガ")


def symptom_is_drug_class(body, end):
    """Return whether a symptom mention names a drug class."""
    return bool(_SYMPTOM_DRUG_CLASS.match(body, end))


def _symptom_as_medication(body, end):
    """True when the symptom word only names a drug class or the condition of a PRN instruction."""
    if symptom_is_drug_class(body, end):
        return True
    tail = re.split(r"[。！？!?;；\n]", body[end:], maxsplit=1)[0]
    return bool(_SYMPTOM_CONTINGENCY.match(tail) and _SYMPTOM_PRN_MED.search(tail)
                and not _SYMPTOM_REPORTED.search(tail))


def symptom_matches(body):
    """End offsets of symptom mentions that are neither directly negated nor drug-class names."""
    found = {}
    for s in clinical_scope.SYMPTOMS:
        ends = [m.end() for m in re.finditer(re.escape(s) + ("(?!定)" if s == "不安" else ""), body)
                if not _SYMPTOM_NEGATION.match(body, m.end())
                and not symptom_is_drug_class(body, m.end())]
        if ends:
            found[s] = ends
    return found


_ADHERENCE = ("残薬", "飲み忘れ", "飲み残し", "未使用", "服薬不良",
              "アドヒアランス", "一包化", "お薬カレンダー", "自己注射",
              "残あり", "残なし")








_REQUESTS = ((r"ご?確認(?:を|お願い|ください|をお願い)", "confirm"),
             (r"(?:ご)?連絡(?:ください|をお願い|いただき)", "contact"),
             (r"共有(?:いたします|します|をお願い|させて)", "share"),
             (r"お願い(?:いたします|します|申し上げ)", "request"),
             (r"教えて(?:ください|いただけ|欲しい)", "ask"),
             (r"報告(?:いたします|します|をお願い)", "report"))

# Each optional part owns the blanks after it, so a long run of blanks is read once: with adjacent blank
# runs around optional parts, one post full of spaces after a vital held the collection tick for minutes.
_VITAL_CHANGE_AFTER = re.compile(
    r"[ \t　]*(?:(?:[%％℃度]|mmHg)[ \t　]*)?(?:(?:→|⇒|->|から)[ \t　]*\d"
    # その後/再検 change a vital only when a reading follows (その後90%), not a duration (その後30分)
    r"|(?:[、,][ \t　]*)?(?:その後|再検(?:で|にて|時)?)[ \t　]*\d+(?:[.．]\d+)?[ \t　]*(?:[%％℃度/／]|mmHg))")
_MED_CTX = re.compile(r"薬|処方|内服|外用|点眼|貼付|mg|錠|剤|坐薬|座薬|注射")
# rx_actions keep at most RX_ACTIONS_CAP entries, each ctx starting RX_CTX_BACK chars before its word
RX_ACTIONS_CAP = 10
RX_CTX_BACK = 14
# date range like 8/17-9/6 or 9/24-10/7 (med periods)
_MED_PERIOD = re.compile(
    r"(?<![\d/])(?:(\d{4})/)?(\d{1,2}/\d{1,2})"
    r"\s*[-–~〜]\s*(?:(\d{4})/)?(\d{1,2}/\d{1,2})(?!\d)")
# Facility/provider names and service explanations are not encounter evidence.
ENCOUNTER_CUE = clinical_events.ENCOUNTER_CUE


# The weekday part, when present, owns the blanks after it (see _VITAL_CHANGE_AFTER): 120/80 reads as a date start.
_VISIT_DATE = re.compile(
    r"(?:(\d{4})[-/年])?(\d{1,2})[/月](\d{1,2})日?[　\s]*"
    r"(?:(?:[(（][月火水木金土日]?[)）]?|[月火水木金土日][)）]?|[)）])[　\s]*)?(?:訪問(?:診療)?|診察|往診)")
_NEXT_VISIT_HEAD = (
    r"(?:次回|次の)[ \t　]*(?:の[ \t　]*)?(?:(?:訪問診療|訪問|往診|診察)"
    r"[ \t　]*(?:の[ \t　]*)?(?:予定(?:日(?:時)?)?|日時|日程|日)?|予定(?:日(?:時)?)?|日時|日程)"
    r"[ \t　]*(?:は|が)?[ \t　]*[:：]?[ \t　、,]*")
_NEXT_PLANNED = re.compile(
    rf"(?:(?P<scheduled>{_NEXT_VISIT_HEAD})(?P<newline>\r?\n[ \t　]*)?|次回[^。！？!?;；\r\n]{{0,8}}?)"
    r"(?<!\d)(?:(?P<year>\d{4})[-－/／年])?(?P<month>\d{1,2})[-－/／月](?P<day>\d{1,2})(?!\d)日?"
    r"(?:[ \t　]*[（(][月火水木金土日](?:曜(?:日)?)?[）)])?")
# The leading blank runs are possessive: nothing after them starts with a blank or a comma that they could give back.
_NEXT_CANCELLED = re.compile(
    r"^[ \t　、,（(]*+(?:\d{1,2}[:：時](?:\d{1,2}分?)?[ \t　]*+)?"
    r"(?:の|に)?(?:訪問(?:診療)?|往診|診察)?(?:予定(?:していました|していた)?)?(?:です|でした)?(?:が|は|を)?"
    r"[ \t　、,]*(?:中止|キャンセル|延期|未定)")
_PLAN_DATE = re.compile(
    r"(?<!\d)(?:(?P<year>\d{4})[-－/／年])?(?P<month>\d{1,2})[-－/／月](?P<day>\d{1,2})(?!\d)日?"
    r"(?:[ \t　]*[（(][月火水木金土日](?:曜(?:日)?)?[）)])?")
_PLAN_MOVED = re.compile(r"[ \t　]*(?P<word>→|⇒|->|から)[ \t　]*(?=(?:\d{4}[-－/／年])?\d{1,2}[-－/／月]\d)")
# 決まりました/なりました/決定しました announce a plan; 実施します/実施予定 are not done either.
_PLAN_DONE = re.compile(
    r"済|実施(?!しま|いたしま|致しま|予定)|(?<!決まりま)(?<!なりま)(?<!決めま)(?<!決定しま)した(?![いらく])"
    r"|でした|行いました|伺いました")
_PLANNED_BEFORE = re.compile(r"次回|予定(?!通り|どおり)|明日|明後日|今度|来週")
# 予定通りなら (conditional) right before the date, beyond the 6-char window
_PLANNED_IF = re.compile(r"予定(?:通り|どおり)なら[　\s、,，]*$")
_PLANNED_AFTER = re.compile(r"[　\s]*(?:(?:の|を)[　\s]*)?(?:予定|します|いたします|致します)")


def _next_planned_matches(body):
    """Keep explicit upcoming dates in their own schedule field, excluding cancelled or other-person plans."""
    for match in _NEXT_PLANNED.finditer(body):
        if match["newline"] and not re.match(
                r"[ \t　]*(?:(?:[01０１]?\d|[2２][0-3０-３])[:：時][0-5０-５]\d分?[ \t　]*)?(?:\r?\n|$)",
                body[match.end():]):
            continue
        if (re.search(r"中止|キャンセル|延期|未定", body[match.start():match.start("month")])
                or _NEXT_CANCELLED.match(body[match.end():])):
            continue
        scopes = (clinical_scope.patient_source_scope(body, start, match.end(), provider_fields=True)
                  for start in (match.start(), match.start("year") if match["year"] else match.start("month")))
        if any(scope in ("family", "other", "unknown", "past", "conditional") for scope in scopes):
            continue
        sentence = re.split(r"[。！？!?\n]", body[match.end():], maxsplit=1)[0]
        # The loose 次回… arm also catches done or earlier dates (次回分は11/10に処方済み, 前回11/1と同じ).
        if not match["scheduled"] and (re.search(r"前回|済|実施", body[match.start():match.start("month")])
                                       or _PLAN_DONE.search(sentence)):
            continue
        moved = _PLAN_MOVED.match(body, match.end())
        if moved and (moved["word"] != "から" or re.search(r"変更|変わ", sentence)):  # 11/20から11/27まで is a span
            # 11/20→11/27に変更: the old date is superseded; take the new one only when it is the last.
            new = _PLAN_DATE.match(body, moved.end())
            if new is None or _PLAN_MOVED.match(body, new.end()):
                continue
            yield new
            continue
        if re.match(r"[ \t　]*(?:(?:を|が)[ \t　]*)?変更", sentence):
            continue  # 次回訪問11/20変更: changed without a new date
        yield match


_YEAR_WRAP_DAYS = 62


def _ymd(month: int, day: int, year: int | None,
         posted: datetime | None = None,
         mode: str = "past") -> str | None:
    """Resolve an M/D (no year) against the post date. `mode`:
      'past'   — event already happened (visit_date): never after posted
      'future' — planned date (next_planned): never before posted
      'any'    — explicit year or neutral
    Year wraps are resolved by shifting the year, not by guessing (Oracle
    B26): a same-year date within _YEAR_WRAP_DAYS on the wrong side of the
    post is an already-passed (or not yet reached) date and gives None; a
    farther one is a year wrap (posted 11/20, 次回 2/15 -> next February)."""
    if year is None:
        return None
    years = (year,) if mode == "any" else (year, year + 1, year - 1)
    for y in years:
        try:
            d = datetime(y, month, day).date()
        except ValueError:
            continue
        if posted is None or mode == "any":
            return d.isoformat()
        if mode == "future" and d < posted.date():
            continue        # push to next year
        if mode == "past" and d > posted.date():
            continue        # pull to last year
        same = _md_date(month, day, year)
        if y != year and same is not None and abs((same - posted.date()).days) <= _YEAR_WRAP_DAYS:
            return None     # an already-passed (or not yet reached) date, not a year wrap
        return d.isoformat()
    return None


def _md_date(month: int, day: int, year: int):
    try:
        return datetime(year, month, day).date()
    except ValueError:
        return None


def _period_dates(a, b, start_year, end_year, posted, context):
    start_md = tuple(map(int, a.split("/")))
    end_md = tuple(map(int, b.split("/")))
    wraps = end_md < start_md
    if start_year or end_year:
        sy = int(start_year) if start_year else int(end_year) - wraps
        ey = int(end_year) if end_year else sy + wraps
        start, end = _md_date(*start_md, sy), _md_date(*end_md, ey)
        return (start, end) if start and end and start <= end else (None, None)
    if posted is None:
        return None, None
    candidates = [(_md_date(*start_md, y), _md_date(*end_md, y + wraps))
                  for y in (posted.year - 1, posted.year, posted.year + 1)]
    candidates = [(s, e) for s, e in candidates if s and e]
    day = posted.date()
    if re.search(r"予定|開始予定|投与予定", context):
        candidates = [(s, e) for s, e in candidates if e >= day]
    if not candidates:
        return None, None
    def distance(pair):
        return max((pair[0] - day).days, (day - pair[1]).days, 0)
    candidates.sort(key=distance)
    if len(candidates) > 1 and distance(candidates[0]) == distance(candidates[1]):
        return None, None
    return candidates[0]




def extract_message(body: str, posted_at: str) -> dict:
    """Extract source-bound clinical events and legacy rule classification tags."""
    out: dict = {"v": 1}
    year = None
    posted = None
    try:
        posted = datetime.fromisoformat(posted_at)
        year = posted.year
    except (ValueError, TypeError):
        pass

    # --- events ---
    event_patterns = {
        "visit": r"訪問(?:し|した|時|実施|致し)",
        "exam": ENCOUNTER_CUE + "|" + clinical_events.OUTPATIENT_CUE,
        "admission": r"入院", "discharge": r"退院|出院|退所|退館",
        "eol": r"看取り|終末期|逝去|お亡くなり|亡くなっ|死亡|臨終|永眠",
        "care": r"デイ|ショートステイ|ケアプラン|要介護|介護度",
    }
    cues = {kind: re.compile(pattern) for kind, pattern in event_patterns.items()}
    nominated = [kind for kind, cue in cues.items() if cue.search(body)]
    events, records, _ = clinical_events.normalize_events(nominated, None, body, cues=cues)
    if records:
        out["event_records"] = records
    event_mentions = [{"event": record["kind"], "scope": record["subject"],
                       "evidence": record["evidence"]}
                      for record in records if record["subject"] in ("family", "other", "unknown")]
    # These rule-only classification tags are separate from clinical occurrences.
    tags = set()
    for tag, pattern in {
        "adherence": r"残薬|服薬|服用|一包化", "medication": r"処方|変更|開始|中止|減量|増量",
    }.items():
        for match in re.finditer(pattern, body):
            scope = clinical_scope.patient_source_scope(body, match.start(), match.end())
            if scope in ("family", "other", "unknown"):
                event_mentions.append({"event": tag, "scope": scope, "evidence": match[0]})
            else:
                tags.add(tag)
    if event_mentions:
        out["event_mentions"] = event_mentions
    if re.search(r"写真|画像|添付", body):
        tags.add("media_ref")
    if events or tags:
        out["events"] = sorted(set(events) | tags)

    # --- visit date (first M/D preceding 訪問/診察) — a past event ---
    # A planned mention (次回10/5訪問予定) is not a visit that happened:
    # resolving it "past" would fabricate a date one year back.
    planned = list(_next_planned_matches(body))
    for m in _VISIT_DATE.finditer(body):
        # the look-behind stays inside the date's own sentence
        pre = re.split(r"[。．\n!！?？]",
                       body[max(0, m.start() - 6):m.start()])[-1]
        if _PLANNED_BEFORE.search(pre) \
                or _PLANNED_IF.search(body, 0, m.start()) \
                or _PLANNED_AFTER.match(body, m.end()) \
                or any(plan["scheduled"] and plan.start() <= m.start() < plan.end()
                       for plan in _NEXT_PLANNED.finditer(body)):
            continue
        d = _ymd(int(m.group(2)), int(m.group(3)),
                 int(m.group(1)) if m.group(1) else year,
                 posted, "any" if m.group(1) else "past")
        if d:
            out["visit_date"] = d
        break

    # --- next planned date — a FUTURE date ---
    if planned:
        m = planned[0]
        d = _ymd(int(m["month"]), int(m["day"]),
                 int(m["year"]) if m["year"] else year,
                 posted, "any" if m["year"] else "future")
        if d:
            out["next_planned"] = d

    # --- med periods (date ranges, typically regimens) ---
    pers = []
    for pm in _MED_PERIOD.finditer(body):
        sy, a, ey, b = pm.groups()
        # the range must sit in a medication context — a bare date span
        # (shift schedule, visit window) is not a regimen (F07)
        ctx = body[max(0, pm.start() - 60):pm.end() + 60]
        if not _MED_CTX.search(ctx):
            continue
        s, e = _period_dates(a, b, sy, ey, posted, ctx)
        period = {"raw": pm.group(0)}
        if s and e:
            period.update(start=s.isoformat(), end=e.isoformat())
        pers.append(period)
    if pers:
        out["med_periods"] = pers

    # --- medications (name + dose) ---
    meds = []
    for name, dose, unit in extract_schema.MEDICATION_TOKEN.findall(body):
        if unit in ("mg", "μg", "mcg", "g", "mL", "%") and len(name) >= 2:
            meds.append({"name": name, "dose": dose + unit})
    if meds:
        seen, uniq = set(), []
        for x in meds:
            k = x["name"] + x["dose"]
            if k not in seen:
                seen.add(k)
                uniq.append(x)
        out["medications"] = uniq[:20]

    # --- rx change actions (ctx must look medication-related, else a
    # generic 開始/中止 like 食事開始 is a false positive) ---
    acts = []
    for m in re.finditer(r"(変更なし|変更|開始|中止|減量|増量|追加|停止|終了)",
                         body):
        s = m.group(1)
        ctx = body[max(0, m.start() - RX_CTX_BACK):m.end() + 4]
        before = body[max(0, m.start() - 10):m.start()]
        if not (_MED_CTX.search(ctx)
                or re.search(r"[ァ-ヶー・]{3,}$", before)):
            continue
        code = {"変更なし": "no_change", "開始": "start", "追加": "start",
                "中止": "stop", "停止": "stop", "終了": "stop",
                "減量": "decrease", "増量": "increase"}.get(s, "change")
        acts.append({"action": code, "ctx": ctx.strip()})
    if acts:
        out["rx_actions"] = acts[:RX_ACTIONS_CAP]

    # --- vitals ---
    # The latest labelled reading of a vital is its current value (朝 BT36.5 夕 BT38.0 -> 38.0).
    # A latest reading followed by an unlabelled change (98%から88%, 36.5℃→38.2℃) is not
    # current and the rule cannot read the new value, so it keeps none for that vital.
    latest, mentions = {}, []
    for k, pat in clinical_values.VITAL_PATTERNS.items():
        for m in re.finditer(pat, body):
            scope = clinical_scope.patient_source_scope(body, m.start(), m.end(), measurement=True)
            values = clinical_values.vital_match_values(k, m)
            mentions.append({"scope": scope, "values": values, "evidence": m.group(0)})
            if scope == "patient":
                superseded = bool(_VITAL_CHANGE_AFTER.match(body, m.end()))
                for key, value in values.items():
                    latest[key] = (value, superseded)
    vit = {key: value for key, (value, superseded) in latest.items() if not superseded}
    if vit:
        out["vitals"] = vit
    if any(mention["scope"] != "patient" for mention in mentions):
        out["vital_mentions"] = mentions

    # --- symptoms / adherence flags ---
    # A symptom counts when at least one mention is not directly negated (発熱なし, 吐き気は見られません)
    # and is not a drug-class name or a PRN condition (痛み止め, 発熱時カロナール).
    sym = [s for s in clinical_scope.SYMPTOMS
           if any(not _SYMPTOM_NEGATION.match(body, m.end()) and not _symptom_as_medication(body, m.end())
                  for m in re.finditer(re.escape(s) + ("(?!定)" if s == "不安" else ""), body))]
    if sym:
        out["symptoms"] = sym
    adh = [s for s in _ADHERENCE if s in body]
    if adh:
        out["adherence_flags"] = adh

    # --- requests to other professions ---
    reqs = []
    sentences = list(re.finditer(r"[^。！？!?;；\r\n]+", body))
    for pat, kind in _REQUESTS:
        m = re.search(pat, body)
        if m:
            ctx = next((s[0].strip() for s in sentences
                        if s.start() <= m.start() and m.end() <= s.end()), "")
            if ctx and not any(r["ctx"] == ctx for r in reqs):
                reqs.append({"kind": kind, "ctx": ctx})
    if reqs:
        out["requests"] = reqs[:6]

    # --- actors / voices ---
    actors = set()
    if re.search(rf"{clinical_scope.FAMILY_PERSON}|親族", body):
        actors.add("family")
    if re.search(r"[（(]本人[)）]", body):
        actors.add("patient_voice")
    if re.search(r"[（(][^)）]{1,6}[)）]", body):
        actors.add("dialogue")
    if actors:
        out["actors"] = sorted(actors)

    # --- SOAP sections ---
    soap = [s for s in "SOAP"
            if re.search(r"(?:^|\n|\s)" + s + r"\s*[)）]", body)]
    if soap:
        out["soap"] = soap

    # Recompute the same source scopes when reading an older cached rule row.
    if clinical_urgency.patient_rule_urgency_quotes(body):
        out["urgency"] = "high"
    context = extract_context(body)
    if context:
        out["patient_context"] = context
    return out

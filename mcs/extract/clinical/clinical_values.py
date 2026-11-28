"""Conservative surface normalization and quote-bound laboratory/vital candidates."""

from datetime import date
import bisect
import re
import unicodedata
from decimal import Decimal
import clinical_scope
from typing import Literal, TypedDict

from semantic_quantities import normalized_quantity_number
from mcs_util import locate_quote_span, fold_map

def patient_item_scope(item, body, *, patient_name=None, surface=None, default="patient"):
    """Resolve one stored item's original span before using it as patient current data."""
    if not isinstance(item, dict) or not isinstance(body, str):
        return "unknown"
    quote = item.get("evidence")
    if not isinstance(quote, str) or not quote.strip():
        quote = surface
    span = locate_quote_span(body, quote) if isinstance(quote, str) and quote.strip() else None
    if span is None:
        # Older parsed artifacts did not require a literal quote. Preserve
        # that contract only when the source has no explicit other-person
        # or noncurrent scope; a mixed source cannot prove an unlocated item.
        if not body:
            return "unknown"  # no clause end to check (a non-empty body always has `$`)
        scopes = (clinical_scope.patient_source_scope(body, max(0, m.start() - 1), m.start(),
                                               patient_name=patient_name, default=default)
                  for m in re.finditer(r"[。！？!?;；、,\n]|$", body) if m.start() > 0)
        return "patient" if all(scope == "patient" for scope in scopes) else "unknown"
    # A full-sentence quote may start before its explicit subject. Locate the
    # item's own surface inside that quote, while retaining surrounding scope.
    anchors = (surface, item.get("value"))
    if surface and body[span[0]:span[1]].count(str(surface)) > 1:
        if item.get("value") is None or locate_quote_span(body[span[0]:span[1]], str(item["value"])) is None:
            return "unknown"
        anchors = (item.get("value"), surface)
    for anchor in anchors:
        inner = locate_quote_span(body[span[0]:span[1]], str(anchor)) if anchor is not None else None
        if inner is not None:
            span = (span[0] + inner[0], span[0] + inner[1])
            break
    return clinical_scope.patient_source_scope(body, *span, patient_name=patient_name, default=default)


def patient_current_vitals(values, body, *, patient_name=None, unmentioned=True):
    """Keep source-consistent vitals and the trusted unscoped legacy contract.
    ``unmentioned=False`` (the card) drops fields the body never names."""
    kept = patient_vitals(values, body, patient_name=patient_name)
    if isinstance(values, dict) and patient_item_scope({}, body, patient_name=patient_name) == "patient":
        # A source-labelled measurement overrides unscoped parsed compatibility.
        # Unmentioned/legacy fields keep their existing trusted-output contract.
        observed, grounded = set(), {}
        for match in _vital_numbers(body):
            label = _nearest_vital_label(body, *match.span())
            if label == "bp":
                side = _bp_side(body, *match.span())
                observed.update((side,) if side else ("sbp", "dbp"))
            elif label:
                observed.add(label)
                # The writer guard's label grammar (P72, 体温が36.5℃) also confirms an equal patient reading;
                # scope from the label start so an owner before it (ご家族のP72) is seen.
                starts = [m.start() for m in _VITAL_LABELS[label].finditer(
                    body, max(0, match.start() - _VITAL_WIN_BACK), match.start())]
                if (type(values.get(label)) in (int, float) and values[label] == _bp_number(match[0])
                        and not _FLOW_AFTER.match(body, match.end())
                        and clinical_scope.patient_source_scope(body, starts[-1] if starts else match.start(),
                                                         match.end(), patient_name=patient_name,
                                                         measurement=True) == "patient"):
                    grounded[label] = values[label]
        legacy = ({key: value for key, value in values.items() if key not in observed}
                  if unmentioned else {})
        return {**legacy, **_current_only(grounded, body, patient_name), **kept}
    return kept


def _current_only(vitals: dict, body: str, patient_name=None) -> dict:
    """Leave out oxygen-flow numbers and readings superseded by explicitly current ones."""
    def superseded(key, value):
        if key not in _VITAL_CLASS or type(value) not in (int, float):
            return False
        spans = [m.span() for m in _vital_numbers(body) if _bp_number(m[0]) == value]
        return bool(spans) and (all(_FLOW_AFTER.match(body, end) for _, end in spans)
                                or _vital_superseded(body, _VITAL_CLASS[key], spans, patient_name))
    return {key: value for key, value in vitals.items() if not superseded(key, value)}


def fold_surface(text: str) -> str:
    """Fold width, case and kana without erasing identity-bearing punctuation."""
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c
                   for c in text if not c.isspace())


class MedicationSurface(TypedDict):
    surface: str
    base: str
    strength: str | None
    form: str | None
    resolution: Literal["unresolved"]
    method: Literal["surface"]


# A clause naming a medication the model did not list still bounds one
# drug's attribute region: the name carries a drug morpheme and stands
# in subject/object position (は/が/を/の). Tokens that merely end in a
# person/place noun (薬剤師・薬局・医薬品…) never qualify.
_OTHER_MED_MENTION = re.compile(
    r"[一-龠々ァ-ヶーA-Za-z0-9]{0,15}"
    r"(?:薬|剤|錠|カプセル|坐薬|注射|点眼|テープ|軟膏|貼付剤|散剤|"
    r"内服薬|経口薬|外用薬|吸入薬|坐剤|ドリンク|ゼリー|ローション|クリーム|"
    r"トローチ|目薬|うがい薬|浣腸|膣錠|腟錠|塗り薬|飲み薬|注射薬|貼付|吸入)"
    r"[一-龠々ァ-ヶーA-Za-z0-9]{0,15}(?=[はがをのも])")
_OTHER_MED_NONDRUG_END = re.compile(r"[師局品袋缶味箱代瓶器店価]$")
# Katakana or alphanumeric drug names carry no drug morpheme
# (テストミン・ワルファリン), so a name-shaped token in
# subject/object position bounds the region the same way.
_OTHER_MED_KATAKANA = re.compile(r"[ァ-ヶーA-Za-z0-9]{3,16}(?=[はがをのも])")
# A bare dose count (3錠) or a generic form word (内服薬・坐薬) names no
# particular drug, so it never bounds an attribute region either.
GENERIC_MEDICATION_FORM = re.compile(
    r"(?:[0-9０-９.]+(?:錠|包|カプセル|錠剤)?|"
    r"薬|剤|錠|カプセル|坐薬|注射|点眼|テープ|軟膏|貼付剤|散剤|内服薬|経口薬|"
    r"外用薬|吸入薬|坐剤|ドリンク|ゼリー|ローション|クリーム|トローチ|目薬|"
    r"うがい薬|浣腸|膣錠|腟錠|塗り薬|飲み薬|注射薬|貼付|吸入)")


def written_medication_mentions(clause: str):
    """Yield source spans of medication-shaped subjects or objects; these are literal name candidates."""
    for match in _OTHER_MED_MENTION.finditer(clause):
        if not (_OTHER_MED_NONDRUG_END.search(match[0]) or GENERIC_MEDICATION_FORM.fullmatch(match[0])):
            yield match
    yield from _OTHER_MED_KATAKANA.finditer(clause)


# dosage forms written right after a medicine name (shared with signal matching)
MED_FORMS = r"od錠|錠|カプセル|顆粒|細粒|散|シロップ|テープ|パップ|軟膏|点眼液|注射液|坐剤"
_MED_STRENGTH = r"[0-9]+(?:\.[0-9]+)?(?:mg|μg|mcg|g|ml|%)"
_MED_SUFFIX = re.compile(
    rf"(?P<form>{MED_FORMS})?"
    rf"(?P<strength>{_MED_STRENGTH})?$")


def medication_surface(name: str) -> MedicationSurface:
    """Annotate spelling only; no ingredient aliases or product identification."""
    surface = fold_surface(name)
    suffix = _MED_SUFFIX.search(surface)
    base = surface[:suffix.start()] if suffix else surface
    # A numeric/form-only name is not a drug identity.
    if not base:
        base = surface
    return {"surface": surface, "base": base,
            "strength": suffix.group("strength") if suffix else None,
            "form": suffix.group("form") if suffix else None,
            "resolution": "unresolved", "method": "surface"}


_ROUTE_WORDS = {"oral": r"経口|内服|服用|飲(?:む|み|ん|め)",
                "topical": r"外用|塗布|塗(?:る|り|っ)|貼付|貼(?:る|り|っ)",
                "injection": r"注射|皮下注|筋注|静注",
                "infusion": r"点滴|持続静注", "inhalation": r"吸入",
                "tube": r"経管|胃瘻|チューブ(?:から|で).*投与", "other": r"他の投与経路"}
_PRN_WORDS = r"頓用|頓服|必要時|必要(?:な|のある)(?:とき|時|場合)"
_FREQ_EXPLICIT = r"(?:1日|毎日)([1-6])回|([1-6])回/日|分([1-6])(?![0-9])"


_DOSE_UNRECORDED = (
    r"(?:服用量|内服量|投与量|1回量|用量)(?:は|が|については)?"
    r"(?:未記載|不明|未確認|(?:記載|記録)(?:が|は)?(?:ない|なし|ありません|されてい(?:ない|ません)))"
    r"(?:です|でした)?(?=$|[。．！？!?;；、,])"
)


def medication_dose_unrecorded(assertion, *, surface=None):
    """Recognize dose uncertainty only in a generic clause or this drug's own owner phrase."""
    source = re.sub(r"\s+", "", unicodedata.normalize("NFKC", assertion).casefold())
    name = re.sub(r"\s+", "", unicodedata.normalize("NFKC", surface).casefold()) if isinstance(surface, str) else None
    for match in re.finditer(_DOSE_UNRECORDED, source):
        prefix = source[:match.start()]
        if not prefix or prefix[-1] in "。．！？!?;；、,":
            return True
        if name and re.search(r"(?<![A-Za-z0-9一-龥々ァ-ヶー])" + re.escape(name)
                              + r"(?:[0-9.]+(?:mg|μg|mcg|g|ml))?(?:錠|カプセル)?の$", prefix):
            return True
    return False


def medication_attribute_source(assertion, tail):
    """Include only an adjacent owner-free dose-unknown clause in this drug's evidence."""
    follow = re.match(r"^[。．、,]\s*([^。．！？!?;；、,\n]+)", tail)
    if (follow and not re.search(r"と|及び|および|併用", assertion)
            and re.match(r"^(?:服用量|内服量|投与量|1回量|用量)", re.sub(r"\s+", "", follow[1]))
            and medication_dose_unrecorded(follow[1])):
        return assertion + "。" + follow[1]
    return assertion


def medication_source_dose_unrecorded(body, surface, *, evidence=None, evidence_span=None):
    """Recheck stored dose uncertainty in the source clause bound by its literal evidence."""
    if not isinstance(body, str) or not isinstance(surface, str):
        return False
    anchor = None
    if evidence_span is not None:
        if (not isinstance(evidence_span, (list, tuple)) or len(evidence_span) != 2
                or any(type(n) is not int for n in evidence_span)
                or not 0 <= evidence_span[0] < evidence_span[1] <= len(body)
                or body[evidence_span[0]:evidence_span[1]] != evidence):
            return False
        bound = evidence_span
    elif evidence is not None:
        bound = locate_quote_span(body, evidence) if isinstance(evidence, str) else None
        if bound is None:
            return False
    else:
        bound = None
    if bound is not None:
        inner = locate_quote_span(body[bound[0]:bound[1]], surface)
        if inner is None:
            return False
        anchor = (bound[0] + inner[0], bound[0] + inner[1])
    span = clinical_scope.source_assertion_span(body, surface, anchor=anchor)
    return bool(span and medication_dose_unrecorded(
        medication_attribute_source(body[span[0]:span[1]], body[span[1]:]), surface=surface))


def medication_attribute_supported(key, value, assertion, *, surface=None):
    """Check a supplied attribute against this drug's own assertion without dose conversions."""
    source = re.sub(r"\s+", "", unicodedata.normalize("NFKC", assertion).casefold())
    denied = r"(?:は|が|も|を)?(?:(?:では|じゃ)(?:なく|ない|ありません)|せず|しない|しません|して(?:いない|いません))"
    if key == "dose" and medication_dose_unrecorded(assertion, surface=surface):
        return False
    if key == "route":
        return value in _ROUTE_WORDS and any(not re.match(denied, source[match.end():])
            for match in re.finditer(_ROUTE_WORDS[value], source))
    if key == "prn":
        mentions = list(re.finditer(_PRN_WORDS, source))
        prn = bool(mentions) and all(not re.match(denied, source[match.end():]) for match in mentions)
        return prn if value is True else not prn
    if not isinstance(value, str) or not value.strip():
        return False
    wanted = re.sub(r"\s+", "", unicodedata.normalize("NFKC", value).casefold())
    boundary = r"(?![0-9.])" if wanted[-1].isdigit() or wanted[-1] == '.' else r"(?![a-zμµ/%])"
    qualifier = r"まで|以上|以下|未満|以内|程度|前後|ほど|くらい|ぐらい"
    matches = list(re.finditer(r"(?<![0-9.])" + re.escape(wanted) + boundary, source))
    for match in matches:
        if (re.match(denied, source[match.end():])
                or re.match(qualifier, source[match.end():])):
            continue
        if key == "dose":
            prefix, suffix = source[:match.start()], source[match.end():]
            if (re.search(r"(?:1日|一日)(?:量)?$|(?:規格|含有量)(?:は|が|[:：])?$", prefix)
                    and not re.match(r"(?:1日|一日)", wanted)):
                continue
            if (re.search(r"(?:mg|μg|mcg|g)$", wanted)
                    and re.match(r"(?:錠|カプセル)(?:を|は)?[0-9.]+(?:錠|カプセル)", suffix)):
                continue  # The tablet strength is not its administered count or a multiplied dose.
        return True
    if matches:
        return False
    if key == "dose":
        # A per-dose count may be written as 各1錠. Never multiply strength by count.
        return bool(re.fullmatch(r"1回[0-9.]+(?:錠|包|カプセル)", wanted)
                    and any(not re.match(denied, source[match.end():]) for match in re.finditer(
                        re.escape(wanted.replace("1回", "各", 1)) + r"(?![0-9.])", source)))
    if key == "freq":
        match = re.fullmatch(r"1日([1-6])回", wanted)
        if not match:
            return False
        explicit = re.search(_FREQ_EXPLICIT, source)
        if explicit:
            return (not re.match(denied + r"|" + qualifier, source[explicit.end():])
                    and str(next(v for v in explicit.groups() if v)) == match[1])
        if re.search(r"隔日|週|月|日おき|頓用|頓服|必要|明朝|今朝|昨日|明日|本日|当日", source):
            return False
        periods = {m[0] for m in re.finditer(r"朝|昼|夕|就寝", source)}
        return len(periods) >= 2 and len(periods) == int(match[1])
    return False


def request_action_key(value):
    """Normalize request inflections and particles without replacing its object or clinical action."""
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", value).casefold())
    for old, new in (("ご確認", "確認"), ("確かめ", "確認"), ("知らせ", "連絡")):
        text = text.replace(old, new)
    text = re.sub(r"(?:を|の|について)(?=確認|連絡|中止|開始|提出|送付|教え|調べ|報告|処方|服用|投与)", "", text)
    return re.sub(r"してください|して下さい|ください|下さい|を?お願いします|を?お願い|します$|する$|[、,]", "", text)


# Item spellings from docs/roadmap/extraction.md; these are analyte labels,
# not drug-equivalence assertions. No OCR corrections or unit conversions.
# A drug's blood level is named only with 濃度: the bare drug name is a dose.
_LAB_NAMES = {
    "creatinine": ("cr", "クレアチニン"),
    "egfr": ("egfr",),
    "potassium": ("k", "カリウム"),
    "sodium": ("na", "ナトリウム"),
    "hba1c": ("hba1c",),
    "inr": ("inr",),
    "crp": ("crp",),
    "hemoglobin": ("hb", "ヘモグロビン"),
    "albumin": ("alb", "アルブミン"),
    "ast": ("ast", "got"),
    "alt": ("alt", "gpt"),
    "bnp": ("bnp",),
    "bun": ("bun",),
    "weight": ("体重", "weight"),
    "height": ("身長", "height"),
    "blood_glucose": ("血糖", "血糖値", "bs", "glu", "glucose"),
    "wbc": ("wbc", "白血球", "白血球数"),
    "platelet": ("plt", "血小板", "血小板数"),
    "total_protein": ("tp", "総蛋白", "総タンパク"),
    "total_bilirubin": ("t-bil", "t.bil", "tbil", "総ビリルビン"),
    "calcium": ("ca", "補正ca", "カルシウム"),
    "magnesium": ("mg", "マグネシウム"),
    "ammonia": ("nh3", "アンモニア"),
    "prothrombin_time": ("pt", "プロトロンビン時間"),
    "tsh": ("tsh",),
    "digoxin_level": ("ジゴキシン濃度", "ジゴキシン血中濃度"),
    "valproate_level": ("バルプロ酸濃度", "バルプロ酸血中濃度"),
    "theophylline_level": ("テオフィリン濃度", "テオフィリン血中濃度"),
    "carbamazepine_level": ("カルバマゼピン濃度", "カルバマゼピン血中濃度"),
    "phenytoin_level": ("フェニトイン濃度", "フェニトイン血中濃度"),
    "lithium_level": ("リチウム濃度", "リチウム血中濃度"),
}
# Units an unnamed item may be reported in; the named items' own units below
# do not widen what an unknown label (TUG in 秒, フェリチン in ng/mL) can confirm.
_GENERIC_LAB_UNITS = (
    "mg/dl", "mmol/l", "μmol/l", "g/dl", "%", "u/l", "meq/l",
    "kg", "g", "cm", "m", "pg/ml", "ml/min/1.73m2",
)


def _cell_units(*powers):
    # NFKC folds a superscript exponent (10⁴) into plain digits (104).
    return tuple(f"{times}10{sep}{power}/μl"
                 for power in powers for times in ("×", "x") for sep in ("^", ""))


_LAB_UNITS = {
    "mg/dl": "mg/dL", "mmol/l": "mmol/L", "μmol/l": "μmol/L",
    "g/dl": "g/dL", "%": "%", "u/l": "U/L", "meq/l": "mEq/L",
    "kg": "kg", "g": "g", "cm": "cm", "m": "m",
    "pg/ml": "pg/mL", "ml/min/1.73m2": "mL/min/1.73m2",
    "/μl": "/μL", "万/μl": "万/μL", "万": "万",
    **{unit: f"×10^{power}/μL" for power in (2, 3, 4) for unit in _cell_units(power)},
    "μg/dl": "μg/dL", "μg/ml": "μg/mL", "ng/ml": "ng/mL",
    "μiu/ml": "μIU/mL", "μu/ml": "μU/mL", "miu/l": "mIU/L", "秒": "秒",
}
# Units each named item is reported in (folded _LAB_UNITS keys); an item named in
# _LAB_NAMES with any other unit (K in %, INR in kg) stays a candidate. No conversions.
_LAB_ITEM_UNITS = {
    "creatinine": ("mg/dl", "μmol/l"),
    "egfr": ("ml/min/1.73m2",),
    "potassium": ("meq/l", "mmol/l"),
    "sodium": ("meq/l", "mmol/l"),
    "hba1c": ("%",),
    "inr": (),
    "crp": ("mg/dl",),
    "hemoglobin": ("g/dl",),
    "albumin": ("g/dl",),
    "ast": ("u/l",),
    "alt": ("u/l",),
    "bnp": ("pg/ml",),
    "bun": ("mg/dl", "mmol/l"),
    "weight": ("kg", "g"),
    "height": ("cm", "m"),
    "blood_glucose": ("mg/dl", "mmol/l"),
    "wbc": ("/μl", *_cell_units(2, 3)),
    "platelet": ("/μl", "万/μl", "万", *_cell_units(3, 4)),
    "total_protein": ("g/dl",),
    "total_bilirubin": ("mg/dl", "μmol/l"),
    "calcium": ("mg/dl", "meq/l", "mmol/l"),
    "magnesium": ("mg/dl", "meq/l", "mmol/l"),
    "ammonia": ("μg/dl", "μmol/l"),
    # PT in % is an activity, not the time; it stays a candidate.
    "prothrombin_time": ("秒",),
    "tsh": ("μiu/ml", "μu/ml", "miu/l"),
    "digoxin_level": ("ng/ml",),
    "valproate_level": ("μg/ml",),
    "theophylline_level": ("μg/ml",),
    "carbamazepine_level": ("μg/ml",),
    "phenytoin_level": ("μg/ml",),
    "lithium_level": ("meq/l", "mmol/l"),
}
# Salt items also name drug amounts (バルプロ酸 ナトリウム 200, 酸化 マグネシウム 330).
# A number written without a unit is read in the item's conventional unit (Na/K in
# mEq/L = mmol/L, Ca in mg/dL) and only inside the JSLM panic-value thresholds,
# inclusive; the provenance is resources/lab-reference/manifest.json. No official
# value exists for magnesium (None): its unit-less number is never confirmed. A unit
# in the source (ionised Ca 1.2mmol/L) is not bound by a band. No conversions.
_UNIT_LESS_BANDS = {
    "sodium": ("115", "165"),
    "potassium": ("1.5", "7.0"),
    "calcium": ("6.0", "12.0"),
    "magnesium": None,
}
# Capture explicit dose/count symbols too; an omitted output unit cannot hide them.
_LAB_QUOTED_UNIT = r"(?:[a-zμ%/0-9^²‰‱°×万秒錠包袋滴枚本個回単位]|カプセル|\.(?=[0-9]))*"
_QUOTED_UNIT = re.compile(_LAB_QUOTED_UNIT)
# A period without a digit after it ends the sentence (4.5.), not a decimal (4.5.2).
_QUOTED_RESULT = re.compile(rf"([+-]?[0-9]+(?:\.[0-9]+)?)(?![0-9]|\.[0-9])({_LAB_QUOTED_UNIT})")
_COMPLETE_RESULT = re.compile(r"(?:デス|デシタ)?(?:[。、,;；]|$)")
# A katakana item glued to a salt stem (塩化カリウム, バルプロ酸ナトリウム, 炭酸水素ナトリウム)
# or to another katakana word (ワルファリンカリウム, アトルバスタチンカルシウム) is part
# of a drug name. Any acid glued to the item names its salt; a lab word ending in 酸
# (尿酸, 乳酸) is set apart by a space or a line break. 化 and 素 stay listed stems,
# so words that merely end in them (悪化, 尿素窒素) are no stems.
_NON_ACID_SALT_ENDING = r"(?:水素|ヨウ素|塩化|酸化|ヨウ化|沃化|フッ化|臭化|ブロム化|硫化|シアン化)"
_SALT_ENDING = rf"(?:酸|{_NON_ACID_SALT_ENDING})"
_SALT_STEM = re.compile(_SALT_ENDING + "$")
# On the line before, an acid-ending word is a lab item of its own (尿酸\nカリウム);
# the other stems still name the salt (塩化\nカリウム).
_LINE_SALT_STEM = re.compile(_NON_ACID_SALT_ENDING + "$")
# Items also reported for urine, CSF, effusions, stool or sputum (尿中Ca, 尿TP, 尿沈渣WBC
# 10-19/HPF): those specimens and qualitative or ranged results (1+, 10-19) are not the
# blood item. The previous items (尿Cr) keep their earlier reading.
_SPECIMEN_SHARED_ITEMS = frozenset({"wbc", "total_protein", "total_bilirubin", "calcium", "magnesium"})
_QUALITATIVE_RESULT = re.compile(r"\+")
# A number followed by a range mark and a digit is one end of a range (2〜4, 4.5から5.0),
# not a single result of any item. The marks are folded forms: ～ and － fold to ~ and -,
# ‑ to ‐; the minus sign and the other dashes stay distinct after folding.
_RANGE_FOLLOWS = re.compile(
    "(?:" + "|".join(re.escape(fold_surface(m))
                     for m in ("〜", "~", "ー", "–", "—", "-", "−", "‐", "‒", "―", "から"))
    + ")(?=[0-9])")
# A clause naming another reading of the same spelling (PT the physical therapist).
_OTHER_SENSE_CLAUSE = {
    "prothrombin_time": re.compile(r"リハ|理学療法|訓練|歩行|立位|座位|起立|移乗|筋力|tug"),
}
# Clause punctuation in folded text (； and ｡ fold to ; and 。); folding drops line
# breaks, so they are passed separately as hard bounds (folded positions where a
# source line starts).
_CLAUSE_END = re.compile(r"[。、;]")
# A closed affirmative form is required unless a separate named reading follows.
_LAB_NUMBER_CLOSED_TAIL = re.compile(
    r"ヲ(?:測定|検査)シマシタ|(?:[トニ])?(?:高値|低値|高イ|低イ|高|低|上昇|低下|正常|異常|[↑↓]+|報告シ(?:マス|マシタ)|報告済ミ)?"
    r"(?:デス|デシタ|ダ|ダッタ)?(?:\([hl]\)|\(前回[0-9]+(?:\.[0-9]+)?(?:[a-zμ%/]+)?\))?$")
_LAB_NEXT_NUMBER = re.compile(
    r"(" + "|".join(re.escape(n) for names in _LAB_NAMES.values() for n in names)
    + r")(?:値|ハ|:|=)*[+-]?[0-9]")
# A period that starts no decimal ends a result (4.5mEq/L.); a hyphen ends it only at the end
# of its line (4.5mEq/L-): words after a hyphen leave the statement open (138 - 安定).
_LAB_RESULT_END = re.compile(r"[。、,;；]|\.(?![0-9])|-$")
_LAB_SOURCE_REST = re.compile(r"[^。!?！？;；\r\n\v\f\x1c-\x1e\x85\u2028\u2029]*")
_DATE = re.compile(r"(?<!\d)(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?(?!\d)")


def _lab_name_pattern(names) -> str:
    # Longest first, so 血小板数 is not read as 血小板 followed by 数.
    return "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))


def _line_starts(evidence: str, starts: list, ends: list) -> list[int]:
    """Folded positions whose source character follows a line break (folding drops it)."""
    gaps = ((i, evidence[ends[i - 1]:starts[i]]) for i in range(1, len(starts)))
    return [i for i, gap in gaps if "".join(gap.splitlines()) != gap]


def _line_span(quote: str, at: int, lines: list[int]) -> tuple[int, int]:
    """The folded span of the source line that holds position ``at``."""
    line = bisect.bisect_right(lines, at)
    return (lines[line - 1] if line else 0), (lines[line] if line < len(lines) else len(quote))


def _clause_bounds(quote: str, at: int, lines: list[int]) -> tuple[int, int]:
    """The span of the folded clause of ``quote`` at ``at``, never crossing a source line."""
    first, last = _line_span(quote, at, lines)
    start = max(first, *(quote.rfind(mark, first, at) + 1 for mark in "。、;"))
    stop = _CLAUSE_END.search(quote, at, last)
    return start, stop.start() if stop else last


def _clause_at(quote: str, at: int, lines: list[int]) -> str:
    """The folded clause of ``quote`` that contains position ``at``."""
    start, stop = _clause_bounds(quote, at, lines)
    return quote[start:stop]


def _unit_less_reading(analyte: str | None, number: str, quote: str, match: re.Match,
                       value_end: int, lines: list[int]) -> bool:
    """Whether a number quoted without a unit after an item name can be its reading."""
    if analyte in _UNIT_LESS_BANDS:
        band = _UNIT_LESS_BANDS[analyte]
        if band is None or not Decimal(band[0]) <= Decimal(number) <= Decimal(band[1]):
            return False
    elif analyte is not None:
        return True
    return _in_a_lab_layout(quote, match.start("name"), value_end, lines)


def _in_a_lab_layout(quote: str, at: int, value_end: int, lines: list[int]) -> bool:
    """Whether the item at ``at`` and its number ending at ``value_end`` sit in a lab layout."""
    # The number was matched within the item's line, so both are on one line. Each side
    # is read within _LAYOUT_REACH characters, so every match costs a bounded amount.
    first, last = _line_span(quote, at, lines)
    reach = max(first, at - _LAYOUT_REACH)
    # A sentence end (。 ;) starts a new statement; a comma or space does not (塩化、カリウム 4).
    start = max(reach, quote.rfind("。", reach, at) + 1, quote.rfind(";", reach, at) + 1)
    if start == reach > first:   # a longer prefix is no lab layout
        return False
    # A salt stem ending the sentence or the line just before still names the item
    # (塩化。カリウム 4, 塩化\nカリウム 4).
    end_before = start - 1 if start > first else first
    if (end_before and _SALT_STEM.search(quote, max(0, end_before - _LAYOUT_REACH), end_before)
            and not (end_before == first and first and not _LINE_BULLETS.fullmatch(quote, first, at))):
        return False
    return bool(_LAB_PREFIX.fullmatch(quote, start, at)) and _closed_lab_tail(quote, value_end, last)


def _closed_lab_tail(quote: str, start: int, line_end: int) -> bool:
    stop = _LAB_TAIL_END.search(quote, start, min(line_end, start + _LAYOUT_REACH))
    end = stop.start() if stop else line_end
    return end - start <= _LAYOUT_REACH and _LAB_TAIL.fullmatch(quote, start, end) is not None


def _glued_to_a_word(quote: str, at: int, evidence, starts: list, ends: list) -> bool:
    """Whether the item at ``at`` continues a Latin word or a number (CK, 330mg) in the source."""
    if not at or not ("a" <= quote[at - 1] <= "z" or "0" <= quote[at - 1] <= "9"):
        return False
    # A space or a line break dropped by folding separates them (Na 140 K 4.0, Cr 0.9\nカリウム).
    return not (isinstance(evidence, str) and at < len(starts) and evidence[ends[at - 1]:starts[at]])


def _part_of_drug_name(name: str, before: str) -> bool:
    """Whether a katakana item right after the original text ``before`` ends a drug name."""
    # Adjacency is read in the original text: a space or line break separates words
    # (the character before is then a space, and the last word is empty).
    if not ("ァ" <= name[0] <= "ヺ") or name.endswith("濃度") or not before:
        return False
    previous = unicodedata.normalize("NFKC", before[-2:])[-1:]   # ﾌﾟ folds to one character
    return ("ァ" <= previous <= "ヺ" or previous == "ー"
            or bool(_SALT_STEM.search(fold_surface(re.split(r"\s", before)[-1]))))


def _spaced(evidence, starts: list, ends: list, at: int) -> bool:
    """Whether a space or a line break dropped by folding precedes folded position ``at``."""
    return 0 < at < len(starts) and evidence[ends[at - 1]:starts[at]].isspace()


# Lab and dose unit spellings (mg also spells Mg): written right after a number, they are its unit.
_UNIT_SPELLINGS = frozenset({*_LAB_UNITS, "mg", "μg", "mcg", "ml"})


def _named_reading_starts(quote: str, evidence, starts: list, ends: list) -> list[tuple[int, str]]:
    """Folded positions (and names) where a named reading set apart by a space starts,
    whatever separator follows its name (Cr 0.9, Cr:0.9, Crは0.9); read once per quote."""
    return [(at, reading[1]) for at in range(1, len(starts))
            if _spaced(evidence, starts, ends, at) and (reading := _LAB_NEXT_NUMBER.match(quote, at))]


def _unit_end(readings: list[tuple[int, str]], at: int, stop: int) -> int:
    """Where a quoted unit starting at ``at`` ends: before the first named reading in it."""
    i = bisect.bisect_left(readings, at, key=lambda reading: reading[0])
    # A unit spelling right after the number is its own unit (10 mg 2), never a next reading.
    if i < len(readings) and readings[i][0] == at and readings[i][1] in _UNIT_SPELLINGS:
        i += 1
    return readings[i][0] if i < len(readings) and readings[i][0] < stop else stop


def _word_starts(quote: str, at: int, evidence, starts: list, ends: list) -> bool:
    """Whether folded position ``at`` starts a clause: after a space, a mark or punctuation, a digit or a particle."""
    if not at or _spaced(evidence, starts, ends, at):
        return True
    before = quote[at - 1]
    if not ("一" <= before <= "龥" or before == "々" or "ァ" <= before <= "ヺ" or before == "ー" or "a" <= before <= "z"):
        return True
    return evidence[starts[at - 1]] in "のでにはがをともへや"   # a hiragana particle (folding makes it katakana)


def _specimen_sections(quote: str, evidence, starts: list, ends: list,
                       lines: list[int]) -> tuple[set, list, list]:
    """Folded positions a specimen word is glued to, and the spans its headings name."""
    glued, headings = set(), []   # headings: (start, end, line end or None for the rest of the quote)
    line_ends = {*lines, len(quote)}
    at = 0
    while match := _SECTION_HEADING.search(quote, at):
        start, end = match.span()
        at = start + 1   # a word that is no heading is read again from its next character (再検 尿検査)
        line_start, line_end = _line_span(quote, start, lines)
        end = min(end, line_end)   # folding joins a delimiter to the next line's bullet (尿：\n・pH)
        first = bool(_LINE_BULLETS.fullmatch(quote, line_start, start))
        suffix = (match["suffix"] or "").removeprefix("中").removeprefix("沈渣")
        # A bare word (尿, 便) must start a word: 排尿, 血尿, 軟便 head nothing. A suffixed
        # heading (尿検査, 尿所見) or a bracket is one wherever it starts (本日尿検査).
        bare = bool(match["word"]) and not suffix and quote[start] not in "([【<"
        # A bare word (尿, 沈渣) must start a clause (after 、。・/; or a particle: 蛋白(1+)、沈渣 WBC);
        # glued to a word it heads nothing (排尿, 血尿, 軟便, 今朝排便).
        # A date or time word may be glued before a bare word or a blood heading (本日尿, 本日血液検査).
        dated = bool((bare or match["blood"]) and _DATE_BEFORE.search(quote, max(line_start, start - 12), start))
        if (bare or match["blood"]) and not (first or dated or _word_starts(quote, start, evidence, starts, ends)):
            continue
        # A bare word that ends its line is a heading only when it stands alone, after a space or
        # a colon, or after a date or time word (11/20 尿, 本日、尿); after any other clause it
        # describes (多量の便, 夜間に尿, 食事良好、便).
        heading_line = not bare or bool(
            dated or _BARE_HEADING_LINE.fullmatch(quote, line_start, start) or quote[start - 1] == ":"
            or _spaced(evidence, starts, ends, start))
        spaced = _spaced(evidence, starts, ends, end)
        closed = match["close"] or match["desu"] or match["particle"] or match["delimiter"] or suffix
        if match["word"] and not (closed or spaced or end in line_ends) and _LAB_NAME.match(quote, end):
            glued.add(end)   # 尿TP, 尿中Ca
            continue
        if end in line_ends:
            heading = heading_line   # 11/20 尿検査, 11/20 尿; not 多量の便
        elif match["particle"]:
            heading = bool(_LAB_NAME.match(quote, end))   # 尿検査で白血球, not 尿検査は異常なし
        elif bare and match["delimiter"] and match["delimiter"][0] in "、,":
            heading = False   # a list of words (尿、便; 多量の便、WBC …), not a heading (尿：)
        else:
            # After a bare word or a description (尿：, 便の性状：) only a lab item is a result.
            result = (_LAB_RESULT if bare or suffix in _DESCRIPTIONS else _SECTION_RESULT).match(quote, end, line_end)
            # The item word is one source word: folding joins 淡黄色 白血球 30 into one.
            heading = bool((closed or spaced) and result and not any(
                _spaced(evidence, starts, ends, pos) for pos in range(end + 1, result.end(1))))
        if heading:
            at = end
            # A heading that starts its line (after marks, a date or a time word: 11/20 尿検査：pH 6.0)
            # or ends it names the following lines; one after prose names its own line only.
            open_ended = end in line_ends or bool(_LINE_LEAD.fullmatch(quote, line_start, start))
            headings.append((start, end, None if open_ended else line_end, bool(match["word"])))
    blank = [at for at in lines if len((evidence[ends[at - 1]:starts[at]] + "x").splitlines()) > 2]
    opened, closed_at = [], []
    for i, (start, end, line_end, specimen) in enumerate(headings):
        if not specimen:
            continue
        stop = min(len(quote) if line_end is None else line_end,
                   headings[i + 1][0] if i + 1 < len(headings) else len(quote))
        # A blank line ends the section once one of its results has been read.
        seen = _first_result(quote, end, stop, lines)
        after = bisect.bisect_right(blank, seen) if seen is not None else len(blank)
        if after < len(blank):
            stop = min(stop, blank[after])
        opened.append(end)
        closed_at.append(stop)
    return glued, opened, closed_at


def _first_result(quote: str, at: int, stop: int, lines: list[int]) -> int | None:
    """Where the first result between ``at`` and ``stop`` starts, read line by line (folding
    joins lines, and pH 6.0 / Mg 2.0mg/dL on two lines is no 6.0mg dose)."""
    while at < stop:
        line_end = min(stop, _line_span(quote, at, lines)[1])
        if result := _SECTION_RESULT.search(quote, at, line_end):
            return result.start()
        at = line_end if line_end > at else at + 1
    return None


def _in_specimen_section(sections: tuple[set, list, list], at: int) -> bool:
    """Whether a specimen word is glued to folded position ``at`` or one of its headings names it."""
    glued, opened, closed = sections
    section = bisect.bisect_right(opened, at) - 1
    return at in glued or (section >= 0 and at < closed[section])


def _other_reading(analyte: str | None, quote: str, match: re.Match,
                   evidence: str, starts: list, lines: list[int], specimen_sections) -> bool:
    """A name match that belongs to a drug, another specimen or another sense of the spelling."""
    name = match.group("name")
    at = match.start("name")
    # Bounded window: a salt stem is a few characters long.
    if at < len(starts) and _part_of_drug_name(name, evidence[max(0, starts[at] - 16):starts[at]]):
        return True
    if analyte in _SPECIMEN_SHARED_ITEMS and _in_specimen_section(specimen_sections, at):
        return True
    other_sense = _OTHER_SENSE_CLAUSE.get(analyte)
    return bool(other_sense and other_sense.search(_clause_at(quote, at, lines)))


_MONTH_DAY = re.compile(r"(?<![\d/年-])(\d{1,2})[/月](\d{1,2})日?(?![\d/])")
# A unit-less reading of a banded or an unnamed item is confirmed only in a closed lab
# layout on its own source line. Before the item: a bullet, lab headers (the lab
# section headings of medical_document plus the measurement words 採血/検査/測定 also
# used for measured_on below), a date or other readings. After the number, up to the
# end of its clause (a comma separates a labelled reading or prescription): units,
# flags, a note, a previous value, other readings or words about the value. Anything
# else (塩化, 維持液, ロスバスタチン, 朝夕, 適宜, 分2, 1錠, 4→2) keeps it a candidate.
# The words are folded once, like the quote they are matched on.
_READING_UNIT = "|".join(re.escape(u) for u in sorted(_LAB_UNITS, key=len, reverse=True))
_LAB_SPELLINGS = _lab_name_pattern({n for spellings in _LAB_NAMES.values() for n in spellings})
_READING = (r"(?:" + _LAB_SPELLINGS
            + rf"|[ァ-ヺー]++|[a-z]+(?:[0-9]+(?!{_READING_UNIT})[a-z]+)*[0-9]*)(?:値|は|:|=)*[0-9]+(?:\.[0-9]+)?"
            + rf"(?:{_READING_UNIT})?")
# The lab section headings of medical_document._HEADINGS (labs_vitals, course_and_labs),
# repeated here so the validator's decisions do not import the OCR module; a test keeps
# them equal.
LAB_SECTION_HEADINGS = ("検査結果", "検査所見", "検査データ", "バイタルサイン", "身体所見", "症状経過及び検査結果")
_LAB_HEADER = "|".join((
    *map(re.escape, sorted(LAB_SECTION_HEADINGS, key=len, reverse=True)),
    r"(?:血液|生化学?|電解質|定期|本日|今日|今回)?(?:採血|検査|測定)(?:結果|値|データ|所見)?",
    r"電解質|生化学?|緊急値|本日|今日|今回",
))
# Each word of a layout is read once and kept (an atomic group, repeated possessively):
# a reading such as cr1.0 is also a generic word, so a backtracking repeat would retry
# every split of a run of readings that ends in an unknown word. Alternatives that
# start alike are therefore listed longest first (低下 before 低).
_LAB_QUALIFIER = r"(?:補正|血清)"
_LAB_PREFIX = re.compile(fold_surface(
    r"(?>[・\-*•●○◦◆◇■□▪>]|[0-9]{1,2}[.)]|\([0-9]{1,2}\))*+"
    rf"(?>[【\[(<]?(?:{_LAB_HEADER})[】\])>]?(?:にて|で|の|は)?|{_DATE.pattern}|{_MONTH_DAY.pattern}"
    rf"|{_READING}|{_LAB_QUALIFIER}|[、,/:|・\-~=])*+"))
# A specimen word (尿, カテ尿, 随時尿, 蓄尿, 髄液, 胸水, 腹水, 便, 喀痰) glued to an item names
# that item only (尿TP, 尿中Ca). With a closed suffix (検査, 検査の結果, 定性, 一般, 生化学,
# 穿刺, 所見, の性状, データ, 検体 ...) or a bracket it is a heading wherever it starts, even
# glued to the word before it (本日尿検査); a bare word (尿, 沈渣) must start a clause (after a
# space, punctuation, a mark, a digit or a particle, or a date or time word: 蛋白(1+)、沈渣,
# 本日尿; not 排尿, 血尿, 軟便). A heading ends its line (a bare word then stands alone on it,
# after a bullet, a colon, a space or a date or time word: 11/20 尿, 本日、尿; not 多量の便), or
# is followed by a delimiter (for a bare word not 、: 尿、便 is a list), a bracket or a space and a
# result, or by a particle and a lab name (尿検査で白血球). After a bare word or a description (の性状, 所見, 検体, データ)
# only a lab item with its value is a result: 尿：淡黄色 6回, 便の性状：泥状 3回 head nothing.
# A section names every result, across line breaks and sentence ends, up to a blood heading
# (血液検査, 採血, 血算, CBC, 末梢血, 血清, 生化学, also after a date or time word: 本日血液検査),
# another specimen heading, or a blank line that follows a result of the section (a dose or a
# count such as 1錠 or 6回 is none). A heading that starts its line (after marks, a date or a
# time word: 11/20 尿検査：pH 6.0) names the following lines; one after prose that a result
# follows names the rest of its line only. Statements (尿検査は異常なし) and other notes
# (再検査, 本日測定, 【看護師より】) head nothing and end nothing.
_SPECIMEN_WORDS = ("カテ尿|導尿|採尿|自然尿|新鮮尿|部分尿|スポット尿|随時尿|早朝尿|中間尿|蓄尿|検尿|検便"
                   "|尿|沈渣|髄液|胸水|腹水|便|喀痰")
_SPECIMEN_SUFFIX = ("(?:中|沈渣)?(?:の検査結果|の検査|検査の結果|検査結果|検査所見|検査データ|定性検査|一般検査"
                    "|生化学検査|検査|の結果|定性|一般|生化学|穿刺液?|の性状|性状|所見|データ|結果|検体)?")
_BLOOD_HEADING = ("(?:血液|生化学?|電解質|定期|本日|今日|今回)?採血(?:の結果|結果|データ)?"
                  "|(?:血液|生化学?|電解質)(?:一般|検査|測定)?(?:結果|値|データ|所見)?|血算|血清|末梢血|静脈血|cbc")
_SECTION_HEADING = re.compile(
    rf"[(\[【<]?(?:(?P<word>{fold_surface(_SPECIMEN_WORDS)})"
    rf"(?P<suffix>{fold_surface(_SPECIMEN_SUFFIX)})"
    rf"|(?P<blood>{fold_surface(_BLOOD_HEADING)}))"
    rf"(?:\([^()]{{0,16}}\))?(?P<close>[)\]】>]?)(?P<desu>{fold_surface('(?:です|でした)。?')})?"
    rf"(?P<particle>{fold_surface('にて|では|で|の|は')})?(?P<delimiter>[:・|=、,;]*)")
_DESCRIPTIONS = frozenset(fold_surface(d) for d in ("の性状", "性状", "所見", "データ", "結果", "の結果", "検体"))
# A date or a time word glued before a bare specimen word names when it was taken (本日尿,
# 11/20 尿, 外来で尿); other words before it describe it (多量の便, 夜間に尿, トイレで便).
_WHEN = (r"(?:(?:[0-9]{2,4}[/.年-])?[0-9]{1,2}[/.月][0-9]{1,2}日?"
         r"|本日|今日|昨日|今朝|今回|前回|先週|先月|入院時|外来|来院時|受診時|初診時|訪問時|退院時|術前|定期|至急|追加"
         r"|午前|午後|当院|他院|前医|当日|翌日|同日)")
_DATE_BEFORE = re.compile(fold_surface(_WHEN + r"(?:にて|の|で|に|は|、)?$"))
# Only marks, digits, brackets and a bracketed tag may stand before a bare specimen word on
# its line (・尿, ①尿, A.尿, 【結果】尿).
_BARE_HEADING_LINE = re.compile(r"(?>【[^【】]*】|[a-z][.)]|[^一-龥々ァ-ヺーa-z])*+")
# What may stand before a heading that starts its line: marks, bracketed tags, and dates or time
# words in any form (11/20, 11月20日, 11/20の, 本日の), each read once.
_LINE_LEAD = re.compile(
    fold_surface(rf"(?>{_WHEN}(?:にて|の|で|に|は|、)?|") + r"【[^【】]*】|[a-z][.)]|[^一-龥々ァ-ヺーa-z])*+")
_LINE_BULLETS = re.compile(fold_surface(r"(?:[・\-*•●○◦◆◇■□▪>]|[0-9]{1,2}[.)]|\([0-9]{1,2}\))*[(\[【<]?"))
_LAB_NAME = re.compile(fold_surface(_LAB_SPELLINGS))
# A result: an item word followed by a number, a qualitative mark or a closed qualitative word
# ending its statement (pH 6.0, pH 6.0., 比重 1.015, 蛋白(1+), 赤血球 5個/HPF, 白血球 陰性,
# 潜血 陰性です; not 陰性疑い, 陰性か確認中). A dose or a count (1錠, 6回, 10 mg) is none; a
# unit spelling followed by a separator is the next item (pH 6.0 Mg:2.0). Each word is tried
# from its first character only, so a long word costs its length once.
_RESULT_NUMBER = fold_surface(
    r"(?:値|は|:|=)*(?:\(?[+±-]|\(?[0-9]+(?:\.[0-9]+)?"
    r"(?![0-9]|\.[0-9]|錠|回|本|個(?!/)|包|袋|滴|枚|カプセル|(?:mg|μg|mcg)(?![/:=値は])|日)"
    r"|(?:陰性|陽性|正常|異常なし)(?=$|[、,。;:/)]|(?:です|でした|だった|である)(?:$|[、,。])))")
_SECTION_RESULT = re.compile(fold_surface(
    rf"({_LAB_SPELLINGS}|(?<![a-z0-9])[a-z][a-z0-9]*|(?<![ァ-ヺー])[ァ-ヺー]++|[一-龥]{{1,6}})") + _RESULT_NUMBER)
# After a bare specimen word (尿 WBC 30) only a lab item is a result: 尿 量 500ml is a note.
_LAB_RESULT = re.compile(f"({fold_surface(_LAB_SPELLINGS)})" + _RESULT_NUMBER)
# A comma can separate another labelled reading or a separate prescription (アスパラK 分3).
# A dose direction or dosage form alone has no such label (カリウム 4、分2).
_NAMED_PRESCRIPTION = (rf"(?:(?:[一-龥]*{_SALT_ENDING})?[ァ-ヺー]++|[一-龥]+薬)[a-z]*(?:{_MED_STRENGTH})?"
                       rf"(?:分[0-9]|[0-9]+(?:{MED_FORMS}|包))")
_AFTER_COMMA = rf"[、,](?!(?:ドライシロップ|{MED_FORMS}))"
_PANEL_ITEM = re.compile(fold_surface(
    rf"{_AFTER_COMMA}(?:{_LAB_QUALIFIER}{_LAB_RESULT.pattern}(?:{_READING_UNIT})?|{_READING})"))
_LAB_COPULA = r"(?:でした|です|だった|である)"
_LAB_TAIL = re.compile(fold_surface(
    rf"(?>{_PANEL_ITEM.pattern}|[/:|・=]|-(?!$)|\((?![0-9.]+\))[^()]*\)|前回(?:は|:)?[0-9]+(?:\.[0-9]+)?(?:{_READING_UNIT})?|{_READING}"
    r"|[、,]?[でとにがはも]?(?:高値|低値|高め|低め|上昇|低下|高|低|↑++|↓++|high|low|改善|悪化|横ばい|不変"
    r"|著変なし|変化なし|安定|(?:次回)?再検査?|要?経過観察|推移|正常(?:範囲|値)?内?|異常なし|基準(?:値|範囲)?内"
    r"|報告(?:します|しました|あり|済み)?|採血|検査|測定)"
    r"|[、,](?:検査)?結果を(?:(?:主治医|医師|担当医)に)?(?:共有|報告)(?:しました|済み)$"
    r"|[、,]?(?:主治医|医師|担当医)に報告(?:しました|済み)?"
    r"|[、,]?(?:本人|患者|家族)に説明(?:しました|済み)?"
    rf"|{_LAB_COPULA})*+"))
# No hyphen ends the tail of a unit-less reading: _LAB_TAIL reads it, and a trailing one
# leaves the reading open (128-, the first end of a range).
_LAB_TAIL_END = re.compile(fold_surface(
    rf"[。;]|\.(?![0-9])|の?ため|により|{_LAB_COPULA}(?={_PANEL_ITEM.pattern})|{_AFTER_COMMA}(?={_NAMED_PRESCRIPTION})"))
_LAYOUT_REACH = 256   # characters read on each side of a reading; longer lines are no layout
_BP_DATE_LABEL = re.compile(r"(?:BP|血圧)", re.I)
_BP_DATE_LETTER = re.compile(r"[A-Za-z]", re.I)


def _has_bp_date_prefix(text: str, start: int) -> bool:
    # Candidate prefixes have disjoint trailing whitespace runs, so walking
    # backward avoids repeatedly scanning and copying the entire source.
    pos = start
    while pos and text[pos - 1].isspace():
        pos -= 1
    if pos and text[pos - 1] in ":：は":
        pos -= 1
    label_start = pos - 2
    return (label_start >= 0 and _BP_DATE_LABEL.fullmatch(text, label_start, pos) is not None
            and (label_start == 0 or _BP_DATE_LETTER.fullmatch(text, label_start - 1, label_start) is None))


def _is_unambiguous_bp_date_marker(text: str, start: int, end: int) -> bool:
    # Only exclude a labelled pair that cannot also be a calendar date.
    pair = unicodedata.normalize("NFKC", text[start:end])
    if (not re.fullmatch(r"[0-9]{2}/[0-9]{2}", pair)
            or not _has_bp_date_prefix(text, start)
            or end < len(text) and unicodedata.normalize("NFKC", text[end]) in "0123456789/日月"):
        return False
    month, day = map(int, pair.split("/"))
    try:
        date(2000, month, day)
    except ValueError:
        return True
    return False


def written_day(text) -> tuple | None:
    """A comparable key for the one date a text writes: ("ymd", date) for a full
    date (2026-10-01, 2026/10/1 and 2026年10月1日 are one day) or ("md", month,
    day) for a date written without its year. 不明/未確認, an impossible date or
    two dates give None. A year is never guessed, so the two kinds never match."""
    if not isinstance(text, str):
        return None
    text = unicodedata.normalize("NFKC", text)
    full = list(_DATE.finditer(text))
    spans = [match.span() for match in _MONTH_DAY.finditer(text)
             if _is_unambiguous_bp_date_marker(text, match.start(), match.end())]
    # Keep offsets and surrounding text intact; removing dates first could
    # join an unrelated BP label and a later date-like fragment.
    masked, pos = [], 0
    for start, end in spans:
        masked.extend((text[pos:start], " " * (end - start)))
        pos = end
    masked.append(text[pos:])
    short = list(_MONTH_DAY.finditer(_DATE.sub("", "".join(masked))))
    try:
        if len(full) == 1 and not short:
            return ("ymd", date(*map(int, full[0].groups())))
        if len(short) == 1 and not full:
            month, day = map(int, short[0].groups())
            date(2000, month, day)          # a leap year: only checks the month/day exists
            return ("md", month, day)
    except ValueError:
        return None
    return None


_NON_MEASUREMENT_DAY = re.compile(
    r"(?:作成|発行|記載|入力|登録|投稿|送信|印刷|予約|予定)(?:年月日|日時|日)"
    r"|生年月日|誕生日|出生(?:年月日|日時|日)"
)


def measurement_day(text) -> tuple | None:
    """Keep a single written date unless its quote also names a nonmeasurement date role."""
    # A mixed quote stays unresolved even when another date could be the measurement date.
    if not isinstance(text, str) or _NON_MEASUREMENT_DAY.search(unicodedata.normalize("NFKC", text)):
        return None
    return written_day(text)


class LabDetails(TypedDict, total=False):
    reported_measured_on: str
    condition: str
    subject: str
    status: str


class LabCandidate(LabDetails):
    analyte: str | None
    measurement_type: str
    value: str
    value_kind: Literal["decimal", "text"]
    unit: str | None
    measured_on: str | None
    evidence: str | None
    confirmation: Literal["quote_supported", "unverified"]


def lab_analyte(name: str) -> str | None:
    """The analyte key for a lab name spelling (Cr/クレアチニン -> creatinine), else None."""
    label = fold_surface(name)
    return next((key for key, names in _LAB_NAMES.items() if label in names), None)


def lab_candidate(name: str, value: str | int | float, unit: str | None,
                  evidence: str | None, *, unverified: bool = False,
                  flag: str | None = None, subject: str | None = None,
                  status: str | None = None, measured_on: str | None = None,
                  condition: str | None = None, patient_name: str | None = None,
                  source_body: str | None = None) -> LabCandidate:
    """Keep unknown/mismatched values separate; quote support is not human approval."""
    label = fold_surface(name)
    analyte = lab_analyte(name)
    raw_value = unicodedata.normalize("NFKC", str(value)).strip()
    # Bound before Decimal rendering (including floats with huge exponents).
    numeric = ((type(value) in (int, float) and 0 <= value <= 1e20)
               or (bool(re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw_value))
                   and sum(c.isdigit() for c in raw_value) <= 20))
    number = normalized_quantity_number(raw_value) if numeric else None
    if number is not None and sum(c.isdigit() for c in number) > 20:
        number = None
    normalized_value = number if number is not None else raw_value
    unit_key = fold_surface(unit).replace("µ", "μ") if unit else None
    normalized_unit = _LAB_UNITS.get(unit_key, unit_key) if unit_key else None
    quote = fold_surface(evidence or "").replace("µ", "μ")
    # A cropped quote can establish a value, but cannot hide the panel's predicate in its source.
    panel_quote = quote
    source_tail = ""
    if number is not None and isinstance(source_body, str) and evidence and source_body != evidence:
        span = locate_quote_span(source_body, evidence)
        if span is None:
            unverified = True
        elif not re.search(r"[\r\n]\s*$", source_body[slice(*span)]):
            source_tail = _LAB_SOURCE_REST.match(source_body, span[1])[0]
            panel_quote += fold_surface(source_tail).replace("µ", "μ")
        # A quote may end before a unit or a later condition, but not in the
        # middle of the result token itself (12.7 -> 1, 1+ -> 1), nor at one end
        # of a range: the range marks of the reading itself apply at the cut,
        # past a unit the quote left out and spaces folding drops (4.5～5.0,
        # 4.5mEq/L - 5.0, 4.5から5.0).
        if span is not None:
            folded_unit = fold_surface(normalized_unit) if normalized_unit else None
            unit_in_quote = bool(folded_unit and folded_unit in quote)
            folded_tail = fold_surface(source_tail).replace("µ", "μ")
            if (re.match(r"[0-9０-９]|[.．][0-9０-９]|[+＋−－-]\s*[0-9０-９.．]", source_tail)
                    or (not unit_in_quote and re.match(r"[+＋−－-]", source_tail))
                    or _RANGE_FOLLOWS.match(folded_tail, _QUOTED_UNIT.match(folded_tail).end())):
                unverified = True
        # A quote that starts after a salt stem can turn a prescription
        # (塩化カリウム) into a blood reading. Read the missing left context:
        # on the same line a space does not part the salt (バルプロ酸 ナトリウム);
        # a line break sets an acid-ending lab word apart (尿酸\nカリウム).
        if span is not None:
            left = source_body[max(0, span[0] - 12):span[0]]
            word = left.rstrip()
            gap = left[len(word):]
            stem = _LINE_SALT_STEM if "".join(gap.splitlines()) != gap else _SALT_STEM
            if word and stem.search(fold_surface(word)):
                unverified = True
    names = _LAB_NAMES[analyte] if analyte else (label,)
    pattern = (r"(?P<name>" + _lab_name_pattern(names)
               + r")(?![a-z])(?:値|ハ|:|=)*")
    allowed_units = _LAB_ITEM_UNITS[analyte] if analyte else _GENERIC_LAB_UNITS
    starts, ends = fold_map(evidence, casefold=True)[1:] if isinstance(evidence, str) else ([], [])
    lines = _line_starts(evidence, starts, ends) if isinstance(evidence, str) else []
    readings = []
    ambiguous = False
    row_end = -1
    folded_value = fold_surface(raw_value)
    specimen_sections = (_specimen_sections(quote, evidence, starts, ends, lines)
                         if analyte in _SPECIMEN_SHARED_ITEMS else None)
    named_readings = None   # read once, when a quoted unit first needs cutting
    for match in re.finditer(pattern, quote):
        if len(readings) > 1:
            break
        if (_glued_to_a_word(quote, match.start("name"), evidence, starts, ends)
                or _other_reading(analyte, quote, match, evidence, starts, lines, specimen_sections)):
            continue
        # Positions, not slices: each match costs only its own surroundings.
        if number is not None:
            # The number and its unit end with their source line (カリウム 4.0\nCr 0.9) or where
            # the next named reading starts after a space (カリウム 4.0mEq/L Cr 0.9).
            _, line_end = _line_span(quote, match.start(), lines)
            result = _QUOTED_RESULT.match(quote, match.end(), line_end)
            if result and result[2]:
                if named_readings is None:
                    named_readings = _named_reading_starts(quote, evidence, starts, ends)
                cut = _unit_end(named_readings, result.start(2), result.end())
                if cut < result.end():
                    result = _QUOTED_RESULT.match(quote, match.end(), cut)
            if result and normalized_quantity_number(result[1]) == number:
                if (_RANGE_FOLLOWS.match(quote, result.end()) or (
                        analyte in _SPECIMEN_SHARED_ITEMS and _QUALITATIVE_RESULT.match(quote, result.end()))):
                    continue
                # A lone slash separates readings (ナトリウム 141 / カリウム 4.4); it is no unit.
                quoted = "" if result[2] == "/" else result[2]
                if not quoted:
                    # Each unitless reading needs a lab layout in both the quote and its source line.
                    layouts = (quote,) if panel_quote == quote else (quote, panel_quote)
                    if not all(_unit_less_reading(analyte, number, layout, match, result.end(1), lines)
                               for layout in layouts):
                        continue
                unit_matches = ((_LAB_UNITS.get(quoted, quoted) == normalized_unit) if unit_key
                                else not quoted or quoted in allowed_units)
                if result.end() > row_end:
                    tail_end = _LAB_RESULT_END.search(quote, result.end(), line_end)
                    row_end = tail_end.start() if tail_end else line_end
                # A comma before another labelled result continues the panel's predicate.
                panel_end = len(panel_quote) if line_end == len(quote) else line_end
                panel_break = _LAB_RESULT_END.search(panel_quote, result.end(), panel_end)
                if (panel_break and _PANEL_ITEM.match(panel_quote, panel_break.start(), panel_end)
                        and not _closed_lab_tail(panel_quote, result.end(), panel_end)):
                    continue
                if unit_matches and _LAB_NUMBER_CLOSED_TAIL.fullmatch(quote, result.end(), row_end):
                    readings.append((match, row_end))
                elif unit_matches:
                    # Folding drops column whitespace. Verify the boundary in the original text.
                    unit_end = result.end()
                    if (unit_end < line_end and _LAB_NEXT_NUMBER.match(quote, unit_end)
                            and _spaced(evidence, starts, ends, unit_end)):
                        repeats = any(item[1] in names and _spaced(evidence, starts, ends, item.start())
                                      for item in _LAB_NEXT_NUMBER.finditer(quote, unit_end, row_end))
                        if repeats:
                            ambiguous = True
                            break
                        readings.append((match, unit_end))
        elif raw_value and quote.startswith(folded_value, match.end()):
            value_end = match.end() + len(folded_value)
            result_unit = _QUOTED_UNIT.match(quote, value_end)
            # A prefix is not the complete result: 陰性ではありません,
            # 陰性疑い etc. must stay candidates, without guessing their value.
            complete = _COMPLETE_RESULT.match(quote, result_unit.end() if unit_key else value_end)
            if complete and (unit_key is None
                             or _LAB_UNITS.get(result_unit[0], result_unit[0]) == normalized_unit):
                readings.append((match, result_unit.end()))
    supported = (len(readings) == 1 and not ambiguous and not unverified
                 and (unit_key is None or unit_key in allowed_units)
                 and (number is not None or not any(c.isdigit() for c in raw_value)))
    if supported and number is not None:
        matched_label = re.sub(r"(?:値|ハ|:|=)*$", "", readings[0][0].group())
        if len(matched_label) <= 2 and unit_key is None:
            supported = False
    # Subject, plans, comparators and reference intervals do not establish
    # a patient measurement. Ambiguous quotes remain candidates.
    if re.search(r"予定|検査依頼|目標|基準|参考", quote):
        supported = False
    if readings and isinstance(evidence, str):
        reading, _ = readings[0]
        begin, end = starts[reading.start()], ends[reading.end() - 1]
        if (clinical_scope.patient_source_scope(evidence, begin, end, patient_name=patient_name)
                not in ("patient", "past") or source_tail and clinical_scope.patient_source_scope(
                    evidence + source_tail, begin, end, patient_name=patient_name) == "conditional"):
            supported = False
    if flag:
        cues = r"高|↑|high" if flag == "high" else r"低|↓|low"
        tail = quote[readings[0][0].end():readings[0][1]] if readings else ""
        value_token = re.match(r"[+-]?[0-9]+(?:\.[0-9]+)?" + _LAB_QUOTED_UNIT, tail)
        suffix = tail[value_token.end():] if value_token else ""
        if not re.match(r"(?:ト|デ|ガ|[,、:（(])*(" + cues + ")", suffix):
            supported = False
    reported = measured_on
    measured_on = None
    # Do not mistake another sentence's date or a posting date for sampling.
    clause = ""
    if readings:   # the clause that contains the matched reading itself
        clause = _clause_at(quote, readings[0][0].start(), lines)
    sampling_day = measurement_day(clause)
    if (supported and sampling_day is not None and sampling_day[0] == "ymd"
            and measurement_day(quote) == sampling_day and re.search(r"採血|検査|測定", clause)):
        measured_on = sampling_day[1].isoformat()
    details = {}
    for key, value in (("reported_measured_on", reported), ("condition", condition)):
        if value is not None:
            if isinstance(value, str) and value.strip() and isinstance(evidence, str) and value in evidence:
                details[key] = value
            else:
                supported = False
    if subject is not None:
        if subject in ("patient", "family", "other"):
            details["subject"] = subject
        if subject != "patient":
            supported = False
    if status is not None:
        if status in ("current", "past", "planned"):
            details["status"] = status
        if status not in ("current", "past"):
            supported = False
    return {**details, "analyte": analyte,
            "measurement_type": analyte if analyte in
            {"egfr", "creatinine", "ast", "alt", "weight", "height"} else "other",
            "value": normalized_value,
            "value_kind": "decimal" if number is not None else "text",
            "unit": normalized_unit, "measured_on": measured_on if supported else None,
            "evidence": evidence,
            "confirmation": "quote_supported" if supported else "unverified"}


# Vital keys anchor to the measurement label NEAREST their value in the
# body — labels precede the number (脈は48 / 血圧120/80), units follow
# (48回／分, 98℃). A bare 回/分 or % is shared between vitals, so it is
# not a distinguishing label. sbp/dbp share the 血圧 class — position
# inside the N/M pair decides which.
_VITAL_LABELS = {
    "bt":   re.compile(r"体温|BT|Bt|bt|℃"),
    # Bare P (BT36.5 P72) — not the P of BP/SpO2/PM.
    "hr":   re.compile(r"脈拍|(?<!静)(?<!動)脈|心拍|HR|Hr|hr"
                       r"|(?<![A-Za-z])P(?![A-Za-z])"),
    "rr":   re.compile(r"呼吸|RR|Rr|rr"),
    "bp":   re.compile(r"血圧|BP|Bp|bp|収縮|拡張|mmHg"),
    "spo2": re.compile(r"SpO2|Spo2|SPO2|spo2|酸素飽和|酸素"),
    "bs":   re.compile(r"血糖|BS|Bs|bs|Glu|glu|血糖値"),
}
# Forward window: only units that sit right after the number. A label
# word after it (P72 SpO2…) names the NEXT reading, not this one.
_VITAL_UNITS = {"bt": re.compile(r"℃"), "bp": re.compile(r"mmHg")}
_VITAL_CLASS = {"bt": "bt", "hr": "hr", "rr": "rr",
                "sbp": "bp", "dbp": "bp", "spo2": "spo2", "bs": "bs"}
_VITAL_WIN_BACK = 14
_VITAL_WIN_FWD = 8


def _nearest_vital_label(body: str, s: int, e: int):
    """Label class closest to the number — a preceding label beats
    a following unit (a label after the number belongs to the NEXT
    reading: 血圧120/80 脈60)."""
    best = None
    # search the window inside the body, not a slice of it: a slice cuts
    # 'BP' to a bare 'P' whose look-behind can no longer see the 'B'
    start = max(0, s - _VITAL_WIN_BACK)
    for cls, rx in _VITAL_LABELS.items():
        m_end = None
        for m in rx.finditer(body, start, s):
            m_end = m.end()
        if m_end is not None:
            dist = s - m_end
            if best is None or dist < best[0]:
                best = (dist, cls)
    for cls, rx in _VITAL_UNITS.items():
        fm = rx.search(body[e:e + _VITAL_WIN_FWD])
        if fm is not None:
            dist = 100 + fm.start()
            if best is None or dist < best[0]:
                best = (dist, cls)
    return best[1] if best else None


_BP_SLASH_AFTER = re.compile(r"\s*[/／]")
_BP_SLASH_BEFORE = re.compile(r"[/／]\s*$")


def _bp_side(body: str, s: int, e: int):
    """120/80: before the slash is systolic, after is diastolic."""
    # the same slash grammar as _BP_PAIR: blanks around the slash are allowed
    if _BP_SLASH_AFTER.match(body, e):
        return "sbp"
    if _BP_SLASH_BEFORE.search(body, max(0, s - _VITAL_WIN_BACK), s):
        return "dbp"
    return None


# One blood-pressure reading is a written 'A/B' whose nearest label is a
# blood-pressure label (BP/血圧/mmHg — never inferred from the values, so
# an unlabelled date such as 10/12 is not one) or an explicitly
# side-labelled single value.
# numbers follow the guard's own grammar (\d+ with an optional ./． decimal)
VITAL_NUMBER_TOKEN = r"\d+(?:[.．]\d+)?"
_BP_PAIR = re.compile(rf"(?<![\d.．])({VITAL_NUMBER_TOKEN})\s*[/／]\s*({VITAL_NUMBER_TOKEN})(?!\d)(?![.．]\d)")
_BP_SIDE_WORD = re.compile(r"(収縮期|拡張期)(?:血圧)?[^0-9]*$")


def _bp_readings(body: str, keep=None):
    """(pairs, side-labelled values) of the body's blood pressures; spans
    keep(start, end) rejects — another person's, say — are left out."""
    accept = keep or (lambda s, e: True)
    pairs = set()
    for m in _BP_PAIR.finditer(body):
        if _nearest_vital_label(body, m.start(1), m.end(1)) == "bp" \
                and accept(m.start(), m.end()):
            pairs.add((_bp_number(m[1]), _bp_number(m[2])))
    sides = {"sbp": set(), "dbp": set()}
    for m in re.finditer(rf"(?<![\d.．/／]){VITAL_NUMBER_TOKEN}(?![\d.．/／])", body):
        word = _BP_SIDE_WORD.search(body[max(0, m.start() - _VITAL_WIN_BACK):m.start()])
        if word and accept(*m.span()):
            sides["sbp" if word[1] == "収縮期" else "dbp"].add(_bp_number(m[0]))
    return pairs, sides


def _bp_number(text: str) -> float:
    """The guard's token value (full-width point folded, no rounding)."""
    return float(text.replace("．", "."))


def _bp_pair_unproven(body: str, sbp, dbp, keep=None) -> bool:
    """True when sbp and dbp come from the body's blood-pressure readings
    but no single reading carries both: a side holds several different
    values and this combination is never written as one reading. Values
    with no such structure keep the existing per-value contract."""
    pairs, sides = _bp_readings(body, keep)
    if (sbp, dbp) in pairs:
        return False
    systolic = {upper for upper, _ in pairs} | sides["sbp"]
    diastolic = {lower for _, lower in pairs} | sides["dbp"]
    if sbp not in systolic and dbp not in diastolic:
        return False
    return len(systolic) > 1 or len(diastolic) > 1


# A model's flat vitals carry no person or time: a reading that is another
# person's, conditional or planned is never the patient's current value.
_NOT_PATIENT_CURRENT = ("family", "other", "conditional", "planned", "past")


# Other times a reading can be written at; the nearest mark before it decides.
_OTHER_TIME = rf"午前|午後|朝|昼|夕方?|夜|{clinical_scope.PAST_MARK}|以前|過去|先週|先月|昨年"


def _vital_current(body: str, pos: int) -> bool:
    """Whether the nearest time mark before pos in its sentence is an explicitly current one."""
    left = max(body.rfind(mark, 0, pos) for mark in "。！？!?\n") + 1
    last = None
    for last in re.finditer(rf"{clinical_scope.CURRENT_MARK.pattern}|{_OTHER_TIME}", body[left:pos]):
        pass
    return last is not None and clinical_scope.CURRENT_MARK.fullmatch(last[0]) is not None


def _vital_superseded(body: str, cls: str, spans, patient_name=None) -> bool:
    """True when the patient's same vital is explicitly reported as current and none of spans is that report."""

    def patient(start, end):
        return clinical_scope.patient_source_scope(body, start, end, patient_name=patient_name) == "patient"

    # Only the value's own same-vital readings of the patient count, never another person's equal value.
    own = [(s, e) for s, e in spans if _nearest_vital_label(body, s, e) == cls
           and patient(s, e)]
    if not own or any(_vital_current(body, s) for s, _ in own):
        return False
    # The patient's current report: a current reading (血圧は現在90/60), or a current
    # mention without one (現在の血圧は測定できませんでした).
    return (any(_nearest_vital_label(body, *m.span()) == cls and _vital_current(body, m.start()) and patient(*m.span())
                for m in _vital_numbers(body))
            or any(_vital_current(body, m.start()) and patient(*m.span())
                   for m in _VITAL_LABELS[cls].finditer(body)))


_NON_VITAL_AFTER = re.compile(r"[ \t　]*(?:名|人|歳|才|か?月|ヶ月|年|日|時|分|回目|件|階|号|番|代)")


def _vital_numbers(body):
    # The 2 in SpO2 is part of the label, not a measurement.
    return (m for m in re.finditer(r"SpO2|(?P<number>\d+(?:[.．]\d+)?)", body, re.I)
            if m["number"] is not None and not _NON_VITAL_AFTER.match(body, m.end()))


_FLOW_AFTER = re.compile(r"[ \t　]*(?:[LＬlℓ](?![A-Za-z])|リットル)")


def grounded_vitals(body: str | None, vit: dict,
                  drops: dict | None = None) -> dict:
    """Anchor each vital to the label nearest its value in the body.

    A mislabelled key ('脈は48' extracted as bs:48 — pulse shown as
    blood sugar) is clinically dangerous: when the label nearest the
    number names a different vital, remap to it; when the value is
    absent or the nearest labels disagree, drop the key. A verbatim
    value with no nearby label is kept — unverifiable, not contradicted
    (same policy as evidence)."""
    if not body or not vit:
        return vit
    toks = [(m.start(), m.end(), float(m.group().replace("．", ".")))
            for m in _vital_numbers(body)]
    issues = drops.setdefault("vitals", []) if drops is not None else []

    def note(s):
        if len(issues) < 6:
            issues.append(s)

    out = {}
    for k, val in vit.items():
        hits = [(s, e) for s, e, num in toks if num == val]
        if not hits:
            note(f"vitals.{k}={val:g} は本文に数値がありません")
            continue
        # 酸素2L: a number followed by a flow unit is oxygen delivery, never a vital
        hits = [(s, e) for s, e in hits if not _FLOW_AFTER.match(body, e)]
        hits = [(s, e) for s, e in hits
                if clinical_scope.patient_source_scope(body, s, e) not in _NOT_PATIENT_CURRENT]
        if not hits:
            note(f"vitals.{k}={val:g} は本文では本人以外・条件付き・予定・過去の記述です")
            continue
        kcls = _VITAL_CLASS[k]
        winners = {_nearest_vital_label(body, s, e) for s, e in hits}
        if kcls in winners:
            tgt = k
            if kcls == "bp":
                sides = [_bp_side(body, s, e) for s, e in hits]
                # BP80/80: the value also stands on its own side
                if k not in sides:
                    tgt = next((side for side in sides if side), k)
        else:
            winners.discard(None)
            if len(winners) != 1:
                if len(winners) > 1:
                    note(f"vitals.{k}={val:g} の測定名が本文で"
                         "一意に特定できません")
                else:
                    out[k] = val    # verbatim, unlabelled — keep
                continue
            tgt = winners.pop()
            if tgt == "bp":
                tgt = next((_bp_side(body, s, e) for s, e in hits
                            if _bp_side(body, s, e)), None)
                if tgt is None:
                    note(f"vitals.{k}={val:g} の測定名が本文で"
                         "一意に特定できません")
                    continue
        if _vital_superseded(body, _VITAL_CLASS[tgt], hits):
            note(f"vitals.{k}={val:g} は本文の現在の測定ではありません")
            continue
        if tgt != k:
            if tgt in vit or tgt in out:
                note(f"vitals.{k}={val:g} は本文では{tgt}の記述です")
                continue
            out[tgt] = val          # relabel, e.g. bs -> hr
        else:
            out[k] = val
    if "sbp" in out and "dbp" in out \
            and _bp_pair_unproven(body, out["sbp"], out["dbp"]):
        note(f"vitals.sbp/dbp={out['sbp']:g}/{out['dbp']:g} は"
             "本文で同じ測定ではありません")
        del out["sbp"], out["dbp"]
    return out


def patient_vitals(values, body, *, patient_name=None):
    """Filter flat cached vital values against original patient spans without reinterpreting other-person measurements."""
    if not isinstance(values, dict) or not isinstance(body, str):
        return {}
    kept = {}
    for key, pattern in VITAL_PATTERNS.items():
        for match in re.finditer(pattern, body):
            if clinical_scope.patient_source_scope(body, match.start(), match.end(), patient_name=patient_name,
                                    measurement=True) != "patient":
                continue
            actual = vital_match_values(key, match)
            present = [field for field in actual if type(values.get(field)) in (int, float)]
            if len(present) == 2 and any(values[field] != actual[field] for field in present):
                continue            # both sides cached: only this whole reading may match
            for field in present:
                if values[field] == actual[field]:
                    kept[field] = actual[field]
    # Partial LLM blood pressures still need their own label, side and patient span.
    partial = {key: values[key] for key in ("sbp", "dbp")
               if key not in kept and type(values.get(key)) in (int, float)}
    grounded = grounded_vitals(body, partial)
    for match in re.finditer(r"\d+(?:[.．]\d+)?", body):
        start, end = match.span()
        if _nearest_vital_label(body, start, end) != "bp":
            continue
        side = _bp_side(body, start, end)
        label = _BP_SIDE_WORD.search(body[max(0, start - _VITAL_WIN_BACK):start])
        if side is None and label is not None:
            side = "sbp" if label[1] == "収縮期" else "dbp"
        if side is None or clinical_scope.patient_source_scope(body, start, end, patient_name=patient_name,
                                                measurement=True) != "patient":
            continue
        if side in partial and grounded.get(side) == partial[side] == float(match[0].replace("．", ".")):
            kept[side] = partial[side]
    if "sbp" in kept and "dbp" in kept and _bp_pair_unproven(
            body, kept["sbp"], kept["dbp"],
            keep=lambda s, e: clinical_scope.patient_source_scope(
                body, s, e, patient_name=patient_name) == "patient"):
        del kept["sbp"], kept["dbp"]  # two readings never make one pair
    return _current_only(kept, body, patient_name)  # an earlier reading is not the current one

VITAL_PATTERNS = {
    "bt":   r"(?:体温|BT)[:：は]?\s*(\d{2}(?:[.．]\d)?)(?![\d.．])\s*[℃度]?",
    # 不整脈 is a finding, not a pulse label ("不整脈は20回" ≠ HR 20)
    "hr":   r"(?:脈拍|(?<!静)(?<!動)(?<!整)脈|HR|心拍数?)[:：は]?\s*(\d{2,3})(?![\d.．])",
    "rr":   r"(?:呼吸(?:数)?|RR)[:：は]?\s*(\d{1,2})(?![\d.．])",
    # 血圧 10/15 132/80: a month/day written between the label and the reading is not the reading
    "sbp":  r"(?:血圧|BP)[:：は]?\s*(?:(?:1[0-2]|0?[1-9])[/／](?:3[01]|[12]\d|0?[1-9])"
            r"(?:\s*[（(][月火水木金土日][）)])?\s*(?:は|に|の|で)?\s*(?=\d{2,3}\s*[/／]\s*\d{2,3}(?!\d)(?![.．]\d)))?"
            r"(\d{2,3})\s*[/／]\s*(\d{2,3})(?!\d)(?![.．]\d)",
    # a number followed by a flow unit is oxygen delivery (酸素10L),
    # never a saturation reading
    "spo2": r"(?:SpO2|Spo2|SPO2|spo2|酸素)[:：は]?\s*(\d{2,3})(?![\d.．])"
            r"(?!\s*(?:[LＬlℓ]|リットル))\s*[%％]?",
    "bs":   r"(?:血糖|BS|Glu)[:：は]?\s*(\d{2,3})(?![\d.．])",
}


def vital_match_values(key: str, match) -> dict:
    """Values one VITAL_PATTERNS match reads: both blood-pressure sides, else one int or float."""
    if key == "sbp":
        sbp, dbp = int(match[1]), int(match[2])
        # a pair outside physiological range (a date, a ratio) is not a blood pressure;
        # the floor stays above any month (M/D dates) but keeps shock readings such as 40/20
        return {"sbp": sbp, "dbp": dbp} if 30 <= sbp <= 300 and 10 <= dbp <= 200 and sbp > dbp else {}
    value = match[1].replace("．", ".")  # int/float take full-width digits
    return {key: float(value) if "." in value else int(value)}


def absolute_date(text: str) -> str | None:
    """occurred_at only when the original expression already carries an
    absolute date — relative/ambiguous text stays null and the raw
    time_text preserves it (spec §15.2)."""
    if not isinstance(text, str):
        return None
    m = re.match(r"^\s*(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", text)
    if not m:
        return None
    y, mo, d = int(m[1]), int(m[2]), int(m[3])
    if not (2000 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31):
        return None
    from datetime import date
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


_VITAL_UNMEASURED = re.compile(r"測定不能|測れ(?:な|ませ|ず)|測定でき(?:な|ませ|ず)|未測定")


def vital_threshold_flags(vit: dict, body: str | None,
                           thresholds: dict) -> list[dict]:
    """Deterministic threshold crossings on validated vitals.

    Returns [{key, value, rule, evidence}] — the reading's own body
    span (±20 chars) as the verbatim quote. A crossing whose reading
    cannot be anchored to its label, is not the patient's current reading
    in its own source clause, or is bound to an unmeasurable marker in that
    clause, does not flag."""
    if not body or not vit:
        return []
    toks = [(m.start(), m.end(), float(m.group().replace("．", ".")))
            for m in re.finditer(r"\d+(?:[.．]\d+)?", body)]
    rules = (("spo2", "lte", thresholds.get("spo2_lte")),
             ("sbp", "lte", thresholds.get("sbp_lte")),
             ("sbp", "gte", thresholds.get("sbp_gte")),
             ("bs", "lte", thresholds.get("bs_lte")))
    out = []
    for key, op, limit in rules:
        if limit is None or key not in vit:
            continue
        val = vit[key]
        if not ((op == "lte" and val <= limit)
                or (op == "gte" and val >= limit)):
            continue
        span = None
        for s, e, num in toks:
            if num != val:
                continue
            cls = _nearest_vital_label(body, s, e)
            if cls == "bp":
                cls = _bp_side(body, s, e) or cls
            if cls == key:
                span = (s, e)
                break
        if span is None:
            continue
        s, e = span
        clause = clinical_scope.source_assertion_span(body, body[s:e], anchor=(s, e))
        text = body[clause[0]:clause[1]] if clause else ""
        if (clinical_scope.patient_source_scope(body, s, e, measurement=True) != "patient"
                or _VITAL_UNMEASURED.search(text)):
            continue
        out.append({"key": key, "value": val,
                    "rule": f"{key}_{op}_{limit:g}",
                    "evidence": body[max(0, s - 20):min(len(body), e + 20)]
                    .strip()})
    return out



def prose_preserves_current_readings(text: str, body) -> bool:
    """Do not present a source's explicitly noncurrent reading without its qualifier."""
    if not isinstance(body, str):
        return True
    # Only explicit measurement syntax is checked, never a nearby drug dose or body weight.
    readings = [(m.start(group), m.end(group))
                for pattern in (*VITAL_PATTERNS.values(),
                                r"(?:収縮期|拡張期)(?:血圧)?[:：はが=\s]*(\d+(?:[.．]\d+)?)")
                for m in re.finditer(pattern, text) for group in range(1, (m.lastindex or 0) + 1)]
    for start, end in readings:
        cls = _nearest_vital_label(text, start, end)
        if cls is None or clinical_scope.patient_source_scope(text, start, end) != "patient":
            continue
        left = max(text.rfind(mark, 0, start) for mark in "。！？!?\n") + 1
        if (re.search(_OTHER_TIME, text[left:start])
                and not _vital_current(text, start)):
            continue
        hits = [m.span() for m in re.finditer(r"\d+(?:[.．]\d+)?", body)
                if _bp_number(m[0]) == _bp_number(text[start:end])
                and _nearest_vital_label(body, *m.span()) == cls]
        if hits and (all(clinical_scope.patient_source_scope(body, s, e)
                         in _NOT_PATIENT_CURRENT for s, e in hits)
                     or _vital_superseded(body, cls, hits)):
            return False
    return True

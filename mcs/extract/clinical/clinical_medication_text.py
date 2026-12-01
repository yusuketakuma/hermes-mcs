"""薬剤名の表層正規化と、薬剤属性が原文に書かれているかの判定を担う。"""
import re
import unicodedata
from typing import Literal, TypedDict

import clinical_scope
from mcs_util import locate_quote_span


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

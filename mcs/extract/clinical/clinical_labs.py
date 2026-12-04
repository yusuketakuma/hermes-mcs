"""引用に結び付いた検査値の候補を、検査名・単位・検査表の書式から読み取る。"""
import bisect
import re
import unicodedata
from decimal import Decimal
from typing import Literal, TypedDict

import clinical_scope
from clinical_dates import _DATE, _MONTH_DAY, measurement_day
from clinical_medication_text import MED_FORMS, _MED_STRENGTH, fold_surface
from mcs_util import fold_map, locate_quote_span
from semantic_quantities import normalized_quantity_number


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
_LAB_LATER_SENTENCE = re.compile(r"[。;；][^\r\n\v\f\x1c-\x1e\x85\u2028\u2029]*")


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
    # A closing report (主治医に連絡済み) reads values without a unit only under a lab heading: a list
    # without one may be doses (カリウム 2、マグネシウム 3).
    return (bool(_LAB_PREFIX.fullmatch(quote, start, at))
            and _closed_lab_tail(quote, value_end, last, reported=bool(_LAB_HEADING_WORD.search(quote, start, at))))


def _closed_lab_tail(quote: str, start: int, line_end: int, *, reported: bool = True) -> bool:
    stop = _LAB_TAIL_END.search(quote, start, min(line_end, start + _LAYOUT_REACH))
    end = stop.start() if stop else line_end
    if end - start > _LAYOUT_REACH:
        return False
    # A closing report is read only as the last words of its line: a sentence after it may set a
    # condition on the values (、主治医に連絡済み。5.5を超えたら連絡).
    tail = _REPORTED_LAB_TAIL if reported and _LINE_CLOSE.fullmatch(quote, end, line_end) else _LAB_TAIL
    return tail.fullmatch(quote, start, end) is not None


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
_LAB_HEADING = "|".join((
    *map(re.escape, sorted(LAB_SECTION_HEADINGS, key=len, reverse=True)),
    r"(?:血液|生化学?|電解質|定期|本日|今日|今回)?(?:採血|検査|測定)(?:結果|値|データ|所見)?",
    r"電解質|生化学?|緊急値",
))
_LAB_HEADER = rf"{_LAB_HEADING}|本日|今日|今回"
_LAB_HEADING_WORD = re.compile(fold_surface(_LAB_HEADING))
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
# A comma can separate another labelled reading or a separate prescription: a drug name, with a salt
# stem (アスパラギン酸カリウム, 塩化カリウム), a dosage form (ラシックス錠, 徐放錠) or a strength after it, and
# then its dose (アスパラK 分3, ラシックス錠20mg 1錠, KCL 分3). A dose direction or dosage form alone
# has no such name (カリウム 4、分2).
# A Latin word is a drug name only from this list: any other (po, tds, mL, ER) may be a dose direction
# or a unit of the reading's own dose.
_LATIN_DRUG_NAMES = r"kcl"
_NAMED_PRESCRIPTION = (rf"(?:(?:(?:[ァ-ヺー]*+|[一-龥]*){_SALT_ENDING}[ァ-ヺー]++|[ァ-ヺー]++|[一-龥]+薬)[a-z]*"
                       rf"|(?:{_LATIN_DRUG_NAMES})(?![a-z]))(?:(?:徐放)?(?:{MED_FORMS}))?(?:{_MED_STRENGTH})?"
                       rf"(?:分[0-9]|[0-9]+(?:{MED_FORMS}|包))")
_AFTER_COMMA = rf"[、,](?!(?:ドライシロップ|{MED_FORMS}))"
_PANEL_ITEM = re.compile(fold_surface(
    rf"{_AFTER_COMMA}(?:{_LAB_QUALIFIER}{_LAB_RESULT.pattern}(?:{_READING_UNIT})?|{_READING})"))
_LAB_COPULA = r"(?:でした|です|だった|である)"
_LAB_TAIL_WORDS = (
    rf"{_PANEL_ITEM.pattern}|[/:|・=]|-(?!$)|\((?![0-9.]+\))[^()]*\)|前回(?:は|:)?[0-9]+(?:\.[0-9]+)?(?:{_READING_UNIT})?|{_READING}"
    r"|[、,]?[でとにがはも]?(?:高値|低値|高め|低め|上昇|低下|高|低|↑++|↓++|high|low|改善|悪化|横ばい|不変"
    r"|著変なし|変化なし|安定|(?:次回)?再検査?|要?経過観察|推移|正常(?:範囲|値)?内?|異常なし|基準(?:値|範囲)?内"
    r"|報告(?:します|しました|あり|済み)?|採血|検査|測定)"
    r"|[、,](?:検査)?結果を(?:(?:主治医|医師|担当医)に)?(?:共有|報告)(?:しました|済み)$"
    r"|[、,]?(?:主治医|医師|担当医)に報告(?:しました|済み)?"
    r"|[、,]?(?:本人|患者|家族)に説明(?:しました|済み)?"
    rf"|{_LAB_COPULA}")
_LAB_TAIL = re.compile(fold_surface(rf"(?>{_LAB_TAIL_WORDS})*+"))
# No hyphen ends the tail of a unit-less reading: _LAB_TAIL reads it, and a trailing one
# leaves the reading open (128-, the first end of a range).
# A report that closes a panel, read once and only at the end of its line (see _closed_lab_tail).
_LAB_REPORT = (r"(?:[、,](?:(?:主治医|医師|担当医)に連絡(?:しました|済み)|経過観察となりました|前回と著変なし"
               r"|次回採血は[0-9]+(?:日|週間?|か月|ヶ月|カ月)後)(?:とのこと)?|とのこと)$")
_REPORTED_LAB_TAIL = re.compile(fold_surface(rf"(?>{_LAB_REPORT}|{_LAB_TAIL_WORDS})*+"))
_LINE_CLOSE = re.compile(r"[。;]?\s*")
_LAB_TAIL_END = re.compile(fold_surface(
    rf"[。;]|\.(?![0-9])|の?ため|により|{_LAB_COPULA}(?={_PANEL_ITEM.pattern})|{_AFTER_COMMA}(?={_NAMED_PRESCRIPTION})"))
_LAYOUT_REACH = 256   # characters read on each side of a reading; longer lines are no layout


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
            # A later sentence on the line stays visible to a report closing the panel (。5.5を超えたら連絡).
            later = _LAB_LATER_SENTENCE.match(source_body, span[1] + len(source_tail))
            panel_quote += fold_surface(source_tail + (later[0] if later else "")).replace("µ", "μ")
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

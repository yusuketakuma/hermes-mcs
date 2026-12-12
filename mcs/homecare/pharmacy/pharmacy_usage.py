"""用法の文字を決まった書き方だけ規則で読む。読めないものは空で返し、推測で埋めない。"""
from __future__ import annotations

import re

TIMING_WORDS = {"morning": "朝", "noon": "昼", "evening": "夕", "bedtime": "眠前", "waking": "起床時"}
LINE_KINDS = {"regular": "毎日使う薬", "prn": "頓用", "topical": "外用", "injection": "注射", "other": "その他"}

_PRN = re.compile(r"頓服|頓用|必要時|疼痛時|症状時|発作時|その都度|臨時")
_TOPICAL = re.compile(r"貼付|貼る|塗布|塗る|点眼|点鼻|吸入|坐剤|浣腸|うがい|湿布|外用")
_INJECTION = re.compile(r"注射|皮下注|静注|筋注")
_PER_DAY = re.compile(r"(?:1?日|毎日)\s*([0-9]{1,2})\s*回|([0-9])\s*回\s*(?:に分け|ずつ)|分\s*([0-9])\b")
_INTERVAL_SPARSE = re.compile(r"隔日")
_INTERVAL_WEEKLY = re.compile(r"週\s*1\s*回|毎週")
_DAILY_QTY = re.compile(r"1\s*日\s*([0-9]+(?:\.[0-9]+)?)\s*(錠|包|枚|カプセル|mg|g|mL|ml|単位|本|瓶|袋)")
_PER_DOSE_QTY = re.compile(r"1\s*回\s*([0-9]+(?:\.[0-9]+)?)\s*(錠|包|枚|カプセル|mg|g|mL|ml|単位|本|瓶|袋)")
_EVERY_MEAL = re.compile(r"毎食(?:直前|前|後|間)?")  # 毎食後・毎食前: morning, noon and evening
_TIMING_PATTERNS = [("waking", re.compile(r"起床時|起床後")), ("morning", re.compile(r"朝食?|毎朝")),
                    ("noon", re.compile(r"昼食?|正午")), ("evening", re.compile(r"夕食?|毎夕")),
                    ("bedtime", re.compile(r"眠前|就寝前|寝る前"))]
_SPAN_PATTERNS = [_PRN, _TOPICAL, _INJECTION, _PER_DAY, _INTERVAL_SPARSE, _INTERVAL_WEEKLY, _DAILY_QTY, _PER_DOSE_QTY,
                  _EVERY_MEAL, re.compile(r"食前|食後|食間|食直前"), re.compile(r"服用"), *(pattern for _name, pattern in _TIMING_PATTERNS)]


def read(dose, usage):
    """Parse one line's dose and usage text. Returns the line fields plus ``unread`` parts; never guesses."""
    text = f"{dose or ''} {usage or ''}".strip()
    out = {"line_kind": "", "timings": [], "per_day": None, "daily_quantity": None, "quantity_unit": "",
           "interval_days": None, "unread": []}
    if not text:
        return out
    if _PRN.search(text):
        out["line_kind"] = "prn"
    elif _INJECTION.search(text):
        out["line_kind"] = "injection"
    elif _TOPICAL.search(text):
        out["line_kind"] = "topical"
    every_meal = ("morning", "noon", "evening") if _EVERY_MEAL.search(text) else ()
    times = [name for name, pattern in _TIMING_PATTERNS if name in every_meal or pattern.search(text)]
    out["timings"] = times
    per_day = _PER_DAY.search(text)
    # On an as-needed line "1日3回まで" is a ceiling, not how many times a day it is taken.
    if per_day and out["line_kind"] != "prn":
        out["per_day"] = int(next(group for group in per_day.groups() if group))
    if _INTERVAL_SPARSE.search(text):
        out["interval_days"] = 2
    elif _INTERVAL_WEEKLY.search(text):
        out["interval_days"] = 7
    daily = _DAILY_QTY.search(text)
    if daily:
        out["daily_quantity"], out["quantity_unit"] = float(daily.group(1)), daily.group(2)
    else:
        per_dose = _PER_DOSE_QTY.search(text)
        if per_dose and out["per_day"]:
            out["daily_quantity"], out["quantity_unit"] = float(per_dose.group(1)) * out["per_day"], per_dose.group(2)
    if out["line_kind"] == "" and (times or out["per_day"] or out["daily_quantity"]):
        out["line_kind"] = "regular"
    # What is left once every recognized pattern is blanked out is what the rules could not read.
    rest = text
    for pattern in _SPAN_PATTERNS:
        rest = pattern.sub(" ", rest)
    rest = re.sub(r"[\s、。・/\-]+", "", rest)
    if re.fullmatch(r"[ぁ-ん]{1,2}", rest or ""):
        rest = ""  # a dangling particle or filler hiragana is not an unread part
    if rest:
        out["unread"] = [rest]
    return out

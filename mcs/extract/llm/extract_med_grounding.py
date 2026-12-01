"""本文中の薬剤名の位置特定と、二剤を並べた報告の動作読取りを行う。"""
import re
import unicodedata

import clinical_scope
from mcs_util import fold_map


def flat_text(text: str) -> str:
    """NFKC-normalized text with all whitespace removed."""
    return "".join(unicodedata.normalize("NFKC", text).split())


def _med_name_spans(text, name):
    """Locate whole alphanumeric drug names while retaining original offsets."""
    from extract_schema import RX_DOSE_ONE

    folded, starts, ends = fold_map(text)
    needle = flat_text(name)
    if not needle:
        return []
    spans = []
    for match in re.finditer(r"(?=" + re.escape(needle) + r")", folded):
        left, right = match.start(), match.start() + len(needle)
        if ((left and starts[left - 1] == starts[left])
                or (right < len(starts) and starts[right] == starts[right - 1])):
            continue
        if left and not text[ends[left - 1]:starts[left]]:
            prefix = folded[:left]
            if (re.search(r"[\wァ-ヶー一-龥々]$", prefix)
                    and not re.search(
                        r"(?:は|が|も|の|を|に|と|へ|で|"
                        r"(?:本日|今日|昨日|明日|明後日|今朝|現在|既に|すでに)(?:から|より|に)?|"
                        r"(?:開始|中止|追加|再開|減量|増量)し|"
                        r"(?:降圧|抗菌|抗生|睡眠|鎮痛|解熱鎮痛|解熱|抗凝固|抗血小板|利尿|緩下|"
                        r"抗精神病|抗うつ|抗不安|抗てんかん|抗アレルギー|糖尿病|整腸|制吐)(?:薬|剤))$", prefix)):
                continue
        after = right
        dose = re.match(RX_DOSE_ONE, folded[after:], re.I)
        if dose:
            after += dose.end()
        if after < len(folded) and re.match(r"[A-Za-z0-9ァ-ヶー一-龥々]", folded[after]) and not re.match(
                r"(?:(?:開始|中止|再開|変更|追加|減量|増量|停止|終了)(?:しました|した|済み|予定(?:です)?)?"
                r"|(?:継続|服用|内服|使用|投与)(?:中(?:です)?|しています|している))(?=$|[。．！？!?;；、,])",
                folded[after:]):
            continue
        if after < len(folded) and re.match(r"[ぁ-ゖ]", folded[after]):
            particle = re.match(r"(?:から|より|を|は|が|も|の|に|へ|と|で|や)", folded[after:])
            if not particle:
                continue
            rest = folded[after + particle.end():]
            # A following hiragana word must be an explicit assertion, not a
            # product-name continuation such as のど飴 or はちみつ味.
            if rest and re.match(r"[ぁ-ゖ]", rest):
                if particle.group() == "の" or not re.match(
                        r"(?:する|した|して|しない|しません|し|され|せず|ある|あり|ありません|"
                        r"ない|なく|なし|います|いない|いる|いただ|ください|もら|"
                        r"やめ(?:ました|ません|ます|た|る|ています|ている|て|ず|ない)|"
                        r"の(?:み(?:ました|ます|ません)|んで(?:います|いる|いました|いない|いません)|む|まない|まず))", rest):
                    continue
        spans.append((starts[left], ends[right - 1]))
    return spans


def _compound_medication_action(body, item, start, end):
    """Read the first action in a narrowly structured two-drug report."""
    from extract_schema import RX_DOSE

    if item.get("subject") != "patient" or item.get("negated") is not False:
        return None
    # A later correction, or another occurrence of the same drug elsewhere in
    # the message, requires the ordinary conservative path rather than a guess.
    if (len(body) > 20000 or len(_med_name_spans(body, item["name"])) != 1
            or re.search(r"訂正|修正|撤回|取消|取り消|誤り|間違|同薬|同剤|当該薬|その薬|この薬|該当薬|前の薬", body)):
        return None
    left = max(body.rfind(mark, 0, start) for mark in "。！？!?;；\n") + 1
    stop = re.search(r"[。！？!?;；\n]", body[end:])
    right = end + stop.start() if stop else len(body)
    if right - left > 512 or (right < len(body) and body[right] in "？?!！"):
        return None
    if clinical_scope.source_axes(body, start, end, default="unknown") != ("patient", "current"):
        return None
    sentence = flat_text(body[left:right])
    name = flat_text(item["name"])
    pattern = (r"本人(?:は|が|の)" + re.escape(name) + RX_DOSE
               + r"(?:を|は|も)(?P<action>開始|中止)"
               + r"し[、,](?P<other>[一-龥々ァ-ヶーA-Za-z0-9]{2,60}?)" + RX_DOSE
               + r"(?:を|は|も)(?:開始|中止)(?:しました|した)")
    match = re.fullmatch(pattern, sentence, re.I)
    if not match or match["other"].casefold() == name.casefold():
        return None
    if not re.search(r"薬|剤|錠|[ァ-ヶー]{2,}", match["other"]):
        return None
    return {"開始": "start", "中止": "stop"}[match["action"]]


def _compound_medication_done(body, item, start, end):
    action = _compound_medication_action(body, item, start, end)
    return (action is not None and action == item.get("action")
            and item.get("status") == {"start": "current", "stop": "past"}[action])


def nonspecific_med_name(name: str) -> bool:
    """Bare medication words and person-owned variants identify no particular drug."""
    generic = re.fullmatch(r"(?:(.+)の)?(?:薬|お薬|内服薬|処方薬|服用薬)", flat_text(name))
    return bool(generic and (not generic[1]
                            or clinical_scope.person_scope(generic[1], None) != "unknown"
                            or re.fullmatch(clinical_scope.NAMED_PERSON, generic[1])))

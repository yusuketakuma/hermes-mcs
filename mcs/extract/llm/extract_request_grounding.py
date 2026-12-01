"""依頼項目が本文の依頼表現・宛先・取消しと対応しているかを判定する。"""
import re

import clinical_scope
import clinical_values
from mcs_util import locate_quote_span


def _listed_request_covers(action, text):
    """Match explicitly requested confirmation/contact lists by full target names."""
    if not isinstance(action, str) or not isinstance(text, str) or not re.search(
            r"(?:お願い(?:します|いたします)?|(?:して)?ください|(?:して)?下さい)\s*$", text):
        return False
    source = clinical_values.request_action_key(text.replace("、", "と").replace(",", "と"))
    source = re.sub(rf"^(?:{clinical_scope.FAMILY_PERSON}|{clinical_scope.OTHER_PERSON})"
                    r"(?:が|は|から|より|の(?:依頼|報告)(?:で|を受け))"
                    r"(?=(?:ご本人|本人|患者|利用者)の)", "", source)
    source = re.sub(r"^(?:ご本人|本人|患者|利用者)の", "", source)
    parts = re.split(r"(?<=確認)と|(?<=連絡)と", source)
    if len(parts) < 2 or any(not re.fullmatch(
            r"[一-龥々ぁ-んァ-ヶーA-Za-z0-9]{1,40}(?:確認|連絡)", part)
            or re.search(r"終え|済み|完了|不要|しない|しません|中止|取消|撤回", part) for part in parts):
        return False
    aliases = {"血圧の記録": "血圧記録", "血糖の記録": "血糖記録"}
    normalized = [aliases.get(part[:-2], part[:-2]) + part[-2:] for part in parts]
    wanted = clinical_values.request_action_key(action)
    if wanted.endswith(("確認", "連絡")):
        wanted = aliases.get(wanted[:-2], wanted[:-2]) + wanted[-2:]
    if wanted in normalized:
        return True
    if len({part[-2:] for part in normalized}) != 1:
        return False
    combined = "と".join([*(part[:-2] for part in normalized[:-1]), normalized[-1]])
    return wanted == combined


def _foreign_request_target(body, quote):
    """Hold an explicit other-person target, including its earlier list owner."""
    span = locate_quote_span(body, quote) if isinstance(body, str) and isinstance(quote, str) else None
    if span is None:
        return False
    left = max(body.rfind(mark, 0, span[0]) for mark in "。！？!?;；\n") + 1
    right = min((pos for mark in "。！？!?;；\n" if (pos := body.find(mark, span[1])) >= 0), default=len(body))
    sentence = body[left:right]
    owner = rf"(?:{clinical_scope.FAMILY_PERSON}|{clinical_scope.OTHER_PERSON})(?:さん|様)?の"
    for match in re.finditer(owner, sentence):
        rest = sentence[match.end():]
        actor = re.match(r"(?:依頼|報告)(?:で|を受け)(?=(?:ご本人|本人|患者|利用者)の)", rest)
        if not actor:
            return True
    recipient = rf"(?:{clinical_scope.FAMILY_PERSON}|{clinical_scope.OTHER_PERSON})(?:さん|様)?に"
    for match in re.finditer(recipient, sentence):
        rest = sentence[match.end():]
        if not re.match(r"(?:ご本人|本人|患者|利用者)の|(?:連絡|報告|伝え)", rest):
            return True
    return False


def _request_expression_covers(body, assertion, action, kind):
    """Require an action-bound positive request, question or self-plan in its source sentence."""
    if not isinstance(body, str) or not isinstance(action, str):
        return False
    start, end = assertion[1:3]
    left = max(body.rfind(mark, 0, start) for mark in "。！？!?;；\n") + 1
    right = min((pos for mark in "。！？!?;；\n" if (pos := body.find(mark, end)) >= 0), default=len(body))
    sentence = body[left:right]
    markers = {
        "request": r"(?:してください|して下さい|ください|下さい|お願い(?:します|いたします|致します|したいです|したい|できますか|できませんか)|"
                   r"してほしい|して欲しい|(?:して)?(?:いただけ|頂け|もらえ)(?:ますか|ませんか|ると(?:助かります|幸いです|ありがたいです)))",
        "question": r"(?:してください|して下さい|ください|下さい|お願い(?:します|いたします|致します|できますか|できませんか)|"
                    r"(?:して)?(?:いただけ|頂け|もらえ)(?:ますか|ませんか)|できますか|しますか|ですか|でしょうか)",
        "self_plan": r"(?:する予定です|する予定|します|いたします)",
    }
    wanted = clinical_values.request_action_key(action)
    if not wanted:
        return False
    # The optional kind describes the request; only an explicit kind permits self-plan wording.
    pattern = markers[kind] if kind in markers else "(?:" + markers["request"] + "|" + markers["question"] + ")"
    for marker in re.finditer(pattern + r"(?![一-龥々ぁ-んァ-ヶーA-Za-z0-9])", sentence):
        if marker.start() < start - left:
            continue
        # A request form that is itself denied or quoted as absent is no request.
        if re.match(r"[、,]?\s*(?:という|との)?(?:依頼|お願い|要望)(?:は|も|では|じゃ)?(?:ありません|ない|ございません|なし)",
                    sentence[marker.end():]):
            continue
        phrase = sentence[:marker.end()]
        if _listed_request_covers(action, phrase):
            return True
        # Courtesy adverbs between the action and the request form name no other action.
        between = re.sub(r"(?:(?:どうぞ)?(?:よろしく|宜しく)|至急|早めに|念のため|再度)$", "",
                         sentence[start - left:marker.start()])
        preceding = clinical_values.request_action_key(between).rstrip("をの")
        if preceding.endswith(wanted) and preceding.count(wanted) == 1:
            return True
    return False


def _adjacent_request_cancellation(body, assertion):
    """Hold a request when its next sentence explicitly cancels that request."""
    if not isinstance(body, str):
        return False
    start = assertion[1]
    boundary = re.search(r"[。！？!?;；\n]", body[start:])
    if boundary is None:
        return False
    following = body[start + boundary.end():].lstrip()
    return bool(re.match(
        r"(?:その依頼|上記の依頼|先ほどの依頼|そのお願い)(?:を|は)"
        r"(?:取り消しました|取り消した|取消しました|取消した|撤回しました|撤回した|"
        r"キャンセルしました|キャンセルした)(?=。|$)", following))


def _direct_request_covers(action, text):
    """Match a written positive request after a patient owner or unrelated reason."""
    if not isinstance(action, str) or not isinstance(text, str):
        return False
    wanted = clinical_values.request_action_key(action)
    if not wanted.endswith(("確認", "連絡")) or len(wanted) <= 2:
        return False
    target, verb = wanted[:-2], wanted[-2:]
    aliases = {"血圧記録": "血圧の記録", "血糖記録": "血糖の記録",
               "血圧の記録": "血圧記録", "血糖の記録": "血糖記録"}
    variants = [target] + ([aliases[target]] if target in aliases else [])
    pattern = (r"(?:" + "|".join(map(re.escape, variants)) + r")(?:の|を)?"
               + verb + r"(?:を)?(?:して)?(?:お願いします|お願い|ください|下さい)"
               r"(?![一-龥々ぁ-んァ-ヶーA-Za-z0-9])")
    for match in re.finditer(pattern, text):
        before = text[:match.start()].strip()
        if re.fullmatch(rf"(?:(?:{clinical_scope.FAMILY_PERSON}|{clinical_scope.OTHER_PERSON})"
                        r"(?:さん|様)?(?:に|へ))?(?:ご本人|本人|患者|利用者)の", before):
            return True
        if re.fullmatch(r"[^。！？!?;；\n]{1,40}(?:たら|場合は|ときは)(?:ご本人|本人|患者|利用者)の", before):
            return True
        if (re.fullmatch(r"(?:ご本人|本人|患者|利用者)は[^、,。！？!?;；\n]{1,60}(?:ので|ため)", before)
                and not re.search(r"確認|連絡|教え|依頼|もし|場合|とき|たら|れば|なら|可能性|疑い|不明|未確認|予定|"
                                  + clinical_scope.FAMILY_PERSON
                                  + "|" + clinical_scope.OTHER_PERSON, before)):
            return True
    return False

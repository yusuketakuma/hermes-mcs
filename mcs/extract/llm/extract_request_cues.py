"""本文中の確認・連絡・質問の依頼候補を見つけ、抽出された依頼が覆っているかを判定する。"""
import re


# The rule hint's own action word. A quote spanning several requests covers
# a hint only when the extracted action names it, not by overlap alone.
_REQUEST_STEMS = {"confirm": "確認", "contact": "連絡", "ask": "教え"}


_REQUEST_END = (r"(?:お願い|ください|下さい|いただけ|いただきたい|いただきますよう|頂け|頂きたい"
                r"|頂きますよう|ほしい|欲しい|願います)")

# A stem is requested only when the request ending follows it directly
# (確認をお願い, 確認してください) or when it is listed (と/や/、) through the
# following confirm/contact stems up to one that is directly requested. Free text never
# reaches a later ending past a report (連絡をいただきましたが…教えてください,
# 確認と連絡を終えたので…連絡してください).
_REQUEST_DIRECT = rf"(?:を)?(?:して)?{_REQUEST_END}"

# one listing step: a particle, then text up to the NEXT confirm/contact stem
_CLAUSE_MARK = r"ので|から|ため|けど|けれど|が、|、"

_REQUEST_LINK = (r"(?:(?:と|や|・|及び|および)、?|、)"
                 rf"(?:(?!確認|連絡|{_CLAUSE_MARK})[^。！？!?;；\r\n])*(?:確認|連絡)")

_REQUEST_CUES = {
    # any number of listed stems, the last directly requested (確認と…確認と…確認をお願い)
    kind: re.compile(rf"{stem}(?=(?:{_REQUEST_LINK})*{_REQUEST_DIRECT})")
    for kind, stem in (("confirm", "確認"), ("contact", "連絡"))}

_REQUEST_CUES["ask"] = re.compile(r"教えて(?:ください|いただけ|欲しい)")

def _request_cues(body):
    """Every sentence's confirm/contact/ask request, for the quality re-check only.

    The rule hints keep one entry per pattern, so a second kind in the same
    sentence (確認と…連絡をお願い) or a second sentence of one kind is not
    hinted. A stem counts only as the object of a request ending, never
    inside a noun (連絡記録) or a finished report (連絡をいただきました)."""
    cues = []
    for sentence in re.finditer(r"[^。！？!?;；\r\n]+", body):
        ctx = sentence[0].strip()
        for kind, rx in _REQUEST_CUES.items():
            found, start = [], 0
            for m in rx.finditer(ctx) if ctx else ():
                # the target lies between the previous stem and this one; the
                # clause (after ので/から/、…) is what a negation must sit in
                found.append({"kind": kind, "ctx": ctx,
                              "chunks": _request_target(ctx[start:m.start()]),
                              "clause": ctx[_clause_start(ctx[:m.start()]):_clause_end(ctx, m.end())]})
                start = m.end()
            _distinct_targets(found)
            if len(found) > 1:
                # 記録の確認と検査値の確認: one quote and one 確認 must not cover both
                for cue in found:
                    cue["siblings"] = [o["target"] for o in found if o is not cue]
            cues += found
    return cues


def _clause_start(before):
    """Start of the clause holding a request stem (after ので, から, 、 …)."""
    marks = list(re.finditer(_CLAUSE_MARK, before))
    return marks[-1].end() if marks else 0


def _clause_end(ctx, stem_end):
    """End of the clause holding a request: past its listed stems and request
    ending, up to the next clause mark (…してください、転倒はありません)."""
    chain = re.match(rf"(?:{_REQUEST_LINK})*{_REQUEST_DIRECT}", ctx[stem_end:])
    tail = stem_end + (chain.end() if chain else 0)
    mark = re.search(_CLAUSE_MARK, ctx[tail:])
    return tail + mark.start() if mark else len(ctx)


def _distinct_targets(found):
    """Each cue's target: its last word, extended (血圧の記録 vs 血糖の記録) only
    for cues whose targets would otherwise coincide; a unique one stays short."""
    sizes = [1] * len(found)
    while True:
        names = ["".join(c["chunks"][-n:]) or None for c, n in zip(found, sizes)]
        clashing = [i for i, name in enumerate(names)
                    if name and names.count(name) > 1 and sizes[i] < len(found[i]["chunks"])]
        if not clashing:
            break
        for i in clashing:
            sizes[i] += 1
    for cue, name in zip(found, names):
        cue["target"] = name if name and len(name) <= 20 else None

def _request_target(before):
    """The の-separated words before a request stem (本人の記録の確認 -> [本人, 記録]). ``before``
    starts at the previous stem, so only its listing particle is dropped and
    a と inside a word (かかと) is never a boundary."""
    # a listing particle counts only right after a request stem of any kind
    clause = re.split(r"(?:確認|連絡)(?:と|や|、|・|及び|および)", before)[-1]
    clause = re.sub(r"^(?:と|や|、|・|及び|および)", "", clause)
    clause = clause[_clause_start(clause):]      # 転倒がないので記録 -> 記録
    clause = re.sub(r"(?:の|を|へ|に|は|も|ご)+$", "", clause)
    return [c.removeprefix("ご") for c in clause.split("の") if c]


def _names_target(text, target, siblings):
    """``text`` mentions ``target`` outside any longer sibling that contains it
    (記録 is not named by 看護記録); の is ignored (血糖記録 names 血糖の記録)."""
    text = text.replace("の", "")
    for longer in sorted((s for s in siblings if target in s and s != target), key=len, reverse=True):
        text = text.replace(longer, "")
    return target in text


def _request_covers(item, hint):
    """An extracted request whose quote overlaps the hint sentence and names its action."""
    quote = item.get("evidence") if isinstance(item, dict) else None
    ctx = hint["ctx"]
    if not isinstance(quote, str) or not quote or not (quote in ctx or ctx in quote):
        return False
    action = item.get("action") if isinstance(item.get("action"), str) else ""
    if "siblings" in hint:
        # several requests of this kind in one sentence: the item must name this one
        target, siblings = hint.get("target"), [s for s in hint["siblings"] if s]
        if not target:
            return False        # unidentified target: left to the one bounded re-read
        if not _names_target(action, target, siblings) and (
                not _names_target(quote, target, siblings)
                or any(_names_target(quote, s, [target, *siblings]) for s in siblings)):
            return False
    target = hint.get("target")
    if target and _names_target(action, target, [s for s in hint.get("siblings") or [] if s]):
        return True             # 記録をチェックして主治医に伝達 names both targets
    stem = _REQUEST_STEMS[hint["kind"]]
    if stem in action or (hint["kind"] == "ask" and item.get("kind") == "question"):
        return True
    # a paraphrased action still covers a quote that names only this request
    return stem in quote and sum(s in quote for s in _REQUEST_STEMS.values()) == 1

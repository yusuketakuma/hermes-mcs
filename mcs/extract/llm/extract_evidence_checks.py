"""抽出項目の根拠引用の照合と、検証で落とした項目・引用の集計を共有する。"""
import re

import clinical_scope
import clinical_medication_text
import clinical_values
from extract_med_grounding import _med_name_spans, flat_text
from extract_request_grounding import _direct_request_covers, _listed_request_covers
from extract_validation_vocab import _MED_SUBJECTS
from mcs_util import locate_quote_span


class EvidenceChecks:
    """Evidence verifier + drop accounting shared by every item validator."""

    def __init__(self, body, drops, ctx=False, references=None):
        self.body = body
        self.drops = drops
        self.ctx = ctx
        self.references = references if isinstance(references, dict) else {}
        self.flat = flat_text(body) if body is not None else None
        self.ev_dropped = 0
        self.items_dropped = 0
        self.vital_reading_candidates = {}
        self.med_claimed_names = set()

    def grounded(self, text) -> bool:
        """True when text occurs in the body after NFKC + whitespace
        removal; with no body there is nothing to check against."""
        if self.flat is None:
            return True
        t = flat_text(text) if isinstance(text, str) else ""
        return bool(t) and t in self.flat

    def unlift(self, item: dict, keys: tuple):
        """Lift guard: with context in the prompt, drop detail keys
        whose value the target body does not contain."""
        if self.ctx and self.body is not None:
            for k in keys:
                if item.get(k) and not self.grounded(item[k]):
                    del item[k]

    def uncertain(self, item, key, *, nullable=False):
        value = item.get(key)
        if value is not None:
            self.miss(value)
        if nullable:
            item[key] = None
        else:
            item.pop(key, None)
        item["unverified"] = True

    def assertion(self, item, surfaces=(), *, request=False, sender=None, medication=False):
        """Locate one target assertion inside its exact evidence, never another item's clause."""
        quote = item.get("evidence")
        span = locate_quote_span(self.body, quote) if isinstance(quote, str) and self.body is not None else None
        if span is None:
            return None
        normalize = clinical_values.request_action_key if request else flat_text
        segments = [(m.start(), m.end(), m[0]) for m in re.finditer(r"[^。！？!?;；\n]+", quote) if m[0].strip()]
        if not request:
            segments = [(left + m.start(), left + m.end(), m[0])
                        for left, _, text in segments for m in re.finditer(r"[^、,]+", text) if m[0].strip()]
        elif sum(bool(re.search(r"確認|連絡|報告|中止|開始|教え|送付|調べ", text))
                 for text in re.split(r"[、,]", quote)) > 1:
            segments = [(left + m.start(), left + m.end(), m[0])
                        for left, _, text in segments for m in re.finditer(r"[^、,]+", text) if m[0].strip()]
        def supports(term, text):
            wanted, source = normalize(term), normalize(text)
            if not request:
                return bool(_med_name_spans(text, term)) if medication else wanted in source
            if _listed_request_covers(term, text) or _direct_request_covers(term, text):
                return True
            # A suffix inside a different object name is not the same request.
            for match in re.finditer(re.escape(wanted), source):
                prefix = source[:match.start()]
                if not prefix or re.search(r"へ$|に$|を$|から$|より$|[:：]$|なら$|たら$|場合は$|ときは$|れば$", prefix):
                    return True
                if sender and re.search(re.escape(normalize(sender)) + r"(?:は|が)$", prefix):
                    return True
            return False
        hits = [(left, right, text, term) for left, right, text in segments
                for term in surfaces if isinstance(term, str) and normalize(term) and supports(term, text)]
        selected = {(left, right): (text, term) for left, right, text, term in hits}
        if len(selected) != 1:
            if selected or len(segments) != 1 or request:
                return None
            left, right, text = segments[0]
            term = None
            item["unverified"] = True  # Keep an unresolved paraphrase; do not invent a semantic match.
        else:
            (left, right), (text, term) = next(iter(selected.items()))
        if medication and term is not None:
            in_segment = _med_name_spans(text, term)
            inner = in_segment[0] if len(in_segment) == 1 else None
            if inner is None or len(_med_name_spans(quote, term)) != 1:
                return None
        else:
            inner = locate_quote_span(text, term) if term is not None else None
        start = span[0] + left + (inner[0] if inner else 0)
        end = span[0] + left + (inner[1] if inner else len(text))
        return text, start, end, span[0] + right

    def drop_reason(self, reason):
        if self.drops is not None and len(self.drops.setdefault("reasons", [])) < 5:
            self.drops["reasons"].append(reason)

    def _clause_names_sibling_medication(self, clause, target, med_names=()) -> bool:
        """True when a clause names a drug other than the target.

        The model may list only one of several drugs sharing a sentence;
        a medication-shaped name in subject/object position still ends
        the attribute region so a sibling's wording never attaches.
        """
        target_flat = flat_text(target)
        folded = flat_text(clause)
        for name in med_names:
            claimed = flat_text(name) if name else ""
            if claimed and claimed != target_flat and claimed in folded:
                return True
        return any(flat_text(match[0]) != target_flat for match in clinical_medication_text.written_medication_mentions(clause))

    def _med_attribute_region(self, item, assertion, med_names) -> str:
        """Source text bounding one drug's own attribute wording.

        From the clause holding the drug name through the following
        clauses of the same quote, stopping before the first clause that
        names any medication — a sibling drug's timing never attaches.
        """
        quote_span = locate_quote_span(self.body, item.get("evidence"))
        if quote_span is None:
            return ""
        start = assertion[1]
        left = max(self.body.rfind(mark, 0, start)
                   for mark in "。！？!?;；\n") + 1
        left = max(left, quote_span[0])
        # An earlier 、-segment of the same sentence may belong to a
        # sibling drug (合成薬GHは朝食前、合成薬IJは就寝前…): when it
        # names another medication the region starts at this drug's own
        # segment so the sibling's wording never attaches from behind.
        seg = max(left, max(self.body.rfind(mark, left, start)
                            for mark in "、,，") + 1)
        if seg > left and self._clause_names_sibling_medication(
                self.body[left:seg], item["name"], med_names):
            left = seg
        right, pos, limit = min(assertion[3], quote_span[1]), assertion[3], quote_span[1]
        while pos < limit:
            stop = re.search(r"[。！？!?;；\n]", self.body[pos:limit])
            clause_end = pos + stop.start() if stop else limit
            clause = self.body[pos:clause_end]
            if (any(name and flat_text(name) in flat_text(clause) for name in med_names)
                    or self._clause_names_sibling_medication(clause, item["name"], med_names)):
                break
            right = clause_end + (1 if stop else 0)
            pos = right
        return self.body[left:right]

    def medication_continuation(self, item, assertion):
        """Prove one positive current medication continuation inside a complete quoted sentence."""
        quote = item.get("evidence")
        span = locate_quote_span(self.body, quote)
        start, end = assertion[1:3]
        left = max(self.body.rfind(mark, 0, start) for mark in "。！？!?;；\n") + 1
        stop = re.search(r"[。！？!?;；\n]", self.body[end:])
        right = end + stop.start() if stop else len(self.body)
        if (self.body[right:right + 1] in ("？", "?", "！", "!")
                or self.body[left:span[0]].strip() or self.body[span[1]:right].strip()):
            return None
        prefix = flat_text(self.body[left:start])
        owner = re.fullmatch(r"(.+?)(?:は|が)", prefix)
        subject = clinical_scope.person_scope(owner[1], None) if owner else "unknown"
        if subject == "unknown":
            return None
        tail = flat_text(self.body[end:right]).casefold()
        match = re.fullmatch(r"を(?:1回|一回)?(?P<dose>[0-9]+(?:\.[0-9]+)?(?:mg|μg|mcg|g|ml|錠|包|カプセル))"
                             r"(?P<prn>頓(?:服|用)で)?[、,]"
                             r"(?P<freq>1日[1-6]回(?:まで)?|就寝前)(?:に)?"
                             r"(?:内服|服用)(?:しています|している)", tail)
        if match is None or clinical_scope.source_axes(self.body, start, end, default="unknown") != (subject, "current"):
            return None
        return {"dose": match["dose"], "freq": match["freq"], "route": "oral",
                "prn": bool(match["prn"]), "subject": subject, "status": "current", "negated": False}

    def identity_attributes(self, item, assertion, *, symptom=False):
        text, start, end, assertion_end = assertion
        subject, period = clinical_scope.source_axes(self.body, start, end)
        if (item.get("subject") is not None and subject in _MED_SUBJECTS
                and item["subject"] != subject):
            self.uncertain(item, "subject")
        elif subject == "unknown":
            self.uncertain(item, "subject")
        status = item.get("status")
        incompatible = ((period == "past" and status not in (None, "past", "resolved"))
                        or period == "unknown" and status is not None
                        or period in ("planned", "conditional") and status is not None
                        and (symptom or status != "planned"))
        if incompatible:
            self.uncertain(item, "status")
        tail = self.body[end:assertion_end]
        # The same source-bound polarity helper is also used by context views.
        polarity = clinical_scope.source_polarity(self.body, start, assertion_end,
                                                  target_end=end, medication=not symptom)
        if polarity is not None and item.get("negated") is not None and item["negated"] != polarity:
            self.uncertain(item, "negated")
        elif re.search(r"かもしれ|不明|疑い|ではない|ない(?:こと|わけ|訳)はない", tail):
            self.uncertain(item, "negated")
        if symptom:
            resolved = clinical_scope.source_resolution(self.body, start, assertion_end, target_end=end)
            continuing = clinical_scope.target_continuing(self.body, end, assertion_end)
            if status in ("new", "ongoing") and resolved is True:
                self.uncertain(item, "status")
            elif (status == "past" and period == "current" and polarity is False and resolved is None
                  and clinical_scope.source_current(self.body, start, end, assertion_end)):
                # An explicitly current, present, unresolved assertion of the same owner contradicts "past".
                self.uncertain(item, "status")
            elif status == "resolved" and (continuing or resolved is not True):
                self.uncertain(item, "status")

    def miss(self, q):
        """Count an unlocated quote so the repair pass re-asks for it."""
        self.ev_dropped += 1
        if self.drops is not None:
            lst = self.drops.setdefault("ev", [])
            if len(lst) < 5:
                lst.append(str(q)[:60])

    def drop_item(self, field: str, reason: str | None = None):
        self.items_dropped += 1
        if self.drops is not None:
            lst = self.drops.setdefault("items", [])
            if field not in lst and len(lst) < 5:
                lst.append(field)
            if reason:
                reasons = self.drops.setdefault("reasons", [])
                if len(reasons) < 5:
                    reasons.append(reason)

    def ev(self, item: dict, source: dict):
        if source.get("unverified") is True:
            item["unverified"] = True
        q = source.get("evidence")
        if q is None:
            # no evidence key at all — the claim is real input but
            # cannot be quote-verified: keep it, mark it (F08)
            item["unverified"] = True
            return
        span = locate_quote_span(self.body, q) if isinstance(q, str) \
            and q.strip() and self.body is not None else None
        if span is None:
            self.miss(q)
            item["unverified"] = True
        else:
            item["evidence"] = self.body[span[0]:span[1]]

    @staticmethod
    def enum(source: dict, key: str, allowed: set):
        """Normalized enum value, or None when absent. An invalid value
        returns False so the caller can drop the item."""
        v = source.get(key)
        if v is None:
            return None
        v = str(v).strip().lower()
        return v if v in allowed else False

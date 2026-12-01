"""Build bounded, unconfirmed dictionary hints from exact source text."""

import hashlib
import math
import re
import sqlite3
import time
import unicodedata

import clinical_medication_text
import drug_map
import extract_med_grounding
import mcs_util

MAX_BODY = 3000
MAX_ALIASES = 200000
MAX_OCCURRENCES = 128
MAX_MATCHES = 20
MAX_CANDIDATES = 3
VERSION = "drug-mentions/2"


_MED_CONTEXT = re.compile(r"薬|処方|服用|内服|投与|錠|剤|開始|中止|増量|減量|頓服")


def _safe_label(value):
    return (isinstance(value, str) and 0 < len(value) <= 200 and bool(value.strip())
            and not any(unicodedata.category(c).startswith("C")
                        or unicodedata.category(c) in ("Zl", "Zp") for c in value))


def _expanded_end(body, start, end, alias):
    base = clinical_medication_text.medication_surface(alias)["base"]
    for stop in range(end + 1, min(len(body), end + 32, start + 80) + 1):
        surface = clinical_medication_text.medication_surface(body[start:stop])
        if surface["base"] == base and (surface["form"] or surface["strength"]):
            end = stop
    return end


def _short_context(body, start, end):
    delimiters = "。！？!?;；、,\n"
    left = max(body.rfind(char, 0, start) for char in delimiters) + 1
    stop = re.search(r"[。！？!?;；、,\n]", body[end:])
    right = end + stop.start() if stop else len(body)
    return bool(_MED_CONTEXT.search(body[max(left, start - 16):min(right, end + 24)]))


def _active(db, cfg):
    try:
        return drug_map.active_dictionary(db, cfg)
    except (sqlite3.Error, OSError):
        return None, "invalid"


def build(db, cfg, body, *, deadline):
    """Return private candidate hints bound to an active dictionary and one text chunk."""
    empty = {"version": VERSION, "status": "invalid_input", "source_sha256": None, "dictionary": None,
             "matches": [], "overlapping_spans_omitted": 0}
    if (not isinstance(body, str) or len(body) > MAX_BODY
            or isinstance(deadline, bool) or not isinstance(deadline, (int, float))
            or not math.isfinite(deadline)):
        return empty
    try:
        empty["source_sha256"] = hashlib.sha256(body.encode("utf-8")).hexdigest()
    except UnicodeError:
        return empty
    if time.monotonic() >= deadline:
        return {**empty, "status": "incomplete"}
    dictionary, state = _active(db, cfg)
    if dictionary is None:
        return {**empty, "status": state}
    if time.monotonic() >= deadline:
        return {**empty, "status": "incomplete"}
    computed = _matches(dictionary, body, deadline)
    if computed is None:
        return {**empty, "status": "incomplete"}
    current, state = _active(db, cfg)
    if time.monotonic() >= deadline:
        return {**empty, "status": "incomplete"}
    if (current is None or current.dict_id != dictionary.dict_id
            or current.sha256 != dictionary.sha256):
        return {**empty, "status": state if current is None else "inactive"}
    return {"version": VERSION, "source_sha256": empty["source_sha256"],
            "dictionary": {"id": dictionary.dict_id, "sha256": dictionary.sha256,
                           "resolver_version": drug_map.RESOLVER_VERSION}, **computed}


# (dict_id, sha256) -> folded alias table; a sha pin fixes the dictionary content.
# A None table means the pinned aliases exceed MAX_ALIASES; a deadline stop is never cached.
_TABLE: list = [None, None, False, 0]


def _alias_table(dictionary, deadline):
    key = (dictionary.dict_id, dictionary.sha256)
    if _TABLE[0] == key:
        return None if _TABLE[1] is None or _TABLE[3] > MAX_ALIASES else (_TABLE[1], _TABLE[2])
    entries = [entry for entry in dictionary.entries.values() if entry.kind != "class"]
    scanned = sum(len(entry.aliases) for entry in entries)
    if scanned > MAX_ALIASES:
        _TABLE[:] = [key, None, False, scanned]
        return None
    aliases, partial = {}, False
    for entry in entries:
        for alias in entry.aliases:
            if time.monotonic() >= deadline:
                return None
            if (not 2 <= len(alias) <= 80 or not _safe_label(alias) or any(c in "<>" for c in alias)
                    or not (any("\u30a0" <= c <= "\u30ff" or "\uff66" <= c <= "\uff9f"
                                or len(alias) >= 4 and "\u4e00" <= c <= "\u9fff" for c in alias)
                            or sum(c.isascii() and c.isalpha() for c in alias) >= 3)):
                continue
            if not _safe_label(entry.id) or not _safe_label(entry.display):
                partial = True
                continue
            aliases.setdefault(extract_med_grounding.flat_text(alias), {})[entry.id] = entry
    _TABLE[:] = [key, aliases, partial, scanned]
    return aliases, partial


def _matches(dictionary, body, deadline):
    """Derive a bounded complete or explicitly partial candidate set in memory."""
    table = _alias_table(dictionary, deadline)
    if table is None:
        return None
    aliases, partial = table
    # Compare under the same width folding as validation and DrugMap.resolve,
    # then report original-text spans so body[span] stays the surface.
    folded, starts, ends = mcs_util.fold_map(body)
    matches = {}
    for needle, entries in aliases.items():
        if time.monotonic() >= deadline:
            return None
        left = folded.find(needle) if needle else -1
        while left >= 0:
            if time.monotonic() >= deadline:
                return None
            start, alias_end = starts[left], ends[left + len(needle) - 1]
            alias = body[start:alias_end]
            end = _expanded_end(body, start, alias_end, alias)
            surface = body[start:end]
            if (2 <= len(alias) <= 80 and not any(c.isspace() for c in alias)
                    and (len(needle) > 2 or _short_context(body, start, end))
                    and (start, end) in extract_med_grounding._med_name_spans(body, surface)):
                key = (start, end)
                if key not in matches and len(matches) >= MAX_OCCURRENCES:
                    partial = True
                else:
                    found = matches.setdefault(key, {})
                    for code, entry in entries.items():
                        old = found.get(code)
                        if old is None or len(alias) > len(old[1]):
                            found[code] = (entry, alias)
            left = folded.find(needle, left + 1)
    spans = sorted(matches)
    # Only containment can be merged without making two mentions one.
    kept = [span for span in spans if not any(
        other != span and other[0] <= span[0] and span[1] <= other[1] for other in spans)]
    crossing = {span for span in kept if any(
        other != span and span[0] < other[1] and other[0] < span[1] for other in kept)}
    if crossing:
        partial = True
    kept = [span for span in kept if span not in crossing]
    if len(kept) > MAX_MATCHES:
        partial = True
        kept = kept[:MAX_MATCHES]
    rows = []
    for start, end in kept:
        entries = {}
        for span in spans:
            if start <= span[0] and span[1] <= end:
                for code, value in matches[span].items():
                    old = entries.get(code)
                    if old is None or len(value[1]) > len(old[1]):
                        entries[code] = value
        rows.append({"surface": body[start:end], "span": [start, end],
                     "candidate_count": len(entries),
                     "candidates_truncated": len(entries) > MAX_CANDIDATES,
                     "candidates": [{"id": e.id, "display": e.display, "kind": e.kind,
                                     "matched_surface": alias}
                                    for e, alias in (entries[key] for key in sorted(entries)[:MAX_CANDIDATES])]})
    if time.monotonic() >= deadline:
        return None
    return {"status": "partial" if partial else "active",
            "matches": rows, "overlapping_spans_omitted": len(crossing)}


def validate(snapshot, body):
    """Validate a stored hint snapshot against its exact source chunk, without I/O."""
    if (not isinstance(body, str) or len(body) > MAX_BODY or not isinstance(snapshot, dict)
            or set(snapshot) != {"version", "status", "source_sha256", "dictionary", "matches", "overlapping_spans_omitted"}
            or snapshot["version"] != VERSION or not isinstance(snapshot["matches"], list)
            or type(snapshot["overlapping_spans_omitted"]) is not int
            or not 0 <= snapshot["overlapping_spans_omitted"] <= MAX_OCCURRENCES):
        return False
    try:
        if snapshot["source_sha256"] != hashlib.sha256(body.encode("utf-8")).hexdigest():
            return False
    except UnicodeError:
        return False
    if snapshot["status"] not in ("active", "partial"):
        return (snapshot["status"] in ("unconfigured", "inactive", "invalid", "incomplete")
                and snapshot["dictionary"] is None and not snapshot["matches"]
                and snapshot["overlapping_spans_omitted"] == 0)
    dictionary = snapshot["dictionary"]
    if (not isinstance(dictionary, dict) or set(dictionary) != {"id", "sha256", "resolver_version"}
            or not drug_map.valid_text(dictionary["id"])
            or not isinstance(dictionary["sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", dictionary["sha256"])
            or dictionary["resolver_version"] != drug_map.RESOLVER_VERSION
            or len(snapshot["matches"]) > MAX_MATCHES):
        return False
    previous_end = 0
    for row in snapshot["matches"]:
        if (not isinstance(row, dict) or set(row) != {"surface", "span", "candidate_count",
                                                      "candidates_truncated", "candidates"}):
            return False
        span, count, candidates = row["span"], row["candidate_count"], row["candidates"]
        if (not isinstance(span, list) or len(span) != 2 or any(type(n) is not int for n in span)
                or not previous_end <= span[0] < span[1] <= len(body)
                or not isinstance(row["surface"], str) or body[span[0]:span[1]] != row["surface"]
                or not 2 <= len(row["surface"]) <= 80 or type(count) is not int
                or not 1 <= count <= drug_map.MAX_ENTRIES or not isinstance(candidates, list)
                or len(candidates) != min(count, MAX_CANDIDATES)
                or type(row["candidates_truncated"]) is not bool
                or row["candidates_truncated"] != (count > MAX_CANDIDATES)):
            return False
        ids = []
        for candidate in candidates:
            if (not isinstance(candidate, dict) or set(candidate) != {"id", "display", "kind", "matched_surface"}
                    or not _safe_label(candidate["id"]) or not _safe_label(candidate["display"])
                    or not _safe_label(candidate["matched_surface"])
                    or not 2 <= len(candidate["matched_surface"]) <= 80
                    or candidate["matched_surface"] not in row["surface"]
                    or candidate["kind"] not in ("ingredient", "general_name", "product")):
                return False
            ids.append(candidate["id"])
        if ids != sorted(set(ids)):
            return False
        previous_end = span[1]
    return True


def matches_snapshot(dictionary, snapshot, body, *, deadline):
    """Re-derive and compare a snapshot using the supplied approved in-memory dictionary."""
    try:
        if (not isinstance(dictionary, drug_map.DrugMap) or not dictionary.approved
                or isinstance(deadline, bool) or not isinstance(deadline, (int, float))
                or not math.isfinite(deadline) or time.monotonic() >= deadline
                or not validate(snapshot, body) or snapshot["status"] not in ("active", "partial")
                or snapshot["dictionary"] != {"id": dictionary.dict_id, "sha256": dictionary.sha256,
                                               "resolver_version": drug_map.RESOLVER_VERSION}):
            return False
        expected = _matches(dictionary, body, deadline)
        return (expected is not None and time.monotonic() < deadline
                and expected == {key: snapshot[key] for key in (
                    "status", "matches", "overlapping_spans_omitted")})
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return False

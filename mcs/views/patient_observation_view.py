"""患者コンテキストの検査・観測の記録と記載差異の抽出。"""
import hashlib
import json
import re

from mcs_util import html_to_text, valid_hash
from patient_timeline_view import _EVENT_KEYS

# value-bearing detail keys whose differing values are worth showing side by side; the
# drug-specific ones are compared only under one written drug name
_COMPARED = ("actual_dose", "actual_frequency", "residual_quantity", "medication_manager", "supporter",
             "storage_place", "value", "self_management", "swallowing", "food_texture")
_PER_DRUG = ("actual_dose", "actual_frequency", "residual_quantity")
_ORG_WORD = re.compile(r"事業所|ステーション|クリニック|薬局|病院|医院|診療所|センター|施設|居宅|訪問看護|訪問介護|デイ")


def _assertion_key(item):
    """One written assertion, including its source revision and grounded attributes."""
    values = {key: item.get(key) for key in (
        "source", "message_id", "content_hash", "category", "subject", "reported_subject", "text", "quote", "evidence_span")}
    if item.get("source") != "chat" and item.get("source_key") is not None:
        values["source_key"] = item["source_key"]
    values["details"] = sorted(json.dumps(d, sort_keys=True, ensure_ascii=False)
                               for d in item.get("details") or [])
    return json.dumps(values, sort_keys=True, ensure_ascii=False)


def observations(db, ev, *, source_limit=50, cfg=None) -> dict:
    """Project a bounded set of current source-bound observation records."""
    from observation_series import observation_series, source_identity

    project_id = ev.get("project_id")
    if type(project_id) is not int or project_id <= 0 or type(source_limit) is not int or not 1 <= source_limit <= 200:
        raise ValueError("observation_scope_invalid")
    keys, seen = [], set()
    for item in ev.get("items") or []:
        if item.get("category") != "observations":
            continue
        key = source_identity(item)
        if key is not None and key not in seen:
            keys.append(key)
            seen.add(key)
    selected = keys[:source_limit]
    ids = sorted({mid for mid, _ in selected if type(mid) is int})
    originals = {}
    if ids:
        rows = db.execute("SELECT message_id,content_hash,body_text,body_html FROM messages "
                          "WHERE project_id=? AND body_state='full' AND message_id IN "
                          "(SELECT value FROM json_each(?)) AND length(body_text)<=20000 "
                          "AND length(body_html)<=80000 AND instr(body_text,char(0))=0 "
                          "AND instr(body_html,char(0))=0", (project_id, json.dumps(ids)))
        wanted = set(selected)
        for mid, digest, body, html in rows:
            key = (mid, digest)
            if (key in wanted and isinstance(body, str) and isinstance(html, str)
                    and hashlib.sha256(html.encode()).hexdigest() == digest and html_to_text(html) == body):
                originals[key] = body
    external = {key for key, _ in selected if isinstance(key, str)}
    external_sources = {}
    if external:
        import attachment_extraction
        import original_source_keys
        for key in external:
            source = attachment_extraction.source(db, project_id, key, cfg=cfg)
            if source is None:
                continue
            raw = original_source_keys.source(db, project_id, key)
            identity = (key, source.get("content_hash"))
            body = source.get("body_text")
            if (raw is not None and identity in selected and source.get("ready") is True
                    and type(source.get("project_id")) is int and source["project_id"] == project_id
                    and source.get("source") == "attachment_ocr" and type(source.get("message_id")) is int
                    and source["message_id"] == 0 and source.get("posted_at_ts") is None
                    and isinstance(body, str) and "\x00" not in body
                    and body == raw["body_text"] and identity[1] == raw["content_hash"]
                    and source.get("_source_binding") == raw["_source_binding"]
                    and valid_hash(source.get("_source_binding"))
                    and all(type(source.get(field)) is int and source[field] > 0 for field in
                            ("parent_message_id", "attachment_id", "page", "source_artifact_id", "extraction_artifact_id"))
                    and all(source[field] == raw[field] for field in
                            ("parent_message_id", "attachment_id", "page", "source_artifact_id"))):
                if len(body) <= 20000:
                    originals[identity] = body
                external_sources[key] = source
    checked, rejected = [], 0
    for item in ev.get("items") or []:
        if item.get("category") == "observations" and item.get("source") == "attachment_ocr":
            source = external_sources.get(item.get("source_key"))
            if (source is None or item.get("project_id", project_id) != project_id
                    or source_identity(item) != (source["source_key"], source["content_hash"])
                    or item.get("source_binding") != source["_source_binding"]
                    or item.get("extraction_artifact_id") not in (None, source["extraction_artifact_id"])):
                rejected += 1
                continue
            item = {**item, **{key: source[key] for key in ("parent_message_id", "attachment_id", "page",
                                                          "source_artifact_id", "extraction_artifact_id")}}
        checked.append(item)
    result = observation_series({**ev, "items": checked}, source_bodies=originals)
    result["scope_rejected"] = (result.get("scope_rejected") or 0) + rejected
    result["source_checks"] = {"eligible": len(keys), "selected": len(selected), "verified": len(originals),
                               "unavailable": len(selected) - len(originals), "limited": len(keys) > source_limit,
                               **({"rejected": rejected} if external else {})}
    return result


def discrepancies(ev, posters=None) -> dict:
    """記録の食い違い: differing written values of one attribute, shown with their sources.
    An observation is compared only with the same named item, unit and condition; only written
    event dates decide timing (unknown dates are never assumed equal) and nothing is decided.
    With posters, a written provider whose organization has not posted here is listed as a
    candidate too (no post is not no involvement)."""
    # Only source-verified adjacent explicit headings share an owner block.
    # Other assertions, even inside one post/category/person, stay separate.
    written = {}
    for item in ev["items"]:
        group = (item.get("source"), item.get("message_id"), item.get("content_hash"),
                 item["category"], item["subject"],
                 ("heading", item["_heading_group"]) if "_heading_group" in item
                 else ("assertion", _assertion_key(item)))
        report = written.setdefault(group, {"attrs": {}, "items": []})
        report["items"].append(item)
        for d in item["details"]:
            report["attrs"].setdefault(d.get("key"), set()).add(d.get("value"))

    def one(attrs, key):  # a single written value, or None when absent or ambiguous
        values = attrs.get(key) or set()
        return next(iter(values)) if len(values) == 1 else None

    groups = {}
    for group, report in written.items():
        category, subject = group[3:5]
        attrs = report["attrs"]
        for key in _COMPARED:
            value = one(attrs, key)
            if value is None:
                continue
            identity = ((one(attrs, "observation_name"), one(attrs, "unit"), one(attrs, "condition"))
                        if key == "value" else (one(attrs, "drug_name"),) if key in _PER_DRUG else ())
            if identity[:1] == (None,):
                continue  # which observation or drug the value belongs to is not written unambiguously
            source = next(i for i in report["items"]
                          if any(d.get("key") == key and d.get("value") == value for d in i["details"]))
            date_keys = [k for k in _EVENT_KEYS if attrs.get(k)]
            date_kind = date_keys[0] if len(date_keys) == 1 and one(attrs, date_keys[0]) else None
            groups.setdefault((category, subject, key, identity), []).append(
                {**source, "value": value,
                 "event_date_kind": date_kind,
                 "event_date_text": one(attrs, date_kind) if date_kind else None})
    out = []
    for (category, subject, key, identity), rows in groups.items():
        if len({r["value"] for r in rows}) < 2:
            continue
        # compare the written dates as calendar days; the original wording stays on each record
        from clinical_values import written_day
        dates = [written_day(r["event_date_text"]) for r in rows]
        same_day = {}
        for day, r in zip(dates, rows):
            same_day.setdefault(day, set()).add(r["value"])
        kind = ("time_unknown" if None in dates or len({d[0] for d in dates}) > 1
                or len({r["event_date_kind"] for r in rows}) > 1
                else "differing_records" if any(len(v) > 1 for v in same_day.values()) else "change_over_time")
        out.append({"category": category, "subject": subject, "key": key, "identity": list(identity),
                    "kind": kind, "records": rows})
    orgs = {s.strip() for w in posters or [] for s in (w.get("organization") or "").split(",") if s.strip()}
    if orgs:
        # Match complete known names before separators, including names with an internal slash.
        names = "|".join(re.escape(o) for o in sorted(orgs, key=len, reverse=True))
        provider_parts = re.compile(rf"(?:{names}|[^、,，／/\n])+")
    for item in ev["items"] if orgs else []:
        text = item.get("text") or ""
        # each written provider separately: one posting organization does not cover the others
        written = [s for s in provider_parts.findall(text) if _ORG_WORD.search(s)]
        if item["category"] == "care_team" and any(not any(o in s for o in orgs) for s in written):
            out.append({"category": "care_team", "subject": item["subject"], "key": "organization", "identity": [],
                        "kind": "provider_not_posting", "records": [{**item, "value": text}]})
    return {"view": "discrepancies", "items": out}

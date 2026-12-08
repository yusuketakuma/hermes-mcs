"""患者コンテキストの背景・変化・返信・訪問前確認などを原文根拠付きで読み出す。

All views are thin projections of one evidence list (``evidence``): the
current, source-bound ``patient_context`` items of ``read_model`` plus the
published context facts of ``patient_context_refresh``. Nothing here decides a
current clinical state, a formal completion or which of two records is
right; authorization stays with the caller and ``role_order`` only
reorders sections.
"""
from datetime import timedelta
import hashlib
import json
import math
import re
import sqlite3

from clinical_scope import axis_version_for_extraction, source_axes, source_polarity
from patient_context import LABELS, extract_context
from mcs_util import locate_quote_span, valid_hash
from read_model import _records_coverage
from snapshot_access import snapshot_meta
from patient_allergy_view import allergy_posted_records as allergy_posted_records
from patient_timeline_view import (care_events as care_events,
                                   document_timelines as document_timelines,
                                   timeline as timeline)
from patient_observation_view import (_assertion_key, discrepancies as discrepancies,
                                      observations as observations)
from local_chat_vocabulary import ACQUISITION_STATES, FOLLOWUP_KINDS

# One source for every role surface (CLI --role, chat 表示順 buttons): labels and order only,
# never authorization. "" is the default order.
ROLE_LABELS = {"": "標準", "nurse": "看護", "physician": "医師", "pharmacy": "薬局", "care": "ケアマネ・介護",
               "helper": "訪問介護", "facility": "施設・通所", "rehab": "リハビリ", "nutrition": "栄養",
               "dental": "歯科", "msw": "相談員・連携"}
ROLE_ORDER = {
    "nurse": ("adl", "devices", "excretion", "skin_wound", "nutrition", "cognition", "observations",
              "services_provided", "orders_documents", "care_services", "living"),
    "physician": ("diagnoses", "history", "course", "observations", "adverse_events", "orders_documents",
                  "skin_wound", "preferences"),
    "pharmacy": ("medication_management", "adverse_events", "allergies", "observations", "excretion",
                 "oral_health", "followup"),
    "care": ("care_level", "care_services", "plan_goals", "living", "adl", "orders_documents", "contacts",
             "care_team"),
    "helper": ("services_provided", "excretion", "nutrition", "skin_wound", "adl", "cognition",
               "medication_management", "incidents"),
    "facility": ("observations", "nutrition", "excretion", "living", "cognition", "skin_wound", "incidents",
                 "medication_management", "preferences"),
    "rehab": ("adl", "devices", "observations", "plan_goals", "preferences"),
    "nutrition": ("nutrition", "observations", "oral_health", "skin_wound", "excretion", "medication_management"),
    "dental": ("oral_health", "nutrition", "devices", "medication_management"),
    "msw": ("course", "care_level", "care_services", "living", "contacts", "preferences", "orders_documents"),
}
_TRANSITION = re.compile(r"入院|退院|転院|入所|退所")
_WINDOW = timedelta(days=14).total_seconds()
# a recorded profession word -> the role whose display order fits it (first match wins; a hint only)
_ROLE_OF_PROFESSION = (("看護", "nurse"), ("歯科", "dental"), ("医師", "physician"), ("薬剤", "pharmacy"),
                       ("ケアマネ", "care"), ("介護支援", "care"), ("相談", "msw"), ("ソーシャル", "msw"),
                       ("ヘルパー", "helper"), ("訪問介護", "helper"), ("介護福祉", "helper"),
                       ("理学", "rehab"), ("作業療法", "rehab"), ("言語", "rehab"), ("リハ", "rehab"),
                       ("栄養", "nutrition"), ("施設", "facility"), ("通所", "facility"), ("デイ", "facility"))
# medication/symptom mentions are view-only groups (not extraction categories): their headings,
# ordered right after 服薬管理; every heading and the fixed section order read SECTION_LABELS
MENTION_LABELS = {"medications": ("薬剤の記載",), "symptoms": ("症状の記載",)}
SECTION_LABELS = {}
for _c, _labels in LABELS.items():
    SECTION_LABELS[_c] = _labels
    if _c == "medication_management":
        SECTION_LABELS.update(MENTION_LABELS)


def _heading_groups(body):
    """Bind adjacent explicit attribute headings to their own written owner only."""
    groups, owner, previous = {}, None, None
    for item in extract_context(body):
        span = locate_quote_span(body, item["evidence"])
        if span is None:
            owner, previous = None, None
            continue
        keys = {d["key"] for d in item.get("details") or []}
        if (previous is None or previous["category"] != item["category"]
                or body[previous["end"]:span[0]].strip()
                or re.search(r"\r?\n[ \t　]*\r?\n", body[previous["end"]:span[0]])):
            owner = None
        if keys & {"drug_name", "observation_name"}:
            owner = span[0]
        if owner is not None:
            groups[(item["category"], item["text"], item["evidence"], item["subject"],
                    json.dumps(item.get("details") or [], sort_keys=True, ensure_ascii=False))] = owner
        previous = {"category": item["category"], "end": span[1]}
    return groups


def _mentions(db, project_id, senders):
    """Decorate raw source mentions with the already-read sender display fields."""
    from mcs_queries import source_patient_mentions
    from patient_context_projection import clinical_state_fact

    entries = []
    for item in source_patient_mentions(db, project_id):
        raw = {**item["mention"], "name" if item["category"] == "medications" else "text": item["text"],
               "subject": item["subject"], "evidence": item["evidence"], "evidence_span": item["evidence_span"]}
        fact = clinical_state_fact({**item, "project_id": project_id, "body_state": "full",
                                    "body_text": item["reference_context"]["text"]}, raw, item["category"], "source_mentions")
        entry = {"category": item["category"], "text": item["text"], "quote": item["quote"],
             "subject": item["subject"], "details": [], "mention": item["mention"],
             "message_id": item["message_id"], "content_hash": item["content_hash"],
             "posted_at_ts": item["posted_at_ts"], "evidence": item["evidence"],
             "evidence_span": item["evidence_span"], "reference_context": item["reference_context"],
             "sender": senders.get(item["message_id"], (None, None))[0],
             "profession": senders.get(item["message_id"], (None, None))[1],
             "temporality": None, "discovery": None, "source": "chat"}
        if fact is not None:
            entry["temporal"] = fact["temporal"]
            entry["assertion"] = fact["reported"]
        # Raw mentions remain as-written mentions. Only the complete context
        # or rollup projection can establish a cross-source current state.
        entries.append(entry)
    return entries


def _historical_karte_items(db, project_id, context):
    """Recheck retained originals for timeline-only history, without current-state promotion."""
    from karte_summary_queries import karte_source_record

    records, sources = [], {}
    for fact in (context or {}).get("historical_facts") or []:
        if (not isinstance(fact, dict) or type(fact.get("project_id")) is not int
                or fact["project_id"] != project_id or fact.get("source") != "karte_summary"
                or fact.get("historical") is not True or type(fact.get("message_id")) is not int
                or fact["message_id"] != 0 or not valid_hash(fact.get("content_hash"))
                or not isinstance(fact.get("category"), str) or fact["category"] not in LABELS):
            continue
        key = fact.get("source_key")
        if not isinstance(key, str) or len(key) > 25 or not re.fullmatch(r"karte:[1-9][0-9]*", key):
            continue
        artifact_id = int(key[6:])
        if artifact_id > 2 ** 63 - 1:
            continue
        if key not in sources:
            row = db.execute(
                "SELECT a.artifact_id,a.content,a.meta FROM artifacts a "
                "JOIN patients p ON p.project_id=a.project_id WHERE a.artifact_id=? "
                "AND a.kind='karte_summary' AND a.project_id=? AND p.is_archived=0 "
                "AND (p.fetch_reason IS NULL OR p.fetch_reason NOT IN "
                "('forbidden','permission_denied','access_revoked')) "
                "AND CASE WHEN json_valid(a.meta) THEN json_extract(a.meta,'$.karte_id')=p.karte_id END "
                "AND EXISTS(SELECT 1 FROM artifacts n WHERE n.kind='karte_summary' "
                "AND n.project_id=p.project_id AND n.artifact_id>a.artifact_id "
                "AND CASE WHEN json_valid(n.meta) THEN json_extract(n.meta,'$.karte_id')=p.karte_id END)",
                (artifact_id, project_id)).fetchone()
            try:
                sources[key] = karte_source_record(row, project_id, historical=True) if row else None
            except (TypeError, ValueError, AttributeError):
                sources[key] = None
        source = sources[key]
        if (not source or source["body_state"] != "full" or source["content_hash"] != fact["content_hash"]
                or fact.get("posted_at") != source["posted_at"]
                or fact.get("posted_at_ts") is not None and type(fact["posted_at_ts"]) not in (int, float)
                or fact.get("posted_at_ts") != source["posted_at_ts"]):
            continue
        body = source["body_text"]
        spans = [fact.get("evidence_span"), fact.get("quote_span")]
        if any(not isinstance(span, list) or len(span) != 2 or any(type(n) is not int for n in span)
               or not 0 <= span[0] < span[1] <= len(body) for span in spans):
            continue
        evidence, quote = spans
        if (fact.get("evidence") != body[evidence[0]:evidence[1]]
                or fact.get("quote") != body[quote[0]:quote[1]]
                or not quote[0] <= evidence[0] < evidence[1] <= quote[1]
                or not isinstance(fact.get("text"), str) or not fact["text"]
                or fact["text"] not in fact["evidence"]):
            continue
        records.append({**fact, "sender": source["sender_name"], "view_bucket": "history"})
    return records


def evidence(db, project_id, *, cfg=None) -> dict:
    """Read source evidence, published context and coverage in one borrowed snapshot."""
    db.execute("SAVEPOINT patient_context_evidence_read")
    changes = db.total_changes
    try:
        result = _evidence(db, project_id, cfg=cfg)
        if db.total_changes != changes:
            raise RuntimeError("patient_context_read_changed")
    except BaseException:
        try:
            db.execute("ROLLBACK TO patient_context_evidence_read")
            db.execute("RELEASE patient_context_evidence_read")
        except sqlite3.Error:
            pass
        raise
    else:
        db.execute("RELEASE patient_context_evidence_read")
        return result


def _evidence(db, project_id, *, cfg=None) -> dict:
    """The shared evidence list every view projects from.

    Chat items are read_model's current, source-checked context (edited,
    deleted, foreign or unmatched quotes never appear). Published context facts are
    added only when the core helper returns a published, still-valid row."""
    import patient_context_refresh
    records, coverage, _ = _records_coverage(db, "detail", project_id, None)
    senders = {r[0]: (r[1], r[2]) for r in db.execute(
        "SELECT message_id, sender_name, profession FROM messages WHERE project_id=?", (project_id,))}
    items = []
    heading_groups = {}
    for record in records:
        for item in record["patient_context"]:
            source = item["source"]
            entry = {"category": item["category"], "text": item["text"], "quote": item["evidence"],
                     "subject": item["subject"], "details": item.get("details") or [],
                     "message_id": source["message_id"], "content_hash": source["content_hash"],
                     "posted_at_ts": source["posted_at_ts"],
                     "sender": senders.get(source["message_id"], (None, None))[0],
                     "profession": senders.get(source["message_id"], (None, None))[1],
                     "temporality": None, "discovery": None, "source": "chat"}
            if item.get("origin") == "explicit_heading":
                source_key = (source["message_id"], source["content_hash"])
                if source_key not in heading_groups:
                    raw = db.execute("SELECT body_text FROM messages WHERE project_id=? AND message_id=? "
                                     "AND content_hash=? AND body_state IS NOT 'deleted'",
                                     (project_id, *source_key)).fetchone()
                    heading_groups[source_key] = _heading_groups(raw[0]) if raw and isinstance(raw[0], str) else {}
                group_key = (item["category"], item["text"], item["evidence"], item["subject"],
                             json.dumps(item.get("details") or [], sort_keys=True, ensure_ascii=False))
                group = heading_groups[source_key].get(group_key)
                if group is not None:
                    entry["_heading_group"] = group
            items.append(entry)
    items.extend(_mentions(db, project_id, senders))
    context_refresh, inference = patient_context_refresh.context_view_read(db, project_id, cfg=cfg)
    facts = (context_refresh or {}).get("facts") or []
    scoped_facts, ocr_sources = [], {}
    for fact in facts:
        if fact.get("project_id") is not None and (type(fact["project_id"]) is not int or fact["project_id"] != project_id):
            continue
        if fact.get("source") == "attachment_ocr":
            import original_source_keys
            import patient_context_plan
            key = fact.get("source_key")
            if (cfg is not None and not (isinstance(cfg.get("attachment_ocr"), dict)
                    and cfg["attachment_ocr"].get("enabled") is True)
                    or not original_source_keys.valid(key) or not key.startswith("attachment_ocr:")):
                continue
            if key not in ocr_sources:
                ocr_sources[key] = original_source_keys.source(db, project_id, key)
            source = ocr_sources[key]
            if source is None or not patient_context_plan.validated_source_facts(source, [fact]):
                continue
        scoped_facts.append(fact)
    summary = (context_refresh or {}).get("summary") or []
    if len(scoped_facts) != len(facts):
        ids = {fact.get("id") for fact in scoped_facts if isinstance(fact.get("id"), str)}
        foreign_ids = {fact.get("id") for fact in facts if fact.get("project_id") is not None
                       and (type(fact["project_id"]) is not int or fact["project_id"] != project_id)
                       and isinstance(fact.get("id"), str)}
        ids -= foreign_ids
        summary = [sentence for sentence in summary if isinstance(sentence, dict)
                   and isinstance(sentence.get("fact_ids"), list) and sentence["fact_ids"]
                   and all(fact_id in ids for fact_id in sentence["fact_ids"])]
    bodies = {}
    for fact in scoped_facts:
        extra = {"temporality": fact.get("temporality"), "discovery": fact.get("discovery"),
                 **{key: fact.get(key) for key in ("evidence", "evidence_span", "reference_context", "assertion", "temporal", "view_bucket", "relations")},
                 "found_workday_id": fact.get("found_workday_id") or fact.get("found_night_id"), "found_at": fact.get("found_at")}
        entry = {"category": fact.get("category"), "text": fact.get("text"),
                 "quote": fact.get("quote"), "subject": fact.get("subject"),
                 "reported_subject": fact.get("reported_subject"), "details": fact.get("details") or [],
                 "message_id": fact.get("message_id"), "content_hash": fact.get("content_hash"),
                 "posted_at_ts": fact.get("posted_at_ts"), "sender": fact.get("sender"),
                 "source": fact.get("source", "chat"), **extra}
        if isinstance(fact.get("extraction_partial"), dict):
            entry["extraction_partial"] = fact["extraction_partial"]
        if fact.get("source_key") is not None:
            entry["source_key"] = fact["source_key"]
        if entry["source"] == "attachment_ocr":
            source = ocr_sources[entry["source_key"]]
            entry.update({key: source[key] for key in
                ("parent_message_id", "attachment_id", "page", "source_artifact_id")})
            entry["source_binding"] = source["_source_binding"]
        # A larger quote can contain different assertions, people or attributes.
        # Only identical source-bound meaning receives the discovery annotation.
        matches = [i for i in items if entry["content_hash"] and entry["source"]
                   and _assertion_key(i) == _assertion_key(entry)]
        if (not matches and fact.get("project_id") == project_id and entry["source"] == "chat"
                and entry["message_id"] and entry["content_hash"]):
            source_key = (entry["message_id"], entry["content_hash"])
            if source_key not in bodies:
                raw = db.execute("SELECT body_text FROM messages WHERE project_id=? AND message_id=? "
                                 "AND content_hash=? AND body_state='full'", (project_id, *source_key)).fetchone()
                bodies[source_key] = raw[0] if raw and isinstance(raw[0], str) else None
            body = bodies[source_key]
            quote = entry.get("quote")
            span = locate_quote_span(body, quote) if body and isinstance(quote, str) else None
            if span and body[span[0]:span[1]] == quote == entry.get("evidence"):
                for item in items:
                    if item.get("evidence_span") is not None or item.get("reported_subject") is not None:
                        continue
                    candidate = {**item, "subject": "unspecified", "reported_subject": item.get("subject"),
                                 "evidence_span": list(span)}
                    if _assertion_key(candidate) == _assertion_key(entry):
                        matches.append(item)
        for match in matches:
            match.update(extra)
            match["subject"] = entry["subject"]
            match["reported_subject"] = entry["reported_subject"]
        if matches:
            continue
        items.append(entry)
    items.sort(key=lambda i: (i["posted_at_ts"] or 0, i["message_id"] or 0), reverse=True)
    return {"project_id": project_id, "snapshot": snapshot_meta(db), "items": items,
            "historical_items": _historical_karte_items(db, project_id, context_refresh),
            "summary": summary,
            "unanalysed_posts": [rec["posted_at_ts"] for rec in records
                                 if rec["extraction_eligible"] and rec["state"] != "current"],
            # summary fact_ids resolve here; empty when unpublished or no longer valid
            "context_facts": scoped_facts,
            "as_of": (context_refresh or {}).get("as_of"),
            "coverage": {"read_model": coverage, "context": (context_refresh or {}).get("coverage"),
                         "inference": inference}}


def background(ev, *, care=None) -> dict:
    """患者さんの全体像: every distinct grounded item per category, newest first and dated —
    a newer post on another topic never hides an older item."""
    sections = {}
    for item in ev["items"]:
        sections.setdefault(item["category"], []).append(item)
    return {"view": "background", "summary": ev["summary"], "as_of": ev["as_of"],
            "sections": [{"category": c, "items": rows} for c, rows in sections.items()],
            "coverage": ev["coverage"], **({"care_events": care} if care is not None else {})}


def participants(db, project_id) -> dict:
    """関係者・事業者: every poster observed in this patient's room, taken from the posts' own
    sender metadata (profession, name, organization). It lists who has written here, newest
    last post first; it never decides who is contracted, in charge or still involved."""
    # One row per poster (sender_id when MCS gave one, else the written name) and organization:
    # same-named people with different ids stay apart, a name whose profession changed shows
    # its latest post's profession, deleted posts are not evidence of anyone.
    rows = db.execute(
        "SELECT sender_id, sender_name, profession, organization, posted_at, message_id FROM messages "
        "WHERE project_id=? AND sender_name IS NOT NULL AND sender_name != '' "
        "AND body_state IS NOT 'deleted' ORDER BY posted_at DESC, message_id DESC", (project_id,))
    items, by_key = [], {}
    for sender_id, name, profession, organization, posted_at, mid in rows:
        key = (sender_id if sender_id is not None else name, organization or "")
        if key not in by_key:
            by_key[key] = {"name": name, "profession": profession or None, "organization": organization or None,
                           "sender_id": sender_id, "messages": 0, "first_seen": posted_at, "last_seen": posted_at,
                           "last_message_id": mid}
            items.append(by_key[key])
        by_key[key]["messages"] += 1
        by_key[key]["first_seen"] = posted_at
    return {"view": "participants", "project_id": project_id, "items": items, "roles": role_candidates(items)}


def role_candidates(items) -> list:
    """表示順の候補: the roles whose professions have posted here, in ROLE_ORDER order. The viewer's
    own profession is unknown, so this is offered, never applied."""
    found = {next((role for word, role in _ROLE_OF_PROFESSION if word in (who.get("profession") or "")), None)
             for who in items}
    return [role for role in ROLE_ORDER if role in found]


# Written by the patient-context reset when it erases every context result. The rebuild finds
# again the facts in records that existed before it, so those are not new to any reader.
RESET_MARK_KIND = "patient_context_reset_mark_v1"
# One row per patient, written in the same reset: keys of the facts its context (published or not)
# and completed scans held, so the rebuild hides only what it found again and still shows what it
# found for the first time.
RESET_PRIOR_KIND = "patient_context_reset_prior_v1"


def reset_fact_key(fact) -> str:
    """Identity of one context fact across a rebuild: its record, revision and category.

    The wording is rewritten by the rebuild, so it is not part of the identity."""
    source = fact.get("source") or "chat"
    # a chat fact's source_key is its own post id and is not kept when the view merges it
    key = None if source == "chat" else fact.get("source_key")
    values = [source, fact.get("message_id"), fact.get("content_hash"), fact.get("category"), key]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode("utf-8")).hexdigest()[:32]


def _reset_prior(db, project_id):
    """The fact keys this patient's context and scans held before the latest reset; None when unrecorded."""
    row = db.execute("SELECT content FROM artifacts WHERE kind=? AND project_id=? "
                     "ORDER BY artifact_id DESC LIMIT 1", (RESET_PRIOR_KIND, project_id)).fetchone()
    try:
        keys = json.loads(row[0]) if row else None
    except (TypeError, ValueError):
        return None
    return set(keys) if isinstance(keys, list) and all(isinstance(k, str) for k in keys) else None


FIRST_CHANGES_BASELINE_S = 7 * 86400


def first_changes_baseline(now) -> float:
    """The 前回から変わったこと start for a reader with no earlier view: the last 7 days."""
    return now - FIRST_CHANGES_BASELINE_S


def observed_revisions(db, project_id, *, since=None, message_id=None, message_ids=None) -> dict:
    """{message_id: (body_state, observed_at)} of each post's newest observed edit ('full') or deletion
    ('deleted'): a revision of a fully read body after a fully read (or deleted) one, observed by the
    collector at ``observed_at`` (not the author's edit time); optionally since ``since``, for one post
    or for the posts in ``message_ids``."""
    sql = ("SELECT r.message_id, r.body_state, MAX(r.observed_at) FROM message_revisions r "
           "JOIN messages m ON m.message_id=r.message_id "
           "JOIN message_revisions prior ON prior.message_id=r.message_id AND prior.seq=("
           "SELECT MAX(p.seq) FROM message_revisions p WHERE p.message_id=r.message_id AND p.seq<r.seq) "
           "WHERE m.project_id=? "
           "AND r.body_state IN ('full','deleted') AND prior.body_state IN ('full','deleted') "
           "AND r.prev_content_hash IS NOT NULL AND (r.content_hash IS NOT r.prev_content_hash OR "
           "r.body_state IS NOT prior.body_state)")
    params = [project_id]
    if since is not None:
        sql += " AND r.observed_at>=?"
        params.append(since)
    if message_id is not None:
        sql += " AND r.message_id=?"
        params.append(message_id)
    if message_ids is not None:
        message_ids = list(message_ids)
        if not message_ids:
            return {}
        sql += " AND r.message_id IN (" + ",".join("?" * len(message_ids)) + ")"
        params.extend(message_ids)
    return {mid: (state, at) for mid, state, at in db.execute(sql + " GROUP BY r.message_id", params)}


def changes(db, ev, since_ts) -> dict:
    """前回から変わったこと, from the ledger's own observation record (messages.first_seen,
    message_revisions) so edits and deletions not yet reflected at night still show:
    new_report = first seen and posted since; retrospective = first seen since but posted
    earlier; edited / deleted = a revision observed since (a deleted post returns its id and
    observation time only); backfill_found = a context fact found since in an older record, except
    one the rebuild after a patient-context reset found again: a record seen before that reset whose
    fact (record, revision, category) the erased context or its current scans already held."""
    seen = {r[0]: (r[1], r[2]) for r in db.execute(
        "SELECT message_id, first_seen, posted_at_ts FROM messages WHERE project_id=?", (ev["project_id"],))}
    revised = observed_revisions(db, ev["project_id"], since=since_ts)

    reset_at = db.execute("SELECT MAX(created_at) FROM artifacts WHERE kind=?", (RESET_MARK_KIND,)).fetchone()[0]
    prior = _reset_prior(db, ev["project_id"]) if reset_at is not None else None

    def found_again(item, first):
        # a recorded patient: the erased context or its scans already held this fact (karte and OCR facts have no
        # messages row, so the record's first_seen cannot decide); unrecorded: a record seen before
        if reset_at is None:
            return False
        if prior is not None:
            return reset_fact_key(item) in prior
        return isinstance(first, (int, float)) and first < reset_at

    def kind(item):
        # the reader's own observation decides first: a post first seen since is new (or
        # retrospective) even when the context refresh scan also tagged it backfill_found
        first, posted = seen.get(item["message_id"], (None, None))
        if isinstance(first, (int, float)) and first >= since_ts:  # unseen before: new to the reader
            return "new_report" if isinstance(posted, (int, float)) and posted >= since_ts else "retrospective"
        if (item["discovery"] == "backfill_found" and (item.get("found_at") or -1) >= since_ts
                and not found_again(item, first)):
            return "backfill_found"
        return "edited" if item["message_id"] in revised else None

    groups = {k: [] for k in ("new_report", "retrospective", "edited", "backfill_found")}
    for item in ev["items"]:
        if (group := kind(item)) is not None:
            groups[group].append(item)
    groups["deleted"] = [{"message_id": mid, "observed_at": at}
                         for mid, (state, at) in revised.items() if state == "deleted"]
    return {"view": "changes", "since": since_ts, "by_discovery": groups,
            "as_of": ev["as_of"], "coverage": ev["coverage"]}


def replies(db, project_id) -> dict:
    """連絡・返答の確認: request candidates with the thread's later replies as recorded.
    A missing reply reads 返信の記録なし, never 未対応; a 完了-like reply is not a formal completion."""
    import json
    import rollup_builder
    try:
        row = db.execute("SELECT payload FROM patient_replies WHERE project_id=?",
                         (project_id,)).fetchone()
    except sqlite3.OperationalError as error:
        if "no such table" not in str(error):
            raise
        row = None
    if row is not None:
        try:
            payload = json.loads(row[0])
        except (ValueError, TypeError):
            payload = None
        if (isinstance(payload, dict) and isinstance(payload.get("items"), list)
                and rollup_builder.materialized_time_fresh(payload)):
            return payload
    build_request_rollup = rollup_builder.build_request_rollup
    # The cached rollup can outlive an edited/deleted request, reply or plan post; rebuild
    # these rows from the current hash-bound extractions so nothing stale reads as current.
    # A read failure propagates: an unreadable source is not "no requests" (取得失敗≠記録なし).
    return _replies_view(db, project_id, build_request_rollup(db, project_id))


def _replies_view(db, project_id, roll) -> dict:
    """The 連絡・返答の確認 view rows for one already-computed request rollup."""
    from medication_queries import item_unverified
    from notify_views import REPLY_LABELS
    live = {r[0] for r in db.execute("SELECT message_id FROM messages WHERE project_id=? AND (body_state IS NULL OR body_state='full')",
                                     (project_id,))}
    # a request whose post was since edited away or deleted is no longer a written request
    rows = [r for r in (roll.get("recent_requests") or []) if isinstance(r, dict) and r.get("mid") in live]
    posters = {r[0]: r[1:] for r in db.execute(
        "SELECT message_id, sender_id, sender_name, profession, organization FROM messages WHERE project_id=?",
        (project_id,))}
    last = {(w["sender_id"] if w["sender_id"] is not None else w["name"], w["organization"] or ""): w["last_seen"]
            for w in participants(db, project_id)["items"]}

    def asked_by(mid):  # the poster as recorded on the request post, and when they last posted here
        sender_id, name, profession, organization = posters.get(mid, (None, None, None, None))
        if not name:
            return None
        text = " ".join(v for v in (profession, name) if v) + (f"／{organization}" if organization else "")
        seen = last.get((sender_id if sender_id is not None else name, organization or ""))
        return text + (f"（最終投稿 {str(seen)[:16].replace('T', ' ')}）" if seen else "")
    return {"view": "replies", "items": [
        {"message_id": r.get("mid"), "at": r.get("at"), "text": r.get("ctx"), "sender": asked_by(r.get("mid")),
         "reply_state": r.get("reply_state"), "unverified": item_unverified(r),
         "reply_events": [dict(event) for event in r.get("reply_events", [])],
         "reply_evaluation": r.get("reply_evaluation"),
         "reply": ("返信あり（完了と取消の記録あり）" if r.get("reply_conflict") is True else
                   f"返信あり（{REPLY_LABELS[r['reply_state']]}・記録上）"
                   if r.get("reply_state") in REPLY_LABELS else
                   f"返信の記録を確認できない（評価{ACQUISITION_STATES['not_fetched']}）" if r.get("reply_evaluation") == "unavailable"
                   else FOLLOWUP_KINDS["unanswered"]),
         "reply_conflict": r.get("reply_conflict") is True} for r in rows],
        "next_planned": roll.get("next_planned"), "generated_at": roll.get("generated_at"),
        "valid_until": roll.get("valid_until")}


def _open_requests(talk):
    """Verified requests without a recorded reply: none found apart from replies that could not be evaluated."""
    # an unverified request candidate is not a written request awaiting a reply
    rows = [r for r in talk["items"] if r["reply_state"] is None and not r["unverified"]]
    return {"unanswered": [r for r in rows if r.get("reply_evaluation") != "unavailable"],
            "reply_unknown": [r for r in rows if r.get("reply_evaluation") == "unavailable"]}


def previsit(db, ev, now, *, days=7, intervention_history=False, intervention_cursor=None, care=None) -> dict:
    """訪問前の確認ノート: recent changes, then every written item to check — written
    follow-ups first, then requests with no reply found; distinct assertions of one post remain.
    Only quotes what was written — no new clinical instruction is made."""
    from intervention_schedule import read_source_schedule, read_source_schedule_page

    talk = replies(db, ev["project_id"])
    interventions = (read_source_schedule_page(db, ev["project_id"], cursor=intervention_cursor,
                                               consistency="page") if intervention_history
                     else read_source_schedule(db, ev["project_id"]))
    picked = {"written_checks": [], "unanswered": [], "reply_unknown": []}
    for group, rows in (("written_checks", [i for i in ev["items"] if i["category"] == "followup"]),
                        *_open_requests(talk).items()):
        seen = set()
        for row in rows:
            identity = _assertion_key(row)
            if identity not in seen:
                seen.add(identity)
                picked[group].append(row)
    return {"view": "previsit", "recent": changes(db, ev, now - days * 86400)["by_discovery"], **picked,
            "next_planned": talk["next_planned"], "interventions": interventions,
            "as_of": ev["as_of"], "coverage": ev["coverage"],
            **({"care_events": care} if care is not None else {})}


def handoff(db, ev) -> dict:
    """引継ぎ用の記録: what range was checked and what written checks/requests remain."""
    talk = replies(db, ev["project_id"])
    return {"view": "handoff", "coverage": ev["coverage"], "as_of": ev["as_of"],
            "written_checks": [i for i in ev["items"] if i["category"] == "followup"],
            **_open_requests(talk)}


def search(db, project_id, query, *, cfg=None, cursor=None) -> dict:
    """患者別の質問・検索: stored posts with sources and the coverage line (existing 🔎 rule)."""
    from notify_views import patient_search_view
    return {"view": "search", **patient_search_view(db, project_id, query, cfg=cfg, cursor=cursor)}


def transition_course(ev, *, db=None) -> dict:
    """退院・移行時の経過: retain every transition report; only explicitly affirmed,
    current patient transitions open a posting-time window, never family/plans/unknowns."""
    by_post = {}
    extract_versions = {}
    if db is not None:
        import mcs_queries
    for i in ev["items"]:
        extract_version = i.get("extract_version")
        mid = i.get("message_id")
        if extract_version is None and db is not None and type(mid) is int:
            if mid not in extract_versions:
                extract_versions[mid] = mcs_queries.current_message_extract_version(db, "extract_llm", mid)
            extract_version = extract_versions[mid]
        quote = i.get("quote") or i.get("text") or ""
        scopes = []
        for match in _TRANSITION.finditer(quote):
            left = max(quote.rfind(mark, 0, match.start()) for mark in "。！？!?;；\n") + 1
            stop = re.search(r"[。！？!?;；\n]", quote[match.end():])
            right = match.end() + stop.start() if stop else len(quote)
            subject, period = source_axes(quote, match.start(), match.end(),
                                          axis_version=axis_version_for_extraction(extract_version))
            scopes.append({"subject": subject, "period": period,
                           "negated": source_polarity(quote, left, right, target_end=match.end()),
                           "span": [match.start(), match.end()]})
        if not scopes:
            continue
        ts = i.get("posted_at_ts")
        current = (type(ts) in (int, float) and math.isfinite(ts)
                   and all(s["subject"] == "patient" and s["period"] == "current"
                           and s["negated"] is False for s in scopes))
        kind = "patient_current" if current else "reported"
        key = (i.get("source"), i.get("message_id") if i.get("message_id") is not None else id(i),
               i.get("content_hash"), kind)
        by_post.setdefault(key, []).append((i, scopes))
    # A post without a current extraction (pending, held, stale) may carry the item, so it can
    # never establish an absence; an unknown posting time may fall in any window.
    unanalysed = ev.get("unanalysed_posts")
    out = []
    for key, reports in by_post.items():
        anchors = [{**item, "transition_scope": scopes} for item, scopes in reports]
        anchor = anchors[0]
        current = key[-1] == "patient_current"
        near = [i for i in ev["items"] if current and type(i.get("posted_at_ts")) in (int, float)
                and math.isfinite(i["posted_at_ts"])
                and abs(i["posted_at_ts"] - anchor["posted_at_ts"]) <= _WINDOW
                and not any(i is original for original, _ in reports)]
        absent = sorted({"medication_management", "adl", "care_services", "followup"}
                        - {i["category"] for i in near + anchors}) if current else []
        analysed = not absent or isinstance(unanalysed, list) and not any(
            type(ts) not in (int, float) or not math.isfinite(ts)
            or abs(ts - anchor["posted_at_ts"]) <= _WINDOW for ts in unanalysed)
        out.append({"anchor": anchor, "anchors": anchors, "anchor_kind": key[-1], "nearby": near,
                    "no_record": absent if analysed else [],
                    "no_record_unverified": bool(absent) and not analysed})
    return {"view": "transition_course", "items": out}


def role_order(view, role) -> dict:
    """職種に合う並び順: reorders background sections only; never adds or removes content.
    The role's categories come first; the rest (and the standard view) follow the fixed
    category order, so 病名・既往 never sink below whatever was posted last."""
    first = ROLE_ORDER.get(role, ())
    rank = {c: n for n, c in enumerate(first)}
    base = {c: n for n, c in enumerate(SECTION_LABELS)}
    return {**view, "sections": sorted(view["sections"], key=lambda s: (
        rank.get(s["category"], len(first)), base.get(s["category"], len(base))))}

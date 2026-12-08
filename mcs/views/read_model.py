"""Versioned machine-readable read model over one published snapshot.

T15 — the single provenance/validity contract shared by stats,
pharmacy views and exports. Replaces "markdown or [:4000]-sliced JSON"
as the machine surface: every read binds to the snapshot's
``snapshot_meta.generation_id`` and reports per-record state from a
fixed four-value enum instead of silently falling back to obsolete
projections.

Record states (derived rows, never source rows):
  current   a valid artifact bound to the message's CURRENT content_hash
            (and not invalidated) exists
  stale     artifacts exist but every valid one points at a superseded
            body hash or is invalidated — an edit/revision/policy
            rotation made the stored result non-current
  pending   no artifact row exists for the message at all — absence of
            a record is NOT evidence of absence of a clinical event
  unknown   artifact rows exist but none can be classified (malformed
            meta/content, or error-only rows)

Scopes:
  aggregate  ids/hashes/counts/states only — never body text, sender or
             patient names, statements, evidence quotes, or attachment
             file names (the contract an export/aggregate caller gets)
  detail     adds statements, evidence quotes, sender names and
             attachment names — pharmacist-local surface only

Missing/unmeasurable inputs stay null (unknown), never zero.
"""
from __future__ import annotations

import json
import math
from datetime import datetime
from inference_version import CURRENT_VERSION
from mcs_queries import JST, EXTRACTION_KINDS
from extraction_predicates import ELIGIBLE_MESSAGE
from karte_summary_queries import karte_summary_bound
from mcs_queries import (_LEGACY_UNSCOPED_KINDS, _context_inputs, extraction_kind_map,
                         source_patient_context)
from snapshot_access import snapshot_meta, table_exists
from registered_data import registered_data

from patient_context import context_items, extract_context, reference_item, project_context_items

CONTRACT = "mcs-read-model/1"
SCOPES = ("aggregate", "detail")
# legacy rows with no project_id bind through the globally unique message ID
_KINDS_IN = ",".join("?" * len(EXTRACTION_KINDS))






def _clean_excluded_project_ids(excluded_project_ids) -> tuple:
    if excluded_project_ids is None:
        return ()
    try:
        values = tuple(sorted(set(excluded_project_ids)))
    except TypeError:
        raise ValueError("bad_excluded_project_ids") from None
    if any(type(pid) is not int or pid <= 0 for pid in values):
        raise ValueError("bad_excluded_project_ids")
    return values


def _excluded_project_clause(column: str, excluded_project_ids) -> tuple[str, list]:
    if not excluded_project_ids:
        return "", []
    placeholders = ",".join("?" * len(excluded_project_ids))
    return f"{column} NOT IN ({placeholders})", list(excluded_project_ids)


def _message_records(db, project_id, *, inference_target: str = CURRENT_VERSION,
                     excluded_project_ids=()):
    """One provenance record per message — the derived-row view — as
    (record, by_kind, art_rows); facts/relations are filled by the
    caller only for the records it returns (a `limit` page)."""
    params = []
    conditions = []
    if project_id is not None:
        conditions.append("m.project_id=?")
        params.append(project_id)
    excluded = _clean_excluded_project_ids(excluded_project_ids)
    clause, clause_params = _excluded_project_clause("m.project_id", excluded)
    if clause:
        conditions.append(clause)
        params.extend(clause_params)
    where = "WHERE " + " AND ".join(conditions) if conditions else ""
    sql = f"""
      SELECT m.message_id, m.project_id, m.parent_id, m.posted_at_ts,
             m.body_state, m.content_hash,
             CASE WHEN {ELIGIBLE_MESSAGE} THEN 1 ELSE 0 END AS eligible
      FROM messages m {where} ORDER BY m.message_id
    """
    cursor = db.execute(sql, params)
    # Classify one batch at a time: historical artifact bodies must not
    # stay resident for every message merely to count whole-scope coverage.
    while rows := cursor.fetchmany(500):
        arts_by_mid = {}
        pid_by_mid = {m["message_id"]: m["project_id"] for m in rows}
        mids = list(pid_by_mid)
        ph = ",".join("?" * len(mids))
        for a in db.execute(
                "SELECT a.message_id, a.project_id, a.kind, a.artifact_id,"
                " a.content, a.meta FROM artifacts a WHERE a.kind IN (" + _KINDS_IN + ")"
                " AND a.message_id IN (" + ph + ") "
                "ORDER BY a.artifact_id DESC", (*EXTRACTION_KINDS, *mids)):
            if a["project_id"] != pid_by_mid[a["message_id"]] and not (
                    a["project_id"] is None and a["kind"] in _LEGACY_UNSCOPED_KINDS):
                continue
            arts_by_mid.setdefault(a["message_id"], []).append(a)
        for msg in rows:
            mid = msg["message_id"]
            art_rows = arts_by_mid.get(mid, [])
            by_kind = extraction_kind_map(art_rows, msg["content_hash"],
                                           inference_target=inference_target, db=db)
            proof_unverified = by_kind['extract_llm'].pop('_proof_unverified', False)
            if msg["body_state"] == "deleted":
                for entry in by_kind.values():
                    if entry["state"] == "current":
                        entry.update(state="stale", artifact_id=None)
            rec = {"project_id": msg["project_id"], "message_id": mid,
                   "parent_id": msg["parent_id"],
                   "posted_at_ts": msg["posted_at_ts"],
                   "body_state": msg["body_state"],
                   "content_hash": msg["content_hash"],
                   "extraction_eligible": bool(msg["eligible"]),
                   "state": ('unknown' if proof_unverified and msg['body_state'] != 'deleted'
                             and not any(by_kind[k]['state'] == 'current'
                                         for k in ('semantic_facts_v4', 'canonical_projection'))
                             else _record_state(msg, by_kind)),
                   "extraction": by_kind}
            yield rec, by_kind, art_rows




def _record_state(msg, by_kind: dict) -> str:
    kinds = (by_kind["semantic_facts_v4"], by_kind["canonical_projection"],
             by_kind["extract_llm"], by_kind["extract_v1"])
    if msg["body_state"] == "deleted":
        # the source is a tombstone — nothing derived from it may
        # read as current even if hashes still match
        return "stale"
    if any(k["state"] == "current" for k in kinds):
        return "current"
    if all(k["state"] == "pending" for k in kinds):
        return "pending"
    if any(k["state"] == "unknown" for k in kinds):
        return "unknown"
    return "stale"


def _fact_relations(by_kind: dict, art_rows, scope: str):
    """fact/relation ids from the CURRENT published extraction —
    v4 outranks the canonical projection (T18 precedence); evidence
    binding stays exact (ids + quote only in detail)."""
    facts, relations = [], []
    v4row = by_kind["semantic_facts_v4"]
    src = v4row if v4row["state"] == "current" \
        else by_kind["canonical_projection"]
    if not (src["state"] == "current" and src["artifact_id"]):
        return facts, relations
    row = next((r for r in art_rows
                if r["artifact_id"] == src["artifact_id"]), None)
    if row is None:
        return facts, relations
    try:
        doc = json.loads(row["content"])
    except (json.JSONDecodeError, TypeError):
        doc = None
    if not isinstance(doc, dict):
        return facts, relations
    for fact in doc.get("canonical_facts") or []:
        if not isinstance(fact, dict):
            continue
        f = {"fact_id": fact.get("fact_id"),
             "kind": fact.get("kind"),
             "validation_status": fact.get("validation_status"),
             "workflow_status": fact.get("workflow_status"),
             "evidence_ids": fact.get("evidence_ids") or []}
        if scope == "detail":
            f["statement"] = fact.get("statement")
            f["evidence_quote"] = fact.get("evidence_quote")
        facts.append(f)
    relations.extend({
        "left_fact_id": rel.get("left_fact_id"),
        "right_fact_id": rel.get("right_fact_id"),
        "kind": rel.get("type", rel.get("kind"))}
        for rel in doc.get("canonical_relations") or []
        if isinstance(rel, dict))
    return facts, relations




def _context_references(db, message, items, meta):
    details = [detail for item in items for detail in item.get("details", []) if "refers_to" in detail]
    if not details:
        return
    import extract_llm
    import extraction_context
    target = db.execute("SELECT * FROM messages WHERE project_id=? AND message_id=?",
                        (message["project_id"], message["message_id"])).fetchone()
    frame = (extraction_context.load(db, meta.get("context_snapshot"), dict(target))
             if target is not None and isinstance(meta, dict)
             and target["content_hash"] == message["content_hash"] else None)
    for detail in details:
        ref = detail["refers_to"]
        supplied = (frame["refs"].get(ref["token"]) if frame and frame["enabled"]
                    and meta.get("patient_state_context") is True
                    and frame["digest"] == meta.get("context_digest") else None)
        current = (isinstance(supplied, dict) and ref == {**supplied, "token": ref["token"]}
                   and extraction_context.reference_current(db, dict(target), ref,
                                                               version=extract_llm.EXTRACT_VERSION))
        # An invalid antecedent's old value/date must not escape through detail JSON.
        detail["refers_to"] = {**ref, "state": "current"} if current else {"state": "updated"}


def reference_text(reference):
    """Render only a checked frozen value/date; an updated source never supplies a replacement."""
    if not isinstance(reference, dict):
        return ""
    if reference.get("state") == "updated":
        return "（参照先は更新済み）"
    if reference.get("state") != "current":
        return ""
    ref = reference_item({key: value for key, value in reference.items() if key != "state"})
    if ref is None:
        return "（参照先は更新済み）"
    try:
        date = datetime.fromtimestamp(ref["posted_at_ts"], JST).strftime("%m-%d")
    except (ValueError, OverflowError, OSError):
        return "（参照先は更新済み）"
    value = " ".join(ref["value"].split())
    quote = value[:40] + ("…" if len(value) > 40 else "")
    return f"（参照: {date}「{quote}」）"



def _attachments(db, scope: str, project_id=None, *, excluded_project_ids=()):
    """The attachment manifest — ids/state always, file names only in
    detail scope (a name is user-authored content)."""
    if not table_exists(db, "attachments"):
        return None
    from attachment_ocr import view as ocr_view
    out = []
    sql = ("SELECT a.attachment_id, a.message_id, a.name, a.bytes, "
           "a.sha256, a.state FROM attachments a")
    conditions = []
    params = []
    if project_id is not None:
        conditions.append("m.project_id=?")
        params.append(project_id)
    excluded = _clean_excluded_project_ids(excluded_project_ids)
    clause, clause_params = _excluded_project_clause("m.project_id", excluded)
    if clause:
        conditions.append(clause)
        params.extend(clause_params)
    if conditions:
        sql += " JOIN messages m ON m.message_id=a.message_id WHERE " + " AND ".join(conditions)
    sql += " ORDER BY a.attachment_id"
    params = tuple(params)
    for r in db.execute(sql, params):
        item = {"attachment_id": r["attachment_id"],
                "message_id": r["message_id"], "bytes": r["bytes"],
                "sha256": r["sha256"], "state": r["state"]}
        item["ocr"] = ocr_view(db, r["attachment_id"], project_id=project_id,
                               include_text=scope == "detail")
        if scope == "detail":
            item["name"] = r["name"]
        out.append(item)
    return out


def _project_metadata(db, scope, project_id, limit):
    """Expose fetched memo context only in detail, retaining explicit unknown/empty states."""
    if not table_exists(db, "patients"):
        return None
    karte_column = "p.karte_id" if any(row[1] == "karte_id" for row in db.execute(
        "PRAGMA table_info(patients)")) else "NULL"
    where, params = (" WHERE p.project_id=?", [project_id]) if project_id is not None else ("", [])
    total = db.execute("SELECT COUNT(*) FROM patients p" + where, params).fetchone()[0]
    sql = (f"SELECT p.project_id,{karte_column} AS karte_id,a.artifact_id,a.content,a.meta "
           "FROM patients p LEFT JOIN artifacts a ON a.artifact_id=("
           "SELECT MAX(artifact_id) FROM artifacts WHERE kind='karte_summary' "
           "AND project_id=p.project_id)" + where + " ORDER BY p.project_id")
    if limit is not None:
        sql += " LIMIT ?"
        params = [*params, limit]
    records = []
    for row in db.execute(sql, params):
        record = {"project_id": row["project_id"], "state": "not_fetched", "patient_context": []}
        if row["artifact_id"] is not None:
            record["state"] = "unknown"
            try:
                content, meta = json.loads(row["content"]), json.loads(row["meta"])
            except (ValueError, TypeError, RecursionError):
                content = meta = None
            fetched_at = meta.get("fetched_at") if isinstance(meta, dict) else None
            try:
                valid_time = type(fetched_at) in (int, float) and math.isfinite(fetched_at) and fetched_at >= 0
            except OverflowError:
                valid_time = False
            if (isinstance(content, dict) and isinstance(meta, dict)
                    and karte_summary_bound(meta, row["karte_id"])
                    and isinstance(content.get("empty"), bool)
                    and valid_time
                    and (content.get("updated_at") is None or isinstance(content["updated_at"], str))
                    and (content["empty"] and content.get("comment") is None
                         or not content["empty"] and isinstance(content.get("comment"), str))):
                record["state"] = "fetched_empty" if content["empty"] else "reported"
                comment = content.get("comment") or ""
                items = context_items({"patient_context": extract_context(comment)}, comment)
                if scope == "detail":
                    record["comment"] = comment
                    record["unclassified_text"] = bool(comment) and not items
                source = {"artifact_id": row["artifact_id"], "project_id": row["project_id"],
                          "fetched_at": meta["fetched_at"], "updated_at": content.get("updated_at")}
                record["patient_context"] = project_context_items(items, scope, source)
        records.append(record)
    return {"records": records, "total": total, "truncated": limit is not None and total > limit}


def _coverage(db, records, attachments, project_id=None, *, excluded_project_ids=()) -> dict:
    extraction = {k: {"current": 0, "stale": 0, "pending": 0,
                      "unknown": 0} for k in EXTRACTION_KINDS}
    collection = {"patients": None, "messages": 0,
                  "deleted": 0, "extraction_eligible": 0}
    for rec in records:
        collection["messages"] += 1
        collection["deleted"] += rec["body_state"] == "deleted"
        collection["extraction_eligible"] += bool(rec["extraction_eligible"])
        if not rec["extraction_eligible"]:
            continue
        for kind in EXTRACTION_KINDS:
            extraction[kind][rec["extraction"][kind]["state"]] += 1
    if table_exists(db, "patients"):
        conditions = []
        params = []
        if project_id is not None:
            conditions.append("project_id=?")
            params.append(project_id)
        excluded = _clean_excluded_project_ids(excluded_project_ids)
        clause, clause_params = _excluded_project_clause("project_id", excluded)
        if clause:
            conditions.append(clause)
            params.extend(clause_params)
        sql = "SELECT COUNT(*) FROM patients"
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        collection["patients"] = db.execute(sql, params).fetchone()[0]
    att_counts = None
    if attachments is not None:
        att_counts = {"total": len(attachments)}
        for a in attachments:
            att_counts[a["state"] or "unknown"] = \
                att_counts.get(a["state"] or "unknown", 0) + 1
    return {"collection": collection, "extraction": extraction,
            "attachments": att_counts}


def _records_coverage(db, scope, project_id, limit, *, excluded_project_ids=()):
    """(records, coverage, attachments) of one read; the other read_model sections are not read."""
    # coverage describes the whole scope like `total` does — never just
    # the page `limit` cut
    records = []

    def counted_records():
        for rec, by_kind, art_rows in _message_records(
                db, project_id, excluded_project_ids=excluded_project_ids):
            if limit is None or len(records) < limit:
                rec["facts"], rec["relations"] = _fact_relations(
                    by_kind, art_rows, scope)
                rec["patient_context"] = message_patient_context(
                    db, rec, scope, by_kind=by_kind, art_rows=art_rows)
                records.append(rec)
            yield rec

    attachments = _attachments(db, scope, project_id,
                               excluded_project_ids=excluded_project_ids)
    return records, _coverage(db, counted_records(), attachments, project_id,
                              excluded_project_ids=excluded_project_ids), attachments


def read_model(db, scope: str = "aggregate", project_id=None,
               limit=None, excluded_project_ids=None) -> dict:
    """The complete machine read for one opened connection.

    `db` is the caller's already-validated snapshot connection (the
    View's single-generation rule applies — this function never opens
    or re-opens a database itself). `limit` bounds the records list
    honestly (``truncated`` + ``total``), never slicing JSON."""
    if scope not in SCOPES:
        raise ValueError("read_model_scope_invalid")
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("bad_limit")
    excluded = _clean_excluded_project_ids(excluded_project_ids)
    records, coverage, attachments = _records_coverage(
        db, scope, project_id, limit, excluded_project_ids=excluded)
    total = coverage["collection"]["messages"]
    return {
        "contract": CONTRACT,
        "snapshot": snapshot_meta(db),
        "scope": scope,
        "coverage": coverage,
        "attachments": attachments,
        "project_metadata": _project_metadata(db, scope, project_id, limit),
        "registered_data": registered_data(db, scope, project_id, limit),
        "records": records,
        "total": total,
        "truncated": limit is not None and total > limit,
    }


def _extract_llm_meta(by_kind, art_rows):
    selected = next((row for row in art_rows
                     if row["artifact_id"] == by_kind["extract_llm"]["artifact_id"]), None)
    if selected is None:
        return None
    meta = selected["meta"]
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (json.JSONDecodeError, TypeError):
            return None
    return meta if isinstance(meta, dict) else None


def message_patient_context(db, message, scope="detail", *, by_kind=None, art_rows=None):
    """Decorate source-bound context for a detail or aggregate display."""
    inputs = _context_inputs(db, message, by_kind=by_kind, art_rows=art_rows)
    if inputs is None:
        return []
    art_rows, by_kind, body = inputs
    items = source_patient_context(db, {**message, "body_text": body}, by_kind=by_kind, art_rows=art_rows)
    source = {key: message.get(key) for key in
              ("project_id", "message_id", "content_hash", "posted_at_ts")}
    meta = _extract_llm_meta(by_kind, art_rows)
    if meta is not None and type(meta.get("extract_version")) is int:
        source["extract_version"] = meta["extract_version"]
    if scope == "detail":
        _context_references(db, message, items, meta)
    return project_context_items(items, scope, source)

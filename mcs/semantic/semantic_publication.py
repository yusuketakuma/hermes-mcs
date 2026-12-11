"""v4 publication, stage receipts, and fail-closed legacy migration.

The canonical chain in semantic_drain already walks S0–S7 (prep →
extract_facts_v2 → local validation + audit_facts_v2 → one reserved
repair → re-audit → projection → summary → claim audit). This module
mints that single self-correcting pipeline as engine v4:

- ``v4_stage`` receipts record every stage transition with
  ``engine_version=4``, the source fingerprint, the policy fingerprint
  and exact dependency ids (doc_hash) — the durable S0–S8 ledger a
  reviewer can replay.
- ``semantic_facts_v4`` is the PASS-only read model: v3-shaped content
  plus ``extract_version=4`` and full fact/evidence/doc_hash lineage.
  It is a DIFFERENT artifact kind, so the legacy ``_replace_current``
  DELETE (``kind='extract_llm'``) can never reach it, and
  ``current_fact_pred`` prefers it over every older generation — a
  delayed v3 writer can land but can never displace a published v4 row.
- ``v4_diagnostic`` carries non-PASS findings (PENDING/NEEDS_REVIEW/
  STALE) — a separate kind no ordinary extraction reader selects.
- ``v4_retire_cohort`` / ``v4_retire_item`` persist fixed conversion
  targets, scheduling reservations, and hold reasons. New inference
  stays closed until the adapters can enforce the total token ceiling.
  Physical cleanup additionally needs a separate verified recovery
  manifest; a conversion receipt never authorizes payload deletion.
"""
from __future__ import annotations

from inference_version import CURRENT_VERSION, VERSION_KEY, is_current, current_meta_pred
import semantic_facts
import semantic_store
import semantic_transport

import json
import time
from mcs_util import loads_dict, payload_hash, strict_json
from mcs_queries import (current_projection_id, current_v4_id, current_v4_pred,
                         json_object_or_null)
from semantic_policy import (SCHEMA_VERSION, JOB_KIND, KIND_AUDIT, KIND_COVERAGE,
                             KIND_FACTS_V2, KIND_FACT_AUDIT, KIND_FACT_PROJ,
                             KIND_FACT_REPAIR, KIND_LOOP, KIND_SUMMARY,
                             policy_fingerprint, primary_verdicts_consumed)
# semantic_fact_stages reads the repair proof through this module (v4._repaired_projection_producer).
from semantic_projection_provenance import (
    _projection_provenance,
    _repaired_projection_producer as _repaired_projection_producer,
)

ENGINE_VERSION = 4
KIND_V4 = "semantic_facts_v4"
KIND_V4_SKIPPED = "semantic_facts_v4_skipped"
KIND_V4_STAGE = "v4_stage"
KIND_V4_DIAG = "v4_diagnostic"


def record_stage(ledger, pid: int, mid: int, fp: str, policy: str,
                 stage: str, status: str, tx: bool = False,
                 **detail) -> None:
    """One durable stage receipt; storage errors propagate to the caller.
    ``tx=True`` inside a caller-held ``with ledger.db`` block (the
    non-tx variant commits immediately and would break the atomic
    publication boundary).

    A receipt identical (apart from ``ts``) to the latest one for the
    same generation and stage adds no information and is skipped — a
    job waiting on a durable resource outage re-walks S0–S2 every drain
    without consuming attempts, and must not append rows forever."""
    receipt = {"stage": stage, "status": status, **detail}
    # json_extract on a malformed meta row raises; the guarded document
    # is NULL for such rows, so malformed historical receipts are skipped.
    meta_doc = json_object_or_null("meta")
    prev = ledger.db.execute(
        "SELECT content FROM artifacts WHERE kind=? AND message_id=? "
        f"AND {current_meta_pred('meta')} "
        f"AND json_extract({meta_doc},'$.stage')=? "
        f"AND json_extract({meta_doc},'$.fingerprint')=? "
        f"AND json_extract({meta_doc},'$.policy_fingerprint')=? "
        "ORDER BY artifact_id DESC LIMIT 1",
        (KIND_V4_STAGE, mid, stage, fp, policy)).fetchone()
    if prev is not None:
        last = loads_dict(prev["content"])
        if isinstance(last, dict):
            last.pop("ts", None)
            if last == receipt:
                return
    add = ledger.artifact_add_tx if tx else ledger.artifact_add
    add(
        KIND_V4_STAGE,
        json.dumps({"stage": stage, "status": status,
                    "ts": time.time(), **detail},
                   ensure_ascii=False, allow_nan=False),
        project_id=pid, message_id=mid,
        meta={VERSION_KEY: CURRENT_VERSION, "fingerprint": fp, "policy_fingerprint": policy,
              "inference_requests": semantic_transport.inference_requests(),
              "stage": stage, "engine_version": ENGINE_VERSION})


def current_v4(ledger, mid: int, content_hash: str):
    """Newest valid published v4 row bound to the CURRENT source hash
    — mirrors ``current_projection_pred`` (error-free, hash-current,
    not invalidated) for the v4 kind."""
    row = ledger.db.execute(
        "SELECT a.artifact_id,a.content,a.meta FROM artifacts a "
        "JOIN messages m ON m.message_id=a.message_id "
        "AND m.project_id=a.project_id WHERE a.kind=? "
        "AND a.message_id=? AND m.content_hash=? AND "
        + current_v4_pred("a", "m.content_hash")
        + " ORDER BY a.artifact_id DESC LIMIT 1",
        (KIND_V4, mid, content_hash)).fetchone()
    if row is None:
        return None
    content, meta = loads_dict(row["content"]), loads_dict(row["meta"])
    return ({"artifact_id": row["artifact_id"], "content": content, "meta": meta}
            if content is not None and meta is not None else None)


def publish(ledger, pid: int, mid: int, fp: str, policy: str,
            member: dict, v2_doc: dict) -> int | None:
    """Atomically mint the PASS-only v4 row (S8). MUST be called inside
    the caller's ``with ledger.db`` block so the read model switch and
    the status receipt commit together. Idempotent on doc_hash — a
    replayed PASS for the same audited document reuses the row — unless
    it was minted by another projection version, which a new row
    supersedes."""
    from semantic_projection import (PROJECTION_VERSION,
                                      project_v2_doc_legacy,
                                      projection_current)
    from semantic_audit_rules import published_quantity_findings
    if published_quantity_findings(v2_doc):
        return None
    doc_hash = semantic_facts.doc_hash(v2_doc)
    existing = current_v4(ledger, mid, member["revision"])
    if existing is not None and projection_current(existing["meta"], doc_hash):
        return existing["artifact_id"]
    content = project_v2_doc_legacy(v2_doc)
    from inference_dependency_loss import source_binding, capture_tx, record_tx
    ledger.db.execute('UPDATE artifacts SET artifact_id=artifact_id WHERE 0')
    footprint = capture_tx(ledger.db, pid, mid, artifact_ids=[existing['artifact_id']] if existing else [])
    artifact_id = ledger.artifact_add_tx(
        KIND_V4, json.dumps(content, ensure_ascii=False,
                            allow_nan=False),
        project_id=pid, message_id=mid, model=semantic_transport.llm_model(),
        meta={VERSION_KEY: CURRENT_VERSION, "fingerprint": fp, "policy_fingerprint": policy,
              "inference_requests": semantic_transport.inference_requests(),
              "source_binding": source_binding(ledger.db, pid, mid),
              "schema": 2, "hash": member["revision"],
              "extract_version": ENGINE_VERSION,
              "engine_version": ENGINE_VERSION,
              "fact_source": "canonical",
              "doc_hash": doc_hash,
              "provider_provenance": _projection_provenance(ledger.db, pid, mid, fp, policy, member, v2_doc, content),
              "projection_version": PROJECTION_VERSION})
    record_tx(ledger.db, footprint, replacement_id=artifact_id)
    ledger.bump_inference_analysis_epoch_tx(pid)
    return artifact_id


# Rows re-projected per tick — the pass is a pure function of stored
# documents (no model call), but it still writes one artifact per row
# and must never crowd the shared run lock's deadline.
REPROJECT_LIMIT = 25


def reproject_doc(db, mid: int, meta: dict):
    """The audited v2 document a current projection/v4 row was rendered
    from, or ``(None, reason)``. Selected exactly the way the drain
    selects it (the newest ``semantic_facts_v2`` row of the generation's
    fingerprint) and accepted only when it is still the document the row
    binds (``doc_hash``), its coverage is complete, and the stored fact
    audit of that generation PASSed it (``fact_audit_verdict``)."""
    from semantic_audit import fact_audit_verdict
    from semantic_store import current_artifact
    fp, policy = meta.get("fingerprint"), meta.get("policy_fingerprint")
    doc_hash = meta.get("doc_hash")
    if not (isinstance(fp, str) and isinstance(policy, str)
            and isinstance(doc_hash, str)):
        return None, "unbound_meta"
    prev_v2 = current_artifact(db, KIND_FACTS_V2, mid, fp)
    doc = prev_v2["content"] if prev_v2 else None
    try:
        ok = doc is not None and semantic_facts.doc_hash(doc) == doc_hash
    except (KeyError, TypeError, ValueError):
        ok = False
    if not ok:
        return None, "doc_unavailable"
    if not isinstance(doc.get("coverage"), dict) \
            or doc["coverage"].get("status") != "complete":
        return None, "coverage_incomplete"
    from semantic_audit_rules import published_quantity_findings
    if published_quantity_findings(doc):
        return None, "quantity_unverified"
    if fact_audit_verdict(current_artifact(db, KIND_FACT_AUDIT, mid, fp, policy),
                          doc_hash) != "PASS":
        return None, "audit_not_pass"
    return doc, None


def reproject_stale(ledger, scfg: dict,
                    limit: int = REPROJECT_LIMIT) -> dict:
    """Bounded deterministic re-projection (no model call): supersede
    CURRENT ``canonical_projection`` / ``semantic_facts_v4`` rows whose
    ``meta.projection_version`` is missing or older than
    ``PROJECTION_VERSION`` with a row rendered by the current
    ``project_v2_doc_legacy`` from the same stored audited document.

    Only a row the read side would select right now is touched (the
    shared ``current_projection_id``/``current_v4_id`` predicates:
    hash-current, error-free, not invalidated, newest) on a message whose
    body is not deleted, so invalidated, superseded and non-PASS
    generations (which never have a v4 row) are never resurrected. The
    new row copies the old binding meta verbatim — fingerprint, policy,
    hash, doc_hash, engine/extract version — and only advances
    ``projection_version`` (plus a ``reprojected_from`` lineage id);
    readers pick it as the newest ``artifact_id`` and the drain's own
    reuse checks accept it. A row whose document cannot be re-derived
    safely is marked ``reproject_skipped`` (so it cannot starve the
    bound); an old-version row stays outside the current read model. Run it
    after ``invalidate_projections`` in the same tick."""
    from semantic_projection import PROJECTION_VERSION, project_v2_doc_legacy
    out = {"reprojected": 0, "skipped": 0, "skip_reasons": {}}
    # run_due first invalidates rows while fact_source is noncanonical,
    # hiding them from readers and this pass. On canonical return it
    # revives only current, PASS rows expired for that switch; this pass
    # then re-derives them from their own fingerprint/policy/doc_hash.
    if scfg.get("mode") == "off" or limit < 1:
        return out
    rows = ledger.db.execute(
        "SELECT a.artifact_id,a.kind,a.project_id,a.message_id,a.model,"
        "a.meta FROM artifacts a JOIN messages m "
        "ON m.message_id=a.message_id AND m.project_id=a.project_id "
        "WHERE a.kind IN (?,?) AND m.body_state IS NOT 'deleted' "
        "AND a.artifact_id=CASE WHEN a.kind=? "
        f"THEN {current_projection_id('m', require_version=False)} ELSE {current_v4_id('m', require_version=False)} END "
        # CASE, not AND: the subquery term above is evaluated last, so a
        # bare json_extract here would raise on a malformed meta row.
        "AND CASE WHEN json_valid(a.meta) AND json_type(a.meta)='object' "
        "THEN COALESCE(json_extract(a.meta,'$.projection_version'),0)<? "
        "AND COALESCE(json_extract(a.meta,'$.reproject_skipped'),0)<? END "
        "ORDER BY a.artifact_id LIMIT ?",
        (KIND_FACT_PROJ, KIND_V4, KIND_FACT_PROJ, PROJECTION_VERSION,
         PROJECTION_VERSION, limit)).fetchall()
    reinterpreted = {}
    for row in rows:
        meta = loads_dict(row["meta"])
        content, doc = None, None
        try:
            doc, reason = (reproject_doc(ledger.db, row["message_id"], meta)
                           if meta is not None
                           else (None, "metadata_unreadable"))
            if doc is not None:
                content = json.dumps(project_v2_doc_legacy(doc),
                                     ensure_ascii=False, allow_nan=False)
        except Exception:
            # a stored v2 doc of the wrong shape (KeyError/unhashable)
            # must be marked skipped, or it stays first in the ORDER BY
            # and blocks every later row forever
            reason = "projection_failed"
        with ledger.db:
            if content is None:
                ledger.db.execute(
                    "UPDATE artifacts SET meta=json_set(meta,"
                    "'$.reproject_skipped',?) WHERE artifact_id=?",
                    (PROJECTION_VERSION, row["artifact_id"]))
                out["skipped"] += 1
                out["skip_reasons"][reason] = \
                    out["skip_reasons"].get(reason, 0) + 1
                continue
            new_meta = dict(meta)
            new_meta.pop("reproject_skipped", None)
            new_meta["projection_version"] = PROJECTION_VERSION
            new_meta["reprojected_from"] = row["artifact_id"]
            import inference_dependency_loss as dependency_loss
            ledger.db.execute('UPDATE artifacts SET artifact_id=artifact_id WHERE 0')
            footprint = dependency_loss.capture_tx(ledger.db, row['project_id'], row['message_id'], artifact_ids=[row['artifact_id']])
            new_id = ledger.artifact_add_tx(
                row["kind"], content,
                project_id=row["project_id"],
                message_id=row["message_id"], model=row["model"] or "",
                meta=new_meta)
            dependency_loss.record_tx(ledger.db, footprint, replacement_id=new_id)
            ledger.bump_inference_analysis_epoch_tx(row['project_id'])
        out["reprojected"] += 1
        if doc is not None:
            reinterpreted.setdefault(
                (row["project_id"], row["message_id"]), (doc, meta))
    for (pid, mid), (doc, meta) in reinterpreted.items():
        _reinterpret_loops(ledger, scfg, pid, mid, doc, meta, out)
    used = _rebuild_hint_docs(ledger, scfg, limit - len(rows), out)
    _hold_upgraded_repairs(ledger, scfg, limit - len(rows) - used, out)
    return out


# A fact entry's provenance text; a non-object entry or non-text value
# reads as '' (same operand guard as mcs_queries.JSON_OBJECT_SQL).
_FACT_OBJECT = "CASE WHEN f.type='object' THEN f.value ELSE '{}' END"
_PROVENANCE = (f"CASE WHEN json_type({_FACT_OBJECT},'$.provenance')='text' "
               f"THEN json_extract({_FACT_OBJECT},'$.provenance') ELSE '' END")

_HELD_KINDS = (KIND_SUMMARY, KIND_AUDIT, KIND_COVERAGE, KIND_FACT_AUDIT,
               KIND_LOOP)


def _count(out: dict, key: str) -> None:
    out["skip_reasons"][key] = out["skip_reasons"].get(key, 0) + 1


def _member_bundle(ledger, pid: int, mid: int, fp):
    """(bundle, member) of the message's live thread, or (None, None)
    when the stored generation ``fp`` is no longer the live one."""
    from semantic_store import thread_bundle
    row = ledger.db.execute(
        "SELECT COALESCE(parent_id,message_id) r FROM messages "
        "WHERE project_id=? AND message_id=?", (pid, mid)).fetchone()
    bundle = thread_bundle(ledger.db, pid, row["r"]) if row else None
    if bundle is None or bundle["source_fingerprint"] != fp:
        return None, None
    member = next((m for m in bundle["members"] if m["message_id"] == mid), None)
    return (bundle, member) if member is not None else (None, None)


def _reinterpret_loops(ledger, scfg, pid, mid, doc, meta, out) -> None:
    """Loop candidates follow the current projection of the same audited
    document: items it no longer yields stop being current (no model)."""
    from semantic_projection import project_v2_facts
    if scfg.get("loop_mode", "off") == "off" \
            or meta.get("policy_fingerprint") != policy_fingerprint(scfg):
        return
    bundle, _ = _member_bundle(ledger, pid, mid, meta.get("fingerprint"))
    if bundle is None:
        return
    from semantic_loops import update_loops
    try:
        update_loops(ledger, pid, bundle, {mid: project_v2_facts(doc)}, None,
                     scfg, time.monotonic() + 30)
    except Exception:
        _count(out, "loop_reinterpret_failed")


def _hold_derivatives(ledger, pid: int, mid: int, fp: str,
                      reason: str) -> None:
    """Stop everything derived from a stored canonical document that is no
    longer trusted from being current: every projection of the message's
    generation, and the generation's summary/audit/coverage/fact audit and Loop
    candidates. Rows stay as history; a summary is also marked stale so
    the send gate holds any queued notice. Caller holds the transaction."""
    # Every publication of this message's generation, not only the one bound
    # to the held document: readers pick the newest non-invalidated row, so
    # an older document's row of the same generation would otherwise become
    # current again. Other generations, messages and patients stay as they are.
    ledger.db.execute('UPDATE artifacts SET artifact_id=artifact_id WHERE 0')
    adopted = ledger.db.execute(
        "SELECT 1 FROM artifacts WHERE project_id=? AND message_id=? "
        "AND kind IN (?,?) AND " + current_meta_pred("meta") +
        " AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.fingerprint')=? "
        "AND json_extract(meta,'$.invalidated') IS NOT 1 END LIMIT 1",
        (pid, mid, KIND_FACT_PROJ, KIND_V4, fp)).fetchone()
    import inference_dependency_loss as dependency_loss
    old_ids = [row[0] for row in ledger.db.execute(
        "SELECT artifact_id FROM artifacts WHERE project_id=? AND message_id=? AND kind IN (?,?) "
        "AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.fingerprint')=? "
        "AND json_extract(meta,'$.invalidated') IS NOT 1 END", (pid, mid, KIND_FACT_PROJ, KIND_V4, fp))]
    footprint = dependency_loss.capture_tx(ledger.db, pid, mid, artifact_ids=old_ids)
    ledger.db.execute(
        "UPDATE artifacts SET meta=json_set(meta,'$.invalidated',json('true'),"
        "'$.invalidated_reason',?) WHERE project_id=? AND message_id=? "
        "AND kind IN (?,?) AND CASE WHEN json_valid(meta) "
        "AND json_type(meta)='object' THEN json_extract(meta,'$.fingerprint')=? "
        "AND json_extract(meta,'$.invalidated') IS NOT 1 END",
        (reason, pid, mid, KIND_FACT_PROJ, KIND_V4, fp))
    if adopted:
        dependency_loss.record_tx(ledger.db, footprint)
        ledger.bump_inference_analysis_epoch_tx(pid)
    held = ("WHERE project_id=? AND message_id=? AND kind IN ({}) "
            "AND CASE WHEN json_valid(meta) AND json_type(meta)='object' "
            "THEN json_extract(meta,'$.fingerprint')=? "
            "AND json_extract(meta,'$.invalidated') IS NOT 1 END")
    # the summary first: its stale mark is what the send gate reads
    ledger.db.execute(
        "UPDATE artifacts SET meta=json_set(meta,'$.stale',json('true')) "
        + held.format("?"), (pid, mid, "semantic_summary", fp))
    ledger.db.execute(
        "UPDATE artifacts SET meta=json_set(meta,'$.invalidated',json('true'),"
        "'$.invalidated_reason',?) " + held.format(",".join("?" * len(_HELD_KINDS))),
        (reason, pid, mid, *_HELD_KINDS, fp))


def _seed_rebuild(ledger, scfg, pid: int, mid: int, meta: dict):
    """Queue one notification-free re-run of the message's thread unless
    the generation is parked/failed (no new retry budget) or queued.
    Runs inside the caller's transaction."""
    if meta.get("needs_review"):
        return "needs_review"
    if meta.get("repaired"):
        # re-running would re-audit the unrepaired base under a spent
        # repair: the held thread waits for an explicit manual retry
        return "repaired"
    scope = scfg.get("project_ids")
    if scope is not None and pid not in scope:
        return "out_of_scope"
    if not primary_verdicts_consumed(scfg):
        # the reprocess pass seeds the thread once a reader is enabled again
        return "unconsumed"
    row = ledger.db.execute(
        "SELECT COALESCE(parent_id,message_id) r FROM messages "
        "WHERE project_id=? AND message_id=?", (pid, mid)).fetchone()
    state = ledger.job_state(JOB_KIND, pid, row["r"]) if row else None
    if state in ("failed", "pending"):
        return f"job_{state}"
    ledger.semantic_seed_tx(pid, [mid], {"source": "hint_rebuild",
                                          "notification_free": True})
    return None


def _rebuild_hint_docs(ledger, scfg: dict, limit: int, out: dict) -> int:
    """Bounded pass over current semantic_facts_v2 documents whose hint
    merge predates the evidence-span rule (``FACTS_V2_BUILD``).

    Each is re-derived from its cached chunks with no model/Jev call and
    marked once (``hint_rebuild``) so it never re-enters the pass:
    ``same`` keeps every derived row as is; ``replaced`` stores the new
    document and holds the old one's derivatives; ``skipped:<reason>``
    (unrebuildable) holds them too. A rebuilt or unrebuildable thread is
    re-queued at most once, never when failed/parked/repaired. Only for
    ``fact_source=canonical``, where the document feeds every consumer."""
    from semantic_extraction import FACTS_V2_BUILD, rebuild_facts_v2_cached
    from semantic_facts import ContractError, validate_facts_doc
    stats = {"same": 0, "replaced": 0, "skipped": 0, "history": 0, "seeded": 0}
    # shadow/legacy summaries and Loops come from legacy facts, not from
    # this document: holding them by fingerprint would touch unrelated rows
    if limit < 1 or scfg.get("fact_source") != "canonical":
        return 0
    rows = ledger.db.execute(
        "SELECT a.artifact_id,a.project_id,a.message_id,a.model,a.content,"
        "a.meta FROM artifacts a JOIN messages m "
        "ON m.message_id=a.message_id AND m.project_id=a.project_id "
        "WHERE a.kind=? AND m.body_state IS NOT 'deleted' "
        "AND a.artifact_id=(SELECT MAX(b.artifact_id) FROM artifacts b "
        "WHERE b.kind=a.kind AND b.message_id=a.message_id) "
        # nested CASE: every JSON operand is proven parseable before it is
        # read, whatever order SQLite evaluates AND terms in
        "AND CASE WHEN json_valid(a.meta) AND json_valid(a.content) THEN "
        "CASE WHEN json_type(a.meta)='object' "
        "AND json_type(a.content,'$.facts')='array' "
        "THEN json_extract(a.meta,'$.build') IS NULL "
        "AND json_extract(a.meta,'$.hint_rebuild') IS NULL "
        f"AND EXISTS(SELECT 1 FROM json_each(a.content,'$.facts') f "
        f"WHERE instr({_PROVENANCE},'extract_v1')>0 "
        f"AND instr({_PROVENANCE},'+')>0) END END "
        "ORDER BY a.artifact_id LIMIT ?", (KIND_FACTS_V2, limit)).fetchall()

    def mark(row, value):
        ledger.db.execute(
            "UPDATE artifacts SET meta=json_set(meta,'$.hint_rebuild',?) "
            "WHERE artifact_id=?", (value, row["artifact_id"]))

    for row in rows:
        pid, mid = row["project_id"], row["message_id"]
        meta, doc = loads_dict(row["meta"]) or {}, loads_dict(row["content"])
        fp = meta.get("fingerprint")
        new, reason = None, None
        try:
            _, member = _member_bundle(ledger, pid, mid, fp)
            if member is None:
                reason = "history"   # not the live generation: never reused
            elif meta.get("repaired"):
                reason = "repaired"  # cannot be re-derived from cached chunks
            else:
                old = json.dumps(validate_facts_doc(doc), sort_keys=True)
                producer = {}
                new, reason = rebuild_facts_v2_cached(member, ledger.db, fp, pid,
                                                      doc, meta, producer_out=producer)
                if new is not None and old == json.dumps(
                        validate_facts_doc(new), sort_keys=True):
                    new, reason = None, "same"
        except (ContractError, KeyError, TypeError, ValueError):
            new, reason = None, "document_invalid"
        except Exception:
            # anything else still marks the row, or it would stay first in
            # the ORDER BY and block every later document every tick
            new, reason = None, "rebuild_failed"
        if reason in ("history", "same"):
            with ledger.db:
                if reason == "same":
                    ledger.db.execute(
                        "UPDATE artifacts SET meta=json_set(meta,'$.build',?) "
                        "WHERE artifact_id=?", (FACTS_V2_BUILD, row["artifact_id"]))
                mark(row, reason)
            stats[reason] += 1
            continue
        # The new document, the mark, the hold and the re-queue commit
        # together. Loop candidates are re-derived by the drain once the
        # rebuilt document passes its audit, never from an unaudited one.
        try:
            with ledger.db:
                if new is not None:
                    new_meta = {k: v for k, v in meta.items()
                                if k != "hint_rebuild"}
                    if isinstance(new_meta.get("provider_provenance"), dict):
                        new_meta["provider_provenance"] = {
                            **new_meta["provider_provenance"],
                            "providers": producer.get("providers", []),
                            "complete": producer.get("complete") is True,
                            "result_hash": payload_hash(new),
                            "source_fingerprint": fp,
                            "policy_fingerprint": meta.get("policy_fingerprint"),
                            "target_revision": member["revision"],
                        }
                    new_meta.update(
                        build=FACTS_V2_BUILD, rebuilt_from=row["artifact_id"],
                        coverage_status=new["coverage"]["status"],
                        facts=len(new["facts"]),
                        open_obligations=len(new["coverage"]["open_obligation_ids"]))
                    ledger.artifact_add_tx(
                        KIND_FACTS_V2, json.dumps(new, ensure_ascii=False,
                                                  allow_nan=False),
                        project_id=pid, message_id=mid,
                        model=row["model"] or "", meta=new_meta)
                    mark(row, "replaced")
                else:
                    mark(row, f"skipped:{reason}")
                _hold_derivatives(ledger, pid, mid, fp, "hint_rebuild")
                held = _seed_rebuild(ledger, scfg, pid, mid, meta)
        except Exception:
            # nothing above is half-applied; still hold the old document's
            # derivatives and mark it so it cannot block later rows
            new, reason, held = None, "write_failed", "write_failed"
            with ledger.db:
                mark(row, "skipped:write_failed")
                _hold_derivatives(ledger, pid, mid, fp, "hint_rebuild")
        if new is not None:
            stats["replaced"] += 1
        else:
            stats["skipped"] += 1
            _count(out, f"hint_rebuild:{reason}")
        if held is None:
            stats["seeded"] += 1
        else:
            _count(out, f"hint_rebuild_seed:{held}")
    if any(stats.values()):
        # reported only when the pass did something: an idle tick keeps
        # the reproject result unchanged
        out["hint_rebuild"] = stats
    return len(rows)


def _upgraded_obligations(ledger, row, meta, doc) -> tuple[str, list]:
    """Prove which obligations a pre-fix repair turned from an adjudicated
    absence into coverage: ``("held", ids)``, ``("clear", [])`` or
    ``("unproven:<why>", [])``. The proof is the generation's completed
    repair receipt and the stored pre-repair document it names, both
    earlier than the repaired document; both documents must satisfy the
    canonical contract and bind this message, revision and generation.
    Anything missing, invalid or ambiguous is never asserted — a broken
    candidate is never skipped in favour of another one."""
    from semantic_facts import ContractError, validate_facts_doc
    fp, mid, rid = meta.get("fingerprint"), row["message_id"], row["artifact_id"]

    def bound(candidate):
        """The contract-normalised document when it binds this generation."""
        clean = validate_facts_doc(candidate)
        source = clean["source"]
        if source["message_id"] != str(mid) or source["source_fingerprint"] != fp:
            raise ContractError("contract:repair_proof_unbound")
        return clean

    try:
        repaired = bound(doc)
    except (ContractError, KeyError, TypeError, ValueError):
        return ("unproven:repaired_document", [])
    hashes = set()
    for r in ledger.db.execute(
            "SELECT content,meta FROM artifacts WHERE kind=? AND message_id=? "
            "AND project_id=? AND artifact_id<?",
            (KIND_FACT_REPAIR, mid, row["project_id"], rid)):
        rmeta, content = loads_dict(r["meta"]), loads_dict(r["content"])
        if rmeta and rmeta.get("fingerprint") == fp and content \
                and content.get("repaired") is True:
            hashes.add(rmeta.get("doc_hash"))
    if len(hashes) != 1 or not isinstance(next(iter(hashes)), str):
        return ("unproven:receipt", [])
    base_hash = hashes.pop()
    bases = []
    for r in ledger.db.execute(
            "SELECT content,meta FROM artifacts WHERE kind=? AND message_id=? "
            "AND project_id=? AND artifact_id<?",
            (KIND_FACTS_V2, mid, row["project_id"], rid)):
        bmeta, base = loads_dict(r["meta"]), loads_dict(r["content"])
        if not bmeta or bmeta.get("fingerprint") != fp or bmeta.get("repaired"):
            continue
        try:
            if semantic_facts.doc_hash(base) != base_hash:
                continue
        except (KeyError, TypeError):
            continue
        try:
            clean = bound(base)
        except (ContractError, KeyError, TypeError, ValueError):
            return ("unproven:base_document", [])
        if (clean["source"]["revision"], clean["source"]["content_hash"]) != \
                (repaired["source"]["revision"], repaired["source"]["content_hash"]):
            return ("unproven:base_document", [])
        bases.append({o["obligation_id"]: o["status"] for o in clean["obligations"]})
    if not bases or any(b != bases[0] for b in bases):
        return ("unproven:base_document", [])
    upgraded = [o["obligation_id"] for o in repaired["obligations"]
                if o["status"] == "covered"
                and bases[0].get(o["obligation_id"]) == "explicit_no_fact"]
    return ("held", upgraded) if upgraded else ("clear", [])


def _hold_upgraded_repairs(ledger, scfg: dict, limit: int, out: dict) -> None:
    """Bounded check of current repaired canonical documents stored before
    a repair stopped turning an adjudicated absence into coverage.

    Each is checked once (``repair_checked``). A proven upgrade holds the
    generation exactly like an unrebuildable hint document — derivatives
    stop being current and the document is never reused, with no model or
    Jev call, no re-queue and no new repair; it waits for a manual retry.
    A plain repaired document, or one whose proof is missing or
    contradictory, is left as it is."""
    if limit < 1 or scfg.get("fact_source") != "canonical":
        return
    rows = ledger.db.execute(
        "SELECT a.artifact_id,a.project_id,a.message_id,a.content,a.meta "
        "FROM artifacts a JOIN messages m "
        "ON m.message_id=a.message_id AND m.project_id=a.project_id "
        "WHERE a.kind=? AND m.body_state IS NOT 'deleted' "
        "AND a.artifact_id=(SELECT MAX(b.artifact_id) FROM artifacts b "
        "WHERE b.kind=a.kind AND b.message_id=a.message_id) "
        "AND CASE WHEN json_valid(a.meta) THEN CASE WHEN json_type(a.meta)='object' "
        "THEN json_extract(a.meta,'$.repaired') IS 1 "
        "AND json_extract(a.meta,'$.repair_checked') IS NULL "
        "AND json_extract(a.meta,'$.hint_rebuild') IS NULL END END "
        "ORDER BY a.artifact_id LIMIT ?", (KIND_FACTS_V2, limit)).fetchall()
    for row in rows:
        meta, doc = loads_dict(row["meta"]) or {}, loads_dict(row["content"]) or {}
        try:
            verdict, _ = _upgraded_obligations(ledger, row, meta, doc)
        except Exception:
            verdict = "unproven:check_failed"
        with ledger.db:
            ledger.db.execute(
                "UPDATE artifacts SET meta=json_set(meta,'$.repair_checked',?) "
                "WHERE artifact_id=?", (verdict, row["artifact_id"]))
            if verdict == "held":
                # the drain refuses a skipped document: never reused again
                ledger.db.execute(
                    "UPDATE artifacts SET meta=json_set(meta,'$.hint_rebuild',"
                    "'skipped:repair_absence') WHERE artifact_id=?",
                    (row["artifact_id"],))
                _hold_derivatives(ledger, row["project_id"], row["message_id"],
                                  meta.get("fingerprint"), "repair_absence")
        _count(out, f"repair_absence:{verdict}")


def diagnostic(ledger, pid: int, mid: int, fp: str, policy: str,
               status: str, findings: list, doc_hash=None,
               tx: bool = False) -> None:
    """Record an outcome as a diagnostic receipt — the separate kind
    guarantees no extraction reader can ever select it as current content.
    Idempotent per (fp, status, doc_hash): a
    retried drain must not stack identical rows. ``tx=True`` inside a
    caller-held ``with ledger.db`` block."""
    from semantic_store import current_artifact
    prev = current_artifact(ledger.db, KIND_V4_DIAG, mid, fp, policy)
    if prev is not None \
            and prev["content"].get("status") == status \
            and prev["content"].get("doc_hash") == doc_hash \
            and prev["content"].get("findings") == findings:
        return
    add = ledger.artifact_add_tx if tx else ledger.artifact_add
    add(
        KIND_V4_DIAG,
        json.dumps({"status": status, "findings": findings,
                    "target_message_id": mid, "doc_hash": doc_hash},
                   ensure_ascii=False, allow_nan=False),
        project_id=pid, message_id=mid,
        meta={VERSION_KEY: CURRENT_VERSION, "fingerprint": fp, "policy_fingerprint": policy,
              "inference_requests": semantic_transport.inference_requests(),
              "engine_version": ENGINE_VERSION, "audit_status": status,
              "diagnostic": True})


_INVALIDATE_PAGE = 500   # artifacts (with meta) read per page; decisions commit once


@semantic_transport.with_local_model_scope
def invalidate_projections(db, scfg: dict) -> int:
    """Persist source/policy expiry for readers of the published snapshot."""
    from semantic_projection import projection_transition
    policy = policy_fingerprint(scfg)
    off = scfg.get("mode") == "off"
    enabled = not off and scfg.get("fact_source") == "canonical"
    def candidate_from(kind_column):
        return f"""
      FROM artifacts a LEFT JOIN messages m ON m.message_id=a.message_id
      WHERE {kind_column} IN ('canonical_projection','semantic_facts_v4')
        AND CASE WHEN json_valid(a.meta) AND json_type(a.meta)='object' THEN
             COALESCE(json_extract(a.meta,'$.invalidated'),0)=0
             OR (? AND json_extract(a.meta,'$.invalidated')=1
                 AND json_extract(a.meta,'$.invalidated_reason')='fact_source')
             END"""
    # Paging pins the rowid range with a unary ``+`` (see below); the one-row
    # pre-check has no such range, so it keeps the plain kind for the kind index.
    candidate = candidate_from("+a.kind")
    # These projection kinds are absent in installations that have not used
    # them yet. Do not walk every artifact rowid in that common case.
    if db.execute(
            "SELECT 1 FROM artifacts WHERE kind IN ('canonical_projection','semantic_facts_v4') LIMIT 1"
    ).fetchone() is None:
        return 0
    current_ids = set()
    if enabled and db.execute(
            "SELECT 1" + candidate_from("a.kind")
            + " AND json_extract(a.meta,'$.invalidated')=1 LIMIT 1",
            (True,)).fetchone():
        from mcs_queries import current_projection_id, current_v4_id
        # Evaluate the normal reader predicates against a prospective snapshot,
        # without exposing any row before source/policy and PASS checks succeed.
        # Taken once before the scan; every page decides against it.
        current_ids = {r[0] for r in db.execute(f"""
          WITH artifacts AS (
            SELECT artifact_id,kind,project_id,message_id,content,
                   CASE WHEN json_valid(meta) THEN
                     CASE WHEN json_extract(meta,'$.invalidated')=1
                           AND json_extract(meta,'$.invalidated_reason')='fact_source'
                          THEN json_remove(meta,'$.invalidated')
                          ELSE meta END
                     ELSE meta END AS meta
            FROM main.artifacts
            WHERE kind IN ('canonical_projection','semantic_facts_v4')
          )
          SELECT a.artifact_id FROM artifacts a JOIN messages m
            ON m.message_id=a.message_id AND m.project_id=a.project_id
          WHERE m.body_state IS NOT 'deleted'
            AND a.artifact_id=CASE WHEN a.kind='canonical_projection'
                THEN {current_projection_id(require_version=False)} ELSE {current_v4_id(require_version=False)} END
        """)}
    # Rows are fixed at scan start (upper bound) like the former single read;
    # a projection published during the scan waits for the next one.  The
    # unary ``+`` keeps the planner on the rowid range: the kind index would
    # re-evaluate the JSON predicate for every remaining row on each page.
    upper = db.execute("SELECT MAX(artifact_id) FROM artifacts").fetchone()[0] or 0
    bundles = {}
    generation_cache = {}
    expired, revived, expiring_rows, adopted_projects = [], [], [], set()
    cursor = 0
    while True:
        rows = db.execute(
            "SELECT a.artifact_id,a.project_id,a.meta,m.parent_id,a.message_id" + candidate
            + " AND a.artifact_id>? AND a.artifact_id<=? ORDER BY a.artifact_id LIMIT ?",
            (enabled or off, cursor, upper, _INVALIDATE_PAGE)).fetchall()
        if not rows:
            break
        cursor = rows[-1]["artifact_id"]
        for row in rows:
            meta = loads_dict(row["meta"])
            key = (row["project_id"], row["parent_id"] or row["message_id"])
            source_fingerprint = None
            revivable = False
            # These predicates bound source/document I/O only; the pure projection
            # contract below owns the actual keep/expire/revive decision.
            input_matches = False
            if enabled and meta is not None and meta.get("policy_fingerprint") == policy:
                if key not in bundles:
                    bundle = semantic_store.thread_bundle(db, *key)
                    bundles[key] = (bundle["source_fingerprint"],
                                    semantic_store.semantic_input_generation_from_members(
                                        bundle["members"])) if bundle else (None, None)
                source_fingerprint, current_generation = bundles[key]
                if source_fingerprint is not None:
                    input_matches = (
                        meta.get("fingerprint") == source_fingerprint
                        or semantic_store.stored_input_generation_matches(
                            db, row["project_id"], current_generation, meta.get("fingerprint"),
                            root_id=key[1], cache=generation_cache))
                if (source_fingerprint is not None and input_matches
                        and meta.get("invalidated")
                        and row["artifact_id"] in current_ids):
                    doc, _ = reproject_doc(db, row["message_id"], meta)
                    revivable = doc is not None
            action, reason = projection_transition(meta, off=off, enabled=enabled,
                policy=policy, source_fingerprint=source_fingerprint, revivable=revivable,
                input_matches=input_matches)
            if action == "keep":
                continue
            if action == "revive":
                revived.append((row["artifact_id"],))
            else:
                expired.append((reason, row["artifact_id"]))
                expiring_rows.append((row["project_id"], row["message_id"], row["artifact_id"]))
            if is_current(meta):
                adopted_projects.add(row['project_id'])
    if expired or revived:
        # One commit, as before paging: a thread's revive/expire pair and its
        # project's epoch bump stay atomic for readers of the snapshot.
        _write_projection_transitions(db, expiring_rows, expired, revived, adopted_projects)
    return len(expired)


def _write_projection_transitions(db, expiring_rows, expired, revived, adopted_projects) -> None:
    with db:
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        import inference_dependency_loss as dependency_loss
        footprints = [dependency_loss.capture_tx(db, pid, mid, artifact_ids=[aid])
                      for pid, mid, aid in expiring_rows]
        db.executemany(
            "UPDATE artifacts SET meta=json_set(meta,'$.invalidated',json('true'),"
            "'$.invalidated_reason',?) "
            "WHERE artifact_id=?", expired)
        db.executemany(
            "UPDATE artifacts SET meta=json_remove(meta,'$.invalidated',"
            "'$.invalidated_reason') WHERE artifact_id=?", revived)
        for footprint in footprints:
            dependency_loss.record_tx(db, footprint)
        from ledger import bump_inference_analysis_epoch_tx
        for pid in adopted_projects:
            bump_inference_analysis_epoch_tx(db, pid)


def publish_fact_projection(ledger, member, pid, mid, fp, policy,
                               v2_doc, doc_hash) -> None:
    """Publish (or reuse) the legacy-shaped projection of an audited doc."""
    # T12: audited canonical docs also publish a legacy-shaped
    # projection so the read side (stats/queries/rollup/signals)
    # keeps working during migration — the artifact carries the
    # message hash so "current" predicates bind it like an
    # extract_llm row.
    # audited is only set by a break right after doc_hash was taken
    # for this v2_doc, so doc_hash is the audited document's hash
    from semantic_store import current_artifact
    from semantic_projection import (PROJECTION_VERSION,
                                     project_v2_doc_legacy,
                                     projection_current)
    prev_proj = current_artifact(ledger.db, KIND_FACT_PROJ, mid, fp, policy)
    # a row minted by an older projection version (or from another
    # audited document) is stale — supersede it with a fresh row
    if prev_proj is None \
            or not projection_current(prev_proj["meta"], doc_hash):
        record_stage(ledger, pid, mid, fp, policy,
                        "s5_projection", "done",
                        doc_hash=doc_hash)
        with ledger.db:
            from inference_dependency_loss import source_binding, capture_tx, record_tx
            ledger.db.execute('UPDATE artifacts SET artifact_id=artifact_id WHERE 0')
            prior_ids = [row[0] for row in ledger.db.execute(
                'SELECT artifact_id FROM artifacts WHERE kind=? AND project_id=? AND message_id=? AND '
                + current_meta_pred('meta') + " AND CASE WHEN json_valid(meta) THEN "
                "json_extract(meta,'$.fingerprint')=? AND json_extract(meta,'$.policy_fingerprint')=? "
                "AND json_extract(meta,'$.invalidated') IS NOT 1 END ORDER BY artifact_id DESC LIMIT 1",
                (KIND_FACT_PROJ, pid, mid, fp, policy))] if prev_proj else []
            footprint = capture_tx(ledger.db, pid, mid, artifact_ids=prior_ids)
            content = project_v2_doc_legacy(v2_doc)
            new_id = ledger.artifact_add_tx(
                KIND_FACT_PROJ,
                json.dumps(content, ensure_ascii=False, allow_nan=False),
                project_id=pid, message_id=mid,
                model=semantic_transport.llm_model(),
                meta={VERSION_KEY: CURRENT_VERSION, "fingerprint": fp,
                      "policy_fingerprint": policy,
                      "source_binding": source_binding(ledger.db, pid, mid),
                      "schema": SCHEMA_VERSION,
                      "hash": member["revision"],
                      "doc_hash": doc_hash,
                      "provider_provenance": _projection_provenance(ledger.db, pid, mid, fp, policy, member, v2_doc, content),
                      "projection_version": PROJECTION_VERSION})
            record_tx(ledger.db, footprint, replacement_id=new_id)
            ledger.bump_inference_analysis_epoch_tx(pid)
    else:
        record_stage(ledger, pid, mid, fp, policy,
                        "s5_projection", "reused",
                        doc_hash=doc_hash)


def _publish_skipped(ledger, pid, mid, fp, policy, member, doc):
    """Store a separately typed, fully bound non-Jev read model."""
    from semantic_audit import fact_audit_verdict, optional_fact_audit
    from semantic_projection import PROJECTION_VERSION, project_v2_doc_legacy
    from inference_dependency_loss import source_binding, capture_tx, record_tx

    def latest(kind):
        row = ledger.db.execute("SELECT artifact_id,content,meta FROM artifacts WHERE kind=? "
                                "AND project_id=? AND message_id=? ORDER BY artifact_id DESC LIMIT 1",
                                (kind, pid, mid)).fetchone()
        if row is None:
            return None
        try:
            content, meta = strict_json(row["content"]), strict_json(row["meta"])
        except (ValueError, TypeError, UnicodeError, RecursionError):
            return None
        if (not isinstance(content, dict) or not isinstance(meta, dict) or not is_current(meta)
                or meta.get("fingerprint") != fp or meta.get("policy_fingerprint") != policy
                or meta.get("invalidated")):
            return None
        return {"id": row["artifact_id"], "content": content, "meta": meta}

    facts, fact_audit, summary, audit = (latest(kind) for kind in
        (KIND_FACTS_V2, KIND_FACT_AUDIT, KIND_SUMMARY, KIND_AUDIT))
    if not all((facts, fact_audit, summary, audit)):
        return None
    doc_hash = semantic_facts.doc_hash(doc)
    document_hash = payload_hash(doc)
    if payload_hash(facts["content"]) != document_hash:
        return None
    reason = audit["meta"].get("jev_skip_reason")
    if (audit["content"].get("status") != "SKIPPED" or audit["meta"].get("audit_status") != "SKIPPED"
            or audit["meta"].get("jev_evaluated") is not False or audit["meta"].get("code_checks") != "passed"
            or summary["meta"].get("audit_status") != "SKIPPED"
            or summary["meta"].get("jev_skip_reason") != reason
            or summary["meta"].get("jev_evaluated") is not False
            or summary["meta"].get("code_checks") != "passed"
            or audit["meta"].get("summary_hash") != payload_hash(summary["content"])
            or summary["meta"].get("summary_hash") != payload_hash(summary["content"])
            or summary["meta"].get("target_revision") != member["revision"]):
        return None
    fact_content, fact_meta = fact_audit["content"], fact_audit["meta"]
    if fact_content.get("status") == "SKIPPED":
        if (fact_meta.get("doc_hash") != doc_hash or fact_content.get("document_hash") != document_hash
                or fact_content.get("jev_skip_reason") != reason or fact_content.get("code_checks") != "passed"
                or optional_fact_audit(doc, member, fp, reason, fact_content)["status"] != "SKIPPED"):
            return None
    elif fact_audit_verdict({"meta": fact_meta, "content": fact_content}, doc_hash) != "PASS":
        return None
    content = project_v2_doc_legacy(doc)
    meta = {VERSION_KEY: CURRENT_VERSION, "fingerprint": fp, "policy_fingerprint": policy,
            "source_binding": source_binding(ledger.db, pid, mid), "hash": member["revision"],
            "doc_hash": doc_hash, "document_hash": document_hash, "engine_version": ENGINE_VERSION,
            "projection_version": PROJECTION_VERSION, "audit_status": "SKIPPED", "jev_evaluated": False,
            "jev_skip_reason": reason, "code_checks": "passed", "fact_artifact_id": facts["id"],
            "fact_audit_artifact_id": fact_audit["id"], "summary_artifact_id": summary["id"],
            "audit_artifact_id": audit["id"], "inference_requests": facts["meta"].get("inference_requests"),
            "provider_provenance": _projection_provenance(ledger.db, pid, mid, fp, policy, member, doc, content)}
    prior = latest(KIND_V4_SKIPPED)
    if prior is not None and prior["content"] == content and prior["meta"] == meta:
        return prior["id"]
    footprint = capture_tx(ledger.db, pid, mid, artifact_ids=[prior["id"]] if prior else [])
    artifact_id = ledger.artifact_add_tx(KIND_V4_SKIPPED, json.dumps(content, ensure_ascii=False, allow_nan=False),
                                         project_id=pid, message_id=mid, meta=meta)
    record_tx(ledger.db, footprint, replacement_id=artifact_id)
    ledger.bump_inference_analysis_epoch_tx(pid)
    return artifact_id


def current_skipped(db, pid, mid, fp, policy, member):
    """Read the distinct skipped projection only while all receipts still bind."""
    from semantic_audit import fact_audit_verdict, optional_fact_audit
    from semantic_projection import PROJECTION_VERSION, project_v2_doc_legacy
    from semantic_send_gate import skipped_summary_current
    from inference_dependency_loss import source_binding

    def latest(kind):
        row = db.execute("SELECT artifact_id,content,meta FROM artifacts WHERE kind=? "
                         "AND project_id=? AND message_id=? ORDER BY artifact_id DESC LIMIT 1",
                         (kind, pid, mid)).fetchone()
        if row is None:
            return None
        try:
            content, meta = strict_json(row["content"]), strict_json(row["meta"])
        except (ValueError, TypeError, UnicodeError, RecursionError):
            return None
        if (not isinstance(content, dict) or not isinstance(meta, dict) or not is_current(meta)
                or meta.get("fingerprint") != fp or meta.get("policy_fingerprint") != policy
                or meta.get("invalidated")):
            return None
        return {"id": row["artifact_id"], "content": content, "meta": meta}

    try:
        skipped, facts, fact_audit, summary, audit = (latest(kind) for kind in
            (KIND_V4_SKIPPED, KIND_FACTS_V2, KIND_FACT_AUDIT, KIND_SUMMARY, KIND_AUDIT))
        if not all((skipped, facts, fact_audit, summary, audit)):
            return None
        meta, doc = skipped["meta"], facts["content"]
        reason = meta.get("jev_skip_reason")
        document_hash, doc_hash = payload_hash(doc), semantic_facts.doc_hash(doc)
        if (meta.get("audit_status") != "SKIPPED" or meta.get("jev_evaluated") is not False
                or meta.get("code_checks") != "passed" or meta.get("hash") != member["revision"]
                or meta.get("engine_version") != ENGINE_VERSION or meta.get("projection_version") != PROJECTION_VERSION
                or meta.get("source_binding") != source_binding(db, pid, mid)
                or meta.get("document_hash") != document_hash or meta.get("doc_hash") != doc_hash
                or meta.get("fact_artifact_id") != facts["id"] or meta.get("fact_audit_artifact_id") != fact_audit["id"]
                or meta.get("summary_artifact_id") != summary["id"] or meta.get("audit_artifact_id") != audit["id"]
                or skipped["content"] != project_v2_doc_legacy(doc)
                or not skipped_summary_current(db, pid, mid, fp, policy, member["revision"],
                                               summary["meta"].get("publication_mode"))
                or audit["meta"].get("jev_skip_reason") != reason):
            return None
        fact_content, fact_meta = fact_audit["content"], fact_audit["meta"]
        if fact_content.get("status") == "SKIPPED":
            if (fact_meta.get("doc_hash") != doc_hash or fact_content.get("document_hash") != document_hash
                    or fact_content.get("jev_skip_reason") != reason or fact_content.get("code_checks") != "passed"
                    or optional_fact_audit(doc, member, fp, reason, fact_content)["status"] != "SKIPPED"):
                return None
        elif fact_audit_verdict({"meta": fact_meta, "content": fact_content}, doc_hash) != "PASS":
            return None
        return skipped
    except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
        return None


def target_doc(db, mid: int, fp: str, v2_docs_by_target: dict):
    """The canonical fact document a target's outcome is published with."""
    from semantic_store import current_artifact
    doc = v2_docs_by_target.get(mid)
    if doc is None:
        prev_v2 = current_artifact(db, KIND_FACTS_V2, mid, fp)
        # never publish from a document the hint rebuild could not re-derive
        doc = prev_v2["content"] if prev_v2 and prev_v2["meta"].get(
            "hint_rebuild") in (None, "same") else None
    return doc


def published_doc_hash(db, mid: int, fp: str, policy: str):
    """``(found, doc_hash)`` of the latest S8 receipt: the fact document the
    target's latest outcome was published (and its summary rendered) with."""
    meta_doc = json_object_or_null("meta")
    row = db.execute(
        "SELECT content FROM artifacts WHERE kind=? AND message_id=? "
        f"AND {current_meta_pred('meta')} "
        f"AND json_extract({meta_doc},'$.stage')='s8_publish' "
        f"AND json_extract({meta_doc},'$.fingerprint')=? "
        f"AND json_extract({meta_doc},'$.policy_fingerprint')=? "
        "ORDER BY artifact_id DESC LIMIT 1", (KIND_V4_STAGE, mid, fp, policy)).fetchone()
    content = loads_dict(row["content"]) if row is not None else None
    return (False, None) if content is None else (True, content.get("doc_hash"))


def publish_target_tx(ledger, pid: int, mid: int, fp: str, policy: str,
                members: dict, v2_docs_by_target: dict,
                final_status: str, findings: list,
                fact_source: str) -> None:
    """T18 S8 — called INSIDE the caller's ``with ledger.db`` so the
    read-model switch (or its diagnostic) commits atomically with the
    status receipt. For canonical facts, an all-PASS chain mints the
    ``semantic_facts_v4`` read model. Eligible fully-bound SKIPPED results
    mint ``semantic_facts_v4_skipped``; other outcomes leave a
    ``v4_diagnostic`` receipt that no extraction reader can select."""
    if fact_source != "canonical":
        return
    doc = target_doc(ledger.db, mid, fp, v2_docs_by_target)
    doc_hash = semantic_facts.doc_hash(doc) if doc else None
    if final_status == "SKIPPED" and doc is not None:
        vid = _publish_skipped(ledger, pid, mid, fp, policy, members[mid], doc)
        if vid is not None:
            record_stage(ledger, pid, mid, fp, policy, "s8_publish", "SKIPPED", tx=True,
                         artifact_id=vid, doc_hash=doc_hash)
            return
    if final_status == "PASS" and doc is not None:
        vid = publish(ledger, pid, mid, fp, policy,
                         members[mid], doc)
        record_stage(ledger, pid, mid, fp, policy, "s8_publish",
                        "PASS", tx=True, artifact_id=vid,
                        doc_hash=doc_hash)
    else:
        diagnostic(ledger, pid, mid, fp, policy, final_status,
                      findings, doc_hash=doc_hash, tx=True)
        record_stage(ledger, pid, mid, fp, policy, "s8_publish",
                        final_status, tx=True, doc_hash=doc_hash)

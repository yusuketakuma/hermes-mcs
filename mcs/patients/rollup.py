#!/usr/bin/env python3
"""MCS patient rollup — one current artifact per patient and inference generation.

Aggregates extract_v1 + extract_llm artifacts + raw message metadata into
kind='patient_rollup' (same-generation rows are replaced; previous inference
generations remain comparison history):

  last_activity, msg counts, latest vitals (with date), a rule-extracted
  med period candidate, meds seen recently, recent symptoms, open requests
  (unanswered-looking), next planned visit, top senders, and message ids the
  server has not refreshed lately (not evidence of deletion).

Deterministic — no LLM needed for the aggregation itself. A 'summary' line
is taken from the newest extract_llm artifact when present.

Usage: python3 rollup.py [--project <id>]   (--all is accepted; same as no --project)
Called by run_check for patients that received new messages this tick.
"""
import argparse as argparse
import copy as copy
from datetime import date as date
import hashlib as hashlib
import json as json
import math as math
import os as os
import sqlite3 as sqlite3
import sys as sys
import time as time

# flat-import bootstrap: put mcs/ root on sys.path, then _mcs_path
# registers every module dir (any depth) as an import root
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
import _mcs_path as _mcs_path  # noqa: F401
from ledger import Ledger as Ledger
import clinical_scope as clinical_scope
from clinical_values import VITAL_PATTERNS as VITAL_PATTERNS, patient_item_scope as patient_item_scope, patient_current_vitals as patient_current_vitals, vital_match_values as vital_match_values
from clinical_medication_text import fold_surface as fold_surface
from clinical_labs import lab_analyte as lab_analyte, lab_candidate as lab_candidate
from clinical_dates import written_day as written_day
import patient_context as patient_context
import inference_version as inference
import initial_import_state as initial_import_state
import history_walk as history_walk
from patient_context import context_items as context_items, extract_context as extract_context, merged_context as merged_context
from mcs_queries import decode_current_extractions as decode_current_extractions, EXTRACTION_KINDS_SQL as EXTRACTION_KINDS_SQL, JST as JST, karte_summary_current as karte_summary_current, karte_summary_block as karte_summary_block, item_unverified as item_unverified, current_extract_pred as current_extract_pred, current_fact_pred as current_fact_pred, extraction_consumer_content as extraction_consumer_content
from mcs_util import HOME as HOME, html_to_text as html_to_text, locate_quote_span as locate_quote_span, loads_dict as loads_dict, strict_json as strict_json, load_config as load_config
from writer_lock import acquire_run_lock as acquire_run_lock
from semantic_projection import PROJECTION_VERSION as PROJECTION_VERSION
from self_identity import normalize_sender_id as normalize_sender_id
from drug_map import KIND as REF_KIND, current_refs as current_refs, generation_signature as generation_signature
from stats_math import finite_number as finite_number


import rollup_builder as rollup_builder
import rollup_source_pages
from rollup_builder import (
    KIND as KIND,
    MEASUREMENT_REPORT_LIMIT as MEASUREMENT_REPORT_LIMIT,
    PERIOD_CHECK_VERSION as PERIOD_CHECK_VERSION,
    PHARMACY_STATE_LIMIT as PHARMACY_STATE_LIMIT,
    RollupSourceChanged as RollupSourceChanged,
    RollupSourceUnverified as RollupSourceUnverified,
    STALE_DAYS as STALE_DAYS,
    _LEGACY_KEYS as _LEGACY_KEYS,
    _build_rollup as _build_rollup,
    _clinical_axes as _clinical_axes,
    _clinical_reference as _clinical_reference,
    _close_rollup_cursor as _close_rollup_cursor,
    _collect_requests as _collect_requests,
    _dicts as _dicts,
    _invalid_sqlite_text as _invalid_sqlite_text,
    _med_bucket as _med_bucket,
    _med_states as _med_states,
    _period_candidates as _period_candidates,
    _stored_lab_ok as _stored_lab_ok,
    _symptom_ts as _symptom_ts,
    _unrefreshed_ids as _unrefreshed_ids,
    build_rollup as build_rollup
)
from rollup_source_pages import (
    RollupDeadlineExceeded as RollupDeadlineExceeded,
    _MAX_EMPTY_HTML_CHARS as _MAX_EMPTY_HTML_CHARS,
    _acquisition_state as _acquisition_state,
    _attachment_count as _attachment_count,
    _check_deadline as _check_deadline,
    _clinical_artifact_refs as _clinical_artifact_refs,
    _current_extraction_page as _current_extraction_page,
    _empty_body_proof_rows as _empty_body_proof_rows,
    _empty_body_proofs as _empty_body_proofs,
    _freshness_snapshot as _freshness_snapshot,
    _measurement_source_bound as _measurement_source_bound,
    _measurement_source_page as _measurement_source_page,
    _measurement_sources_bound as _measurement_sources_bound,
    _no_artifact_fence as _no_artifact_fence,
    _rollup_inputs as _rollup_inputs,
    _rollup_source_pages as _rollup_source_pages,
    _unresolved_model as _unresolved_model
)
from rollup_vitals import (
    _DATED_MEASUREMENT as _DATED_MEASUREMENT,
    _PULSE_LABEL as _PULSE_LABEL,
    _VITAL_UNCERTAIN_PREFIX as _VITAL_UNCERTAIN_PREFIX,
    _VITAL_UNCERTAIN_TAIL as _VITAL_UNCERTAIN_TAIL,
    _dated_vitals as _dated_vitals,
    _has_patient_vital as _has_patient_vital,
    _noncurrent_vital_reference as _noncurrent_vital_reference,
    _posted_measurement_day as _posted_measurement_day
)
from rollup_request_replies import _REPLY_STAGE as _REPLY_STAGE, _match_request_replies as _match_request_replies
from rollup_source_signature import (_REF_SIG_SQL, _has_projection, _message_source_signature, _newest_source_ts,
                                     _publication_source_signature)
from rollup_coverage import _completion_valid_until, _content_identity, config_generation

DB = os.path.join(HOME, "data", "ledger.db")
# Bump when persisted rollup content changes shape, or when a scope/guard
# change alters what build_rollup keeps: dirty_projects() and completion
# caches invalidate rows stamped with another version
# (10: source-bound pharmacy reports; 11: vital owners
# written without a particle and oxygen flows are not patient readings;
# 12: per-request, current Loop evidence replaces thread-wide reply inference;
# 13: retain every accepted reply relation and its source in posting-time order;
# 14: measurement order requires source-bound measurement time and coverage;
# 15: re-evaluate clinical assertions under the updated scope rules;
# 16: attachment coverage and missing message bodies are checked;
# 17: adjacent source retractions cannot confirm a vital value;
# 18: recheck stored medication dose uncertainty and self/other owners).
# Rebuilds rewrite artifacts; automatic card rendering does not read patient_rollup.
# Pre-9 rollup keys; readers map them to the current names until rebuilt.
# Only current Loop relation evidence may qualify a request reply.
# This remains a read annotation, never a request status transition.


# Match the writer's standalone pulse label without treating BP or SpO2 as P.


def current_cached_refs(db, project_id: int, roll: dict, meta, *, cfg=None) -> dict:
    """Read cache annotations and measurements on one borrowed DB snapshot."""
    # A live caller may not have opened a read transaction. A nested savepoint
    # leaves an existing transaction owned by its caller; no DB writes occur.
    db.execute("SAVEPOINT rollup_cache_read")
    try:
        result = _current_cached_refs(db, project_id, roll, meta, cfg=copy.deepcopy(cfg))
    except BaseException:
        try:
            db.execute("RELEASE rollup_cache_read")
        except sqlite3.Error:
            pass  # SQLite may already have rolled back the savepoint.
        raise
    else:
        db.execute("RELEASE rollup_cache_read")
        return result


def _current_cached_refs(db, project_id: int, roll: dict, meta, *, cfg=None) -> dict:
    """Read current inputs on the borrowed snapshot or report an unverified cache."""
    if not isinstance(cfg, dict):
        metadata = loads_dict(meta) if isinstance(meta, str) else meta
        if not inference.is_current(metadata) or not inference.is_current(roll):
            # Preserve the existing legacy path: discard the old cache and
            # rebuild from this same snapshot, without claiming measurements
            # whose model configuration is unavailable.
            return build_rollup(db, project_id, cfg=None)
        # A metadata stamp alone does not bind all source and model inputs.
        # Do not turn unavailable evidence into empty clinical findings.
        return {"project_id": project_id, "rollup_freshness": "unknown",
                "measurement_coverage": {"complete": False,
                                         "reason": "configuration_unavailable"}}
    # The former measurement refresh already built the whole rollup here.
    # Reuse all of that same-snapshot result, not unverified cached sections.
    return build_rollup(db, project_id, cfg=cfg)


def rebuild(ledger, project_id: int, *, cfg=None, deadline=None) -> int:
    """Atomic replace — a crash between delete and insert must not leave
    a patient with NO rollup (Oracle B22). An unchanged rebuild (all
    but generated_at equal) keeps the content and id; it only advances
    meta.generated_at when a newer source would otherwise keep it dirty."""
    if ledger.db.in_transaction:
        raise sqlite3.OperationalError("inference_rollup_transaction_owned")
    rollup_source_pages._check_deadline(deadline)
    cfg = copy.deepcopy(cfg)
    config = config_generation(cfg)
    timed = {"deadline": deadline} if deadline is not None else {}
    # Guard all inputs, including withdrawal witnesses, without holding a writer during aggregation.
    data_version = ledger.db.execute("PRAGMA data_version").fetchone()[0]
    changes = ledger.db.total_changes
    ledger.db.execute('SAVEPOINT rollup_rebuild_read')
    try:
        source_sig = _publication_source_signature(ledger.db, project_id, **timed)
        ref_generation = generation_signature(ledger.db)
        message_sig = _message_source_signature(ledger.db, project_id, rollup_builder.time.time(), **timed)
        has_projection = _has_projection(ledger.db, project_id)
        ref_sig = ledger.db.execute(_REF_SIG_SQL.format(pid="?"),
                                    (REF_KIND, project_id)).fetchone()[0]
        d = build_rollup(ledger.db, project_id, cfg=cfg, **timed)
        rollup_source_pages._check_deadline(deadline)
        valid_until = _completion_valid_until(ledger.db, project_id, d["generated_at"], d)
        if ledger.db.total_changes != changes:
            raise rollup_builder.RollupSourceChanged('inference_rollup_source_changed')
    except BaseException as error:
        try:
            ledger.db.execute('ROLLBACK TO rollup_rebuild_read')
            ledger.db.execute('RELEASE rollup_rebuild_read')
        except sqlite3.Error:
            pass  # Preserve the original failure after an automatic rollback.
        if isinstance(error, UnicodeError) or rollup_builder._invalid_sqlite_text(error):
            raise rollup_builder.RollupSourceUnverified('rollup_source_utf8_unverified') from None
        raise
    else:
        ledger.db.execute('RELEASE rollup_rebuild_read')
    # compare in JSON space (tuples→lists, int keys→str) like the stored row
    new = json.loads(json.dumps(d, ensure_ascii=False))
    new.pop("generated_at", None)

    def check_publication():
        rollup_source_pages._check_deadline(deadline)
        if valid_until is None:
            raise rollup_builder.RollupSourceUnverified('rollup_expiry_unverified')
        observed = rollup_builder.time.time()
        if not finite_number(observed) or not finite_number(d['generated_at']) \
                or not finite_number(valid_until) or not d['generated_at'] <= observed:
            raise rollup_builder.RollupSourceUnverified('rollup_clock_unverified')
        if not observed < valid_until:
            raise rollup_builder.RollupSourceChanged('inference_rollup_source_changed')

    with ledger.db:
        check_publication()
        if not ledger.db.in_transaction:
            ledger.db.execute("BEGIN IMMEDIATE")
        check_publication()
        if ledger.db.total_changes != changes:
            raise rollup_builder.RollupSourceChanged("inference_rollup_source_changed")
        if ledger.db.execute("PRAGMA data_version").fetchone()[0] != data_version:
            try:
                current_sig = _publication_source_signature(ledger.db, project_id, **timed)
            except (UnicodeError, sqlite3.Error) as error:
                if isinstance(error, UnicodeError) or rollup_builder._invalid_sqlite_text(error):
                    raise rollup_builder.RollupSourceUnverified('rollup_source_utf8_unverified') from None
                raise
            if current_sig != source_sig:
                raise rollup_builder.RollupSourceChanged("inference_rollup_source_changed")
        check_publication()
        old = ledger.db.execute(
            "SELECT artifact_id, content, meta FROM artifacts"
            " WHERE kind=? AND project_id=? AND " + inference.current_meta_pred("meta"),
            (rollup_builder.KIND, project_id)).fetchall()
        if len(old) == 1:
            try:
                oc, om = strict_json(old[0]["content"]), strict_json(old[0]["meta"])
            except (TypeError, ValueError, RecursionError):
                oc = om = None
            if isinstance(oc, dict) and isinstance(om, dict):
                old_generated = oc.get('generated_at')
                if (type(old_generated) in (int, float) and 0 <= old_generated <= d['generated_at']
                        and _content_identity(oc) == _content_identity(new) and om.get("period_check_version")
                        == rollup_builder.PERIOD_CHECK_VERSION
                        and om.get("next_med_period_check")
                        == d.get("_next_med_period_check")
                        and om.get("med_ref_sig") == ref_sig
                        and om.get("med_ref_generation") == ref_generation
                        and (not has_projection or om.get("projection_version") == PROJECTION_VERSION)):
                    # a no-op source write (LLM error row, unchanged
                    # re-save) must still clear dirty_projects, else the
                    # patient is rebuilt every tick; the stamp was taken
                    # before the sources were read, so a racing write
                    # stays dirty
                    g = om.get("generated_at")
                    if type(g) not in (int, float) or not 0 <= g <= d["generated_at"] < 1e12 \
                            or g < old_generated \
                            or _newest_source_ts(ledger.db, project_id) > g \
                            or om.get("message_sig") != message_sig \
                            or om.get('config_generation') != config \
                            or om.get('valid_until') != valid_until \
                            or om.get('content_fingerprint') != hashlib.sha256(_content_identity(d).encode()).hexdigest():
                        om["generated_at"] = d["generated_at"]
                        om["message_sig"] = message_sig
                        om['config_generation'] = config
                        om['valid_until'] = valid_until
                        om['content_fingerprint'] = hashlib.sha256(_content_identity(d).encode()).hexdigest()
                        ledger.db.execute(
                            "UPDATE artifacts SET meta=? WHERE artifact_id=?",
                            (json.dumps(om), old[0]["artifact_id"]))
                        ledger.bump_inference_analysis_epoch_tx()
                    check_publication()
                    return old[0]["artifact_id"]
        check_publication()
        ledger.db.execute(
            "DELETE FROM artifacts WHERE kind=? AND project_id=? AND "
            + inference.current_meta_pred("meta"),
            (rollup_builder.KIND, project_id))
        cur = ledger.db.execute(
            "INSERT INTO artifacts(kind,project_id,message_id,content,"
            "model,meta,created_at) VALUES(?,?,?,?,?,?,?)",
            (rollup_builder.KIND, project_id, None,
             json.dumps(d, ensure_ascii=False), "rules-v1",
             json.dumps({inference.VERSION_KEY: inference.CURRENT_VERSION,
                         "generated_at": d["generated_at"],
                         "message_sig": message_sig,
                         "config_generation": config,
                         "valid_until": valid_until,
                         "content_fingerprint": hashlib.sha256(_content_identity(d).encode()).hexdigest(),
                         "period_check_version": rollup_builder.PERIOD_CHECK_VERSION,
                         "projection_version": PROJECTION_VERSION,
                         "next_med_period_check":
                         d.get("_next_med_period_check"),
                         "med_ref_sig": ref_sig,
                         "med_ref_generation": ref_generation}), rollup_builder.time.time()))
        ledger.bump_inference_analysis_epoch_tx()
        check_publication()
    return cur.lastrowid


def rebuild_many(ledger, project_ids, *, deadline: float | None = None,
                 source_changed: list | None = None, source_unknown: list | None = None,
                 source_unknown_reasons: dict | None = None, cfg=None, timings=None) -> int:
    """Rebuild patients, optionally reporting unverified inputs and races.

    A deadline stops the remaining work; without collectors, source races and
    unverified inputs still raise. Uncommitted work remains eligible for a later scan.
    Optional timings count completed rebuilds and selected-but-unfinished patients;
    the maximum includes failed attempts, but excludes the pre-attempt deadline check.
    """
    project_ids = list(project_ids)
    n = 0
    max_patient_s = 0.0
    if timings is not None:
        timings.update(rebuilt=0, deferred=len(project_ids), max_patient_s=0.0)
    for index, pid in enumerate(project_ids):
        started = None
        try:
            rollup_source_pages._check_deadline(deadline)
            if timings is not None and max_patient_s is not None:
                try:
                    started = time.monotonic()
                except Exception:
                    max_patient_s = None
            rebuild(ledger, pid, cfg=cfg, **({"deadline": deadline} if deadline is not None else {}))
        except rollup_source_pages.RollupDeadlineExceeded:
            if source_unknown is not None:
                source_unknown.extend(project_ids[index:])
                if source_unknown_reasons is not None:
                    source_unknown_reasons["deadline"] = (
                        source_unknown_reasons.get("deadline", 0) + len(project_ids) - index)
            break
        except rollup_builder.RollupSourceChanged:
            if source_changed is None:
                raise
            source_changed.append(pid)
            continue
        except rollup_builder.RollupSourceUnverified:
            if source_unknown is None:
                raise
            source_unknown.append(pid)
            if source_unknown_reasons is not None:
                source_unknown_reasons["source_unverified"] = (
                    source_unknown_reasons.get("source_unverified", 0) + 1)
            continue
        else:
            n += 1
        finally:
            if timings is not None:
                timings.update(rebuilt=n, deferred=len(project_ids) - n)
                try:
                    if started is not None:
                        elapsed = time.monotonic() - started
                        max_patient_s = (max(max_patient_s, max(0, elapsed))
                                         if math.isfinite(elapsed) else None)
                    if max_patient_s is None:
                        timings.pop("max_patient_s", None)
                    else:
                        timings["max_patient_s"] = round(max_patient_s, 3)
                except Exception:
                    max_patient_s = None
                    timings.pop("max_patient_s", None)
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", type=int, action="append", default=[])
    ap.add_argument("--all", action="store_true",
                    help="compatibility only; without --project every patient is rebuilt")
    args = ap.parse_args()
    # same single-writer lock as the scheduled tick
    lock_fd = acquire_run_lock()
    if lock_fd is None:
        print(json.dumps({"ok": False, "error": "lock_held"}))
        return 3
    led = None
    try:
        led = Ledger(DB)
        ids = args.project or [r["project_id"] for r in
                               led.db.execute("SELECT project_id FROM patients")]
        n = rebuild_many(led, ids, cfg=load_config())
        print(json.dumps({"rollups": n}, ensure_ascii=False))
        return 0
    finally:
        try:
            if led is not None:
                led.close()
        finally:
            os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())

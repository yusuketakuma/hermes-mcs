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
import hashlib as hashlib
import json as json
import math as math
import os as os
import sqlite3 as sqlite3
import sys as sys

# flat-import bootstrap: put mcs/ root on sys.path, then _mcs_path
# registers every module dir (any depth) as an import root
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
import _mcs_path as _mcs_path  # noqa: F401
from ledger import Ledger as Ledger
import inference_version as inference
from mcs_util import HOME as HOME, loads_dict as loads_dict, strict_json as strict_json, load_config as load_config
from writer_lock import acquire_run_lock as acquire_run_lock
from semantic_projection import PROJECTION_VERSION as PROJECTION_VERSION
from drug_map import KIND as REF_KIND, generation_signature as generation_signature
from stats_math import finite_number as finite_number


import rollup_builder as rollup_builder
import rollup_source_pages
from rollup_builder import build_rollup as build_rollup
from rollup_source_signature import (_REF_SIG_SQL, _has_projection, _message_source_signature, _newest_source_ts,
                                     _publication_source_signature)
from rollup_coverage import _completion_valid_until, _content_identity, config_generation

DB = os.path.join(HOME, "data", "ledger.db")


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
        message_sig = _message_source_signature(ledger.db, project_id, rollup_source_pages.time.time(), **timed)
        has_projection = _has_projection(ledger.db, project_id)
        ref_sig = ledger.db.execute(_REF_SIG_SQL.format(pid="?"),
                                    (REF_KIND, project_id)).fetchone()[0]
        d = build_rollup(ledger.db, project_id, cfg=cfg, count_all_requests=True, **timed)
        list_counts = {**d.pop("_request_reply_counts"),
                         "message_count": d["msg_count"], "latest_at": d.get("last_activity_ts")}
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
        observed = rollup_source_pages.time.time()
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
                    import patient_list_stats
                    patient_list_stats.write_reply_stats_tx(
                        ledger.db, project_id, rollup_artifact_id=old[0]["artifact_id"], cfg=cfg, counts=list_counts)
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
                         "med_ref_generation": ref_generation}), rollup_source_pages.time.time()))
        ledger.bump_inference_analysis_epoch_tx()
        check_publication()
        import patient_list_stats
        patient_list_stats.write_reply_stats_tx(
            ledger.db, project_id, rollup_artifact_id=cur.lastrowid, cfg=cfg, counts=list_counts)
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
                    started = rollup_source_pages.time.monotonic()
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
                        elapsed = rollup_source_pages.time.monotonic() - started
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

"""作り直しが必要な患者ロールアップを走査し、公平な順で選ぶ。"""
import hashlib
import json
import math
import sqlite3
from dataclasses import dataclass, replace

import inference_version as inference
import rollup_builder
import rollup_source_pages
from drug_map import KIND as REF_KIND, generation_signature
from mcs_util import loads_dict, strict_json
from rollup_coverage import _content_identity, config_generation
from rollup_source_signature import _REF_SIG_SQL, _message_source_signature
from semantic_projection import PROJECTION_VERSION


def dirty_projects(ledger, *, now=None) -> list:
    """Patients whose rollup is missing or older than its newest source
    (message/artifact). Rolls forward artifact-only changes too — an LLM
    pass landing after the last message must still refresh (Oracle B23).
    med_ref rewrites/removals show as a changed signature, not via art_ts:
    derive rewrites every row on a dictionary change, and a rollup whose
    content is unchanged never advances generated_at (M5)."""
    scan = scan_dirty_projects(ledger, now=now)
    if scan.incomplete:
        raise sqlite3.OperationalError("rollup_scan_unknown")
    return list(scan.dirty)


@dataclass(frozen=True)
class RollupScan:
    """Snapshot marker checks, with patient-specific uncertainty and bounded revalidation."""
    dirty: tuple[int, ...]
    unknown: tuple[int, ...]
    incomplete: bool
    unknown_reasons: tuple[tuple[str, int], ...] = ()
    rechecked: int = 0
    next_project_id: int | None = None
    unknown_deadline: tuple[int, ...] = ()
    interrupted: int | None = None
    deadline_streak: int = 0


def scan_dirty_projects(ledger, *, now=None, cfg=None, deadline=None, start_id=None,
                        stalled=()) -> RollupScan:
    """Check markers at read snapshots, rechecking clean candidates once on external writes.

    Clean is valid at the observed snapshot, not after its release. Rebuild's
    independent source validation remains mandatory before publishing results.
    """
    db = ledger.db
    version = db.execute("PRAGMA data_version").fetchone()[0]
    changes = db.total_changes
    ids = _rollup_patient_ids(db)
    if ids and type(start_id) is int:
        offset = next((i for i, pid in enumerate(ids) if pid >= start_id), 0)
        ids = ids[offset:] + ids[:offset]
    initial = set(ids)
    dirty, unknown = set(), set()
    reasons = {}
    rechecked = 0
    next_project_id = None
    interrupted = None

    def hold(project_ids, reason):
        for pid in project_ids:
            unknown.add(pid)
            reasons.setdefault(pid, reason)

    def check(project_id, check_now):
        try:
            with rollup_source_pages._freshness_snapshot(db):
                if (_dirty_project_snapshot(db, project_id, check_now, **({"deadline": deadline} if deadline is not None else {}))
                        or (isinstance(cfg, dict) and not _config_current(db, project_id, cfg))):
                    dirty.add(project_id)
        except sqlite3.OperationalError as error:
            if not rollup_builder._invalid_sqlite_text(error):
                raise
            hold((project_id,), "invalid_sqlite_text")
        except rollup_builder.RollupSourceUnverified:
            hold((project_id,), "source_unverified")

    def result(candidates):
        dirty.difference_update(unknown)
        counts = tuple((reason, sum(reasons.get(pid) == reason for pid in unknown))
                       for reason in sorted(set(reasons.values())))
        return RollupScan(tuple(pid for pid in candidates if pid in dirty),
                          tuple(pid for pid in candidates if pid in unknown), bool(unknown), counts, rechecked,
                          next_project_id,
                          tuple(pid for pid in candidates if pid in unknown and reasons.get(pid) == "deadline"),
                          interrupted)

    observed_now = rollup_source_pages.time.time() if now is None else now
    checked = set()
    current = None
    try:
        for index, project_id in enumerate(ids):
            rollup_source_pages._check_deadline(deadline)
            current = index
            check(project_id, observed_now)
            rollup_source_pages._check_deadline(deadline)
            checked.add(project_id)
            current = None
            next_project_id = ids[(index + 1) % len(ids)]
    except rollup_source_pages.RollupDeadlineExceeded:
        if current is not None:
            # Resume at the interrupted patient; step past it only when it alone
            # consumed the slice or was already cut off, so one slow input cannot pin the cursor.
            interrupted = ids[current]
            step = not checked or interrupted in stalled
            next_project_id = ids[(current + 1) % len(ids)] if step else interrupted
        hold(set(ids) - checked, "deadline")
        return result(ids)
    if ids:
        next_project_id = ids[1 % len(ids)]
    if db.total_changes != changes:
        candidates = list(dict.fromkeys([*ids, *_rollup_patient_ids(db)]))
        hold(set(candidates) - dirty, "same_connection_changed")
        return result(candidates)
    if db.execute("PRAGMA data_version").fetchone()[0] == version:
        return result(ids)

    # A common final snapshot prevents unrelated commits from invalidating every patient.
    with rollup_source_pages._freshness_snapshot(db):
        closing_ids = _rollup_patient_ids(db)
        hold(initial - set(closing_ids), "patient_removed")
        closing_now = rollup_source_pages.time.time() if now is None else now
        hold(set(closing_ids) - initial, "new_patient")
        candidates = set(ids) - dirty - unknown
        checked = set()
        try:
            for project_id in ids:
                if project_id in candidates:
                    rollup_source_pages._check_deadline(deadline)
                    rechecked += 1
                    check(project_id, closing_now)
                    rollup_source_pages._check_deadline(deadline)
                    checked.add(project_id)
        except rollup_source_pages.RollupDeadlineExceeded:
            hold(candidates - checked, "deadline")
            return result(list(dict.fromkeys([*ids, *closing_ids])))
    terminal_ids = _rollup_patient_ids(db)
    candidates = list(dict.fromkeys([*ids, *closing_ids, *terminal_ids]))
    for current in (set(closing_ids), set(terminal_ids)):
        hold(current - initial, "new_patient")
        hold(initial - current, "patient_removed")
    if db.total_changes != changes:
        hold(set(candidates) - dirty, "same_connection_changed")
    return result(candidates)


def scan_fair_dirty_projects(ledger, *, now=None, cfg=None, deadline=None, commit_deadline=None):
    import collection_stages
    db = ledger.db
    if db.in_transaction:
        raise RuntimeError("rollup_cursor_requires_closed_transaction")
    row = db.execute(
        "SELECT content FROM artifacts WHERE kind=? AND json_valid(content) "
        "AND json_valid(meta) AND json_extract(meta,'$.stage')=? "
        "ORDER BY artifact_id DESC LIMIT 1", (collection_stages.WALK_CURSOR_KIND, "rollup")).fetchone()
    stored = (loads_dict(row[0]) or {}) if row else {}
    # Consecutive deadline cut-offs per patient, kept until that patient completes a check.
    raw = stored.get("stalled") if isinstance(stored.get("stalled"), list) else []
    prior = {item[0]: item[1] for item in raw
             if isinstance(item, list) and len(item) == 2 and all(type(v) is int for v in item) and item[1] > 0}
    scan = scan_dirty_projects(ledger, now=now, cfg=cfg, deadline=deadline, start_id=stored.get("next"),
                               stalled=prior)
    stalled = {pid: n for pid, n in prior.items() if pid in scan.unknown_deadline}
    if scan.interrupted is not None:
        stalled[scan.interrupted] = prior.get(scan.interrupted, 0) + 1
    scan = replace(scan, deadline_streak=max(stalled.values(), default=0))
    if scan.next_project_id is None:
        return scan
    content = json.dumps({"next": scan.next_project_id, "stalled": sorted([pid, n] for pid, n in stalled.items())})
    previous_wait = None
    try:
        rollup_source_pages._check_deadline(commit_deadline)
        if commit_deadline is not None:
            previous_wait = db.execute("PRAGMA busy_timeout").fetchone()[0]
            wait_ms = min(previous_wait, max(0, int((commit_deadline - rollup_source_pages.time.monotonic()) * 1000)))
            db.execute(f"PRAGMA busy_timeout={wait_ms}")
        with db:
            row = db.execute(
                "SELECT artifact_id,content FROM artifacts WHERE kind=? AND json_valid(meta) "
                "AND json_extract(meta,'$.stage')=? ORDER BY artifact_id DESC LIMIT 1",
                (collection_stages.WALK_CURSOR_KIND, "rollup")).fetchone()
            if row and row[1] != content:
                db.execute("UPDATE artifacts SET content=?, created_at=? WHERE artifact_id=?",
                           (content, rollup_source_pages.time.time(), row[0]))
            elif row is None:
                ledger.artifact_add_tx(collection_stages.WALK_CURSOR_KIND, content, meta={"stage": "rollup"})
            rollup_source_pages._check_deadline(commit_deadline)
    except rollup_source_pages.RollupDeadlineExceeded:
        pass
    except sqlite3.OperationalError as error:
        code = getattr(error, "sqlite_errorcode", None)
        if code is None:  # Python 3.10 does not expose SQLite result codes.
            busy = str(error) in ("database is locked", "database table is locked")
        else:
            busy = code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        if not busy:
            raise
    finally:
        if previous_wait is not None:
            db.execute(f"PRAGMA busy_timeout={previous_wait}")
    return scan


def _config_current(db, project_id, cfg):
    rows = db.execute('SELECT content,meta FROM artifacts WHERE kind=? AND project_id=? AND '
                      + inference.current_meta_pred('meta'), (rollup_builder.KIND, project_id)).fetchall()
    if len(rows) != 1:
        return False
    try:
        content, meta = (strict_json(rows[0][key]) for key in ('content', 'meta'))
        generated = content.get('generated_at')
        stamp = meta.get('generated_at')
        return (isinstance(content, dict) and isinstance(meta, dict)
                and inference.is_current(content)
                and meta.get('config_generation') == config_generation(cfg)
                and type(stamp) in (int, float) and math.isfinite(stamp)
                and type(generated) in (int, float) and 0 <= generated <= stamp
                and meta.get('next_med_period_check') == content.get('_next_med_period_check')
                and meta.get('content_fingerprint') == hashlib.sha256(_content_identity(content).encode()).hexdigest())
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        return False


def _rollup_patient_ids(db):
    return [row[0] for row in db.execute(
        "SELECT project_id FROM patients ORDER BY project_id")]


def _dirty_project_snapshot(db, project_id, now, *, deadline=None):
    # art_ts names the (kind, project_id) index: the planner otherwise read
    # every patient's rows of those kinds through the (kind, created_at) one.
    x = db.execute("""
      SELECT p.project_id, r.g AS gen, r.period_version, r.next_check,
        r.projection_version, r.message_sig, r.valid_until,
        EXISTS(SELECT 1 FROM artifacts a WHERE a.project_id=p.project_id
          AND a.kind IN ('canonical_projection','semantic_facts_v4')) AS has_projection,
        r.ref_sig, r.ref_generation, ({sig}) AS cur_ref_sig,
        (SELECT MAX(a.created_at) FROM artifacts a INDEXED BY idx_artifacts_lookup
          WHERE a.project_id=p.project_id
            AND a.kind IN ('extract_v1','extract_llm',
                           'canonical_projection',
                           'semantic_facts_v4','karte_summary','project_metadata_v1')) AS art_ts
      FROM patients p
        LEFT JOIN (SELECT project_id,
                   MAX(CASE WHEN json_valid(meta)
                            THEN json_extract(meta,'$.message_sig') END) message_sig,
                   MAX(CASE WHEN json_valid(meta)
                            THEN json_extract(meta,'$.generated_at') END) g,
                   MAX(CASE WHEN json_valid(meta)
                            THEN json_extract(meta,'$.valid_until') END) valid_until,
                   MAX(CASE WHEN json_valid(meta)
                            THEN json_extract(meta,'$.period_check_version')
                            END) period_version,
                   MAX(CASE WHEN json_valid(meta)
                            THEN json_extract(meta,'$.next_med_period_check')
                            END) next_check,
                   MAX(CASE WHEN json_valid(meta)
                            THEN json_extract(meta,'$.med_ref_sig')
                            END) ref_sig,
                   MAX(CASE WHEN json_valid(meta)
                            THEN json_extract(meta,'$.med_ref_generation')
                            END) ref_generation,
                   MAX(CASE WHEN json_valid(meta)
                            THEN json_extract(meta,'$.projection_version')
                            END) projection_version
                 FROM artifacts WHERE kind=? AND project_id=? AND {inference_current}
                 GROUP BY project_id) r ON r.project_id=p.project_id
      WHERE p.project_id=?
    """.replace("{sig}", _REF_SIG_SQL.format(pid="p.project_id"))
       .replace("{inference_current}", inference.current_meta_pred("meta")),
        (REF_KIND, rollup_builder.KIND, project_id, project_id)).fetchone()
    if x is None:
        return False
    ref_generation = generation_signature(db)
    return (type(x["gen"]) not in (int, float)
            or not 0 <= x["gen"] <= now < 1e12
            or x["period_version"] != rollup_builder.PERIOD_CHECK_VERSION
            or type(x["valid_until"]) not in (int, float)
            or not now < x["valid_until"] < 1e12
            or (x["has_projection"] and x["projection_version"] != PROJECTION_VERSION)
            or x["ref_sig"] != x["cur_ref_sig"]
            or x["ref_generation"] != ref_generation
            or (x["next_check"] is not None and (
                type(x["next_check"]) not in (int, float)
                or not 0 <= x["next_check"] < 1e12
                or x["next_check"] <= now))
            or (x["art_ts"] or 0) > x["gen"]
            or not isinstance(x["message_sig"], str)
            or x["message_sig"] != _message_source_signature(
                db, project_id, now, **({"deadline": deadline} if deadline is not None else {})))

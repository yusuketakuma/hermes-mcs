#!/usr/bin/env python3
"""台帳の追記型記録（実行履歴・既読印・終了済み警告・利用受領など）を保持期間で削除する。

Split from maintenance: db_maintenance runs prune_history once a day under
the caller's run lock; every helper here works on the caller's connection.
"""
import json
import math
import re
import time

from inference_version import current_meta_pred
from maintenance_errors import MaintenanceError

PRUNE_BATCH = 100
RETENTION_S = 90 * 86400     # runs / read_marks / finished system alerts
DRAIN_RUN_KEEP_S = 16 * 86400   # semantic_observe aggregates 14 days; keep a 2-day repair margin
ROLLUP_HISTORY_KEEP_S = 30 * 86400  # prior inference generations are comparison history, not current state
ANALYSIS_ARTIFACT_KEEP_S = ROLLUP_HISTORY_KEEP_S
# Regenerable extraction and scan artifacts: the capture path itself marks them
# invalidated when their source changes, and a newer row of the same kind, scope
# and logical unit is proof the replacement pass finished. Rows failing both tests are the
# live state of messages whose reprocessing is still queued and are never deleted.
# Scan-run kinds (patient_context_scan*) are excluded deliberately: their rows are
# the coverage evidence of what was examined and survive retention by contract.
ANALYSIS_ARTIFACT_KINDS = ("extract_llm", "extract_llm_chunk", "extract_llm_context_v1",
                           "semantic_extraction_chunk", "semantic_extraction_chunk_v2",
                           "semantic_source_manifest")


def _replacement_identity_sql() -> str:
    """SQL CASE matching a newer artifact only when it replaced the same logical unit.

    Message-level extraction rows are complete replacements. Chunk rows are not:
    one regenerated chunk never proves that a different chunk of the same message
    can be discarded, so their stored chunk identity must match exactly. Missing
    identity metadata is conservative evidence against replacement, never for it.
    """
    valid = "json_valid(artifacts.meta) AND json_valid(newer.meta)"

    def same(key):
        return (f"json_extract(artifacts.meta,'$.{key}') IS NOT NULL AND "
                f"json_extract(artifacts.meta,'$.{key}')=json_extract(newer.meta,'$.{key}')")

    extract = " AND ".join((valid, same("chunk"), same("chunk_size"), same("piece_sha256"), same("context")))
    semantic = " AND ".join((valid, same("chunk_index"), same("chunk_hash"), same("start_codepoint"), same("end_codepoint")))
    return ("CASE artifacts.kind "
            f"WHEN 'extract_llm_chunk' THEN CASE WHEN {extract} THEN 1 ELSE 0 END "
            f"WHEN 'semantic_extraction_chunk' THEN CASE WHEN {semantic} THEN 1 ELSE 0 END "
            f"WHEN 'semantic_extraction_chunk_v2' THEN CASE WHEN {semantic} THEN 1 ELSE 0 END "
            "ELSE 1 END")

CLOUD_USAGE_KEEP_S = 62 * 86400
USAGE_KEEP_S = 7 * 86400        # jev_usage_today reads the JST day only
RETENTION_BATCH = 5000
# finished system alerts only: every other outbox kind doubles as dedupe
# or history evidence (semantic_notice delivery keys, signal cooldowns,
# urgent daily caps, digest supersession, attachment followups)
RETAINED_ALERT_KINDS = ("session_expired", "session_recovered", "run_failed",
                        "health_write_failed", "health_watch_stalled")

def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'

# ---------- M3 + retention: daily database upkeep ----------

def _tables(con) -> set:
    return {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _delete_batched(con, table: str, where: str, params=()) -> int:
    """Delete matching rows in short write transactions."""
    total = 0
    while True:
        with con:
            n = con.execute(
                f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM "
                f"{table} WHERE {where} LIMIT {RETENTION_BATCH})",
                params).rowcount
        total += n
        if n < RETENTION_BATCH:
            return total


def _prune_semantic_usage(con, cutoff):
    """Keep unresolved summary requests and receipts with missing evidence."""
    from semantic_runtime import patient_summary_usage_prunable

    total, last_id = 0, 0
    while True:
        with con:
            if not con.in_transaction:
                con.execute("BEGIN IMMEDIATE")
            rows = con.execute("SELECT artifact_id,project_id,meta FROM artifacts "
                               "WHERE kind='semantic_usage' AND created_at<? AND artifact_id>? "
                               "ORDER BY artifact_id LIMIT ?", (cutoff, last_id, RETENTION_BATCH)).fetchall()
            removable = []
            for artifact_id, pid, raw in rows:
                if not patient_summary_usage_prunable(con, pid, raw):
                    continue
                removable.append(artifact_id)
            for artifact_id in removable:
                total += con.execute("DELETE FROM artifacts WHERE artifact_id=? AND kind='semantic_usage'",
                                     (artifact_id,)).rowcount
        if len(rows) < RETENTION_BATCH:
            return total
        last_id = rows[-1][0]


def _source_repair_cloud_pins(con, rows):
    """Pin only this deletion batch's source-repair receipts and ambiguous patient scopes.

    A local repair's rows (``repair_backend``) cite no receipt, so they neither pin nor hold one."""
    from mcs_util import strict_json, valid_hash
    import patient_context_artifacts

    header_kind = 'patient_context_source_quality_repair_v1'
    slot_kind = 'patient_context_source_quality_repair_candidate_v1'
    receipt_kinds = {'cloud_usage_reserve', 'cloud_usage_result', 'cloud_usage_disposition'}

    def parsed(raw):
        if not isinstance(raw, str) or len(raw) > 32768:
            return None
        try:
            value = strict_json(raw)
        except (TypeError, ValueError, RecursionError, OverflowError):
            return None
        return value if isinstance(value, dict) else None

    def uuid_ok(value):
        return isinstance(value, str) and re.fullmatch('[0-9a-f]{32}', value) is not None

    if con.execute('SELECT 1 FROM artifacts WHERE kind IN (?,?) AND '
                   "(typeof(project_id)!='integer' OR project_id<=0) LIMIT 1", (header_kind, slot_kind)).fetchone():
        raise MaintenanceError('source_repair_retention_scope_invalid')
    old = [(row, parsed(row[3])) for row in rows if row[1] in receipt_kinds]
    has_repair = con.execute("SELECT 1 FROM artifacts WHERE kind IN (?,?) AND (CASE WHEN json_valid(meta) "
                             "THEN json_extract(meta,'$.repair_backend') END IS NOT ?) LIMIT 1",
                             (header_kind, slot_kind, patient_context_artifacts.LOCAL_REPAIR)).fetchone() is not None
    unattributed_ids = {row[0] for row, meta in old if meta is None} if has_repair else set()
    if (any(not (type(row[2]) is int and row[2] > 0)
            and not (meta is not None and type(meta.get('project_id')) is int and meta['project_id'] > 0)
            for row, meta in old)
            and has_repair):
        raise MaintenanceError('source_repair_retention_scope_invalid')
    projects = {pid for row, meta in old for pid in (row[2], meta.get('project_id') if meta else None)
                if type(pid) is int and pid > 0}
    wanted_ids = {row[0] for row in rows if row[1] == 'cloud_usage_reserve'}
    batch_uuids = {meta['reservation_id'] for _, meta in old if meta is not None and uuid_ok(meta.get('reservation_id'))}
    referenced_uuids = set()
    if batch_uuids:
        # Adoption treats a UUID as global.  Keep conflicting scopes/results
        # as rejection evidence instead of deleting them back into a PASS.
        for (reservation_id,) in con.execute(
                "SELECT DISTINCT r.value FROM artifacts a, "
                "json_each(CASE WHEN json_valid(a.meta) THEN a.meta ELSE '{}' END) r "
                "WHERE a.kind=? AND r.key='reservation_id' AND r.type='text' "
                "AND r.value IN (SELECT value FROM json_each(?))", (slot_kind, json.dumps(sorted(batch_uuids)))):
            referenced_uuids.add(reservation_id)
    unattributed_ids.update(row[0] for row, meta in old
                            if meta is not None and uuid_ok(meta.get('reservation_id'))
                            and meta['reservation_id'] in referenced_uuids)
    if wanted_ids:
        for _, low, high in con.execute(
                "SELECT json_extract(meta,'$.reservation_artifact_id'),MIN(project_id),MAX(project_id) "
                'FROM artifacts WHERE kind=? AND CASE WHEN json_valid(meta) THEN '
                "json_extract(meta,'$.reservation_artifact_id') IN (SELECT value FROM json_each(?)) END "
                "GROUP BY json_extract(meta,'$.reservation_artifact_id')", (slot_kind, json.dumps(sorted(wanted_ids)))):
            if low != high:
                raise MaintenanceError('source_repair_retention_scope_invalid')
            projects.add(low)
    if not projects:
        return set(), unattributed_ids
    wanted_uuids = {(pid, meta['reservation_id']) for row, meta in old
                    if meta is not None and uuid_ok(meta.get('reservation_id'))
                    for pid in (row[2], meta.get('project_id')) if type(pid) is int and pid > 0}
    held, reserve_ids, reservations = set(), unattributed_ids, {}
    source_projects = set()
    query = ("SELECT a.kind,a.project_id,CASE WHEN typeof(a.meta)='text' AND length(a.meta)<=32768 THEN a.meta END "
             'FROM json_each(?) p CROSS JOIN artifacts a WHERE a.project_id=p.value AND a.kind IN (?,?)')
    for kind, pid, raw in con.execute(query, (json.dumps(sorted(projects)), header_kind, slot_kind)):
        meta = parsed(raw)
        try:
            if patient_context_artifacts.repair_backend(meta) == patient_context_artifacts.LOCAL_REPAIR:
                continue
        except ValueError:
            meta = None   # a damaged mark holds the patient's receipts below
        source_projects.add(pid)
        if (meta is None or not valid_hash(meta.get('repair_input_key'))
                or 'project_id' in meta and (type(meta['project_id']) is not int or meta['project_id'] != pid)):
            held.add(pid)
            continue
        if kind == header_kind:
            if not con.execute('SELECT 1 FROM artifacts WHERE kind=? AND project_id=? AND CASE WHEN json_valid(meta) THEN '
                               "json_extract(meta,'$.repair_input_key')=? END LIMIT 1",
                               (slot_kind, pid, meta['repair_input_key'])).fetchone():
                held.add(pid)
            continue
        import original_source_keys
        source_key, artifact_id = meta.get('source_key'), meta.get('reservation_artifact_id')
        if (not ((type(source_key) is int and source_key > 0)
                 or original_source_keys.valid(source_key))
                or not valid_hash(meta.get('unit_key')) or type(artifact_id) is not int
                or not 0 < artifact_id < 2**63 or not uuid_ok(meta.get('reservation_id'))
                or not valid_hash(meta.get('request_fp'))):
            held.add(pid)
            continue
        reservation = (pid, meta['reservation_id'])
        if artifact_id not in wanted_ids and reservation not in wanted_uuids:
            continue
        if artifact_id in wanted_ids:
            reserve_ids.add(artifact_id)
        if reservation in wanted_uuids:
            if reservation in reservations and reservations[reservation] != meta['request_fp']:
                held.add(pid)
            reservations[reservation] = meta['request_fp']
        original = con.execute("SELECT kind,project_id,CASE WHEN typeof(meta)='text' AND length(meta)<=32768 "
                               'THEN meta END FROM artifacts WHERE artifact_id=?', (artifact_id,)).fetchone()
        if original is not None:
            saved = parsed(original[2])
            if (original[0] != 'cloud_usage_reserve' or original[1] != pid or saved is None
                    or any(saved.get(field) != meta[field] for field in ('reservation_id', 'request_fp', 'unit_key'))
                    or type(saved.get('project_id')) is not int or saved['project_id'] != pid):
                held.add(pid)
                continue
    for row, meta in old:
        row_scope = (row[2], meta.get('project_id') if meta else None)
        pid = next((scope for scope in row_scope if scope in source_projects), row[2])
        if pid not in source_projects:
            continue
        if meta is None or type(meta.get('project_id')) is not int or meta['project_id'] != row[2]:
            # Both scope assertions matter; retain this bounded batch row even if only its metadata identifies the patient.
            reserve_ids.add(row[0])
            held.add(pid)
        elif not uuid_ok(meta.get('reservation_id')) or not valid_hash(meta.get('request_fp')):
            held.add(pid)
        elif ((pid, meta['reservation_id']) in reservations
              and meta['request_fp'] != reservations[(pid, meta['reservation_id'])]):
            held.add(pid)
        elif row[1] in ('cloud_usage_result', 'cloud_usage_disposition') and (pid, meta['reservation_id']) in reservations:
            reserve_ids.add(row[0])
    return held, reserve_ids


def _attachment_cloud_pins(con, rows):
    """Keep adopted OCR receipts and unfinished OCR owners without granting adoption."""
    from mcs_util import strict_json

    def parsed(raw):
        try:
            value = strict_json(raw)
        except (TypeError, ValueError, RecursionError, OverflowError):
            return None
        return value if isinstance(value, dict) else None

    receipt_kinds = ('cloud_usage_reserve', 'cloud_usage_result', 'cloud_usage_disposition')
    batch = [(row, parsed(row[3])) for row in rows if row[1] in receipt_kinds]
    uuids = {meta['reservation_id'] for _, meta in batch if meta is not None
             and isinstance(meta.get('reservation_id'), str)}
    held, references, protected = set(), set(), set()
    has_ocr = con.execute("SELECT 1 FROM artifacts WHERE kind='attachment_extract_v1' OR "
        "kind='cloud_usage_reserve' AND CASE WHEN json_valid(meta) THEN "
        "json_extract(meta,'$.owner.source_type')='attachment_ocr' END LIMIT 1").fetchone() is not None
    for pid, raw in con.execute("SELECT project_id,CASE WHEN typeof(content)='text' AND length(content)<=4194304 "
            "THEN content END FROM artifacts WHERE kind='attachment_extract_v1'"):
        if type(pid) is not int or pid <= 0:
            raise MaintenanceError('attachment_inference_retention_scope_invalid')
        doc = parsed(raw)
        if doc is None:
            held.add(pid)
            continue
        if doc.get('stage') == 'local':
            continue
        ids = doc.get('reservation_artifact_ids')
        if (doc.get('stage') != 'cloud' or not isinstance(ids, list) or not 0 < len(ids) <= 512
                or any(type(item) is not int or not 0 < item < 2**63 for item in ids)):
            held.add(pid)
            continue
        references.update(ids)
    # Follow global UUID identity too: deleting a conflicting scope must not erase rejection evidence.
    for artifact_id, raw in con.execute("SELECT artifact_id,CASE WHEN typeof(meta)='text' AND length(meta)<=32768 "
            "THEN meta END FROM artifacts WHERE kind='cloud_usage_reserve' AND ("
            "artifact_id IN (SELECT value FROM json_each(?)) OR CASE WHEN json_valid(meta) THEN "
            "json_extract(meta,'$.reservation_id') IN (SELECT value FROM json_each(?)) END)",
            (json.dumps(sorted(references)), json.dumps(sorted(uuids)))):
        meta = parsed(raw)
        owner = meta.get('owner') if meta else None
        if artifact_id in references or isinstance(owner, dict) and owner.get('source_type') == 'attachment_ocr':
            references.add(artifact_id)
            if meta is not None and isinstance(meta.get('reservation_id'), str):
                protected.add(meta['reservation_id'])
    pinned = set()
    for row, meta in batch:
        owner = meta.get('owner') if meta else None
        if (row[0] in references or meta is None and has_ocr
                or meta is not None and (isinstance(meta.get('reservation_id'), str) and meta['reservation_id'] in protected
                    or isinstance(owner, dict) and owner.get('source_type') == 'attachment_ocr')):
            pinned.add(row[0])
    return held, pinned


def _context_scan_cloud_pins(con, rows):
    """Keep receipts that current patient-context scans, summaries and summary repairs still cite."""
    from inference_version import is_current, read_version
    from mcs_util import strict_json

    def parsed(raw):
        try:
            value = strict_json(raw)
        except (TypeError, ValueError, RecursionError, OverflowError):
            return None
        return value if isinstance(value, dict) else None

    def scope(value):
        return type(value) is int and value > 0

    def row_id(value):
        return type(value) is int and 0 < value < 2**63

    receipt_kinds = ('cloud_usage_reserve', 'cloud_usage_result', 'cloud_usage_disposition')
    summary_kind = 'patient_context_v1'
    repair_kind = 'patient_context_summary_quality_repair_v1'
    candidate_kind = 'patient_context_summary_quality_repair_candidate_v1'
    citing_kinds = ('patient_context_scan_chunk_v1', 'patient_context_scan_v1',
                    'patient_context_scan_rescan_chunk_v1', 'patient_context_scan_rescan_v1',
                    summary_kind, repair_kind, candidate_kind)
    batch = [(row, parsed(row[3])) for row in rows if row[1] in receipt_kinds]
    if not batch:
        return set(), set()
    uuids = {meta['reservation_id'] for _, meta in batch if meta is not None
             and isinstance(meta.get('reservation_id'), str)}
    projects = {pid for row, meta in batch for pid in (row[2], meta.get('project_id') if meta else None) if scope(pid)}
    # A reservation UUID is global evidence: its owning patient's citations decide
    # every row carrying it, so a conflicting scope is not deleted back into a PASS.
    reserves = {}
    if uuids:
        for artifact_id, pid, reservation_id in con.execute(
                "SELECT artifact_id,project_id,json_extract(meta,'$.reservation_id') FROM artifacts "
                "WHERE kind='cloud_usage_reserve' AND CASE WHEN json_valid(meta) THEN "
                "json_extract(meta,'$.reservation_id') IN (SELECT value FROM json_each(?)) END",
                (json.dumps(sorted(uuids)),)):
            reserves[artifact_id] = reservation_id
            if scope(pid):
                projects.add(pid)
    held, citing, references, protected = set(), set(), set(), set()
    candidates, repaired, repair_refs = {}, set(), []
    # The currentness test runs here, not in SQL: current_meta_pred() silently
    # drops an unreadable row, which must hold its patient instead.
    query = ("SELECT a.artifact_id,a.kind,a.project_id,CASE WHEN typeof(a.meta)='text' AND length(a.meta)<=4194304 "
             'THEN a.meta END FROM json_each(?) p CROSS JOIN artifacts a WHERE a.project_id=p.value AND a.kind IN ('
             + ','.join('?' for _ in citing_kinds) + ')')
    for artifact_id, kind, pid, raw in con.execute(query, (json.dumps(sorted(projects)), *citing_kinds)):
        meta = parsed(raw)
        if meta is None or read_version(meta) is None:
            held.add(pid)
            continue
        if kind == candidate_kind:
            candidates[artifact_id] = (pid, meta.get('input_key'))
            continue
        if not is_current(meta):
            continue
        if kind == repair_kind:
            # The spent repair names its reservation directly; candidate content is never read here.
            if not row_id(meta.get('reservation_artifact_id')) or not isinstance(meta.get('reservation_id'), str):
                held.add(pid)
                continue
            references.add(meta['reservation_artifact_id'])
            protected.add(meta['reservation_id'])
            repaired.add((pid, meta.get('input_key')))
            citing.add(pid)
            continue
        if 'cloud_receipts' in meta:
            receipts = meta['cloud_receipts']
            if (type(receipts) is not list or not 1 <= len(receipts) <= 128
                    or any(type(ref) is not dict or not row_id(ref.get('artifact_id')) for ref in receipts)):
                held.add(pid)
                continue
            references.update(ref['artifact_id'] for ref in receipts)
            citing.add(pid)
        if kind == summary_kind and meta.get('quality_repair_ref') is not None:
            ref = meta['quality_repair_ref']
            if type(ref) is not dict or not row_id(ref.get('artifact_id')):
                held.add(pid)
            else:
                repair_refs.append((pid, ref['artifact_id']))
    for pid, artifact_id in repair_refs:
        owner, input_key = candidates.get(artifact_id, (None, None))
        if owner != pid or (pid, input_key) not in repaired:
            held.add(pid)   # a published repair whose reservation cannot be traced
    protected.update(reservation_id for artifact_id, reservation_id in reserves.items() if artifact_id in references)
    pinned = {row[0] for row, meta in batch
              if row[0] in references or meta is None and row[2] in citing
              or meta is not None and isinstance(meta.get('reservation_id'), str) and meta['reservation_id'] in protected}
    return held, pinned


def _mark_cloud_usage_pruned(con, cutoff):
    """Durably record how far usage was pruned, in the deleting transaction: a period
    budget starting before it cannot be counted even if the clock later moves back."""
    rows = con.execute("SELECT artifact_id,content FROM artifacts WHERE kind='cloud_usage_pruned_before' "
                       "ORDER BY artifact_id").fetchall()
    if not rows:
        con.execute("INSERT INTO artifacts(kind,content,created_at) VALUES('cloud_usage_pruned_before',?,?)",
                    (repr(float(cutoff)), time.time()))
        return
    try:
        marks = [float(content) for _, content in rows]
    except (TypeError, ValueError):
        return   # an unreadable mark keeps period budgets stopped; its lost range is never overwritten
    if len(rows) != 1 or not math.isfinite(marks[0]):
        return   # likewise for duplicates or a non-finite mark
    if marks[0] < cutoff:
        con.execute("UPDATE artifacts SET content=? WHERE artifact_id=?", (repr(float(cutoff)), rows[0][0]))


def _prune_local_replacement_records(con, pid, raw):
    """Delete the ``superseded_local`` records of one reservation that was just pruned.

    Local work may replace a paid request long after it was sent, so the record of that is
    younger than its reservation. It says nothing without the reservation and would otherwise
    stay behind as a disposition no reservation explains."""
    from ledger_cloud_usage_guard import CLOUD_USAGE_KINDS_SQL, CLOUD_USAGE_RESERVATION_SQL
    from mcs_util import strict_json
    try:
        reservation_id = strict_json(raw).get('reservation_id')
    except (TypeError, ValueError, RecursionError, OverflowError, AttributeError):
        return 0
    if not isinstance(reservation_id, str):
        return 0
    return con.execute(
        f"DELETE FROM artifacts WHERE kind IN {CLOUD_USAGE_KINDS_SQL} AND kind='cloud_usage_disposition' "
        f"AND {CLOUD_USAGE_RESERVATION_SQL}=? AND project_id IS ? "
        "AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.disposition') END='superseded_local'",
        (reservation_id, pid)).rowcount


def _prune_cloud_usage(con, cutoff):
    """Delete expired cloud accounting, keeping evidence that repairs, attachment OCR and patient context still cite."""
    total, last_id = 0, 0
    kinds = ('cloud_usage_reserve', 'cloud_usage_result', 'cloud_usage_dryrun', 'cloud_compare_v1', 'cloud_usage_disposition')
    # Spending a patient-context reset carried over ages out with the rows it replaced.
    from cloud_usage_accounting import expired_carryover_ids
    with con:
        if not con.in_transaction:
            con.execute('BEGIN IMMEDIATE')
        expired = expired_carryover_ids(con, cutoff)
        if expired:
            _mark_cloud_usage_pruned(con, cutoff)
        for artifact_id in expired:
            total += con.execute('DELETE FROM artifacts WHERE artifact_id=?', (artifact_id,)).rowcount
    while True:
        with con:
            if not con.in_transaction:
                con.execute('BEGIN IMMEDIATE')
            rows = con.execute("SELECT artifact_id,kind,project_id,CASE WHEN typeof(meta)='text' AND length(meta)<=32768 "
                'THEN meta END FROM artifacts WHERE kind IN (' + ','.join('?' for _ in kinds)
                + ') AND created_at<? AND artifact_id>? ORDER BY artifact_id LIMIT ?',
                (*kinds, cutoff, last_id, RETENTION_BATCH)).fetchall()
            if not rows:
                return total
            held, pinned_ids = _source_repair_cloud_pins(con, rows)
            attachment_held, attachment_ids = _attachment_cloud_pins(con, rows)
            context_held, context_ids = _context_scan_cloud_pins(con, rows)
            held.update(attachment_held, context_held)
            pinned_ids.update(attachment_ids, context_ids)
            _mark_cloud_usage_pruned(con, cutoff)
            for artifact_id, kind, pid, raw in rows:
                if kind in ('cloud_usage_reserve', 'cloud_usage_result', 'cloud_usage_disposition') and (pid in held or artifact_id in pinned_ids):
                    continue
                deleted = con.execute('DELETE FROM artifacts WHERE artifact_id=? AND kind=?', (artifact_id, kind)).rowcount
                total += deleted
                if deleted and kind == 'cloud_usage_reserve':
                    total += _prune_local_replacement_records(con, pid, raw)
        if len(rows) < RETENTION_BATCH:
            return total
        last_id = rows[-1][0]


def _outbox_refs(con, tables: set) -> str:
    """NOT EXISTS guards for every column that can name an outbox event.

    Any table column named event_id or ending in '_event_id' (intent
    batches/cards, task reminders, renders.intent_event_id, tables added
    later) and the restore-hold events_json lists pin their rows."""
    guards = []
    for table in sorted(tables - {"notify_outbox"}):
        if table.startswith(("sqlite_", "messages_fts")):
            continue
        for col in [r[1] for r in con.execute(
                f"PRAGMA table_info({_quote(table)})")]:
            if col == "event_id" or col.endswith("_event_id"):
                guards.append(
                    f"NOT EXISTS(SELECT 1 FROM {_quote(table)} r "
                    f"WHERE r.{_quote(col)}=notify_outbox.event_id)")
    if "notification_restore_holds" in tables:
        guards.append(
            "NOT EXISTS(SELECT 1 FROM notification_restore_holds h, "
            "json_each(CASE WHEN json_valid(h.events_json) THEN h.events_json "
            "ELSE '[]' END) e WHERE e.value=notify_outbox.event_id)")
    return " AND ".join(guards) or "1"


def _prune_unsent_renders(con, cutoff: float, tables: set) -> int:
    """Delete superseded never-delivered renders with their parts and
    attempts, in short batches. Only renders with no external effect
    qualify: state not_sent/cancelled, every part and attempt not_sent,
    spec file already gone (spec_published=0), a later render on the
    card (or a card-less notice), and no intent binding or restore hold
    naming the render or its attempts."""
    need = {"notification_renders", "notification_render_parts",
            "notification_delivery_attempts", "notification_intent_cards",
            "notification_restore_holds"}
    if not need <= tables:
        return 0
    total = 0
    while True:
        ids = [r[0] for r in con.execute(
            """SELECT r.delivery_id FROM notification_renders r
               WHERE r.state IN ('not_sent','cancelled') AND r.updated_at < ?
                 AND r.spec_published=0
                 AND (r.card_id IS NULL OR EXISTS(
                   SELECT 1 FROM notification_renders s
                   WHERE s.card_id=r.card_id AND s.render_rev>r.render_rev))
                 AND NOT EXISTS(SELECT 1 FROM notification_render_parts p
                   WHERE p.delivery_id=r.delivery_id AND p.state!='not_sent')
                 AND NOT EXISTS(SELECT 1 FROM notification_delivery_attempts a
                   WHERE a.delivery_id=r.delivery_id AND a.state!='not_sent')
                 AND r.delivery_id NOT IN (SELECT delivery_id
                   FROM notification_intent_cards WHERE delivery_id IS NOT NULL)
                 AND r.delivery_id NOT IN (SELECT delivery_id
                   FROM notification_restore_holds WHERE delivery_id IS NOT NULL)
                 AND NOT EXISTS(SELECT 1 FROM notification_delivery_attempts a
                   JOIN notification_restore_holds h ON h.attempt_id=a.attempt_id
                   WHERE a.delivery_id=r.delivery_id)
               LIMIT ?""", (cutoff, PRUNE_BATCH))]
        if not ids:
            return total
        marks = ",".join("?" * len(ids))
        with con:
            for table in ("notification_render_parts",
                          "notification_delivery_attempts",
                          "notification_renders"):
                con.execute(f"DELETE FROM {table} WHERE delivery_id IN ({marks})", ids)
        total += len(ids)
        if len(ids) < PRUNE_BATCH:
            return total


def prune_history(con, now: float | None = None) -> dict:
    """Age-based retention for append-only bookkeeping.

    - runs older than RETENTION_S, keeping the newest row of every status
      (backup/signal freshness read MAX(finished_at) per status) and any
      'running' row;
    - read_marks older than RETENTION_S (was_marked only asks about the
      current snapshot timestamp);
    - finished system alerts (RETAINED_ALERT_KINDS, accepted/suppressed)
      older than RETENTION_S that no table or restore hold references;
    - semantic_drain_run metrics older than DRAIN_RUN_KEEP_S and Jev usage
      receipts older than USAGE_KEEP_S, retaining unresolved summary requests;
    - never-delivered renders older than RETENTION_S with their parts and
      attempts (_prune_unsent_renders), then view manifests older than
      RETENTION_S that are not their card's newest and that no render,
      acknowledgement or action token references.
    Kept on purpose: delivered renders and their parts/attempts (proof of
    what was shown, read by stats and reconcile), command_receipts
    (approval, stamp, dictionary and update provenance and command
    idempotency), notification_acknowledgements (human action record),
    thread_read_marks and message_reaction_actor_fetch (one current-state
    row per thread/message, not a log), message_revisions (the edit audit trail), done/failed
    fetch_jobs (dedupe and state markers: reply reconciliation, the
    semantic scheduler row, QC gating), every other outbox kind and every
    other artifact kind (fingerprint caches, evaluation id references), except
    prior-generation patient_rollup rows beyond the newest fallback kept
    for each patient."""
    now = time.time() if now is None else now
    cutoff = now - RETENTION_S
    tables = _tables(con)
    out = {}
    if "runs" in tables:
        out["runs"] = _delete_batched(
            con, "runs", "started_at < ? AND status IS NOT 'running' "
            "AND run_id NOT IN (SELECT MAX(run_id) FROM runs GROUP BY status)",
            (cutoff,))
    if "read_marks" in tables:
        out["read_marks"] = _delete_batched(
            con, "read_marks", "marked_at < ?", (cutoff,))
    if "notify_outbox" in tables:
        kinds = ",".join("?" * len(RETAINED_ALERT_KINDS))
        out["alerts"] = _delete_batched(
            con, "notify_outbox",
            f"kind IN ({kinds}) AND state IN ('accepted','suppressed') "
            "AND created_at < ? AND COALESCE(updated_at, created_at) < ? "
            f"AND {_outbox_refs(con, tables)}",
            (*RETAINED_ALERT_KINDS, cutoff, cutoff))
    out["unsent_renders"] = _prune_unsent_renders(con, cutoff, tables)
    if {"notification_view_manifests", "notification_renders",
            "notification_acknowledgements",
            "notification_action_tokens"} <= tables:
        out["view_manifests"] = _delete_batched(
            con, "notification_view_manifests",
            "created_at < ? AND manifest_id < (SELECT MAX(m.manifest_id) "
            "FROM notification_view_manifests m "
            "WHERE m.card_id=notification_view_manifests.card_id) "
            "AND manifest_id NOT IN (SELECT manifest_id FROM notification_renders "
            "WHERE manifest_id IS NOT NULL) "
            "AND manifest_id NOT IN (SELECT manifest_id "
            "FROM notification_acknowledgements) "
            "AND manifest_id NOT IN (SELECT need_manifest_id "
            "FROM notification_action_tokens WHERE need_manifest_id IS NOT NULL)",
            (cutoff,))
    if "artifacts" in tables:
        out["drain_runs"] = _delete_batched(
            con, "artifacts", "kind='semantic_drain_run' AND created_at < ?",
            (now - DRAIN_RUN_KEEP_S,))
        out["usage_receipts"] = _prune_semantic_usage(con, now - USAGE_KEEP_S)
        out["cloud_usage_receipts"] = _prune_cloud_usage(con, now - CLOUD_USAGE_KEEP_S)
        out["patient_rollups"] = _delete_batched(
            con, "artifacts", "kind='patient_rollup' AND created_at < ? AND artifacts.project_id IS NOT NULL AND NOT "
            + current_meta_pred("meta")
            + " AND artifacts.artifact_id < (SELECT MAX(prev.artifact_id) FROM artifacts prev "
            "WHERE prev.kind='patient_rollup' AND prev.project_id=artifacts.project_id AND NOT "
            + current_meta_pred("prev.meta") + ")",
            (now - ROLLUP_HISTORY_KEEP_S,))
        invalidated = ("CASE WHEN json_valid(meta) THEN "
                       "json_extract(meta,'$.invalidated') IS 1 ELSE 0 END")
        superseded = ("EXISTS(SELECT 1 FROM artifacts newer WHERE newer.kind=artifacts.kind "
                      "AND newer.project_id IS artifacts.project_id "
                      "AND newer.message_id IS artifacts.message_id "
                      "AND newer.artifact_id > artifacts.artifact_id AND "
                      + _replacement_identity_sql() + ")")
        # dead when the capture path invalidated it or its inference generation
        # rotated, and proven replaced once a newer row of the same kind, scope
        # and logical unit exists — both conditions together, so a message whose
        # reprocessing is still queued keeps its only extraction state
        out["analysis_artifacts"] = _delete_batched(
            con, "artifacts",
            "kind IN (" + ",".join("?" for _ in ANALYSIS_ARTIFACT_KINDS) + ") AND created_at < ? AND ("
            + invalidated + " OR NOT " + current_meta_pred("meta") + ") AND " + superseded,
            (*ANALYSIS_ARTIFACT_KINDS, now - ANALYSIS_ARTIFACT_KEEP_S))
    return out

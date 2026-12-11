"""Persist bounded extraction failures and source-bound work leases."""
import contextlib
import json
import os
import sqlite3
import time
import writer_lock
import inference_version as inference
import bounded_http
import cloud_request_guard
import cloud_usage_record
from clinical_chunking import PLAN_VERSION
import local_llm
from llm_retry import CONGESTION_RETRY_S, congestion_exemption, exemption_count_select
import mcs_util
from mcs_queries import (current_extract_pred,
                         json_or_null)
from mcs_util import loads_dict
from writer_lock import acquire_run_lock

from extract_llm_call_context import (
    _opener_request,
)
from extract_llm_context import (
    _chunk_context,
    _frame_meta,
    _thread_context,
)
from extract_llm_progress import (
    cloud_completion_any,
)
from extract_llm_proofs import (
    _checkpoint_identity,
    _delete_checkpoint_keys_tx,
    _verify_atomic_witness,
)
from extract_llm_provider import (
    _actual_model,
    _resolved_llm,
)
from extract_llm_qc import (
    _AUTO_RETRY_SQL,
    _prior_extract,
)
from extract_llm_selection import (
    _selection_sql,
    cloud_lane_sql,
)
from extract_llm_source_contract import (
    EXTRACT_VERSION,
    KIND,
    REVIVE_COOLDOWN_S,
    REVIVE_MAX,
    REVIVE_PER_INPUT,
    TIMEOUT,
    _EXTRACT_LEASE_S,
    _INFERENCE_VERSION,
    _PREPARE_HOLD_S,
    _owns_current_source,
    _source_writable,
    _writer_current,
    _writer_current_diagnostic,
)
from extract_llm_store import (
    _record_hold_tx,
)

def _llm_up(deadline: float | None = None) -> bool:
    try:
        status, _headers, raw = _opener_request(
            local_llm.probe_urls(_resolved_llm()[0])[0], "GET", None, 3, deadline)
        return status == 200 and len(raw) <= bounded_http.MAX_RESPONSE_BYTES
    except (OSError, ValueError):
        return False


def _failure_observation(value):
    """Bounded fixed-shape failure metadata; no source text or provider response text."""
    if not isinstance(value, dict):
        return None
    out = {}
    for key in ("failure_reason", "fallback_code", "refusal_stage", "refusal_code"):
        item = value.get(key)
        if type(item) is str and len(item) <= 64 and all(c in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in item):
            out[key] = item
    chunk = value.get("failed_chunk")
    if type(chunk) is str and len(chunk) <= 16 and chunk.isdigit():
        out["failed_chunk"] = chunk
    issues = value.get("repair_issues")
    if isinstance(issues, dict) and len(issues) <= 32:
        clean = {}
        for key, count in issues.items():
            if (type(key) is str and len(key) <= 64 and all(c in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in key)
                    and type(count) is int and 0 <= count <= 1000000):
                clean[key] = count
        if clean:
            out["repair_issues"] = clean
    receipts = value.get("cloud_receipt_ids")
    if isinstance(receipts, list):
        clean = [item for item in receipts[:8]
                 if type(item) is str and len(item) == 32 and all(c in "0123456789abcdef" for c in item)]
        if clean:
            out["cloud_receipt_ids"] = clean
    return out or None


# A congestion-observed timeout retries soon and free of the attempt
# ceiling only this many times per body; beyond it the failure is charged
# like any other so a permanently slow server cannot retry forever.


def _fail_tx(ledger, r, attempts: int, auto_retry: int = 0, *, scoped_cleanup=False, result_witness=None,
             congestion_exempt: bool = False, congestion_count: int = 0):
    """In-transaction error artifact insert — caller holds `with
    ledger.db` AND has already cleared prior error rows in the same tx.
    extract_version is stamped so a prior schema version's permanent
    failure never blocks the current version's retry budget."""
    if not ledger.db.in_transaction:
        ledger.db.execute("BEGIN IMMEDIATE")
    meta = {inference.VERSION_KEY: _INFERENCE_VERSION, "hash": r["content_hash"], "error": True,
            "extract_version": EXTRACT_VERSION,
            "attempts": attempts + 1,
            "next_try": time.time() + min(3600, 300 * (attempts + 1))}
    if congestion_exempt:
        # observed contention caused this timeout: the ceiling never moves,
        # the exemption count does, and the row returns soon instead of
        # walking the escalation back into the same congested hour
        meta["attempts"] = attempts
        meta["next_try"] = time.time() + CONGESTION_RETRY_S
    if congestion_count:
        # the spent cap rides on charged rows too: past the cap every
        # congested failure charges like any other instead of restarting
        # a fresh free series after each charge
        meta["congestion_exemptions"] = congestion_count
    if any(key not in r.keys() for key in ("parent_id", "posted_at", "posted_at_ts")):
        source = ledger.db.execute("SELECT * FROM messages WHERE message_id=? AND content_hash=?",
                                   (r["message_id"], r["content_hash"])).fetchone()
        if source is not None:
            r = {**dict(source), **dict(r)}
    if not _source_writable(ledger.db, r):
        return
    actual_model = _actual_model(r)
    can_bind = all(key in r.keys() for key in ("parent_id", "posted_at", "posted_at_ts"))
    context = (r["_context"] if "_context" in r.keys() else _thread_context(ledger.db, r)) if can_bind else None
    meta.update(actual_model=actual_model, plan_version=PLAN_VERSION,
                context_binding=_chunk_context(r, context) if can_bind else None)
    meta.update(_frame_meta(r))
    if auto_retry:
        meta["auto_retry"] = auto_retry
    observation = _failure_observation(r.get("_failure_observation") if isinstance(r, dict) else None)
    if observation is not None:
        meta["failure_observation"] = observation
    content_json = json.dumps({"_model": actual_model, "_error": True}, ensure_ascii=False)
    meta_json = json.dumps(meta, ensure_ascii=False)
    created_at = time.time()
    cur = ledger.db.execute(
        "INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (KIND, r['project_id'], r['message_id'], content_json, actual_model, meta_json, created_at))
    if cur.rowcount != 1:
        raise RuntimeError('extract_insert_unverified')
    witness = {'artifact_id': cur.lastrowid, 'kind': KIND, 'project_id': r['project_id'],
               'message_id': r['message_id'], 'content': content_json, 'model': actual_model,
               'meta': meta_json, 'created_at': created_at}
    _verify_atomic_witness(ledger.db, r, [witness])
    if result_witness is not None:
        result_witness.append(witness)
    if meta["attempts"] >= 5:
        prior = _prior_extract(ledger.db, r)
        if prior and (loads_dict(prior["meta"]).get("extract_version") != EXTRACT_VERSION
                      or not inference.is_current(loads_dict(prior["meta"]), target=_INFERENCE_VERSION)):
            hold_witness = _record_hold_tx(ledger, r, prior, "attempts_exhausted", remove_chunks=not scoped_cleanup)
            if result_witness is not None:
                result_witness.extend(hold_witness)
            return True
    return False


def revive_failed(ledger, now: float | None = None) -> dict:
    """Re-open exhausted current-version error rows for one more try."""
    now = time.time() if now is None else now
    out = {"revived": 0, "skipped_cap": 0}
    if not _writer_current():
        return out
    # capped rows are excluded BEFORE the LIMIT — selecting them first
    # let a capped prefix starve every eligible row behind it
    rows = ledger.db.execute(
        "SELECT artifact_id,meta,kind,project_id,message_id,created_at,content,model FROM artifacts WHERE kind=? "
        "AND EXISTS (SELECT 1 FROM messages m WHERE m.message_id=artifacts.message_id "
        "AND (artifacts.project_id IS NULL OR artifacts.project_id=m.project_id)) "
        "AND typeof(content)='text' AND length(content)<=262144 "
        "AND (model IS NULL OR (typeof(model)='text' AND length(model)<=32768)) "
        "AND " + inference.current_meta_pred("meta", target=_INFERENCE_VERSION) + " AND json_valid(meta) AND json_extract(meta,'$.error')=1 "
        "AND COALESCE(json_extract(meta,'$.invalidated'),0)=0 "
        "AND COALESCE(json_extract(meta,'$.extract_version'),0)=? "
        "AND COALESCE(json_extract(meta,'$.attempts'),0)>=5 "
        "AND created_at<=? AND " + _AUTO_RETRY_SQL + "<? "
        "ORDER BY created_at LIMIT ?",
        (KIND, EXTRACT_VERSION, now - REVIVE_COOLDOWN_S,
         REVIVE_PER_INPUT, REVIVE_MAX * 4)).fetchall()
    out["skipped_cap"] = ledger.db.execute(
        "SELECT COUNT(*) FROM artifacts WHERE kind=? "
        "AND EXISTS (SELECT 1 FROM messages m WHERE m.message_id=artifacts.message_id "
        "AND (artifacts.project_id IS NULL OR artifacts.project_id=m.project_id)) "
        "AND typeof(content)='text' AND length(content)<=262144 "
        "AND (model IS NULL OR (typeof(model)='text' AND length(model)<=32768)) "
        "AND " + inference.current_meta_pred("meta", target=_INFERENCE_VERSION) + " AND json_valid(meta) AND json_extract(meta,'$.error')=1 "
        "AND COALESCE(json_extract(meta,'$.invalidated'),0)=0 "
        "AND COALESCE(json_extract(meta,'$.extract_version'),0)=? "
        "AND COALESCE(json_extract(meta,'$.attempts'),0)>=5 "
        "AND created_at<=? AND " + _AUTO_RETRY_SQL + ">=?",
        (KIND, EXTRACT_VERSION, now - REVIVE_COOLDOWN_S,
         REVIVE_PER_INPUT)).fetchone()[0]
    for row in rows:
        if out["revived"] >= REVIVE_MAX:
            break
        try:
            meta = json.loads(row["meta"])
        except (ValueError, TypeError, RecursionError):
            continue
        n = meta.get("auto_retry")
        n = n if type(n) is int and n >= 0 else 0
        if n >= REVIVE_PER_INPUT:
            out["skipped_cap"] += 1
            continue
        meta.update({"attempts": 4, "next_try": now, "auto_retry": n + 1})
        updated_meta = json.dumps(meta, ensure_ascii=False)
        with ledger.db:
            if not _writer_current(full=True):
                ledger.db.rollback()
                return out
            cur = ledger.db.execute(
                "UPDATE artifacts SET meta=? WHERE artifact_id=? AND meta=? AND kind IS ? "
                "AND project_id IS ? AND message_id IS ? AND created_at IS ? AND content IS ? AND model IS ? "
                "AND EXISTS (SELECT 1 FROM messages m WHERE m.message_id=artifacts.message_id "
                "AND (artifacts.project_id IS NULL OR artifacts.project_id=m.project_id))",
                (updated_meta, row["artifact_id"], row["meta"], row["kind"], row["project_id"],
                 row["message_id"], row["created_at"], row["content"], row["model"]))
            if cur.rowcount and ledger.db.execute(
                "SELECT 1 FROM artifacts WHERE artifact_id=? AND meta IS ? AND kind IS ? "
                "AND project_id IS ? AND message_id IS ? AND created_at IS ? AND content IS ? AND model IS ? "
                "AND EXISTS (SELECT 1 FROM messages m WHERE m.message_id=artifacts.message_id "
                "AND (artifacts.project_id IS NULL OR artifacts.project_id=m.project_id))",
                (row["artifact_id"], updated_meta, row["kind"], row["project_id"],
                 row["message_id"], row["created_at"], row["content"], row["model"])).fetchone() is None:
                raise RuntimeError("extract_revive_unverified")
            if not _writer_current(full=True):
                ledger.db.rollback()
                return out
        # Another drainer/revival may have changed or removed the snapshot.
        out["revived"] += cur.rowcount
    return out


def _error_congestion_exemptions(ledger, mid: int, content_hash) -> int:
    """Highest congestion-exemption count on the message's CURRENT-version
    error rows for THIS body — the per-input cap of free congestion retries,
    mirroring _error_attempts."""
    safe = json_or_null("a.meta")
    return ledger.db.execute(
        exemption_count_select(
            "FROM artifacts a JOIN messages m ON m.message_id=a.message_id ", safe)
        + "WHERE a.kind=? AND a.message_id=? "
        + current_extract_pred("a", "m", content=False, error_check=False, inference_target=_INFERENCE_VERSION)
        + f" AND json_extract({safe},'$.error')=1 "
        f"AND COALESCE(json_extract({safe},'$.extract_version'),0)=? "
        f"AND json_extract({safe},'$.hash')=?",
        (KIND, mid, EXTRACT_VERSION, content_hash)).fetchone()[0] or 0


def _fail(ledger, r, attempts: int, *, lease=None, congestion_exempt: bool = False):
    """Record an error artifact with retry metadata — a transient failure
    must retry later, a permanent one must stop (Oracle B21). Prior
    error rows are folded in, not stacked."""
    if ledger.db.in_transaction:
        return
    with ledger.db:
        if not ledger.db.in_transaction:
            ledger.db.execute("BEGIN IMMEDIATE")
        if not _source_writable(ledger.db, r):
            return
        if lease is not None and not _owns_current_source(ledger, r, lease):
            return
        if lease is not None:
            size, layout, identities = _checkpoint_identity(
                ledger.db, r, r.get("_context"), r["_chunk_size"])
            if (size != r["_chunk_size"] or layout != r.get("_checkpoint_layout")
                    or identities != r.get("_checkpoint_identity") or r.get("_checkpoint_conflict")):
                return
        prev = _error_attempts(ledger, r["message_id"], r["content_hash"])
        revived = _error_auto_retry(ledger, r["message_id"],
                                    r["content_hash"])
        # the exemption cap is decided here, not by the caller: once the
        # body's free congestion retries are spent the failure charges the
        # ceiling like any other, so a permanently slow server walks the
        # row to the same permanent stop as before
        # the spent count is read for every failure, congested or not: a
        # quiet failure in the middle must not restart the free series
        exempted = _error_congestion_exemptions(ledger, r["message_id"], r["content_hash"])
        # the one shared decision (llm_retry.congestion_exemption) caps the
        # free series for extract and semantic alike; a quiet failure only
        # carries the count, never spends it
        exempt_now, exempt_count = (congestion_exemption(exempted)
                                    if congestion_exempt else (False, exempted))
        _clear_error_tx(ledger, r["message_id"], r["project_id"])
        if not _source_writable(ledger.db, r):
            raise RuntimeError("extract_source_changed_during_write")
        witness = []
        held = _fail_tx(ledger, r, max(attempts, prev), revived, scoped_cleanup=lease is not None,
                        result_witness=witness,
                        congestion_exempt=bool(exempt_now),
                        congestion_count=exempt_count)
        if held and lease is not None:
            _delete_checkpoint_keys_tx(ledger.db, r, r.get("_context"), identities.keys())
        if not witness:
            raise RuntimeError("extract_insert_unverified")
        _verify_atomic_witness(ledger.db, r, witness)
        observation = r.get("_failure_observation") if isinstance(r, dict) else None
        fallback = observation.get("fallback_code") if isinstance(observation, dict) else None
        if fallback in {"cloud_validation_failed", "cloud_invalid_response",
                        "cloud_incomplete_response", "cloud_repair_invalid"}:
            for reservation in r.get("_cloud_failure_reservations") or []:
                cloud_usage_record.record_validation_failure_tx(
                    ledger, reservation,
                    failure_reason=observation.get("failure_reason") or fallback,
                    repair_issues=observation.get("repair_issues"))


def _error_auto_retry(ledger, mid: int, content_hash) -> int:
    """Periodic revivals already spent on this body hash under the CURRENT
    extract version (0 for a new body or version) — carried so a refail
    keeps the per-input cap without an older version's spent revivals
    blocking the current version's budget."""
    safe = json_or_null("a.meta")
    return ledger.db.execute(
        f"SELECT COALESCE(MAX(CASE WHEN json_type({safe},'$.auto_retry')='integer' "
        f"THEN json_extract({safe},'$.auto_retry') ELSE 0 END),0) "
        "FROM artifacts a JOIN messages m ON m.message_id=a.message_id "
        "WHERE a.kind=? AND a.message_id=? "
        + current_extract_pred("a", "m", content=False, error_check=False, inference_target=_INFERENCE_VERSION)
        + f" AND json_extract({safe},'$.error')=1 "
        f"AND COALESCE(json_extract({safe},'$.extract_version'),0)=? "
        f"AND json_extract({safe},'$.hash')=?",
        (KIND, mid, EXTRACT_VERSION, content_hash)).fetchone()[0] or 0


def _error_attempts(ledger, mid: int, content_hash) -> int:
    """Highest attempts count on the message's CURRENT-version error
    rows for THIS body — read inside the write tx so a concurrent
    writer's row isn't rolled back to a stale count. Stale rows of an
    older body hash may linger until the next sweep; they must not
    fold into the fresh body's budget (mirrors _error_auto_retry)."""
    safe = json_or_null("a.meta")
    return ledger.db.execute(
        f"SELECT COALESCE(MAX(CASE WHEN json_type({safe},'$.attempts')='integer' "
        f"AND json_extract({safe},'$.attempts')>=0 THEN json_extract({safe},'$.attempts') ELSE 0 END),0) "
        "FROM artifacts a JOIN messages m ON m.message_id=a.message_id "
        "WHERE a.kind=? AND a.message_id=? "
        + current_extract_pred("a", "m", content=False, error_check=False, inference_target=_INFERENCE_VERSION)
        + f" AND json_extract({safe},'$.error')=1 "
        f"AND COALESCE(json_extract({safe},'$.extract_version'),0)=? "
        f"AND json_extract({safe},'$.hash')=?",
        (KIND, mid, EXTRACT_VERSION, content_hash)).fetchone()[0]


def _clear_error_tx(ledger, mid: int, project_id: int):
    ledger.db.execute(
        "DELETE FROM artifacts WHERE kind=? AND message_id=? AND (project_id IS NULL OR project_id=?) "
        "AND " + inference.current_meta_pred("meta", target=_INFERENCE_VERSION) + " AND json_valid(meta) AND json_extract(meta,'$.error')=1",
        (KIND, mid, project_id))


@contextlib.contextmanager
def _write_lock(enabled: bool, wait_s: float = 60, *, deadline=None):
    """Hold the run lock only across a DB write when `enabled`, waiting
    up to ``wait_s`` seconds for it.

    The tick holds the lock outside local transport, so it passes False.
    The standalone --all backlog drainer passes True so it
    never holds the lock longer than a single write — holding it across
    the whole backlog would starve the 10-min tick for days.

    Only result writes go through this lock: ``_commit``, ``_fail`` and
    the QC/thin/human re-mints. The drainer's other writes are lockless
    on purpose — claim leases (a cross-process fence of their own),
    rule-only ``extract_v1``/prefilter markers and chunk checkpoints.
    Claim renewal checks the owner token, lease and source hash; release
    checks the owner token and lease. Other writes use their respective
    source and generation guards. Taking the lock per row (up to 60 s
    each) while leases are held would stall the drainer for no proven gain."""
    fd = None
    if enabled and (deadline is None or time.monotonic() < deadline):
        # Poll at the shared RUN_LOCK_POLL_S like every other run-lock
        # waiter: a holder of a finished (often paid) result must not lose
        # each released window to faster-polling waiters.
        fd, _ = writer_lock.poll_run_lock(wait_s, acquire=lambda: acquire_run_lock(), clock=time,
                                          deadline=deadline)
    try:
        if enabled and fd is None:
            writer_lock.record_writer_refusal("run_lock_not_acquired", "write_lock")
        yield (fd is not None or not enabled) and _writer_current_diagnostic(full=enabled)
    finally:
        if fd is not None:
            os.close(fd)


def _claim(ledger, r, lease_s: float = _EXTRACT_LEASE_S, *, lease_for=None,
           input_bound: bool = False) -> float | None:
    """Atomically claim a pending row via a fetch_jobs lease (F14).
    Returns this worker's lease expiry on success, None when another
    worker's live lease already covers the row — the ON CONFLICT
    conditional update is a single statement, so the check-and-set is
    race-free. ``lease_for(ledger)``, when given, decides the lease length
    inside the same writer transaction (its reads see what the claim writes
    against). ``input_bound`` marks a wait for an input-stable refusal: the
    claim records the row's source binding and any later claim replaces it
    once that binding changed, even under the same body hash."""
    if ledger.db.in_transaction:
        return None
    ledger.db.execute("BEGIN IMMEDIATE")
    try:
        if not _source_writable(ledger.db, r):
            ledger.db.commit()
            return None
        if isinstance(r, dict) and r.get('_cloud_mode') in ('on', 'shadow'):
            now = time.time()
            terminal_loss = r.get('_terminal_cloud_loss') in cloud_request_guard.TERMINAL_LOSS_CODES
            followup = bool(r.get('_required_cloud_contract'))
            # The lane's own filter is re-read here, so the claim admits exactly
            # what selection would admit now (QC window, settled QC rows, or the
            # terminal-loss handoff a local pass selected).
            lane_sql, lane_params = cloud_lane_sql(now) if followup else ('', ())
            current = ledger.db.execute(
                _selection_sql(ledger.db, 'DESC', ' AND m.message_id=?' + lane_sql,
                               cloud_followup=followup, terminal_cloud_loss=terminal_loss),
                (r['message_id'], *lane_params, None, 1, 0, now, now, 1)).fetchone()
            if (r.get('_required_cloud_contract') and cloud_completion_any(ledger.db, r)[0] is not None):
                ledger.db.commit()
                return None
            if current is None or any(current[key] != r.get(key)
                                      for key in ('qc_src', 'qc_cloud', 'thin_src', 'human_src', 'attempts')):
                ledger.db.commit()
                return None
        binding = None
        if isinstance(r, dict):
            from inference_dependency_loss import source_binding
            binding = r['_source_binding'] = source_binding(ledger.db, r['project_id'], r['message_id'])
        if lease_for is not None:
            lease_s = lease_for(ledger)
        now = time.time()
        lease = now + lease_s
        token = os.urandom(16).hex() if isinstance(r, dict) else None
        payload = {inference.VERSION_KEY: _INFERENCE_VERSION, "hash": r["content_hash"],
                   "ver": EXTRACT_VERSION, "owner_token": token}
        if input_bound and mcs_util.valid_hash(binding):
            payload["binding"] = binding
        # Only a bound wait is replaced on a changed binding; a live lease or a
        # paid-unknown hold carries none and keeps the expiry/hash rule.
        cur = ledger.db.execute("""
      INSERT INTO fetch_jobs(kind,project_id,message_id,
        parent_id,payload,state,next_try,created_at,updated_at)
      VALUES('extract_claim',?,?,NULL,?,'pending',?,?,?)
      ON CONFLICT(kind,project_id,message_id) DO UPDATE SET
        payload=excluded.payload,state='pending',
        next_try=excluded.next_try,updated_at=excluded.updated_at
      WHERE fetch_jobs.next_try <= ?
         OR (CASE WHEN json_valid(fetch_jobs.payload)
                  AND json_extract(fetch_jobs.payload,'$.hash') IS NOT NULL
                  AND ? IS NOT NULL
             THEN json_extract(fetch_jobs.payload,'$.hash') IS NOT ?
             ELSE 0 END)
         OR (CASE WHEN json_valid(fetch_jobs.payload)
                  AND json_extract(fetch_jobs.payload,'$.binding') IS NOT NULL
                  AND ? IS NOT NULL
             THEN json_extract(fetch_jobs.payload,'$.binding') IS NOT ?
             ELSE 0 END)
        """, (r["project_id"], r["message_id"], json.dumps(payload),
              lease, now, now, now, r["content_hash"], r["content_hash"], binding, binding))
        ledger.db.commit()
    except BaseException:
        try:
            ledger.db.rollback()
        except sqlite3.Error:
            pass
        raise
    if cur.rowcount > 0 and isinstance(r, dict):
        r["_claim_token"] = token
        r["_current_lease"] = lease
    return lease if cur.rowcount > 0 else None


def _release(ledger, r, lease: float | None):
    """Release our lease, or keep it as the bounded wait a refusing path decided, under its exact owner fence.
    The next_try equality guard keeps a replacement claim alive."""
    if lease is None or ledger.db.in_transaction:
        return
    token = r.get("_claim_token") if isinstance(r, dict) else None
    hold = r.pop("_commit_hold", False) if isinstance(r, dict) else False
    bound = r.pop("_hold_input_bound", False) is True if isinstance(r, dict) else False
    if hold:
        # Keep this owner's claim as a bounded wait after a refusal; checking
        # the occurrence and updating its lease share one writer transaction.
        # A positive number carries the wait decided by the refusing path;
        # a bare flag keeps the short prepare hold. An input-bound hold also
        # records the claim-time source binding, so a changed source releases
        # it at the next selection (see _claim's input_bound).
        hold_s = hold if type(hold) in (int, float) and hold > 0 else _PREPARE_HOLD_S
        ledger.db.execute("BEGIN IMMEDIATE")
        try:
            if (mcs_util.valid_hash(r.get("_source_binding")) and type(token) is str and token
                    and _source_writable(ledger.db, r) and _owns_current_source(ledger, r, lease)):
                now = time.time()
                held = ledger.db.execute(
                    "UPDATE fetch_jobs SET next_try=?,updated_at=?,payload=CASE WHEN ? "
                    "THEN json_set(payload,'$.binding',?) ELSE payload END WHERE kind='extract_claim' "
                    "AND project_id=? AND message_id=? AND next_try=? AND next_try>? "
                    "AND CASE WHEN json_valid(payload) THEN json_extract(payload,'$.owner_token') END IS ?",
                    (now + hold_s, now, bound, r["_source_binding"], r["project_id"], r["message_id"],
                     lease, now, token))
                if held.rowcount:
                    ledger.db.commit()
                    return
        except BaseException:
            ledger.db.rollback()
            raise
        # A changed source or expired claim follows the existing exact-owner
        # cleanup, without holding the replacement occurrence or another owner.
    try:
        ledger.db.execute(
            "DELETE FROM fetch_jobs WHERE kind='extract_claim' "
            "AND project_id=? AND message_id=? AND next_try=? "
            "AND CASE WHEN json_valid(payload) THEN json_extract(payload,'$.owner_token') END IS ?",
            (r["project_id"], r["message_id"], lease, token))
        ledger.db.commit()
    except BaseException:
        try:
            ledger.db.rollback()
        except sqlite3.Error:
            pass
        raise


def _renew(ledger, r, lease: float) -> float | None:
    """Extend OUR lease on a carried result so the context units it
    waits through cannot outlive the claim; None when the lease was
    lost (lapsed and re-claimed) or the body changed underneath — the
    result is then dropped so the live claim stops hiding the new body
    from selection."""
    if ledger.db.in_transaction:
        return None
    now = time.time()
    # must outlast one 900 s context unit plus _CARRY_MARGIN_S, or the
    # next settle drops it; same length as a fresh claim
    new = max(lease, now + _EXTRACT_LEASE_S + TIMEOUT + 30)
    token = r.get("_claim_token") if isinstance(r, dict) else None
    try:
        cur = ledger.db.execute(
            "UPDATE fetch_jobs SET next_try=?, updated_at=? "
            "WHERE kind='extract_claim' AND project_id=? AND message_id=? "
            "AND next_try=? AND next_try>? "
            "AND CASE WHEN json_valid(payload) THEN json_extract(payload,'$.owner_token') END IS ? "
            "AND EXISTS (SELECT 1 FROM messages m "
            "WHERE m.message_id=fetch_jobs.message_id "
            "AND m.project_id=fetch_jobs.project_id AND m.content_hash=?)",
            (new, now, r["project_id"], r["message_id"], lease, now, token, r["content_hash"]))
        ledger.db.commit()
    except BaseException:
        try:
            ledger.db.rollback()
        except sqlite3.Error:
            pass
        raise

    if cur.rowcount > 0 and isinstance(r, dict):
        r["_current_lease"] = new
        if "_cloud_lease" in r:
            r["_cloud_lease"] = new
    return new if cur.rowcount > 0 else None

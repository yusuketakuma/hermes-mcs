"""Patient context quality claims, original answers and publication receipts."""
import json
import math
import os
import sqlite3
import threading
import patient_context_artifacts as context_artifacts
from mcs_util import loads_dict, strict_json, valid_hash
from inference_version import CURRENT_VERSION, VERSION_KEY, current_meta_pred, read_version
import patient_context_plan as context_plan
import patient_context_refresh_state


# A patient outside Jev's patient scope publishes like an install without Jev: its
# quality check is recorded as not performed for this reason.
OUT_OF_SCOPE = "out_of_scope"


def _quality_scope_allowed(db, pid, cfg, sources=None):
    """Keep validated policy and canonical provenance separate from notification modes."""
    from mcs_queries import paused
    from semantic_policy import jev_scope_policy
    # Jev's patient scope never blocks a record: outside it, the check is skipped (OUT_OF_SCOPE).
    policy, errors = jev_scope_policy(cfg)
    if errors or paused(db, pid):
        return False
    if sources is None:
        return True
    canonical = policy["fact_source"] == "canonical"
    return all(bool(source.get("canonical_context")) == canonical
               for source in sources if context_plan.source_usable(source) and source["source"] == "chat")


def _has_prior_quality_failure(db, pid, *, purpose=None):
    kinds = ((patient_context_refresh_state.QUALITY_FAIL, patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY_FAIL, {'purpose': 'source'})) if purpose is None
             else (patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY_FAIL, {'purpose': purpose}),))
    return db.execute('SELECT 1 FROM artifacts WHERE project_id=? AND kind IN ('
                      + ','.join('?' for _ in kinds) + ') LIMIT 1', (pid, *kinds)).fetchone() is not None


def _summary_quality_failure_recorded(db, pid):
    """Whether any summary-purpose failure row exists, before its input can be compared."""
    return db.execute("SELECT 1 FROM artifacts WHERE project_id=? AND kind=? LIMIT 1",
                      (pid, patient_context_refresh_state.QUALITY_FAIL)).fetchone() is not None


def _strict_meta(raw):
    try:
        meta = strict_json(raw)
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return None
    return meta if isinstance(meta, dict) else None


def _summary_prior_quality_failure(db, pid, input_key):
    """Whether an unresolved summary failure belongs to this exact quality input.

    ``input_key`` may be the key recomputable for the publication scope together with
    the whole-patient representation used before scoped publication. Those aliases are
    representations of the same quality input; failure rows outside all of them belong
    to a changed input. A failure row whose metadata cannot prove its input is adverse
    evidence for every later overview: ignoring it would let a corrupted receipt erase
    the fail-closed gate.
    """
    failures = db.execute("SELECT artifact_id,meta FROM artifacts WHERE project_id=? AND kind=?",
                          (pid, patient_context_refresh_state.QUALITY_FAIL)).fetchall()
    if not failures:
        return False
    if valid_hash(input_key):
        input_keys = {input_key}
    elif (isinstance(input_key, (list, tuple)) and input_key
            and all(valid_hash(key) for key in input_key)):
        input_keys = set(input_key)
    else:
        return True
    relevant = []
    for artifact_id, raw in failures:
        meta = _strict_meta(raw)
        if (meta is None or not valid_hash(meta.get("input_key"))
                or (VERSION_KEY in meta and read_version(meta) is None)):
            return True
        if read_version(meta) != CURRENT_VERSION or meta["input_key"] not in input_keys:
            continue
        if not valid_hash(meta.get("candidate_key")):
            return True
        relevant.append((artifact_id, meta["input_key"], meta["candidate_key"]))
    if not relevant:
        return False
    passes = []
    for artifact_id, raw in db.execute("SELECT artifact_id,meta FROM artifacts WHERE project_id=? AND kind=?",
                                       (pid, patient_context_refresh_state.QUALITY_PASS)):
        meta = _strict_meta(raw)
        if (meta is not None and read_version(meta) == CURRENT_VERSION
                and meta.get("input_key") in input_keys and valid_hash(meta.get("candidate_key"))):
            passes.append((artifact_id, meta["input_key"], meta["candidate_key"]))
    return any(not any(pass_id > fail_id and pass_candidate == fail_candidate
                       for pass_id, _pass_input, pass_candidate in passes)
               for fail_id, _fail_input, fail_candidate in relevant)


def _summary_quality_required(db, pid, snapshot, input_key=None):
    """Keep substantive zero-fact sources and unresolved same-input failures subject to summary quality checks."""
    prior = (_summary_prior_quality_failure(db, pid, input_key) if input_key is not None
             else _summary_quality_failure_recorded(db, pid))
    return bool(snapshot['route']['provider']
        and any(context_plan.source_usable(source) for source in snapshot['sources'])
        or prior)


def _profiled_summary_repair_exists(db, pid, input_key):
    for (raw,) in db.execute("SELECT meta FROM artifacts WHERE kind='cloud_usage_reserve' AND project_id=?", (pid,)):
        try:
            meta = strict_json(raw)
        except (TypeError, ValueError, UnicodeError, RecursionError):
            return True
        if not isinstance(meta, dict):
            return True
        owner = meta.get('owner')
        if (meta.get('route') == 'patient_context' and meta.get('unit_key') == 'summary_quality_repair'
                and isinstance(owner, dict) and owner.get('source_sig') == input_key
                and meta.get('profile') is not None):
            return True
    return False


# The confirmed reads below hydrate, bind and prove whole message rows for the
# audit; each returns every column including ``updated_seen``, the maintenance
# stamp a re-observation rewrites on every fetch. Only these reads may drop it
# at this boundary: any other SQL — an explicit ``SELECT updated_seen``, or a
# column merely named updated_seen — keeps raw-value matching.
_SEEN_FULL_READS = frozenset({
    "SELECT m.*,length(m.body_text) AS body_length FROM messages m WHERE project_id=? ORDER BY message_id",
    "SELECT m.*,length(m.body_text) AS body_length FROM messages m "
    "WHERE project_id=? AND message_id=? ORDER BY message_id",
    "SELECT a.content,a.meta,a.model,m.* FROM artifacts a JOIN messages m "
    "ON a.message_id=m.message_id AND (a.project_id IS NULL OR a.project_id=m.project_id) "
    "WHERE a.artifact_id=? AND a.kind='extract_llm'",
    "SELECT * FROM messages WHERE message_id IN (SELECT value FROM json_each(?))",
})


def _seen_narrowed_sql(sql, columns):
    """The confirmed read returning the same rows without ``updated_seen``."""
    if "m.*" in sql:
        return sql.replace("m.*", ",".join("m." + column for column in columns), 1)
    return sql.replace("SELECT *", "SELECT " + ",".join(columns), 1)


class _SeenNarrowingDb:
    """Forward everything to the reader connection except the confirmed reads."""
    __slots__ = ("_db", "_narrowed")

    def __init__(self, db, narrowed):
        self._db = db
        self._narrowed = narrowed

    def execute(self, sql, parameters=()):
        return self._db.execute(self._narrowed.get(sql, sql), parameters)

    def __getattr__(self, name):
        return getattr(self._db, name)


def _quality_read(ledger, deadline, read):
    """Seal the observed rows, keeping the original version fence for unrecordable reads."""
    from patient_context_refresh_sources import _candidate_reader, _scan_writer_wait
    from patient_readiness_witness import Recording

    db = ledger.db
    if db.in_transaction:
        raise RuntimeError("patient_summary_transaction_active")
    clock = patient_context_refresh_state.time.monotonic
    changes = db.total_changes
    witness = None
    if db.execute("PRAGMA database_list").fetchone()[2]:
        try:
            with _candidate_reader(ledger, deadline) as reader:
                with Recording(reader.db) as recording:
                    columns = [row[1] for row in reader.db.execute("PRAGMA table_info(messages)")
                               if row[1] != "updated_seen"]
                    narrowed = {sql: _seen_narrowed_sql(sql, columns) for sql in _SEEN_FULL_READS}
                    reader.db = _SeenNarrowingDb(reader.db, narrowed)
                    value = read(reader)
                    witness = recording.seal()
        except sqlite3.DatabaseError as error:
            if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_AUTH:
                raise
            # An SQL operation outside the recorder's allowlist uses the original read.
    note = patient_context_refresh_state.record_quality_detail
    db.execute("BEGIN")
    try:
        version = db.execute("PRAGMA data_version").fetchone()[0]
        if clock() >= deadline:
            note("deadline")
            raise patient_context_refresh_state.Deferred("patient_summary_quality_lock")
        if witness is None:
            value = read(ledger)
        elif not witness.matches(db, deadline, clock):
            # The separately opened path must describe the writer's own database.
            note("witness_mismatch")
            raise ValueError("patient_summary_quality_source_changed")
    finally:
        db.rollback()

    def stale(own_writes):
        if clock() >= deadline:
            note("deadline")
            return True
        if db.total_changes != changes + own_writes:
            note("own_write_mismatch")
            return True
        return False

    def in_time():
        if clock() < deadline:
            return True
        note("deadline")
        return False

    def matches(own_writes=0):
        nonlocal version
        if stale(own_writes):
            return False
        if db.execute("PRAGMA data_version").fetchone()[0] == version:
            return in_time()
        if witness is None:
            # A read the recorder could not seal has nothing to replay.
            note("version_unwitnessed")
            return False
        # Replay just the SQL observations. Outside a writer, try a fresh read first.
        # Only a commit during that replay needs a reserved snapshot to make progress.
        borrowed = db.in_transaction
        for begin in ("BEGIN", "BEGIN IMMEDIATE"):
            if not borrowed:
                if begin == "BEGIN IMMEDIATE":
                    until = min(deadline, clock() + _QUALITY_LOCK_WAIT_S + patient_context_refresh_state.COMMIT_MARGIN)
                    with _scan_writer_wait(db, until):
                        db.execute(begin)
                else:
                    db.execute(begin)
            try:
                seen = db.execute("PRAGMA data_version").fetchone()[0]
                if not witness.matches(db, deadline, clock):
                    note("witness_mismatch")
                    return False
            finally:
                if not borrowed:
                    db.rollback()
            if stale(own_writes):
                return False
            if borrowed or db.execute("PRAGMA data_version").fetchone()[0] == seen:
                version = seen
                return in_time()
        # Another commit landed during the replay under the reserved snapshot too.
        note("replay_commit")
        return False

    return value, matches


_QUALITY_LOCK_WAIT_S = patient_context_refresh_state.RUN_LOCK_WAIT_S
_QUALITY_FENCE_EVERY_S = 10


def _acquire(current=None, deadline=None):
    """Wait briefly for the run lock: long ticks hold it for minutes, so one
    non-blocking try almost always loses. Ownership and freshness are
    re-checked inside the writer transaction, so a stale wait still fails
    closed."""
    return patient_context_refresh_state.wait_run_lock(
        deadline=deadline, fence=current, fence_every_s=_QUALITY_FENCE_EVERY_S)[0]


def _quality_claim(ledger, pid, input_key, deadline, current):
    """Claim one patient's quality work; inputs are checked inside the writer transaction."""
    if ledger.db.in_transaction:
        raise RuntimeError("patient_summary_transaction_active")
    if not current():
        raise ValueError("patient_summary_quality_source_changed")
    fd = _acquire(current=current, deadline=deadline)
    if fd is None:
        return None
    try:
        if patient_context_refresh_state.time.monotonic() >= deadline:
            return None
        ledger.db.execute("BEGIN IMMEDIATE")
        try:
            if not current():
                raise ValueError("patient_summary_quality_source_changed")
            now = patient_context_refresh_state.time.time()
            # Expired leases have no owner that may still commit. Remove them in
            # this writer transaction so crashed or superseded quality work does
            # not remain as an unstarted pending job forever.
            deleted = ledger.db.execute("DELETE FROM fetch_jobs WHERE kind=? AND next_try<=?",
                                        (patient_context_refresh_state.QUALITY_CLAIM, now)).rowcount
            released, settled = _release_unreleased_tx(ledger.db, now)
            deleted += released
            token = os.urandom(16).hex()
            lease = now + max(1.0, deadline - patient_context_refresh_state.time.monotonic()) + patient_context_refresh_state.CALL_SECONDS + patient_context_refresh_state.COMMIT_MARGIN
            payload = json.dumps({"token": token, "input_key": input_key}, separators=(",", ":"))
            row = ledger.db.execute("""
                INSERT INTO fetch_jobs(kind,project_id,message_id,parent_id,payload,state,next_try,created_at,updated_at)
                VALUES(?,?,0,NULL,?,'pending',?,?,?)
                ON CONFLICT(kind,project_id,message_id) DO UPDATE SET
                  payload=excluded.payload,state='pending',next_try=excluded.next_try,updated_at=excluded.updated_at
                WHERE fetch_jobs.next_try<=?
                """, (patient_context_refresh_state.QUALITY_CLAIM, pid, payload, lease, now, now, now))
            if row.rowcount == 1 and not current(deleted + row.rowcount):
                raise ValueError("patient_summary_quality_source_changed")
            ledger.db.commit()
            _settle_unreleased(settled)
            return (token, lease) if row.rowcount == 1 else None
        except BaseException:
            ledger.db.rollback()
            raise
    finally:
        os.close(fd)


def _quality_owns(db, pid, input_key, claim):
    """Whether the claim still owns this patient's quality work; a lost claim is noted as the stop."""
    owned = _quality_claim_held(db, pid, input_key, claim)
    if not owned:
        patient_context_refresh_state.record_quality_detail("claim_lost")
    return owned


def _quality_claim_held(db, pid, input_key, claim):
    token, lease = claim
    row = db.execute("SELECT payload FROM fetch_jobs WHERE kind=? AND project_id=? "
                     "AND message_id=0 AND next_try=? AND next_try>?",
                     (patient_context_refresh_state.QUALITY_CLAIM, pid, lease, patient_context_refresh_state.time.time())).fetchone()
    return bool(row and loads_dict(row[0]) == {"token": token, "input_key": input_key})


def _quality_integrity(db, pid):
    """Reject malformed quality metadata instead of treating spent work as absent."""
    kinds = {patient_context_refresh_state.QUALITY: ("input_key", "audit_key", "fact_id"),
             patient_context_refresh_state.QUALITY_FAIL: ("input_key", "candidate_key", "failure_key", "audit_key"),
             patient_context_refresh_state.QUALITY_PASS: ("input_key", "candidate_key", "audit_key"),
             patient_context_refresh_state.QUALITY_SKIP: ("input_key", "candidate_key", "audit_key"),
             patient_context_refresh_state.QUALITY_RETRY: ("input_key", "audit_key", "page_key"),
             patient_context_refresh_state.QUALITY_REPAIR: ("input_key", "candidate_key"),
             patient_context_refresh_state.QUALITY_REPAIR_CANDIDATE: ("input_key", "candidate_key", "audit_key", "original_failure_key"),
             patient_context_refresh_state.SOURCE_REPAIR: ("repair_input_key", "source_sig", "source_binding", "original_audit_key", "original_failure_key",
                             "original_chunks_sig", "protected_sig", "original_receipts_sig"),
             patient_context_refresh_state.SOURCE_REPAIR_CANDIDATE: ("repair_input_key", "source_sig", "source_binding", "original_audit_key", "original_failure_key",
                                       "original_chunks_sig", "protected_sig", "original_receipts_sig", "unit_key", "request_fp")}
    kinds.update({patient_context_refresh_state._quality_kind(kind, {"purpose": "source"}): kinds[kind]
                  for kind in (patient_context_refresh_state.QUALITY, patient_context_refresh_state.QUALITY_FAIL, patient_context_refresh_state.QUALITY_PASS, patient_context_refresh_state.QUALITY_RETRY, patient_context_refresh_state.QUALITY_SKIP)})
    for row in db.execute("SELECT kind,CASE WHEN typeof(meta)='text' AND length(meta)<=32768 "
                          "THEN meta END FROM artifacts WHERE project_id=? AND kind IN ("
                          + ",".join("?" for _ in kinds) + ")",
                          (pid, *kinds)):
        try:
            meta = (strict_json(row[1]) if row[0] in (patient_context_refresh_state.QUALITY_SKIP,
                    patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY_SKIP, {"purpose": "source"})) else loads_dict(row[1]))
        except (ValueError, TypeError, UnicodeError, RecursionError):
            raise ValueError("patient_summary_quality_metadata_invalid") from None
        required = kinds[row[0]]
        if row[0] in (patient_context_refresh_state.SOURCE_REPAIR, patient_context_refresh_state.SOURCE_REPAIR_CANDIDATE):
            try:
                local = context_artifacts.repair_backend(meta) == context_artifacts.LOCAL_REPAIR
            except ValueError:
                raise ValueError("patient_summary_quality_metadata_invalid") from None
            if local:
                # A local repair reserved nothing, and ``repair_backend`` refused any reservation key.
                required = tuple(key for key in required if key != "request_fp")
        if (not isinstance(meta, dict) or VERSION_KEY not in meta or read_version(meta) is None
                or any(not valid_hash(meta.get(key)) for key in required)):
            raise ValueError("patient_summary_quality_metadata_invalid")


# Claims this process could not release, as ``(pid, input_key, claim)``: the run lock stayed busy
# or a transaction was open. The next claim or release of this process deletes each one that it
# still owns in its own writer transaction, so a lost release does not leave the patient's
# quality work blocked until the lease ends. An entry whose lease has ended is dropped: the next
# claim deletes expired leases anyway. Runtime state, so lower-case: the loaded code witness
# (``semantic_candidate``) hashes this module's upper-case names as constants.
_unreleased = []
_unreleased_lock = threading.Lock()


def _release_unreleased_tx(db, now):
    """In the caller's writer transaction, delete this process's unreleased claims that still hold.

    Returns the rows deleted and the entries settled, to drop with ``_settle_unreleased`` once
    the transaction commits."""
    with _unreleased_lock:
        pending = list(_unreleased)
    deleted, settled = 0, []
    for entry in pending:
        pid, input_key, claim = entry
        if claim[1] <= now:
            settled.append(entry)
        elif _quality_claim_held(db, pid, input_key, claim):
            deleted += db.execute("DELETE FROM fetch_jobs WHERE kind=? AND project_id=? AND message_id=0",
                                  (patient_context_refresh_state.QUALITY_CLAIM, pid)).rowcount
            settled.append(entry)
    return deleted, settled


def _settle_unreleased(settled):
    with _unreleased_lock:
        _unreleased[:] = [entry for entry in _unreleased if entry not in settled]


def _quality_release(ledger, pid, input_key, claim):
    """End the claim; one that cannot be ended now is left to this process's next claim or release."""
    def leave():
        with _unreleased_lock:
            _unreleased.append((pid, input_key, claim))

    fd = None if ledger.db.in_transaction else _acquire()
    if fd is None:
        leave()
        return
    try:
        try:
            ledger.db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            # A busy database must not replace the unit's committed result: like a busy lock.
            leave()
            return
        try:
            if _quality_claim_held(ledger.db, pid, input_key, claim):
                ledger.db.execute("DELETE FROM fetch_jobs WHERE kind=? AND project_id=? AND message_id=0",
                                  (patient_context_refresh_state.QUALITY_CLAIM, pid))
            _, settled = _release_unreleased_tx(ledger.db, patient_context_refresh_state.time.time())
            ledger.db.commit()
        except sqlite3.OperationalError:
            ledger.db.rollback()
            leave()
            return
        except BaseException:
            ledger.db.rollback()
            raise
    finally:
        os.close(fd)
    _settle_unreleased(settled)


def _quality_answers(db, pid, audit_key, fact_ids, *, purpose="summary", identity=None):
    if purpose == "source":
        import semantic_runtime
        if identity is None or identity.get("audit_key") != audit_key:
            raise ValueError("patient_source_quality_identity_invalid")
        return semantic_runtime.patient_source_question_evidence(db, pid, identity, fact_ids)["answers"]
    return _stored_quality_answers(db, pid, audit_key, fact_ids, purpose=purpose)


def _stored_quality_answers(db, pid, audit_key, fact_ids, *, purpose="summary"):
    """Read at most one immutable judgement for each requested fact."""
    if len(fact_ids) > 12 or len(set(fact_ids)) != len(fact_ids):
        raise ValueError("patient_summary_quality_answers_invalid")
    answers = {}
    for fact_id in fact_ids:
        rows = db.execute("SELECT content FROM artifacts WHERE kind=? AND project_id=? AND "
                          + current_meta_pred("meta", target=patient_context_refresh_state.CURRENT_VERSION)
                          + " AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.audit_key') END=? "
                          "AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.fact_id') END=?",
                          (patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY, {"purpose": purpose}), pid, audit_key, fact_id)).fetchall()
        if len(rows) > 1:
            raise ValueError("patient_summary_quality_answers_ambiguous")
        if rows:
            answer = loads_dict(rows[0][0])
            if (not isinstance(answer, dict) or set(answer) != {"choice", "confidence"}
                    or answer.get("choice") not in ({"supports", "contradicts", "not_supported", "ambiguous"}
                          | ({"complete", "missing"} if purpose == "source" else {"omission_ok", "important_missing"}))
                    or type(answer.get("confidence")) not in (int, float)
                    or not math.isfinite(answer["confidence"]) or not 0 <= answer["confidence"] <= 1):
                raise ValueError("patient_summary_quality_answers_invalid")
            answers[fact_id] = answer
    return answers


_quality_failed = context_artifacts.quality_failed


def _quality_skip_evidence(db, pid, identity, selected, threshold):
    """Reject unresolved or adverse existing answers before accepting a skip."""
    import semantic_runtime
    purpose = identity.get("purpose", "summary")
    prior = (_has_prior_quality_failure(db, pid, purpose='source') if purpose == 'source'
             else _summary_prior_quality_failure(db, pid, identity.get('input_key')))
    if (prior or _quality_failed(db, pid, identity)
            or semantic_runtime.patient_summary_request_problem(
                db, pid, identity, identity["fact_ids"], purpose=purpose)):
        return False
    for offset in range(0, len(identity["fact_ids"]), 12):
        ids = identity["fact_ids"][offset:offset + 12]
        answers = _quality_answers(db, pid, identity["audit_key"], ids, purpose=purpose, identity=identity)
        if any(answer["choice"] != patient_context_refresh_state._quality_expected(identity, fid, selected)
               for fid, answer in answers.items()):
            return False
    return True


def _quality_skip_receipt(db, pid, identity, selected, threshold):
    """Read an identity-bound skip without turning it into an audit PASS."""
    rows = db.execute("SELECT content,meta FROM artifacts WHERE kind=? AND project_id=? AND "
                      + current_meta_pred("meta", target=patient_context_refresh_state.CURRENT_VERSION)
                      + " AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.audit_key') END=?",
                      (patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY_SKIP, identity), pid, identity["audit_key"])).fetchall()
    if len(rows) != 1 or not _quality_skip_evidence(db, pid, identity, selected, threshold):
        return None
    try:
        content, meta = strict_json(rows[0][0]), strict_json(rows[0][1])
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return None
    from semantic_jev import SKIP_REASONS
    reasons = SKIP_REASONS | {OUT_OF_SCOPE}
    if (not isinstance(content, dict) or set(content) != {"status", "reason", "fact_count", "purpose"}
            or content.get("status") != "SKIPPED" or content.get("reason") not in reasons
            or type(content.get("fact_count")) is not int or content["fact_count"] != len(identity["fact_ids"])
            or content.get("purpose") != identity.get("purpose", "summary")
            or not isinstance(meta, dict) or any(meta.get(key) != identity[key]
                for key in ("input_key", "candidate_key", "audit_key"))):
        return None
    return content


def _quality_mark_skipped(ledger, pid, identity, claim, selected, current, threshold, reason, *, deadline=math.inf):
    """Persist a bounded skip only while the source, scope and owner remain current."""
    if not current():
        raise ValueError("patient_summary_quality_source_changed")
    def read(reader):
        if not _quality_skip_evidence(reader.db, pid, identity, selected, threshold):
            raise ValueError("patient_summary_quality_unresolved_request")
        return _quality_skip_receipt(reader.db, pid, identity, selected, threshold)

    prior, matches = _quality_read(ledger, deadline, read)
    fd = _acquire(current=current, deadline=deadline)
    if fd is None:
        raise patient_context_refresh_state.Deferred("patient_summary_quality_lock")
    try:
        ledger.db.execute("BEGIN IMMEDIATE")
        try:
            if (not _quality_owns(ledger.db, pid, identity["input_key"], claim) or not current()
                    or not matches()):
                raise ValueError("patient_summary_quality_source_changed")
            writes = 0
            if prior is None:
                # A malformed or duplicate existing receipt is never replaced.
                exists = ledger.db.execute("SELECT 1 FROM artifacts WHERE kind=? AND project_id=? AND "
                    + current_meta_pred("meta", target=patient_context_refresh_state.CURRENT_VERSION)
                    + " AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.audit_key') END=? LIMIT 1",
                    (patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY_SKIP, identity), pid, identity["audit_key"])).fetchone()
                if exists:
                    raise ValueError("patient_summary_quality_skip_invalid")
                ledger.artifact_add_tx(patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY_SKIP, identity), json.dumps({
                    "status": "SKIPPED", "reason": reason, "fact_count": len(identity["fact_ids"]),
                    "purpose": identity.get("purpose", "summary")}, separators=(",", ":")),
                    project_id=pid, meta={VERSION_KEY: patient_context_refresh_state.CURRENT_VERSION, **{key: identity[key] for key in
                        ("input_key", "candidate_key", "audit_key")}})
                writes = 1
            if not _quality_skip_receipt(ledger.db, pid, identity, selected, threshold) or not current(writes):
                raise ValueError("patient_summary_quality_source_changed")
            ledger.db.commit()
        except BaseException:
            ledger.db.rollback()
            raise
    finally:
        os.close(fd)


def _quality_failure_allows_remainder(db, pid, identity):
    rows = db.execute("SELECT meta FROM artifacts WHERE kind=? AND project_id=? AND "
                      + current_meta_pred("meta", target=patient_context_refresh_state.CURRENT_VERSION)
                      + " AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.failure_key') END=?",
                      (patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY_FAIL, identity), pid, identity["failure_key"])).fetchall()
    if not rows:
        return True
    if len(rows) != 1:
        return False
    meta = loads_dict(rows[0][0]) or {}
    return meta.get("audit_key") == identity["audit_key"]


def _quality_store_answers(ledger, pid, identity, claim, answers, current, threshold, selected_ids, *,
                           reservation=None, invalid_ids=None):
    """Persist a bounded callback before any next Jev request; refuse stale owners."""
    if ledger.db.in_transaction:
        raise RuntimeError("patient_summary_transaction_active")
    if (type(threshold) not in (int, float) or not math.isfinite(threshold) or not 0 <= threshold <= 1
            or not isinstance(answers, dict) or len(answers) > 12
            or any(key not in identity["fact_ids"] for key in answers)):
        raise ValueError("patient_summary_quality_answers_invalid")
    if invalid_ids is not None and (reservation is None or not isinstance(invalid_ids, set)
            or not invalid_ids <= set(identity["fact_ids"]) or invalid_ids & set(answers)):
        raise ValueError("patient_summary_quality_answers_invalid")
    if not current():
        raise ValueError("patient_summary_quality_source_changed")
    fd = _acquire(current=current)
    if fd is None:
        raise patient_context_refresh_state.Deferred("patient_summary_quality_lock")
    try:
        ledger.db.execute("BEGIN IMMEDIATE")
        try:
            if not _quality_owns(ledger.db, pid, identity["input_key"], claim) or not current():
                raise ValueError("patient_summary_quality_source_changed")
            purpose = identity.get("purpose", "summary")
            reused = purpose == "source" and reservation is None
            old = (_quality_answers(ledger.db, pid, identity["audit_key"], list(answers),
                                    purpose=purpose, identity=identity) if reused else
                   _stored_quality_answers(ledger.db, pid, identity["audit_key"], list(answers), purpose=purpose))
            if reused and old != answers:
                raise ValueError("patient_source_quality_receipt_missing")
            bindings = {}
            if purpose == "source" and reservation is not None:
                import semantic_runtime
                bindings = semantic_runtime.patient_source_answer_binding(
                    ledger.db, pid, identity, reservation, list(answers))
            writes = 0
            for fact_id, answer in answers.items():
                if fact_id in old:
                    if old[fact_id] != answer:
                        raise ValueError("patient_summary_quality_answers_conflict")
                    continue
                ledger.artifact_add_tx(patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY, identity), json.dumps(answer, separators=(",", ":")), project_id=pid,
                    meta={VERSION_KEY: patient_context_refresh_state.CURRENT_VERSION, "input_key": identity["input_key"],
                          "audit_key": identity["audit_key"], "fact_id": fact_id,
                          **bindings.get(fact_id, {})})
                writes += 1
            if not reused and _stored_quality_answers(ledger.db, pid, identity["audit_key"],
                                                      list(answers), purpose=purpose) != answers:
                raise ValueError("patient_summary_quality_answers_unverified")
            if (any(answer["choice"] != patient_context_refresh_state._quality_expected(identity, fid, selected_ids)
                    for fid, answer in answers.items())
                    and not _quality_failed(ledger.db, pid, identity)):
                ledger.artifact_add_tx(patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY_FAIL, identity), "{}", project_id=pid,
                    meta={VERSION_KEY: patient_context_refresh_state.CURRENT_VERSION, "input_key": identity["input_key"],
                          "candidate_key": identity["candidate_key"], "failure_key": identity["failure_key"],
                          "audit_key": identity["audit_key"]})
                writes += 1
                if not _quality_failed(ledger.db, pid, identity):
                    raise ValueError("patient_summary_quality_failure_unverified")
                # Negative evidence also invalidates an earlier accepted skip.
                epoch = ledger.db.execute("SELECT 1 FROM fetch_jobs WHERE kind='semantic_sched' "
                                          "AND project_id=0 AND message_id=0").fetchone()
                ledger.bump_inference_analysis_epoch_tx()
                writes += int(epoch is not None)
            if reservation is not None:
                import semantic_runtime
                writes += semantic_runtime.patient_summary_resolve_request_tx(
                    ledger, reservation, identity, answers, invalid_ids, project_id=pid, purpose=purpose)
            if purpose == "source" and _quality_answers(ledger.db, pid, identity["audit_key"],
                    list(answers), purpose=purpose, identity=identity) != answers:
                raise ValueError("patient_source_quality_receipt_missing")
            if not _quality_owns(ledger.db, pid, identity["input_key"], claim) or not current(writes):
                raise ValueError("patient_summary_quality_source_changed")
            ledger.db.commit()
            return True
        except BaseException:
            ledger.db.rollback()
            raise
    finally:
        os.close(fd)


def _quality_pass_content(db, pid, identity, *, threshold=None, descriptor=None):
    if identity.get("purpose", "summary") != "source":
        return {"fact_count": len(identity["fact_ids"]), "zero_questions": not identity["fact_ids"]}
    import semantic_runtime
    db.execute("SAVEPOINT source_pass_read")
    try:
        if descriptor is None:
            descriptor = semantic_runtime.patient_source_pass_descriptor(db, pid, identity["audit_key"])
        if not isinstance(descriptor, dict) or not isinstance(descriptor.get("policy"), dict):
            return None
        if threshold is not None and descriptor.get("policy", {}).get("match_threshold") != threshold:
            return None
        return semantic_runtime.patient_source_pass_content(db, pid, identity, descriptor)
    finally:
        db.execute("RELEASE source_pass_read")


def _quality_passed(db, pid, identity, *, expected=None):
    rows = db.execute("SELECT content,meta FROM artifacts WHERE kind=? AND project_id=? AND "
                      + current_meta_pred("meta", target=patient_context_refresh_state.CURRENT_VERSION)
                      + " AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.audit_key') END=?",
                      (patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY_PASS, identity), pid, identity["audit_key"])).fetchall()
    if len(rows) != 1:
        return False
    expected = _quality_pass_content(db, pid, identity) if expected is None else expected
    if identity.get("purpose", "summary") == "source":
        try:
            content, meta = strict_json(rows[0][0]), strict_json(rows[0][1])
        except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
            return False
        return (expected is not None and content == expected and isinstance(meta, dict)
                and all(meta.get(key) == identity[key] for key in ("input_key", "candidate_key", "audit_key")))
    return expected is not None and loads_dict(rows[0][0]) == expected


def _quality_pass_present(db, pid, identity):
    return db.execute("SELECT 1 FROM artifacts WHERE kind=? AND project_id=? AND "
                      + current_meta_pred("meta", target=patient_context_refresh_state.CURRENT_VERSION)
                      + " AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.audit_key') END=? LIMIT 1",
                      (patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY_PASS, identity), pid, identity["audit_key"])).fetchone() is not None


def _quality_mark_pass(ledger, pid, identity, claim, selected_ids, current, threshold, *, descriptor=None, deadline=math.inf):
    import semantic_runtime
    if ledger.db.in_transaction:
        raise RuntimeError("patient_summary_transaction_active")
    if not current():
        raise ValueError("patient_summary_quality_source_changed")
    # Validate the entire receipt set in a read snapshot, never under the
    # writer lock. The caller's current() fence is checked again in the
    # following writer transaction, including any intervening own writes.
    purpose = identity.get("purpose", "summary")

    def read(reader):
        if semantic_runtime.patient_summary_request_problem(reader.db, pid, identity, identity["fact_ids"], purpose=purpose):
            raise ValueError("patient_summary_quality_unresolved_request")
        for start in range(0, len(identity["fact_ids"]), 12):
            ids = identity["fact_ids"][start:start + 12]
            answers = _quality_answers(reader.db, pid, identity["audit_key"], ids, purpose=purpose, identity=identity)
            if set(answers) != set(ids) or any(
                    answers[fid]["choice"] != patient_context_refresh_state._quality_expected(identity, fid, selected_ids)
                    for fid in ids):
                raise ValueError("patient_summary_quality_incomplete")
        pass_content = _quality_pass_content(reader.db, pid, identity, threshold=threshold, descriptor=descriptor)
        if pass_content is None:
            raise ValueError("patient_source_quality_receipt_missing")
        return pass_content

    pass_content, matches = _quality_read(ledger, deadline, read)
    fd = _acquire(current=current, deadline=deadline)
    if fd is None:
        raise patient_context_refresh_state.Deferred("patient_summary_quality_lock")
    try:
        ledger.db.execute("BEGIN IMMEDIATE")
        try:
            if (not _quality_owns(ledger.db, pid, identity["input_key"], claim) or not current()
                    or _quality_failed(ledger.db, pid, identity)
                    or not matches()):
                raise ValueError("patient_summary_quality_source_changed")
            writes = 0
            if not _quality_passed(ledger.db, pid, identity, expected=pass_content):
                prior = (ledger.db.execute("SELECT artifact_id,content,meta FROM artifacts WHERE kind=? AND project_id=? AND "
                    + current_meta_pred("meta", target=patient_context_refresh_state.CURRENT_VERSION)
                    + " AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.audit_key') END=? LIMIT 2",
                    (patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY_PASS, identity), pid, identity["audit_key"])).fetchall()
                    if purpose == "source" else [])
                if prior:
                    # Enrich one legacy PASS only after revalidating every original receipt.
                    old_content = strict_json(prior[0][1])
                    old_meta = strict_json(prior[0][2])
                    if (len(prior) != 1 or old_content != {k: v for k, v in pass_content.items() if k != "descriptor"}
                            or not isinstance(old_meta, dict) or any(old_meta.get(k) != identity[k]
                                for k in ("input_key", "candidate_key", "audit_key"))
                            or ledger.db.execute("UPDATE artifacts SET content=? WHERE artifact_id=? AND kind=? "
                                "AND project_id=? AND content=? AND meta=?",
                                (json.dumps(pass_content, separators=(",", ":")), prior[0][0],
                                 patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY_PASS, identity), pid, prior[0][1], prior[0][2])).rowcount != 1):
                        raise ValueError("patient_source_quality_receipt_missing")
                else:
                    ledger.artifact_add_tx(patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY_PASS, identity),
                        json.dumps(pass_content, separators=(",", ":")),
                        project_id=pid, meta={VERSION_KEY: patient_context_refresh_state.CURRENT_VERSION, **{key: identity[key] for key in
                            ("input_key", "candidate_key", "audit_key")}})
                writes = 1
            if not _quality_passed(ledger.db, pid, identity, expected=pass_content) or not current(writes):
                raise ValueError("patient_summary_quality_source_changed")
            ledger.db.commit()
            return True
        except BaseException:
            ledger.db.rollback()
            raise
    finally:
        os.close(fd)


def _quality_repair_spent(db, pid, input_key):
    return db.execute("SELECT 1 FROM artifacts WHERE kind=? AND project_id=? AND "
                      + current_meta_pred("meta", target=patient_context_refresh_state.CURRENT_VERSION)
                      + " AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.input_key') END=? LIMIT 1",
                      (patient_context_refresh_state.QUALITY_REPAIR, pid, input_key)).fetchone() is not None


def _other_summary_repair_spent(db, pid, identity):
    for (raw,) in db.execute("SELECT meta FROM artifacts WHERE kind=? AND project_id=?", (patient_context_refresh_state.QUALITY_REPAIR, pid)):
        try:
            meta = strict_json(raw)
        except (TypeError, ValueError, UnicodeError, RecursionError):
            return True
        if not isinstance(meta, dict) or not valid_hash(meta.get('input_key')):
            return True
        if meta['input_key'] == identity['input_key']:
            continue
        if (not valid_hash(meta.get('repair_scope')) or not valid_hash(identity.get('repair_scope'))
                or meta['repair_scope'] == identity['repair_scope']):
            return True
    return False


def _quality_retry(db, pid, audit_key, page_key, *, purpose="summary"):
    row = db.execute("SELECT content FROM artifacts WHERE kind=? AND project_id=? AND "
                     + current_meta_pred("meta", target=patient_context_refresh_state.CURRENT_VERSION)
                     + " AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.audit_key') END=? "
                     "AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.page_key') END=? "
                     "ORDER BY artifact_id DESC LIMIT 1", (patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY_RETRY, {"purpose": purpose}), pid, audit_key, page_key)).fetchone()
    if row is None:
        return {"attempts": 0, "next_try": 0, "held": False}
    value = loads_dict(row[0])
    if (not isinstance(value, dict) or set(value) != {"attempts", "next_try", "held"}
            or type(value["attempts"]) is not int or not 0 <= value["attempts"] <= 6
            or type(value["next_try"]) not in (int, float) or not math.isfinite(value["next_try"])
            or type(value["held"]) is not bool):
        raise ValueError("patient_summary_quality_retry_invalid")
    return value


def _quality_record_failure(ledger, pid, identity, claim, page_key, failure_class, current):
    if ledger.db.in_transaction:
        raise RuntimeError("patient_summary_transaction_active")
    if failure_class not in ("retry", "failed") or not current():
        raise ValueError("patient_summary_quality_source_changed")
    fd = _acquire(current=current)
    if fd is None:
        raise patient_context_refresh_state.Deferred("patient_summary_quality_lock")
    try:
        ledger.db.execute("BEGIN IMMEDIATE")
        try:
            if not _quality_owns(ledger.db, pid, identity["input_key"], claim) or not current():
                raise ValueError("patient_summary_quality_source_changed")
            purpose = identity.get("purpose", "summary")
            prior = _quality_retry(ledger.db, pid, identity["audit_key"], page_key, purpose=purpose)
            attempts = min(6, prior["attempts"] + 1)
            value = {"attempts": attempts, "next_try": patient_context_refresh_state.time.time() + min(3600, 300 * attempts),
                     "held": failure_class == "failed" or attempts >= 6}
            ledger.artifact_add_tx(patient_context_refresh_state._quality_kind(patient_context_refresh_state.QUALITY_RETRY, identity), json.dumps(value, separators=(",", ":")), project_id=pid,
                meta={VERSION_KEY: patient_context_refresh_state.CURRENT_VERSION, "input_key": identity["input_key"],
                      "audit_key": identity["audit_key"], "page_key": page_key})
            if _quality_retry(ledger.db, pid, identity["audit_key"], page_key, purpose=purpose) != value or not current(1):
                raise ValueError("patient_summary_quality_source_changed")
            ledger.db.commit()
        except BaseException:
            ledger.db.rollback()
            raise
    finally:
        os.close(fd)


def _quality_seal_unanswered(ledger, pid, identity, claim, fact_ids, current):
    """Seal this source's requests left without an answer long enough to ask them once more.

    Returns the number sealed; a changed source or a lost claim raises like a failure record."""
    import semantic_runtime
    if ledger.db.in_transaction:
        raise RuntimeError("patient_summary_transaction_active")
    if not current():
        raise ValueError("patient_summary_quality_source_changed")
    fd = _acquire(current=current)
    if fd is None:
        raise patient_context_refresh_state.Deferred("patient_summary_quality_lock")
    try:
        ledger.db.execute("BEGIN IMMEDIATE")
        try:
            if not _quality_owns(ledger.db, pid, identity["input_key"], claim) or not current():
                raise ValueError("patient_summary_quality_source_changed")
            sealed = semantic_runtime.seal_unanswered_source_requests_tx(
                ledger.db, pid, identity, fact_ids, patient_context_refresh_state.time.time())
            if not current(sealed):
                raise ValueError("patient_summary_quality_source_changed")
            ledger.db.commit()
            return sealed
        except BaseException:
            ledger.db.rollback()
            raise
    finally:
        os.close(fd)


def _quality_reserve_repair_tx(ledger, pid, identity, claim, current, receipt_fence,
                               reservation, artifact_id, owner):
    """Consume the repair in its monetary reservation's existing transaction."""
    if not ledger.db.in_transaction:
        raise RuntimeError("patient_summary_transaction_active")
    if (not current(1) or not _quality_owns(ledger.db, pid, identity["input_key"], claim)
            or reservation.get("route") != "patient_context" or reservation.get("project_id") != pid
            or reservation.get("message_id") is not None
            or reservation.get("unit_key") != "summary_quality_repair"
            or reservation.get("owner") != owner):
        raise ValueError("patient_summary_quality_source_changed")
    if (not receipt_fence(1)
            or _quality_repair_spent(ledger.db, pid, identity["input_key"])
            or _other_summary_repair_spent(ledger.db, pid, identity)):
        raise ValueError("patient_summary_quality_source_changed")
    ledger.artifact_add_tx(patient_context_refresh_state.QUALITY_REPAIR, "{}", project_id=pid,
        meta={VERSION_KEY: patient_context_refresh_state.CURRENT_VERSION, "input_key": identity["input_key"],
              "candidate_key": identity["candidate_key"],
              "reservation_artifact_id": artifact_id, "reservation_id": reservation["reservation_id"],
              "request_fp": reservation["request_fp"],
              **({'repair_scope': identity['repair_scope']} if valid_hash(identity.get('repair_scope')) else {})})
    if not _quality_repair_spent(ledger.db, pid, identity["input_key"]) or not current(2):
        raise ValueError("patient_summary_quality_source_changed")
    return 1


def _new_summary_repair_response(db, pid, identity, provider, prompt, response, summary):
    import cloud_inference
    if (len(response) != 1 or response[0][0] != prompt or len(provider.completed_reservations) != 1):
        raise ValueError("patient_summary_repair_evidence_invalid")
    reservation = provider.completed_reservations[0]
    rid = reservation["reservation_id"]
    rows = db.execute("SELECT artifact_id FROM artifacts WHERE kind='cloud_usage_reserve' AND project_id=? "
                      "AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.reservation_id') END=? LIMIT 2",
                      (pid, rid)).fetchall()
    if len(rows) != 1:
        raise ValueError("patient_summary_repair_evidence_invalid")
    owner = reservation["owner"]
    workday_key = "workday_id" if "workday_id" in owner else "night_id"
    if owner.get("source_sig") != identity["input_key"] or not isinstance(owner.get(workday_key), str):
        raise ValueError("patient_summary_repair_evidence_invalid")
    proof = {"version": 1, "answer_text": response[0][1], "reservation_artifact_id": rows[0][0],
             "reservation_id": rid, "contract": provider.contract, workday_key: owner[workday_key],
             "original_audit_key": identity["audit_key"],
             "original_ids": [row["fact_ids"][0] for row in summary]}
    evidence = cloud_inference.verify_cloud_repair_evidence(
        db, reservation_artifact_id=proof["reservation_artifact_id"], reservation_id=rid,
        route="patient_context", project_id=pid, message_id=None, unit_key="summary_quality_repair",
        owner=owner, prompt=prompt, answer_text=proof["answer_text"], contract=proof["contract"])
    proof["receipt_sig"] = evidence["witness"]
    return proof


_repair_response = context_artifacts.repair_response


def _summary_repair_response(db, pid, original, repaired, content, meta, prompt):
    import cloud_inference
    proof = _repair_response(content)
    workday_key = "workday_id" if isinstance(proof, dict) and "workday_id" in proof else "night_id"
    if (not isinstance(proof, dict) or set(proof) != {"version", "answer_text", "reservation_artifact_id",
            "reservation_id", "contract", workday_key, "original_audit_key", "original_ids", "receipt_sig"}
            or type(proof["version"]) is not int or proof["version"] != 1
            or not isinstance(proof[workday_key], str) or not valid_hash(proof["original_audit_key"])
            or proof["original_audit_key"] != original["audit_key"]
            or not isinstance(proof["original_ids"], list) or not valid_hash(proof["receipt_sig"])
            or meta.get("input_key") != original["input_key"]
            or meta.get("original_failure_key") != original["failure_key"]
            or meta.get("candidate_key") != repaired["candidate_key"] or meta.get("audit_key") != repaired["audit_key"]):
        raise ValueError("patient_summary_repair_evidence_invalid")
    try:
        answer = strict_json(proof["answer_text"])
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ValueError("patient_summary_repair_evidence_invalid") from None
    if answer != {"fact_ids": content.get("fact_ids")}:
        raise ValueError("patient_summary_repair_evidence_invalid")
    owner = {workday_key: proof[workday_key], "source_sig": original["input_key"]}
    evidence = cloud_inference.verify_cloud_repair_evidence(
        db, reservation_artifact_id=proof["reservation_artifact_id"], reservation_id=proof["reservation_id"],
        route="patient_context", project_id=pid, message_id=None, unit_key="summary_quality_repair",
        owner=owner, prompt=prompt, answer_text=proof["answer_text"], contract=proof["contract"])
    if evidence["witness"] != proof["receipt_sig"]:
        raise ValueError("patient_summary_repair_evidence_invalid")
    return proof

"""Resume bounded whole-corpus inference reprocessing from scheduler witnesses."""
from __future__ import annotations
import mcs_util
import semantic_store
import copy
import json
import math
import sqlite3
import time
from datetime import datetime
from site_time import JST
from inference_version import (CURRENT_VERSION, VERSION_KEY, is_current)
import semantic_runtime as runtime
from semantic_policy import (JOB_KIND, primary_verdicts_consumed, runtime_config)
import semantic_notice
import semantic_transport

from semantic_scheduler_state import (
    _reservation_sched,
    _sched_state,
    _sched_update,
)
from semantic_store import _REPROCESS_JOB_MAX_BYTES as _REPROCESS_JOB_MAX_BYTES

# scope, then permission (both read as 'excluded'), then paused — the
# patient-state observer's order
_REPROCESS_PATIENT_GATE_ORDER = ("scope", "permission", "paused")


def _reprocess_patient_state(ledger, row, cfg, scfg, witness=None):
    """Inspect patient proofs without replacing a rollup whose freshness is unproved."""
    import patient_context_refresh
    from mcs_queries import paused
    pid = row['project_id']
    import semantic_patient_gate
    # scope and permission collapse into the one 'excluded' outcome here, in
    # the scope-first order the combined condition always evaluated
    if semantic_patient_gate.patient_gate(
            _REPROCESS_PATIENT_GATE_ORDER,
            in_scope=scfg['project_ids'] is None or pid in scfg['project_ids'],
            permission_denied=row['fetch_reason'] in (
                'forbidden', 'permission_denied', 'access_revoked')) is not None:
        return 'excluded'
    import semantic_intake_unstored
    if semantic_intake_unstored.has_unstored(ledger.db, pid):
        return 'held'
    if semantic_patient_gate.patient_gate(
            _REPROCESS_PATIENT_GATE_ORDER, paused=paused(ledger.db, pid)) == "paused":
        return 'paused'
    proof = patient_context_refresh.inference_coverage(ledger.db, pid, cfg)
    if not is_current(proof):
        return 'pending'
    if not proof['complete']:
        dependency = proof.get('dependencies', {}).get('coverage', {})
        if dependency.get('terminal', 0):
            return 'terminal_gap'
        if dependency.get('repairable', 0):
            return 'repair_pending'
        counts = proof['sources']
        if counts['failed']:
            return 'failed'
        if counts['held'] or proof['status'] == 'off':
            return 'held'
        if counts['incomplete'] or proof['status'] in ('unacquired', 'dependency_gap'):
            return 'incomplete'
        return 'pending'
    import rollup_coverage
    proof = rollup_coverage.completion_coverage(ledger.db, pid, cfg)
    if not is_current(proof) or proof.get('current') is not True:
        return 'rollup_unverified'
    if witness is not None:
        witness.update(proof)
    return 'current'


_REPROCESS_PROOF_CONTRACT = 1
_HASH64_GLOB = '[0-9a-f]' * 64


def _reprocess_proof_generation(ledger, cfg, scfg):
    """Bind completion to interpretation and scope, never credentials or spending caps."""
    import patient_context_refresh
    import rollup
    import rollup_coverage
    import cloud_inference
    import local_llm
    cloud = cfg.get('cloud_llm', {})
    cloud = cloud if isinstance(cloud, dict) else {'mode': 'invalid'}
    contract_cfg = dict(cfg)
    contract_cloud = {key: value for key, value in cloud.items()
                      if key not in runtime.CLOUD_OPERATING_LIMITS}
    if contract_cloud:
        contract_cfg['cloud_llm'] = contract_cloud
    else:
        contract_cfg.pop('cloud_llm', None)
    return mcs_util.payload_hash({
        'contract': _REPROCESS_PROOF_CONTRACT, 'target_classification': 'empty-body-v1',
        'execution': runtime.execution_generation(scfg),
        'semantic': {key: scfg.get(key) for key in ('mode', 'summary_mode', 'loop_mode',
                     'extract_qc', 'project_ids', 'candidate_fingerprint')},
        # Scan and summary contracts keep dependency coverage; the local model
        # only rechecks completion, it never invalidates an artifact.
        'context': {'scan': patient_context_refresh._contract(),
                    'summary': patient_context_refresh._summary_contract(),
                    'local_model': local_llm.resolve(cfg)[1]},
        'context_options': patient_context_refresh.options(cfg),
        'cloud': {key: cloud.get(key) for key in ('mode', 'routes', 'project_ids', 'exclude_project_ids', 'model')},
        'cloud_contract': cloud_inference.cloud_provider_contract(contract_cfg),
        'cloud_repair_contract': cloud_inference.cloud_provider_contract(
            contract_cfg, route='semantic_backlog', purpose='quality_repair'),
        'rollup': rollup_coverage.config_generation(cfg),
        'dictionary': rollup.generation_signature(ledger.db),
        'references': tuple(ledger.db.execute('SELECT COUNT(*),MAX(artifact_id) FROM artifacts WHERE kind=?',
                                             (rollup.REF_KIND,)).fetchone()),
        'patients': tuple(ledger.db.execute('SELECT COUNT(*),MAX(project_id) FROM patients').fetchone())})


def _reprocess_proof_time_valid(progress, now):
    started, until = progress.get('proof_started_at'), progress.get('proof_valid_until')
    checked = progress.get('proof_checked_at', started)
    return (type(started) in (int, float) and math.isfinite(started) and 0 <= started <= now
            and type(checked) in (int, float) and math.isfinite(checked) and started <= checked <= now
            and (until is None or type(until) in (int, float) and math.isfinite(until) and now < until < 1e12))


def _reprocess_execution_stale(pl, generation):
    """contract=1 payload bound to a different, well-formed execution generation.

    Only int 1 (never True/1.0) and a stored generation that is itself a
    valid hash qualify; anything else is unknown evidence and is kept,
    never auto-repaired."""
    return runtime.execution_marker_state(pl, generation) == 'stale'


def _reprocess_execution_unverifiable(pl):
    """Explicit execution marker that cannot be verified.

    Covers contract=1 with an absent/malformed generation AND every other
    explicit marker fragment (non-int-1 contract, a lone generation):
    unknown evidence — held, never processed and never auto-repaired.
    A payload with neither marker key is legitimate legacy and returns
    False."""
    return runtime.execution_marker_state(pl, None) == 'unverifiable'


def _reprocess_unbound_done(ledger, row, state, pl):
    """Completed marker-less job whose per-post assessment predates the registry.

    Arrival and history seeds write no execution marker, so a done job of
    theirs cannot show which interpretation it was evaluated under. Only a
    registry bump is read from its results: the newest per-post assessment
    (the one without a fact_id) names an older registry. Any other outdated
    result keeps the existing repair_required contract. The pass adopts the
    job once under the current generation; the rebuilt assessment names the
    current registry, so it is not adopted again."""
    if state != 'repair_required' or runtime.execution_marker_state(pl, None) != 'legacy':
        return False
    import semantic_jev
    from semantic_prior_registry import latest_post_assessment
    _, meta = latest_post_assessment(ledger.db, row['project_id'], row['message_id'])
    registry = meta.get('registry') if meta is not None else None
    return type(registry) is str and registry != semantic_jev.REGISTRY_VERSION


def _job_identity_same(token, current):
    """Full fetch_jobs identity captured before adoption, mirroring
    runtime.job_matches field coverage plus the raw payload."""
    return (token.kind == current.kind
            and token.project_id == current.project_id
            and token.message_id == current.message_id
            and token.state == current.state
            and token.attempts == current.attempts
            and token.payload_digest == current.payload_digest
            and token.generation == current.generation
            and token.source_generation == current.source_generation
            and token.payload_raw == current.payload_raw)


# Target states the bulk pass may replay; current/current_skipped and
# every unlisted judgment are never re-seeded by repair.
_REPAIR_REPLAY_STATES = frozenset({'pending', 'repair_required', 'held', 'failed', 'legacy_passed', 'legacy_skipped'})


def _reprocess_arrival_event(db, project_id, message_ids, state, pl):
    """Live arrival provenance to preserve when re-seeding a pending job."""
    if (state == 'pending' and isinstance(pl, dict) and pl.get('eligible')
            and not pl.get('notification_free')):
        return semantic_notice.origin_event_id(db, project_id, message_ids)
    return None


_REPROCESS_REASON_ORDER = ('initial_adoption', 'stale_public_version',
                           'stale_execution_generation', 'legacy_registry',
                           'stale_source_generation', 'target_missing')


def _reprocess_seed_origin(generation, arrival):
    return {'source': 'inference_reprocess', 'notification_free': True,
            'inference_generation': generation, 'arrival_event_id': arrival}


def _reprocess_adopt(ledger, project_id, message_ids, generation, arrival,
                     source_generation, reasons):
    """Single adoption path shared by the bulk pass and one-job repair."""
    ledger.semantic_seed_tx(project_id, message_ids,
                            _reprocess_seed_origin(generation, arrival),
                            _source_generation=source_generation,
                            _reprocess_reasons=reasons)


def _reprocess_reasons(pl, generation, source_generation, row, *, had_job):
    """Reasons the current adoption re-seeds this target, in stable order."""
    if not had_job:
        return ['initial_adoption']
    found = set()
    if not is_current(pl):
        found.add('stale_public_version')
    if _reprocess_execution_stale(pl, generation):
        found.add('stale_execution_generation')
    if pl.get('source_generation') != source_generation:
        found.add('stale_source_generation')
    if not isinstance(pl.get('targets'), list) or row['message_id'] not in pl['targets']:
        found.add('target_missing')
    return [reason for reason in _REPROCESS_REASON_ORDER if reason in found]


def _reprocess_adoption_fences(ledger, sched, *, old_progress, epochs,
                               version, changes):
    """Writer fence shared by bulk and single-job reprocess adoption."""
    import semantic_intake_hold
    import semantic_intake_unstored
    return (sched.get('inference_reprocess') == old_progress
            and all(sched.get(field, 0) == epochs[field]
                    for field in ('source_epoch', 'analysis_epoch', 'job_state_epoch'))
            and semantic_intake_hold.hold_epoch(ledger.db) == epochs['intake_hold_epoch']
            and semantic_intake_unstored.unstored_epoch(ledger.db) == epochs['intake_unstored_epoch']
            and ledger.db.execute('PRAGMA data_version').fetchone()[0] == version
            and ledger.db.total_changes == changes)


def _reprocess_bookmark_sealed(ledger, old_progress, epochs, version, changes, cfg, scfg, generation):
    """Recheck a cached observation under the same writer fence without rewriting it."""
    import semantic_intake_hold
    import semantic_intake_unstored
    ledger.db.execute('BEGIN IMMEDIATE')
    with ledger.db:
        current, _ = _reservation_sched(ledger)
        return (current.get('inference_reprocess') == old_progress
                and all(current.get(field, 0) == epochs[field]
                        for field in ('source_epoch', 'analysis_epoch', 'job_state_epoch'))
                and semantic_intake_hold.hold_epoch(ledger.db) == epochs['intake_hold_epoch']
                and semantic_intake_unstored.unstored_epoch(ledger.db) == epochs['intake_unstored_epoch']
                and ledger.db.execute('PRAGMA data_version').fetchone()[0] == version
                and ledger.db.total_changes == changes
                and _reprocess_proof_generation(ledger, cfg, scfg) == generation
                and _reprocess_proof_time_valid(old_progress, time.time()))


def _reprocess_row_plan(ledger, row, scfg, cfg, generation, sources, adopt, deadline):
    """Evaluate one message and prepare its replay without owning caps or cursor state."""
    extra = {'deadline': deadline} if scfg['summary_mode'] == 'off' and scfg['loop_mode'] != 'off' else {}
    state = semantic_store.reprocess_target_state(ledger, row, scfg, cfg=cfg, **extra)
    replay = None
    reasons = []
    if adopt and state in ('current', 'current_skipped', 'legacy_passed', 'legacy_skipped', 'pending', 'repair_required', 'held', 'failed'):
        root = row['parent_id'] or row['message_id']
        key = (row['project_id'], root)
        old = ledger.db.execute('SELECT substr(payload,1,?) AS payload,state FROM fetch_jobs WHERE kind=? '
                                'AND project_id=? AND message_id=?',
                                (_REPROCESS_JOB_MAX_BYTES + 1, JOB_KIND, *key)).fetchone()
        pl = semantic_store._reprocess_job_payload(ledger, old, *key) if old is not None else {}
        import semantic_intake_hold
        semantic_intake_hold.validate_indexes(ledger.db)
        if semantic_intake_hold.has_held_root(ledger.db, *key):
            return 'held', None, []
        if old is not None and pl is None:
            return 'held', None, []
        if state in ('current', 'current_skipped'):
            return state, None, []
        if key not in sources:
            sources[key] = ledger._semantic_source_generation(*key)
        reasons = _reprocess_reasons(pl, generation, sources[key], row,
                                     had_job=old is not None)
        if _reprocess_unbound_done(ledger, row, state, pl):
            reasons = [reason for reason in _REPROCESS_REASON_ORDER
                       if reason in set(reasons) | {'legacy_registry'}]
        if reasons:
            arrival = _reprocess_arrival_event(
                ledger.db, row['project_id'], [row['message_id']],
                old['state'] if old is not None else None, pl)
            replay = (sources[key], arrival, reasons)
    return state, replay, reasons


def _priority_reprocess_rows(db, limit, generation, deadline=None):
    """Row- and time-bounded active-patient replay candidates in context priority order."""
    import sql_deadline
    if deadline is not None and time.monotonic() >= deadline:
        return [], 'deadline'
    if deadline is None:
        return _priority_reprocess_sql(db, limit, generation), None
    if db.in_transaction:
        # shortcut: a mid-transaction caller needs the shared connection's
        # uncommitted state, which cannot take our deadline handler (it may
        # carry a caller-owned one); skipping only loses prioritisation for
        # this pass — the bulk walk in reprocess_step is the backstop.
        return [], 'transaction_active'
    # The shared write connection may carry a caller-owned cancellation
    # handler (same contract as the cloud selection scan): only a separate
    # read-only connection owns our deadline handler.
    import os
    from contextlib import closing
    from pathlib import Path
    try:
        path = db.execute('PRAGMA database_list').fetchone()[2]
        if not path:
            return [], 'unavailable'
        before = os.stat(path)
        reader = sqlite3.connect(Path(path).absolute().as_uri() + '?mode=ro',
                                 uri=True, timeout=0)
    except (sqlite3.OperationalError, OSError):
        return [], 'unavailable'
    with closing(reader):
        try:
            after = os.stat(path)
        except OSError:
            return [], 'unavailable'
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            return [], 'source_changed'
        reader.row_factory = sqlite3.Row
        sql_deadline.stop_at(reader, deadline)
        try:
            return _priority_reprocess_sql(reader, limit, generation), None
        except sqlite3.OperationalError as error:
            # Only our own deadline interruption and the zero-timeout
            # reader's busy/locked are a skipped scan; anything else is a
            # real failure and must surface as before.
            code = getattr(error, "sqlite_errorcode", 0) & 0xFF
            if time.monotonic() >= deadline:
                return [], 'deadline'
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return [], 'busy'
            raise


def _priority_reprocess_sql(db, limit, generation):
    """The bounded priority candidate query itself."""
    import patient_priority
    return db.execute(
        'SELECT m.message_id,m.project_id,m.parent_id,m.body_state,m.body_text,'
        'p.project_id AS patient_id,p.fetch_reason FROM fetch_jobs j '
        'JOIN patients p ON p.project_id=j.project_id AND COALESCE(p.is_archived,0)=0 '
        'JOIN messages m ON m.project_id=j.project_id AND COALESCE(m.parent_id,m.message_id)=j.message_id '
        "WHERE j.kind=? AND j.state IN ('pending','done','failed') "
        "AND COALESCE(CASE WHEN json_valid(j.payload) THEN ("
        "(json_type(j.payload,'$.execution_contract')='integer' "
        "AND json_extract(j.payload,'$.execution_contract')=1 "
        "AND json_type(j.payload,'$.execution_generation')='text' "
        "AND length(json_extract(j.payload,'$.execution_generation'))=64 "
        "AND json_extract(j.payload,'$.execution_generation') GLOB ? "
        "AND json_extract(j.payload,'$.execution_generation')!=?) "
        "OR (json_type(j.payload,'$.execution_contract') IS NULL "
        "AND json_type(j.payload,'$.execution_generation') IS NULL "
        "AND (j.state IN ('done','failed') "
        "OR (j.state='pending' "
        "AND COALESCE(json_extract(j.payload,'$.inference_engine_version'),'')!=?)))"
        ") ELSE 0 END, 0) "
        "AND NOT COALESCE(CASE WHEN json_valid(j.payload) THEN "
        "json_extract(j.payload,'$.priority_review.contract')=1 "
        "AND json_extract(j.payload,'$.priority_review.execution_generation')=? "
        "AND json_extract(j.payload,'$.priority_review.job_state')=j.state "
        "ELSE 0 END, 0) "
        "AND (m.body_state IS NULL OR m.body_state='full') "
        "AND m.body_text IS NOT NULL AND m.body_text!='' "
        'ORDER BY ' + patient_priority.latest_activity_sql('p.project_id') + ' DESC,p.project_id ASC,'
        'm.posted_at_ts DESC,m.message_id DESC LIMIT ?',
            (JOB_KIND, _HASH64_GLOB, generation, CURRENT_VERSION, generation, limit)).fetchall()


def _mark_priority_reviewed(ledger, key, generation):
    """Mark a terminal job the priority scan evaluated as needing no replay.

    The mark is only an optimisation hint for this exact interpretation and
    terminal job state. Pending jobs are never rewritten; the bulk keyset
    remains the correctness backstop whenever input or evidence changes.
    """
    pid, root = key
    row = ledger.db.execute(
        "SELECT job_id,payload,state FROM fetch_jobs WHERE kind=? "
        "AND project_id=? AND message_id=?", (JOB_KIND, pid, root)).fetchone()
    if row is None or row['state'] not in ('done', 'failed'):
        return False
    pl = mcs_util.loads_dict(row['payload'])
    if pl is None:
        return False
    pl['priority_review'] = {
        'contract': 1,
        'execution_generation': generation,
        'job_state': row['state'],
    }
    raw = json.dumps(pl, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    if len(raw.encode('utf-8')) > _REPROCESS_JOB_MAX_BYTES:
        return False
    return ledger.db.execute(
        "UPDATE fetch_jobs SET payload=? WHERE job_id=?", (raw, row['job_id'])).rowcount == 1


def _reprocess_next_day(now):
    """JST midnight after ``now``, the deterministic cap reset boundary."""
    return semantic_store._jst_day_start(now) + 86400


def _reprocess_cap_state(progress, now):
    """Mutable per-JST-day adoption counts stored in scheduler progress.

    A new day resets only the counters. Posts deferred by the per-patient
    cap stay recorded, and a seed pass resumes from the first of them, so a
    daily-cap stop on a later post never skips them in this round."""
    day = datetime.fromtimestamp(now, JST).date().isoformat()
    patients = progress.get("cap_patients")
    valid_patients = isinstance(patients, dict) and all(
        type(key) in (int, str) and str(key).isdigit() and type(value) is int and value >= 0
        for key, value in patients.items())
    deferred = progress.get("cap_deferred_ids", [])
    valid_deferred = isinstance(deferred, list) and all(type(mid) is int and mid > 0 for mid in deferred)
    valid_total = type(progress.get("cap_total")) is int and progress.get("cap_total", -1) >= 0
    wait = progress.get("cap_wait_until")
    valid_wait = wait is None or type(wait) in (int, float) and math.isfinite(wait) and 0 <= wait < 1e12
    if not valid_patients or not valid_deferred or not valid_total or not valid_wait:
        progress.update(cap_day=day, cap_total=0, cap_patients={}, cap_wait_until=None,
                        cap_deferred_ids=[])
    elif progress.get("cap_day") != day:
        progress.update(cap_day=day, cap_total=0, cap_patients={}, cap_wait_until=None)
        if deferred and progress['phase'] == 'seed':
            restart = min(progress['cursor'], min(deferred) - 1)
            progress.update(cursor=restart, seed_cursor=min(progress['seed_cursor'], restart),
                            cap_deferred_ids=[])
    else:
        progress["cap_patients"] = {int(key): value for key, value in patients.items()}
    return progress


@semantic_transport.with_local_model_scope
def reprocess_step(ledger, cfg, *, limit=32, deadline=None):
    """Advance a finite keyset pass; input races never erase its accepted cursor."""
    if type(limit) is not int or not 1 <= limit <= 128:
        raise ValueError('inference_reprocess_limit')
    if ledger.db.in_transaction:
        raise ValueError('inference_reprocess_transaction_active')
    cfg = copy.deepcopy(cfg)
    scfg, errors = runtime_config(cfg)
    if errors or scfg['mode'] == 'off':
        return {'status': 'off', 'complete': False}
    generation = runtime.execution_generation(scfg)
    scope_generation = mcs_util.payload_hash(scfg['project_ids'])
    proof_generation = _reprocess_proof_generation(ledger, cfg, scfg)
    now = time.time()
    version = ledger.db.execute('PRAGMA data_version').fetchone()[0]
    changes = ledger.db.total_changes
    original = _sched_state(ledger)
    old_progress = original.get('inference_reprocess')
    fields = ('source_epoch', 'analysis_epoch', 'job_state_epoch')
    epochs = {field: original.get(field, 0) for field in fields}
    import semantic_intake_hold
    import semantic_intake_unstored
    try:
        epochs['intake_hold_epoch'] = semantic_intake_hold.hold_epoch(ledger.db)
        epochs['intake_unstored_epoch'] = semantic_intake_unstored.unstored_epoch(ledger.db)
    except sqlite3.Error:
        return {'status': 'intake_hold_unverified', 'complete': False}
    if any(original.get(field + '_invalid') or type(value) is not int
           or not 0 <= value < 2**63 for field, value in epochs.items()):
        return {'status': 'invalid_source_epoch', 'complete': False}
    progress = old_progress
    live_upper = ledger.db.execute('SELECT COALESCE(MAX(message_id),0) FROM messages').fetchone()[0]
    if (not isinstance(progress, dict) or not is_current(progress)
            or progress.get('execution_generation') != generation
            or progress.get('scope_generation') != scope_generation):
        progress = {VERSION_KEY: CURRENT_VERSION, 'execution_generation': generation,
                    'scope_generation': scope_generation, **epochs,
                    'upper': live_upper,
                    'cursor': 0, 'seed_cursor': 0, 'phase': 'seed', 'counts': {}}
    counters = {'current', 'current_skipped', 'legacy_passed', 'legacy_skipped', 'pending',
                'repair_required', 'held', 'failed', 'permission',
                'scope', 'paused', 'deleted', 'body_unavailable', 'empty_body', 'cap_deferred'}
    if (progress.get('phase') not in ('seed', 'verify', 'verify_patients', 'waiting', 'complete')
            or any(type(progress.get(key)) is not int or not 0 <= progress[key] < 2**63
                   for key in ('cursor', 'upper'))
            or progress['cursor'] > progress['upper']
            or not isinstance(progress.get('counts'), dict)
            or any(key not in counters or type(value) is not int or not 0 <= value < 2**63
                   for key, value in progress['counts'].items())):
        return {'status': 'invalid_progress', 'complete': False}
    progress = copy.deepcopy(progress)
    progress.setdefault('seed_cursor', progress['cursor'] if progress['phase'] == 'seed' else progress['upper'])
    if type(progress['seed_cursor']) is not int or not 0 <= progress['seed_cursor'] < 2**63:
        return {'status': 'invalid_progress', 'complete': False}
    changed = any(progress.get(field, 0) != value for field, value in epochs.items())
    proof_changed = progress.get('proof_generation') != proof_generation
    proof_expired = not _reprocess_proof_time_valid(progress, now)
    progress.update(future_upper=live_upper, tail_pending=live_upper > progress['seed_cursor'])
    progress.update(epochs)
    if changed:
        progress.update(dirty=True, complete=False)
    # Finished/waiting rounds are bookmarks, not an instruction to seed the
    # corpus again. Only a real source, adopted proof or job-state change wakes
    # a new bounded round. Operational settings grant no fresh attempt budget.
    if progress['phase'] in ('waiting', 'complete'):
        patient_counts = progress.get('patient_counts')
        proof_contract = progress.get('proof_contract')
        if (not isinstance(patient_counts, dict) or any(
                not isinstance(key, str) or type(value) is not int or not 0 <= value < 2**63
                for key, value in patient_counts.items())
                or proof_contract is not None and (type(proof_contract) is not int
                    or proof_contract != _REPROCESS_PROOF_CONTRACT)):
            return {'status': 'invalid_progress', 'complete': False}
        if not changed and not progress['tail_pending'] and not proof_changed and not proof_expired \
                and progress.get('proof_contract') == _REPROCESS_PROOF_CONTRACT \
                and ((progress['phase'] == 'waiting' and progress.get('complete') is False
                      and progress.get('proof_status') in ('incomplete', 'rollup_freshness_unverified'))
                     or (progress['phase'] == 'complete' and progress.get('complete') is True
                         and progress.get('proof_status') == 'current' and patient_counts.get('current', 0) > 0
                         and progress.get('proof_valid_until') is not None)):
            if not _reprocess_bookmark_sealed(ledger, old_progress, epochs, version, changes,
                                             cfg, scfg, proof_generation):
                return {'status': 'source_changed', 'complete': False, 'processed': 0}
            return {'status': progress['phase'], 'processed': 0, **progress}
        if not changed and not progress['tail_pending'] and progress.get('proof_contract') != _REPROCESS_PROOF_CONTRACT:
            counts = progress.get('patient_counts')
            if counts is not None and (not isinstance(counts, dict) or any(
                    not isinstance(key, str) or type(value) is not int or not 0 <= value < 2**63
                    for key, value in counts.items())):
                return {'status': 'invalid_progress', 'complete': False}
            if isinstance(counts, dict) and counts.get('current', 0):
                current, unverified = counts['current'], counts.get('rollup_unverified', 0)
                if current + unverified >= 2**63:
                    return {'status': 'invalid_progress', 'complete': False}
                counts = dict(counts)
                counts['rollup_unverified'] = current + unverified
                counts.pop('current')
                progress['patient_counts'] = counts
            reasons = progress.get('waiting_reasons')
            if reasons is not None and not isinstance(reasons, dict):
                return {'status': 'invalid_progress', 'complete': False}
            if isinstance(counts, dict) and counts.get('rollup_unverified', 0):
                reasons = dict(reasons or {})
                patients = reasons.get('patients')
                if patients is not None and (not isinstance(patients, dict) or any(
                        not isinstance(key, str) or type(value) is not int or not 0 <= value < 2**63
                        for key, value in patients.items())):
                    return {'status': 'invalid_progress', 'complete': False}
                patients = dict(patients or {})
                patients['rollup_unverified'] = counts['rollup_unverified']
                reasons['patients'] = patients
                progress['waiting_reasons'] = reasons
            stages = progress.get('remaining_stages')
            stages = list(stages) if isinstance(stages, list) else []
            if 'rollup_freshness_witness' not in stages:
                stages.append('rollup_freshness_witness')
            progress.update(phase='waiting', complete=False,
                            proof_status='rollup_freshness_unverified',
                            proof_reason='患者集約の現行性を確認できません',
                            remaining_stages=stages)
            # Keep old observations as unverified; the next call evaluates
            # this same corpus without resetting a job's attempt generation.
            progress['proof_contract'] = _REPROCESS_PROOF_CONTRACT
            progress['proof_generation'] = None
            if progress != old_progress:
                with _sched_update(ledger) as sched:
                    if (sched.get('inference_reprocess') != old_progress
                            or any(sched.get(field, 0) != epochs[field] for field in fields)
                            or semantic_intake_hold.hold_epoch(ledger.db) != epochs['intake_hold_epoch']
                            or semantic_intake_unstored.unstored_epoch(ledger.db) != epochs['intake_unstored_epoch']
                            or ledger.db.execute('PRAGMA data_version').fetchone()[0] != version
                            or ledger.db.total_changes != changes):
                        return {'status': 'source_changed', 'complete': False, 'processed': 0}
                    sched['inference_reprocess'] = progress
            return {'status': progress['phase'], 'processed': 0, **progress}
        upper = ledger.db.execute('SELECT COALESCE(MAX(message_id),0) FROM messages').fetchone()[0]
        tail = upper > progress['seed_cursor']
        progress.update(phase='seed' if tail else 'verify',
                        cursor=progress['seed_cursor'] if tail else 0, upper=upper,
                        counts={}, dirty=False, verify_epochs=dict(epochs), complete=False,
                        proof_generation=proof_generation)
    if progress['phase'] in ('verify', 'verify_patients') and progress.get('proof_generation') != proof_generation:
        # Finish the bounded round, but never accept mixed-generation proofs.
        progress.update(dirty=True, complete=False)
    if progress['phase'] == 'verify_patients' and proof_expired:
        # Configuration/time changes invalidate accepted patient proofs, not
        # source enumeration or same-input retry rights.
        progress.update(patient_cursor=0, patient_counts={},
                        proof_contract=_REPROCESS_PROOF_CONTRACT, proof_started_at=now,
                        proof_checked_at=now, proof_valid_until=None, complete=False)
    if progress['phase'] == 'verify_patients':
        states = {'current', 'pending', 'held', 'paused', 'failed', 'incomplete', 'excluded',
                  'terminal_gap', 'repair_pending', 'rollup_unverified'}
        if (any(type(progress.get(key)) is not int or progress[key] < 0
                for key in ('patient_cursor', 'patient_upper'))
                or not isinstance(progress.get('patient_counts'), dict)
                or any(key not in states or type(value) is not int or value < 0
                       for key, value in progress['patient_counts'].items())):
            return {'status': 'invalid_progress', 'complete': False}
        rows = ledger.db.execute('SELECT project_id,fetch_reason FROM patients '
                                 'WHERE project_id>? AND project_id<=? ORDER BY project_id LIMIT ?',
                                 (progress['patient_cursor'], progress['patient_upper'], limit)).fetchall()
        counts = dict(progress['patient_counts'])
        processed = 0
        for row in rows:
            if deadline is not None and time.monotonic() >= deadline:
                break
            witness = {}
            state = _reprocess_patient_state(ledger, row, cfg, scfg, witness)
            if state == 'current':
                until = witness.get('valid_until')
                checked = witness.get('checked_at')
                if (type(until) not in (int, float) or not math.isfinite(until) or not now < until < 1e12
                        or type(checked) not in (int, float) or not math.isfinite(checked) or not now <= checked < until):
                    state = 'rollup_unverified'
                else:
                    prior = progress.get('proof_valid_until')
                    progress['proof_valid_until'] = until if prior is None else min(prior, until)
                    progress['proof_checked_at'] = max(progress.get('proof_checked_at', now), checked)
            counts[state] = counts.get(state, 0) + 1
            progress['patient_cursor'] = row['project_id']
            processed += 1
        with _sched_update(ledger) as sched:
            # Patient proofs are read-only. No local or external writer may
            # change their inputs before this batch's cursor is adopted.
            if (sched.get('inference_reprocess') != old_progress
                    or any(sched.get(field, 0) != epochs[field] for field in fields)
                    or ledger.db.execute('PRAGMA data_version').fetchone()[0] != version
                    or ledger.db.total_changes != changes
                    or _reprocess_proof_generation(ledger, cfg, scfg) != proof_generation):
                return {'status': 'source_changed', 'complete': False, 'processed': 0}
            actual = {field: sched.get(field, 0) for field in fields}
            actual['intake_hold_epoch'] = semantic_intake_hold.hold_epoch(ledger.db)
            actual['intake_unstored_epoch'] = semantic_intake_unstored.unstored_epoch(ledger.db)
            if any(sched.get(field + '_invalid') or type(value) is not int or not 0 <= value < 2**63
                   for field, value in actual.items()):
                return {'status': 'invalid_source_epoch', 'complete': False, 'processed': 0}
            progress['dirty'] = progress.get('dirty', False) or actual != epochs
            progress.update(actual)
            progress['patient_counts'] = counts
            if processed == len(rows) and (len(rows) < limit or progress['patient_cursor'] >= progress['patient_upper']):
                messages = progress.get('coverage', {}).get('counts', {})
                blocked_messages = {key: value for key, value in messages.items()
                    if value and key in ('pending', 'repair_required', 'held', 'failed', 'paused',
                                         'body_unavailable', 'empty_body', 'legacy_passed', 'legacy_skipped')}
                blocked_patients = {key: value for key, value in counts.items() if value and key not in ('current', 'excluded')}
                upper = ledger.db.execute('SELECT COALESCE(MAX(message_id),0) FROM messages').fetchone()[0]
                tail = upper > progress['seed_cursor']
                progress.update(future_upper=upper, tail_pending=tail)
                dirty = progress.get('dirty', False) or progress.get('verify_epochs', actual) != actual
                proof_time_valid = _reprocess_proof_time_valid(progress, time.time())
                progress['complete'] = bool((counts.get('current', 0) + counts.get('current_skipped', 0))
                    and not blocked_messages and not blocked_patients
                    and not tail and not dirty and not actual['intake_unstored_epoch'] and proof_time_valid
                    and progress.get('proof_valid_until') is not None
                    and progress.get('proof_generation') == proof_generation)
                progress['waiting_reasons'] = {'messages': blocked_messages, 'patients': blocked_patients}
                if actual['intake_unstored_epoch']:
                    progress['waiting_reasons']['intake_unstored'] = 'present'
                progress['remaining_stages'] = (['source_or_patient_proof']
                    if blocked_messages or blocked_patients or tail or dirty else [])
                unverified = bool(counts.get('rollup_unverified') or not counts or not proof_time_valid)
                progress['proof_status'] = ('current' if progress['complete'] else
                    'rollup_freshness_unverified' if unverified else 'incomplete')
                if unverified:
                    progress['proof_reason'] = '患者集約の現行性を確認できません'
                    progress['remaining_stages'].append('rollup_freshness_witness')
                else:
                    progress.pop('proof_reason', None)
                progress['verified_at'] = time.time()
                if tail or dirty:
                    progress.update(phase='seed' if tail else 'verify',
                        cursor=progress['seed_cursor'] if tail else 0, upper=upper,
                        counts={}, dirty=False, verify_epochs=dict(actual),
                        proof_generation=proof_generation)
                else:
                    progress['phase'] = 'complete' if progress['complete'] else 'waiting'
            sched['inference_reprocess'] = progress
        return {'status': progress['phase'], 'processed': processed, **progress}
    cap_state = _reprocess_cap_state(progress, now)
    wait_until = cap_state.get('cap_wait_until')
    if progress['phase'] == 'seed' and type(wait_until) in (int, float) and now < wait_until:
        progress['remaining_stages'] = ['reprocess_cap_window']
        with _sched_update(ledger) as sched:
            if not _reprocess_adoption_fences(ledger, sched, old_progress=old_progress,
                                              epochs=epochs, version=version, changes=changes):
                return {'status': 'source_changed', 'complete': False, 'processed': 0}
            sched['inference_reprocess'] = progress
        return {'status': 'cap_waiting', 'processed': 0, **progress}
    if type(wait_until) in (int, float) and now >= wait_until:
        cap_state['cap_wait_until'] = None

    # Active patients' newest stale semantic jobs are evaluated before the
    # bulk keyset, but the priority slice may use at most half of this pass's
    # frame. Adoption removes them from this candidate shape, so no persistent
    # priority queue is needed; the bulk walk below remains the completeness
    # backstop for archived patients and anything this bounded slice did not reach.
    adopt = primary_verdicts_consumed(scfg)
    priority_limit = limit // 2
    priority_rows, priority_scan_skip = (_priority_reprocess_rows(
        ledger.db, min(priority_limit, 32), generation, deadline)
        if adopt and priority_limit else ([], None))
    priority_planned, priority_sources, priority_seen = [], {}, set()
    priority_review_keys = []
    if priority_rows:
        for row in priority_rows:
            if deadline is not None and time.monotonic() >= deadline:
                break
            key = (row['project_id'], row['parent_id'] or row['message_id'])
            if key in priority_seen:
                continue
            priority_seen.add(key)
            _state, replay, reasons = _reprocess_row_plan(
                ledger, row, scfg, cfg, generation, priority_sources, adopt, deadline)
            if not reasons:
                # repair_required/failed rows are unresolved evidence, not scan noise.
                if _state in ('current', 'current_skipped', 'legacy_passed',
                              'legacy_skipped'):
                    priority_review_keys.append(
                        (row['project_id'], row['parent_id'] or row['message_id']))
                continue
            daily_limit = scfg.get('reprocess_daily_job_limit', 0)
            patient_limit = scfg.get('reprocess_patient_daily_limit', 0)
            patient_count = cap_state['cap_patients'].get(row['project_id'], 0)
            if daily_limit and cap_state['cap_total'] >= daily_limit:
                cap_state['cap_wait_until'] = _reprocess_next_day(now)
                break
            if patient_limit and patient_count >= patient_limit:
                continue
            priority_planned.append((row, replay))
            cap_state['cap_total'] += 1
            cap_state['cap_patients'][row['project_id']] = patient_count + 1
    bulk_limit = limit - (priority_limit if priority_planned else 0)
    priority_mids = {row['message_id'] for row, _plan in priority_planned}

    rows = ledger.db.execute(
        'SELECT m.message_id,m.project_id,m.parent_id,m.body_state,m.body_text,'
        'p.project_id AS patient_id,p.fetch_reason FROM messages m '
        'LEFT JOIN patients p ON p.project_id=m.project_id '
        'WHERE m.message_id>? AND m.message_id<=? ORDER BY m.message_id LIMIT ?',
        (progress['cursor'], progress['upper'], bulk_limit)).fetchall()
    planned, sources = [], {}
    cap_stopped = False
    # Without a reader of the job results the pass still observes coverage
    # but queues nothing; enabling one changes the proof generation and the
    # next round seeds what it then finds outdated.
    for row in rows:
        if deadline is not None and time.monotonic() >= deadline:
            break
        state, replay, reasons = _reprocess_row_plan(
            ledger, row, scfg, cfg, generation, sources, adopt, deadline)
        if row['message_id'] in priority_mids:
            replay, reasons = None, []
        if reasons:
            daily_limit = scfg.get('reprocess_daily_job_limit', 0)
            patient_limit = scfg.get('reprocess_patient_daily_limit', 0)
            patient_count = cap_state['cap_patients'].get(row['project_id'], 0)
            if daily_limit and cap_state['cap_total'] >= daily_limit:
                cap_state['cap_wait_until'] = _reprocess_next_day(now)
                cap_stopped = True
                break
            if patient_limit and patient_count >= patient_limit:
                cap_state.setdefault('cap_deferred_ids', []).append(row['message_id'])
                planned.append((row, 'cap_deferred', None))
                continue
            cap_state['cap_total'] += 1
            cap_state['cap_patients'][row['project_id']] = patient_count + 1
        planned.append((row, state, replay))
    with _sched_update(ledger) as sched:
        if not _reprocess_adoption_fences(ledger, sched, old_progress=old_progress,
                                          epochs=epochs, version=version, changes=changes):
            return {'status': 'source_changed', 'complete': False, 'processed': 0}
        priority_reviewed = 0
        for key in priority_review_keys:
            priority_reviewed += int(_mark_priority_reviewed(ledger, key, generation))
        for row, replay in priority_planned:
            _reprocess_adopt(ledger, row['project_id'], [row['message_id']],
                             generation, replay[1], replay[0], replay[2])
        for row, state, replay in planned:
            if replay is not None:
                _reprocess_adopt(ledger, row['project_id'], [row['message_id']],
                                 generation, replay[1], replay[0], replay[2])
            progress['counts'][state] = progress['counts'].get(state, 0) + 1
            progress['cursor'] = row['message_id']
            if progress['phase'] == 'seed':
                progress['seed_cursor'] = row['message_id']
        if not cap_stopped and len(planned) == len(rows) and (len(rows) < bulk_limit or progress['cursor'] >= progress['upper']):
            if progress['phase'] == 'seed':
                deferred_ids = cap_state.get('cap_deferred_ids') or []
                if deferred_ids:
                    restart = max(0, min(deferred_ids) - 1)
                    progress['cursor'] = progress['seed_cursor'] = restart
                    progress['cap_wait_until'] = _reprocess_next_day(now)
                    cap_state['cap_deferred_ids'] = []
                else:
                    progress['seed_cursor'] = max(progress['seed_cursor'], progress['upper'])
                    progress.update(phase='verify', cursor=0, counts={}, dirty=False, verify_epochs=dict(epochs),
                                    proof_generation=proof_generation)
            else:
                progress['coverage'] = {'counts': progress['counts'], 'observed_at': time.time(),
                                       'upper': progress['upper'], **epochs}
                progress.update(phase='verify_patients', counts={}, patient_cursor=0, patient_counts={},
                    proof_contract=_REPROCESS_PROOF_CONTRACT,
                    proof_started_at=time.time(), proof_checked_at=time.time(), proof_valid_until=None,
                    patient_upper=ledger.db.execute('SELECT COALESCE(MAX(project_id),0) FROM patients').fetchone()[0])
        progress['complete'] = False
        progress['tail_pending'] = progress['future_upper'] > progress['seed_cursor']
        priority_scan = {'status': priority_scan_skip or 'ok', 'candidates': len(priority_rows),
                         'observed_at': time.time()}
        if priority_reviewed:
            priority_scan['reviewed'] = priority_reviewed
        progress['priority_scan'] = priority_scan
        progress['remaining_stages'] = ['patient_context', 'rollup', 'karte']
        sched['inference_reprocess'] = progress
    processed_keys = {(row['project_id'], row['message_id']) for row, _state, _replay in planned}
    processed_keys.update((row['project_id'], row['message_id']) for row, _replay in priority_planned)
    report = {'status': progress['phase'], 'processed': len(processed_keys), **progress}
    if priority_planned:
        report['priority_processed'] = len(priority_planned)
    return report


@semantic_transport.with_local_model_scope
def reprocess_job(ledger, cfg, job, *, deadline=None, cfg_path=None):
    """Repair one stale-execution job through the shared reprocess contract.

    The drain calls this under the per-job lock before token, model or paid
    reservations. Only a pending contract=1 job whose stored execution
    generation is certainly outdated is re-seeded — classified per target
    through the same reprocess_target_state the bulk pass uses — through
    the same fenced adoption. cfg_path, when given, is re-read inside the
    adoption transaction so a mid-run config flip is honoured. Every other
    outcome returns a fixed status; the caller re-reads the fresh row.
    """
    if ledger.db.in_transaction:
        raise ValueError('inference_reprocess_transaction_active')
    if deadline is not None and time.monotonic() >= deadline:
        return {'status': 'deadline', 'complete': False}
    if cfg_path is not None:
        cfg = mcs_util.load_config(cfg_path)
    cfg = copy.deepcopy(cfg)
    scfg, errors = runtime_config(cfg)
    if errors or not primary_verdicts_consumed(scfg):
        return {'status': 'off', 'complete': False}
    generation = runtime.execution_generation(scfg)
    pid, root, job_id = job['project_id'], job['message_id'], job['job_id']
    row = ledger.db.execute(
        'SELECT substr(payload,1,?) AS payload,state,attempts FROM fetch_jobs '
        'WHERE job_id=? AND kind=? AND project_id=? AND message_id=?',
        (_REPROCESS_JOB_MAX_BYTES + 1, job_id, JOB_KIND, pid, root)).fetchone()
    if row is None or row['state'] != 'pending':
        return {'status': 'not_stale', 'complete': False, 'generation': generation}
    pl = semantic_store._reprocess_job_payload(ledger, row, pid, root)
    if pl is None:
        return {'status': 'unverified', 'complete': False, 'generation': generation}
    if not is_current(pl) or not _reprocess_execution_stale(pl, generation):
        return {'status': 'not_stale', 'complete': False, 'generation': generation}
    targets = pl.get('targets')
    if (not isinstance(targets, list) or not targets
            or any(type(mid) is not int or not 0 < mid < 2**63 for mid in targets)):
        return {'status': 'unverified', 'complete': False, 'generation': generation}
    want = runtime.JobToken.from_row(job)
    import semantic_intake_hold
    import semantic_intake_unstored
    from mcs_queries import paused
    original = _sched_state(ledger)
    old_progress = original.get('inference_reprocess')
    epochs = {field: original.get(field, 0)
              for field in ('source_epoch', 'analysis_epoch', 'job_state_epoch')}
    try:
        epochs['intake_hold_epoch'] = semantic_intake_hold.hold_epoch(ledger.db)
        epochs['intake_unstored_epoch'] = semantic_intake_unstored.unstored_epoch(ledger.db)
    except sqlite3.Error:
        return {'status': 'intake_hold_unverified', 'complete': False,
                'generation': generation}
    if any(original.get(field + '_invalid') or type(value) is not int
           or not 0 <= value < 2**63 for field, value in epochs.items()):
        return {'status': 'invalid_source_epoch', 'complete': False,
                'generation': generation}
    version = ledger.db.execute('PRAGMA data_version').fetchone()[0]
    changes = ledger.db.total_changes
    source_generation = ledger._semantic_source_generation(pid, root)
    if deadline is not None and time.monotonic() >= deadline:
        return {'status': 'deadline', 'complete': False, 'generation': generation}
    ledger.db.execute('BEGIN IMMEDIATE')
    with ledger.db:
        if deadline is not None and time.monotonic() >= deadline:
            return {'status': 'deadline', 'complete': False, 'generation': generation}
        try:
            sched, _ = _reservation_sched(ledger)
        except ValueError:
            return {'status': 'invalid_source_epoch', 'complete': False,
                    'generation': generation}
        if not _reprocess_adoption_fences(ledger, sched,
                old_progress=old_progress, epochs=epochs,
                version=version, changes=changes):
            return {'status': 'source_changed', 'complete': False,
                    'processed': 0, 'generation': generation}
        current = ledger.db.execute(
            'SELECT * FROM fetch_jobs WHERE job_id=?', (job_id,)).fetchone()
        if (current is None
                or not _job_identity_same(want, runtime.JobToken.from_row(current))):
            return {'status': 'source_changed', 'complete': False,
                    'processed': 0, 'generation': generation}
        live_cfg, live_scfg, live_generation = cfg, scfg, generation
        if cfg_path is not None:
            live_cfg = mcs_util.load_config(cfg_path)
            live_scfg, live_errors = runtime_config(live_cfg)
            if live_errors or live_scfg['mode'] == 'off':
                return {'status': 'off', 'complete': False,
                        'generation': generation}
            live_generation = runtime.execution_generation(live_scfg)
            if pl.get('execution_generation') == live_generation:
                return {'status': 'not_stale', 'complete': False,
                        'generation': live_generation}
        if (live_scfg['project_ids'] is not None
                and pid not in live_scfg['project_ids']):
            return {'status': 'excluded', 'complete': False,
                    'generation': live_generation}
        patient = ledger.db.execute(
            'SELECT fetch_reason FROM patients WHERE project_id=?', (pid,)).fetchone()
        if patient is not None and patient['fetch_reason'] in (
                'forbidden', 'permission_denied', 'access_revoked'):
            return {'status': 'excluded', 'complete': False,
                    'generation': live_generation}
        if paused(ledger.db, pid):
            return {'status': 'paused', 'complete': False,
                    'generation': live_generation}
        if (semantic_intake_unstored.has_unstored(ledger.db, pid)
                or semantic_intake_hold.has_held_root(ledger.db, pid, root)):
            return {'status': 'held', 'complete': False,
                    'generation': live_generation}
        extra = ({'deadline': deadline}
                 if live_scfg['summary_mode'] == 'off'
                 and live_scfg['loop_mode'] != 'off' else {})
        replay = []
        for mid in targets:
            trow = ledger.db.execute(
                'SELECT m.message_id,m.project_id,m.parent_id,m.body_state,'
                'm.body_text,p.project_id AS patient_id,p.fetch_reason '
                'FROM messages m LEFT JOIN patients p ON p.project_id=m.project_id '
                'WHERE m.project_id=? AND m.message_id=?', (pid, mid)).fetchone()
            if trow is None:
                return {'status': 'unverified', 'complete': False,
                        'generation': live_generation}
            if deadline is not None and time.monotonic() >= deadline:
                return {'status': 'deadline', 'complete': False,
                        'generation': live_generation}
            tstate = semantic_store.reprocess_target_state(
                ledger, trow, live_scfg, cfg=live_cfg, **extra)
            if tstate in _REPAIR_REPLAY_STATES:
                replay.append(mid)
        if not replay:
            return {'status': 'targets_current', 'complete': False,
                    'generation': live_generation}
        if deadline is not None and time.monotonic() >= deadline:
            return {'status': 'deadline', 'complete': False,
                    'generation': live_generation}
        for mid in replay:
            if deadline is not None and time.monotonic() >= deadline:
                # Adoption is all-or-nothing: a partial re-seed would leave
                # the job bound to the live generation with mixed target
                # freshness, so expire before committing any of it.
                ledger.db.rollback()
                return {'status': 'deadline', 'complete': False,
                        'generation': live_generation}
            arrival = _reprocess_arrival_event(ledger.db, pid, [mid],
                                               'pending', pl)
            reasons = ['stale_execution_generation']
            if pl.get('source_generation') != source_generation:
                reasons.append('stale_source_generation')
            _reprocess_adopt(ledger, pid, [mid], live_generation, arrival,
                             source_generation, reasons)
        after = ledger.db.execute(
            'SELECT substr(payload,1,?) AS payload,state FROM fetch_jobs WHERE job_id=?',
            (_REPROCESS_JOB_MAX_BYTES + 1, job_id)).fetchone()
        pl_after = (semantic_store._reprocess_job_payload(ledger, after, pid, root)
                    if after is not None else None)
        if (after is not None and after['state'] == 'pending'
                and isinstance(pl_after, dict) and is_current(pl_after)
                and type(pl_after.get('execution_contract')) is int
                and pl_after.get('execution_contract') == 1
                and pl_after.get('execution_generation') == live_generation):
            return {'status': 'repaired', 'complete': False, 'processed': 1,
                    'generation': live_generation, 'adopted': True}
        if semantic_intake_hold.has_held_root(ledger.db, pid, root):
            # A legitimate intake-hold record written by semantic_seed_tx
            # commits with this transaction per the existing seed contract.
            return {'status': 'held', 'complete': False,
                    'generation': live_generation, 'adopted': True}
        ledger.db.rollback()
        return {'status': 'unverified', 'complete': False,
                'generation': live_generation}


_REALTIME_ORDER = ("CASE WHEN next_try<=updated_at THEN updated_at "
                   "ELSE created_at END DESC, job_id DESC")


_REALTIME_KEY = "CASE WHEN next_try<=updated_at THEN updated_at ELSE created_at END"


LONG_FREE_DEFER_CAP = 24


_LONG_DEFERS_MAX = 500


_LONG_DEFERS_SCAN_BYTES = 8 * 1024 * 1024

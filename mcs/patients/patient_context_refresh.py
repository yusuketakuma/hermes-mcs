"""Advance fair patient context work while preserving inference and publication evidence."""
from contextlib import ExitStack, closing as closing, contextmanager as contextmanager
from datetime import datetime as datetime
import copy as copy
import hashlib as hashlib
import json as json
import os as os
from pathlib import Path as Path
from typing import NamedTuple
import re as re
import sqlite3 as sqlite3
import local_llm as local_llm
import semantic_policy
import initial_import_state as initial_import_state
import cloud_inference as cloud_inference
import cloud_backlog as cloud_backlog
import inference_dependency_loss as dependency_loss
import patient_context_artifacts as context_artifacts
from clinical_chunking import PLAN_VERSION as PLAN_VERSION
from mcs_queries import JST as JST
from mcs_util import html_to_text as html_to_text, loads_dict as loads_dict, safe_error_code as safe_error_code, strict_json as strict_json, valid_hash as valid_hash
from inference_version import VERSION_KEY as VERSION_KEY, current_meta_pred as current_meta_pred, read_version as read_version
import patient_context_plan as context_plan
import patient_context_selection as context_selection
import patient_context_schedule as context_schedule
import patient_context_quota as context_quota
import mcs_queries as context_queries
import patient_context_refresh_state
import cloud_send_admission
import patient_context_quality_receipts
import patient_context_refresh_sources
import patient_context_refresh_readiness
import patient_context_quality_controller
import writer_lock as writer_lock
from patient_context_refresh_state import (
    CALL_SECONDS as CALL_SECONDS,
    CHUNK as CHUNK,
    COMMIT_MARGIN as COMMIT_MARGIN,
    CURRENT_VERSION as CURRENT_VERSION,
    Deferred as Deferred,
    KIND as KIND,
    PROGRESS as PROGRESS,
    QUALITY as QUALITY,
    QUALITY_CLAIM as QUALITY_CLAIM,
    QUALITY_FAIL as QUALITY_FAIL,
    QUALITY_PASS as QUALITY_PASS,
    QUALITY_REPAIR as QUALITY_REPAIR,
    QUALITY_REPAIR_CANDIDATE as QUALITY_REPAIR_CANDIDATE,
    QUALITY_RETRY as QUALITY_RETRY,
    QUALITY_SKIP as QUALITY_SKIP,
    SCAN as SCAN,
    SOURCE_REPAIR as SOURCE_REPAIR,
    SOURCE_REPAIR_CANDIDATE as SOURCE_REPAIR_CANDIDATE,
    _INTERNAL_PROOF as _INTERNAL_PROOF,
    _SCAN_CODE as _SCAN_CODE,
    _SUMMARY_CODE as _SUMMARY_CODE,
    _checks as _checks,
    _cloud_input_binding as _cloud_input_binding,
    _comparison_context as _comparison_context,
    _contract as _contract,
    _digest as _digest,
    _facts_sig as _facts_sig,
    _latest as _latest,
    _local_provenance as _local_provenance,
    _out_of_scope as _out_of_scope,
    _published_version as _published_version,
    _quality_assessment as _quality_assessment,
    _quality_expected as _quality_expected,
    _quality_kind as _quality_kind,
    _replace as _replace,
    _route as _route,
    _save_source_chunk_tx as _save_source_chunk_tx,
    _scan_sig as _scan_sig,
    _source_quality_hold_key as _source_quality_hold_key,
    _sources_intact as _sources_intact,
    _summary_contract as _summary_contract,
    acquire_run_lock as acquire_run_lock,
    options as options,
    route_accepts as route_accepts,
    time as time,
    workday_window as workday_window
)
from patient_context_quality_receipts import (
    _new_summary_repair_response as _new_summary_repair_response,
    _quality_answers as _quality_answers,
    _quality_claim as _quality_claim,
    _quality_failed as _quality_failed,
    _quality_owns as _quality_owns,
    _quality_pass_content as _quality_pass_content,
    _quality_passed as _quality_passed,
    _quality_skip_receipt as _quality_skip_receipt,
    _quality_store_answers as _quality_store_answers
)
from patient_context_refresh_sources import (
    _ScanInterrupted as _ScanInterrupted,
    _all_facts as _all_facts,
    _candidate_reader as _candidate_reader,
    _coverage as _coverage,
    _current_scans as _current_scans,
    _current_scans_snapshot as _current_scans_snapshot,
    _hydrate_source_body as _hydrate_source_body,
    _quality_capture as _quality_capture,
    _quality_input as _quality_input,
    _scan_check as _scan_check,
    _scan_facts as _scan_facts,
    _scan_read_owner as _scan_read_owner,
    _scan_ready as _scan_ready,
    _scans_from_read as _scans_from_read,
    _snapshot as _snapshot,
    _source_chunks as _source_chunks,
    _source_occurrence as _source_occurrence,
    _source_quality_capture as _source_quality_capture,
    _source_quality_verified as _source_quality_verified,
    _source_repair_chunks as _source_repair_chunks,
    _source_repair_header as _source_repair_header,
    _source_repair_inputs as _source_repair_inputs,
    _source_repair_parts as _source_repair_parts,
    _source_repair_units as _source_repair_units,
    _source_repair_update_tx as _source_repair_update_tx,
    _summary_valid as _summary_valid,
    _verify_source_repair_rows as _verify_source_repair_rows
)
from patient_context_refresh_readiness import (
    _capture_readiness as _capture_readiness,
    _cloud_extraction_ready as _cloud_extraction_ready,
    _context_view_input as _context_view_input,
    _extraction_qc_ready as _extraction_qc_ready,
    _full_write_readiness as _full_write_readiness,
    _inference_coverage as _inference_coverage,
    _inference_ready as _inference_ready,
    _observe_readiness as _observe_readiness,
    _pending as _pending,
    _quality_publication_allowed as _quality_publication_allowed,
    _raw_extraction_current as _raw_extraction_current,
    _readiness_for_write as _readiness_for_write,
    _ready as _ready,
    _required_cloud_extraction_contract as _required_cloud_extraction_contract,
    _saved_cloud_contract as _saved_cloud_contract,
    _summary_repair_publication as _summary_repair_publication,
    context_view_input as context_view_input,
    context_view_read as context_view_read,
    inference_coverage as inference_coverage,
    lane_metrics as lane_metrics,
    pending_estimate as pending_estimate,
    status as status
)
from patient_context_quality_controller import (
    _ask as _ask,
    _quality_step as _quality_step,
    _scan as _scan,
    _source_repair_seal as _source_repair_seal,
    _summary as _summary
)


# Why a paid answer was unusable after the unit's own validation: recorded against that answer's
# reservation (cloud_policy.VALIDATION_FAILURE_KIND), so it is never taken up again and the same
# request is resent only within the send guard's billed limit, after which local work replaces it.
_VALIDATION_FAILURES = frozenset({
    'patient_context_length_stop',
    'patient_context_invalid_response',
    'patient_context_unsupported_summary',
    # a scan answer refused whole, with no finer split of its chunk left to ask
    'patient_context_invalid_items',
    'patient_context_unsupported_items',
    'patient_context_unsplittable_assertion',
})


def _completed_cloud_receipts(ledger, provider, *, answered_only=False):
    """Recheck the existing paid receipts before retaining or adopting a unit."""
    import cloud_policy
    reservations = provider.answered_reservations if answered_only else provider.completed_reservations
    wanted = {r["reservation_id"]: r for r in reservations}
    rows = ledger.db.execute(
        "SELECT artifact_id FROM artifacts WHERE kind='cloud_usage_reserve' AND "
        "CASE WHEN json_valid(meta) THEN json_extract(meta,'$.reservation_id') END "
        "IN (SELECT value FROM json_each(?))", (json.dumps(sorted(wanted)),)).fetchall()
    evidence = cloud_policy.reservation_evidence_batch(ledger.db, [r[0] for r in rows])
    if (not wanted or len(wanted) != len(reservations) or len(evidence) != len(wanted)
            or {r["reservation"]["reservation_id"] for r in evidence.values()} != set(wanted)
            or any(r["reservation"] != wanted[r["reservation"]["reservation_id"]]
                   for r in evidence.values())):
        raise ValueError("patient_context_cloud_receipt_changed")
    return evidence


_FAILURE_DETAIL = re.compile(r"[a-z][a-z0-9_]{2,80}")


def _quality_unavailable_detail(exc):
    """Bounded cause for quality-unavailable deferrals: delay codes, coded
    snake_case ValueErrors and exception type names only — never payloads."""
    if isinstance(exc, patient_context_refresh_state.Deferred):
        return str(exc)
    if type(exc) is ValueError and _FAILURE_DETAIL.fullmatch(str(exc)):
        return str(exc)
    return type(exc).__name__


def _quality_detail_field(code, deferred_reason, *, failure, child_wait):
    """The ``quality_detail`` a pass result carries: only for a quality deferral, never for a failure or a child wait."""
    if (code is None or failure or child_wait or not deferred_reason
            or not deferred_reason.startswith((patient_context_refresh_state.SUMMARY_QUALITY,
                                               patient_context_refresh_state.SOURCE_QUALITY))):
        return {}
    return {"quality_detail": patient_context_refresh_state.bounded_quality_detail(code)}


def _quality_save_refusal(db, pid, live_cfg, live_policy, problems, sources, identity, keys, skipped, selected,
                          *, expected=None):
    """The save-time gate that refuses one audited identity, or None while its policy and receipts hold."""
    import cloud_policy
    import extract_llm
    import semantic_jev
    if (problems or not patient_context_quality_receipts._quality_scope_allowed(db, pid, live_cfg, sources)
            or keys != patient_context_refresh_state._credential_tag(
                semantic_jev.api_key(), cloud_policy.selected_key(extract_llm.HOME, live_cfg))
            or identity["assessment"] != patient_context_refresh_state._quality_assessment(live_policy)):
        return "save_policy_changed"
    if ((not patient_context_quality_receipts._quality_skip_receipt(db, pid, identity, selected, live_policy["match_threshold"])
         if skipped else not patient_context_quality_receipts._quality_passed(db, pid, identity, expected=expected))
            or patient_context_quality_receipts._quality_failed(db, pid, identity)):
        return "save_receipt_invalid"
    return None


def _quality_source_changed(code):
    """The save-time quality refusal, naming the gate it stopped at."""
    return {"status": "source_changed", "done": 0,
            "quality_detail": patient_context_refresh_state.bounded_quality_detail(code)}


# Which patients a worker serves. ``cloud``: the context children, patients the cloud scope
# serves. ``local``: a local lane while a child serves the cloud lane, every other patient.
# ``local_takeover``: a local lane once no child has served for the grace period, every patient,
# with the cloud off for the unit. ``any``: every patient, the path without roles.
ROLES = ("any", "cloud", "local", "local_takeover")
# Each role family keeps its own patient-scan bookmark in the shared progress row.
_SCAN_KEYS = ("patient_scan", "patient_scan_local")
# A worker continues with the patient it just progressed: that patient's next unit (the next chunk
# or source of its scan, the next step of a quality check) is evaluated before the fair turn, for at
# most CONTINUE_UNITS consecutive units, each started within CONTINUE_S of the end of the first.
CONTINUE_UNITS = 8
CONTINUE_S = 120
# A patient whose rebuild hides its context is finished first for up to this many consecutive
# units, with no time bound.
PREFER_LIMIT = 32
_PREFER = "_patient_context_prefer"
# Under ``local_takeover`` a unit that holds cloud work waits for a context child with this
# reason. The wait belongs to that patient, not to the lane: the worker passes over the patient
# for as long as a child waits after a cloud defer (``cloud_backlog._context_retry_delay``) and
# moves on, in the same pass, to a patient it can serve, for at most this many units.
CHILD_WAIT_REASON = "patient_context_cloud_deferred:cloud_worker_unavailable"
CHILD_WAIT_S = 60
CHILD_WAIT_UNITS = 8
_CHILD_WAIT = "_patient_context_child_wait"
# A pass over more patients than its candidate budget that found nothing due, waiting or
# interrupted. ``cloud_backlog._context_retry_delay`` paces it like other idle waits.
NOTHING_DUE_REASON = "patient_context_nothing_due"


def _scan_key(role):
    return "patient_scan_local" if role in ("local", "local_takeover") else "patient_scan"


def run_due(ledger, cfg, *, deadline, admit, complete=None, local_admit=None, role="any"):
    """Advance one fair idle-lane unit, freezing inputs across inference and commit.

    ``complete(project_id)`` gates legacy whole-patient work. Frozen source
    scopes prove their own post-level inference and acquisition evidence.
    ``role`` names the patients this worker serves (``ROLES``)."""
    if role not in ROLES:
        raise ValueError("patient_context_role_invalid")
    if ledger.db.in_transaction:
        return {"status": "deferred", "done": 0, "reason": "transaction_active"}
    unit = ledger.__dict__.pop("_patient_context_completed", None)
    resumed = unit is not None
    if unit is None:
        unit = _run_due(ledger, cfg, deadline=deadline, admit=admit,
                        complete=complete, local_admit=local_admit, role=role)
    try:
        outcome = unit.send((cfg, deadline, admit, complete)) if resumed else next(unit)
    except StopIteration as finished:
        return finished.value
    except BaseException:
        unit.close()
        raise
    # Only a completed paid A/B unit may yield. No TX, cursor, run lock,
    # request slot, transport or patient lock is held across this suspension.
    # Ledger.close pops and closes this one unit without running any
    # save/disposition code.
    ledger.__dict__["_patient_context_completed"] = unit
    return outcome


def _advance_patient_scan(ledger, expected, bookmark, deadline, admit, *, observed_out=None,
                          key="patient_scan"):
    import extract_llm

    def _mark(reason):
        if observed_out is not None:
            observed_out['scan_refusal'] = reason

    # Admission may start external commands (the memory check): here it runs before the write lock is taken.
    if patient_context_refresh_state.time.monotonic() + patient_context_refresh_state.COMMIT_MARGIN >= deadline:
        _mark('deadline')
        return None
    if not admit():
        _mark('admission')
        return None
    with patient_context_refresh_sources._scan_writer_wait(ledger.db, deadline):
        try:
            ledger.db.execute('BEGIN IMMEDIATE')
            if patient_context_refresh_state.time.monotonic() + patient_context_refresh_state.COMMIT_MARGIN >= deadline:
                refusal = 'deadline'
            elif not extract_llm._writer_current(full=True):
                refusal = 'writer_generation'
            elif patient_context_refresh_state._latest(ledger.db, patient_context_refresh_state.PROGRESS, 0) != expected:
                refusal = 'bookmark_cas'
            else:
                refusal = None
            if refusal is not None:
                _mark(refusal)
                ledger.db.rollback()
                return None
            content, meta = expected
            # The other role family's bookmark is kept as it is.
            content = {**content, key: bookmark}
            patient_context_refresh_state._replace(ledger, patient_context_refresh_state.PROGRESS, 0, content, meta)
            if not extract_llm._writer_current(full=True):
                _mark('writer_generation')
                ledger.db.rollback()
                return None
            ledger.db.commit()
            return content, patient_context_refresh_state._artifact_meta(patient_context_refresh_state.PROGRESS, meta, None)
        except sqlite3.Error as exc:
            ledger.db.rollback()
            # An exhausted writer wait is lock contention, not a read failure.
            if _locked_sqlite(exc):
                return None
            raise
        except BaseException:
            ledger.db.rollback()
            raise


_SQLITE_ERROR_NAME = re.compile(r'SQLITE_[A-Z_]{1,40}')


def _sqlite_error_name(exc):
    """The standard SQLite error name of a failed scan read, or ``unclassified``; never its text."""
    name = getattr(exc, 'sqlite_errorname', None)
    return name if type(name) is str and _SQLITE_ERROR_NAME.fullmatch(name) else 'unclassified'


def _scan_covered(db, seen):
    return db.execute('SELECT 1 FROM patients WHERE project_id>0 AND project_id NOT IN '
                      '(SELECT value FROM json_each(?)) ORDER BY project_id LIMIT 1',
                      (json.dumps(sorted(seen)),)).fetchone() is None


def _generation_input(snapshot, facts):
    # A cloud route generates without the local model; a local one counts a
    # model change as a new generation against the quota.
    route = snapshot['route']
    producer = route['provider'] if route['provider'] else {'local_model': route['local_model']}
    return patient_context_refresh_state._digest([
        "patient_context_generation_v1", snapshot['source_sig'],
        patient_context_refresh_state._facts_sig(facts), snapshot['contract'], producer])


def _generation_plan(db, pid, cfg, snapshot, now, *, cohort=False):
    """Observe quota for the same hydrated input used by the overview caller.

    ``cohort`` says this overview covers every source the patient may use now. Such an
    overview, after local work replaced paid cloud scans (progress ``rebuild_summary``),
    skips the generation interval once, like the first full one after a partial one."""
    hydrated = patient_context_refresh_sources._snapshot(
        db, pid, cfg, route=snapshot['route'], source_keys=snapshot.get('source_scope'))
    if hydrated['source_sig'] != snapshot['source_sig']:
        raise ValueError('patient_context_source_changed')
    workday_id, _ = patient_context_refresh_state.workday_window(now)
    facts, _ = patient_context_refresh_sources._all_facts(db, pid, hydrated, workday_id, cfg=cfg)
    old, meta = patient_context_refresh_state._latest(db, patient_context_refresh_state.KIND, pid)
    same = (bool(old) and old.get('facts_sig') == patient_context_refresh_state._facts_sig(facts)
        and meta.get('source_sig') == snapshot['source_sig']
        and patient_context_refresh_state.route_accepts(snapshot['route'], meta))
    quality = patient_context_quality_receipts._summary_quality_required(db, pid, snapshot)
    key = _generation_input(snapshot, facts)
    prior_coverage = meta.get('source_coverage')
    if prior_coverage is not None and not isinstance(prior_coverage, dict):
        raise ValueError('patient_context_generation_unverified')
    prior_coverage = prior_coverage or {}
    partial = bool(prior_coverage and (prior_coverage.get('unreflected')
        or prior_coverage.get('acquisition_complete') is False))
    coverage = snapshot.get('source_coverage') or {}
    full = (snapshot['acquisition']['complete'] and not coverage.get('unreflected')
        and snapshot['dependencies']['complete'] and snapshot['attachment_coverage']['complete'])
    catchup = False
    if partial and full:
        scans = patient_context_refresh_sources._current_scans(
            db, pid, snapshot['sources'], snapshot['route'], cfg=cfg)
        full = all(patient_context_refresh_sources._scan_usable(scans.get(context_plan.source_key(source), {}))
                   for source in snapshot['sources'] if context_plan.source_usable(source))
        taken = db.execute("SELECT json_extract(content,'$.catchup_generation') FROM artifacts WHERE kind=? "
            "AND project_id=? AND CASE WHEN json_valid(content) THEN json_extract(content,'$.catchup_generation') "
            "IS NOT NULL ELSE 0 END ORDER BY artifact_id DESC LIMIT 1", (patient_context_refresh_state.PROGRESS, pid)).fetchone()
        if taken is not None and not valid_hash(taken[0]):
            raise ValueError('patient_context_generation_unverified')
        catchup = bool(full and (taken is None or taken[0] == key))
    progress, _ = patient_context_refresh_state._latest(db, patient_context_refresh_state.PROGRESS, pid)
    rebuilt = cohort and progress.get('rebuild_summary') is True
    if rebuilt and not catchup:
        # Arming the flag dropped any earlier binding, so this one names the rebuild's overview.
        taken = progress.get('catchup_generation')
        if taken is not None and not valid_hash(taken):
            raise ValueError('patient_context_generation_unverified')
        catchup = taken is None or taken == key
    return {'input_key': key, 'catchup': catchup, 'rebuilt': rebuilt,
            'needed': bool(facts) and not same or quality}


_WAIT_COUNTER_KEYS = (
    'wait_no_eligible_sources', 'wait_no_due_lane', 'wait_generation_quota',
    'wait_readiness_unverified', 'wait_dependency_incomplete',
    'wait_other_role', 'wait_patient_busy', 'wait_cloud_worker', 'wait_paid_history',
)
# Patients of the other worker role, and patients passed over while their unit waits for a
# context child or are paced after a paid-history conflict, do not use the pass's candidate budget, up to this many.
_ROLE_SKIP_LIMIT = 64
_SCAN_COUNTER_KEYS = _WAIT_COUNTER_KEYS + ('skip_patient_invalid',)
_DENIAL_KEYS = ('generation_reason', 'unverified_records')
_GENERATION_UNVERIFIED = 'patient_context_generation_unverified'
_HISTORY_WAIT = '_patient_context_history_wait'
HISTORY_WAIT_S = 60


def _note_generation_denial(observed_out, quota):
    """Keep one generation-quota denial per pass; an unreadable record outranks other reasons.

    The record count always belongs to the reason kept, never a mix of patients."""
    reason = quota.get('reason')
    if reason is None:
        return
    records = quota.get('unverified_records', 0)
    held = observed_out.get('generation_reason')
    if held is None or (reason == _GENERATION_UNVERIFIED and held != _GENERATION_UNVERIFIED):
        observed_out['generation_reason'], observed_out['unverified_records'] = reason, records
    elif held == reason:
        observed_out['unverified_records'] = max(observed_out['unverified_records'], records)


def _locked_sqlite(exc):
    """Whether ``exc`` is an exhausted lock wait (busy/locked), not a stored-state fault."""
    return getattr(exc, 'sqlite_errorcode', 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _raise_if_systemic(unreadable, scanned):
    """Re-raise when no scanned patient was readable and two or more failed alike.

    The same code from every patient points at configuration or code, not at
    one patient's stored rows, so the pass reports an error instead of skips."""
    if (len(unreadable) >= 2 and len(unreadable) == scanned
            and len({(type(exc), safe_error_code(exc)) for exc in unreadable}) == 1):
        raise unreadable[0]


class _Selection:
    """One selection pass: its inputs, the scan bookmark it holds and the counters its stages share."""

    def __init__(self, ledger, cfg, now, deadline, admit, complete, *, observed_out, role, patient_lock_out,
                 prefer, passed_over, history_waits):
        self.ledger = ledger
        self.cfg = cfg
        self.now = now
        self.deadline = deadline
        self.admit = admit
        self.complete = complete
        self.observed_out = observed_out
        self.role = role
        self.patient_lock_out = patient_lock_out
        # Taken (set to None) by the first reservation.
        self.prefer = prefer
        self.passed_over = passed_over
        self.history_waits = history_waits
        self.cloud_scan = patient_context_refresh_readiness._cloud_scan_for(ledger, cfg)
        self.scan_key = _scan_key(role)
        self.scanned, self.waiting, self.seen = 0, 0, set()
        self.scan_reads, self.scan_interrupts = 0, 0
        self.unreadable = []
        self.best, self.selected = {}, None
        # The live PROGRESS row (content, meta) the scan bookmark was last read from or written to.
        self.rotation = None
        self.covered = False
        self.role_skips = 0

    def count(self, key):
        if self.observed_out is not None:
            self.observed_out[key] += 1

    def passed(self, pid):
        """Count a patient another role serves, or whose unit waits for a context child."""
        if self.role in ("local", "cloud") and self.cloud_scan(pid) != (self.role == "cloud"):
            self.count('wait_other_role')
            return True
        if pid in self.passed_over:
            self.count('wait_cloud_worker')
            self.waiting += 1
            return True
        if pid in self.history_waits:
            self.count('wait_paid_history')
            self.waiting += 1
            return True
        return False

    def persist(self, value):
        """Write ``value`` as this role's scan bookmark if ``rotation`` is still the live row; any refusal interrupts the scan."""
        self.rotation = _advance_patient_scan(self.ledger, self.rotation, value, self.deadline, self.admit,
                                              observed_out=self.observed_out, key=self.scan_key)
        if self.rotation is None:
            raise patient_context_refresh_sources._ScanInterrupted('patient_context_scan_changed')


def _select_patient(ledger, cfg, now, deadline, admit, complete, *, observed_out=None, role="any",
                    patient_lock_out=None, prefer=None, passed_over=(), history_waits=()):
    """Advance a bounded scan before evaluating each patient's current evidence.

    ``role`` skips the patients another worker role serves, a patient another worker holds
    is skipped as busy, and a patient in ``passed_over`` (its unit waits for a context child)
    or in ``history_waits`` (paced after a paid-history conflict) is skipped as waiting. The selected
    patient's lock is appended to ``patient_lock_out`` as ``(pid, fd)``; without that list no
    lock outlives the selection. ``prefer`` is evaluated
    first, without moving the scan bookmark."""
    if observed_out is not None:
        observed_out.update(dict.fromkeys(_SCAN_COUNTER_KEYS, 0))
    sel = _Selection(ledger, cfg, now, deadline, admit, complete, observed_out=observed_out, role=role,
                     patient_lock_out=patient_lock_out, prefer=prefer, passed_over=passed_over,
                     history_waits=history_waits)
    try:
        _scan_candidates(sel)
        _raise_if_systemic(sel.unreadable, sel.scanned)
    # scan_interrupts counts every early abort (contention, deadline or
    # read failure) — finite-slice completion keeps it at 0.
    except patient_context_refresh_sources._ScanInterrupted:
        sel.scan_interrupts += 1
        if observed_out is not None and 'scan_refusal' not in observed_out:
            observed_out['scan_refusal'] = 'scan_interrupted'
        sel.best, sel.selected, sel.covered = {}, None, False
    except sqlite3.Error as exc:
        sel.scan_interrupts += 1
        if observed_out is not None:
            observed_out['scan_refusal'] = 'scan_interrupted' if _locked_sqlite(exc) else 'read_sqlite'
            observed_out['scan_sqlite_error'] = _sqlite_error_name(exc)
        sel.best, sel.selected, sel.covered = {}, None, False
    except OSError:
        sel.scan_interrupts += 1
        if observed_out is not None:
            observed_out['scan_refusal'] = 'read_io'
        sel.best, sel.selected, sel.covered = {}, None, False
    except ValueError as exc:
        if exc.args == ('patient_scan_bookmark_invalid',):
            refusal = 'invalid_bookmark'
        elif exc.args == ('patient_scan_source_invalid',):
            refusal = 'invalid_source'
        else:
            raise
        sel.scan_interrupts += 1
        if observed_out is not None:
            observed_out['scan_refusal'] = refusal
        sel.best, sel.selected, sel.covered = {}, None, False
    if sel.selected is None and patient_lock_out:
        # An aborted pass keeps no patient.
        while patient_lock_out:
            _release_patient_lock(patient_lock_out.pop())
    return (sel.best, sel.selected, sel.rotation, sel.scanned, sel.waiting, sel.covered, sel.scan_reads,
            sel.scan_interrupts)


def _scan_candidates(sel):
    """Reserve and evaluate up to eight candidates, each reserved under the selection lock,
    until one is selected or the scan covers every patient."""
    candidates = 0
    while candidates < 8 and not sel.covered and sel.role_skips < _ROLE_SKIP_LIMIT:
        fd, reason = _wait_selection_lock(sel.ledger.db, sel.deadline)
        if fd is None:
            if not candidates and not sel.role_skips:
                raise _SelectionUnavailable(reason)
            if sel.observed_out is not None:
                sel.observed_out['selection_refusal'] = reason
            sel.scan_interrupts += 1
            break
        with ExitStack() as scan:
            try:
                reader = scan.enter_context(patient_context_refresh_sources._candidate_reader(sel.ledger, sel.deadline))
                patient_context_refresh_sources._scan_check(reader.db)
                skipped_before = sel.role_skips
                preferred = sel.prefer is not None
                pid = _reserve_candidate(sel, reader)
            finally:
                os.close(fd)
            if pid is None and sel.role_skips > skipped_before:
                continue   # a batch of other-role skips uses no candidate
            candidates += 1
            if pid is not None and pid not in sel.seen:
                outcome = _consider_patient(sel, reader, pid)
                if outcome == 'selected':
                    sel.selected = pid
                    # Peers may have claimed a different patient's lane during this read.
                    sel.rotation = patient_context_refresh_state._latest(
                        sel.ledger.db, patient_context_refresh_state.PROGRESS, 0)
                    break
                if preferred or outcome in ('skipped', 'other_role'):
                    continue
            if sel.role_skips < _ROLE_SKIP_LIMIT and _scan_covered(reader.db, sel.seen):
                sel.covered = True


def _reserve_candidate(sel, reader):
    """Reserve the next candidate from the live bookmark before reading its evidence."""
    sel.rotation = patient_context_refresh_state._latest(reader.db, patient_context_refresh_state.PROGRESS, 0)
    if sel.prefer is not None:
        pid, sel.prefer = sel.prefer, None
        return pid
    bookmark = sel.rotation[0].get(sel.scan_key)
    yield_after = patient_context_refresh_state.time.monotonic() + 1.0
    while True:
        patient_context_refresh_sources._scan_check(reader.db)
        # Expensive activity ordering must not consume the fair turn's chance.
        reader.db.scan_until = min(sel.deadline - patient_context_refresh_state.COMMIT_MARGIN,
                                   patient_context_refresh_state.time.monotonic() + 1.0)
        try:
            plan = context_schedule.plan(reader.db, bookmark)
        except Exception:
            # A cancelled candidate query still uses its turn; retain the query error.
            try:
                sel.persist(context_schedule.advance_turn(bookmark))
            except Exception:
                pass
            raise
        finally:
            reader.db.scan_until = sel.deadline - patient_context_refresh_state.COMMIT_MARGIN
        bookmark, pid = plan['next'], plan['project_id']
        if pid is None or pid in sel.seen or not sel.passed(pid):
            sel.persist(bookmark)
            return pid
        # Fold consecutive other-role patients into one bookmark write.
        sel.seen.add(pid)
        sel.role_skips += 1
        if sel.role_skips >= _ROLE_SKIP_LIMIT or _scan_covered(reader.db, sel.seen):
            sel.covered = sel.role_skips < _ROLE_SKIP_LIMIT
            sel.persist(bookmark)
            return None
        if patient_context_refresh_state.time.monotonic() >= yield_after:
            sel.persist(bookmark)
            return None


def _consider_patient(sel, reader, pid):
    """Evaluate one patient: ``selected``, ``checked`` (then test coverage), ``skipped`` or ``other_role``."""
    sel.seen.add(pid)
    if sel.passed(pid):
        return 'other_role'
    sel.scanned += 1
    lock = _patient_lock(reader.db, pid)
    if lock is None:
        # Another worker is on this patient (or its lock cannot be taken): not this pass's.
        sel.count('wait_patient_busy')
        sel.waiting += 1
        return 'checked'
    kept = False
    try:
        if _read_patient(sel, reader, pid) == 'skipped':
            return 'skipped'
        if sel.best:
            if sel.patient_lock_out is not None:
                sel.patient_lock_out.append((pid, lock))
                kept = True
            return 'selected'
        return 'checked'
    finally:
        if not kept:
            os.close(lock)


def _read_patient(sel, reader, pid):
    """Judge each lane scope of one locked patient into ``sel.best``; ``skipped`` when it has none to judge.

    Unreadable stored state undoes the patient's counters and empties ``sel.best``, and is counted
    as invalid when it lies in the patient's scope."""
    observed_out = sel.observed_out
    waiting_before = sel.waiting
    counters_before = ({key: observed_out[key] for key in _WAIT_COUNTER_KEYS}
                       if observed_out is not None else None)
    denial_before = ({key: observed_out.get(key) for key in _DENIAL_KEYS}
                     if observed_out is not None else None)
    whole = None
    try:
        published = patient_context_refresh_state._published_version(reader.db, pid)
        # One read of the patient's sources serves every snapshot of this candidate.
        read = patient_context_refresh_sources._read_sources(reader.db, pid, sel.cfg)
        whole = patient_context_refresh_sources._snapshot(reader.db, pid, sel.cfg, hydrate=False, read=read)
        keys = patient_context_refresh_readiness._eligible_source_keys(reader, pid, sel.cfg, whole,
                                                                       deadline=sel.deadline)
        if not keys and whole['sources']:
            sel.count('wait_no_eligible_sources')
            sel.waiting += 1
            return 'skipped'
        source_keys = list(keys) if keys else None
        observed = {}
        sel.scan_reads += 1
        snapshot, progress, pending = patient_context_refresh_readiness._pending(
            reader.db, pid, sel.cfg, now=sel.now, cloud_scan=sel.cloud_scan(pid),
            source_keys=source_keys, observed_out=observed, read=read)
        if patient_context_refresh_state._out_of_scope(snapshot):
            return 'skipped'
        for scope in _lane_scopes(sel, reader, pid, snapshot, progress, pending, source_keys, observed, read):
            _judge_scope(sel, reader, pid, published, scope)
    except (ValueError, TypeError, KeyError) as exc:
        # One patient's unreadable stored state skips only that patient;
        # SQLite, I/O and scan interruptions still abort the whole pass.
        sel.unreadable.append(exc)
        sel.best.clear()
        sel.waiting = waiting_before
        if observed_out is not None:
            observed_out.update(counters_before)
            for key, value in denial_before.items():
                if value is None:
                    observed_out.pop(key, None)
                else:
                    observed_out[key] = value
        if patient_context_refresh_readiness._unreadable_in_scope(reader.db, pid, sel.cfg, whole):
            sel.waiting += 1
            sel.count('skip_patient_invalid')
            if observed_out is not None:
                observed_out.setdefault('skip_patient_code', safe_error_code(exc))
    return None


def _lane_scopes(sel, reader, pid, snapshot, progress, pending, source_keys, observed, read):
    """The patient's lane scopes: B/C over its eligible sources, and A over the sources a summary may use.

    Each is ``(snapshot, progress, pending, source_keys, lanes)``; one scope serves all three
    lanes when both cover the same sources."""
    scopes = [(snapshot, progress, pending, source_keys, ('B', 'C'))]
    # Same candidate, connection, read transaction, scope,
    # contract, cfg and estimate: reuse the stored read
    # _pending just made instead of reading it again.
    scans = observed["scans"]
    summary_keys = [context_plan.source_key(source) for source in snapshot['sources']
        if not context_plan.source_usable(source)
        or patient_context_refresh_sources._scan_usable(scans.get(context_plan.source_key(source), {}))]
    if summary_keys or not snapshot['sources']:
        summary_keys = summary_keys or None
        if summary_keys == source_keys:
            scopes[0] = (snapshot, progress, pending, source_keys, ('A', 'B', 'C'))
        else:
            sel.scan_reads += 1
            summary_snapshot, summary_progress, summary_pending = patient_context_refresh_readiness._pending(
                reader.db, pid, sel.cfg, now=sel.now, cloud_scan=sel.cloud_scan(pid), source_keys=summary_keys,
                read=read)
            scopes.append((summary_snapshot, summary_progress, summary_pending, summary_keys, ('A',)))
    return scopes


def _judge_scope(sel, reader, pid, published, scope):
    """Judge one lane scope: its due lanes, lane A's generation quota, then its readiness.

    A ready scope offers its lanes that are still due in ``sel.best``."""
    candidate, state, due, scope_keys, lanes = scope
    if ('A' in lanes and due['A']
            and (candidate.get('source_coverage', {}).get('unreflected')
                 or not candidate['acquisition']['complete'])
            and not any(context_plan.source_usable(source) for source in candidate['sources'])):
        due['A'] = False
    if not any(due[lane] for lane in lanes):
        sel.count('wait_no_due_lane')
        sel.waiting += int(candidate['unfinished'])
        return
    if 'A' in lanes and due['A']:
        quota = _generation_quota(sel, reader, pid, candidate, lanes)
        if not quota['allowed']:
            if sel.observed_out is not None:
                sel.observed_out['wait_generation_quota'] += 1
                _note_generation_denial(sel.observed_out, quota)
            due['A'] = False
            sel.waiting += 1
            if not any(due[lane] for lane in lanes):
                return
    ready = _scope_readiness(sel, reader, pid, candidate, scope_keys, lanes)
    patient_context_refresh_sources._scan_check(reader.db)
    if not candidate['dependencies']['complete']:
        sel.count('wait_dependency_incomplete')
        due['A'] = False
    if not ready:
        sel.count('wait_readiness_unverified')
    sel.waiting += int(candidate['unfinished'] or not ready)
    if ready:
        sel.best.update({lane: (candidate, state, published) for lane in lanes if due[lane]})


def _generation_quota(sel, reader, pid, candidate, lanes):
    """Plan lane A's generation for the scope and inspect its quota; an unverifiable plan is not allowed.

    The plan (None when it could not be made) is kept on the candidate for the claim."""
    try:
        generation = _generation_plan(reader.db, pid, sel.cfg, candidate, sel.now,
                                      cohort=lanes != ('A',))
        quota = (context_quota.inspect(reader.db, pid, generation['input_key'],
            now=sel.now, catchup=generation['catchup']) if generation['needed'] else {'allowed': True})
    except ValueError as exc:
        generation, quota = None, {'allowed': False}
        if exc.args == (_GENERATION_UNVERIFIED,):
            quota['reason'] = _GENERATION_UNVERIFIED
    candidate['_generation_plan'] = generation
    return quota


def _scope_readiness(sel, reader, pid, candidate, scope_keys, lanes):
    """Observe the scope's readiness and keep its proof on the candidate for the claim.

    The proof is bound to the writer connection's change count, and dropped when the
    observation itself wrote through that connection."""
    changes = sel.ledger.db.total_changes
    ready, proof, _ = patient_context_refresh_readiness._observe_readiness(reader, pid, sel.cfg,
        deadline=sel.deadline, complete=sel.complete, allow_dependency_repair=lanes != ('A',),
        source_keys=scope_keys)
    if sel.ledger.db.total_changes != changes:
        proof = None
    if proof is not None:
        proof['writer'] = sel.ledger.db
        proof['writer_changes'] = sel.ledger.db.total_changes
    candidate['_readiness_proof'] = proof
    return ready


def _run_due(ledger, cfg, *, deadline, admit, complete=None, local_admit=None, role="any"):
    """Run one unit; under a takeover, after a unit that waits for a context child, select again
    past its patient.

    A takeover pass that found nothing else to serve (no patient selected, and only waiting or
    nothing due) reports the child wait, so that the lane paces it; one that used up its units
    reports an incomplete scan. Any other result, such as another worker in the selection or a
    closed window, is reported as it is."""
    waited = None
    for _ in range(CHILD_WAIT_UNITS if role == "local_takeover" else 1):
        selected, result = yield from _run_one_unit(ledger, cfg, deadline=deadline, admit=admit,
                                                    complete=complete, local_admit=local_admit, role=role)
        if isinstance(result, dict) and result.get("reason") == CHILD_WAIT_REASON:
            waited = result
            continue
        if (role == "local_takeover" and selected is None and isinstance(result, dict)
                and result.get("status") in ("deferred", "complete")
                and result.get("reason") in (None, "patient_context_waiting")):
            if waited is not None:
                return waited
            if result.get("wait_cloud_worker"):
                # Every patient it could serve waits for a child: the patients it passed over.
                return {**result, "status": "deferred", "reason": CHILD_WAIT_REASON}
        return result
    # The pass ended on its unit budget, not on patients it could not serve: like a pass that
    # ended on its candidate budget, it continues from its bookmark without waiting.
    return {**waited, "reason": "patient_context_scan_incomplete"}


def _run_one_unit(ledger, cfg, *, deadline, admit, complete, local_admit, role):
    """Keep one completed unit's existing save path resumable within its deadline; returns the
    selected patient (None when no patient was selected) and the unit's result.

    The selected patient's lock is held while the unit runs, so that two workers never work on
    one patient. It is released while the completed unit waits suspended (the resident may
    extract for many minutes before it resumes) and taken again, without waiting, on resume:
    the publisher fence, not this lock, decides whether the save is still current."""
    returned = []
    patient_lock = []
    prefer = _preferred_patient(ledger, cfg)
    history_waits = _history_waits(ledger)
    if prefer in history_waits:
        prefer = None
    unit = _run_due_unit(ledger, cfg, deadline=deadline, admit=admit, complete=complete,
                         local_admit=local_admit, returned=returned, role=role,
                         patient_lock=patient_lock, prefer=prefer,
                         passed_over=_child_waits(ledger, role), history_waits=history_waits)
    try:
        try:
            outcome = next(unit)
            while True:
                for index, entry in enumerate(patient_lock):
                    patient_lock[index] = _release_patient_lock(entry)
                sent = yield outcome
                for index, (pid, _) in enumerate(patient_lock):
                    patient_lock[index] = (pid, _patient_lock(ledger.db, pid))
                outcome = unit.send(sent)
        except StopIteration as finished:
            result = finished.value
    finally:
        unit.close()
        selected = patient_lock[0][0] if patient_lock else None
        while patient_lock:
            _release_patient_lock(patient_lock.pop())
    _remember_patient(ledger, selected, result)
    # A normal return relinquishes only the usable quota lease. Suspended paid
    # work, exceptions and generator close retain their existing ownership.
    if returned:
        try:
            returned[0]('unknown')
        except Exception:
            # Unknown ownership remains reserved when its best-effort CAS
            # cannot be proved. Preserve the unit's existing return value.
            pass
    return selected, result


def _preferred_patient(ledger, cfg):
    """The patient this worker continues with before the fair turn, else None.

    A worker stays with the patient it last progressed for a bounded run of units
    (``CONTINUE_UNITS``, ``CONTINUE_S``), so that the patient's remaining chunks and pages do not
    each wait for a full rotation. Past that bound it stays only with a patient whose rebuild
    hides its context: local work that replaces paid cloud scans marks the patient's rebuild
    (progress ``rebuild_summary``) until its overview publishes, and the context is hidden from
    the first local commit until then. Every other patient returns to the fair turn."""
    remembered = ledger.__dict__.get(_PREFER)
    if remembered is None:
        return None
    pid, units, since = remembered
    if units < CONTINUE_UNITS and patient_context_refresh_state.time.monotonic() - since < CONTINUE_S:
        return pid
    try:
        rebuilding = (units < PREFER_LIMIT and patient_context_refresh_state._latest(
            ledger.db, patient_context_refresh_state.PROGRESS, pid)[0].get("rebuild_summary") is True
            and patient_context_refresh_readiness.context_view_input(ledger.db, pid, cfg=cfg) is None)
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError):
        rebuilding = False   # an unreadable state proves nothing: the fair turn decides
    if not rebuilding:
        ledger.__dict__.pop(_PREFER, None)
        return None
    return pid


def _child_waits(ledger, role):
    """The patients this worker passes over while their unit waits for a context child.

    Only a takeover waits for a child; any other role forgets the waits."""
    waits = ledger.__dict__.get(_CHILD_WAIT)
    if role != "local_takeover":
        ledger.__dict__.pop(_CHILD_WAIT, None)
        return frozenset()
    if not waits:
        return frozenset()
    now = patient_context_refresh_state.time.monotonic()
    for pid in [pid for pid, until in waits.items() if until <= now]:
        del waits[pid]
    return frozenset(waits)


def _history_waits(ledger):
    """Patients this worker paces individually after a proven paid-history conflict."""
    waits = ledger.__dict__.get(_HISTORY_WAIT)
    if not waits:
        return frozenset()
    now = patient_context_refresh_state.time.monotonic()
    for pid in [pid for pid, until in waits.items() if until <= now]:
        del waits[pid]
    return frozenset(waits)


def _next_unit_ready(result):
    """Whether the unit left its patient's next unit ready now: a completed scan or audit unit, or
    a quality check that saved one step (a page's answers, a repair unit) and has more to do."""
    if result.get("done"):
        return result.get("lane") in ("B", "C")
    reason = result.get("reason")
    return "pending" in (
        patient_context_refresh_state.quality_state(reason, patient_context_refresh_state.SOURCE_QUALITY),
        patient_context_refresh_state.quality_state(reason, patient_context_refresh_state.SUMMARY_QUALITY))


def _remember_patient(ledger, pid, result):
    """Count the consecutive units of one patient that left its next unit ready, and remember a
    patient whose unit waits for a context child.

    Its overview, another patient's unit, or a selected unit of it that neither completed nor
    left a quality check's next page ends the count: such a wait (a cloud cap until the next
    day, an absent child) must not hold other patients' ready work."""
    if pid is None or not isinstance(result, dict):
        return
    if result.get("reason") == CHILD_WAIT_REASON:
        ledger.__dict__.setdefault(_CHILD_WAIT, {})[pid] = (
            patient_context_refresh_state.time.monotonic() + CHILD_WAIT_S)
    history = ledger.__dict__.setdefault(_HISTORY_WAIT, {})
    if (result.get("reason") == "patient_context_cloud_not_sent"
            and result.get("cloud_refusal") in cloud_send_admission.HISTORY_CODES):
        history[pid] = patient_context_refresh_state.time.monotonic() + HISTORY_WAIT_S
    else:
        history.pop(pid, None)
    previous = ledger.__dict__.get(_PREFER)
    if _next_unit_ready(result):
        units, since = ((previous[1] + 1, previous[2]) if previous is not None and previous[0] == pid
                        else (1, patient_context_refresh_state.time.monotonic()))
        ledger.__dict__[_PREFER] = (pid, units, since)
    elif result.get("done") and result.get("lane") == "A" or previous is not None and previous[0] == pid:
        ledger.__dict__.pop(_PREFER, None)


def _lock_beside_db(db, name):
    """Path of a lock file beside the canonical database path, or None when it is unknown."""
    try:
        row = next((item for item in db.execute("PRAGMA database_list") if item[1] == "main"), None)
        path = row[2] if row is not None else ""
        return os.path.join(os.path.dirname(os.path.realpath(path)), name) if path else None
    except (sqlite3.Error, OSError, ValueError):
        return None


def _patient_lock(db, pid):
    """Non-blocking per-patient mutex beside the database; None when busy or unavailable.

    Patients share 64 lock files, so a busy lock may belong to another patient: a skip, never
    a wrong grant."""
    lock_path = _lock_beside_db(db, f".patient_context_patient_{pid % 64:02d}.lock")
    if lock_path is None:
        return None
    try:
        return acquire_run_lock(lock_path)
    except (OSError, sqlite3.Error):
        return None


def _release_patient_lock(entry):
    pid, fd = entry
    if fd is not None:
        os.close(fd)
    return pid, None


def _guard_refusal_code(error):
    """A cloud error's fixed kind, else the exception type name — never its text."""
    import cloud_client
    kind = getattr(error, "kind", None)
    return kind if isinstance(error, cloud_client.CloudError) and isinstance(kind, str) \
        else type(error).__name__


def _elapsed_ms(since):
    """Whole milliseconds on this module's clock since ``since`` (pass timing, observation only)."""
    return int((patient_context_refresh_state.time.monotonic() - since) * 1000)


class _SelectionUnavailable(Exception):
    """The next bookmark could not be reserved by this pass."""


def _selection_lock(db):
    """Non-blocking per-database mutex for reserving the next patient scan turn.

    Returns ``(fd, None)`` while held or ``(None, reason)`` carrying a fixed
    code: ``patient_context_selection_busy`` when another worker holds the
    lock, ``patient_context_selection_unavailable`` when the database path
    or the lock file cannot be established. The lock file lives beside the
    canonical database path, is never unlinked and survives database swaps.
    """
    lock_path = _lock_beside_db(db, ".patient_context_selection.lock")
    if lock_path is None:
        return None, "patient_context_selection_unavailable"
    try:
        fd = acquire_run_lock(lock_path)
    except (OSError, sqlite3.Error):
        return None, "patient_context_selection_unavailable"
    return (fd, None) if fd is not None else (None, "patient_context_selection_busy")


# A peer holds the selection lock only while it reserves its next patient (a read, one ordering
# query of at most a second and one bookmark write), so a busy lock is usually free again within
# this wait. A pass that still finds it busy reports it and is paced by its caller.
SELECTION_WAIT_S = 2.0


def _wait_selection_lock(db, deadline):
    """``_selection_lock``, waited for up to ``SELECTION_WAIT_S`` while another worker holds it.

    A lock that cannot be established is not waited for; the wait stops ``COMMIT_MARGIN``
    before the unit deadline."""
    reason = [None]

    def acquire():
        fd, reason[0] = _selection_lock(db)
        return fd

    fd, _ = writer_lock.poll_run_lock(
        SELECTION_WAIT_S, acquire=acquire, clock=patient_context_refresh_state.time,
        deadline=deadline - patient_context_refresh_state.COMMIT_MARGIN,
        fence=lambda: reason[0] == "patient_context_selection_busy", fence_every_s=0)
    return fd, None if fd is not None else reason[0]


class _Claim(NamedTuple):
    """A unit the pass selected and claimed with its scheduling write."""
    pid: int
    lane: str
    snapshot: dict
    progress: dict
    frozen_ver: object
    source_keys: object
    generation_plan: object
    selected_proof: object
    rotation: dict
    stats: dict
    selected_at: float


def _claim_unit(ledger, cfg, *, now, workday_id, deadline, admit, complete, role, patient_lock, prefer,
                passed_over, history_waits):
    """Select the pass's unit and claim it: the lane's turn and the attempt are written under the
    writer fence, after the selection is checked again.

    Returns the claim and None, or None and the pass's result when no unit was claimed."""
    import extract_llm
    scan_key = _scan_key(role)
    try:
        started = patient_context_refresh_state.time.monotonic()
        scan_observed = {}
        best, pid, scan_rotation, scanned, waiting, covered, scan_reads, scan_interrupts = _select_patient(
            ledger, cfg, now, deadline, admit, complete, observed_out=scan_observed, role=role,
            patient_lock_out=patient_lock, prefer=prefer, passed_over=passed_over,
            history_waits=history_waits)
        stats = {"scanned": scanned, "waiting": waiting, "covered": covered,
                 "scan_reads": scan_reads, "scan_interrupts": scan_interrupts,
                 "scan_ms": _elapsed_ms(started)}
        stats.update({key: scan_observed[key] for key in _SCAN_COUNTER_KEYS if key in scan_observed})
        if pid is not None and pid == prefer:
            stats["continued"] = 1   # the patient this worker stayed with, not the fair turn's
        selected_at = patient_context_refresh_state.time.monotonic()
        for key in ('scan_refusal', 'scan_sqlite_error', 'skip_patient_code', 'generation_reason',
                    'unverified_records'):
            if scan_observed.get(key) is not None:
                stats[key] = scan_observed[key]
        if 'selection_refusal' in scan_observed:
            return None, {"status": "deferred", "done": 0, "reason": scan_observed['selection_refusal'], **stats}
        if scan_rotation is None:
            return None, {"status": "deferred", "done": 0, "reason": "patient_context_scan_incomplete", **stats}
        rotation = scan_rotation[0]
        lane, index, next_cursor = context_schedule.lane_rotation(best, rotation)
        if lane is None:
            # A skipped patient keeps waiting >= 1, so a pass that skipped is never
            # complete; an interrupted pass reports the interruption, not the skip.
            skipped = scan_observed.get('skip_patient_invalid')
            if covered and not scanned and not scan_interrupts and scan_observed.get('wait_other_role'):
                # Every patient belongs to the other worker role. A pass that ended on its
                # budget first reports an incomplete scan, which keeps the caller's pacing.
                return None, {"status": "deferred", "done": 0, "reason": "patient_context_other_role", **stats}
            # A pass that covered every patient with nothing due or waiting and no interruption is a
            # full rotation with nothing to do, so callers back off. A partial slice never does: the
            # patients it did not reach may be due.
            idle = scanned and covered and not scan_interrupts and not waiting
            reason = ("patient_context_scan_incomplete" if skipped and scan_interrupts
                      else "patient_context_patient_invalid" if skipped
                      else "patient_context_waiting" if waiting
                      else NOTHING_DUE_REASON if idle else "patient_context_scan_incomplete")
            return None, {"status": "deferred" if waiting or not covered else "complete", "done": 0,
                          **({"reason": reason} if waiting or not covered or idle else {}), **stats}
        snapshot, progress, frozen_ver = best[lane]
        source_keys = snapshot.get('source_scope')
        generation_plan = snapshot.pop('_generation_plan', None) if lane == 'A' else None
        selected_proof = snapshot.pop("_readiness_proof", None)
        # Like extraction claims, scheduling is fenced by SQLite, not the tick's run lock.
        try:
            with patient_context_refresh_sources._scan_writer_wait(ledger.db, deadline):
                ledger.db.execute("BEGIN IMMEDIATE")
                ready, actual, _ = patient_context_refresh_readiness._readiness_for_write(ledger, pid, cfg, selected_proof,
                    deadline=deadline, complete=complete, allow_dependency_repair=lane != "A", source_keys=source_keys)
                latest_rotation = patient_context_refresh_state._latest(ledger.db, patient_context_refresh_state.PROGRESS, 0)
                try:
                    context_schedule._bookmark(latest_rotation[0].get(scan_key))
                except ValueError:
                    ledger.db.rollback()
                    return None, {"status": "deferred", "done": 0, "reason": "patient_context_scan_incomplete", **stats}
                # Another patient's scan, of either role, may advance without consuming this lane's turn.
                same_rotation = (latest_rotation[1] == scan_rotation[1]
                    and {k: v for k, v in latest_rotation[0].items() if k not in _SCAN_KEYS}
                        == {k: v for k, v in scan_rotation[0].items() if k not in _SCAN_KEYS})
                current = (patient_context_refresh_state.time.monotonic() + patient_context_refresh_state.COMMIT_MARGIN < deadline and admit()
                    and extract_llm._writer_current(full=True)
                    and patient_context_refresh_state._published_version(ledger.db, pid) == frozen_ver
                    and same_rotation
                    and ready == "verified" and actual is not None and actual['source_sig'] == snapshot['source_sig'])
                if not current:
                    ledger.db.rollback()
                    changed = actual is not None and actual['source_sig'] != snapshot['source_sig']
                    return None, {"status": "source_changed" if changed else "deferred", "done": 0,
                                  **({"reason": "patient_context_readiness_unverified"} if not changed else {}), **stats}
                rotation = latest_rotation[0]
                if lane != "A":
                    # B/C may use a wider cohort than the last overview attempt.
                    # Keep that attempt's retry state bound to its original input.
                    progress, _ = patient_context_refresh_state._latest(
                        ledger.db, patient_context_refresh_state.PROGRESS, pid)
                progress = {**progress, "last_attempt": now,
                            "last_attempt_unit": rotation.get("units", 0) + 1,
                            "workday_id": workday_id,
                            **({"source_sig": snapshot["source_sig"], "source_scope": source_keys} if lane == "A" else {})}
                patient_context_refresh_state._replace(ledger, patient_context_refresh_state.PROGRESS, pid, progress, {})
                patient_context_refresh_state._replace(ledger, patient_context_refresh_state.PROGRESS, 0, {**rotation, "cursor": next_cursor, "units": rotation.get("units", 0) + 1}, scan_rotation[1])
                if not extract_llm._writer_current(full=True):
                    ledger.db.rollback()
                    return None, {"status": "source_changed", "done": 0, **stats}
                ledger.db.commit()
            # Our scheduling write participates in the same publisher fence as later work.
            frozen_ver = patient_context_refresh_state._published_version(ledger.db, pid)
        except patient_context_refresh_sources._ScanInterrupted:
            ledger.db.rollback()
            stats['scan_refusal'] = 'scan_interrupted'
            return None, {"status": "deferred", "done": 0, "reason": "patient_context_scan_incomplete", **stats}
        except sqlite3.Error as exc:
            ledger.db.rollback()
            # Lock waits and deadline aborts are interrupted scans, not read faults.
            stats['scan_refusal'] = ('read_sqlite'
                                     if not _locked_sqlite(exc)
                                     and getattr(exc, 'sqlite_errorcode', 0) & 0xFF != sqlite3.SQLITE_INTERRUPT
                                     else 'scan_interrupted')
            return None, {"status": "deferred", "done": 0, "reason": "patient_context_scan_incomplete", **stats}
        except OSError:
            ledger.db.rollback()
            stats['scan_refusal'] = 'read_io'
            return None, {"status": "deferred", "done": 0, "reason": "patient_context_scan_incomplete", **stats}
        except BaseException:
            ledger.db.rollback()
            raise
        return _Claim(pid, lane, snapshot, progress, frozen_ver, source_keys, generation_plan,
                      selected_proof, rotation, stats, selected_at), None
    except _SelectionUnavailable as conflict:
        return None, {"status": "deferred", "done": 0, "reason": conflict.args[0]}


class _Unit:
    """One claimed unit: its frozen inputs, the cloud mode it runs under and the state its stages share."""

    def __init__(self, ledger, cfg, claim, *, now, workday_id, deadline, admit, complete, local_admit,
                 snapshot, frozen_scan_sig, meta, mode, off_reason, takeover, cloud_requested, quality_required,
                 cloud_settings, cloud_selection, cloud_input):
        self.ledger = ledger
        self.cfg = cfg
        self.now = now
        self.workday_id = workday_id
        # A completed unit that resumes after its run-lock wait rebinds these three.
        self.deadline = deadline
        self.admit = admit
        self.complete = complete
        self.local_admit = local_admit
        self.pid = claim.pid
        self.lane = claim.lane
        self.snapshot = snapshot
        self.source_keys = claim.source_keys
        self.progress = claim.progress
        self.frozen_ver = claim.frozen_ver
        self.frozen_scan_sig = frozen_scan_sig
        self.generation_plan = claim.generation_plan
        self.rotation = claim.rotation
        self.stats = claim.stats
        self.selected_at = claim.selected_at
        self.meta = meta
        self.mode = mode
        self.off_reason = off_reason
        self.takeover = takeover
        self.cloud_requested = cloud_requested
        self.quality_required = quality_required
        self.cloud_settings = cloud_settings
        self.cloud_selection = cloud_selection
        self.result = None
        self.failure = None
        self.deferred_reason = None
        self.provider = None
        self.generation_claim = None
        self.generation_decision = None
        self.generation_wait = None
        self.generation_uncertain = False
        self.generation_contacted = False
        self.generation_quality = False
        self.estimated_unit = False
        self.shadow_call = None
        self.shadow_unit = None
        self.local_checks = []
        self.quality_identity = None
        self.quality_keys = None
        self.source_quality_identity = None
        self.source_quality_keys = None
        self.quality_skipped = False
        self.source_quality_skipped = False
        self.source_quality_unknown_held = False
        # When a held unknown's unanswered request may be asked once more, if it may.
        self.source_quality_reask_at = None
        self.write_proof = claim.selected_proof
        self.readiness_state = "verified"
        # Fixed code of the last guard refusal that became patient_context_cloud_not_sent.
        self.guard_error = None
        # The classified reason the cloud did not serve this unit (cloud_send_admission.REFUSAL_CODES).
        self.cloud_refusal = "cloud_worker_unavailable" if takeover else None
        # When the paid-history check refused: the stop before it, and its comparison (observation only).
        self.history_stop = None
        self.history_compared = {}
        # Paid requests this commit recorded as replaced by local work.
        self.replaced = []
        # The latest paid answer of each validation-failed cloud generation step.
        self.validation_failures = []
        self.selected_source = None
        self.selected_occurrence = None
        # What a paid answer may be taken up for. The overview and the audit read every source of
        # the patient. A scan reads one source and binds to it once it is chosen (scan_input), so
        # that another message of the patient leaves its paid answer usable.
        self.cloud_input = cloud_input
        self.scan_input = None

        # Set when a quality repair, which only the cloud makes, waits for a context child.
        self.repair_waits = False
        # The gate at which the last quality step stopped (observation only; never persisted).
        self.quality_detail = None
        # Lanes B/C bind both together only once a source is chosen; a failure
        # before that writes no source record (and never another source's).
        self.saved = self.source = None
        self.facts = None
        # What the save checks again under the run lock, read before it (and again on resume).
        self.quality_current = None
        self.source_pass_content = None
        self.refreshed_quality = None
        self.live_cfg = None
        self.data_version = None
        self.fresh = None
        self.scans_now = None
        self.completed_receipts = None
        self.waited = 0

    def quality_step(self, *args, **kwargs):
        """Audit under this unit's cloud mode: a local lane, the takeover included, never sends a
        repair, which is deferred as with the cloud off. Only where the takeover turned the cloud
        off (a child would make the repair) does the pass report a wait for a child."""
        with patient_context_refresh_state.capture_quality_detail() as detail:
            try:
                status, value = patient_context_quality_controller._quality_step(*args, cloud_mode=self.mode, **kwargs)
            except Exception as exc:
                patient_context_refresh_state.record_quality_detail(
                    "deadline" if patient_context_refresh_state.time.monotonic()
                    + patient_context_refresh_state.COMMIT_MARGIN >= self.deadline else _quality_unavailable_detail(exc))
                self.quality_detail = detail["code"]
                raise
        self.quality_detail = None if status in ("passed", "skipped") else detail["code"]
        if status == "cloud_off":
            self.repair_waits = self.takeover
            status = "deferred"
        return status, value

    def answer_stale(self, latest):
        """Whether a change of the patient's inputs reached the input this unit asked about.

        The overview and the audit read every source, so any change does. A scan asked about
        one source: while that source, its occurrence, the scan contract and the provider are as
        they were, its paid answer still answers the same input. The pass ends without saving
        and without ending that answer, and a later pass takes it up without sending again."""
        if self.lane != "B" or self.scan_input is None:
            return True
        actual = next((row for row in latest["sources"]
                       if context_plan.source_key(row) == context_plan.source_key(self.selected_source)), None)
        if actual is None:
            return True
        try:
            occurrence = patient_context_refresh_sources._source_occurrence(self.ledger.db, self.pid, actual)
        except ValueError:
            return True   # the source's occurrence is gone
        except sqlite3.Error:
            return False   # a failed read proves nothing about the answer
        source_sig = context_plan.source_signature(actual)
        return self.scan_input not in {
            patient_context_refresh_state._cloud_scan_binding(
                source_sig, latest["contract"], None, occurrence),
            # Bindings written before provider identity left the scan signature.
            patient_context_refresh_state._cloud_scan_binding(
                source_sig, latest["contract"], latest["route"]["provider"], occurrence)}

    def current(self, *, after_commit=False):
        """Whether this pass may still send and save. ``readiness_state`` names a refusal:
        ``changed`` when the unit's own input changed (its paid answers are stale), ``moved``
        when only something else of the patient did, ``unknown`` when neither is proven."""
        import cloud_inference
        ledger, pid, cfg, lane, snapshot, source_keys = (
            self.ledger, self.pid, self.cfg, self.lane, self.snapshot, self.source_keys)
        self.readiness_state = 'unknown'
        try:
            if ledger.db.in_transaction:
                ready, latest, write_state = patient_context_refresh_readiness._readiness_for_write(
                    ledger, pid, cfg, self.write_proof, deadline=self.deadline,
                    complete=self.complete, allow_dependency_repair=lane != "A", source_keys=source_keys)
                self.readiness_state = ready
                if ready != 'verified' or latest is None:
                    if latest is not None and latest['source_sig'] != snapshot['source_sig']:
                        self.readiness_state = 'changed' if self.answer_stale(latest) else 'moved'
                    return False
            else:
                write_state = None
                latest = patient_context_refresh_sources._snapshot(ledger.db, pid, cfg, hydrate=False, source_keys=source_keys)
                ready = patient_context_refresh_readiness._inference_ready(ledger, pid, cfg, deadline=self.deadline, complete=self.complete,
                                         allow_dependency_repair=lane != "A", source_keys=source_keys)
                self.readiness_state = 'verified' if ready else 'unknown'
                if latest['source_sig'] != snapshot['source_sig']:
                    self.readiness_state = 'changed' if self.answer_stale(latest) else 'moved'
                ready = 'verified' if ready else 'unknown'
            actual = next((row for row in latest["sources"] if self.selected_source is not None
                           and context_plan.source_key(row) == context_plan.source_key(self.selected_source)), None)
            cached = (write_state is not None and write_state['cloud'] == (self.cloud_input is not None)
                and write_state['source_key'] == (context_plan.source_key(self.selected_source)
                                                  if self.selected_source is not None else None))
            unchanged = (latest["source_sig"] == snapshot["source_sig"]
                    and (self.cloud_input is None or (write_state['cloud_input'] if cached
                         else patient_context_refresh_state._cloud_input_binding(ledger.db, pid, latest)) == self.cloud_input)
                    and ready == "verified"
                    and (after_commit or (write_state['scan_sig'] if cached
                                          else patient_context_refresh_state._scan_sig(ledger.db, pid, source_keys=source_keys))
                         == self.frozen_scan_sig
                         and patient_context_refresh_state._published_version(ledger.db, pid) == self.frozen_ver)
                    and (self.selected_source is None or actual is not None
                         and (write_state['occurrence'] if cached
                              else patient_context_refresh_state._digest(
                                  patient_context_refresh_sources._source_occurrence(ledger.db, pid, actual)))
                             == patient_context_refresh_state._digest(self.selected_occurrence)))
            if not unchanged:
                if ready == 'verified':
                    self.readiness_state = 'changed' if self.answer_stale(latest) else 'moved'
                return False
            if (not self.admit() or self.generation_claim is not None
                    and not context_quota.owns(ledger.db, pid, self.generation_claim,
                                               now=patient_context_refresh_state.time.time())):
                self.readiness_state = 'unknown'
                return False
            return True
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError,
                RuntimeError, OverflowError, TimeoutError, patient_context_refresh_sources._ScanInterrupted, cloud_inference.CloudFallback):
            self.readiness_state = 'unknown'
            return False

    def generation_admit(self):
        """Whether the pass is still admitted and still owns the generation slot it claimed, if any."""
        return self.admit() and (self.generation_claim is None or context_quota.owns(
            self.ledger.db, self.pid, self.generation_claim, now=patient_context_refresh_state.time.time()))

    def begin_generation(self, *, after_commit=False):
        """Claim the overview's generation slot under the writer fence when its plan needs one."""
        import extract_llm
        ledger, pid, cfg, generation_plan = self.ledger, self.pid, self.cfg, self.generation_plan
        if generation_plan is None or not generation_plan['needed'] or self.generation_claim is not None:
            return
        # Scheduling wrote progress after selection. Capture its clinical
        # observation outside the new quota writer fence, then replay the SQL.
        ready, self.write_proof, _ = patient_context_refresh_readiness._capture_readiness(ledger, pid, cfg,
            deadline=self.deadline, complete=self.complete, allow_dependency_repair=False, source_keys=self.source_keys,
            write_scope={'source_key': None, 'cloud': self.cloud_input is not None})
        if not ready or self.write_proof is None:
            raise patient_context_refresh_state.Deferred('patient_context_readiness_unverified')
        with patient_context_refresh_sources._scan_writer_wait(ledger.db, self.deadline):
            try:
                ledger.db.execute('BEGIN IMMEDIATE')
                if not extract_llm._writer_current(full=True) or not self.current(after_commit=after_commit):
                    raise patient_context_refresh_state.Deferred('patient_context_readiness_unverified')
                stamp = patient_context_refresh_state.time.time()
                remaining = self.deadline - patient_context_refresh_state.time.monotonic()
                if remaining <= patient_context_refresh_state.COMMIT_MARGIN:
                    raise patient_context_refresh_state.Deferred('patient_context_capacity_or_deadline')
                decision = context_quota.reserve_tx(ledger.db, pid, generation_plan['input_key'], now=stamp,
                    lease_until=stamp + remaining + patient_context_refresh_state.COMMIT_MARGIN,
                    catchup=generation_plan['catchup'])
                if not decision['allowed']:
                    self.generation_wait = decision
                    raise patient_context_refresh_state.Deferred(decision['reason'])
                if not context_quota.begin_tx(ledger.db, pid, decision['claim'], now=stamp):
                    raise patient_context_refresh_state.Deferred('patient_context_generation_changed')
                if generation_plan['catchup']:
                    self.progress = {**self.progress, 'catchup_generation': generation_plan['input_key']}
                    patient_context_refresh_state._replace(ledger, patient_context_refresh_state.PROGRESS, pid, self.progress, {})
                if not extract_llm._writer_current(full=True):
                    raise patient_context_refresh_state.Deferred('patient_context_generation_changed')
                ledger.db.commit()
            except BaseException:
                ledger.db.rollback()
                raise
        self.generation_claim, self.generation_decision = decision['claim'], decision
        self.frozen_ver = patient_context_refresh_state._published_version(ledger.db, pid)
        _, self.write_proof, _ = patient_context_refresh_readiness._capture_readiness(ledger, pid, cfg,
            deadline=self.deadline, complete=self.complete, allow_dependency_repair=False, source_keys=self.source_keys,
            write_scope={'source_key': None, 'cloud': self.cloud_input is not None})
        self.meta['generation_input_key'] = generation_plan['input_key']

    def return_generation(self, outcome, *, proven_unsent=False):
        """Finish the claimed generation slot with ``outcome``; returns whether the claim changed."""
        import extract_llm
        ledger = self.ledger
        if self.generation_claim is None or ledger.db.in_transaction:
            return False
        # A proved-unsent call may have exhausted its inference deadline. A
        # zero-wait writer CAS can return the unused slot without another send.
        with patient_context_refresh_sources._scan_writer_wait(ledger.db, self.deadline):
            try:
                ledger.db.execute('BEGIN IMMEDIATE')
                if not extract_llm._writer_current(full=True):
                    ledger.db.rollback()
                    return False
                changed = context_quota.finish_tx(ledger.db, self.pid, self.generation_claim,
                    now=patient_context_refresh_state.time.time(), outcome=outcome, proven_unsent=proven_unsent)
                ledger.db.commit()
                if changed:
                    self.generation_claim = None
                return changed
            except (sqlite3.Error, OSError, ValueError):
                ledger.db.rollback()
                return False
            except BaseException:
                ledger.db.rollback()
                raise

    def unit_sig(self):
        """The signature of the input this pass's unit asks about; its requests carry it as
        their owner's ``source_sig``. The overview asks about the patient's sources, a scan
        about its own source."""
        return self.scan_input if self.lane == "B" else self.snapshot["source_sig"]

    def cloud_for(self, unit_key, mid=None, *, after_commit=False):
        """A cloud inference unit for ``unit_key`` that sends only while this pass is current."""
        import cloud_inference

        def provider_current():
            try:
                allowed = self.current(after_commit=after_commit)
            except Exception:
                raise cloud_inference.CloudObservationIncomplete('patient_context_readiness_unverified') from None
            if allowed:
                return True
            if self.readiness_state != 'changed':
                # Not proven stale (a scan whose own source is as it was included): nothing is
                # sent or saved now, and an answer already paid for is not ended.
                raise cloud_inference.CloudObservationIncomplete('patient_context_readiness_unverified')
            return False

        return cloud_inference.CloudInferenceUnit(self.ledger, self.cfg, route="patient_context", project_id=self.pid,
            message_id=mid, unit_key=unit_key, deadline=self.deadline,
            current=provider_current,
            dispatch=lambda fn, **kw: fn(), owner={"workday_id": self.workday_id, "source_sig": self.unit_sig()},
            selection=self.cloud_selection, input_binding=self.scan_input if self.lane == "B" else self.cloud_input)

    def guard_provider(self, unit):
        """Run the cloud unit's commit guard; the readiness state is not checked by it."""
        self.readiness_state = 'not_checked'
        unit.commit_guard()

    def discard_if_changed(self):
        """Discard the pass's cloud answers when its input is proven changed or the cloud unit fell back."""
        import cloud_inference
        provider = self.provider
        if provider is not None:
            if not self.current():
                if self.readiness_state == 'changed':
                    provider.discard()
                return
            try:
                self.guard_provider(provider)
            except cloud_inference.CloudObservationIncomplete:
                return
            except cloud_inference.CloudFallback:
                provider.discard()

    def local_route(self):
        """Record the unit under the local backend."""
        # the unit's record is written under the local backend; a cloud route
        # provider is kept beside it so the selection still recognises the row
        self.meta.pop("cloud_receipts", None)
        patient_context_refresh_state._record_backend(self.meta, patient_context_refresh_state._local_provenance(self.cfg),
                                                      route_provider=self.snapshot["route"]["provider"])

    def cloud_route(self, unit):
        """Record the unit under the cloud backend that answered it."""
        patient_context_refresh_state._record_backend(self.meta, patient_context_refresh_state._cloud_provenance(
            unit.contract, unit.model, self.cloud_selection), provider=unit.contract)

    def saved_route(self, saved_meta):
        """Record the unit under the backend of the stored row it reuses."""
        # A reused row keeps the exact backend identity that produced it.
        for key in patient_context_refresh_state._BACKEND_KEYS:
            if key in saved_meta:
                self.meta[key] = saved_meta[key]
            else:
                self.meta.pop(key, None)

    def guard_summary_sources(self):
        """Check the paid history of the overview's sources; a refusal defers as not sent."""
        import cloud_client
        import cloud_policy
        ledger, snapshot = self.ledger, self.snapshot
        try:
            with cloud_policy._accounting_snapshot(ledger.db):
                patient_context_refresh_sources.guard_cloud_sources(ledger, self.pid, snapshot['sources'],
                    snapshot['route'], cfg=self.cfg, deadline=self.deadline)
        except (cloud_client.CloudError, ValueError, TypeError, KeyError, sqlite3.Error,
                OSError, RecursionError, OverflowError) as error:
            self.generation_uncertain = True
            self.guard_error = _guard_refusal_code(error)
            raise patient_context_refresh_state.Deferred("patient_context_cloud_not_sent") from None

    def guard_local_input(self, unit_key, mid, prompt, *, allow, supersede=False, recorded=False):
        """Check this prompt's paid history before local work answers it.

        ``allow`` (a definitive cloud stop) also passes the paid requests local work may
        replace; ``supersede`` records them as replaced, inside the commit transaction, and
        ``recorded`` then refuses while any of them is still without its record."""
        import cloud_inference
        import cloud_client
        import cloud_policy
        ledger, cfg = self.ledger, self.cfg
        request = {"project_id": self.pid, "message_id": mid, "unit_key": unit_key,
                   "owner": {"workday_id": self.workday_id, "source_sig": self.unit_sig()}}
        try:
            with cloud_policy._accounting_snapshot(ledger.db):
                if supersede:
                    self.replaced.extend(cloud_inference.supersede_context_local(ledger, cfg, prompt, **request))
                elif (cloud_inference.guard_context_local(ledger, cfg, prompt, allow_supersede=allow, **request)
                        and recorded):
                    raise cloud_client.CloudError("budget_exceeded", "cloud_unit_unresolved")
        except (cloud_client.CloudError, ValueError, TypeError, KeyError, sqlite3.Error,
                OSError, RecursionError, OverflowError) as error:
            self.generation_uncertain = True
            self.guard_error = _guard_refusal_code(error)
            refusal = getattr(error, "history_refusal", None)
            if type(refusal) is str:
                # Observation only: the stop that sent the unit to this check (or none) and how
                # the refused request differs from the paid one it matched.
                self.history_stop = self.cloud_refusal or "no_stop"
                compared = getattr(error, "history_observation", None)
                self.history_compared = dict(compared) if type(compared) is dict else {}
            if self.cloud_refusal is None or type(refusal) is str:
                self.cloud_refusal = refusal if type(refusal) is str else "unknown"
            if allow and refusal == "result_missing" and getattr(error, "history_stale", None) is False:
                # The request may still be answered: wait for its result before replacing it.
                raise patient_context_refresh_state.Deferred("patient_context_cloud_deferred:result_pending") from None
            raise patient_context_refresh_state.Deferred("patient_context_cloud_not_sent") from None
        if not supersede and (unit_key, mid, prompt, allow) not in self.local_checks:
            self.local_checks.append((unit_key, mid, prompt, allow))

    def cloud_history(self, unit_key, mid, saved):
        """Whether the cloud was ever asked for this unit key: a stored cloud cursor, or any
        reservation of the key. Its paid requests are what local work may have to replace; the
        local check itself matches them to the prompt."""
        import cloud_policy
        return bool(saved and saved.get("_provider_contract")) or cloud_policy.unit_reserved(
            self.ledger, route="patient_context", project_id=self.pid, message_id=mid, unit_key=unit_key)

    def cloud_progress(self, unit_key, mid, saved):
        """Whether the unit holds cloud work for the input it has now: a stored cloud cursor, or
        a reservation of its key made for this input that was sent or may have been.

        A unit key outlives its input (one per source, and one for every overview of the
        patient), and a request made for an earlier input can never be taken up again. A scan's
        input is its own source, whatever else the patient received since. The overview's input
        also changes while the sources stay the same, so its reservation counts only for the
        generation this pass resumes. A request refused between its reservation and its send
        (the tick withdrawn, the deadline, a circuit) left nothing with the provider: it is no
        work to wait for, although local work still checks it as part of the key's history."""
        import cloud_policy
        if saved and saved.get("_provider_contract"):
            return True
        if self.lane == "A" and not (self.generation_decision is not None and self.generation_decision["resume"]):
            return False
        return cloud_policy.unit_reserved(self.ledger, route="patient_context", project_id=self.pid,
            message_id=mid, unit_key=unit_key, source_sig=self.unit_sig(), sent_only=True)

    def cloud_stop(self, stop, progress, history):
        """Classify one ``(stage, code)`` stop: the verdict, its bounded code and whether local
        work may replace paid requests. An unnamed stop holds, which is the earlier path.

        ``progress`` (cloud work for the current input) decides between waiting and the other
        verdicts; ``history`` (any paid request of the unit key) is what there is to replace."""
        import cloud_send_admission
        stage, code = stop if stop is not None else ("pre_send", "unknown")
        code = code if code in cloud_send_admission.REFUSAL_CODES else "unknown"
        verdict = cloud_send_admission.classify_refusal(stage, code, progress=progress)
        # Before a send, only a unit key the cloud was asked for has anything to replace.
        return verdict, code, verdict == "local" and (history or stage != "pre_send")

    def cloud_off(self, progress, history, *, pinned=False):
        """Classify the stop of a unit the cloud is not attempted for: a source that already
        continues locally, or the reason the cloud is off.

        A wait is for the cloud to come back. Where the configuration does not ask the cloud
        for this patient, nothing would come back, whatever the cloud did for the patient
        before: such a unit keeps the earlier local path, and a local-only installation never
        waits."""
        verdict, code, replace = self.cloud_stop(("pre_send", "local_pinned" if pinned else self.off_reason),
                                                 progress, history)
        # ``progress`` does not enter this rule. The route's provider is part of every unit's
        # input, so without one no cloud cursor is loaded and no request the cloud route made
        # belongs to the current input. A shadow comparison is the exception: it also runs
        # without a route provider, and its request carries the same input a later pass has
        # with the cloud off. That answer was only ever compared, so nothing would come back
        # for such a unit either, and it holds like the rest.
        if verdict == "defer" and not self.cloud_requested:
            verdict = "hold"
        return verdict, code, replace

    def cloud_wait(self):
        """Defer a new overview before it claims a generation slot when the cloud stopped for
        a transient reason, so that a wait takes no slot.

        Reads the same checks the send path makes, without sending or reserving. An input whose
        generation already began is left to the send path: it claims no new slot, and an answer
        it already paid for is taken up there without a send."""
        import extract_llm
        import cloud_policy
        ledger, pid, mode = self.ledger, self.pid, self.mode
        cloud_settings, cloud_selection = self.cloud_settings, self.cloud_selection
        if mode not in ("on", "off"):
            return
        try:
            if context_quota.inspect(ledger.db, pid, self.generation_plan['input_key'],
                    now=patient_context_refresh_state.time.time(),
                    catchup=self.generation_plan['catchup'])['resume']:
                return
            # A generation that has not begun holds no cloud work for its input, and this
            # check replaces nothing.
            if mode == "off":
                verdict, code, _ = self.cloud_off(False, False)
            else:
                code = (cloud_policy.block_reason(ledger, cloud_settings, "patient_context", pid,
                                                  model=cloud_selection["model"])
                        or cloud_policy.setting_block_reason(cloud_settings)
                        or cloud_policy.budget_block_reason(ledger, cloud_settings,
                            max_tokens=cloud_policy.selection_max_tokens(cloud_selection), selection=cloud_selection))
                if code in cloud_policy.REFINED_CODES:
                    code = cloud_policy.refusal_code(self.cfg, code, model=cloud_selection["model"],
                                                     root=extract_llm.HOME, settings=cloud_settings,
                                                     route="patient_context", project_id=pid)
                verdict, code, _ = self.cloud_stop(("pre_send", code), False, False) if code else (None, None, False)
        except Exception:
            return   # the send path decides again, with the same table
        if verdict == "defer":
            self.cloud_refusal = code
            raise patient_context_refresh_state.Deferred("patient_context_cloud_deferred:" + code)

    def infer(self, fn, *, unit_key, mid=None, saved=None):
        """Run one inference step through the cloud when the mode sends, else locally after the
        paid-history check; a cloud stop is classified into a wait, a hold or local work."""
        import cloud_inference
        import cloud_client
        mode = self.mode
        # A checked local fallback keeps its own cursor; a cloud attempt starts from the original.
        pinned = bool(saved and saved.get("_source_meta", {}).get("local_fallback") is True)
        use_cloud = mode == "on" and not pinned
        local_saved = dict(saved) if saved and not saved.get("_provider_contract") else None
        # Cloud work the unit held before this attempt; its own new reservation must not count.
        progress = self.cloud_progress(unit_key, mid, saved)
        history = progress or self.cloud_history(unit_key, mid, saved)
        # Whether the local check may replace this unit's paid requests (a definitive stop).
        allow = False

        def stopped(unit):
            # A send made in this pass is cloud work for a stop before the next send; a
            # failed send is judged by what the unit held before it.
            stop = getattr(unit, 'refusal', None)
            sent = bool(unit.possibly_sent) and (stop is None or stop[0] != "after_send")
            verdict, code, replace = self.cloud_stop(stop, progress or sent, history or sent)
            if stop is not None:
                self.cloud_refusal = code
            return verdict, code, replace
        if use_cloud:
            self.provider = provider = self.cloud_for(unit_key, mid)
            try:
                reset = bool(saved and not saved.get("_provider_contract"))
                if reset:
                    saved.clear()
                value = fn(provider, reset)
                self.guard_provider(provider)
                self.cloud_route(provider)
                if getattr(provider, 'answered_reservations', None):
                    evidence = _completed_cloud_receipts(self.ledger, provider, answered_only=True)
                    self.meta['cloud_receipts'] = [{'artifact_id': aid, 'witness': proof['witness']}
                                                   for aid, proof in sorted(evidence.items())]
                return value
            except cloud_client.CloudNotSent:
                self.generation_contacted = self.generation_contacted or provider.possibly_sent
                if getattr(provider, 'unresolved', provider.possibly_sent):
                    self.generation_uncertain = True
                verdict, code, allow = stopped(provider)
                self.provider = None
                if verdict == "defer":
                    raise patient_context_refresh_state.Deferred("patient_context_cloud_deferred:" + code)
            except cloud_inference.CloudObservationIncomplete as error:
                raise patient_context_refresh_state.Deferred('patient_context_readiness_unverified') from error
            except (cloud_inference.CloudFallback, ValueError) as error:
                changed = isinstance(error, cloud_inference.CloudFallback) and str(error) == "cloud_unit_changed"
                paid = provider.possibly_sent
                self.generation_contacted = self.generation_contacted or paid
                unresolved = getattr(provider, 'unresolved', paid)
                self.generation_uncertain = self.generation_uncertain or bool(unresolved)
                validation_failure = (str(error) if isinstance(error, ValueError)
                                      and str(error) in _VALIDATION_FAILURES else None)
                if validation_failure and getattr(provider, 'answered_reservations', None):
                    item = (validation_failure, copy.deepcopy(provider.answered_reservations[-1]))
                    if item not in self.validation_failures:
                        self.validation_failures.append(item)
                if changed:
                    provider.discard()
                    if paid:
                        self.cloud_route(provider)
                    self.provider = None
                    if paid:
                        raise ValueError('patient_context_cloud_failed') from error
                    raise patient_context_refresh_state.Deferred("patient_context_cloud_source_changed") from error
                verdict, code, allow = stopped(provider)
                if (str(error) == "cloud_send_blocked" and saved and saved.get("_provider_contract")
                        and verdict != "local"):
                    # A fresh unsent remainder does not release a persisted cloud cursor.
                    raise patient_context_refresh_state.Deferred("patient_context_cloud_budget") from error
                if verdict == "defer":
                    # Nothing is discarded: answers this unit already received stay recoverable.
                    self.provider = None
                    raise patient_context_refresh_state.Deferred("patient_context_cloud_deferred:" + code) from error
                if paid:
                    self.cloud_route(provider)
                self.provider = None
                if paid and (not self.local_admit() or unresolved and verdict != "local"):
                    # a paid attempt failed and local cannot take over now: record
                    # the retry instead of re-sending the same unit every tick.
                    # Partial cloud progress keeps its cloud pin (a local record
                    # would resume the cloud cursor locally); a fresh unit is
                    # recorded under the local route, where selection finds it.
                    if saved and saved.get("_provider_contract"):
                        self.saved_route(saved["_source_meta"])
                    elif not self.cloud_requested:
                        self.local_route()
                    if isinstance(error, ValueError):
                        raise
                    raise ValueError("patient_context_cloud_failed") from error
        elif pinned or mode == "off":
            # A source already continuing locally keeps replacing its cloud units; with the
            # cloud off, the reason decides between waiting, replacing and the strict check.
            verdict, code, allow = self.cloud_off(progress, history, pinned=pinned)
            if history or self.cloud_requested and verdict != "local":
                self.cloud_refusal = code   # a unit the cloud was never asked for has no stop to report
            if verdict == "defer":
                raise patient_context_refresh_state.Deferred("patient_context_cloud_deferred:" + code)
        if local_saved:
            saved.update(local_saved)
            if saved.get("complete"):
                raise patient_context_refresh_state.Deferred("patient_context_cloud_pending")
        if not self.local_admit():
            raise patient_context_refresh_state.Deferred("patient_context_local_capacity")
        def guard_local(prompt):
            self.guard_local_input(unit_key, mid, prompt, allow=allow)
            self.local_route()
        reset = bool(saved and saved.get("_provider_contract"))
        value = fn(None, reset, local_guard=guard_local)
        self.local_route()
        self.estimated_unit = mode == "dry_run"
        if mode == "shadow":
            self.shadow_call = (fn, unit_key, mid, value, set())
        return value


def _open_unit(ledger, cfg, claim, *, now, workday_id, deadline, admit, complete, local_admit, role):
    """Read what a claimed unit runs under: its hydrated input, its cloud mode and its cloud profile.

    Returns the unit and None, or None and the pass's result when the unit does not run."""
    import extract_llm
    import cloud_inference
    import cloud_policy
    pid, lane, snapshot, source_keys, stats = claim.pid, claim.lane, claim.snapshot, claim.source_keys, claim.stats
    if lane == "A":
        # Facts need hydrated items; the hydrated read must still match the
        # selection-time signature the reused progress reset came from.
        hydrated = patient_context_refresh_sources._snapshot(ledger.db, pid, cfg, source_keys=source_keys)
        if hydrated["source_sig"] != snapshot["source_sig"]:
            return None, {"status": "source_changed", "done": 0, **stats}
        snapshot = hydrated
    frozen_scan_sig = patient_context_refresh_state._scan_sig(ledger.db, pid, source_keys=source_keys)
    meta = {"source_sig": snapshot["source_sig"], "workday_id": workday_id}
    patient_context_refresh_state._record_backend(meta, patient_context_refresh_state._local_provenance(cfg))
    meta["contract"] = snapshot["contract"]
    if lane == 'A' and source_keys is not None:
        meta.update(source_scope=source_keys, source_coverage=snapshot['source_coverage'])
    # One reading gives the mode and, when it is off, why: the unit's decisions and its quality
    # step all use this reading.
    mode, off_reason = extract_llm.cloud_route_mode(ledger, cfg, "patient_context", pid)
    if role == "local" and mode == "on":
        # The cloud took this patient between its selection and now: a local lane never sends.
        return None, {"status": "deferred", "done": 0, "reason": "patient_context_role_changed", **stats}
    takeover = role == "local_takeover" and mode == "on"
    if takeover:
        # No context child has served the cloud lane for the grace period. The unit runs with the
        # cloud off; the snapshot keeps its cloud route, so the unit's cloud work still counts.
        mode, off_reason = "off", "cloud_worker_unavailable"
    cloud_requested = bool(snapshot["route"]["provider"])
    quality_required = patient_context_quality_receipts._summary_quality_required(ledger.db, pid, snapshot)
    cloud_settings = cloud_inference.resolve_cloud_settings(cfg) if mode in ("on", "shadow", "dry_run") else None
    cloud_selection = None
    if cloud_settings is not None:
        cloud_selection, errors = cloud_policy.resolve_profile(
            cfg, route="patient_context", purpose="patient_context",
            root=extract_llm.HOME, ledger=ledger, ordered=True)
        if cloud_selection is None:
            cloud_selection, errors = cloud_policy.resolve_profile(
                cfg, route="patient_context", purpose="patient_context",
                root=extract_llm.HOME)
            if errors or cloud_selection is None:
                return None, {"status": "source_changed", "done": 0, **stats}
    cloud_input = (patient_context_refresh_state._cloud_input_binding(ledger.db, pid, snapshot)
                   if cloud_settings is not None and lane != "B" else None)
    return _Unit(ledger, cfg, claim, now=now, workday_id=workday_id, deadline=deadline, admit=admit,
                 complete=complete, local_admit=local_admit, snapshot=snapshot,
                 frozen_scan_sig=frozen_scan_sig, meta=meta, mode=mode, off_reason=off_reason, takeover=takeover,
                 cloud_requested=cloud_requested, quality_required=quality_required,
                 cloud_settings=cloud_settings, cloud_selection=cloud_selection, cloud_input=cloud_input), None


def _work_unit(u):
    """Run the unit's work for its lane; a deferral or a failure of that work is kept on the unit.

    Returns the pass's result when the pass ends without a save, else None."""
    try:
        if u.lane == "A":
            _work_overview(u)
        else:
            stopped = _work_sources(u)
            if stopped is not None:
                return stopped
    except patient_context_refresh_state.Deferred as exc:
        u.deferred_reason = str(exc) or "patient_context_waiting"
        if (u.generation_claim is not None and not u.generation_decision['resume'] and not u.generation_quality
                and not u.generation_uncertain and not u.generation_contacted and (u.deferred_reason in (
                    'patient_context_capacity_or_deadline', 'patient_context_admission_deferred', 'patient_context_turn_busy',
                    'patient_context_endpoint_unsent', 'patient_context_local_capacity')
                    or u.deferred_reason.startswith('patient_context_cloud_deferred:'))
                and (u.provider is None or not u.provider.possibly_sent)):
            u.return_generation('unsent', proven_unsent=True)
        u.discard_if_changed()
    except (ValueError, TypeError, KeyError, TimeoutError) as exc:
        u.failure = safe_error_code(exc)
    if u.result is None and u.failure is None and u.deferred_reason is None:
        return {"status": "deferred", "done": 0}
    if patient_context_refresh_state.time.monotonic() >= u.deadline or not u.admit():
        u.discard_if_changed()
        # the gate of a quality deferral this pass ran into still reports (observation only)
        return {"status": "deferred", "done": 0, **_quality_detail_field(
            u.quality_detail, u.deferred_reason, failure=u.failure, child_wait=u.repair_waits)}
    return None


def _work_overview(u):
    """Lane A: build the patient's overview from the scanned facts, reusing a current one and auditing it when required."""
    ledger, cfg, pid, snapshot, meta, workday_id, now = u.ledger, u.cfg, u.pid, u.snapshot, u.meta, u.workday_id, u.now
    generation_plan, quality_required = u.generation_plan, u.quality_required
    u.guard_summary_sources()
    facts, total, projected = patient_context_refresh_sources._all_facts(
        ledger.db, pid, snapshot, workday_id, projected=True, cfg=cfg)
    u.facts = facts
    old, old_meta = patient_context_refresh_state._latest(ledger.db, patient_context_refresh_state.KIND, pid)
    changed = patient_context_refresh_state._facts_sig(facts)
    if generation_plan is None or generation_plan['input_key'] != _generation_input(snapshot, facts):
        raise patient_context_refresh_state.Deferred('patient_context_source_changed')
    summary_scans = patient_context_refresh_sources._current_scans(
        ledger.db, pid, snapshot["sources"], snapshot["route"], cfg=cfg)
    cloud_sources_ready = all(scan.get("_provider_contract") for scan in summary_scans.values())
    same_backend = (not facts or u.mode != "on" or old_meta.get("local_fallback") is True
                    or old_meta.get("provider") == snapshot["route"]["provider"]
                    or not cloud_sources_ready and not old_meta.get("provider"))
    same = (old.get("facts_sig") == changed and old_meta.get("source_sig") == snapshot["source_sig"]
            and patient_context_refresh_state.route_accepts(snapshot["route"], old_meta)
            and same_backend)
    if (same_backend and old_meta.get("quality_audit_key") and old_meta.get("source_sig") == snapshot["source_sig"]
            and old_meta.get("scan_sig") == u.frozen_scan_sig
            and patient_context_refresh_state.route_accepts(snapshot["route"], old_meta)
            and patient_context_refresh_sources._summary_valid(
                ledger.db, pid, old, {context_plan.source_key(s): s for s in snapshot["sources"]}, allow_historical=True)):
        same = True
    if same:
        if old_meta.get('local_fallback') is True:
            payload, _, _, _ = context_selection.summary_input(facts, snapshot['source_sig'])
            # The kept overview is itself the local replacement of its cloud unit.
            kept = u.cloud_stop(("pre_send", "local_pinned"), False, u.cloud_history('summary', None, None))
            u.guard_local_input('summary', None, json.dumps(payload, ensure_ascii=False), allow=kept[2])
        u.saved_route(old_meta)
        for key in ("quality_repair_ref", "cloud_receipts"):
            if key in old_meta:
                meta[key] = old_meta[key]
    if facts and not same or quality_required:
        generation_plan['needed'] = True
        if facts and not same:
            u.cloud_wait()
        u.begin_generation()
    if same and quality_required:
        u.generation_quality = True
        try:
            quality_status, quality_result = u.quality_step(
                ledger, pid, cfg, workday_id, old, u.deadline, u.generation_admit, base_meta=old_meta)
            repaired = None
            if quality_status == "candidate":
                if quality_result.get("repair_ref") is not None:
                    meta["quality_repair_ref"] = quality_result["repair_ref"]
                by_id = {fact["id"]: fact for fact in quality_result["facts"]}
                chosen = [by_id[fid] for fid in quality_result["fact_ids"]]
                chosen_ids = {fact["id"] for fact in chosen}
                selected_facts = (chosen + [fact for fact in facts if fact["id"] not in chosen_ids])[:context_selection.MAX_FACTS]
                repaired = {**old, "facts": selected_facts, "facts_sig": patient_context_refresh_state._facts_sig(selected_facts),
                    "summary": [{"text": context_selection.summary_text(fact), "fact_ids": [fact["id"]]}
                                for fact in chosen],
                    "temporal_view": {key: quality_result["state"][key] for key in ("groups", "relations")},
                    "facts_total": len(quality_result["facts"]),
                    "truncated": len(quality_result["facts"]) > len(selected_facts)}
                quality_status, quality_result = u.quality_step(
                    ledger, pid, cfg, workday_id, repaired, u.deadline, u.generation_admit, base_doc=old, base_meta=old_meta)
        except (patient_context_refresh_state.Deferred, ValueError, RuntimeError) as exc:
            raise patient_context_refresh_state.Deferred(
                "summary_quality_unavailable:" + (_quality_unavailable_detail(exc) or type(exc).__name__)) from None
        if quality_status not in ("passed", "skipped"):
            raise patient_context_refresh_state.Deferred("summary_quality_" + quality_status)
        u.quality_keys = quality_result.pop("_keys")
        u.quality_skipped = quality_status == "skipped"
        quality_result.pop("_skip_reason", None)
        u.quality_identity = quality_result
        if repaired is not None:
            facts, total = repaired["facts"], repaired["facts_total"]
            u.facts = facts
            changed = repaired["facts_sig"]
            projected = repaired["temporal_view"]
        quality_policy, problems = semantic_policy.runtime_config(cfg)
        if problems or not patient_context_quality_receipts._quality_scope_allowed(ledger.db, pid, cfg, snapshot["sources"]):
            raise patient_context_refresh_state.Deferred("summary_quality_promotion")
        meta["quality_audit_key"] = u.quality_identity["audit_key"]
        if u.quality_skipped:
            meta["quality_audit_status"] = "SKIPPED"
        else:
            meta.pop("quality_audit_status", None)
        meta["quality_schedule_key"] = patient_context_refresh_state._digest([cfg, u.quality_identity["assessment"]["code"]])
    if not facts:
        u.local_route()
    summary = (repaired["summary"] if same and quality_required and repaired is not None
               else old["summary"] if same else [] if not facts else u.infer(
        lambda backend, reset, metrics=None, comparison=False, local_guard=None: patient_context_quality_controller._summary(
            cfg, facts, u.deadline,
            u.generation_admit if backend else lambda: u.local_admit() and u.generation_admit(),
            source_sig=snapshot["source_sig"], local_guard=local_guard, **({"provider": backend} if backend else {}),
            **({"metrics": metrics} if metrics is not None else {})),
        unit_key="summary"))
    meta["scan_backends"] = sorted({
        (scan.get("_provider_contract") or {}).get("backend", "local")
        for scan in summary_scans.values()})
    u.result = {"version": 1, "facts": facts, "facts_sig": changed, "summary": summary,
                "temporal_view": {key: projected[key] for key in ("groups", "relations")},
                "facts_total": total, "truncated": total > len(facts),
                "as_of": now, "generated_at": old.get("generated_at", now) if same else now,
                "source_sig": snapshot["source_sig"],
                "coverage": patient_context_refresh_sources._coverage(
                    ledger.db, pid, snapshot["sources"], snapshot["route"], facts, cfg=cfg)}


def _work_sources(u):
    """Lanes B/C: choose the first source due for the lane and bind the unit to it, then scan or audit it.

    Returns the pass's result when the chosen source is gone, else None."""
    ledger, cfg, pid, lane, snapshot, meta = u.ledger, u.cfg, u.pid, u.lane, u.snapshot, u.meta
    scans = patient_context_refresh_sources._current_scans(ledger.db, pid, snapshot["sources"], snapshot["route"], cfg=cfg)
    for candidate in snapshot["sources"]:
        if not context_plan.source_usable(candidate):
            continue
        stored = scans.get(context_plan.source_key(candidate), {})
        cloud_pending = (lane == "B" and patient_context_refresh_readiness._needs_cloud_scan(
            stored, u.mode == "on"))
        if not patient_context_refresh_readiness._ready({} if cloud_pending else stored, u.now):
            continue
        if (lane == "B" and (not stored.get("complete") or cloud_pending)) or (
                lane == "C" and stored.get("complete") and not stored.get("audited")):
            meta["source_sig"] = context_plan.source_signature(candidate)
            meta["original_source_sig"] = context_plan.original_source_signature(candidate)
            meta["source_key"] = context_plan.source_key(candidate)
            u.saved, u.source = stored, candidate
            u.source = next(context_queries.patient_context_sources(
                ledger.db, pid, mid=context_plan.source_key(candidate), cfg=cfg), None)
            if u.source is None:
                return {"status": "source_changed", "done": 0}
            u.selected_source = u.source
            u.selected_occurrence = patient_context_refresh_sources._source_occurrence(ledger.db, pid, u.source)
            if lane == "B":
                _work_scan(u)
            else:
                _work_audit(u)
            break
    return None


def _work_scan(u):
    """Lane B: scan the chosen source's next chunk, through the cloud or locally."""
    ledger, cfg, pid, snapshot, meta, workday_id = u.ledger, u.cfg, u.pid, u.snapshot, u.meta, u.workday_id
    source, saved = u.source, u.saved
    # A legacy partial checkpoint starts the new storage
    # occurrence at zero; retained legacy chunks are not lost.
    if saved.get("source_occurrence_version") != 1:
        saved = u.saved = {key:value for key,value in saved.items() if key.startswith("_")}
    saved.update(source_occurrence_version=1, source_occurrence=u.selected_occurrence)
    meta.update(source_occurrence_version=1, source_occurrence=u.selected_occurrence,
                source_binding=u.selected_occurrence["source_binding"])
    u.scan_input = patient_context_refresh_state._cloud_scan_binding(
        meta["source_sig"], meta["contract"], None, u.selected_occurrence)
    planned, planned_cursor, _, _ = context_plan.scan_plan(source, saved)
    planned_span = [sum(map(len, planned[:planned_cursor])), sum(map(len, planned[:planned_cursor + 1]))]
    route = snapshot["route"]
    # The unit this pass would write: the route's fresh unit, or the local
    # unit of a source that already continues locally under a cloud route
    # (its replaced cloud units keep their own keys).
    local_unit = not route["provider"] or saved.get("_source_meta", {}).get("local_fallback") is True
    prior_unit = patient_context_refresh_state._unit_key(meta["source_sig"], planned_span, meta["contract"],
        route["provider"], route["local_model"] if local_unit else None, u.selected_occurrence)
    del planned
    if ledger.db.execute("SELECT 1 FROM artifacts WHERE kind=? AND project_id=? AND "
            + current_meta_pred("meta", target=patient_context_refresh_state.CURRENT_VERSION)
            + " AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.unit_key')=? "
            "AND COALESCE(json_extract(meta,'$.invalidated'),0)=0 END LIMIT 1",
            (patient_context_refresh_state.CHUNK, pid, prior_unit)).fetchone():
        # A past equal input is not a new dispatch right. A
        # lost checkpoint cannot infer a completed cursor.
        raise ValueError("patient_context_original_unit_unverified")
    u.result = u.infer(lambda backend, reset, metrics=None, comparison=False, local_guard=None: patient_context_quality_controller._scan(
        cfg, source, {} if reset else {**saved, "facts": []} if comparison else saved, workday_id, u.deadline,
        u.admit if backend else u.local_admit, local_guard=local_guard,
        **({"provider": backend} if backend else {}),
        **({"metrics": metrics} if metrics is not None else {})),
        unit_key="scan:" + str(context_plan.source_key(source)), mid=source["message_id"] or None, saved=saved)
    u.result.update(source_occurrence_version=1, source_occurrence=u.selected_occurrence)


def _work_audit(u):
    """Lane C: audit the chosen source's completed scan against its quotations, and its quality when required."""
    ledger, cfg, pid, snapshot, meta, workday_id = u.ledger, u.cfg, u.pid, u.snapshot, u.meta, u.workday_id
    source, saved = u.source, u.saved
    if isinstance(saved.get('_source_meta'), dict):
        prior_meta = saved['_source_meta']
        u.saved_route(prior_meta)
        for key in ('source_binding', 'source_occurrence', 'source_occurrence_version', 'cloud_receipts'):
            if key in prior_meta:
                meta[key] = prior_meta[key]
            else:
                meta.pop(key, None)
    # The audit keeps the scan's own backend identity (copied above).
    result = u.result = {**saved, "audited": True, "audited_chunks_sig": saved["_chunks_sig"]}
    # Reconstruct all quotations, refusing stored polarity or
    # subject rewrites; confidence scores are not evidence.
    audited_ids = []
    for part in patient_context_refresh_sources._source_chunks(ledger.db, pid, source, snapshot["route"], saved):
        if len(context_plan.validated_source_facts(source, part.get("facts"))) != len(part.get("facts", [])):
            raise ValueError("patient_context_audit_mismatch")
        audited_ids.append(part["_artifact_id"])
    result["_audited_chunk_ids"] = audited_ids
    if not (u.cloud_requested or patient_context_quality_receipts._has_prior_quality_failure(ledger.db, pid, purpose='source')):
        return
    try:
        quality_status, quality_result = u.quality_step(
            ledger, pid, cfg, workday_id, {}, u.deadline, u.admit, source=source)
    except (patient_context_refresh_state.Deferred, ValueError, RuntimeError) as exc:
        u.result = None
        raise patient_context_refresh_state.Deferred(
            "source_quality_unavailable:" + (_quality_unavailable_detail(exc) or type(exc).__name__)) from None
    if quality_status == "source_candidate":
        quality_status, quality_result = u.quality_step(
            ledger, pid, cfg, workday_id, {}, u.deadline, u.admit, source=source,
            source_candidate_ref=quality_result)
    if quality_status not in ("passed", "skipped"):
        u.result = None
        if quality_status == "unknown" and quality_result is not None:
            import semantic_runtime
            # Only a request outcome that stays unknown waits for a changed input, or until a
            # request of it left without an answer may be asked once more.
            try:
                u.source_quality_unknown_held = semantic_runtime.patient_summary_request_problem(
                    ledger.db, pid, quality_result, quality_result["fact_ids"],
                    purpose="source") is not None
                u.source_quality_reask_at = (semantic_runtime.patient_source_reask_at(
                    ledger.db, pid, quality_result, quality_result["fact_ids"])
                    if u.source_quality_unknown_held else None)
            except (ValueError, KeyError, TypeError):
                u.source_quality_unknown_held = False
        raise patient_context_refresh_state.Deferred("source_quality_" + quality_status)
    u.source_quality_keys = quality_result.pop("_keys")
    u.source_quality_skipped = quality_status == "skipped"
    quality_result.pop("_skip_reason", None)
    accepted = quality_result.pop("_candidate_ref", None)
    result["audited_chunks_sig"] = quality_result.pop("_source_chunks_sig")
    if accepted is not None:
        result["accepted_candidate_ref"] = accepted
        result["source_occurrence_version"] = 1
        result["source_occurrence"] = patient_context_refresh_sources._source_occurrence(ledger.db, pid, source)
        staged = patient_context_refresh_sources._source_repair_chunks(
            ledger.db, pid, source, context_artifacts.quality_binding(snapshot["route"]), accepted)
        result["_audited_chunk_ids"] = [part["_artifact_id"] for part in staged]
        result["facts"] = [fact for part in staged for fact in part["facts"]][:context_plan.MAX_SOURCE_FACTS]
        result["_chunks_sig"] = accepted["chunks_sig"]
    u.source_quality_identity = quality_result
    result["source_quality_audit_key"] = u.source_quality_identity["audit_key"]
    if u.source_quality_skipped:
        result["audited"] = False
        result["source_quality_state"] = "skipped"
    else:
        result.pop("source_quality_state", None)
    result.pop("quality_state", None)
    result.pop("quality_hold_key", None)
    result.pop("quality_reask_at", None)
    result.pop("quality_refused_sig", None)


def _quality_proofs(u, reader):
    """Read through ``reader`` the quality proofs the unit's result relies on; None when one of them changed."""
    pid, result = u.pid, u.result
    source_pass_content = refreshed_quality = None
    if u.source_quality_identity is not None:
        if not patient_context_refresh_sources._source_quality_verified(
                reader.db, pid, u.source, u.snapshot["route"], u.cfg, result):
            return None
        if not u.source_quality_skipped:
            source_pass_content = patient_context_quality_receipts._quality_pass_content(
                reader.db, pid, u.source_quality_identity)
            if source_pass_content is None:
                return None
    if u.quality_identity is not None:
        refreshed_quality = patient_context_refresh_sources._quality_capture(
            reader.db, pid, u.cfg, u.workday_id, result["summary"], u.quality_identity["assessment"],
            result["temporal_view"], source_keys=u.source_keys)
        if refreshed_quality["identity"] != u.quality_identity:
            return None
    return source_pass_content, refreshed_quality


def _read_save_proofs(u):
    """Before the run lock, read what the save checks again under it: the quality proofs and the write readiness.

    Returns the pass's result when a quality proof changed or could not be read, else None."""
    ledger, cfg, pid, source_keys = u.ledger, u.cfg, u.pid, u.source_keys
    if u.quality_identity is not None or u.source_quality_identity is not None:
        with patient_context_refresh_state.capture_quality_detail() as detail:
            try:
                proofs, u.quality_current = patient_context_quality_receipts._quality_read(
                    ledger, u.deadline, lambda reader: _quality_proofs(u, reader))
            except (ValueError, KeyError, TypeError, patient_context_refresh_state.Deferred):
                return _quality_source_changed(detail["code"] or "save_proof_unread")
        if proofs is None:
            return _quality_source_changed("save_proof_changed")
        u.source_pass_content, u.refreshed_quality = proofs
    u.data_version = ledger.db.execute("PRAGMA data_version").fetchone()[0]
    _, u.write_proof, ready_snapshot = patient_context_refresh_readiness._capture_readiness(ledger, pid, cfg, deadline=u.deadline,
        complete=u.complete, allow_dependency_repair=u.lane != "A", source_keys=source_keys,
        write_scope={'source_key': context_plan.source_key(u.selected_source) if u.selected_source is not None else None,
                     'cloud': u.cloud_input is not None})
    u.fresh = ready_snapshot or patient_context_refresh_sources._snapshot(ledger.db, pid, cfg, hydrate=False, source_keys=source_keys)
    u.scans_now = patient_context_refresh_state._scan_sig(ledger.db, pid, source_keys=source_keys)
    return None


def _wait_run_lock(u):
    """Take the run lock for the save. A completed paid unit that would wait longer is suspended instead, and
    checked again when its caller resumes it.

    A generator for ``yield from``: it yields the suspended pass's result and receives ``(cfg, deadline, admit,
    complete)`` on resume. Returns the lock's descriptor and None, or None and the pass's result."""
    import extract_llm
    import cloud_inference
    ledger, cfg, pid, source_keys, stats = u.ledger, u.cfg, u.pid, u.source_keys, u.stats
    # A finished inference is worth a short wait: the tick and lane 2 hold
    # the run lock for minutes, and dropping the result would send the
    # same prompt again on the next iteration.
    u.waited = 0
    completed_cfg = None
    # Selection to the save stage: preparation, inference, validation and the quality step.
    stats["work_ms"] = _elapsed_ms(u.selected_at)
    fd = patient_context_refresh_state.acquire_run_lock()
    while fd is None:
        retainable = (u.lane in ("A", "B") and u.failure is None and u.deferred_reason is None
                      and u.result is not None and u.provider is not None
                      and bool(getattr(u.provider, "completed_reservations", ())))
        if retainable and u.completed_receipts is None:
            try:
                u.completed_receipts = _completed_cloud_receipts(ledger, u.provider)
            except ValueError:
                return None, {"status": "source_changed", "done": 0}
            completed_cfg = copy.deepcopy(cfg)
        # The cap, the unit deadline, a withdrawn admission (updater, config, breaker, disk)
        # and a live gateway-restart intent all end the wait, so the cron frees the
        # session before the cap.
        fd, lock_wait = patient_context_refresh_state.wait_run_lock(
            deadline=u.deadline, fence=lambda: u.admit() and not writer_lock.restart_intent_active())
        u.waited = round(lock_wait)
        if fd is not None:
            break
        if (retainable and u.waited >= patient_context_refresh_state.RUN_LOCK_WAIT_S
                and patient_context_refresh_state.time.monotonic() + patient_context_refresh_state.COMMIT_MARGIN < u.deadline
                and u.admit()):
            resume_cfg, resume_deadline, u.admit, u.complete = yield {
                "status": "deferred", "done": 0, "reason": "run_lock", "lock_wait_s": u.waited,
                "work_ms": stats["work_ms"]}
            # A new tick grants time to save, never more time to keep this
            # old response. Expiry drops only the in-memory body; its paid
            # receipt remains and cannot authorize another POST.
            u.deadline = min(u.deadline, resume_deadline)
            if patient_context_refresh_state.time.monotonic() + patient_context_refresh_state.COMMIT_MARGIN >= u.deadline:
                return None, {"status": "deferred", "done": 0, "reason": "patient_context_completed_expired"}
            import notify_spool
            if (not u.admit() or not extract_llm._writer_current(full=True)
                    or not extract_llm._same_but_operating_limits(resume_cfg, completed_cfg)
                    or notify_spool.restore_writer_hold(notify_spool.data_root(ledger)) is not None):
                return None, {"status": "source_changed", "done": 0}
            try:
                u.guard_provider(u.provider)
                if _completed_cloud_receipts(ledger, u.provider) != u.completed_receipts:
                    raise ValueError("patient_context_cloud_receipt_changed")
            except cloud_inference.CloudObservationIncomplete:
                return None, {"status": "deferred", "done": 0, "reason": "patient_context_readiness_unverified"}
            except cloud_inference.CloudFallback:
                u.discard_if_changed()
                return None, {"status": "source_changed", "done": 0}
            except ValueError:
                return None, {"status": "source_changed", "done": 0}
            u.data_version = ledger.db.execute("PRAGMA data_version").fetchone()[0]
            u.fresh = patient_context_refresh_sources._snapshot(ledger.db, pid, cfg, hydrate=False, source_keys=source_keys)
            u.scans_now = patient_context_refresh_state._scan_sig(ledger.db, pid, source_keys=source_keys)
            u.waited = 0
            continue
        u.discard_if_changed()
        return None, {"status": "deferred", "done": 0, "reason": "run_lock", "lock_wait_s": u.waited,
                      "work_ms": stats["work_ms"]}
    return fd, None


def _save_unit(u, fd):
    """Save the unit under the run lock ``fd`` in one transaction, after checking again that what it relied on still
    holds, and release the lock.

    Returns the pass's result when nothing was saved, else None."""
    ledger = u.ledger
    u.shadow_unit = None
    saving_at = patient_context_refresh_state.time.monotonic()
    try:
        if not u.admit():
            u.discard_if_changed()
            return {"status": "deferred", "done": 0}
        # BEGIN IMMEDIATE seals the rechecks and the writes in one transaction. No inference
        # runs under the DB or run lock, but the rechecks read the patient's sources again.
        ledger.db.execute("BEGIN IMMEDIATE")
        try:
            for step in (_recheck_guards, _recheck_provider, _recheck_inputs, _record_replacements,
                         _save_records, _save_accounting):
                stopped = step(u)
                if stopped is not None:
                    return stopped
            ledger.db.commit()
            u.generation_claim = None
        except BaseException:
            ledger.db.rollback()
            raise
    finally:
        os.close(fd)
    # The save stage under the run lock, to its commit.
    u.stats["save_ms"] = _elapsed_ms(saving_at)
    return None


def _recheck_guards(u):
    """In the save transaction, check again the paid-history guards and the quality proofs the result relies on.

    Returns the pass's result after a rollback when one of them refuses, else None."""
    import extract_llm
    ledger, cfg, pid, snapshot, result = u.ledger, u.cfg, u.pid, u.snapshot, u.result
    if u.lane == 'A':
        try:
            u.guard_summary_sources()
        except patient_context_refresh_state.Deferred:
            ledger.db.rollback()
            return {"status": "deferred", "done": 0, "reason": "patient_context_cloud_not_sent",
                    "guard_error": u.guard_error}
    for check in u.local_checks:
        # Read-only here: nothing is recorded as replaced before every check below passed.
        try:
            u.guard_local_input(*check[:3], allow=check[3])
        except patient_context_refresh_state.Deferred as refused:
            ledger.db.rollback()
            return {"status": "deferred", "done": 0, "reason": str(refused),
                    "guard_error": u.guard_error, "cloud_refusal": u.cloud_refusal, **_history_fields(u)}
    if u.quality_current is not None:
        with patient_context_refresh_state.capture_quality_detail() as detail:
            fenced = u.quality_current()
        if not fenced:
            ledger.db.rollback()
            return _quality_source_changed(detail["code"])
    if u.quality_identity is not None:
        live_cfg = u.live_cfg = extract_llm.load_config()
        live_policy, problems = semantic_policy.runtime_config(live_cfg)
        try:
            repair_verified = patient_context_refresh_readiness._summary_repair_publication(
                ledger.db, pid, cfg, result, u.meta, u.refreshed_quality,
                u.quality_identity['assessment'], snapshot['route'])
        except (ValueError, TypeError, KeyError, UnicodeError, RecursionError, RuntimeError):
            repair_verified = False
        refusal = (_quality_save_refusal(ledger.db, pid, live_cfg, live_policy, problems, u.fresh["sources"],
                                         u.quality_identity, u.quality_keys, u.quality_skipped,
                                         {row["fact_ids"][0] for row in result["summary"]})
                   or (None if repair_verified else "save_repair_unverified"))
        if refusal is not None:
            ledger.db.rollback()
            return _quality_source_changed(refusal)
    if u.source_quality_identity is not None:
        live_cfg = u.live_cfg = extract_llm.load_config()
        live_policy, problems = semantic_policy.runtime_config(live_cfg)
        refusal = _quality_save_refusal(ledger.db, pid, live_cfg, live_policy, problems, u.fresh["sources"],
                                        u.source_quality_identity, u.source_quality_keys, u.source_quality_skipped,
                                        set(), expected=u.source_pass_content)
        if refusal is not None:
            ledger.db.rollback()
            return _quality_source_changed(refusal)
    return None


def _recheck_provider(u):
    """In the save transaction, check again the cloud unit that answered, and that a resumed unit's receipts are unchanged.

    Returns the pass's result after a rollback when the cloud unit no longer holds, else None."""
    import extract_llm
    import cloud_inference
    ledger, provider, completed_receipts = u.ledger, u.provider, u.completed_receipts
    if provider is None:
        return None
    if completed_receipts is not None:
        import notify_spool
        if (not extract_llm._writer_current(full=True)
                or notify_spool.restore_writer_hold(notify_spool.data_root(ledger)) is not None):
            ledger.db.rollback()
            return {"status": "source_changed", "done": 0}
    try:
        u.guard_provider(provider)
        if completed_receipts is not None:
            if _completed_cloud_receipts(ledger, provider) != completed_receipts:
                raise cloud_inference.CloudFallback("cloud_unit_changed")
    except cloud_inference.CloudObservationIncomplete:
        ledger.db.rollback()
        return {"status": "deferred", "done": 0, "reason": "patient_context_readiness_unverified"}
    except cloud_inference.CloudFallback:
        ledger.db.rollback()
        if (completed_receipts is None or extract_llm._writer_current(full=True)
                and notify_spool.restore_writer_hold(notify_spool.data_root(ledger)) is None):
            provider.discard()
        return {"status": "deferred", "done": 0}
    except ValueError:
        ledger.db.rollback()
        return {"status": "source_changed", "done": 0}
    return None


def _recheck_inputs(u):
    """In the save transaction, check that the unit's inputs are still those it was selected and worked on.

    Returns the pass's result after a rollback when they moved or the deadline passed, else None."""
    ledger, pid, snapshot, source_keys = u.ledger, u.pid, u.snapshot, u.source_keys
    ready, actual, write_state = patient_context_refresh_readiness._readiness_for_write(ledger, pid, u.cfg, u.write_proof, deadline=u.deadline,
        complete=u.complete, allow_dependency_repair=u.lane != "A", source_keys=source_keys)
    fresh, scans_now = u.fresh, u.scans_now
    if actual is not None:
        fresh = actual
    if write_state is not None:
        scans_now = write_state['scan_sig']
    elif ledger.db.execute("PRAGMA data_version").fetchone()[0] != u.data_version:
        scans_now = patient_context_refresh_state._scan_sig(ledger.db, pid, source_keys=source_keys)
    selected_now = next((row for row in fresh["sources"] if u.selected_source is not None
                         and context_plan.source_key(row) == context_plan.source_key(u.selected_source)), None)
    if ready != 'verified':
        ledger.db.rollback()
        changed = actual is not None and actual['source_sig'] != snapshot['source_sig']
        if changed and u.provider is not None and u.answer_stale(actual):
            u.provider.discard()
        return {"status": "source_changed" if changed else "deferred", "done": 0,
                **({"reason": "patient_context_readiness_unverified"} if not changed else {})}
    moved = (u.generation_claim is not None and not context_quota.owns(
                 ledger.db, pid, u.generation_claim, now=patient_context_refresh_state.time.time())
             or fresh["source_sig"] != snapshot["source_sig"] or scans_now != u.frozen_scan_sig
             or patient_context_refresh_state._published_version(ledger.db, pid) != u.frozen_ver
             or snapshot["contract"].get(VERSION_KEY) != patient_context_refresh_state.CURRENT_VERSION
             or u.selected_source is not None and (selected_now is None
                 or (write_state['occurrence'] if write_state is not None
                     and write_state['source_key'] == context_plan.source_key(u.selected_source)
                     else patient_context_refresh_state._digest(
                         patient_context_refresh_sources._source_occurrence(ledger.db, pid, selected_now)))
                 != patient_context_refresh_state._digest(u.selected_occurrence)))
    if moved or patient_context_refresh_state.time.monotonic() >= u.deadline:
        # another publisher (a second lane-3 process) wrote this
        # patient's context or progress since selection: our
        # inputs are stale, the next unit re-selects
        ledger.db.rollback()
        if u.provider is not None and moved and u.answer_stale(fresh):
            u.provider.discard()
        return {"status": "source_changed", "done": 0}
    return None


def _record_replacements(u):
    """In the save transaction, record the paid requests a local result replaces and prove that none is left unrecorded.

    Returns the pass's result after a rollback when a check refuses, else None."""
    ledger = u.ledger
    if not (u.failure is None and u.deferred_reason is None and u.result is not None and u.local_checks):
        return None
    # The local result is about to be saved: record the paid requests it replaces in
    # this same transaction, then prove once more, under the same unit keys, that
    # nothing else holds its prompts and none of those requests is left unrecorded.
    # Every return below this point rolls these rows back with the result.
    try:
        for check in u.local_checks:
            if check[3]:
                u.guard_local_input(*check[:3], allow=True, supersede=True)
        for check in u.local_checks:
            u.guard_local_input(*check[:3], allow=check[3], recorded=True)
    except patient_context_refresh_state.Deferred as refused:
        ledger.db.rollback()
        return {"status": "deferred", "done": 0, "reason": str(refused),
                "guard_error": u.guard_error, "cloud_refusal": u.cloud_refusal, **_history_fields(u)}
    if u.lane == "B" and u.replaced:
        # The source's cloud scan cites receipts that are now ended: it can never
        # verify again, and would shadow the local scan once the cloud route returns.
        patient_context_refresh_state._retire_cloud_scan_tx(
            ledger, u.pid, u.source["message_id"], u.meta["source_key"], u.meta["source_sig"])
    return None


def _save_records(u):
    """In the save transaction, write the unit's outcome, its retry state and the patient's progress; an audit that
    adopts a source (lane C) may make only its counted writes.

    Returns the pass's result after a rollback when the adoption is not proven, else None."""
    import extract_llm
    import cloud_policy
    ledger, cfg, pid, lane, snapshot, meta, now = u.ledger, u.cfg, u.pid, u.lane, u.snapshot, u.meta, u.now
    failure, deferred_reason, result, saved, source = u.failure, u.deferred_reason, u.result, u.saved, u.source
    adoption_writes = ([0] if lane == "C" and u.source_quality_identity is not None else None)
    adoption_before = ledger.db.total_changes
    adoption_epoch = None
    if adoption_writes is not None:
        try:
            adoption_epoch = patient_context_refresh_state._adoption_epoch_expected(ledger.db)
        except ValueError:
            ledger.db.rollback()
            return {"status": "source_changed", "done": 0}
        adoption_cfg = patient_context_refresh_state._digest(u.live_cfg)
    chosen = lane != "A" and source is not None
    prior = u.progress if lane == "A" else (saved or {})
    attempts = prior.get("attempts", 0) + 1 if failure else 0
    retry = {"failure": failure,
             "held": failure in ("patient_context_unsplittable_assertion", "patient_context_original_unit_unverified"),
             "attempts": attempts, "checks": patient_context_refresh_state._checks(),
             "failure_at": now if failure else None,
             "next_try": (now + (86400 if attempts >= 5 else 300 * 2 ** attempts)) if failure else 0}
    progress = u.progress = {**u.progress, "last_attempt": now, "last_attempt_unit": u.rotation.get("units", 0) + 1,
                             "workday_id": u.workday_id,
                             **({"source_sig": snapshot["source_sig"], "source_scope": u.source_keys} if lane == "A" else {}),
                             **(retry if lane == "A" and deferred_reason is None else {})}
    if lane == "A" and deferred_reason is not None:
        wait = cloud_backlog.deferral_delay(deferred_reason)
        quality = patient_context_refresh_state.quality_state(
            deferred_reason, patient_context_refresh_state.SUMMARY_QUALITY)
        progress["next_try"] = ((u.generation_wait.get('next_at') or now + wait) if u.generation_wait is not None
            else now if quality == "pending" else now + wait)
        progress["quality_state"] = quality
        if (patient_context_refresh_state.quality_refused(quality)
                and patient_context_refresh_state._drop_kept_tx(ledger.db, pid)):
            # The quality check refused the newer overview: the published one kept beside it is no
            # longer shown either, as when the newer one replaced it.
            ledger.bump_inference_analysis_epoch_tx()
    elif lane == "A":
        progress.pop("quality_state", None)
    if failure and chosen:
        # A scan's retry is bound to the occurrence it ran for, like its checkpoint: a cloud
        # attempt that started from the original keeps no cursor, and its attempts still count.
        occurrence = ({"source_occurrence_version": 1, "source_occurrence": u.selected_occurrence}
                      if lane == "B" else {})
        patient_context_refresh_state._replace(ledger, patient_context_refresh_state.SCAN, pid,
            {**{k: v for k, v in saved.items() if not k.startswith("_")}, **occurrence, **retry},
            meta, source["message_id"])
    if lane == "C" and chosen and patient_context_refresh_state.quality_state(
            deferred_reason, patient_context_refresh_state.SOURCE_QUALITY) is not None:
        _save_audit_hold(u)
    if not failure and result is not None:
        if lane == "A":
            proof_changed = _save_overview(u)
        else:
            proof_changed = True
            checkpoint, adopted_scan = _save_source(u, retry, adoption_writes)
        if proof_changed:
            ledger.bump_inference_analysis_epoch_tx()
            if adoption_writes is not None:
                adoption_writes[0] += int(adoption_epoch is not None)
    adopted_progress = patient_context_refresh_state._replace(ledger, patient_context_refresh_state.PROGRESS, pid, progress, {},
                                                              write_count=adoption_writes)
    if adoption_writes is not None:
        import semantic_jev   # the adoption check below reads the key again
        # Candidate QA was completed before the writer lock; allow
        # only the known adoption writes here.
        epoch_row = ledger.db.execute("SELECT job_id,payload FROM fetch_jobs WHERE kind='semantic_sched' "
            "AND project_id=0 AND message_id=0").fetchone()
        final_source = next(context_queries.patient_context_sources(
            ledger.db, pid, hydrate=False, mid=context_plan.source_key(source), cfg=cfg), None)
        valid_adoption = (
            (tuple(epoch_row) if epoch_row is not None else None) == adoption_epoch
            and patient_context_refresh_state._adoption_artifact_matches(
                ledger.db, adopted_scan, patient_context_refresh_state.SCAN, pid, source['message_id'], {**checkpoint, **retry}, meta)
            and patient_context_refresh_state._adoption_artifact_matches(
                ledger.db, adopted_progress, patient_context_refresh_state.PROGRESS, pid, None, progress, {})
            and patient_context_refresh_state._published_version(ledger.db, pid) == adopted_progress
            and final_source is not None and context_plan.source_signature(final_source) == context_plan.source_signature(source)
            and patient_context_refresh_state._digest(patient_context_refresh_sources._source_occurrence(ledger.db, pid, final_source))
                == patient_context_refresh_state._digest(u.selected_occurrence)
            and patient_context_refresh_state._digest(extract_llm.load_config()) == adoption_cfg
            and u.source_quality_keys == patient_context_refresh_state._credential_tag(
                semantic_jev.api_key(), cloud_policy.selected_key(extract_llm.HOME, extract_llm.load_config()))
            and patient_context_quality_receipts._quality_scope_allowed(ledger.db, pid, extract_llm.load_config(), [final_source])
            and context_queries.patient_context_scope(ledger.db, pid).get('fetch_reason') not in (
                'forbidden', 'permission_denied', 'access_revoked')
            and u.admit() and extract_llm._writer_current(full=True) and patient_context_refresh_state.time.monotonic() < u.deadline
            and ledger.db.total_changes == adoption_before + adoption_writes[0])
        if not valid_adoption:
            ledger.db.rollback()
            return {"status": "source_changed", "done": 0}
    return None


def _save_audit_hold(u):
    """Lane C: keep a held or refused audit with the source's row, with when it may run again."""
    ledger, cfg, pid, saved, source = u.ledger, u.cfg, u.pid, u.saved, u.source
    quality = patient_context_refresh_state.quality_state(
        u.deferred_reason, patient_context_refresh_state.SOURCE_QUALITY)
    # A hold, a failure and a negative receipt of this attempt stay with the row's chunks
    # until an audit of them passes; releasing the hold only lets that audit run.
    refused = patient_context_refresh_sources._current_scans(
        ledger.db, pid, [source], u.snapshot["route"], cfg=cfg).get(
            context_plan.source_key(source), {}).get("_quality_block") == "rejected"
    patient_context_refresh_state._replace(ledger, patient_context_refresh_state.SCAN, pid,
        {**{k: v for k, v in saved.items() if not k.startswith("_")},
         "audited": False, "quality_state": quality,
         "quality_refused_sig": (saved["_chunks_sig"] if refused
                                 or patient_context_refresh_state.quality_refused(quality) else None),
         "quality_hold_key": patient_context_refresh_sources._source_quality_state_key(
             ledger.db, pid, cfg, source, saved["_chunks_sig"],
             unknown=quality == "unknown" and u.source_quality_unknown_held),
         "quality_reask_at": (u.source_quality_reask_at
                              if quality == "unknown" and u.source_quality_unknown_held else None),
         "next_try": u.now + (0 if quality == "pending" else 60)},
        u.meta, source["message_id"])


def _save_overview(u):
    """Lane A: write the overview with its publication decision; returns whether its proof changed."""
    ledger, cfg, pid, snapshot, result, progress = u.ledger, u.cfg, u.pid, u.snapshot, u.result, u.progress
    prior_doc, prior_meta = patient_context_refresh_state._latest(ledger.db, patient_context_refresh_state.KIND, pid)
    proof_changed = (prior_meta.get("summary_checked") is not True
        or prior_meta.get("source_sig") != snapshot["source_sig"]
        or prior_meta.get("scan_sig") != u.frozen_scan_sig
        or not patient_context_refresh_state.route_accepts(snapshot["route"], prior_meta)
        or prior_doc.get("facts_sig") != result.get("facts_sig")
        or prior_doc.get("summary") != result.get("summary"))
    saved_scans = patient_context_refresh_sources._current_scans(ledger.db, pid, snapshot["sources"], snapshot["route"], cfg=cfg)
    usable = all(patient_context_refresh_sources._scan_usable(saved_scans.get(context_plan.source_key(s), {}))
                 for s in snapshot["sources"] if context_plan.source_usable(s))
    intact = patient_context_refresh_state._sources_intact(snapshot["sources"]) and snapshot["attachment_coverage"]["complete"]
    prior_failure = patient_context_quality_receipts._has_prior_quality_failure(ledger.db, pid)
    quality_ok = (not (u.quality_required or prior_failure) or u.quality_identity is not None
                  and (not u.quality_skipped or not prior_failure))
    ready = bool(patient_context_refresh_state.options(cfg)["publication"] and usable and intact
                 and snapshot["dependencies"]["complete"]
                 and (u.source_keys is not None or snapshot["acquisition"]["complete"]))
    published = ready and quality_ok
    # An overview that only waits for its quality check does not take the published one away: the
    # display keeps reading that row, under its own checks, until this one is published or refused
    # (``_save_records``). Any other reason it is not published replaces the published row as before.
    shown_id, _, shown_meta = patient_context_refresh_state._shown_row(ledger.db, pid)
    waits_for_quality = ready and u.quality_required and u.quality_identity is None
    patient_context_refresh_state._replace(ledger, patient_context_refresh_state.KIND, pid, result, {**u.meta, "summary_checked": True,
        "scan_sig": u.frozen_scan_sig,
        "scan_facts_sig": patient_context_refresh_sources._scan_facts_sig(snapshot["sources"], saved_scans),
        "publication_requested": patient_context_refresh_state.options(cfg)["publication"],
        "published": published},
        keep=shown_id if waits_for_quality and shown_meta.get("published") is True else None)
    progress["summary_pending"] = bool(u.quality_required and u.quality_identity is None)
    if u.generation_plan.get("rebuilt"):
        progress.pop("rebuild_summary", None)   # the rebuilt sources have their overview
    return proof_changed


def _save_source(u, retry, adoption_writes):
    """Lanes B/C: write the source's checkpoint (and a scanned chunk) and mark new material for the overview.

    Returns the checkpoint and the written scan row."""
    ledger, pid, lane, meta, result, saved, source, progress = (
        u.ledger, u.pid, u.lane, u.meta, u.result, u.saved, u.source, u.progress)
    if "source_occurrence" in result:
        meta.update(source_occurrence_version=1, source_occurrence=result["source_occurrence"],
                    source_binding=result["source_occurrence"]["source_binding"])
    if lane == "B" and result.get("chunk_span") is not None:
        patient_context_refresh_state._save_source_chunk_tx(ledger, pid, source["message_id"], context_plan.source_key(source),
                              result["chunk_span"], result["facts"], meta)
    checkpoint = {k: v for k, v in result.items() if not k.startswith("_")}
    checkpoint["facts"] = result.get("facts", [])[:context_plan.MAX_SOURCE_FACTS]
    adopted_scan = patient_context_refresh_state._replace(ledger, patient_context_refresh_state.SCAN, pid, {**checkpoint, **retry}, meta,
                                                          source["message_id"], write_count=adoption_writes)
    if lane == "C" and (source["source"] == "attachment_ocr"
            or source["source"] == "karte_summary" and source.get("historical")):
        prior_support = dependency_loss.capture_tx(ledger.db, pid, 0,
            source_key=context_plan.source_key(source), artifact_ids=result["_audited_chunk_ids"])
        written = dependency_loss.record_tx(ledger.db, prior_support, audited_source=True)
        if adoption_writes is not None:
            adoption_writes[0] += written
    if lane == "B" and u.replaced:
        # The overview of these rebuilt sources may skip the generation interval
        # once; an earlier one-time skip no longer binds it.
        progress["rebuild_summary"] = True
        progress.pop("catchup_generation", None)
    # A completed scan is new material for the overview. An audit is, only when it
    # adopted a repair: one that passes the stored facts leaves the overview current.
    if (lane == "B" and result["complete"] or lane == "C"
            and result.get("accepted_candidate_ref") != saved.get("accepted_candidate_ref")):
        progress["summary_pending"] = True
        if any(f.get("discovery") == "backfill_found" for f in result.get("facts", [])):
            progress.update(attempts=0, next_try=0, failure=None)
    return checkpoint, adopted_scan


def _save_accounting(u):
    """In the save transaction, record the unit's cloud accounting: a dry-run estimate, a pending shadow comparison,
    validation failures and the outcome of its generation slot.

    Returns the pass's result after a rollback when the generation slot is no longer the unit's, else None."""
    import extract_llm
    import cloud_policy
    ledger, pid, lane, snapshot, failure = u.ledger, u.pid, u.lane, u.snapshot, u.failure
    if not failure and u.estimated_unit:
        cloud_policy.dryrun_tx(ledger, route="patient_context", project_id=pid,
            unit_key=lane, input_chars=sum(source.get("body_length", 0) for source in snapshot["sources"]),
            max_tokens=cloud_policy.selection_max_tokens(u.cloud_selection), model=u.cloud_selection["model"])
    if not failure and u.shadow_call is not None:
        u.shadow_unit = os.urandom(16).hex()
        comparison_sources = [u.source] if lane != "A" else snapshot["sources"]
        try:
            left = patient_context_refresh_state._comparison_context(u.shadow_call[3], comparison_sources,
                facts=u.facts if lane == "A" else None, prefix_ids=u.shadow_call[4])
        except ValueError:
            left = None
        extract_llm._cloud_compare_tx(ledger, route="patient_context", project_id=pid,
            left=left, right=None, rejected=None, held=None, repairs=None, unit=u.shadow_unit, pending=True)
    for failure_reason, reservation in u.validation_failures:
        cloud_policy.record_validation_failure_tx(
            ledger, reservation, failure_reason=failure_reason)
    if u.generation_claim is not None:
        outcome = ('complete' if not failure and u.deferred_reason is None else
            'failed' if (failure in _VALIDATION_FAILURES
            or u.deferred_reason == 'summary_quality_failed') and not u.generation_uncertain else 'unknown')
        if not context_quota.finish_tx(ledger.db, pid, u.generation_claim,
                now=patient_context_refresh_state.time.time(), outcome=outcome):
            ledger.db.rollback()
            return {'status': 'source_changed', 'done': 0}
    return None


def _shadow_compare(u):
    """After a saved shadow-mode unit, ask the cloud the same question and record the comparison with the local answer."""
    import extract_llm
    import cloud_inference
    import cloud_client
    ledger, pid, lane, snapshot, facts = u.ledger, u.pid, u.lane, u.snapshot, u.facts
    if u.failure or u.shadow_call is None:
        return
    if not (patient_context_refresh_state.time.monotonic() + patient_context_refresh_state.CALL_SECONDS
            + patient_context_refresh_state.COMMIT_MARGIN < u.deadline):
        return
    fn, unit_key, mid, local_value, prefix_ids = u.shadow_call
    cloud_value = None
    measured = {}
    comparison = None
    try:
        if lane == 'A':
            u.begin_generation(after_commit=True)
        comparison = u.cloud_for(unit_key, mid, after_commit=True)
        cloud_value = fn(comparison, False, measured, True)
        u.guard_provider(comparison)
    except cloud_client.CloudNotSent:
        cloud_value = None
    except cloud_inference.CloudObservationIncomplete:
        cloud_value = None
    except cloud_inference.CloudFallback as error:
        if comparison is not None and str(error) == "cloud_unit_changed":
            comparison.discard()
        cloud_value = None
    except (ValueError, patient_context_refresh_state.Deferred):
        cloud_value = None
    sources = [u.source] if lane != "A" else snapshot["sources"]
    try:
        local_comparison = patient_context_refresh_state._comparison_context(local_value, sources, facts=facts if lane == "A" else None,
                                               prefix_ids=prefix_ids)
    except ValueError:
        local_comparison = None
    try:
        cloud_comparison = None if cloud_value is None else patient_context_refresh_state._comparison_context(
            cloud_value, sources, facts=facts if lane == "A" else None)
    except ValueError:
        cloud_comparison = None
    if patient_context_refresh_state.time.monotonic() < u.deadline:
        audit_fd = patient_context_refresh_state.acquire_run_lock()
        if audit_fd is not None:
            try:
                if patient_context_refresh_state.time.monotonic() < u.deadline:
                    extract_llm._cloud_compare(ledger, route="patient_context", project_id=pid,
                        local_facts=local_comparison, cloud_facts=cloud_comparison, unit=u.shadow_unit,
                        rejected=measured.get("rejected"), repairs=measured.get("repairs"))
            finally:
                os.close(audit_fd)
    if lane == 'A' and u.generation_claim is not None:
        u.return_generation('complete' if cloud_value is not None else 'unknown')


def _unit_result(u):
    """The result of a pass whose unit reached its save: progressed, deferred or failed, with what stopped it."""
    failure, deferred_reason = u.failure, u.deferred_reason
    return {"status": "failed" if failure else "deferred" if deferred_reason else "progressed",
            "done": int(not failure and deferred_reason is None), "lane": u.lane,
            # A repair waiting for a child keeps its quality state above; the pass reports the wait.
            **({"reason": failure or (CHILD_WAIT_REASON if u.repair_waits else deferred_reason)}
               if failure or deferred_reason else {}),
            # The gate that stopped a quality deferral this pass reports (observation only).
            **_quality_detail_field(u.quality_detail, deferred_reason, failure=failure,
                                    child_wait=u.repair_waits),
            **({"guard_error": u.guard_error} if u.guard_error is not None else {}),
            **({"cloud_refusal": u.cloud_refusal} if u.cloud_refusal is not None else {}),
            **_history_fields(u), "lock_wait_s": u.waited, **u.stats}


def _history_fields(u):
    """The paid-history refusal's observation fields of a pass result (none when it did not refuse)."""
    if u.history_stop is None:
        return {}
    return {"history_stop": u.history_stop,
            **{"history_" + key: value for key, value in u.history_compared.items()}}


def _run_due_unit(ledger, cfg, *, deadline, admit, complete, local_admit, returned, role="any",
                  patient_lock=None, prefer=None, passed_over=(), history_waits=()):
    if ledger.db.in_transaction:
        return {"status": "deferred", "done": 0, "reason": "transaction_active"}
    local_admit = local_admit or admit
    now = patient_context_refresh_state.time.time()
    if not patient_context_refresh_state.options(cfg)["enabled"]:
        return {"status": "off", "done": 0}
    workday_id = patient_context_refresh_state.workday_window(now)[0]
    if patient_context_refresh_state.time.monotonic() + patient_context_refresh_state.COMMIT_MARGIN >= deadline or not admit():
        return {"status": "deferred", "done": 0}
    if role == "local" and patient_context_refresh_readiness._cloud_serves_every_patient(ledger, cfg):
        # Nothing is left for a local lane while the cloud lane serves every patient: no scan.
        return {"status": "deferred", "done": 0, "reason": "patient_context_other_role"}
    claim, unclaimed = _claim_unit(
        ledger, cfg, now=now, workday_id=workday_id, deadline=deadline, admit=admit, complete=complete,
        role=role, patient_lock=patient_lock, prefer=prefer, passed_over=passed_over,
        history_waits=history_waits)
    if claim is None:
        return unclaimed
    u, unopened = _open_unit(ledger, cfg, claim, now=now, workday_id=workday_id, deadline=deadline, admit=admit,
                             complete=complete, local_admit=local_admit, role=role)
    if u is None:
        return unopened
    returned.append(u.return_generation)
    stopped = _work_unit(u)
    if stopped is not None:
        return stopped
    stopped = _read_save_proofs(u)
    if stopped is not None:
        return stopped
    fd, stopped = yield from _wait_run_lock(u)
    if stopped is not None:
        return stopped
    stopped = _save_unit(u, fd)
    if stopped is not None:
        return stopped
    _shadow_compare(u)
    return _unit_result(u)

"""Advance fair patient context work while preserving inference and publication evidence."""
from contextlib import closing as closing, contextmanager as contextmanager
from datetime import datetime as datetime
import copy as copy
import hashlib as hashlib
import json as json
import os as os
from pathlib import Path as Path
from typing import NamedTuple
import re as re
import sqlite3 as sqlite3
import sys
import local_llm as local_llm
import initial_import_state as initial_import_state
import cloud_inference as cloud_inference
import cloud_backlog as cloud_backlog
import inference_dependency_loss as dependency_loss  # noqa: F401 - retained module alias
from clinical_chunking import PLAN_VERSION as PLAN_VERSION
from mcs_queries import JST as JST
from mcs_util import html_to_text as html_to_text, loads_dict as loads_dict, safe_error_code as safe_error_code, strict_json as strict_json, valid_hash as valid_hash
from inference_version import VERSION_KEY as VERSION_KEY, current_meta_pred as current_meta_pred, read_version as read_version
import patient_context_plan as context_plan  # noqa: F401 - retained module alias
import patient_context_selection as context_selection  # noqa: F401 - retained module alias
import patient_context_schedule as context_schedule
import patient_context_quota as context_quota  # noqa: F401 - retained module alias
import mcs_queries as context_queries  # noqa: F401 - retained module alias
import patient_context_refresh_state
import cloud_send_admission
import patient_context_refresh_sources
import patient_context_refresh_readiness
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
from patient_context_refresh_selection import (
    _SCAN_COUNTER_KEYS,
    _ROLE_SKIP_LIMIT as _ROLE_SKIP_LIMIT,
    SELECTION_WAIT_S as SELECTION_WAIT_S,
    _SelectionUnavailable,
    _advance_patient_scan as _advance_patient_scan,
    _generation_plan as _generation_plan,
    _lock_beside_db,
    _locked_sqlite,
    _note_generation_denial as _note_generation_denial,
    _patient_lock as _patient_lock,
    _release_patient_lock,
    _scan_covered as _scan_covered,
    _scan_key,
    _select_patient as _select_patient,
    _selection_lock as _selection_lock,
    _wait_selection_lock as _wait_selection_lock
)
from patient_context_refresh_unit import (
    _elapsed_ms,
    _guard_refusal_code as _guard_refusal_code,
    _open_unit,
    _quality_unavailable_detail as _quality_unavailable_detail
)
from patient_context_refresh_work import _quality_detail_field as _quality_detail_field, _work_unit
from patient_context_refresh_save import (
    _history_fields,
    _read_save_proofs,
    _save_unit,
    _shadow_compare,
    _wait_run_lock
)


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
# for as long as a child waits after a cloud defer (``cloud_backlog_codes._context_retry_delay``) and
# moves on, in the same pass, to a patient it can serve, for at most this many units.
CHILD_WAIT_REASON = "patient_context_cloud_deferred:cloud_worker_unavailable"
CHILD_WAIT_S = 60
CHILD_WAIT_UNITS = 8
_CHILD_WAIT = "_patient_context_child_wait"
# A pass over more patients than its candidate budget that found nothing due, waiting or
# interrupted. ``cloud_backlog_codes._context_retry_delay`` paces it like other idle waits.
NOTHING_DUE_REASON = "patient_context_nothing_due"
# A patient paced after a proven paid-history conflict is passed over for this long.
_HISTORY_WAIT = '_patient_context_history_wait'
HISTORY_WAIT_S = 60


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
        # One bounded slice of the counts doctor reads; it never changes this unit.
        _record_status_quietly(ledger, cfg, deadline)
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


# The work-state counts doctor reads (``record_status``). A worker starts a new count once the
# stored one is this old, and only after it has run this long itself and this long since it
# stored its last count, so a short-lived process (a restart, a cloud child) spends no unit time
# on a count it would not finish. A unit spends at most one slice on the count, which goes on
# over later units until every patient is counted.
STATUS_RECORD_INTERVAL_S = 1800
STATUS_RECORD_SLICE_S = 10
_STATUS_COUNT = "_patient_context_status_count"


def _stored_count_fresh(db, wall):
    computed_at = patient_context_refresh_state._latest(db, patient_context_refresh_state.WORK_COUNTS, 0)[0].get(
        "computed_at")
    return type(computed_at) in (int, float) and 0 <= wall - computed_at < STATUS_RECORD_INTERVAL_S


def record_status(ledger, cfg, *, deadline):
    """Advance this worker's count of every patient's work state by one slice, storing it once complete.

    Each call resumes after the last patient counted, so the count finishes however many
    patients there are. ``computed_at`` is the wall clock when the count started, so the
    age doctor shows is that of its oldest reading. The stored row holds fixed count keys
    only, never patients. A finished count whose write found no time or a busy database
    is kept and written by a later call without counting again. Returns a fixed code."""
    import extract_llm
    clock = patient_context_refresh_state.time
    db = ledger.db
    if not options(cfg)["enabled"]:
        return "off"
    if db.in_transaction or ledger.__dict__.get("_patient_context_completed") is not None:
        return "busy"  # a suspended paid unit resumes first
    if _STATUS_COUNT not in ledger.__dict__:
        ledger.__dict__[_STATUS_COUNT] = {"since": clock.monotonic()}
    count = ledger.__dict__[_STATUS_COUNT]
    if clock.monotonic() - count["since"] < STATUS_RECORD_INTERVAL_S:
        return "waiting"
    if "started" not in count:
        if _stored_count_fresh(db, clock.time()):
            return "fresh"
        counts, archived = patient_context_refresh_readiness.empty_status_counts()
        count.update(started=clock.time(), after=None, checked=0, counts=counts, archived=archived, content=None)
    stop = min(deadline - patient_context_refresh_state.COMMIT_MARGIN, clock.monotonic() + STATUS_RECORD_SLICE_S)
    if stop <= clock.monotonic():
        return "busy"  # no time left in this unit
    lock_path = _lock_beside_db(db, ".patient_context_status.lock")
    try:
        fd = acquire_run_lock(lock_path) if lock_path is not None else None
    except (OSError, sqlite3.Error):
        fd = None
    if fd is None:
        return "busy"  # another worker is counting
    try:
        if count["content"] is None:
            patients = [key for key in patient_context_refresh_readiness.status_keys(db)
                        if count["after"] is None or key > count["after"]]
            checked = patient_context_refresh_readiness.count_status(
                db, cfg, patients, count["counts"], count["archived"], deadline=stop)
            if checked:
                count["after"], count["checked"] = patients[checked - 1], count["checked"] + checked
            if checked < len(patients):
                return "counting"
            count["content"] = {"counts": dict(count["counts"]), "archived": dict(count["archived"]),
                                "patients": count["checked"] - count["archived"]["patients"],
                                "computed_at": count["started"]}
        # The write waits for a busy database only within this slice, never into the unit's time.
        with patient_context_refresh_sources._scan_writer_wait(db, stop + patient_context_refresh_state.COMMIT_MARGIN):
            try:
                db.execute("BEGIN IMMEDIATE")
                if not extract_llm._writer_current(full=True):
                    db.rollback()
                    return "refused"
                newer = patient_context_refresh_state._latest(db, patient_context_refresh_state.WORK_COUNTS, 0)[0].get(
                    "computed_at")
                # a count another worker started later stays
                if not (type(newer) in (int, float) and newer >= count["content"]["computed_at"]):
                    patient_context_refresh_state._replace(
                        ledger, patient_context_refresh_state.WORK_COUNTS, 0, count["content"], {})
                db.commit()
            except sqlite3.Error as exc:
                db.rollback()
                if _locked_sqlite(exc):
                    return "busy"
                raise
            except BaseException:
                db.rollback()
                raise
        # The next count starts an interval after this one is stored, however long it took.
        ledger.__dict__[_STATUS_COUNT] = {"since": clock.monotonic()}
        return "recorded"
    finally:
        os.close(fd)


def _record_status_quietly(ledger, cfg, deadline):
    """Run ``record_status`` for a unit; a failure is reported with fixed fields and never reaches the unit."""
    try:
        return record_status(ledger, cfg, deadline=deadline)
    except Exception as exc:
        # The count may hold part of a failed slice: drop it and wait an interval before a new one.
        ledger.__dict__[_STATUS_COUNT] = {"since": patient_context_refresh_state.time.monotonic()}
        print(json.dumps({"event": "context_status_record_failed", "pid": os.getpid(),
                          "error": type(exc).__name__}), file=sys.stderr, flush=True)
        return "error"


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
    if prefer is not None and selected != prefer:
        # This pass did not select the preferred patient (no unit due, e.g. its overview quota is
        # used up, or another worker holds its lock): the fair turn decides from the next pass,
        # instead of reading it again every pass.
        ledger.__dict__.pop(_PREFER, None)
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
    if _next_unit_ready(result) and not result.get("rescan"):
        units, since = ((previous[1] + 1, previous[2]) if previous is not None and previous[0] == pid
                        else (1, patient_context_refresh_state.time.monotonic()))
        ledger.__dict__[_PREFER] = (pid, units, since)
    elif result.get("done") and result.get("lane") == "A" or previous is not None and previous[0] == pid:
        ledger.__dict__.pop(_PREFER, None)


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
                            **({"source_sig": snapshot["source_sig"], "input_sig": snapshot["input_sig"], "source_scope": source_keys} if lane == "A" else {})}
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


def _unit_result(u):
    """The result of a pass whose unit reached its save: progressed, deferred or failed, with what stopped it."""
    failure, deferred_reason = u.failure, u.deferred_reason
    return {"status": "failed" if failure else "deferred" if deferred_reason else "progressed",
            "done": int(not failure and deferred_reason is None), "lane": u.lane,
            **({"rescan": True} if u.rescan else {}),
            # A repair waiting for a child keeps its quality state above; the pass reports the wait.
            **({"reason": failure or (CHILD_WAIT_REASON if u.repair_waits else deferred_reason)}
               if failure or deferred_reason else {}),
            # The gate that stopped a quality deferral this pass reports (observation only).
            **_quality_detail_field(u.quality_detail, deferred_reason, failure=failure,
                                    child_wait=u.repair_waits),
            **({"guard_error": u.guard_error} if u.guard_error is not None else {}),
            **({"cloud_refusal": u.cloud_refusal} if u.cloud_refusal is not None else {}),
            **_history_fields(u), "lock_wait_s": u.waited, **u.stats}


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

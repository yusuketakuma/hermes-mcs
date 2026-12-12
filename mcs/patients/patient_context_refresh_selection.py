"""Select the next patient context unit by a fair, bounded scan under the selection and patient locks."""
from contextlib import ExitStack
import json
import os
import re
import sqlite3
from mcs_util import safe_error_code, valid_hash
import patient_context_plan as context_plan
import patient_context_schedule as context_schedule
import patient_context_quota as context_quota
import patient_context_refresh_state
import patient_context_quality_receipts
import patient_context_refresh_sources
import patient_context_refresh_readiness
import writer_lock
from patient_context_refresh_state import acquire_run_lock


def _scan_key(role):
    return "patient_scan_local" if role in ("local", "local_takeover") else "patient_scan"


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
    quality_input_key = None
    if patient_context_quality_receipts._summary_quality_failure_recorded(db, pid):
        owns_read = not db.in_transaction
        if owns_read:
            db.execute('BEGIN')
        try:
            facts, _, _, quality_input_key = patient_context_refresh_sources._summary_quality_input_keys(
                db, pid, cfg, hydrated, workday_id)
        finally:
            if owns_read:
                db.rollback()
    else:
        facts, _ = patient_context_refresh_sources._all_facts(db, pid, hydrated, workday_id, cfg=cfg)
    old, meta = patient_context_refresh_state._latest(db, patient_context_refresh_state.KIND, pid)
    overview_bound = patient_context_refresh_readiness._overview_input_matches(db, pid, cfg, meta, hydrated)
    same = (bool(old) and old.get('facts_sig') == patient_context_refresh_state._facts_sig(facts)
        and overview_bound
        and patient_context_refresh_readiness._overview_route_consistent(db, pid, cfg, meta)
        and patient_context_refresh_readiness._snapshot_reuse_route(cfg, meta, hydrated) is not None)
    quality_snapshot = patient_context_refresh_readiness._overview_quality_snapshot(cfg, meta, hydrated, same)
    if quality_snapshot is not hydrated:
        if patient_context_quality_receipts._summary_quality_failure_recorded(db, pid):
            owns_read = not db.in_transaction
            if owns_read:
                db.execute('BEGIN')
            try:
                _, _, _, quality_input_key = patient_context_refresh_sources._summary_quality_input_keys(
                    db, pid, cfg, quality_snapshot, workday_id)
            finally:
                if owns_read:
                    db.rollback()
    quality = patient_context_quality_receipts._summary_quality_required(db, pid, quality_snapshot, quality_input_key)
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
            'quality_input_key': quality_input_key, 'quality_required': quality,
            'needed': bool(facts) and not same or quality}


_WAIT_COUNTER_KEYS = (
    'wait_no_eligible_sources', 'wait_no_due_lane', 'wait_generation_quota',
    'wait_readiness_unverified', 'wait_dependency_incomplete',
    'wait_other_role', 'wait_patient_busy', 'wait_cloud_worker', 'wait_paid_history',
)
# Patients of the other worker role, and patients passed over while their unit waits for a
# context child or are paced after a paid-history conflict, do not use the pass's candidate budget, up to this many.
_ROLE_SKIP_LIMIT = context_schedule.ROLE_SKIP_LIMIT
# Waiting patients dominate a backlog pass. The scan may look past enough of them
# to reach a progressable patient, while the read deadline remains the hard stop.
_CANDIDATE_LIMIT = context_schedule.CANDIDATE_LIMIT
_SCAN_COUNTER_KEYS = _WAIT_COUNTER_KEYS + ('skip_patient_invalid',)
_DENIAL_KEYS = ('generation_reason', 'unverified_records')
_GENERATION_UNVERIFIED = 'patient_context_generation_unverified'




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
        self.rescan_fallback = None
        self.selecting_rescan = False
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
    """Reserve and evaluate a bounded set of candidates, each reserved under the selection lock,
    until one is selected or the scan covers every patient."""
    candidates = 0
    while candidates < _CANDIDATE_LIMIT and not sel.covered and sel.role_skips < _ROLE_SKIP_LIMIT:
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
                pid, spent = _reserve_candidate(sel, reader, _CANDIDATE_LIMIT - candidates)
            finally:
                os.close(fd)
            candidates += spent
            if pid is None and spent == 0 and sel.role_skips > skipped_before:
                continue   # a batch of other-role skips uses no candidate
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
    if sel.selected is None and not sel.best and sel.rescan_fallback is not None:
        pid = sel.rescan_fallback
        try:
            with patient_context_refresh_sources._candidate_reader(sel.ledger, sel.deadline) as reader:
                sel.selecting_rescan = True
                if _consider_patient(sel, reader, pid) == 'selected':
                    sel.selected = pid
                    sel.rotation = patient_context_refresh_state._latest(
                        sel.ledger.db, patient_context_refresh_state.PROGRESS, 0)
        finally:
            sel.selecting_rescan = False


def _reserve_candidate(sel, reader, candidate_budget):
    """Reserve the next candidate from the live bookmark before reading its evidence."""
    sel.rotation = patient_context_refresh_state._latest(reader.db, patient_context_refresh_state.PROGRESS, 0)
    if sel.prefer is not None:
        pid, sel.prefer = sel.prefer, None
        return pid, 1
    bookmark = sel.rotation[0].get(sel.scan_key)
    yield_after = patient_context_refresh_state.time.monotonic() + 1.0
    entry_role_skips = sel.role_skips
    spent = 0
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
        if pid is not None and pid in sel.seen:
            spent += 1
            if spent >= candidate_budget or patient_context_refresh_state.time.monotonic() >= yield_after:
                sel.persist(bookmark)
                return None, spent
            continue
        if pid is None or not sel.passed(pid):
            sel.persist(bookmark)
            terminal_cost = 1 if pid is not None or sel.role_skips == entry_role_skips else 0
            return pid, spent + terminal_cost
        # Fold consecutive other-role patients into one bookmark write.
        sel.seen.add(pid)
        sel.role_skips += 1
        if sel.role_skips >= _ROLE_SKIP_LIMIT or _scan_covered(reader.db, sel.seen):
            sel.covered = sel.role_skips < _ROLE_SKIP_LIMIT
            sel.persist(bookmark)
            return None, spent
        if patient_context_refresh_state.time.monotonic() >= yield_after:
            sel.persist(bookmark)
            return None, spent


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
        or patient_context_refresh_sources._scan_publishable(scans.get(context_plan.source_key(source), {}))]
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
    rescan_pending = candidate.get("_rescan_pending") or {}
    rescan_offered = [lane for lane in lanes if lane in ("B", "C") and rescan_pending.get(lane)]
    if not any(due[lane] for lane in lanes) and not rescan_offered:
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
        ordinary = [lane for lane in lanes if due[lane]]
        if ordinary:
            sel.best.update({lane: (candidate, state, published) for lane in ordinary})
        else:
            offered = rescan_offered
            if sel.selecting_rescan:
                sel.best.update({lane: (candidate, state, published) for lane in offered})
            elif offered and sel.rescan_fallback is None:
                sel.rescan_fallback = pid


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

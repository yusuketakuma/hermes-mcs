"""Save a worked patient context unit under the run lock after checking again what it relied on."""
import copy
import json
import os
import semantic_policy
import cloud_backlog_codes
import inference_dependency_loss as dependency_loss
from inference_version import VERSION_KEY
import patient_context_plan as context_plan
import patient_context_artifacts as context_artifacts
import patient_context_quota as context_quota
import mcs_queries as context_queries
import patient_context_refresh_state
import patient_context_quality_receipts
import patient_context_refresh_sources
import patient_context_refresh_readiness
import writer_lock
from patient_context_refresh_unit import _VALIDATION_FAILURES, _completed_cloud_receipts, _elapsed_ms


# failure breakdown beside the attempt count: the scan row is where lane B
# failures are counted into status, so the fixed-vocabulary counts live here
# too. Like attempts, it resets once a scan succeeds.
_BREAKDOWN_KEYS = {"patient_context_invalid_items": "invalid_items",
                   "patient_context_unsupported_items": "unsupported_items",
                   "patient_context_length_stop": "length_stop"}


def _quality_save_refusal(db, pid, live_cfg, live_policy, problems, sources, identity, keys, skipped, selected,
                          *, expected=None):
    """The save-time gate that refuses one audited identity, or None while its policy and receipts hold."""
    if (problems or not patient_context_quality_receipts._quality_scope_allowed(db, pid, live_cfg, sources)
            or keys != patient_context_refresh_state.quality_credential_tag(live_cfg)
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
            result["temporal_view"], route=getattr(u, "quality_route", None), source_keys=u.source_keys)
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
    """Take the run lock for the save. A completed unit (a paid one, or a local result) that would wait longer is
    suspended instead, and checked again when its caller resumes it.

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
        # A local result is kept like a paid answer: dropping it would run the same inference again.
        retainable = (u.lane in ("A", "B") and u.failure is None and u.deferred_reason is None
                      and u.result is not None
                      and (u.provider is None or bool(getattr(u.provider, "completed_reservations", ()))))
        if retainable and completed_cfg is None:
            # A kept local result completed no paid request: its receipts are empty, and the save
            # checks it again as a kept unit (``_recheck_provider``).
            try:
                u.completed_receipts = (_completed_cloud_receipts(ledger, u.provider)
                                        if u.provider is not None else {})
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
            if u.provider is not None:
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
    """In the save transaction, check again the writer of a unit kept across the lock wait, the cloud unit that
    answered, and that a resumed unit's receipts are unchanged.

    Returns the pass's result after a rollback when the writer or the cloud unit no longer holds, else None."""
    import extract_llm
    import cloud_inference
    ledger, provider, completed_receipts = u.ledger, u.provider, u.completed_receipts
    if completed_receipts is not None:
        import notify_spool
        if (not extract_llm._writer_current(full=True)
                or notify_spool.restore_writer_hold(notify_spool.data_root(ledger)) is not None):
            ledger.db.rollback()
            return {"status": "source_changed", "done": 0}
    if provider is None:
        return None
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
             or (u.rescan and patient_context_refresh_sources._rescan_sig(
                 ledger.db, pid, context_plan.source_key(u.selected_source)) != u.frozen_rescan_sig)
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
    if u.lane == "B" and u.replaced and not u.rescan:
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
    attempts = (prior.get("attempts", 0) + 1) if failure else 0
    breakdown = dict(prior.get("failure_breakdown") or {}) if failure else {}
    if failure in _BREAKDOWN_KEYS:
        key = _BREAKDOWN_KEYS[failure]
        breakdown[key] = breakdown.get(key, 0) + 1
    import local_llm
    same_reason = failure if lane == "B" and failure else None
    same_streak = ((prior.get("same_reason_streak") if type(prior.get("same_reason_streak")) is int else 0) + 1
                   if same_reason and prior.get("failure") == failure else 1 if same_reason else 0)
    retry = {"failure": failure,
             "failure_breakdown": breakdown,
             "held": (failure in ("patient_context_unsplittable_assertion", "patient_context_original_unit_unverified")
                      or lane == "B" and same_streak >= 5),
             "attempts": attempts, "checks": patient_context_refresh_state._checks(),
             "retry_generation": patient_context_refresh_state.RETRY_GENERATION,
             "retry_model": local_llm.resolve(cfg)[1],
             "failure_at": now if failure else None,
             "next_try": (now + (86400 if attempts >= 5 else 300 * 2 ** attempts)) if failure else 0}
    if lane == "B":
        retry.update(same_reason=same_reason, same_reason_streak=same_streak)
    progress = u.progress = {**u.progress, "last_attempt": now, "last_attempt_unit": u.rotation.get("units", 0) + 1,
                             "workday_id": u.workday_id,
                             **({"source_sig": snapshot["source_sig"], "input_sig": snapshot["input_sig"], "source_scope": u.source_keys} if lane == "A" else {}),
                             **(retry if lane == "A" and deferred_reason is None else {})}
    if lane == "A" and deferred_reason is not None:
        wait = cloud_backlog_codes.deferral_delay(deferred_reason)
        quality = patient_context_refresh_state.quality_state(
            deferred_reason, patient_context_refresh_state.SUMMARY_QUALITY)
        progress["next_try"] = ((u.generation_wait.get('next_at') or now + wait) if u.generation_wait is not None
            else now if quality == "pending" else now + wait)
        if quality is None or not quality.startswith("unavailable"):
            progress["quality_state"] = quality
        progress["wait_reason"] = deferred_reason.partition(":")[0]
        _save_summary_quality_wait(u, quality, wait)
        if (patient_context_refresh_state.quality_refused(quality)
                and patient_context_refresh_state._drop_kept_tx(ledger.db, pid)):
            # The quality check refused the newer overview: the published one kept beside it is no
            # longer shown either, as when the newer one replaced it.
            ledger.bump_inference_analysis_epoch_tx()
    elif lane == "A":
        progress.pop("quality_state", None)
        progress.pop("wait_reason", None)
        if not failure:
            for key in _SUMMARY_QUALITY_WAIT_KEYS:
                progress.pop(key, None)
    if failure and chosen:
        # A scan's retry is bound to the occurrence it ran for, like its checkpoint: a cloud
        # attempt that started from the original keeps no cursor, and its attempts still count.
        occurrence = ({"source_occurrence_version": 1, "source_occurrence": u.selected_occurrence}
                      if lane == "B" else {})
        content = {**{k: v for k, v in saved.items() if not k.startswith("_")}, **occurrence, **retry}
        if u.rescan:
            patient_context_refresh_state._invalidate_rescan_tx(
                ledger, pid, context_plan.source_key(source), keep_signal=u.rescan_signal_key,
                write_count=adoption_writes)
            content["rescan_state"] = "held" if retry["held"] or retry["attempts"] >= 5 else "failed"
            patient_context_refresh_state._write_rescan_scan_tx(
                ledger, pid, content, meta, source["message_id"], u.rescan_signal_key,
                write_count=adoption_writes)
        else:
            patient_context_refresh_state._replace(ledger, patient_context_refresh_state.SCAN, pid,
                content, meta, source["message_id"])
    if lane == "C" and chosen and patient_context_refresh_state.quality_state(
            deferred_reason, patient_context_refresh_state.SOURCE_QUALITY) is not None:
        _save_audit_hold(u)
    if not failure and result is not None:
        if lane == "A":
            proof_changed = _save_overview(u)
        else:
            checkpoint, adopted_scan = _save_source(u, retry, adoption_writes)
            proof_changed = not u.rescan or u.rescan_scan[0] == patient_context_refresh_state.SCAN
        if proof_changed:
            ledger.bump_inference_analysis_epoch_tx()
            if adoption_writes is not None:
                adoption_writes[0] += int(adoption_epoch is not None)
    adopted_progress = patient_context_refresh_state._replace(ledger, patient_context_refresh_state.PROGRESS, pid, progress, {},
                                                              write_count=adoption_writes)
    if adoption_writes is not None:
        # Candidate QA was completed before the writer lock; allow
        # only the known adoption writes here.
        epoch_row = ledger.db.execute("SELECT job_id,payload FROM fetch_jobs WHERE kind='semantic_sched' "
            "AND project_id=0 AND message_id=0").fetchone()
        final_source = next(context_queries.patient_context_sources(
            ledger.db, pid, hydrate=False, mid=context_plan.source_key(source), cfg=cfg), None)
        valid_adoption = (
            (tuple(epoch_row) if epoch_row is not None else None) == adoption_epoch
            and (patient_context_refresh_state._adoption_artifact_matches(
                    ledger.db, adopted_scan, patient_context_refresh_state.SCAN, pid, source['message_id'], {**checkpoint, **retry}, meta)
                 if not u.rescan else
                 patient_context_refresh_state._adoption_artifact_matches(
                    ledger.db, adopted_scan, u.rescan_scan[0], pid, source['message_id'], u.rescan_scan[1], u.rescan_scan[2]))
            and patient_context_refresh_state._adoption_artifact_matches(
                ledger.db, adopted_progress, patient_context_refresh_state.PROGRESS, pid, None, progress, {})
            and patient_context_refresh_state._published_version(ledger.db, pid) == adopted_progress
            and final_source is not None and context_plan.source_signature(final_source) == context_plan.source_signature(source)
            and patient_context_refresh_state._digest(patient_context_refresh_sources._source_occurrence(ledger.db, pid, final_source))
                == patient_context_refresh_state._digest(u.selected_occurrence)
            and patient_context_refresh_state._digest(extract_llm.load_config()) == adoption_cfg
            and u.source_quality_keys == patient_context_refresh_state.quality_credential_tag(extract_llm.load_config())
            and patient_context_quality_receipts._quality_scope_allowed(ledger.db, pid, extract_llm.load_config(), [final_source])
            and context_queries.patient_context_scope(ledger.db, pid).get('fetch_reason') not in (
                'forbidden', 'permission_denied', 'access_revoked')
            and u.admit() and extract_llm._writer_current(full=True) and patient_context_refresh_state.time.monotonic() < u.deadline
            and ledger.db.total_changes == adoption_before + adoption_writes[0])
        if not valid_adoption:
            ledger.db.rollback()
            return {"status": "source_changed", "done": 0}
    return None


_SUMMARY_QUALITY_WAIT_KEYS = ("quality_hold_key", "quality_repeats", "quality_wait_until")


def _save_summary_quality_wait(u, quality, wait):
    """Lane A: bind an unsettled overview check to the input it was given on, with how long it waits.

    The key was read before the run lock (``u.summary_quality_key``); nothing is read here. A
    failure is held until that input changes (``readiness._summary_quality_wait``). A hold or an
    unknown may also pass by itself, so it waits ``wait`` seconds, doubled each time the same
    verdict repeats on the same input, up to ``SUMMARY_QUALITY_WAIT_MAX_S``. The wait counts from
    this save, not from the start of the unit: a check that ran longer than the wait would
    otherwise leave none. Any other deferral keeps the binding and its count; a saved overview
    drops them (``_save_records``)."""
    progress, key = u.progress, u.summary_quality_key
    if not patient_context_refresh_state.quality_unsettled(quality):
        return
    if key is None:
        for name in _SUMMARY_QUALITY_WAIT_KEYS:
            progress.pop(name, None)
        return
    repeats = progress.get("quality_repeats")
    repeats = (repeats + 1 if progress.get("quality_hold_key") == key and type(repeats) is int and repeats >= 0
               else 0)
    progress.update(quality_hold_key=key, quality_repeats=repeats, quality_wait_until=(
        None if quality == "failed"
        else max(u.now, patient_context_refresh_state.time.time())
        + min(wait * 2 ** min(repeats, 16), patient_context_refresh_state.SUMMARY_QUALITY_WAIT_MAX_S)))


# The failure state of a scan row, as ``patient_context_refresh_readiness._reopened`` clears it (``next_try``,
# also part of it, is rewritten by the hold). An audit hold is no failure of the scan: a failure kept with
# the hold would refuse the next audit of the row again.
_AUDIT_HOLD_DROPPED = ("failure", "held", "attempts", "failure_at")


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
    key = patient_context_refresh_sources._source_quality_state_key(
        ledger.db, pid, cfg, source, saved["_chunks_sig"],
        unknown=quality == "unknown" and u.source_quality_unknown_held)
    prior = saved.get("quality_repeats")
    repeats = (0 if quality == "pending" else
               prior + 1 if saved.get("quality_hold_key") == key and saved.get("quality_state") == quality
               and type(prior) is int and prior >= 0 else 0)
    wait = min(60 * 2 ** min(repeats, 16), patient_context_refresh_state.SUMMARY_QUALITY_WAIT_MAX_S)
    content = {**{k: v for k, v in saved.items() if not k.startswith("_") and k not in _AUDIT_HOLD_DROPPED},
         "audited": False, "quality_state": quality,
         "quality_refused_sig": (saved["_chunks_sig"] if refused
                                 or patient_context_refresh_state.quality_refused(quality) else None),
         "quality_hold_key": key,
         "quality_repeats": repeats,
         "quality_reask_at": (u.source_quality_reask_at
                              if quality == "unknown" and u.source_quality_unknown_held else None),
         "next_try": u.now + (0 if quality == "pending" else wait)}
    if u.rescan:
        content["rescan_state"] = "held" if patient_context_refresh_state.quality_refused(quality) else "complete"
        patient_context_refresh_state._write_rescan_scan_tx(
            ledger, pid, content, u.meta, source["message_id"], u.rescan_signal_key)
    else:
        patient_context_refresh_state._replace(ledger, patient_context_refresh_state.SCAN, pid,
            content, u.meta, source["message_id"])


def _save_overview(u):
    """Lane A: write the overview with its publication decision; returns whether its proof changed."""
    ledger, cfg, pid, snapshot, result, progress = u.ledger, u.cfg, u.pid, u.snapshot, u.result, u.progress
    prior_doc, prior_meta = patient_context_refresh_state._latest(ledger.db, patient_context_refresh_state.KIND, pid)
    proof_changed = (prior_meta.get("summary_checked") is not True
        or not patient_context_refresh_readiness._overview_input_matches(ledger.db, pid, cfg, prior_meta, snapshot)
        or prior_meta.get("scan_sig") != u.frozen_scan_sig
        or patient_context_refresh_readiness._snapshot_reuse_route(cfg, prior_meta, snapshot) is None
        or prior_doc.get("facts_sig") != result.get("facts_sig")
        or prior_doc.get("summary") != result.get("summary"))
    saved_scans = patient_context_refresh_sources._current_scans(ledger.db, pid, snapshot["sources"], snapshot["route"], cfg=cfg)
    scan_rows = [saved_scans.get(context_plan.source_key(s), {})
                 for s in snapshot["sources"] if context_plan.source_usable(s)]
    usable = (not scan_rows or any(patient_context_refresh_sources._scan_usable(scan) for scan in scan_rows)) \
        and all(patient_context_refresh_sources._scan_publishable(scan) for scan in scan_rows)
    intact = patient_context_refresh_state._sources_intact(snapshot["sources"]) and snapshot["attachment_coverage"]["complete"]
    quality_input_key = (u.quality_identity or {}).get("input_key", u.summary_input_key)
    prior_failure = patient_context_quality_receipts._summary_prior_quality_failure(
        ledger.db, pid, quality_input_key)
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


def _active_scan_row(db, pid, source, route):
    """The selected live active scan row of one source, including its artifact id."""
    key = context_plan.source_key(source)
    rows = []
    for artifact_id, message_id, raw_doc, raw_meta in db.execute(
            "SELECT artifact_id,message_id,content,meta FROM artifacts WHERE kind=? AND project_id=? AND "
            + patient_context_refresh_state.current_meta_pred("meta", target=patient_context_refresh_state.CURRENT_VERSION)
            + " AND COALESCE(json_extract(CASE WHEN json_valid(meta) THEN meta END,'$.invalidated'),0)=0 "
            "ORDER BY artifact_id", (patient_context_refresh_state.SCAN, pid)):
        doc, meta = patient_context_refresh_state.loads_dict(raw_doc) or {}, patient_context_refresh_state.loads_dict(raw_meta) or {}
        row_key = meta.get("source_key", message_id if message_id is not None else 0)
        if (row_key == key and meta.get("source_sig") == context_plan.source_signature(source)
                and patient_context_refresh_sources._scan_row_accepts(route, doc, meta)):
            rows.append((artifact_id, doc, meta))
    return patient_context_refresh_sources._select_scan_row(rows)


def _rescan_content(result, retry, state):
    """The hidden scan checkpoint content of one rescan outcome."""
    checkpoint = {key: value for key, value in result.items() if not key.startswith("_")}
    checkpoint["facts"] = result.get("facts", [])[:context_plan.MAX_SOURCE_FACTS]
    return {**checkpoint, **retry, "rescan_state": state}


def _hidden_chunk_spans(hidden_chunks):
    """Complete unit spans of hidden chunk rows, or None when one unit is malformed or partial."""
    units = {}
    for _, content, row_meta in hidden_chunks:
        chunk = json.loads(content)
        span, part, count = chunk.get("chunk_span"), chunk.get("part"), chunk.get("parts")
        unit_key = row_meta.get("unit_key")
        if (not isinstance(span, list) or len(span) != 2 or any(type(n) is not int for n in span)
                or type(part) is not int or type(count) is not int or not 0 <= part < count
                or not isinstance(unit_key, str)):
            return None
        unit = units.setdefault(unit_key, {"span": span, "count": count, "seen": set(), "valid": True})
        unit["valid"] &= unit["span"] == span and unit["count"] == count and part not in unit["seen"]
        unit["seen"].add(part)
    spans = []
    for unit in units.values():
        if not unit["valid"] or len(unit["seen"]) != unit["count"]:
            return None
        spans.append(unit["span"])
    return spans


def _promote_rescan_tx(u, checkpoint, adoption_writes):
    """Promote an audited hidden rescan atomically when it strictly reduces dropped items.

    Returns ``(scan_artifact_id, scan_kind, scan_content, scan_meta, promoted)``."""
    import inference_dependency_loss as dependency_loss
    ledger, pid, source, result = u.ledger, u.pid, u.source, u.result
    key = context_plan.source_key(source)
    active_row = _active_scan_row(ledger.db, pid, source, u.snapshot["route"])
    active_doc, active_meta = (active_row[1], active_row[2]) if active_row is not None else ({}, {})
    active_scan = {**active_doc, "_source_meta": active_meta}
    active_dropped = patient_context_refresh_sources._scan_dropped(active_scan)
    new_dropped = patient_context_refresh_sources._scan_dropped(result)
    base_matches = (active_row is not None
                    and patient_context_refresh_state._digest(active_doc.get("source_occurrence"))
                        == patient_context_refresh_state._digest(result.get("source_occurrence")))
    hidden_meta = patient_context_refresh_state._artifact_meta(
        patient_context_refresh_state.SCAN_RESCAN,
        {**u.meta, "rescan_signal_key": u.rescan_signal_key}, source["message_id"])
    if checkpoint.get("audited") is not True or checkpoint.get("source_quality_state") == "skipped":
        content = {**checkpoint, "rescan_state": "held"}
        artifact_id = patient_context_refresh_state._write_rescan_scan_tx(
            ledger, pid, content, u.meta, source["message_id"], u.rescan_signal_key,
            write_count=adoption_writes)
        return artifact_id, patient_context_refresh_state.SCAN_RESCAN, content, hidden_meta, False
    if not base_matches or not active_dropped or not new_dropped < active_dropped:
        content = {**checkpoint, "rescan_state": "not_promoted"}
        artifact_id = patient_context_refresh_state._write_rescan_scan_tx(
            ledger, pid, content, u.meta, source["message_id"], u.rescan_signal_key,
            write_count=adoption_writes)
        return artifact_id, patient_context_refresh_state.SCAN_RESCAN, content, hidden_meta, False

    scan_meta = dict(active_meta)
    scan_content = dict(active_doc)
    old_chunks = context_artifacts.original_rows(
        ledger.db, pid, key, scan_meta, scan_content, body_size=source.get("body_length"), current_only=True)
    if active_doc.get("accepted_candidate_ref") is not None:
        active_chunks_sig = active_doc["accepted_candidate_ref"].get("chunks_sig")
    else:
        active_chunks_sig = patient_context_refresh_state._digest(sorted(
            patient_context_refresh_state._digest([
                (context_artifacts.decode_document(row["meta"], metadata=True) or {}).get("chunk_key"), row["content"]])
            for row in old_chunks))
    if result.get("base_chunks_sig") != active_chunks_sig:
        content = {**checkpoint, "rescan_state": "not_promoted"}
        artifact_id = patient_context_refresh_state._write_rescan_scan_tx(
            ledger, pid, content, u.meta, source["message_id"], u.rescan_signal_key,
            write_count=adoption_writes)
        return artifact_id, patient_context_refresh_state.SCAN_RESCAN, content, hidden_meta, False
    old_chunk_ids = [row["artifact_id"] for row in old_chunks]
    loss_snapshot = dependency_loss.capture_tx(
        ledger.db, pid, source["message_id"], artifact_ids=old_chunk_ids,
        **({"source_key": key} if isinstance(key, str) else {})) if old_chunk_ids else None
    writes_before = ledger.db.total_changes
    cur = ledger.db.execute(
        "UPDATE artifacts SET meta=json_set(meta,'$.invalidated',json('true')) WHERE artifact_id=?",
        (active_row[0],))
    if cur.rowcount != 1:
        raise ValueError("patient_context_source_adoption_changed")
    if old_chunk_ids:
        cur = ledger.db.execute(
            "UPDATE artifacts SET meta=json_set(meta,'$.invalidated',json('true')) "
            "WHERE artifact_id IN (SELECT value FROM json_each(?))", (json.dumps(old_chunk_ids),))
        if cur.rowcount != len(old_chunk_ids):
            raise ValueError("patient_context_source_adoption_changed")
    if adoption_writes is not None:
        adoption_writes[0] += ledger.db.total_changes - writes_before

    hidden_chunks = patient_context_refresh_sources._rescan_chunk_entries(ledger.db, pid, source, result)
    spans = _hidden_chunk_spans(hidden_chunks)
    if not hidden_chunks or spans is None or not context_plan.ranges_complete(spans, source.get("body_length", 0)):
        raise ValueError("patient_context_chunk_proof_invalid")
    replacement_ids = []
    writes_before = ledger.db.total_changes
    for _, content, raw_meta in hidden_chunks:
        chunk_meta = {key2: value for key2, value in raw_meta.items() if key2 != "rescan_signal_key"}
        replacement_ids.append(ledger.artifact_add_tx(
            patient_context_refresh_state.CHUNK, content, project_id=pid,
            message_id=None if source["message_id"] == 0 else source["message_id"],
            model=chunk_meta.get("model", ""), meta=chunk_meta))
    if loss_snapshot is not None:
        dependency_loss.record_tx(ledger.db, loss_snapshot, replacement_ids=replacement_ids)
    if adoption_writes is not None:
        adoption_writes[0] += ledger.db.total_changes - writes_before

    scan_content_out = {key2: value for key2, value in checkpoint.items()
                        if key2 not in ("rescan_state", "base_chunks_sig", "base_dropped")}
    scan_meta_out = patient_context_refresh_state._artifact_meta(
        patient_context_refresh_state.SCAN, u.meta, source["message_id"])
    writes_before = ledger.db.total_changes
    scan_id = ledger.artifact_add_tx(
        patient_context_refresh_state.SCAN, json.dumps(scan_content_out, ensure_ascii=False),
        project_id=pid, message_id=None if source["message_id"] == 0 else source["message_id"],
        model=scan_meta_out.get("model", ""), meta=scan_meta_out)
    if adoption_writes is not None:
        adoption_writes[0] += ledger.db.total_changes - writes_before

    writes_before = ledger.db.total_changes
    hidden_content = {**checkpoint, "rescan_state": "promoted"}
    patient_context_refresh_state._write_rescan_scan_tx(
        ledger, pid, hidden_content, u.meta, source["message_id"], u.rescan_signal_key)
    ledger.db.execute(
        "UPDATE artifacts SET meta=json_set(meta,'$.invalidated',json('true')) "
        "WHERE kind=? AND project_id=? AND COALESCE(json_extract(meta,'$.rescan_signal_key'),'')=? "
        "AND json_extract(meta,'$.invalidated') IS NOT 1",
        (patient_context_refresh_state.CHUNK_RESCAN, pid, u.rescan_signal_key))
    if adoption_writes is not None:
        adoption_writes[0] += ledger.db.total_changes - writes_before
    u.promoted_chunk_ids = replacement_ids
    return scan_id, patient_context_refresh_state.SCAN, scan_content_out, scan_meta_out, True


def _save_rescan_source(u, retry, adoption_writes):
    """Write a hidden rescan outcome; only a strictly improved audited scan becomes active."""
    ledger, pid, lane, meta, result, source, progress = (
        u.ledger, u.pid, u.lane, u.meta, u.result, u.source, u.progress)
    if "source_occurrence" in result:
        meta.update(source_occurrence_version=1, source_occurrence=result["source_occurrence"],
                    source_binding=result["source_occurrence"]["source_binding"])
    patient_context_refresh_state._invalidate_rescan_tx(
        ledger, pid, context_plan.source_key(source),
        keep_signal=None if u.rescan_restart else u.rescan_signal_key,
        write_count=adoption_writes)
    if lane == "B" and result.get("chunk_span") is not None:
        patient_context_refresh_state._save_rescan_chunk_tx(
            ledger, pid, source["message_id"], context_plan.source_key(source),
            result["chunk_span"], result["facts"], meta, u.rescan_signal_key,
            write_count=adoption_writes)
    state = ("complete" if result.get("complete") else "scanning") if lane == "B" else "audited"
    checkpoint = _rescan_content(result, retry, state)
    for key in ("base_chunks_sig", "base_dropped"):
        if key in u.saved:
            checkpoint[key] = u.saved[key]
    if lane == "B":
        scan_id = patient_context_refresh_state._write_rescan_scan_tx(
            ledger, pid, checkpoint, meta, source["message_id"], u.rescan_signal_key,
            write_count=adoption_writes)
        scan_kind, scan_content, scan_meta, promoted = (
            patient_context_refresh_state.SCAN_RESCAN, checkpoint,
            patient_context_refresh_state._artifact_meta(patient_context_refresh_state.SCAN_RESCAN,
                {**meta, "rescan_signal_key": u.rescan_signal_key}, source["message_id"]), False)
    else:
        scan_id, scan_kind, scan_content, scan_meta, promoted = _promote_rescan_tx(
            u, checkpoint, adoption_writes)
    u.rescan_scan = (scan_kind, scan_content, scan_meta)
    if lane == "C" and promoted:
        if source["source"] == "attachment_ocr" or source["source"] == "karte_summary" and source.get("historical"):
            prior_support = dependency_loss.capture_tx(ledger.db, pid, 0,
                source_key=context_plan.source_key(source), artifact_ids=u.promoted_chunk_ids)
            written = dependency_loss.record_tx(ledger.db, prior_support, audited_source=True)
            if adoption_writes is not None:
                adoption_writes[0] += written
        progress["summary_pending"] = True
    return checkpoint, scan_id


def _save_source(u, retry, adoption_writes):
    """Lanes B/C: write the source's checkpoint (and a scanned chunk) and mark new material for the overview.

    Returns the checkpoint and the written scan row."""
    ledger, pid, lane, meta, result, saved, source, progress = (
        u.ledger, u.pid, u.lane, u.meta, u.result, u.saved, u.source, u.progress)
    if u.rescan:
        return _save_rescan_source(u, retry, adoption_writes)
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
    import cloud_usage_record
    ledger, pid, lane, snapshot, failure = u.ledger, u.pid, u.lane, u.snapshot, u.failure
    if not failure and u.estimated_unit:
        cloud_usage_record.dryrun_tx(ledger, route="patient_context", project_id=pid,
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
        cloud_usage_record.record_validation_failure_tx(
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


def _history_fields(u):
    """The paid-history refusal's observation fields of a pass result (none when it did not refuse)."""
    if u.history_stop is None:
        return {}
    return {"history_stop": u.history_stop,
            **{"history_" + key: value for key, value in u.history_compared.items()}}

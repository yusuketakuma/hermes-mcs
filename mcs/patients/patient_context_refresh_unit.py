"""Hold one claimed patient context unit and decide how each of its inference steps reaches the cloud or local model."""
import copy
import json
import re
import sqlite3
import patient_context_plan as context_plan
import patient_context_quota as context_quota
import patient_context_refresh_state
import patient_context_quality_receipts
import patient_context_refresh_sources
import patient_context_refresh_readiness
import patient_context_quality_controller


# Why a paid answer was unusable after the unit's own validation: recorded against that answer's
# reservation (cloud_usage_record.VALIDATION_FAILURE_KIND), so it is never taken up again and the send
# guard never resends the same request on this route (cloud_usage_record.NO_RESEND_AFTER_VALIDATION_ROUTES,
# owner decision 2026-12-03): local work replaces it.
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


def _guard_refusal_code(error):
    """A cloud error's fixed kind, else the exception type name — never its text."""
    import cloud_client
    kind = getattr(error, "kind", None)
    return kind if isinstance(error, cloud_client.CloudError) and isinstance(kind, str) \
        else type(error).__name__


def _elapsed_ms(since):
    """Whole milliseconds on this module's clock since ``since`` (pass timing, observation only)."""
    return int((patient_context_refresh_state.time.monotonic() - since) * 1000)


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
        self.progress = (patient_context_refresh_readiness._reopened(claim.progress, cfg)
                         if claim.lane == "A" else claim.progress)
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
        self.summary_input_key = (claim.generation_plan or {}).get('quality_input_key')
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
        # Lane A: the key of the input an unsettled overview check was given on, read before the run
        # lock (``_work_overview``); the save binds the check's wait to it.
        self.summary_quality_key = None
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
        self.rescan = False
        self.rescan_restart = False
        self.rescan_signal_key = None
        self.frozen_rescan_sig = None
        # What a paid answer may be taken up for. The overview and the audit read every source of
        # the patient. A scan reads one source and binds to it once it is chosen (scan_input), so
        # that another message of the patient leaves its paid answer usable.
        self.cloud_input = cloud_input
        self.scan_input = None

        # Set when a source repair the cloud began waits for a context child to continue it.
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
        repair. Where the cloud is not on, a source repair the cloud has not begun is made by the
        local LLM, unless the reason the cloud is off is one to wait for, read as a scan reads it
        (``cloud_off``). A repair the cloud began is deferred as with the cloud off; only where
        the takeover turned the cloud off (a child would continue it) does the pass report a wait
        for a child."""
        local_repair = None
        if self.mode != "on":
            local_repair = "wait" if self.cloud_off(False, False)[0] == "defer" else "local"
        with patient_context_refresh_state.capture_quality_detail() as detail:
            try:
                status, value = patient_context_quality_controller._quality_step(
                    *args, cloud_mode=self.mode, local_repair=local_repair, local_admit=self.local_admit, **kwargs)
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
        """Record the unit under the cloud backend that answered it.

        An answer from another provider standing in for a stopped one is recorded under the
        route's provider, with the provider that answered beside it, so a switch never makes
        the patient's context stale."""
        route_provider = self.snapshot["route"]["provider"]
        stood_in = (isinstance(route_provider, dict)
                    and route_provider.get("backend") != unit.contract.get("backend"))
        patient_context_refresh_state._record_backend(self.meta, patient_context_refresh_state._cloud_provenance(
            unit.contract, unit.model, self.cloud_selection),
            provider=route_provider if stood_in else unit.contract,
            sent_provider=unit.contract if stood_in else None)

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
        import cloud_request_guard
        return bool(saved and saved.get("_provider_contract")) or cloud_request_guard.unit_reserved(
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
        import cloud_request_guard
        if saved and saved.get("_provider_contract"):
            return True
        if self.lane == "A" and not (self.generation_decision is not None and self.generation_decision["resume"]):
            return False
        return cloud_request_guard.unit_reserved(self.ledger, route="patient_context", project_id=self.pid,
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
                                                     route="patient_context", project_id=pid, ledger=ledger)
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
                # A rejection the provider confirmed unbilled left no paid work to pin the unit.
                paid = getattr(provider, "possibly_billed", provider.possibly_sent)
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
        if self.rescan:
            # An unpromoted rescan never supersedes the paid receipts the active scan still cites.
            allow = False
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
    import cloud_profile_contract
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
    planned_quality = (claim.generation_plan or {}).get('quality_required') if lane == 'A' else None
    quality_required = (planned_quality if planned_quality is not None else
                        patient_context_quality_receipts._summary_quality_required(ledger.db, pid, snapshot))
    cloud_settings = cloud_inference.resolve_cloud_settings(cfg) if mode in ("on", "shadow", "dry_run") else None
    cloud_selection = None
    if cloud_settings is not None:
        cloud_selection, errors = cloud_profile_contract.resolve_profile(
            cfg, route="patient_context", purpose="patient_context",
            root=extract_llm.HOME, ledger=ledger, ordered=True)
        if cloud_selection is None:
            cloud_selection, errors = cloud_profile_contract.resolve_profile(
                cfg, route="patient_context", purpose="patient_context",
                root=extract_llm.HOME)
            if errors or cloud_selection is None:
                return None, {"status": "deferred", "done": 0,
                              "reason": "patient_context_cloud_deferred:profile_invalid", **stats}
        # A stand-in provider's selection is judged under that provider's own settings.
        cloud_settings = cloud_profile_contract.selection_settings(
            cfg, cloud_settings, cloud_selection, route="patient_context", purpose="patient_context",
            root=extract_llm.HOME)
        if cloud_settings is None:
            return None, {"status": "deferred", "done": 0,
                          "reason": "patient_context_cloud_deferred:profile_invalid", **stats}
    cloud_input = (patient_context_refresh_state._cloud_input_binding(ledger.db, pid, snapshot)
                   if cloud_settings is not None and lane != "B" else None)
    return _Unit(ledger, cfg, claim, now=now, workday_id=workday_id, deadline=deadline, admit=admit,
                 complete=complete, local_admit=local_admit, snapshot=snapshot,
                 frozen_scan_sig=frozen_scan_sig, meta=meta, mode=mode, off_reason=off_reason, takeover=takeover,
                 cloud_requested=cloud_requested, quality_required=quality_required,
                 cloud_settings=cloud_settings, cloud_selection=cloud_selection, cloud_input=cloud_input), None

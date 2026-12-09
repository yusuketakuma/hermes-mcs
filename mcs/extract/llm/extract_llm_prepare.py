"""Prepare eligible source rows and frozen contexts before inference."""
import contextlib
import copy
import json
import os
import sqlite3
import time
import inference_version as inference
import cloud_client
import cloud_policy
import cloud_profile_contract
import cloud_request_guard
import cloud_inference
import clinical_allergies
import extract_llm_engine
import extract_llm_local_rebuild as local_rebuild
from clinical_chunking import plan_chunks
import inference_dependency_loss
import extraction_context
import extraction_medications
import extract_quality
from mcs_queries import (current_extract_pred,
                         json_or_null)
from mcs_util import HOME, load_config, loads_dict

from extract_llm_context import (
    _chunk_context,
    _context_contract,
    _context_contracts,
    _guard_superseded_request,
    _medication_reference_current,
    _pending_context_frame,
    _pending_superseded_scan,
    _thread_context,
)
from extract_llm_prompts import (
    _CTX_TOTAL_MAX,
    _hint_coverage,
)
from extract_llm_proofs import (
    _CheckpointChanged,
    _saved_chunk_size,
    _saved_chunk_state,
)
from extract_llm_provider import (
    _cloud_mode,
    _cloud_reextract,
)
from extract_llm_qc import (
    _open_attempt_contracts,
    _qc_attempt_notes_current,
    _qc_feedback,
    _prior_extract,
    _prior_identity,
    _protected_prior_reference,
    _verify_created_artifact_tx,
    pending_pred,
)
from extract_llm_selection import (
    _LEFT_ESTIMATE,
    _LEFT_ESTIMATE_S,
    _left_estimate_key,
)
from extract_llm_source_contract import (
    EXTRACT_VERSION,
    KIND,
    _CHUNK_SIZE,
    _GREETING_RE,
    _INFERENCE_VERSION,
    _PREFILTER_CONTENT,
    _rule_hints,
    _source_writable,
)
from extract_llm_store import (
    _commit_extraction_atomic,
)


def _qc_contract(ledger, cfg, r, selection):
    """The contract a QC second attempt sends under -> (pin, live selection), or None to send nothing now.

    The attempt pins its contract (cloud_profile_contract.route_contract) with its
    first paid request: an open attempt resumes only under that contract,
    because its saved chunks, repairs and repeat guard belong to it. A
    contract that is not usable now (capped, stopped, outside its window,
    unverified, or gone) sends nothing; ending a gone one is the extraction
    pass's job (_end_withdrawn_cloud_attempts), which runs with the cloud on
    or off. A terminal key loss instead remains pinned here so the unit reaches
    its replacement guard. Before that first request this pass's selection is pinned."""
    started = _open_attempt_contracts(ledger.db, r)
    pin = started[0] if started else cloud_profile_contract.route_contract(
        cfg, selection, route="reextract", purpose="backlog", root=HOME)
    state = cloud_profile_contract.resolve_contract(cfg, pin, route="reextract", purpose="backlog",
                                                    root=HOME, ledger=ledger)
    if state.state != "usable":
        if any(contract != pin for contract in started):
            return None
        backlog_pin = pin.get("backlog") if isinstance(pin, dict) else None
        provider = backlog_pin.get("provider") if isinstance(backlog_pin, dict) else None
        if not isinstance(provider, str):
            return None
        loss = cloud_request_guard.terminal_loss_code(
            cfg, root=HOME, provider=provider, settings=state.settings,
            key_present=bool(state.key))
        if loss is None:
            return None
        selection = state.selection
        if selection is None:
            # Key absence is judged before the otherwise-current profile is
            # resolved; recover that profile so the unit can reach its own
            # terminal-loss refusal and replacement guard.
            selection, problems = cloud_profile_contract.profile_for_settings(
                cfg, state.settings, route="reextract", purpose="backlog", provider=provider)
            if problems or selection is None \
                    or cloud_profile_contract.selection_contract(selection) != dict(pin["backlog"]):
                return None
        return pin, selection
    if any(contract != pin for contract in started):
        return None
    return pin, state.selection


def _prefilter_enabled() -> bool:
    """config.json extract.prefilter, else the legacy MCS_EXTRACT_PREFILTER, else on."""
    ext = load_config().get("extract")
    if isinstance(ext, dict) and type(ext.get("prefilter")) is bool:
        return ext["prefilter"]
    return os.environ.get("MCS_EXTRACT_PREFILTER", "on") \
        not in ("0", "off", "false")


def _low_signal(body: str, hints: dict | None) -> bool:
    """Recognize only complete greetings or the requested standalone thanks."""
    if (not isinstance(body, str) or not isinstance(hints, dict) or len(hints) > 1
            or clinical_allergies.cue_spans(body)):
        return False
    return _GREETING_RE.fullmatch(body) is not None or body.strip() == "ありがとうございます。"


def _prefilter_evidence_absent(db, r) -> bool:
    # Metadata cannot prove that old, foreign-context or damaged recovery rows are unrelated.
    return (db.execute("SELECT 1 FROM artifacts WHERE kind='extract_llm_chunk' "
                       "AND message_id=? LIMIT 1", (r["message_id"],)).fetchone() is None
            and not cloud_request_guard.owns_request(db, route="reextract",
                project_id=r["project_id"], message_id=r["message_id"]))


def _settle_prefiltered(ledger, r, *, hints=None):
    """Adopt an empty candidate only under the runner's real claim and atomic gates."""
    if (not isinstance(r, dict) or "_prefilter_prior" not in r
            or r.get("parent_id") is not None
            or r.get("_resume_refused") or r.get("_checkpoint_conflict")):
        return "declined"
    hints = _rule_hints(r) if hints is None else hints
    if not _low_signal(r["body_text"], hints):
        return "declined"

    def prepare_write():
        def prior_current():
            prior = _prior_extract(ledger.db, r)
            return (_prior_identity(prior) if prior is not None else None) == r["_prefilter_prior"]
        if not prior_current():
            raise _CheckpointChanged()
        _ensure_v1(ledger, r, hints)
        if not prior_current():
            raise _CheckpointChanged()

    def adopt():
        try:
            return _prefilter_evidence_absent(ledger.db, r)
        except sqlite3.Error:
            return False

    record = {**_hint_coverage(loads_dict(_PREFILTER_CONTENT), hints, r["body_text"]),
              "checked_hint_candidates": 0}
    return _commit_extraction_atomic(
        ledger, r, _PREFILTER_CONTENT, r.get("_context"),
        {"validation": {"items_dropped": 0, "evidence_dropped": 0},
         "completeness_chunks": 1, "completeness": {"0": record}},
        None, {"prefilter": "no_signal"}, (), check_current=True, mark_context=False,
        expected_prior=r.get("_expected_prior"),
        adoption_guard=adopt,
        before_replace_tx=prepare_write)


def _mark_prefiltered(ledger, r) -> bool:
    """Keep the boolean helper API while using the runner's claimed settlement path."""
    return _settle_prefiltered(ledger, r) == "written"


@contextlib.contextmanager
def _v1_write_transaction(db):
    """Reserve a writer transaction, or borrow an existing one via savepoint."""
    if not db.in_transaction:
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield
        return
    db.execute("SAVEPOINT extract_v1_write")
    try:
        yield
    except BaseException:
        try:
            db.execute("ROLLBACK TO extract_v1_write")
            db.execute("RELEASE extract_v1_write")
        except sqlite3.Error:
            pass  # SQLite may already have rolled back the transaction.
        raise
    else:
        db.execute("RELEASE extract_v1_write")


def _ensure_v1(ledger, r, hints) -> None:
    """extract_v1 artifact for this body, written inside the v3 pass —
    v1+v2 work happens simultaneously with v3, keeping instant-analysis
    fields (med_periods etc.) covered even on paths that bypass the
    tick. A current artifact (same hash + rule_version) is left alone;
    a stale one is atomically replaced."""
    if hints is None:
        return
    import extract
    with _v1_write_transaction(ledger.db):
        if not _source_writable(ledger.db, r):
            return
        # Distinguish a real existing current artifact from an INSERT ignored
        # by a trigger; an ignored replacement must never authorize deletion.
        existing = ledger.db.execute(
            "SELECT 1 FROM artifacts a JOIN messages m ON m.message_id=a.message_id "
            "WHERE a.kind='extract_v1' AND m.message_id=? AND m.project_id=? "
            + current_extract_pred() +
            f" AND json_extract({json_or_null('a.meta')},'$.rule_version')=? LIMIT 1",
            (r["message_id"], r["project_id"], extract.RULE_VERSION)).fetchone()
        if existing:
            return
        intervention = extract.intervention_source_payload_tx(ledger.db, r, r["_source_binding"])
        saved_hints = {**hints, "intervention_schedule": intervention} if intervention is not None else hints
        saved_meta = {inference.VERSION_KEY: _INFERENCE_VERSION, "hash": r["content_hash"],
                      "rule_version": extract.RULE_VERSION, "source_binding": r["_source_binding"]}
        if intervention is None:
            saved_meta["intervention_zero"] = 1
        content_json = json.dumps(saved_hints, ensure_ascii=False)
        meta_json = json.dumps(saved_meta, ensure_ascii=False)
        created_at = time.time()
        cur = ledger.db.execute(
            "INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at) "
            "SELECT 'extract_v1',m.project_id,m.message_id,?,'rules-v1',?,? "
            "FROM messages m WHERE m.message_id=? AND m.content_hash=? AND m.project_id=? "
            "AND (m.body_state IS NULL OR m.body_state='full') "
            "AND NOT EXISTS (SELECT 1 FROM artifacts a "
            "WHERE a.kind='extract_v1' AND a.message_id=m.message_id "
            f"{current_extract_pred()} "
            f"AND json_extract({json_or_null('a.meta')},'$.rule_version')=?)",
            (content_json, meta_json, created_at,
             r["message_id"], r["content_hash"], r["project_id"], extract.RULE_VERSION))
        extract.verify_v1_insert_tx(ledger.db, r, cur.lastrowid, cur.rowcount, content_json, meta_json)
        if not _source_writable(ledger.db, r):
            raise RuntimeError("extract_source_changed_during_write")
        _verify_created_artifact_tx(ledger.db, cur.lastrowid, kind='extract_v1',
                                    project_id=r['project_id'], message_id=r['message_id'],
                                    content=content_json, model='rules-v1', meta=meta_json, created_at=created_at)
        if cur.rowcount:
            old_ids = [row[0] for row in ledger.db.execute(
                "SELECT artifact_id FROM artifacts WHERE kind='extract_v1' AND message_id=? "
                "AND (project_id IS NULL OR project_id=?) AND "
                + inference.current_meta_pred("meta", target=_INFERENCE_VERSION) + " AND artifact_id!=?",
                (r["message_id"], r["project_id"], cur.lastrowid))]
            footprint = inference_dependency_loss.capture_tx(
                ledger.db, r["project_id"], r["message_id"], artifact_ids=old_ids)
            inference_dependency_loss.record_tx(ledger.db, footprint, replacement_id=cur.lastrowid)
            ledger.db.execute(
                "DELETE FROM artifacts WHERE kind='extract_v1' "
                "AND message_id=? AND (project_id IS NULL OR project_id=?) AND "
                + inference.current_meta_pred("meta", target=_INFERENCE_VERSION) + " AND artifact_id!=?",
                (r["message_id"], r["project_id"], cur.lastrowid))
            ledger.bump_inference_analysis_epoch_tx(r["project_id"])
            if not _source_writable(ledger.db, r):
                raise RuntimeError("extract_source_changed_during_write")
            _verify_created_artifact_tx(ledger.db, cur.lastrowid, kind='extract_v1',
                                        project_id=r['project_id'], message_id=r['message_id'],
                                        content=content_json, model='rules-v1', meta=meta_json, created_at=created_at)


_PREPARE_CONTEXT_REASONS = {
    ("load", "pending_context_unverifiable"): "prepare_context_load_unverifiable",
    ("load", "pending_context_superseded"): "prepare_context_load_superseded",
    ("load", "pending_context_reference_changed"): "prepare_context_load_reference_changed",
    ("medication", "medication_reference_input_invalid"): "prepare_context_medication_input_invalid",
    ("medication", "medication_reference_snapshot_invalid"): "prepare_context_medication_snapshot_invalid",
    ("prepare", "context_transaction_owned"): "prepare_context_prepare_transaction_owned",
    ("prepare", "invalid_context_options"): "prepare_context_prepare_options_invalid",
    ("prepare", "context_budget_exceeded"): "prepare_context_prepare_budget_exceeded",
    ("prepare", "context_medication_hints_invalid"): "prepare_context_prepare_medication_invalid",
    ("prepare", "context_source_changed"): "prepare_context_prepare_source_changed",
    ("prepare", "context_snapshot_invalid"): "prepare_context_prepare_snapshot_invalid",
    ("prepare", "context_snapshot_unreadable"): "prepare_context_prepare_snapshot_unreadable",
}


def _prepare_context_rejection(stage, error):
    """Classify only one exact known code at its fixed preparation stage."""
    args = error.args
    if len(args) == 1 and type(args[0]) is str:
        return _PREPARE_CONTEXT_REASONS.get((stage, args[0]), "prepare_context_other")
    return "prepare_context_other"


def _prepare_jobs(ledger, rows, target, prefilter: bool, *, allow_cloud=True,
                  background=False, cloud_only=False, load_checkpoints=True, deadline=None,
                  blocked_reasons=None, blocked_rows=None) -> tuple[list, int, int]:
    """Load contexts/checkpoints on the calling thread; settle prefiltered rows."""
    jobs = []
    skipped = 0
    blocked = 0

    def block(reason):
        nonlocal blocked
        blocked += 1
        if blocked_reasons is not None:
            blocked_reasons[reason] = blocked_reasons.get(reason, 0) + 1
        if blocked_rows is not None:
            blocked_rows.append((dict(r), reason))

    cfg = load_config()
    try:
        rebuilds = local_rebuild.approved_units(ledger.db)
    except sqlite3.Error:
        # Unreadable approvals grant nothing. An approved unit then takes the ordinary path, where
        # its settled-success history makes the resend guard refuse any cloud send.
        rebuilds = {}
    extract_cfg = cfg.get("extract") if isinstance(cfg, dict) else None
    enabled = isinstance(extract_cfg, dict) and extract_cfg.get("patient_state_context") is True
    for r in rows:
        if deadline is not None and time.monotonic() >= deadline:
            block("prepare_deadline")
            continue
        r = dict(r)
        r.pop("_prefilter_prior", None)
        try:
            binding = inference_dependency_loss.source_binding_from_row(r)
            changed = (not isinstance(binding, str) or not binding
                       or r.get('_source_binding', binding) != binding
                       or inference_dependency_loss.source_binding(ledger.db, r['project_id'], r['message_id']) != binding)
        except inference_dependency_loss.UnbindableSource:
            # A stored source value the occurrence digest cannot encode (a BLOB
            # body, an infinite timestamp) has no binding, and none is made up:
            # only this row is set aside for the pass, with no claim written or
            # released, so the refill reaches the rows behind it. A readable
            # value lets a later pass select it again.
            block("prepare_source_unbindable")
            continue
        if changed:
            block("prepare_source_changed")
            continue
        r['_source_binding'] = binding
        r["_target"] = target
        # An approved local rebuild is decided before the superseded and owned paths: it never
        # sets _superseded_local and never returns to cloud, whatever its permit says.
        rebuild_state = None
        if (r["project_id"], r["message_id"]) in rebuilds:
            rebuild_state, unit = local_rebuild.approval(ledger, r["project_id"], r["message_id"],
                                                         approvals=rebuilds)
            if rebuild_state in (local_rebuild.PROOF_CHANGED, local_rebuild.UNVERIFIED):
                r["_local_rebuild_held"] = unit   # the approval the refusal was decided against
                block(rebuild_state)
                continue
            if rebuild_state in local_rebuild.RUNNABLE:
                r["_local_rebuild"] = unit
        # Read-only recognition before any owned/provider state is restored:
        # pending work that is retired-generation (apart from this attempt's
        # own current local checkpoints) becomes an independent
        # current-contract local attempt, whatever its piece count. Its
        # financial guard runs on every exact prompt it sends; paid ownership
        # rows stay untouched and never route this attempt back to cloud.
        superseded = rebuild_state is None and _pending_superseded_scan(ledger.db, r)
        if superseded:
            r["_superseded_local"] = True
        mode = "off" if superseded or rebuild_state is not None else (
            _cloud_mode(ledger, cfg, "reextract", r["project_id"])
            if allow_cloud and _cloud_reextract(ledger, r, background=background) else "off")
        # Ownership is durable and decided before settings: an owned unit
        # stays held unless the config itself declares the retirement —
        # explicit off/dry_run or a verifiable route/project exclusion.
        # A computed 'off' (mode omitted, key unreadable) proves nothing.
        # A superseded row already committed to its local attempt: the old
        # unit's ownership is preserved in place, never restored here.
        reserved = mode == "off" and allow_cloud and not superseded and rebuild_state is None \
            and cloud_request_guard.owns_request(ledger.db, route="reextract",
                                                 project_id=r["project_id"], message_id=r["message_id"])
        loss = cloud_request_guard.terminal_loss_code(cfg, root=HOME) if reserved else None
        if loss is not None:
            r['_terminal_cloud_loss'] = loss
        decision = cloud_request_guard.owned_unit_decision(
            cfg, route="reextract", project_id=r["project_id"], owned=reserved,
            off_reason=loss, progress=True, history=True)
        owned = reserved and decision.keeps_cloud
        if owned:
            # A closed send route retires new sends, never the unit a prior
            # reservation created: rebuild the provider so recovery, the
            # unresolved hold, and send denial all run before local fallback.
            mode = "on"
            r["_cloud_owned"] = True
        if background and mode in ('on', 'shadow'):
            r['_cloud_history_snapshot'] = cloud_policy.history_thread_snapshot(
                ledger.db, r['project_id'], r['message_id'])
            if r['_cloud_history_snapshot'] is None:
                if owned:
                    # The owned unit's history cannot be verified: keep it
                    # unresolved rather than restarting a paid unit locally.
                    block("cloud_source_unverified")
                    continue
                mode = 'off'
        r["_cloud_background"] = background and mode in ("on", "shadow")
        if cloud_only and mode != "on":
            block("prepare_cloud_disabled")
            continue
        r["_cloud_mode"] = mode
        if mode in ("on", "shadow", "dry_run"):
            r["_cloud_config"] = copy.deepcopy(cfg)
            r["_cloud_settings"] = cloud_inference.resolve_cloud_settings(cfg)
            selection, _errors = cloud_profile_contract.resolve_runtime_profile(
                cfg, route="reextract", purpose="backlog", root=HOME, ledger=ledger)
            if selection is not None and mode == "on" and r.get("qc_cloud"):
                pinned = _qc_contract(ledger, cfg, r, selection)
                selection = None if pinned is None else pinned[1]
                if pinned is not None:
                    r["_cloud_pin"] = pinned[0]
            if selection is None:
                block("prepare_profile_unavailable")
                continue
            r["_cloud_selection"] = selection
        if mode == "on":
            r["_provider_contract"] = cloud_inference.cloud_provider_contract(selection=selection)
            if cloud_only:
                r["_required_cloud_contract"] = r["_provider_contract"]
            r["_target"] = (target[0], r["_provider_contract"]["model"])
        qc = _qc_feedback(ledger, r["qc_src"]) if r["qc_src"] else None
        if r["qc_src"] and qc is None:
            continue   # flagged in SQL but the audit is gone or clean
        if r.get("_cloud_pin") is not None and not _qc_attempt_notes_current(ledger.db, r, qc):
            # A newer audit changed the notes its saved paid requests were sent with:
            # nothing more is sent, and the extraction pass ends it (確認候補).
            block("prepare_profile_unavailable")
            continue
        hints = _rule_hints(r)
        prefilter_candidate = (prefilter and not cloud_only and qc is None
            and not r["thin_src"] and not r["human_src"] and rebuild_state is None
            and r.get("parent_id") is None and _low_signal(r["body_text"] or "", hints))
        base = _thread_context(ledger.db, r, budget=600) if enabled else _thread_context(ledger.db, r)
        r['_input_context'] = base
        r['_input_context_budget'] = 600 if enabled else _CTX_TOTAL_MAX
        retry = ledger.db.execute("SELECT meta FROM artifacts WHERE kind=? AND message_id=? "
            "AND " + inference.current_meta_pred("meta", target=_INFERENCE_VERSION) + " "
            "AND json_extract(" + json_or_null("meta") + ",'$.error')=1 "
            "AND json_extract(" + json_or_null("meta") + ",'$.hash')=? ORDER BY artifact_id DESC LIMIT 1",
            (KIND, r["message_id"], r["content_hash"])).fetchone()
        retry_meta = (loads_dict(retry[0]) or {}) if retry else {}
        auto = retry_meta.get("auto_retry")
        attempt = {key: r.get(key) for key in ("qc_src", "human_src", "thin_src")}
        attempt["auto_retry"] = auto if type(auto) is int and auto >= 0 else 0
        stage = "load"
        try:
            # A superseded cohort never resumes its retired frames: the
            # current-contract frame is prepared below (an interrupted attempt
            # gets the same immutable frame back, so its checkpoints resume).
            frame = None if r.get("_superseded_local") else _pending_context_frame(
                ledger.db, r, attempt=attempt, enabled=enabled)
            if frame is None:
                hint_deadline = time.monotonic() + 1.0
                if deadline is not None:
                    hint_deadline = min(hint_deadline, deadline)
                stage = "medication"
                medication_hints = extraction_medications.build(ledger.db, cfg, r["body_text"],
                    private=mode != "on", deadline=hint_deadline)
                stage = "prepare"
                frame_guard = None
                if superseded:
                    # Candidate build -> financial guard -> persist the same
                    # candidate: the guard sees every exact first prompt this
                    # frame will serve, composed by the engine's own builder.
                    def frame_guard(frame_doc):
                        bound = {**r, "_frame": frame_doc}
                        _guard_superseded_request(
                            ledger, cfg, r,
                            extract_llm_engine.first_request_prompts(
                                r["body_text"], context=frame_doc["text"],
                                hints=hints,
                                medication_hints=frame_doc.get("medication_hints"),
                                references=frame_doc.get("refs"), feedback=None,
                                posted_at=r["posted_at"],
                                chunk_size=_saved_chunk_size(ledger.db, bound, frame_doc["text"])),
                            _chunk_context(bound, frame_doc["text"], checkpoint=True))
                frame = extraction_context.prepare(ledger, r, model=r["_target"][1],
                    contract=_context_contract(), attempt=attempt, enabled=enabled, base_context=base,
                    version=EXTRACT_VERSION, medication_hints=medication_hints,
                    compatible_contracts=(() if superseded else
                                          tuple(_context_contracts() - {_context_contract()})),
                    guard=frame_guard)
            r["_frame"] = frame
            if not _medication_reference_current(ledger.db, r, cfg=cfg, deadline=deadline):
                block("prepare_medication_changed")
                continue
        except sqlite3.Error:
            block("prepare_database_unavailable")
            continue
        except cloud_client.CloudError:
            # Only the superseded frame guard raises here; a held financial
            # candidate keeps the row pending under the same reason.
            block("prepare_context_load_superseded" if superseded
                  else "prepare_database_unavailable")
            continue
        except ValueError as error:
            block(_prepare_context_rejection(stage, error))
            continue
        context = r["_context"] = r["_frame"]["text"]
        r.pop("_protected_prior", None)
        r.pop("_expected_prior", None)
        r.pop("_protected_prior_ref", None)
        prior = _prior_extract(ledger.db, r)
        if prefilter_candidate:
            try:
                if _prefilter_evidence_absent(ledger.db, r):
                    r["_prefilter_prior"] = _prior_identity(prior) if prior is not None else None
            except sqlite3.Error:
                block("prepare_database_unavailable")
                continue
        if prior is not None and extract_quality.protected_assertions(loads_dict(prior["content"]), r["body_text"]):
            r["_protected_prior"] = dict(prior)
            r["_expected_prior"] = _prior_identity(prior)
            r["_protected_prior_ref"] = _protected_prior_reference(
                r["_protected_prior"], r.get("_source_binding"))
        saved = {}
        if load_checkpoints:
            r["_chunk_size"] = _saved_chunk_size(ledger.db, r, context)
            r["_splits"], saved = _saved_chunk_state(ledger.db, r, context, chunk_size=r["_chunk_size"])
        jobs.append((r, context, saved, hints, qc))
    return jobs, skipped, blocked


def _plan_units(claimed: list, batch_k: int) -> list:
    """Group claimed rows into ("single", tup) and ("batch", [tup...]) units."""
    units: list = []
    group: list = []
    for tup in claimed:
        _index, r, ctx, saved, _h, qc, _l = tup
        # QC-flagged/thin-retry rows take the single lane — their
        # feedback/repair prompts differ from the shared batch
        # envelope.
        # an approved local rebuild takes the single lane so every dispatch re-proves its permit
        if batch_k >= 2 and r.get("_cloud_mode") != "on" and qc is None and not r["thin_src"] \
                and r.get("_local_rebuild") is None and not r.get("_superseded_local") \
                and ctx is None and not saved \
                and r["_chunk_size"] == _CHUNK_SIZE \
                and len(plan_chunks(r["body_text"], _CHUNK_SIZE)) <= 1:
            group.append(tup)
            if len(group) >= batch_k:
                units.append(("batch", group))
                group = []
        else:
            if group:
                units.append(("batch", group))
                group = []
            units.append(("single", tup))
    if group:
        units.append(("batch", group))
    return units


def _backlog_report(ledger, selected: int, limit: int,
                    settled: int) -> tuple:
    """Return (left, oldest ts, newest ts, estimate) — left is None when
    the selection was full; estimate is the per-process pending count."""
    left = age_min = age_max = None
    estimate_key = _left_estimate_key(ledger)
    estimate = _LEFT_ESTIMATE.get(estimate_key)
    if selected < (limit or 20) or estimate is None \
            or time.monotonic() - estimate["at"] >= _LEFT_ESTIMATE_S:
        # A short selection means the backlog is nearly drained, so the
        # full pending scan is cheap enough to report. A full selection
        # (the resident --all --semantic lane runs limit=1 per job)
        # reports left=None = unknown instead of an O(backlog) scan per
        # job, but refreshes a per-process estimate at most every
        # _LEFT_ESTIMATE_S so a large backlog (a version bump re-pends
        # the corpus) is still visible in the log (M12).
        count, age_min, age_max = ledger.db.execute(
            "SELECT COUNT(*), MIN(m.posted_at_ts), MAX(m.posted_at_ts) "
            f"FROM messages m WHERE {pending_pred(ledger.db)}").fetchone()
        estimate = _LEFT_ESTIMATE[estimate_key] = {
            "at": time.monotonic(), "left": count, "done": 0}
        if selected < (limit or 20):
            left = count
    else:
        estimate["done"] += settled
    return left, age_min, age_max, estimate

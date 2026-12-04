"""外部送信の停止・審査保留と、通知カード・ローカルLLM・意味チェック・抽出の滞留を固定コードで検出する。"""
from __future__ import annotations

import llm_availability
from health_policy import CARD_STALL_S
from extraction_predicates import ELIGIBLE_MESSAGE
from stats_math import finite_number


BACKLOG_STALL_S = 6 * 3600  # untouched due work AND no progress this long
DUE_SLACK_S = 900           # next_try this close counts as due (defer cycles)
LOCAL_LLM_DOWN_S = 3600     # llm_down_for_s at or past this, with due work, alerts


_JEV_BLOCK_KINDS = ("payment_required", "no_api_key", "budget_exceeded",
                    "auth_error")


def jev_block_reason(db) -> str | None:
    """Report the last assessment error until later evidence of Jev recovery.

    Only an assessment can raise the alert. A readable assessment found by
    time therefore bounds the id scan, including any later QC recovery."""
    from semantic_qc import JEV_REQUESTS_POSITIVE_SQL, KIND_JEV_HEALTH_RECOVERY

    row = db.execute(
        "SELECT CASE WHEN kind='semantic_assess' THEN json_extract(meta,'$.error_kind') END "
        "FROM artifacts NOT INDEXED WHERE artifact_id>=("
        "SELECT artifact_id FROM artifacts INDEXED BY idx_artifacts_kind_created "
        "WHERE kind='semantic_assess' AND json_valid(meta) ORDER BY created_at DESC LIMIT 1) "
        "AND kind IN ('semantic_assess','extract_qc',?) AND json_valid(meta) "
        "AND (kind='semantic_assess' OR ((kind=? OR json_extract(meta,'$.qc')='done') "
        f"AND {JEV_REQUESTS_POSITIVE_SQL})) ORDER BY artifact_id DESC LIMIT 1",
        (KIND_JEV_HEALTH_RECOVERY, KIND_JEV_HEALTH_RECOVERY)).fetchone()
    kind = row[0] if row else None
    return kind if kind in _JEV_BLOCK_KINDS else None


def _cloud_would_send(settings) -> bool:
    """A sending mode with at least one route and one patient in scope."""
    return (settings["mode"] in ("on", "shadow") and bool(settings["routes"])
            and (settings["project_ids"] is None
                 or bool(set(settings["project_ids"]) - set(settings["exclude_project_ids"]))))


# external_transfer.status() without a record: the review allows every service
_REVIEW_ALLOWS_ALL = {"state": "not_required", "auto_enable": True}


def _jev_would_run(cfg) -> bool:
    """Jev's settings as approval would apply them: a valid mode other than off with a patient in scope.

    Only called while the review holds Jev, and a hold of an omitted mode
    implies a present key, so the key counts as present."""
    import semantic_policy
    settings, errors = semantic_policy.semantic_config(
        cfg, key_present=True, transfer_status=lambda: _REVIEW_ALLOWS_ALL)
    return not errors and settings["mode"] != "off" and settings["project_ids"] != []


def transfer_review_holds(cfg) -> list:
    """Fixed reasons for external sends the facility review record withholds (external_transfer).

    An unreadable record withholds every service, so it is one reason whatever
    is configured. Otherwise a cloud provider or Jev that the recorded review
    does not name is reported when its valid configuration would send with a
    patient in scope once approved; without a record nothing is withheld. An
    explicit mode is reported whether or not its key is present, while an
    omitted mode is held only with a key. A missing key is not a reason here:
    cloud_stop_reason and the Jev block reasons report it once the review
    allows the send."""
    import cloud_policy
    import external_transfer
    import semantic_policy
    if external_transfer.status()["state"] == "unreadable":
        return ["external_transfer_unreadable"]
    if not cfg:
        return []   # an unreadable config keeps every external route off
    reasons = []
    _, errors, held = cloud_policy.resolve_selection(cfg)
    # an omitted mode is held only with a key, and an explicit mode ignores
    # key_present, so this is the configuration as approval would apply it
    if held and not errors and _cloud_would_send(cloud_policy.cloud_config(cfg, key_present=True)[0]):
        reasons.append("cloud_llm_provider_not_approved")
    if semantic_policy.runtime_review_held(cfg) and _jev_would_run(cfg):
        reasons.append("semantic_jev_provider_not_approved")
    return reasons


def cloud_route_state(db, cfg) -> str | None:
    """Classify the cloud route from the configuration and its durable stop, without probing it.

    ``"config_invalid"`` and ``"off"`` never send (a config error fails closed), ``"paused"`` is a
    human stop, a fixed stop reason is an unintended stop, and None is a route free to send."""
    from types import SimpleNamespace
    import cloud_policy
    # an unreadable config ({}) keeps the route off (cloud_inference.resolve_cloud_settings)
    settings, errors = cloud_policy.resolve_settings(cfg) if cfg else cloud_policy.cloud_config({})
    if errors:
        return "config_invalid"
    if not _cloud_would_send(settings):
        return "off"
    key_present = bool(cloud_policy.provider_key(settings["provider"]))
    reason = cloud_policy.global_block_reason(SimpleNamespace(db=db), model=settings["model"])
    if reason == "paused":
        # a human stop is intended; the stop a database restore left needs a human
        return "restore_paused" if cloud_policy.restore_paused(db) else "paused"
    if not key_present:
        return "no_api_key"
    if reason is None:
        return None
    return (reason if reason in ("auth_error", "payment_required", "pricing_unverified", "account_suspected")
            else "circuit_open")


def cloud_stop_reason(db, cfg) -> str | None:
    """Observe a configured provider's durable stop without probing it or reading source bodies."""
    state = cloud_route_state(db, cfg)
    return None if state in ("config_invalid", "off", "paused") else state


def backlog_stalls(db, cfg, now: float, *, carried_since, marks: dict | None = None,
                   observation: dict | None = None, checkpoint=None) -> list:
    """Degraded reasons for work that silently stopped moving. Each
    check is gated on its feature being enabled and needs BOTH old
    waiting work and no completion inside the window, so a large but
    draining backlog (or an idle system) never trips it.
    - external sends the facility review withholds, and an unreadable
      review record (transfer_review_holds): nothing else would say that
      a configured provider or Jev is not being used.
    - card_delivery_stalled: a queued render on the active interactive
      transport not picked up for CARD_STALL_S (worker down/denied).
    - local_llm_down: local-model work (semantic jobs or pending legacy
      extraction) is due while the LLM lane's own health record says the
      local LLM has been down for LOCAL_LLM_DOWN_S (deferred jobs never
      fail, so nothing else would say so).
    - semantic_backlog_stalled: semantic mode on, no semantic job done
      for BACKLOG_STALL_S while due jobs existed throughout that window
      (tracked across health writes, independent of updated_at: a
      drainer that only defers keeps refreshing updated_at), or a due
      pending job untouched for BACKLOG_STALL_S.
    ``marks`` receives the episode start times carried in health.json;
    ``carried_since(key, active, now)`` reads them back (health_report owns that file).
    - extract_backlog_stalled: legacy extraction admitting (fact_source
      legacy), an eligible message without a v4 result stored
      BACKLOG_STALL_S ago with no extract_llm artifact at all, and no
      extract_llm artifact written since. Any attempt (errored, poison,
      older body) counts as started, so permanent failures surfaced
      elsewhere never pin this on."""
    import notify_scope
    import notify_spool
    import semantic_policy
    from extraction_predicates import current_v4_id

    def _phase(name):
        # Phase transitions double as observation checkpoints: non-SQL work
        # (file scans, worker diagnosis) never reaches the SQLite progress
        # handler, so this is the only bound that can stop it.
        if checkpoint is not None:
            checkpoint()
        if observation is not None:
            observation["phase"] = name

    reasons = []
    _phase("cloud_policy")
    cloud_reason = cloud_stop_reason(db, cfg)
    if cloud_reason:
        reasons.append(f"cloud_llm_{cloud_reason}")
    _phase("transfer_review")
    reasons.extend(transfer_review_holds(cfg))
    if notify_scope.interactive_enabled(cfg):
        import card_worker_status
        transport = notify_scope.active_transport(cfg)
        _phase("card_queue_oldest")
        oldest = db.execute(
            "SELECT MIN(created_at) FROM notification_renders "
            "WHERE state='queued' AND transport=?",
            (transport,)).fetchone()[0]
        # Progress reads only matter once a queued render is old; a recent
        # whole-render delivery already proves the transport is moving, so
        # the per-part JOIN is skipped in that case.
        if oldest is not None and now - oldest > CARD_STALL_S:
            _phase("card_render_progress")
            progress = db.execute(
                "SELECT MAX(updated_at) FROM notification_renders "
                "WHERE state='delivered' AND transport=?",
                (transport,)).fetchone()[0]
            if progress is not None and progress <= now and now - progress <= CARD_STALL_S:
                latest_progress = progress
            else:
                _phase("card_part_progress")
                part_progress = db.execute(
                    "SELECT MAX(p.updated_at) FROM notification_render_parts p "
                    "JOIN notification_renders r ON r.delivery_id=p.delivery_id "
                    "WHERE p.state='delivered' AND r.transport=?",
                    (transport,)).fetchone()[0]
                latest_progress = max((v for v in (progress, part_progress)
                                       if v is not None and v <= now), default=None)
            if latest_progress is None or now - latest_progress > CARD_STALL_S:
                reasons.append("card_delivery_stalled")
                worker = card_worker_status.diagnose(notify_spool.data_root(db), cfg)
                if worker["state"] in ("unknown", "disabled"):
                    reasons.append(worker["reason"])
        _phase("card_worker_restart")
        if ("worker_restart_required" not in reasons
                and card_worker_status.restart_overdue(notify_spool.data_root(db), cfg, now)):
            reasons.append("worker_restart_required")
        _phase("card_restore_holds")
        if db.execute("SELECT 1 FROM notification_restore_holds "
                      "WHERE released_at IS NULL LIMIT 1").fetchone():
            reasons.append("restore_delivery_held")
    marks = {} if marks is None else marks
    window = now - BACKLOG_STALL_S
    scfg, errors = semantic_policy.runtime_config(cfg)

    def llm_due() -> bool:
        """Work that needs the local model is waiting: due semantic jobs
        (a reader of their results enabled) or legacy extraction pending (fact_source not
        canonical — the default semantic-off install has no fetch_jobs
        for it). extract_qc is Jev-only and never counts. Evaluated
        lazily: the legacy probe walks eligible messages."""
        # due "now or within the slack": a deferring drainer keeps pushing
        # next_try a minute ahead, which must still read as waiting work
        _phase("llm_due_semantic")
        if not errors and semantic_policy.primary_verdicts_consumed(scfg) and db.execute(
                "SELECT 1 FROM fetch_jobs WHERE kind='semantic' "
                "AND state='pending' AND next_try<=? LIMIT 1",
                (now + DUE_SLACK_S,)).fetchone() is not None:
            return True
        if errors or scfg["fact_source"] == "canonical":
            return False
        # extract_llm's own pending predicate, minus exhausted rows
        import extract_llm
        import upgrade_scope
        _phase("llm_due_extract")
        scope = upgrade_scope.resolve(cfg)
        if scope.error:
            raise ValueError("extract_upgrade_scope_unverified")
        scope_sql = upgrade_scope.selection_sql(scope, "llm")
        return db.execute(
            f"SELECT 1 FROM messages m WHERE {extract_llm.pending_pred(db)} "
            "AND COALESCE((SELECT MAX(COALESCE(json_extract(e.meta,"
            f"'$.attempts'),0)) {extract_llm._ERROR_ROWS_SQL}), 0) < 5 "
            + scope_sql + " LIMIT 1").fetchone() is not None

    # the LLM lane's own health record (llm_health.json): None means
    # unknown or healthy and never alerts
    _phase("llm_lane_record")
    try:
        seconds = llm_availability.llm_down_for_s(db, now=now)
    except Exception:
        seconds = None
    marks["llm_down_since"] = None   # kept in health.json for older readers
    if (finite_number(seconds) and seconds >= LOCAL_LLM_DOWN_S
            and llm_due()):
        reasons.append("local_llm_down")
    if errors:
        return reasons   # reported as stage errors; admission is closed
    _phase("jev_block")
    blocked = jev_block_reason(db) if scfg["mode"] != "off" else None
    if blocked:
        # the cause is known and external — name it. A live drainer keeps
        # touching due jobs while it waits, so the generic stall below
        # still only fires when the drainer itself stopped.
        reasons.append(f"semantic_jev_{blocked}")
    # Semantic jobs nobody reads stay queued unrun: they are not a stalled backlog.
    sem_on = semantic_policy.primary_verdicts_consumed(scfg)
    _phase("semantic_backlog")
    due = sem_on and db.execute(
        "SELECT 1 FROM fetch_jobs WHERE kind='semantic' "
        "AND state='pending' AND next_try<=? LIMIT 1",
        (now + DUE_SLACK_S,)).fetchone() is not None
    due_since = carried_since("semantic_due_since", due, now)
    marks["semantic_due_since"] = due_since
    if due and not db.execute(
            "SELECT 1 FROM fetch_jobs WHERE kind='semantic' "
            "AND state='done' AND updated_at>=? LIMIT 1",
            (window,)).fetchone() and (
            (due_since is not None and due_since < window)
            or db.execute(
                "SELECT 1 FROM fetch_jobs WHERE kind='semantic' "
                "AND state='pending' AND next_try<=? AND updated_at<? LIMIT 1",
                (now, window)).fetchone()):
        reasons.append("semantic_backlog_stalled")
    if scfg["fact_source"] != "canonical":
        _phase("extract_backlog")
        newest = db.execute(
            "SELECT created_at FROM artifacts WHERE kind='extract_llm' "
            "ORDER BY artifact_id DESC LIMIT 1").fetchone()
        if (newest is None or (newest[0] or 0) < window) and db.execute(
                f"SELECT 1 FROM messages m WHERE {ELIGIBLE_MESSAGE} "
                "AND m.first_seen < ? AND NOT EXISTS(SELECT 1 FROM artifacts a "
                "  WHERE a.kind='extract_llm' AND a.message_id=m.message_id) "
                f"AND {current_v4_id()} IS NULL LIMIT 1",
                (window,)).fetchone():
            reasons.append("extract_backlog_stalled")
    return reasons

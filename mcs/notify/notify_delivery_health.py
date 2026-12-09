"""通知の未送信理由・未完了パート・配達状況の健全性を集計する。"""
from __future__ import annotations

import json
import math
import time
from notify_card_state import PARTS_IN_FLIGHT_SQL
from notify_values import finite_time
from mcs_util import valid_hash
from notify_scope import SUPPORTED_TRANSPORTS, retired_transports, scope_fields, stored_scope
from notify_body_coverage import _LENGTH_ERRORS, _body_delivery_coverage, _discord_group_covered


RESEAT_REASONS = frozenset({
    "notice_render_live", "notice_interactive_off", "notice_digest_unset",
    "notice_superseded", "notice_render_issued", "alert_outcome_pending",
    "alert_render_live", "alert_render_issued", "signals_off_sealed",
    "signals_interactive_off", "intent_cards_unsettled", "intent_cards_issued"})


_ATTENTION_REASONS = frozenset({
    "alert_outcome_pending", "intent_card_delivery_unknown",
    "card_parts_unknown", "unknown"})


PENDING_ATTENTION_S = 6 * 3600


OUTBOX_PENDING_WHERE = (
    "state IN ('pending','failed') AND next_try IS NOT NULL "
    # IS keeps the exclusion two-valued: a signal without digest:1 (missing,
    # null, false, malformed) is counted, never dropped by NOT(NULL)
    "AND NOT (kind='signal' AND attempts IS 0 AND next_try>? AND CASE WHEN "
    "json_valid(payload) THEN json_extract(payload,'$.digest') END IS 1)")


_CODE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")


def _code(value) -> str | None:
    return value if (isinstance(value, str) and 0 < len(value) <= 64
                     and set(value) <= _CODE_CHARS) else None


def _pending_reason(progress_raw, updated_at, delivery_unknown: bool,
                    parts: int = 0) -> str:
    """Why one pending row waits. Current card state first: an intent card
    whose delivery is unknown, or a delivered render with an unknown part
    (``parts`` 2; 1 = parts still in flight, see _parts_in_flight). Then a
    structured hold (a thread hold is cleared once its thread is bound),
    then pending parts, then the row's last recorded wait.
    A wait written before the row's latest update is stale; no record is
    unrecorded; an unreadable progress is unknown."""
    try:
        progress = json.loads(progress_raw) if progress_raw else {}
    except (ValueError, TypeError, RecursionError):
        return "unknown"
    if not isinstance(progress, dict) or "invalid_progress" in progress:
        return "unknown"
    if delivery_unknown:
        return "intent_card_delivery_unknown"
    if parts >= 2:
        return "card_parts_unknown"
    wait = _wait_reason(progress.get("wait"), updated_at)
    if "hold_reason" in progress:
        code = _code(progress["hold_reason"])
        return f"hold_reason:{code}" if code else "unknown"
    # a resolved hold is removed where the thread is bound (_clear_thread_hold)
    if "thread_hold" in progress:
        code = _code(progress["thread_hold"])
        return f"thread_hold:{code}" if code else "unknown"
    if parts:
        return "card_parts_pending"
    return wait


def _wait_reason(wait, updated_at) -> str:
    if wait is None:
        return "unrecorded"
    reason = wait.get("reason") if isinstance(wait, dict) else None
    if not isinstance(reason, str) or reason not in RESEAT_REASONS:
        return "unknown"
    at, row_at = finite_time(wait.get("at")), finite_time(updated_at)
    if at is None or row_at is None:
        return "unknown"
    # json renders the double with 15 significant digits
    return reason if abs(at - row_at) < 1e-3 else "stale"


def pending_breakdown(db, now: float, *, checkpoint=lambda: None) -> dict:
    """Pending deliveries in health's population, by why each waits.
    ``total`` always equals the population count; every row lands in
    exactly one reason, so the reasons add up to it."""
    # one statement: the population and each row's unknown-delivery flag
    # come from the same read, streamed rather than loaded whole
    checkpoint()
    rows = db.execute(
        "SELECT o.created_at,o.updated_at,o.progress,EXISTS("
        "  SELECT 1 FROM notification_intent_cards ic "
        "  JOIN notification_cards c ON c.card_id=ic.card_id "
        "  WHERE ic.event_id=o.event_id AND ic.state='pending' "
        "    AND c.delivery_state='delivery_unknown'),"
        # the parts gate as an update's admission applies it (every delivered render of a
        # card bound for update, _card_parts_in_flight), and as before the latest render's
        " (SELECT MAX(CASE WHEN p.state='unknown' THEN 2 ELSE 1 END) "
        "  FROM notification_intent_cards ic "
        "  JOIN notification_cards c ON c.card_id=ic.card_id "
        "  JOIN notification_renders r ON r.card_id=ic.card_id "
        "  JOIN notification_render_parts p ON p.delivery_id=r.delivery_id "
        "  WHERE ic.event_id=o.event_id AND ic.state='pending' AND r.state='delivered' "
        "    AND ((c.delivery_state!='revoked' AND c.message_id IS NOT NULL) "
        "      OR r.render_rev=(SELECT MAX(render_rev) FROM notification_renders WHERE card_id=ic.card_id)) "
        f"    AND {PARTS_IN_FLIGHT_SQL}), "
        " (SELECT json_extract(c.ui_state,'$.history_latest.phase') FROM notification_intent_cards i "
        "  JOIN notification_cards c ON c.card_id=i.card_id WHERE i.event_id=o.event_id "
        "  AND i.state='pending' AND c.kind='patient_history' AND c.delivery_state='delivered' "
        "  AND json_valid(c.ui_state) AND NOT EXISTS(SELECT 1 FROM notification_renders r "
        "  WHERE r.card_id=c.card_id AND r.state IN ('queued','sending','unknown','held')) LIMIT 1) "
        f"FROM notify_outbox o WHERE {OUTBOX_PENDING_WHERE}", (now,))
    total = 0
    by_reason: dict = {}
    oldest = None
    attention = 0
    for created_at, updated_at, progress, delivery_unknown, parts, history_phase in rows:
        checkpoint()
        total += 1
        reason = _pending_reason(progress, updated_at, bool(delivery_unknown),
                                 parts if isinstance(parts, int) else 0)
        if reason in ("unrecorded", "stale", "intent_cards_issued", "intent_cards_unsettled") and history_phase in ("capturing", "analyzing"):
            reason = "initial_history_" + ("capture" if history_phase == "capturing" else "analysis")
        processing = reason in ("initial_history_capture", "initial_history_analysis")
        created = finite_time(created_at)
        age = max(0.0, now - created) if created is not None else None
        slot = by_reason.setdefault(reason, {"count": 0, "oldest_age_s": None})
        slot["count"] += 1
        if age is not None:
            slot["oldest_age_s"] = max(slot["oldest_age_s"] or 0.0, age)
            if not processing:
                oldest = max(oldest or 0.0, age)
        if (reason in _ATTENTION_REASONS or reason.startswith("hold_reason:")
                or (not processing and age is not None and age >= PENDING_ATTENTION_S)):
            attention += 1
    checkpoint()
    return {"total": total, "oldest_age_s": oldest,
            "by_reason": by_reason, "attention": attention}


def _incomplete_part_rows(db, cfg=None, *, delivery_ids=None, proof_state=None):
    """Read unfinished parts after applying the shared delivery proofs."""
    retired = retired_transports(cfg)
    live = (f" AND r.transport NOT IN ({','.join('?' * len(retired))})"
            if retired else "")
    # Match delivery_scope's nonblank string fields, including str.strip's
    # Unicode whitespace. Unused guild/team columns may still be NULL.
    whitespace = (' \t\n\r\v\f\x1c\x1d\x1e\x1f\x85\xa0\u1680'
                  '\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a'
                  '\u2028\u2029\u202f\u205f\u3000')
    proof_scope = ' OR '.join(
        f"(r.transport='{transport}' AND " + ' AND '.join(
            f"(typeof(r.{field})='text' AND length(trim(r.{field},?))>0)"
            for field in scope_fields(transport)) + ')'
        for transport in SUPPORTED_TRANSPORTS)
    proof_params = tuple(whitespace for transport in SUPPORTED_TRANSPORTS
                         for _ in scope_fields(transport))
    selected = (f" AND r.delivery_id IN ({','.join('?' * len(delivery_ids))})"
                if delivery_ids is not None else "")
    if delivery_ids is not None and not delivery_ids:
        return
    rows = db.execute(
        "SELECT p.delivery_id,p.part_id,p.state,p.kind,p.error_code,r.card_id,r.transport,"
        "COALESCE(p.updated_at,r.created_at) oldest,"
        "EXISTS(SELECT 1 FROM notification_renders newer "
        "WHERE newer.card_id=r.card_id AND newer.render_rev>r.render_rev "
        "AND newer.state='delivered') superseded "
        "FROM notification_render_parts p "
        "JOIN notification_renders r USING(delivery_id) "
        # Card-less notices (digest, urgent re-checks) also seal overflow parts.
        "LEFT JOIN notification_cards c USING(card_id) "
        "WHERE r.state='delivered' AND (r.card_id IS NULL OR (c.revoked_at IS NULL "
        "AND c.delivery_state NOT IN ('revoked','message_deleted'))) "
        "AND p.kind!='card' AND p.state IN ('pending','unknown','not_sent','held') "
        # c.card_id (=r.card_id) defers this proof until revoked/deleted cards are filtered out.
        "AND NOT EXISTS (SELECT 1 FROM notification_renders done "
        " JOIN notification_render_parts sent ON sent.delivery_id=done.delivery_id "
        " WHERE done.card_id=c.card_id AND done.render_rev>r.render_rev "
        " AND done.state='delivered' AND done.transport IS r.transport "
        f" AND ({proof_scope}) "
        " AND done.profile IS r.profile AND done.application_id IS r.application_id "
        " AND done.guild_id IS r.guild_id AND done.team_id IS r.team_id "
        " AND done.channel_id IS r.channel_id AND sent.kind=p.kind "
        " AND sent.state='delivered' AND typeof(sent.remote_id)='text' AND sent.remote_id!='' "
        " AND ((typeof(p.payload_sha256)='text' AND length(p.payload_sha256)=64 "
        "       AND p.payload_sha256 NOT GLOB '*[^0-9a-f]*' "
        "       AND sent.payload_sha256=p.payload_sha256) "
        # Unavailable sources have no file hash. A later receipt for that exact
        # attachment can prove its failure caption or subsequently available file.
        "   OR (p.kind='attachment_part' AND p.payload_sha256 IS NULL "
        "       AND (p.error_code IS 'attachment_unavailable' OR EXISTS ("
        "         SELECT 1 FROM json_each(CASE WHEN json_valid(r.spec_json) "
        "           THEN r.spec_json ELSE '{}' END,'$.parts.manifest') m "
        "         WHERE json_extract(CASE WHEN m.type='object' THEN m.value END,'$.part_id')=p.part_id "
        "           AND json_type(CASE WHEN m.type='object' THEN m.value END,'$.attachment_id')='integer' "
        "           AND json_extract(CASE WHEN m.type='object' THEN m.value END,'$.attachment_id')=p.attachment_id "
        "           AND json_type(CASE WHEN m.type='object' THEN m.value END,'$.unavailable')='true')))) "
        # Body ordinals can move between renders; the source-bound name and
        # content hash must agree, while attachment IDs identify their source.
        " AND ((p.kind='body_part' AND p.name IS NOT NULL AND p.name!='' AND sent.name=p.name) "
        "   OR (p.kind='attachment_part' AND p.attachment_id>0 AND sent.attachment_id=p.attachment_id) "
        "   OR (p.kind='thread' AND sent.part_id=p.part_id)))" + live + selected,
        proof_params + retired + tuple(delivery_ids or ()))
    checked, covered, cache = proof_state if proof_state is not None else (set(), set(), {})
    for row in rows:
        if row['kind'] == 'file_group' and row['transport'] == 'discord' and _discord_group_covered(db, row):
            continue
        if row['kind'] == 'body_part' and row['state'] == 'not_sent' and row['error_code'] in _LENGTH_ERRORS:
            if row['card_id'] not in checked:
                for later in db.execute("SELECT * FROM notification_renders WHERE card_id=? "
                                        "AND transport='slack' AND op='update' AND state='delivered' "
                                        "AND spec_json IS NOT NULL", (row['card_id'],)).fetchall():
                    covered.update(_body_delivery_coverage(db, later, cache)[1])
                checked.add(row['card_id'])
            if (row['delivery_id'], row['part_id']) in covered:
                continue
        yield row


def unresolved_length_deliveries(db, delivery_ids, *, proof_state=None) -> set:
    """Retain sealed Slack bodies until the same delivery proofs resolve their rejection."""
    return {row['delivery_id'] for row in _incomplete_part_rows(db, delivery_ids=delivery_ids, proof_state=proof_state)
            if row['card_id'] is not None and row['transport'] == 'slack' and row['kind'] == 'body_part'
            and row['state'] == 'not_sent' and row['error_code'] in _LENGTH_ERRORS}


def _tracked_incomplete_part_rows(db, cfg=None, observation=None,
                                  checkpoint=None):
    """Yield (row, acknowledged) for unfinished parts; acknowledged rows are closed tracking.

    ``observation["phase"]`` records the operation active when a stop is detected.
    """
    import notify_tracking_ack
    if observation is not None:
        observation["phase"] = "receipt_targets"
    index = notify_tracking_ack.receipt_targets(db)
    if checkpoint is not None:
        checkpoint()
    if observation is not None:
        observation["phase"] = "part_rows"
    proof_state = (set(), set(), {})
    for row in _incomplete_part_rows(db, cfg, proof_state=proof_state):
        if observation is not None:
            observation["phase"] = "acknowledged"
        yield row, notify_tracking_ack.acknowledged(db, row, index, cfg=cfg)
        if observation is not None:
            observation["phase"] = "part_rows"


def active_incomplete_part_rows(db, cfg=None):
    """Yield the unfinished parts the health alert counts as active, read-only."""
    for row, acknowledged in _tracked_incomplete_part_rows(db, cfg):
        if not acknowledged:
            yield row


def incomplete_parts_health(db, now: float, cfg=None, *, active_rows=None,
                            observation=None, checkpoint=None) -> dict:
    """Read unfinished parts, excluding only matching later delivery evidence.

    ``active_rows``, when a list, receives each active row this same pass
    counted, so a follow-up diagnostic needs no second tracking-ack proof.
    ``observation["phase"]`` records the operation active when a stop is
    detected (``receipt_targets``, ``part_rows``, ``acknowledged``,
    ``unknown_count``)."""
    states = dict.fromkeys(('pending', 'unknown', 'not_sent', 'held'), 0)
    by_plan = {"current": 0, "superseded": 0}
    active_states = dict(states)
    active_plans = dict(by_plan)
    cards, oldest, active_cards, active_oldest, closed = set(), None, set(), None, 0
    for row, acknowledged in _tracked_incomplete_part_rows(
            db, cfg, observation=observation, checkpoint=checkpoint):
        states[row['state']] += 1
        by_plan["superseded" if row['superseded'] else "current"] += 1
        if row['card_id'] is not None:
            cards.add(row['card_id'])
        at = finite_time(row['oldest'])
        if at is not None:
            oldest = min(oldest, at) if oldest is not None else at
        if acknowledged:
            closed += 1
            continue
        if active_rows is not None:
            active_rows.append(row)
        active_states[row['state']] += 1
        active_plans["superseded" if row['superseded'] else "current"] += 1
        if row['card_id'] is not None:
            active_cards.add(row['card_id'])
        if at is not None:
            active_oldest = min(active_oldest, at) if active_oldest is not None else at
    if checkpoint is not None:
        checkpoint()
    if observation is not None:
        observation["phase"] = "unknown_count"
    unknown = db.execute("SELECT COUNT(*) FROM notification_render_parts "
                         "WHERE kind!='card' AND state='unknown'").fetchone()[0]
    return {"active_total": sum(active_states.values()), "active_cards": len(active_cards),
            "acknowledged_unresolved_total": closed, "unknown_parts_total": unknown,
            "active_by_state": active_states, "active_by_plan": active_plans,
            "active_oldest_age_s": max(0.0, now - active_oldest) if active_oldest is not None else None,
            "total": sum(states.values()), "cards": len(cards),
            "by_state": states, "by_plan": by_plan,
            "oldest_age_s": max(0.0, now - oldest) if oldest is not None else None,
            "observed_at": now}


def layout_migration_counts(db) -> list:
    """Read-only counts of retained layouts and cards blocked by unknown parts."""
    return [dict(row) for row in db.execute("""
        WITH unknown_cards AS (
            SELECT DISTINCT r.card_id
            FROM notification_render_parts p
            JOIN notification_renders r USING(delivery_id)
            WHERE p.state='unknown'
        )
        SELECT c.transport,c.layout,c.delivery_state,COUNT(*) AS cards,
               SUM(CASE WHEN u.card_id IS NOT NULL THEN 1 ELSE 0 END) AS unknown_parts
        FROM notification_cards c LEFT JOIN unknown_cards u ON u.card_id=c.card_id
        GROUP BY c.transport,c.layout,c.delivery_state
        ORDER BY c.transport,c.layout,c.delivery_state""")]


def _delivery_latency(db, retired, now):
    """Sample root ingestion to the card's first delivered render, never later updates, arrival or reading."""
    from stats_math import finite_number, percentile
    from notify_render import source_fingerprint
    live = f" AND r.transport NOT IN ({','.join('?' * len(retired))})" if retired else ""
    samples, excluded, examined = [], {}, 0
    for row in db.execute(
            "SELECT c.*,r.delivery_id,r.render_rev rendered_rev,r.created_at render_created_at,"
            "m.first_seen,v.card_id manifest_card_id,v.render_rev manifest_rev,"
            "v.shown,v.invalidated FROM notification_renders r "
            "JOIN notification_cards c ON c.card_id=r.card_id "
            "LEFT JOIN messages m ON m.message_id=c.root_message_id AND m.project_id=c.project_id "
            "LEFT JOIN notification_view_manifests v ON v.manifest_id=r.manifest_id "
            "WHERE r.op IN ('create','update') AND r.state='delivered' AND r.parts_state='complete' "
            # Later updates (extraction, ack, stamps) would measure response delay, not delivery.
            "AND r.render_rev=(SELECT MIN(early.render_rev) FROM notification_renders early "
            "WHERE early.card_id=r.card_id AND early.op IN ('create','update') AND early.state='delivered') "
            "AND EXISTS(SELECT 1 FROM notification_render_parts p WHERE p.delivery_id=r.delivery_id) "
            "AND NOT EXISTS(SELECT 1 FROM notification_render_parts p WHERE p.delivery_id=r.delivery_id AND p.state!='delivered')"
            + live + " ORDER BY r.updated_at DESC LIMIT 20", retired):
        examined += 1
        reason = None
        shown = None
        if isinstance(row['shown'], str) and len(row['shown']) <= 65536:
            try:
                shown = json.loads(row['shown'])
            except (ValueError, RecursionError):
                pass
        if (row['kind'] != 'thread' or not isinstance(shown, list)
                or not all(type(mid) is int and mid > 0 for mid in shown)
                or row['root_message_id'] not in shown or not valid_hash(row['source_fp'])
                # The first render's manifest predates later generation bumps, so bind it by card and rev.
                or row['manifest_card_id'] != row['card_id'] or row['manifest_rev'] != row['rendered_rev']
                or row['invalidated'] != 0):
            reason = 'source_binding_unverified'
        elif source_fingerprint(db, row) != row['source_fp']:
            reason = 'source_changed'
        else:
            times = [part[0] for part in db.execute(
                "SELECT updated_at FROM notification_render_parts WHERE delivery_id=?", (row['delivery_id'],))]
            first, created = row['first_seen'], row['render_created_at']
            if (not all(finite_number(at) for at in (first, created, *times))
                    or any(at < 0 or at > now for at in (first, created, *times))):
                reason = 'timestamps_unavailable'
            elif first > created or min(times) < created:
                reason = 'timestamps_reversed'
            else:
                samples.append(max(times) - first)
        if reason:
            excluded[reason] = excluded.get(reason, 0) + 1
    return {"status": "recorded" if samples else "unavailable", "observed_at": now,
            "reason": None if samples else 'no_verified_delivery_samples',
            "scope": "latest_20_complete_first_root_thread_renders_nonretired_transport",
            "basis": "root_first_seen_to_first_render_all_parts_receipt_confirmation_not_remote_arrival_or_readership",
            "sample_limit": 20, "examined": examined, "count": len(samples),
            "unavailable_by_reason": excluded,
            "min_s": min(samples) if samples else None, "max_s": max(samples) if samples else None,
            "p50_s": percentile(samples, .5), "p95_s": percentile(samples, .95)}


def _delivery_completion(db, cfg, now, observation=None, *, latency=True):
    """Count latest render delivery evidence, separately from clinical validity or readership."""
    if observation is not None:
        observation["phase"] = "completion_counts"
    retired = retired_transports(cfg)
    live = f" AND r.transport NOT IN ({','.join('?' * len(retired))})" if retired else ""
    row = db.execute(
        "WITH heads AS MATERIALIZED (SELECT card_id,MAX(render_rev) render_rev "
        "FROM notification_renders WHERE card_id IS NOT NULL GROUP BY card_id), "
        "latest AS MATERIALIZED (SELECT r.delivery_id,r.state,r.parts_state FROM heads h "
        "CROSS JOIN notification_renders r ON r.card_id=h.card_id AND r.render_rev=h.render_rev "
        "WHERE r.card_id IS NOT NULL AND r.op IN ('create','update')" + live + "), "
        "parts AS (SELECT p.delivery_id,COUNT(*) n,SUM(p.state!='delivered') unfinished,"
        "SUM(p.state='unknown') unknown FROM latest l CROSS JOIN notification_render_parts p "
        "ON p.delivery_id=l.delivery_id GROUP BY p.delivery_id) "
        "SELECT COUNT(*) total,COALESCE(SUM(l.state='delivered'),0) primary_delivered,"
        "COALESCE(SUM(l.state='delivered' AND l.parts_state='complete' AND p.n>0 "
        "AND p.unfinished=0),0) all_parts_delivered,"
        "COALESCE(SUM(l.state='unknown' OR COALESCE(p.unknown,0)>0),0) unknown,"
        "COALESCE(SUM(l.state='delivered' AND p.n IS NULL),0) parts_unobserved "
        "FROM latest l LEFT JOIN parts p ON p.delivery_id=l.delivery_id", retired).fetchone()
    complete = row['all_parts_delivered']
    sample = {}
    if latency:
        if observation is not None:
            observation["phase"] = "delivery_latency"
        sample["latency"] = _delivery_latency(db, retired, now)
    return {"status": "recorded", "observed_at": now,
            "scope": "latest_create_or_update_render_per_card_nonretired_transport",
            "basis": "stored_delivery_receipts_not_current_clinical_validity_or_readership",
            "total": row['total'], "primary_delivered": row['primary_delivered'],
            "all_parts_delivered": complete,
            "primary_only_delivered": row['primary_delivered'] - complete,
            "unknown": row['unknown'], "incomplete": row['total'] - complete,
            "parts_unobserved": row['parts_unobserved'],
            "reason": "part_plan_unobserved" if row['parts_unobserved'] else None,
            **sample}


def health_cards(db, cfg=None, *, observation=None, latency=False) -> dict:
    """The health.json 'cards' section — counts and ages plus the
    bounded unsettled-attempt worklist an operator resolves via
    ops.card_resolve (ids only, no patient data). Attempts on a retired
    transport (after a notify.interactive switch) are reported only as
    ``retired_unsettled`` and leave the live counts. ``latency=True`` adds
    the delivery-latency sample, which the health report reads separately."""
    now = time.time()
    from notify_recovery_guidance import recovery_guidance
    from notify_recovery import recovery_worklist
    retired = retired_transports(cfg)
    marks = ",".join("?" * len(retired))
    live = f" AND r.transport NOT IN ({marks})" if retired else ""
    if observation is not None:
        observation["phase"] = "card_counts"
    states = {r["delivery_state"]: r["c"] for r in db.execute(
        "SELECT delivery_state,COUNT(*) c FROM notification_cards "
        "GROUP BY delivery_state")}
    if observation is not None:
        observation["phase"] = "pending_age"
    oldest = db.execute(
        "SELECT MIN(created_at) FROM notification_cards "
        "WHERE delivery_state='pending'").fetchone()[0]
    if observation is not None:
        observation["phase"] = "queued_renders"
    queued = db.execute(
        "SELECT COUNT(*) FROM notification_renders WHERE state='queued'"
    ).fetchone()[0]
    if observation is not None:
        observation["phase"] = "attempt_counts"
    unsettled = db.execute(
        "SELECT COUNT(*) c,MIN(a.created_at) o FROM "
        "notification_delivery_attempts a "
        "JOIN notification_renders r ON r.delivery_id=a.delivery_id "
        "WHERE a.state IN ('granted','unknown')" + live, retired
    ).fetchone()
    if observation is not None:
        observation["phase"] = "retired_attempt_counts"
    retired_unsettled = db.execute(
        "SELECT COUNT(*) FROM notification_delivery_attempts a "
        "JOIN notification_renders r ON r.delivery_id=a.delivery_id "
        f"WHERE a.state IN ('granted','unknown') AND r.transport IN ({marks})",
        retired).fetchone()[0] if retired else 0
    if observation is not None:
        observation["phase"] = "last_delivery"
    last = db.execute(
        "SELECT MAX(updated_at) FROM notification_renders "
        "WHERE state='delivered'").fetchone()[0]
    if observation is not None:
        observation["phase"] = "unknown_renders"
    unknown = db.execute(
        "SELECT COUNT(*) FROM notification_renders WHERE state='unknown'"
    ).fetchone()[0]
    # Unsettled attempts as an actionable list, oldest first — each row
    # carries the exact scope ops.card_resolve validates against, so
    # resolving is: check the remote channel -> submit the approval
    # flow. Never auto-resend: a granted attempt may already be remote.
    if observation is not None:
        observation["phase"] = "unsettled_worklist"
    worklist = db.execute(
        "SELECT a.attempt_id,a.delivery_id,a.state,a.message_id,"
        "a.error_code,a.created_at,r.card_id,r.transport,r.profile,"
        "r.application_id,r.guild_id,r.channel_id,r.team_id "
        "FROM notification_delivery_attempts a "
        "JOIN notification_renders r ON r.delivery_id=a.delivery_id "
        "WHERE a.state IN ('granted','unknown')" + live +
        " ORDER BY a.created_at LIMIT 20", retired).fetchall()
    if observation is not None:
        observation["phase"] = "retired_worklist"
    retired_items = [
        {"attempt_id": w["attempt_id"], "delivery_id": w["delivery_id"],
         "state": w["state"], "transport": w["transport"],
         "age_s": round(now - w["created_at"], 1),
         "resolve_scope": stored_scope(w)}
        for w in db.execute(
            "SELECT a.attempt_id,a.delivery_id,a.state,a.created_at,"
            "r.transport,r.profile,r.application_id,r.guild_id,"
            "r.channel_id,r.team_id FROM notification_delivery_attempts a "
            "JOIN notification_renders r ON r.delivery_id=a.delivery_id "
            f"WHERE a.state IN ('granted','unknown') AND r.transport IN ({marks}) "
            "ORDER BY a.created_at LIMIT 20", retired)] if retired else []
    if observation is not None:
        observation["phase"] = "unknown_parts"
    unknown_parts = []
    for row in db.execute(
            "SELECT r.delivery_id,r.card_id,r.transport,r.payload_hash AS manifest_sha256,"
            "p.part_id,p.payload_sha256,p.kind,p.state,p.error_code,"
            "COALESCE(p.attempt_id,(SELECT a.attempt_id FROM notification_delivery_attempts a "
            "WHERE a.delivery_id=r.delivery_id AND p.kind='card' ORDER BY a.created_at DESC LIMIT 1)) attempt_id,"
            "COALESCE(p.updated_at,r.updated_at) observed_at FROM notification_render_parts p "
            "JOIN notification_renders r USING(delivery_id) WHERE p.state='unknown' "
            "ORDER BY p.updated_at LIMIT 20"):
        item = dict(row)
        at = item.pop('observed_at')
        item['age_s'] = (round(max(0, now - at), 1)
                         if type(at) in (int, float) and math.isfinite(at) and 0 <= at <= now else None)
        item['recovery'] = recovery_guidance(item['kind'], item['transport'],
                                              item['error_code'], item['attempt_id'])
        item['error_code'] = item['recovery'].pop('error_code')
        unknown_parts.append(item)
    if observation is not None:
        observation["phase"] = "recovery_worklist"
    recovery_parts = recovery_worklist(db, cfg)
    if observation is not None:
        observation["phase"] = "layout_inventory"
    inventory = layout_migration_counts(db)
    completion = _delivery_completion(db, cfg, now, observation, latency=latency)
    channel_holds = db.execute(
        "SELECT COUNT(DISTINCT p.delivery_id) FROM notification_render_parts p "
        "JOIN notification_renders r ON r.delivery_id=p.delivery_id "
        "WHERE p.state='held' AND p.error_code='channel_external_shared' "
        "AND r.state!='cancelled'" + live, retired).fetchone()[0]
    if observation is not None:
        observation["phase"] = "result_assembly"
    return {
        "pending": states.get("pending", 0),
        "delivered": states.get("delivered", 0),
        "update_failed": states.get("update_failed", 0),
        "delivery_unknown": states.get("delivery_unknown", 0),
        "message_deleted": states.get("message_deleted", 0),
        "revoked": states.get("revoked", 0),
        "oldest_pending_age_s": round(now - oldest, 1) if oldest else 0,
        "layout_inventory": inventory,
        "unknown_parts": unknown_parts,
        "recovery_parts": recovery_parts,
        "operator_holds": {"channel_external_shared": channel_holds},
        "unknown_part_resolution": "カード本体はops.card_resolve、本文・添付はcard_part_planで確認後、人承認付きops.card_part_resolveを使ってください。",
        "completion": completion,
        "renders_queued": queued,
        "renders_unknown": unknown,
        "attempts_unsettled": unsettled["c"],
        "retired_unsettled": retired_unsettled,
        # ids + scope only: still resolvable via ops.card_resolve
        "retired_items": retired_items,
        "oldest_unsettled_age_s": (round(now - unsettled["o"], 1)
                                 if unsettled["o"] else 0),
        "unsettled": [
            {"attempt_id": w["attempt_id"],
             "delivery_id": w["delivery_id"],
             "state": w["state"],
             "card_id": w["card_id"],
             "transport": w["transport"],
             "channel_id": w["channel_id"],
             "message_id": w["message_id"],
             "error_code": w["error_code"],
             "age_s": round(now - w["created_at"], 1),
             "resolve_scope": stored_scope(w)}
            for w in worklist],
        "last_delivered_at": last or 0,
    }

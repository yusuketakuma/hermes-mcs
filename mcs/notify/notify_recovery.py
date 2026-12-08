"""Human-approved notification recovery from sealed identities and delivery evidence.

Recovery owns command receipts, its transaction and post-commit spec publication;
factual settlement is borrowed from transport and never sends. Stored restore
holds and journals constrain operator evidence before any card or part is rebound.
"""
from __future__ import annotations

import json
import math
import time

from mcs_requests import replay_receipt
from mcs_util import canonical, payload_hash, valid_uuid
import notify_cards as cards
import notify_spool
import notify_journal
from notify_card_state import _preflight_unsettled_parts, _unstarted_cancelled_renders, latest_render
from notify_card_state import latest_render as latest_delivery_id  # noqa: F401 - the writer's auto verification reads it here
import notify_part_receipts
import notify_transport_settle
from notify_scope import (card_projects, card_row, render_row, stored_scope,
                          scope_fields, scope_matches, retired_transports,
                          SUPPORTED_TRANSPORTS,
                          RESTORE_BEYOND_JOURNAL_HORIZON as BEYOND_HORIZON)
# The ``name as name`` re-exports below keep a running gateway that still holds
# v1.3.3 code working: its function-level ``import notify_recovery`` reads these
# names from their old home. New code imports the owning module directly.
# Remove them only when upgrade paths that can still execute v1.3.3 code are
# no longer supported; notify_scope._MOVED was removed separately.
from notify_recovery_guidance import RECOVERY_PART_KINDS as RECOVERY_PART_KINDS, UNKNOWN_ATTEMPT_BEYOND_HORIZON as UNKNOWN_ATTEMPT_BEYOND_HORIZON, _DEPENDENCY_ERROR, _DEPENDENCY_PROOF, PREFLIGHT_ERRORS, PREFLIGHT_PROOF, fixed_error_code as fixed_error_code, part_hold_report as part_hold_report, preflight_proof_applies as preflight_proof_applies, recovery_guidance as recovery_guidance
from notify_card_resolve import _LINEWORKS_ABSENT_LIMIT, _RESOLVE_RESULTS, apply_card_resolve as apply_card_resolve, hold_events as hold_events, validate_card_resolve as validate_card_resolve
from notify_attachment_confirm import _confirmed_history_digest as _confirmed_history_digest, _confirmed_history_rows as _confirmed_history_rows, apply_attachment_identity_confirm as apply_attachment_identity_confirm, attachment_identity_confirm_plan as attachment_identity_confirm_plan, validate_attachment_identity_confirm as validate_attachment_identity_confirm, identity_confirm_blocked as identity_confirm_blocked, identity_journal_error as identity_journal_error, seal_identity_update as seal_identity_update


def _sealed_prior_remote_id(render, part_id):
    """prior_remote_id sealed in the render spec for one manifest entry.

    None means the sealed spec carries no prior reference for the part;
    the plan's payload_hash binding still covers spec identity."""
    try:
        spec = json.loads(render["spec_json"]) if render["spec_json"] else None
        manifest = ((spec or {}).get("parts") or {}).get("manifest") or []
        entry = next((p for p in manifest if isinstance(p, dict)
                      and p.get("part_id") == part_id), None)
        value = (entry or {}).get("prior_remote_id")
    except (ValueError, TypeError, AttributeError, RecursionError, KeyError, IndexError):
        return None
    return value if isinstance(value, str) and value else None


def card_part_resolve_plan(ledger, delivery_id, part_id, *, include_related=False) -> dict:
    """Read sealed identity on a borrowed ledger/db without writes or source text.

    Unknown parts and Slack groups with a recorded local dependency refusal
    are eligible; the latter require a separate positive journal proof at apply.
    Missing or ineligible parts return an error; transaction ownership stays
    with the caller, including snapshot readers and the recovery transaction."""
    db = cards.connection(ledger)
    render = render_row(db, delivery_id)
    part = db.execute("SELECT * FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
                      (delivery_id, part_id)).fetchone()
    if render is None or part is None:
        return {"error": "unknown_part"}
    dependency = (render["transport"] == "slack" and part["kind"] == "file_group"
                  and part["part_id"] == "file_group" and part["state"] == "not_sent"
                  and part["error_code"] == _DEPENDENCY_ERROR
                  and part["attempt_id"] == f"p:{delivery_id.replace('-', '')}:file_group")
    pending_group = (render["transport"] == "slack" and part["kind"] == "file_group"
                     and part["part_id"] == "file_group" and part["state"] == "pending"
                     and part["attempt_id"] is None)
    if part["kind"] == "card" or (part["state"] != "unknown" and not dependency and not pending_group) \
            or (not part["attempt_id"] and not pending_group):
        return {"error": "part_not_resolvable"}
    if render["transport"] == "discord" and part["kind"] == "attachment_part":
        try:
            group = _discord_recovery_group(db, {"delivery_id": delivery_id, "part_id": part_id,
                                                 "attempt_id": part["attempt_id"]})
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return {"error": "file_group_identity_unverified"}
        if group is not None:
            anchor = db.execute("SELECT state,attempt_id FROM notification_render_parts "
                                "WHERE delivery_id=? AND part_id=?",
                                (delivery_id, group["part_id"])).fetchone()
            if anchor is None or anchor["state"] != "unknown" or anchor["attempt_id"] != part["attempt_id"]:
                return {"error": "file_group_identity_unverified"}
            # Approval covers the entire sealed group; individual member commands cannot match this plan.
            return card_part_resolve_plan(db, delivery_id, group["part_id"], include_related=include_related)
    plan = {"version": 1, "cmd": "ops.card_part_resolve", **stored_scope(render),
            "transport": render["transport"],
            "delivery_id": delivery_id, "part_id": part_id,
            "attempt_id": part["attempt_id"] or f"p:{delivery_id.replace('-', '')}:{part_id}",
            "manifest_sha256": render["payload_hash"], "payload_sha256": part["payload_sha256"],
            "expected_state": part["state"],
            "prior_remote_id": part["prior_remote_id"]
                or _sealed_prior_remote_id(render, part_id)}
    if include_related:
        if render["transport"] != "slack" or render["op"] != "update" or render["card_id"] is None:
            return {"error": "related_parts_unresolvable"}
        latest = latest_render(db, render["card_id"])
        if latest["delivery_id"] != delivery_id:
            return {"error": "related_parts_unresolvable"}
        related = []
        for row in _preflight_unsettled_parts(db, render["card_id"]):
            if (row["delivery_id"] != delivery_id or row["state"] != "unknown"
                    or row["kind"] != "attachment_part" or row["error_code"] not in PREFLIGHT_ERRORS):
                return {"error": "related_parts_unresolvable"}
            other = card_part_resolve_plan(db, delivery_id, row["part_id"])
            if "error" in other:
                return other
            if row["part_id"] != part_id:
                related.append(other)
        if related:
            plan["related_plans"] = related
    return plan


def _worklist_where(cfg):
    # One candidate predicate for the worklist page and its population counts.
    retired = retired_transports(cfg)
    marks = ",".join("?" * len(retired))
    live = f" AND r.transport NOT IN ({marks})" if retired else ""
    where = ("p.kind!='card' AND r.state!='cancelled'" + live +
             " AND (p.state='unknown' "
             "OR (p.state='held' AND p.error_code='attachment_upload_identity_unverified') "
             "OR (p.state='not_sent' AND p.kind='file_group' AND p.error_code=?) "
             "OR (p.state='pending' AND r.transport='slack' AND p.kind='file_group' "
             "AND p.attempt_id IS NULL AND p.error_code=?))")
    return where, (*retired, _DEPENDENCY_ERROR, BEYOND_HORIZON)


def recovery_worklist_keys(db, cfg=None, *, checkpoint=lambda: None) -> list:
    """Read (delivery_id, part_id, state) of every worklist candidate without planning or writing."""
    where, params = _worklist_where(cfg)
    keys = []
    for row in db.execute("SELECT p.delivery_id,p.part_id,p.state FROM notification_render_parts p "
                          "JOIN notification_renders r USING(delivery_id) WHERE " + where, params):
        checkpoint()
        keys.append((row["delivery_id"], row["part_id"], row["state"]))
    return keys


def recovery_worklist(db, cfg=None, *, limit=20, offset=0) -> dict:
    """Bounded operator worklist of parts awaiting human-reviewed recovery.

    Read-only on the caller's connection. Candidates are non-card parts
    that are ``unknown``, held awaiting attachment-identity confirmation,
    dependency-rejected ``file_groups``, or pending Slack ``file_groups``
    flagged by a restore beyond the journal horizon; each is then verified through
    the same plan the approval command uses, so ``status``/``blocker``
    report real plan eligibility rather than a guess. Cancelled renders
    and retired transports are excluded. ``total`` counts every candidate
    before ``limit``; ``truncated`` marks a cut list. A Discord member
    redirected to its shared ``file_group`` anchor names the anchor in
    ``approval_part_id`` with ``group_approval`` — approval covers the
    whole sealed group, never the member alone. ``limit`` is a page size
    (1..20) and ``offset`` a stable page start; SQLite ``LIMIT -1`` is
    never reachable."""
    if type(limit) is not int or not 1 <= limit <= 20 \
            or type(offset) is not int or offset < 0:
        raise ValueError("bad_page")
    now = time.time()
    where, params = _worklist_where(cfg)
    total = db.execute(
        "SELECT COUNT(*) FROM notification_render_parts p "
        "JOIN notification_renders r USING(delivery_id) WHERE " + where,
        params).fetchone()[0]
    items = []
    for row in db.execute(
            "SELECT p.delivery_id,p.part_id,p.kind,p.state,p.error_code,p.attempt_id,"
            "r.transport,COALESCE(p.updated_at,r.updated_at) observed_at "
            "FROM notification_render_parts p JOIN notification_renders r USING(delivery_id) "
            "WHERE " + where +
            " ORDER BY p.updated_at,p.delivery_id,p.part_id LIMIT ? OFFSET ?",
            (*params, limit, offset)):
        delivery_id, part_id = row["delivery_id"], row["part_id"]
        if row["state"] == "held":
            flow = "attachment_identity_confirm"
            plan = attachment_identity_confirm_plan(db, delivery_id, part_id)
        else:
            flow = "card_part_resolve"
            plan = card_part_resolve_plan(db, delivery_id, part_id)
        at = row["observed_at"]
        item = {"delivery_id": delivery_id, "part_id": part_id,
                "kind": row["kind"], "state": row["state"],
                "transport": row["transport"],
                "error_code": recovery_guidance(row["kind"], row["transport"],
                                                row["error_code"], row["attempt_id"])["error_code"],
                "attempt_id": row["attempt_id"],
                "age_s": (round(max(0, now - at), 1)
                          if type(at) in (int, float) and math.isfinite(at)
                          and 0 <= at <= now else None),
                "flow": flow}
        if "error" in plan:
            item["status"] = "blocked"
            item["blocker"] = plan["error"]
        else:
            item["status"] = "plannable"
            if plan["part_id"] != part_id:
                item["approval_part_id"] = plan["part_id"]
                item["group_approval"] = True
        items.append(item)
    return {"total": total, "offset": offset, "limit": limit,
            "truncated": offset + len(items) < total, "items": items}


_CARD_PART_CHECK_PROOFS = ("no_journal_started", "api_rejected", "remote_absent")
_CARD_PART_CHECK_EXTERNAL = ("worker_stop_evidence", "human_approval",
                             "remote_identity_or_absence", "apply_revalidation")
_CARD_PART_CHECK_DEADLINE_S = 5
_CARD_PART_CHECK_MAX_BYTES = 32 * 1024 * 1024
_CARD_PART_CHECK_MAX_ROWS = 100000


def _journal_scope_rows(attempts, req, surface):
    # Rows in the delivery/part scope, or the Discord recovery surface scope.
    return [row for record in attempts.values() for row in record["rows"]
            if row.get("delivery_id") == req["delivery_id"]
            and (row.get("part_id") == req["part_id"] if surface is None else
                 row.get("attempt_id") == req["attempt_id"] and
                 (row.get("part_id") == surface
                  or surface == "card" and not row.get("part_id")))]


def card_part_check(ledger, data_dir, delivery_id, part_id) -> dict:
    """Read-only journal check for one resolvable part against a live data dir.

    The published snapshot supplies plan identity only; journal evidence is
    scanned from the explicitly supplied ``data_dir`` at a separate
    observation time. ``journal_check`` is ``passed`` when at least one
    applicable proof is not contradicted by the verified journal,
    ``blocked`` when every applicable proof fails on journal evidence,
    and ``unknown`` whenever
    the journal is unreadable, incomplete, over the read budget, absent
    for the target scope, or missing — a tainted journal can hide a
    ``started`` row, so absence of evidence never passes. ``journal.state``
    is ``absent`` when no journal row matches the target delivery/part
    scope; an empty or unrelated journal root can never pass. Per-proof
    outcomes stay in ``journal_checks``; ``passed`` there means only that
    the journal does not contradict that proof — remote absence still
    needs external verification. The shared scanner enforces the
    byte/row/time budget and discards partial evidence on
    ``JournalReadLimit``. Passing never implies delivery outcome, worker
    stop, human approval, or remote identity; those stay in
    ``required_external_checks`` and are revalidated at apply."""
    plan = card_part_resolve_plan(ledger, delivery_id, part_id)
    if "error" in plan:
        return {"error": plan["error"]}
    db = cards.connection(ledger)
    part = db.execute("SELECT kind,error_code FROM notification_render_parts "
                      "WHERE delivery_id=? AND part_id=?",
                      (plan["delivery_id"], plan["part_id"])).fetchone()
    req = {"delivery_id": plan["delivery_id"], "part_id": plan["part_id"],
           "attempt_id": plan["attempt_id"], "result": "mark_not_sent",
           "expected_state": plan["expected_state"]}
    if plan["expected_state"] == "not_sent":
        proofs = [_DEPENDENCY_PROOF]
    else:
        proofs = list(_CARD_PART_CHECK_PROOFS)
        if part is not None and preflight_proof_applies(plan["transport"], part["kind"], part["error_code"]):
            proofs.append(PREFLIGHT_PROOF)
    try:
        attempts, incomplete = notify_journal.scan_journals(
            notify_spool.notify_dirs(data_dir),
            deadline=time.monotonic() + _CARD_PART_CHECK_DEADLINE_S,
            max_bytes=_CARD_PART_CHECK_MAX_BYTES,
            max_rows=_CARD_PART_CHECK_MAX_ROWS)
        journal_state = "incomplete" if incomplete else "clean"
        journal_reason = None
    except notify_journal.JournalReadLimit:
        attempts, incomplete = {}, True
        journal_state, journal_reason = "read_limited", "journal_read_limit"
    except OSError:
        attempts, incomplete = {}, True
        journal_state, journal_reason = "unreadable", None
    scope_rows = None
    if journal_state == "clean":
        try:
            group = _discord_recovery_group(db, req)
            surface = group["surface"] if group else None
            scope_rows = _journal_scope_rows(attempts, req, surface)
            if not scope_rows:
                journal_state = "absent"
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            scope_rows = None
    fact_rows = scope_rows or []
    delivered = [row for row in fact_rows if row.get("phase") == "result"
                 and row.get("result") == "delivered"]
    result = {"version": 1, "delivery_id": plan["delivery_id"],
              "part_id": plan["part_id"], "attempt_id": plan["attempt_id"],
              "transport": plan["transport"], "expected_state": plan["expected_state"],
              "proofs_checked": proofs,
              "required_external_checks": list(_CARD_PART_CHECK_EXTERNAL),
              "journal": {"state": journal_state, "reason": journal_reason,
                          "scope_rows": len(fact_rows) if scope_rows else None,
                          "phases": sorted({row["phase"] for row in fact_rows
                                            if isinstance(row.get("phase"), str)}) if scope_rows else None,
                          "has_started": any(row.get("phase") == "started" for row in fact_rows) if scope_rows else None,
                          "has_delivered_result": bool(delivered) if scope_rows else None,
                          "remote_id_recorded": any(
                              row.get("remote_id") or row.get("message_id")
                              for row in delivered) if scope_rows else None},
              "journal_observed_at": time.time(),
              "note": "read-only check on separate snapshot/journal observations; "
                      "apply revalidates all evidence"}
    if journal_state != "clean":
        result["journal_checks"] = {proof: "unknown" for proof in proofs}
        result["journal_check"] = "unknown"
        return result
    checks = {}
    reasons = set()
    for proof in proofs:
        req["evidence"] = {"proof": proof}
        error = _part_resolution_journal_error(
            ledger, req, journal_evidence=(attempts, incomplete))
        checks[proof] = "blocked" if error else "passed"
        if error:
            reasons.add(error)
    result["journal_checks"] = checks
    result["journal_check"] = "passed" if "passed" in checks.values() else "blocked"
    if reasons:
        result["journal_blocked_reasons"] = sorted(reasons)
    return result


def validate_card_part_resolve(req) -> str | None:
    """Validate human approval of one sealed part recovery."""
    from mcs_util import valid_text
    from mcs_util import valid_hash
    if not isinstance(req, dict):
        return "bad_command"
    transport = req.get("transport")
    if transport not in SUPPORTED_TRANSPORTS:
        return "bad_transport"
    allowed = {"version", "cmd", "command_id", "actor", "human_confirmed", "reason",
               "delivery_id", "attempt_id", "part_id", "manifest_sha256", "payload_sha256",
               "expected_state", "result", "remote_id", "evidence", "transport", "related_plans",
               "prior_remote_id"} | set(scope_fields(transport))
    if req.keys() - allowed:
        return "unknown_field"
    if type(req.get("version")) is not int or req["version"] != 1 or req.get("cmd") != "ops.card_part_resolve":
        return "bad_version"
    if not valid_uuid(req.get("command_id")) or not valid_uuid(req.get("delivery_id")):
        return "bad_command_identity"
    if req.get("human_confirmed") is not True:
        return "human_confirmation_required"
    for key, limit in (("actor", 120), ("reason", 2000), ("attempt_id", 120), ("part_id", 64)):
        if not valid_text(req.get(key), limit):
            return "bad_" + key
    for key in scope_fields(transport):
        if not valid_text(req.get(key), 200):
            return "bad_" + key
    if not valid_hash(req.get("manifest_sha256")) or (
            req.get("payload_sha256") is not None
            and not valid_hash(req["payload_sha256"])):
        return "bad_hash"
    if req.get("expected_state") not in ("unknown", "not_sent", "pending") or req.get("result") not in _RESOLVE_RESULTS:
        return "bad_resolution"
    evidence = req.get("evidence")
    if not isinstance(evidence, dict) or evidence.keys() - {"method", "ref", "worker_stopped", "proof", "duplicate_risk_accepted", "files"}:
        return "bad_evidence"
    if not valid_text(evidence.get("method"), 200) or not valid_text(evidence.get("ref"), 500):
        return "bad_evidence"
    if evidence.get("worker_stopped") is not True:
        return "worker_not_proven_stopped"
    if "files" in evidence and (transport != "discord" or req.get("result") != "mark_delivered"
            or notify_transport_settle.files_echo_error({"transport": transport, "files": evidence["files"]})):
        return "bad_evidence"

    if req["expected_state"] == "not_sent":
        if (transport != "slack" or req["part_id"] != "file_group" or req["result"] != "mark_not_sent"
                or evidence.get("proof") != _DEPENDENCY_PROOF or "remote_id" in req or "related_plans" in req):
            return "bad_dependency_resolution"
        return None
    if req["expected_state"] == "pending":
        if transport != "slack" or req["part_id"] != "file_group" or "related_plans" in req:
            return "bad_pending_resolution"
        if req["result"] == "mark_delivered":
            if "proof" in evidence:
                return "bad_pending_resolution"
            # observed posted: the exact card id and file set are re-checked at apply
            return None if valid_text(req.get("remote_id"), 64) else "remote_id_required"
        if evidence.get("proof") not in ("no_journal_started", "remote_absent") or "remote_id" in req:
            return "bad_pending_resolution"
        return None
    if "related_plans" in req:
        if (transport != "slack" or req["result"] != "mark_not_sent"
                or evidence.get("proof") != PREFLIGHT_PROOF):
            return "bad_related_resolution"
        from mcs_requests import MAX_COMMAND_BYTES
        from notify_parts import MAX_PARTS
        related = req["related_plans"]
        if not isinstance(related, list) or not 0 < len(related) < MAX_PARTS:
            return "bad_related_plans"
        if len(canonical(req)) > MAX_COMMAND_BYTES:
            return "command_too_large"
        keys = {"version", "cmd", "transport", "delivery_id", "part_id", "attempt_id",
                "manifest_sha256", "payload_sha256", "expected_state",
                "prior_remote_id"} | set(scope_fields(transport))
        seen = {req["part_id"]}
        base = {key: value for key, value in req.items() if key != "related_plans"}
        for plan in related:
            if not isinstance(plan, dict) or plan.keys() != keys:
                return "bad_related_plan"
            if any(plan[key] != req[key] for key in keys - {"part_id", "attempt_id", "payload_sha256", "prior_remote_id"}):
                return "related_plan_scope_mismatch"
            error = validate_card_part_resolve({**base, **plan})
            if error:
                return error
            if plan["part_id"] in seen:
                return "duplicate_related_part"
            seen.add(plan["part_id"])
    if evidence.get("proof") == PREFLIGHT_PROOF:
        if transport != "slack" or req["result"] != "mark_not_sent" or "remote_id" in req:
            return "bad_preflight_resolution"
        return None
    if req["result"] == "mark_delivered":
        if not valid_text(req.get("remote_id"), 64):
            return "remote_id_required"
    elif evidence.get("proof") not in ("no_journal_started", "api_rejected", "remote_absent"):
        return "bad_proof"
    elif transport == "lineworks" and evidence.get("proof") == "remote_absent" and evidence.get("duplicate_risk_accepted") is not True:
        return "duplicate_risk_acknowledgement_required"
    if (evidence.get("proof") == "remote_absent"
            and isinstance(req.get("prior_remote_id"), str) and req["prior_remote_id"]):
        # the sealed spec still references an earlier remote post/file —
        # absence of this attempt's target says nothing about that prior,
        # so remote_absent can never settle the part on its own
        return "remote_absent_prior_present"
    return None


def _preflight_journal_error(attempts, incomplete, req, render, part, *, result="unknown", kind="attachment_part"):
    # These Slack outcomes identify a local refusal or explicit API rejection.
    # An incomplete attempt or another outcome cannot prove a rejected edit,
    # even when the operator can see the original upload.
    import notify_cmds
    record = attempts.get(req["attempt_id"])
    if incomplete or not record or record["tainted"]:
        return "local_preflight_unproven"
    rows = record["rows"]
    phases = [row.get("phase") for row in rows]
    if len(rows) < 3 or phases[:2] != ["started", "result"] or any(p != "receipt" for p in phases[2:]):
        return "local_preflight_unproven"
    identity = {"attempt_id": req["attempt_id"], "delivery_id": req["delivery_id"],
                "part_id": req["part_id"], "kind": kind}
    worker = rows[0].get("worker_id")
    if not isinstance(worker, str) or not worker:
        return "local_preflight_unproven"
    for aid, other in attempts.items():
        for row in other["rows"]:
            env = row.get("receipt_envelope")
            witnesses = [row, env] if isinstance(env, dict) else [row]
            if aid != req["attempt_id"] and any(
                    witness.get("delivery_id") == req["delivery_id"]
                    and witness.get("part_id") == req["part_id"] for witness in witnesses):
                return "local_preflight_unproven"
    echo = {**stored_scope(render), **identity, "version": 2, "op": "part_receipt",
            **{key: render[key] for key in ("render_rev", "payload_hash", "route_epoch", "correlation")}}
    for index, row in enumerate(rows):
        if (any(row.get(key) != value for key, value in identity.items())
                or row.get("v") != 1 or row.get("worker_id") != worker):
            return "local_preflight_unproven"
        if index >= 1 and row.get("result") != result:
            return "local_preflight_unproven"
        if index == 0 and row.get("result") is not None:
            return "local_preflight_unproven"
        if row.get("remote_id") is not None:
            return "local_preflight_unproven"
        if index < 2:
            env = row.get("receipt_envelope")
            expected_error = part["error_code"] if index == 1 else None
            if (not isinstance(env, dict) or notify_cmds.validate_int(env)
                    or any(env.get(key) != value for key, value in echo.items())
                    or env.get("result") != ("unknown" if index == 0 else result)
                    or env.get("remote_id") is not None
                    or env.get("error_code") != expected_error
                    or row.get("error_code") != expected_error):
                return "local_preflight_unproven"
        elif row.get("error_code") is not None or "receipt_envelope" in row:
            return "local_preflight_unproven"
    return None


def discord_bound_spec(db, render, card=None):
    """The validated wire spec of a Discord card render, bound to its card,
    scope and sealed payload hash; ValueError (or a lookup error) otherwise.
    Group recovery and restore reconcile trust a file_group manifest only
    through this check."""
    from adapters.common import spec as wire_spec
    from mcs_util import strict_json
    spec = wire_spec.validate(strict_json(render["spec_json"]))
    card = card_row(db, render["card_id"]) if card is None else card
    if (card is None or render["card_id"] != card["card_id"]
            or not scope_matches(render, stored_scope(card))
            or spec["card_key"] != card["card_key"] or spec["logical_intent_id"] != card["card_key"]
            or payload_hash(spec) != render["payload_hash"]
            or any(spec.get(key) != render[key] for key in ("delivery_id", "render_rev", "op"))
            or not scope_matches(render, spec["delivery"])
            or any(spec["delivery"].get(key) != render[key] for key in ("route_epoch", "correlation"))):
        raise ValueError("unbound spec")
    return spec


def _discord_recovery_group(db, req):
    # Logical group parts share their surface's wire attempt, not a journal of their own.
    render = render_row(db, req["delivery_id"])
    if render is None or render["transport"] != "discord":
        return None
    part = db.execute("SELECT * FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
                      (req["delivery_id"], req["part_id"])).fetchone()
    if part is None:
        raise ValueError("missing part")
    if part["kind"] not in ("attachment_part", "file_group"):
        return None
    if not db.execute("SELECT 1 FROM notification_render_parts WHERE delivery_id=? "
                      "AND kind='file_group' LIMIT 1", (req["delivery_id"],)).fetchone():
        return None
    spec = discord_bound_spec(db, render)
    groups = [item for item in spec["parts"]["manifest"]
              if item["kind"] == "file_group" and
              (item["part_id"] == req["part_id"] or req["part_id"] in item["members"])]
    if not groups and part["kind"] != "file_group":
        return None
    if len(groups) != 1:
        raise ValueError("unbound group")
    surface = groups[0]["surface"]
    row = db.execute("SELECT attempt_id FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
                     (req["delivery_id"], surface)).fetchone()
    if row is None or row["attempt_id"] != req["attempt_id"] or part["attempt_id"] != req["attempt_id"]:
        raise ValueError("unbound attempt")
    return groups[0]


def _part_resolution_journal_error(ledger, req, *, journal_evidence=None):
    if journal_evidence is None:
        try:
            journal_evidence = notify_journal.scan_journals(notify_spool.notify_dirs(notify_spool.data_root(ledger)))
        except OSError:
            return "journal_unverifiable"
    attempts, incomplete = journal_evidence
    if req.get("expected_state") == "not_sent":
        db = cards.connection(ledger)
        render = render_row(db, req["delivery_id"])
        part = db.execute("SELECT * FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
                          (req["delivery_id"], req["part_id"])).fetchone()
        error = _preflight_journal_error(attempts, incomplete, req, render, part,
                                        result="not_sent", kind="file_group")
        return "dependency_rejection_unproven" if error else None
    if req["evidence"].get("proof") == PREFLIGHT_PROOF:
        db = cards.connection(ledger)
        render = render_row(db, req["delivery_id"])
        part = db.execute("SELECT * FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
                          (req["delivery_id"], req["part_id"])).fetchone()
        if (render["transport"] != "slack" or render["op"] != "update"
                or part["kind"] != "attachment_part" or part["error_code"] not in PREFLIGHT_ERRORS):
            return "local_preflight_unproven"
        error = _preflight_journal_error(attempts, incomplete, req, render, part)
        if error:
            return error
        cancelled = _unstarted_cancelled_renders(db, render["card_id"])
        for record in attempts.values():
            for row in record["rows"]:
                witnesses = [row] + [row[key] for key in ("begin_envelope", "receipt_envelope")
                                     if isinstance(row.get(key), dict)]
                if any(isinstance(witness.get("delivery_id"), str)
                       and witness["delivery_id"] in cancelled for witness in witnesses) and (
                        row.get("phase") not in ("claimed", "begin", "denied")
                        or row.get("result") in ("delivered", "unknown")):
                    if _withdrawn_before_grant(db, record, cancelled):
                        continue
                    return "preflight_target_unverified"
        return None
    try:
        group = _discord_recovery_group(cards.connection(ledger), req)
        surface = group["surface"] if group else None
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return "file_group_identity_unverified"
    rows = _journal_scope_rows(attempts, req, surface)
    delivered = [row for row in rows if row.get("phase") == "result" and row.get("result") == "delivered"]
    if req["result"] == "mark_delivered":
        if any((row.get("message_id", row.get("remote_id")) if surface == "card"
                else row.get("remote_id")) not in (None, "", req["remote_id"]) for row in delivered):
            return "remote_id_mismatch"
        return None
    if delivered or incomplete:
        return "journal_contradicts_proof"
    proof = req["evidence"]["proof"]
    if proof == "no_journal_started" and any(row.get("phase") == "started" for row in rows):
        return "journal_contradicts_proof"
    if proof == "no_journal_started" and cards.connection(ledger).execute(
            "SELECT 1 FROM notification_render_parts WHERE delivery_id=? AND part_id=? "
            "AND error_code=?", (req["delivery_id"], req["part_id"], BEYOND_HORIZON)).fetchone():
        # as for an attempt-less render hold (_rebind_check): the rows that
        # could witness this part's send may be the ones compacted away
        return "journal_cannot_vouch"
    if proof == "api_rejected" and not any(row.get("phase") == "result" and row.get("result") == "not_sent" for row in rows):
        return "api_rejection_unproven"
    return None


def _withdrawn_before_grant(db, record, cancelled):
    # _settle_orphan_claim emits receipt directly from begin_sent. The
    # same error code also exists after a grant, so prove the entire path.
    import notify_cmds
    rows = record["rows"]
    if (record["tainted"] or len(rows) < 3 or rows[0].get("phase") != "claimed"
            or rows[-1].get("phase") != "receipt"
            or any(row.get("phase") != "begin" for row in rows[1:-1])):
        return False
    delivery_id, aid, worker = (rows[0].get(key) for key in ("delivery_id", "attempt_id", "worker_id"))
    if not isinstance(delivery_id, str) or delivery_id not in cancelled:
        return False
    render = render_row(db, delivery_id)
    echo = {**stored_scope(render), "version": 2, "attempt_id": aid,
            **{key: render[key] for key in ("delivery_id", "render_rev", "payload_hash", "route_epoch")}}
    first_begin = rows[1].get("begin_envelope")
    for index, row in enumerate(rows):
        if (row.get("v") != 1 or row.get("delivery_id") != delivery_id or row.get("attempt_id") != aid
                or row.get("worker_id") != worker or row.get("part_id") is not None or row.get("kind") is not None
                or row.get("message_id") is not None or row.get("remote_id") is not None):
            return False
        if index == len(rows) - 1:
            if (row.get("result") != "not_sent" or row.get("error_code") != "spec_withdrawn"
                    or "receipt_envelope" in row):
                return False
        elif row.get("result") is not None or row.get("error_code") is not None:
            return False
        elif index == 0:
            if row.get("render_rev") != render["render_rev"] or row.get("op") != render["op"]:
                return False
        else:
            begin, receipt = row.get("begin_envelope"), row.get("receipt_envelope")
            for env, expected in ((begin, {**echo, "op": "transport_begin", "worker_id": worker}),
                                  (receipt, {**echo, "op": "transport_receipt", "result": "unknown",
                                             "correlation": render["correlation"]})):
                if (not isinstance(env, dict) or notify_cmds.validate_int(env)
                        or any(env.get(key) != value for key, value in expected.items())
                        or env.get("message_id") is not None or env.get("error_code") is not None):
                    return False
            if begin != first_begin or row.get("command_id") != begin["command_id"]:
                return False
    attempts = db.execute("SELECT * FROM notification_delivery_attempts WHERE attempt_id=? OR begin_command_id=?",
                          (aid, first_begin["command_id"])).fetchall()
    if not attempts:
        return True
    if len(attempts) != 1:
        return False
    attempt = attempts[0]
    return (attempt["attempt_id"] == aid and attempt["state"] == "not_sent" and attempt["delivery_id"] == delivery_id
            and attempt["worker_id"] == worker and attempt["message_id"] is None
            and attempt["begin_command_id"] == first_begin["command_id"])


def _delivered_edit_target(db, card, part, through_rev, expected_remote=None):
    """Return the sealed remote identity proven by same-scope, same-thread receipts.

    A resolution receipt keeps ``operator_part_resolve`` in ``error_code`` while
    its delivered state is the proof. Other reposts of the same caption do not
    make the sealed target ambiguous when ``expected_remote`` names it exactly.
    """
    rows = db.execute("""SELECT p.*,r.transport,r.profile,r.application_id,r.guild_id,r.team_id,r.channel_id
        FROM notification_render_parts p JOIN notification_renders r ON r.delivery_id=p.delivery_id
        WHERE r.card_id=? AND r.render_rev<=? AND r.state='delivered'
          AND p.kind=? AND p.state='delivered' AND p.remote_id IS NOT NULL
          AND (p.error_code IS NULL OR p.error_code='operator_part_resolve')
          AND EXISTS(SELECT 1 FROM notification_render_parts t WHERE t.delivery_id=r.delivery_id
                     AND t.kind='thread' AND t.state='delivered' AND t.remote_id=?)""",
        (card["card_id"], through_rev, part["kind"], card["thread_id"])).fetchall()
    remotes = set()
    file_prior = (part.get("unavailable") is True and part.get("prior_kind") == "file")
    if file_prior:
        from mcs_util import valid_hash
    for row in rows:
        if not scope_matches(row, stored_scope(card)) or row["name"] != part.get("name"):
            continue
        if part["kind"] == "attachment_part":
            if file_prior:
                mismatched = (row["part_id"] != part.get("part_id")
                              or row["attachment_id"] != part.get("attachment_id")
                              or not valid_hash(row["payload_sha256"])
                              or type(row["bytes"]) is not int or row["bytes"] < 0)
            else:
                mismatched = any(
                    row[key] != part.get(field) for key, field in (
                        ("part_id", "part_id"), ("attachment_id", "attachment_id"),
                        ("payload_sha256", "sha256"), ("bytes", "bytes")))
            if mismatched:
                continue
        if (isinstance(row["remote_id"], str) and row["remote_id"]
                and (expected_remote is None or row["remote_id"] == expected_remote)):
            remotes.add(row["remote_id"])
    return next(iter(remotes)) if len(remotes) == 1 else None


def _delivered_attachment_remote_kind(db, card, part, through_rev, remote):
    """Classify one proven Slack remote as a file upload or an unavailable-caption post.

    Later unavailable receipts may reuse a file remote without carrying the file
    hash again. One exact file receipt therefore classifies the remote as a file;
    caption-only receipts classify it as text. Anything mixed in identity is not
    a safe recovery target.
    """
    if not isinstance(remote, str) or not remote or part.get("kind") != "attachment_part":
        return None
    from mcs_util import valid_hash
    rows = db.execute("""SELECT p.*,r.transport,r.profile,r.application_id,r.guild_id,r.team_id,r.channel_id
        FROM notification_render_parts p JOIN notification_renders r ON r.delivery_id=p.delivery_id
        WHERE r.card_id=? AND r.render_rev<=? AND r.state='delivered'
          AND p.kind='attachment_part' AND p.state='delivered' AND p.remote_id=?
          AND (p.error_code IS NULL OR p.error_code='operator_part_resolve')
          AND EXISTS(SELECT 1 FROM notification_render_parts t WHERE t.delivery_id=r.delivery_id
                     AND t.kind='thread' AND t.state='delivered' AND t.remote_id=?)""",
        (card["card_id"], through_rev, remote, card["thread_id"])).fetchall()
    files, captions = set(), 0
    for row in rows:
        if (not scope_matches(row, stored_scope(card)) or row["name"] != part.get("name")
                or row["part_id"] != part.get("part_id")
                or row["attachment_id"] != part.get("attachment_id")):
            continue
        if valid_hash(row["payload_sha256"]) and type(row["bytes"]) is int and row["bytes"] >= 0:
            files.add((row["payload_sha256"], row["bytes"]))
        elif row["payload_sha256"] is None and row["bytes"] is None:
            captions += 1
    if len(files) == 1:
        return "file"
    if not files and captions:
        return "caption"
    return None


def _preflight_recovery_targets(db, render, card, plans):
    if (card is None or render["state"] != "delivered" or card["delivery_state"] != "delivered"
            or not scope_matches(render, stored_scope(card)) or not card["message_id"]
            or card["thread_state"] != "created" or not card["thread_id"]):
        return None
    latest = latest_render(db, card["card_id"])
    unsettled = _preflight_unsettled_parts(db, card["card_id"])
    expected = {(plan["delivery_id"], plan["part_id"]) for plan in plans}
    if (latest["delivery_id"] != render["delivery_id"] or len(expected) != len(plans)
            or any(plan["delivery_id"] != render["delivery_id"] for plan in plans)
            or {(row["delivery_id"], row["part_id"]) for row in unsettled} != expected
            or any(row["state"] != "unknown" for row in unsettled)):
        return None
    for kind, remote in (("card", card["message_id"]), ("thread", card["thread_id"])):
        if not db.execute("SELECT 1 FROM notification_render_parts WHERE delivery_id=? AND kind=? "
                          "AND state='delivered' AND remote_id=?",
                          (render["delivery_id"], kind, remote)).fetchone():
            return None
    targets, used_remotes = {}, set()
    for plan in plans:
        part = dict(db.execute("SELECT * FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
                               (plan["delivery_id"], plan["part_id"])).fetchone())
        part["sha256"] = part["payload_sha256"]
        unavailable = part["payload_sha256"] is None and part["bytes"] is None
        remote_kind = (_delivered_attachment_remote_kind(
            db, card, part, render["render_rev"], plan.get("prior_remote_id"))
            if part["kind"] == "attachment_part" and unavailable else None)
        if remote_kind == "file":
            part["prior_kind"] = "file"
            part["unavailable"] = True
        elif remote_kind == "caption":
            part["unavailable"] = True
        remote = _delivered_edit_target(db, card, part, render["render_rev"],
                                        expected_remote=plan.get("prior_remote_id"))
        if not remote or remote in used_remotes:
            return None
        from notify_body_coverage import _attachment_identity_witness_proofs
        if (render["spec_json"] is not None
                and _attachment_identity_witness_proofs(render["spec_json"], render) is None):
            try:
                old = json.loads(render["spec_json"])
                matches = [p for p in old["parts"]["manifest"] if p["part_id"] == part["part_id"]]
                if (payload_hash(old) != render["payload_hash"] or len(matches) != 1
                        or matches[0].get("prior_remote_id") != remote
                        or matches[0].get("sha256") != part["sha256"]):
                    return None
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                return None
        targets[part["part_id"]] = {**part, "prior_remote_id": remote}
        used_remotes.add(remote)
    return targets


def _human_delivered_part(db, delivery_id, part_id):
    # Reuse the common digest-checked human receipt verifier, including duplicate rejection.
    import notify_attachment_identity
    rows = db.execute("SELECT r.*,p.part_id,p.payload_sha256,p.attempt_id AS part_attempt,"
                      "p.error_code AS part_error,p.remote_id FROM notification_render_parts p "
                      "JOIN notification_renders r ON r.delivery_id=p.delivery_id "
                      "WHERE p.delivery_id=? AND p.part_id=? AND p.state='delivered'",
                      (delivery_id, part_id)).fetchall()
    return bool(notify_attachment_identity._manual_edit_receipts(db, rows).get((delivery_id, part_id)))


def _preflight_shared_file(db, card, part, remote, identities):
    # A private upload receipt proves preparation, not visibility on this card.
    expected = (part["part_id"], part["attachment_id"], part.get("sha256"),
                part.get("bytes"), part.get("name"))
    for proof in identities.get(remote, ()):
        if proof is None or proof[:5] != expected:
            continue
        if proof[5] not in ("private_stage", "private_operator_edit", "file", "collected", "operator_edit", "operator_verified"):
            continue
        shared = db.execute("SELECT p.delivery_id,p.error_code,p.state,p.remote_id FROM notification_renders r "
                            "JOIN notification_render_parts p ON p.delivery_id=r.delivery_id "
                            "WHERE r.card_id=? AND r.render_rev=? AND r.state='delivered' "
                            "AND p.kind='file_group' AND p.part_id='file_group'",
                            (card["card_id"], proof[6])).fetchone()
        if shared is None:
            if proof[5] not in ("private_stage", "private_operator_edit"):
                return True  # Legacy public uploads have no private-stage group.
        elif (shared[2] == "delivered" and shared[3] == card["message_id"]
              and (shared[1] is None or shared[1] == "operator_part_resolve"
                   and _human_delivered_part(db, shared[0], "file_group"))):
            return True
    return False


def _seal_preflight_update(db, candidates, delivery_id, render, card, targets):
    # The ordinary planner supplies current content and source/action gates.
    # Only unpublished, unclaimed candidates may be restricted and re-sealed;
    # the old manifest and its file hash are never reconstructed or replaced.
    if len(candidates) != 1 or not delivery_id or candidates[0].get("delivery_id") != delivery_id:
        return "preflight_replan_blocked"
    spec = candidates[0]
    current = render_row(db, delivery_id)
    delivery = spec.get("delivery", {})
    if (current is None or current["state"] not in ("queued", "held") or current["spec_published"] != 0
            or current["first_published_at"] is not None or current["card_id"] != card["card_id"]
            or current["render_rev"] <= render["render_rev"]
            or current["state"] == "held" and current["parts_state"] != "held"
            or current["payload_hash"] != payload_hash(spec) or current["spec_json"] != canonical(spec).decode()
            or spec.get("op") != "update" or not scope_matches(card, delivery)
            or delivery.get("message_id") != card["message_id"] or delivery.get("thread_id") != card["thread_id"]
            or db.execute("SELECT 1 FROM notification_delivery_attempts WHERE delivery_id=?", (delivery_id,)).fetchone()):
        return "preflight_replan_unsafe"
    manifest = spec.get("parts", {}).get("manifest", [])
    saved = {row["part_id"]: row for row in db.execute(
        "SELECT * FROM notification_render_parts WHERE delivery_id=?", (delivery_id,))}
    if (len(manifest) != len(saved) or {p.get("part_id") for p in manifest} != set(saved)
            or {p.get("kind") for p in manifest} - {"card", "thread", "body_part", "attachment_part", "file_group"}
            or sum(p.get("kind") == "card" for p in manifest) != 1
            or sum(p.get("kind") == "thread" for p in manifest) != 1):
        return "preflight_replan_unsafe"
    groups = [part for part in manifest if part.get("kind") == "file_group"]
    grouped = (spec.get("parts", {}).get("slack") or {}).get("file_group") is True
    if groups or grouped:
        if (card["transport"] != "slack" or spec.get("kind") != "thread" or not grouped
                or len(groups) != 1 or groups[0] is not manifest[-1]
                or set(groups[0]) != {"part_id", "kind", "index", "sha256"}
                or groups[0]["part_id"] != "file_group"
                or not any(part["kind"] == "attachment_part" and not part.get("unavailable")
                           for part in manifest)):
            return "preflight_replan_unsafe"
    if grouped:
        from adapters.common.spec import file_group_sha256_matches
        if not file_group_sha256_matches(spec, groups[0].get("sha256")):
            return "preflight_replan_unsafe"
    import notify_attachment_identity
    identities = notify_attachment_identity._same_thread_delivered_parts(db, card)[2] if grouped else {}
    found_targets = set()
    used_remotes = set()
    held = current["state"] == "held"
    for part in manifest:
        row = saved.get(part.get("part_id"))
        if (row is None or row["state"] != ("held" if held else "pending") or row["attempt_id"] is not None
                or held and row["error_code"] != "attachment_upload_identity_unverified"
                or any(row[key] != part.get(field) for key, field in (
                    ("kind", "kind"), ("idx", "index"), ("payload_sha256", "sha256"),
                    ("bytes", "bytes"), ("name", "name"), ("attachment_id", "attachment_id")))):
            return "preflight_replan_unsafe"
        if part["kind"] in ("card", "thread", "file_group"):
            continue
        if part["kind"] == "attachment_part" and part.get("unavailable") is True:
            target = targets.get(part["part_id"])
            if target is not None and part.get("prior_remote_id") in (None, target.get("prior_remote_id")):
                remote_kind = _delivered_attachment_remote_kind(
                    db, card, part, render["render_rev"], target.get("prior_remote_id"))
                if remote_kind is not None:
                    part["prior_remote_id"] = target["prior_remote_id"]
                    if remote_kind == "file":
                        part["prior_kind"] = "file"
        remote = _delivered_edit_target(db, card, part, render["render_rev"],
                                        expected_remote=part.get("prior_remote_id"))
        if (not remote or remote in used_remotes or part.get("prior_remote_id") != remote or part.get("broadcast") is True
                or (part["kind"] == "attachment_part" and not part.get("caption"))):
            return "preflight_replan_unsafe"
        if (grouped and part["kind"] == "attachment_part" and part.get("unavailable") is not True
                and not _preflight_shared_file(db, card, part, remote, identities)):
            return "preflight_replan_unsafe"
        if part["part_id"] in targets:
            target = targets[part["part_id"]]
            if any(part.get(key) != target[key] for key in ("kind", "attachment_id", "sha256", "prior_remote_id")):
                return "preflight_replan_unsafe"
            found_targets.add(part["part_id"])
        file_prior = (part["kind"] == "attachment_part" and part.get("unavailable") is True
                      and part.get("prior_kind") == "file")
        if not file_prior:
            part["edit_only"] = True
        used_remotes.add(remote)
    if found_targets != set(targets):
        return "preflight_replan_unsafe"
    db.execute("UPDATE notification_renders SET spec_json=?,payload_hash=? WHERE delivery_id=?",
               (canonical(spec).decode(), payload_hash(spec), delivery_id))
    if held:
        db.execute("UPDATE notification_renders SET state='queued',parts_state='pending' WHERE delivery_id=?",
                   (delivery_id,))
        db.execute("UPDATE notification_render_parts SET state='pending',error_code=NULL WHERE delivery_id=?",
                   (delivery_id,))
        db.execute("UPDATE notification_cards SET delivery_state='delivered' WHERE card_id=?", (card["card_id"],))
    return None


def _discord_file_group_resolution_error(db, render, card, group_row, req):
    """Discord ``file_group:<surface>`` anchors bind to a surface message
    (card or one body_part), not a slack-style thread file set — re-check
    the render↔spec↔card identity, then delegate surface/member binding
    to the transport's shared validator."""
    try:
        if card is None or card["delivery_state"] != "delivered":
            return "file_group_identity_unverified"
        discord_bound_spec(db, render, card)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return "file_group_identity_unverified"
    return notify_part_receipts._discord_group_part_error(db, render, group_row, req)


def _file_group_resolution_error(db, render, card, plan, req):
    group_row = db.execute("SELECT * FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
                           (plan["delivery_id"], plan["part_id"])).fetchone()
    if group_row["kind"] != "file_group":
        return None
    if render["transport"] == "discord":
        return _discord_file_group_resolution_error(db, render, card, group_row, req)
    from adapters.slack.cards import validate
    from mcs_util import strict_json
    try:
        spec = validate(strict_json(render["spec_json"]))
        manifest = spec["parts"]["manifest"]
        groups = [part for part in manifest if part["kind"] == "file_group"]
        if (card is None or render["transport"] != "slack" or spec["kind"] != "thread"
                or render["card_id"] != card["card_id"] or not scope_matches(render, stored_scope(card))
                or payload_hash(spec) != render["payload_hash"]
                or any(spec.get(key) != render[key] for key in ("delivery_id", "render_rev", "op"))
                or not scope_matches(render, spec["delivery"])
                or any(spec["delivery"].get(key) != render[key] for key in ("route_epoch", "correlation"))
                or spec["card_key"] != card["card_key"] or spec["logical_intent_id"] != card["card_key"]
                or len(groups) != 1 or groups[0]["part_id"] != plan["part_id"]
                or groups[0]["sha256"] != group_row["payload_sha256"]
                or not isinstance(card["message_id"], str) or not card["message_id"]
                or card["delivery_state"] != "delivered" or card["thread_state"] != "created"
                or not isinstance(card["thread_id"], str) or not card["thread_id"]
                or spec["delivery"].get("thread_id") not in (None, card["thread_id"])
                or spec["op"] == "update" and spec["delivery"].get("message_id") != card["message_id"]
                or req["result"] == "mark_delivered" and req["remote_id"] != card["message_id"]):
            return "file_group_identity_unverified"
        for kind, remote in (("card", card["message_id"]), ("thread", card["thread_id"])):
            if not db.execute("SELECT 1 FROM notification_render_parts WHERE delivery_id=? AND kind=? "
                              "AND state='delivered' AND remote_id=?",
                              (render["delivery_id"], kind, remote)).fetchone():
                return "file_group_identity_unverified"
        stages = [part for part in manifest if part["kind"] == "attachment_part" and not part.get("unavailable")]
        remotes = set()
        if not stages:
            return "file_group_dependencies_unverified"
        for stage in stages:
            row = db.execute("SELECT * FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
                             (render["delivery_id"], stage["part_id"])).fetchone()
            if (row is None or row["state"] != "delivered"
                    or row["error_code"] is not None and not (
                        row["error_code"] == "operator_part_resolve"
                        and _human_delivered_part(db, render["delivery_id"], stage["part_id"]))
                    or not isinstance(row["remote_id"], str) or not row["remote_id"]
                    or row["remote_id"] in remotes
                    or stage.get("prior_remote_id") not in (None, row["remote_id"])
                    or any(row[column] != stage.get(key) for column, key in (
                        ("kind", "kind"), ("idx", "index"), ("attachment_id", "attachment_id"),
                        ("payload_sha256", "sha256"), ("bytes", "bytes"), ("name", "name")))):
                return "file_group_dependencies_unverified"
            remotes.add(row["remote_id"])
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return "file_group_identity_unverified"
    return None


def _file_group_retry_error(db, render, card, candidates):
    # Approval covers the exact existing private FID set, never a newly arrived upload.
    from adapters.slack.cards import validate
    from mcs_util import strict_json
    original = strict_json(render["spec_json"])
    fields = ("part_id", "attachment_id", "sha256", "bytes", "name")
    stages = [part for part in original["parts"]["manifest"]
              if part["kind"] == "attachment_part" and not part.get("unavailable")]
    expected = [tuple(part.get(key) for key in fields) + (db.execute(
        "SELECT remote_id FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
        (render["delivery_id"], part["part_id"])).fetchone()[0],) for part in stages]
    if len(candidates) > 1:
        return "file_group_retry_scope_changed"
    for spec in candidates:
        try:
            validate(spec)
            actual = [tuple(part.get(key) for key in fields) + (part.get("prior_remote_id"),)
                      for part in spec["parts"]["manifest"]
                      if part["kind"] == "attachment_part" and not part.get("unavailable")]
            if (actual != expected or spec["op"] != "update" or spec["card_key"] != card["card_key"]
                    or not scope_matches(card, spec["delivery"])
                    or spec["delivery"].get("message_id") != card["message_id"]
                    or spec["delivery"].get("thread_id") != card["thread_id"]
                    or (spec["parts"].get("slack") or {}).get("file_group") is not True):
                return "file_group_retry_scope_changed"
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return "file_group_retry_scope_changed"
    return None


def apply_card_part_resolve(ledger, req, cfg=None, now=None) -> dict:
    """Resolve explicitly approved eligible parts through the normal receipt path."""
    db = cards.connection(ledger)
    now = time.time() if now is None else now
    if cfg is None:
        import mcs_util
        cfg = mcs_util.load_config(mcs_util.CONF_PATH)
    digest = payload_hash(req)
    with db:
        db.execute("BEGIN IMMEDIATE")
        found, old = replay_receipt(db, req.get("command_id"), digest)
        if found:
            return old
        receipt = {"kind": "ops.card_part_resolve", "command_id": req.get("command_id"),
                   "actor": req.get("actor"), "reason": req.get("reason"),
                   "delivery_id": req.get("delivery_id"), "part_id": req.get("part_id"),
                   "processed_at": now}
        error = validate_card_part_resolve(req)
        specs, replan = [], None
        if error is None:
            error, applied, specs, replan = resolve_parts(ledger, req, cfg, now)
        if error is None:
            receipt.update(applied)
        else:
            receipt.update(outcome="rejected", error=error)
        db.execute("INSERT INTO command_receipts VALUES(?,?,?,?,?,?,?)",
                   (req["command_id"], digest, None, None, receipt["outcome"], canonical(receipt).decode(), now))
        if replan is not None:
            cards.issue_render(db, replan[0], cfg, now, specs, force=replan[1])
        cards.mark_snapshot_dirty(db)
    if specs:
        notify_spool.publish_specs(db, notify_spool.notify_dirs(notify_spool.data_root(ledger)), specs, now)
    return receipt


def resolve_parts(ledger, req, cfg, now, *, journal_evidence=None):
    """Verify, settle and replan one sealed part resolution inside the caller's transaction.

    Shared by the human command and the writer's automatic preflight settlement:
    ``req`` carries the plan, result and evidence (the caller owns authority and
    receipts). Returns ``(error, receipt fields, specs to publish, replan)``; on
    error no row is changed. ``replan`` is ``(card_id, force)`` for the caller to
    issue after writing its receipt."""
    db = cards.connection(ledger)
    specs = []
    plan = card_part_resolve_plan(db, req["delivery_id"], req["part_id"])
    error = plan.get("error")
    if not error and any(req.get(key) != value for key, value in plan.items()):
        error = "stale_part_plan"
    plans = [plan]
    if not error:
        for related in req.get("related_plans", ()):
            saved = card_part_resolve_plan(db, related["delivery_id"], related["part_id"])
            if saved != related:
                error = "stale_part_plan"
                break
            plans.append(saved)
    if error is None and journal_evidence is None and len(plans) > 1:
        try:
            journal_evidence = notify_journal.scan_journals(notify_spool.notify_dirs(notify_spool.data_root(ledger)))
        except OSError:
            error = "journal_unverifiable"
    if error is None:
        for plan in plans:
            error = _part_resolution_journal_error(ledger, {**req, **plan}, journal_evidence=journal_evidence)
            if error:
                break
    if error is not None:
        return error, None, specs, None
    render = render_row(db, req["delivery_id"])
    card = card_row(db, render["card_id"])
    preflight = req["evidence"].get("proof") == PREFLIGHT_PROOF
    part = db.execute(
        "SELECT kind,error_code FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
        (req["delivery_id"], req["part_id"])).fetchone()
    restored_group = req["expected_state"] == "pending" and part["error_code"] == BEYOND_HORIZON
    group_retry = (req["result"] == "mark_not_sent" and req["transport"] == "slack"
                   and part["kind"] == "file_group" and not restored_group)
    if req["expected_state"] == "pending" and not restored_group \
            and req["evidence"].get("proof") != "no_journal_started":
        error = "bad_pending_resolution"
    for plan in plans:
        if error:
            break
        error = _file_group_resolution_error(db, render, card, plan, req)
    targets = _preflight_recovery_targets(db, render, card, plans) if preflight else None
    if not error and preflight and targets is None:
        error = "preflight_target_unverified"
    if error is not None:
        return error, None, specs, None
    db.execute("SAVEPOINT part_resolution")
    settlements = []
    for plan in plans:
        fact = {**stored_scope(render),
                **{key: render[key] for key in ("delivery_id", "render_rev", "payload_hash", "route_epoch", "correlation")},
                "part_id": plan["part_id"], "attempt_id": plan["attempt_id"],
                "result": "delivered" if req["result"] == "mark_delivered" else "not_sent",
                "remote_id": req.get("remote_id"), "error_code": "operator_part_resolve"}
        if "files" in req["evidence"]:
            fact["files"] = req["evidence"]["files"]
        settled = notify_part_receipts.settle_part_receipt(db, fact, now)
        if not settled["applied"]:
            error = "part_settle_rejected"
            break
        settlements.append(settled)
    candidates = []
    if error is None and preflight:
        if (notify_spool.restore_pending(notify_spool.data_root(ledger)) is not None
                or cards.resend_exhausted(db, card["card_id"])):
            error = "preflight_replan_blocked"
        else:
            replacement = cards.issue_render(db, card["card_id"], cfg, now, candidates, force=True,
                                             _preflight_candidate=True)
            error = _seal_preflight_update(db, candidates, replacement, render, card, targets)
    elif (error is None and group_retry and card["delivery_state"] != "update_failed"
          and notify_spool.restore_pending(notify_spool.data_root(ledger)) is None
          and not cards.resend_exhausted(db, card["card_id"])):
        cards.issue_render(db, card["card_id"], cfg, now, candidates, force=True)
        error = _file_group_retry_error(db, render, card, candidates)
    if error is not None:
        db.execute("ROLLBACK TO part_resolution")
    db.execute("RELEASE part_resolution")
    if error is not None:
        return error, None, specs, None
    applied = {"outcome": "applied", "scope": stored_scope(render),
               "projects": card_projects(db, render, card), "part_state": settlements[0]["part_state"],
               "manifest_sha256": req["manifest_sha256"], "payload_sha256": req["payload_sha256"],
               "attempt_id": req["attempt_id"], "evidence": req["evidence"]}
    if preflight:
        applied.update(replacement_delivery_id=replacement,
                       replacement_manifest_sha256=payload_hash(candidates[0]),
                       content_basis="current_content")
        specs.extend(candidates)
        if len(plans) > 1:
            applied["resolved_parts"] = [
                {**plan, "part_state": item["part_state"],
                 "prior_remote_id": targets[plan["part_id"]]["prior_remote_id"]}
                for plan, item in zip(plans, settlements)]
    if group_retry:
        specs.extend(candidates)
    if req["transport"] == "lineworks" and req["evidence"].get("proof") == "remote_absent":
        applied["evidence_limit"] = _LINEWORKS_ABSENT_LIMIT
    replan = None
    if (not preflight and not group_retry and not restored_group
            and card is not None and card["delivery_state"] != "update_failed"
            and notify_spool.restore_pending(notify_spool.data_root(ledger)) is None
            and not cards.resend_exhausted(db, card["card_id"])):
        # issued by the caller after its receipt: a manual edit proof reads that receipt
        replan = (card["card_id"], req["result"] == "mark_not_sent")
    return None, applied, specs, replan



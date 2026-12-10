"""Writer-side settlement of notification holds that recorded evidence can prove without a human.

Two hold families are settled here, each at most once per target, through the
same verification and settlement bodies the human recovery commands use:

* a Slack attachment caption part left ``unknown`` by the worker's pre-send
  refusal (``edit_target_unverified`` / ``edit_history_unverified``) is settled
  ``not_sent`` when its journal proves no API call was made, and the card is
  re-planned from current content;
* a Slack update held for ``attachment_upload_identity_unverified`` whose every
  held file has exactly one recorded remote file in the card's thread is
  re-sealed as ``edit_only`` reuse of that file. The worker's existing check
  before any write (files.info owner, name, size and hash for a card file group;
  the thread's own post for a caption edit) is the machine verification: a match
  is delivered and becomes a sealed identity, a mismatch is refused unwritten.

Anything not proven, or already tried once, stays on the human approval path.
No Slack call, spec field or part kind is added: the workers are unchanged.
"""
from __future__ import annotations

import json
import time
import uuid

from mcs_util import canonical, payload_hash, strict_json
import notify_attachment_confirm
import notify_cards as cards
import notify_journal
import notify_recovery as recovery
import notify_spool
from notify_tracking_ack import AUTO_ACTOR as ACTOR
from notify_scope import (card_row, delivery_scope, render_row, scope_keys_allowed, scope_matches,
                          stored_scope)

PART_KIND = "notify.auto_part_resolve"
PROBE_KIND = "notify.attachment_identity_probe"
CARD_LIMIT = 5
# the same read bounds as the human journal check (card_part_check)
JOURNAL_DEADLINE_S = recovery._CARD_PART_CHECK_DEADLINE_S
JOURNAL_MAX_BYTES = recovery._CARD_PART_CHECK_MAX_BYTES
JOURNAL_MAX_ROWS = recovery._CARD_PART_CHECK_MAX_ROWS
_PROOF_METHOD = "writer_journal_check"
_PROBE_ERROR = "attachment_upload_identity_unverified"
# conditions that may clear by the next pass: never spend the one attempt on them
_TRANSIENT = ("journal_unverifiable", "preflight_replan_blocked")
_PLAN_KEYS = ("delivery_id", "part_id", "attempt_id", "manifest_sha256", "payload_sha256", "prior_remote_id")


def run(ledger, cfg, now=None, *, limit=CARD_LIMIT) -> dict:
    """Settle up to ``limit`` cards per hold family; returns counts only.

    Shares the ``auto_recovery.enabled`` switch (default on) with the other
    proof-only notification repair. Nothing is tried while a restore is
    pending or the journal is unreadable, incomplete or over the read bounds;
    ``held_back`` counts a pass stopped by the journal with candidates waiting,
    so a stalled pass is told apart from having nothing to do."""
    counts = {"part_resolved": 0, "part_rejected": 0, "probe_sealed": 0, "probe_rejected": 0,
              "held_back": 0}
    section = cfg.get("auto_recovery", {}) if isinstance(cfg, dict) else {}
    if type(section) is not dict or section.get("enabled", True) is not True:
        return counts
    db = cards.connection(ledger)
    now = time.time() if now is None else now
    specs = []
    root = notify_spool.data_root(ledger)
    scope = delivery_scope(cfg)
    if scope is None:
        return counts  # only the configured destination's cards are addressed
    # A pass whose only candidates are held renders the journal contradicts can
    # settle nothing. Find that out before taking the write lock, so such a hold
    # does not make every tick read the journal while other writers wait. What is
    # applied is still decided from a fresh read under the lock below.
    if not _candidates(db, ledger, root, limit, scope, counts):
        return counts
    with db:
        db.execute("BEGIN IMMEDIATE")
        found = _candidates(db, ledger, root, limit, scope, counts)
        if not found:
            return counts
        parts, probes, evidence = found
        for plan in parts:
            outcome = _auto_part(db, ledger, cfg, now, plan, evidence, specs)
            if outcome:
                counts["part_" + outcome] += 1
        for delivery_id, plans in probes:
            outcome = _auto_probe(db, ledger, now, delivery_id, plans, evidence, specs)
            if outcome:
                counts["probe_" + outcome] += 1
        if any(counts.values()):
            cards.mark_snapshot_dirty(db)
    if specs:
        notify_spool.publish_specs(db, notify_spool.notify_dirs(root), specs, now)
    return counts


def _candidates(db, ledger, root, limit, scope, counts):
    """(parts, probes, journal evidence) a pass can act on, or None.

    None also when a restore is pending or the journal cannot be trusted
    (``held_back``). A held render the journal contradicts is left to a human
    and does not use a slot."""
    if notify_spool.restore_pending(root) is not None:
        return None
    tried_cache = {}
    parts = _preflight_candidates(db, limit, scope, tried_cache=tried_cache)
    probes = _probe_candidates(db, limit, scope, tried_cache=tried_cache)
    if not parts and not probes:
        return None
    journal_state, scanned = notify_journal.scan_state(
        notify_spool.notify_dirs(root), deadline=time.monotonic() + JOURNAL_DEADLINE_S,
        max_bytes=JOURNAL_MAX_BYTES, max_rows=JOURNAL_MAX_ROWS)
    if journal_state in ("unreadable", "read_limited"):
        counts["held_back"] = 1  # too large or unreadable: nothing is concluded from it
        return None
    evidence = (scanned, journal_state == "incomplete")
    if evidence[1]:
        counts["held_back"] = 1  # a torn journal line anywhere is retried, never a rejection
        return None
    probes = _probe_candidates(db, limit, scope, lambda delivery_id: recovery.identity_journal_error(
        ledger, delivery_id, journal_evidence=evidence), tried_cache=tried_cache)
    if not parts and not probes:
        return None
    return parts, probes, evidence


def _command_id(kind, card_id, targets) -> str:
    # Deterministic: the same targets can only ever be tried once.
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "mcs:" + canonical(
        {"kind": kind, "card_id": card_id, "targets": targets}).decode()))


def _digest(receipt) -> str:
    return payload_hash({key: receipt.get(key) for key in ("kind", "card_id", "targets", "plans", "scope")})


def _tried_targets_by_kind(db, kind):
    """Earlier automatic targets by card for ``kind``; a card maps to None when one is unreadable."""
    by_card = {}
    for card_id, raw in db.execute(
            "SELECT json_extract(receipt_json,'$.card_id'),json_extract(receipt_json,'$.targets') "
            "FROM command_receipts WHERE CASE WHEN json_valid(receipt_json) "
            "THEN json_extract(receipt_json,'$.kind')=? ELSE 0 END", (kind,)):
        if by_card.get(card_id) is None and card_id in by_card:
            continue
        try:
            by_card.setdefault(card_id, set()).update(tuple(target) for target in json.loads(raw))
        except (TypeError, ValueError):
            by_card[card_id] = None
    return by_card


def _tried_targets(db, kind, card_id):
    """Targets earlier automatic receipts of ``kind`` covered for the card, or
    None when one is unreadable (which never licenses a retry)."""
    return _tried_targets_by_kind(db, kind).get(card_id, set())


def _tried_covers(db, kind, card_id, targets, cache) -> bool:
    if db.execute("SELECT 1 FROM command_receipts WHERE command_id=? LIMIT 1",
                  (_command_id(kind, card_id, targets),)).fetchone():
        return True
    if kind not in cache:
        cache[kind] = _tried_targets_by_kind(db, kind)
    return _covers(cache[kind].get(card_id, set()), targets)


def _covers(seen, targets) -> bool:
    """True when ``seen`` (from _tried_targets) covers any target."""
    return seen is None or bool(seen & {tuple(target) for target in targets})


def _record(db, kind, card_id, targets, now, receipt) -> None:
    command_id = _command_id(kind, card_id, targets)
    receipt = {"kind": kind, "command_id": command_id, "actor": ACTOR, "human_confirmed": False,
               "card_id": card_id, "targets": targets, "processed_at": now, **receipt}
    db.execute("INSERT INTO command_receipts VALUES(?,?,?,?,?,?,?)",
               (command_id, _digest(receipt), None, None, receipt["outcome"],
                canonical(receipt).decode(), now))


def _card_open(db, card_id, scope) -> bool:
    """A live, unrevoked card of the configured destination that no attempt owns."""
    card = card_row(db, card_id)
    return (card is not None and card["revoked_at"] is None and scope_matches(card, scope)
            and card["delivery_state"] in ("delivered", "update_failed")
            and not cards.unsettled_attempt(db, card_id)
            and not cards._restore_hold_active(db, card_id=card_id))


# --- (c) pre-send refusals ------------------------------------------------

def _preflight_candidates(db, limit, scope, *, tried_cache=None) -> list:
    """One full plan (with related parts) per open card whose latest render holds a refusal."""
    if tried_cache is None:
        tried_cache = {}
    rows = db.execute(
        "SELECT p.delivery_id,p.part_id,r.card_id FROM notification_render_parts p "
        "JOIN notification_renders r ON r.delivery_id=p.delivery_id "
        "WHERE r.transport='slack' AND r.op='update' AND r.card_id IS NOT NULL "
        "AND p.kind='attachment_part' AND p.state='unknown' AND p.error_code IN (?,?) "
        "ORDER BY r.card_id,p.delivery_id,p.part_id", recovery.PREFLIGHT_ERRORS).fetchall()
    plans, seen = [], set()
    for row in rows:
        if row["card_id"] in seen or len(plans) >= limit:
            continue
        seen.add(row["card_id"])
        if (not _card_open(db, row["card_id"], scope) or cards.resend_exhausted(db, row["card_id"])
                or any(item["state"] == "pending" for item in recovery._preflight_unsettled_parts(db, row["card_id"]))):
            continue
        plan = recovery.card_part_resolve_plan(db, row["delivery_id"], row["part_id"], include_related=True)
        if "error" in plan:
            continue
        targets = sorted([item["part_id"], item["prior_remote_id"]]
                         for item in [plan, *plan.get("related_plans", ())])
        if not _tried_covers(db, PART_KIND, row["card_id"], targets, tried_cache):
            plans.append({**plan, "_card_id": row["card_id"], "_targets": targets})
    return plans


def _auto_part(db, ledger, cfg, now, plan, evidence, specs):
    card_id, targets = plan.pop("_card_id"), plan.pop("_targets")
    req = {**plan, "result": "mark_not_sent",
           "evidence": {"method": _PROOF_METHOD, "ref": "notify_auto_verify",
                        "proof": recovery.PREFLIGHT_PROOF}}
    db.execute("SAVEPOINT auto_part")
    error, applied, new_specs, _ = recovery.resolve_parts(ledger, req, cfg, now, journal_evidence=evidence)
    if error is not None:
        db.execute("ROLLBACK TO auto_part")
    db.execute("RELEASE auto_part")
    if error in _TRANSIENT:
        return None
    render = render_row(db, plan["delivery_id"])
    receipt = {"delivery_id": plan["delivery_id"], "part_id": plan["part_id"],
               "scope": stored_scope(render),
               "plans": [{key: item.get(key) for key in _PLAN_KEYS}
                         for item in [plan, *plan.get("related_plans", ())]]}
    receipt.update(applied if error is None else {"outcome": "rejected", "error": error})
    _record(db, PART_KIND, card_id, targets, now, receipt)
    specs.extend(new_specs)
    return "resolved" if error is None else "rejected"


def part_resolution_witness(saved, row):
    """The stored automatic receipt that settled ``row`` not_sent, or None.

    ``saved`` is a command_receipts row and ``row`` a not_sent part joined with
    its render (as notify_tracking_ack binds it). The receipt is trusted only
    when its command id and digest recompute from its own targets and plans and
    one plan names exactly this part, attempt, manifest and payload."""
    try:
        receipt = strict_json(saved["receipt_json"])
        if (not isinstance(receipt, dict) or receipt.get("kind") != PART_KIND
                or receipt.get("outcome") != "applied" or receipt.get("part_state") != "not_sent"
                or receipt.get("human_confirmed") is not False or receipt.get("actor") != ACTOR
                or receipt.get("command_id") != saved["command_id"]
                or _command_id(PART_KIND, receipt.get("card_id"), receipt.get("targets")) != saved["command_id"]
                or _digest(receipt) != saved["payload_hash"]
                or not scope_keys_allowed(receipt.get("scope"))
                or not scope_matches(row, receipt["scope"])):
            return None
        plans = [plan for plan in receipt["plans"] if isinstance(plan, dict)
                 and plan.get("delivery_id") == row["delivery_id"] and plan.get("part_id") == row["part_id"]]
        if (len(plans) != 1 or plans[0].get("attempt_id") != row["part_attempt"]
                or plans[0].get("manifest_sha256") != row["payload_hash"]
                or plans[0].get("payload_sha256") != row["payload_sha256"]
                or [row["part_id"], plans[0].get("prior_remote_id")] not in receipt["targets"]):
            return None
        return receipt
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
        return None


# --- (b) attachment identity holds ----------------------------------------

def _probe_candidates(db, limit, scope, journal_blocked=lambda delivery_id: False, *, tried_cache=None) -> list:
    """(delivery_id, identity plans) for held latest updates of open cards whose every file has one remote."""
    if tried_cache is None:
        tried_cache = {}
    rows = db.execute(
        "SELECT DISTINCT r.delivery_id,r.card_id FROM notification_renders r "
        "JOIN notification_render_parts p ON p.delivery_id=r.delivery_id "
        "WHERE r.transport='slack' AND r.op='update' AND r.state='held' AND r.parts_state='held' "
        "AND r.card_id IS NOT NULL AND p.kind='attachment_part' AND p.state='held' AND p.error_code=? "
        "ORDER BY r.card_id,r.delivery_id", (_PROBE_ERROR,)).fetchall()
    found = []
    for row in rows:
        if len(found) >= limit:
            break
        latest = recovery.latest_delivery_id(db, row["card_id"])
        card = card_row(db, row["card_id"])
        if (latest is None or latest["delivery_id"] != row["delivery_id"]
                or not _card_open(db, row["card_id"], scope) or recovery.identity_confirm_blocked(db, card)):
            continue
        plans = _probe_plans(db, row["delivery_id"])
        if (plans and not journal_blocked(row["delivery_id"])
                and not _tried_covers(db, PROBE_KIND, row["card_id"], _probe_targets(plans), tried_cache)):
            found.append((row["delivery_id"], plans))
    return found


def _probe_plans(db, delivery_id):
    """Identity plans for every attachment of a held render the worker can verify, else None.

    Every part must be held for this reason alone. A grouped render verifies
    each reused file by files.info (owner, name, size, Slack's hash when it has
    one) before attaching it; an ungrouped one by the thread's own post before
    editing its caption, so it needs one. Only the collected identity is read:
    no approval request is built, so the card's source fingerprint is not."""
    from mcs_util import loads_dict
    render = render_row(db, delivery_id)
    spec = loads_dict(render["spec_json"])
    manifest = ((spec or {}).get("parts") or {}).get("manifest")
    if not isinstance(manifest, list) or payload_hash(spec) != render["payload_hash"]:
        return None
    if db.execute("SELECT 1 FROM notification_render_parts WHERE delivery_id=? AND (state!='held' "
                  "OR attempt_id IS NOT NULL OR kind NOT IN ('card','thread') AND error_code IS NOT ?) LIMIT 1",
                  (delivery_id, _PROBE_ERROR)).fetchone():
        return None
    grouped = ((spec.get("parts") or {}).get("slack") or {}).get("file_group") is True
    plans = []
    for part in manifest:
        if not isinstance(part, dict) or part.get("kind") != "attachment_part":
            continue
        if (part.get("unavailable") is True or part.get("broadcast") is True
                or not grouped and not part.get("caption")):
            return None
        plan = notify_attachment_confirm.held_attachment_identity(db, delivery_id, part.get("part_id"))
        if "error" in plan:
            return None
        plans.append(plan)
    return plans or None


def _probe_targets(plans) -> list:
    return sorted([plan["attachment_id"], plan["sha256"], plan["remote_id"]] for plan in plans)


def _auto_probe(db, ledger, now, delivery_id, plans, evidence, specs):
    render = render_row(db, delivery_id)
    card = card_row(db, render["card_id"])
    if recovery.identity_journal_error(ledger, delivery_id, journal_evidence=evidence):
        return None  # a journal row for the held render: left to a human
    targets = _probe_targets(plans)
    confirmed = {(plan["attachment_id"], plan["sha256"], plan["bytes"]): (plan["remote_id"], plan["name"])
                 for plan in plans}
    db.execute("SAVEPOINT auto_probe")
    sealed = recovery.seal_identity_update(db, delivery_id, card, confirmed)
    if sealed is None:
        db.execute("ROLLBACK TO auto_probe")
    db.execute("RELEASE auto_probe")
    receipt = {"delivery_id": delivery_id, "manifest_sha256": render["payload_hash"],
               "scope": stored_scope(render)}
    if sealed is None:
        receipt.update(outcome="rejected", error="probe_seal_unsafe")
    else:
        receipt.update(outcome="applied", replan="sealed",
                       replacement_manifest_sha256=payload_hash(sealed),
                       parts=[{key: plan[key] for key in ("part_id", "attachment_id", "sha256", "bytes",
                                                          "name", "remote_id", "history_sha256")}
                              for plan in plans])
        specs.append(sealed)
    _record(db, PROBE_KIND, card["card_id"], targets, now, receipt)
    return "sealed" if sealed is not None else "rejected"

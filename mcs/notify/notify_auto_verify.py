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

from mcs_util import canonical, payload_hash
import notify_cards as cards
import notify_journal
import notify_recovery as recovery
import notify_spool
from notify_tracking_ack import AUTO_ACTOR as ACTOR
from notify_scope import card_row, render_row, stored_scope

PART_KIND = "notify.auto_part_resolve"
PROBE_KIND = "notify.attachment_identity_probe"
CARD_LIMIT = 5
_PROOF_METHOD = "writer_journal_check"
_PROBE_ERROR = "attachment_upload_identity_unverified"


def run(ledger, cfg, now=None, *, limit=CARD_LIMIT) -> dict:
    """Settle up to ``limit`` cards per hold family; returns counts only.

    Shares the ``auto_recovery.enabled`` switch (default on) with the other
    proof-only notification repair."""
    counts = {"part_resolved": 0, "part_rejected": 0, "probe_sealed": 0, "probe_rejected": 0}
    section = cfg.get("auto_recovery", {}) if isinstance(cfg, dict) else {}
    if type(section) is not dict or section.get("enabled", True) is not True:
        return counts
    db = cards.connection(ledger)
    now = time.time() if now is None else now
    specs = []
    root = notify_spool.data_root(ledger)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if notify_spool.restore_pending(root) is not None:
            return counts
        parts = _preflight_candidates(db, limit)
        probes = _probe_candidates(db, limit)
        if not parts and not probes:
            return counts
        try:
            evidence = notify_journal.scan_journals(notify_spool.notify_dirs(root))
        except OSError:
            return counts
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


def _command_id(kind, card_id, targets) -> str:
    # Deterministic: the same targets can only ever be tried once.
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "mcs:" + canonical(
        {"kind": kind, "card_id": card_id, "targets": targets}).decode()))


def _tried(db, kind, card_id, targets) -> bool:
    """True when an earlier automatic receipt of ``kind`` covered any target."""
    wanted = {tuple(target) for target in targets}
    for (raw,) in db.execute(
            "SELECT json_extract(receipt_json,'$.targets') FROM command_receipts "
            "WHERE CASE WHEN json_valid(receipt_json) THEN json_extract(receipt_json,'$.kind')=? "
            "AND json_extract(receipt_json,'$.card_id')=? ELSE 0 END", (kind, card_id)):
        try:
            seen = {tuple(target) for target in json.loads(raw)}
        except (TypeError, ValueError):
            return True  # an unreadable earlier receipt never licenses a retry
        if seen & wanted:
            return True
    return False


def _record(db, kind, card_id, targets, now, receipt) -> None:
    command_id = _command_id(kind, card_id, targets)
    receipt = {"kind": kind, "command_id": command_id, "actor": ACTOR, "human_confirmed": False,
               "card_id": card_id,
               "targets": targets, "processed_at": now, **receipt}
    digest = payload_hash({"kind": kind, "card_id": card_id, "targets": targets})
    db.execute("INSERT INTO command_receipts VALUES(?,?,?,?,?,?,?)",
               (command_id, digest, None, None, receipt["outcome"], canonical(receipt).decode(), now))


# --- (c) pre-send refusals ------------------------------------------------

def _preflight_candidates(db, limit) -> list:
    """One full plan (with related parts) per card whose latest render holds a refusal."""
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
        plan = recovery.card_part_resolve_plan(db, row["delivery_id"], row["part_id"], include_related=True)
        if "error" in plan:
            continue
        targets = sorted([item["part_id"], item["prior_remote_id"]]
                         for item in [plan, *plan.get("related_plans", ())])
        if not _tried(db, PART_KIND, row["card_id"], targets):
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
    receipt = {"delivery_id": plan["delivery_id"], "part_id": plan["part_id"]}
    receipt.update(applied if error is None else {"outcome": "rejected", "error": error})
    _record(db, PART_KIND, card_id, targets, now, receipt)
    specs.extend(new_specs)
    return "resolved" if error is None else "rejected"


# --- (b) attachment identity holds ----------------------------------------

def _probe_candidates(db, limit) -> list:
    """(delivery_id, identity plans) for held latest updates whose every held file has one remote."""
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
        if latest is None or latest["delivery_id"] != row["delivery_id"]:
            continue
        plans = _probe_plans(db, row["delivery_id"])
        if plans and not _tried(db, PROBE_KIND, row["card_id"], _probe_targets(plans)):
            found.append((row["delivery_id"], plans))
    return found


def _probe_plans(db, delivery_id):
    """Identity plans for every attachment of a held render the worker can verify, else None.

    A grouped render verifies each reused file by files.info (owner, name, size,
    hash) before attaching it; an ungrouped one by the thread's own post before
    editing its caption, so it needs one."""
    from mcs_util import loads_dict
    render = render_row(db, delivery_id)
    spec = loads_dict(render["spec_json"])
    manifest = ((spec or {}).get("parts") or {}).get("manifest")
    if not isinstance(manifest, list) or payload_hash(spec) != render["payload_hash"]:
        return None
    grouped = ((spec.get("parts") or {}).get("slack") or {}).get("file_group") is True
    plans = []
    for part in manifest:
        if not isinstance(part, dict) or part.get("kind") != "attachment_part":
            continue
        if part.get("unavailable") is True or not grouped and not part.get("caption"):
            return None
        plan = recovery.attachment_identity_confirm_plan(db, delivery_id, part.get("part_id"))
        if "error" in plan:
            return None
        plans.append(plan)
    return plans or None


def _probe_targets(plans) -> list:
    return sorted([plan["attachment_id"], plan["sha256"], plan["remote_id"]] for plan in plans)


def _auto_probe(db, ledger, now, delivery_id, plans, evidence, specs):
    render = render_row(db, delivery_id)
    card = card_row(db, render["card_id"])
    if recovery.identity_confirm_unsafe(db, ledger, card, delivery_id, journal_evidence=evidence):
        return None  # transient or contradicted: retried later, or left to a human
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

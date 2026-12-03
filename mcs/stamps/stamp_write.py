"""Own confirmed stamp intent, admission and restore-safe single-attempt execution.

Read and formatting contracts live beside this module. The caller supplies the
writer connection, live configuration, runtime data root and authenticated adapter.
Admission shares the command receipt transaction; network runs only after commit
under the collector's run lock. External attempt witnesses survive DB restoration.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import uuid

from mcs_contract import MCSError
from mcs_util import canonical, payload_hash, positive, valid_hash, valid_text
from message_observations import decode_metadata, get_message_metadata
import notify_scope
from safe_io import (STAGING_PREFIXES, STAGING_SUFFIX, atomic_write, fsync_dir,
                     publish_new_bytes, read_private_bytes)
from stamp_contract import REACTION_LABELS, STAMP_EMOJI, normalize_reactions, options
import stamp_contract
import mcs_account

KIND = "mcs_stamp_operation_v1"
INSTANCE_KIND = "mcs_stamp_instance_v1"
MAX_SCOPE_OPERATIONS = 512
MAX_FORM_POSTS = 20
INTENT_MAX_AGE_S = 1200  # One 10-minute collection interval plus bounded collection time.
TERMINAL = frozenset({"confirmed", "rejected"})
_TOKEN = re.compile(r"[0-9a-f]{32}")
# Bounded publish backoff: n-th failed publication waits 60s * 2**(n-1), capped.
PUBLISH_BACKOFF_BASE_S = 60
PUBLISH_BACKOFF_CAP_S = 3600
# Reconciliation is GET-only and ends one hour after the send attempt; records
# written before attempt timestamps existed get the same hour from the first
# post-upgrade check that can save the field.
RECONCILE_WINDOW_S = 3600
# SQL mirror of _publish_state's due rule: rows predating retry bookkeeping are
# due from creation; corrupt due values are due now rather than hidden forever.
_PUBLISH_DUE = ("CASE WHEN json_type(content,'$.publish_next_at') IN ('integer','real') "
                "AND json_extract(content,'$.publish_next_at') >= 0 "
                "AND json_extract(content,'$.publish_next_at') <= ? "
                "THEN json_extract(content,'$.publish_next_at') "
                "WHEN json_extract(content,'$.publish_next_at') IS NULL THEN created_at "
                "ELSE ? END")


class StampRefused(ValueError):
    """A module-owned rejection code safe for the operation receipt."""


def enabled(cfg, actor=None):
    value = options(cfg)
    # On by default once the MCS account and at least one operator are
    # configured; `"enabled": false` turns it off. Neither identity is ever
    # guessed. The execution account resolves through the canonical
    # mcs_account_user_id binding (legacy stamps.account_user_id alias still
    # counts); a conflicted binding yields no account and keeps writes off.
    # External-chat actors are enabled only for the current interactive
    # transport; homecare actors belong to the local screen and never
    # arrive from chat cards.
    if (value.get("enabled", True) is not True or mcs_account.account_user_id(cfg) is None
            or not notify_scope.interactive_enabled(cfg)):
        return False
    transport = notify_scope.active_transport(cfg)
    allowed = {a for a in stamp_contract.operator_set(value)
               if not a.startswith("homecare:") and a.split(":", 1)[0] == transport}
    if not allowed:
        return False
    return actor is None or actor in allowed


def _own(metadata):
    at = metadata.get("reactions_observed_at")
    if (metadata.get("reactions_status") != "observed" or metadata.get("last_error")
            or type(at) not in (int, float) or not math.isfinite(at) or at <= 0):
        return {"type": None, "state": "unknown", "observed_at": None}
    try:
        rows = normalize_reactions(metadata.get("reactions"))
    except ValueError:
        return {"type": None, "state": "unknown", "observed_at": None}
    own = [r["type"] for r in rows if r["self_reacted"]]
    if len(own) > 1 or any(k not in REACTION_LABELS for k in own):
        return {"type": None, "state": "unknown", "observed_at": at}
    return {"type": own[0] if own else None, "state": "observed", "observed_at": at}


def _latest(db, mid):
    row = db.execute("SELECT content FROM artifacts WHERE kind=? AND message_id=? "
                     "ORDER BY artifact_id DESC LIMIT 1", (KIND, mid)).fetchone()
    return json.loads(row[0]) if row else None


def configured(cfg) -> bool:
    """Whether stamp sending has any operator at all — chat-transport or resident-screen —
    so periodic processing runs the drain for homecare-only setups too."""
    return enabled(cfg) or _any_local_operator(cfg)


def _local_operators(cfg) -> frozenset | None:
    """The configured homecare operators, or ``None`` when local sending is off:
    a stamps section the validator rejects, stamps disabled, or no bound account."""
    value = options(cfg)
    if not value or value.get("enabled", True) is not True \
            or mcs_account.account_user_id(cfg) is None:
        return None
    return frozenset(a for a in stamp_contract.operator_set(value) if a.startswith("homecare:"))


def _any_local_operator(cfg) -> bool:
    """Whether any homecare operator is configured, so the drain runs even with no chat operator."""
    return bool(_local_operators(cfg))


def local_send_problem(cfg, actor) -> str | None:
    """``None`` when the resident-screen operator may send, else the fixed reason:
    ``unavailable`` (no usable configuration) / ``sending_disabled`` (account unbound,
    stamps off or a stamps section the validator rejects) / ``not_operator`` (the
    staff member is not a registered operator)."""
    if not isinstance(cfg, dict):
        return "unavailable"
    operators = _local_operators(cfg)
    if operators is None:
        return "sending_disabled"
    return None if isinstance(actor, str) and actor in operators else "not_operator"


def enabled_local(cfg, actor) -> bool:
    """Whether a homecare staff member may send stamps through the resident local screen.

    Unlike the chat-transport path there is no interactive transport to match: the
    resident screen is its own authenticated surface.  The actor must be an explicit
    ``homecare:<staff_id>`` entry of the configured operators and the execution
    account must be bound."""
    return local_send_problem(cfg, actor) is None


def validate_local_operation(req, base):
    """The resident-screen stamp command: server-resolved homecare actor, no card or token."""
    fields = {"message_id", "source_hash", "expected_own", "reason", "mcs_user_id", "op",
              "reaction_type", "confirmed_at"}
    if req.keys() - (base | fields):
        return "unknown_field"
    if any(not positive(req.get(k)) for k in ("project_id", "message_id", "mcs_user_id")):
        return "stamp_target_invalid"
    if not isinstance(req.get("actor"), str) or not stamp_contract.valid_actor(req["actor"]) \
            or not req["actor"].startswith("homecare:"):
        return "stamp_not_allowed"
    if not valid_hash(req.get("source_hash")):
        return "stamp_target_invalid"
    if not valid_text(req.get("reason"), 200):
        return "reason_required"
    at = req.get("confirmed_at")
    if type(at) not in (int, float) or not math.isfinite(at) or at <= 0:
        return "stamp_target_invalid"
    own = req.get("expected_own")
    if (not isinstance(own, dict) or set(own) != {"type", "observed_at"}
            or (own["type"] is not None and (not isinstance(own["type"], str)
                                             or own["type"] not in REACTION_LABELS))
            or type(own["observed_at"]) not in (int, float)
            or not math.isfinite(own["observed_at"]) or own["observed_at"] <= 0):
        return "stamp_observation_required"
    if req.get("op") == "add":
        return (None if isinstance(req.get("reaction_type"), str)
                and req["reaction_type"] in REACTION_LABELS else "stamp_type_invalid")
    if req.get("op") == "cancel" and "reaction_type" not in req and own["type"] is not None:
        return None
    return "stamp_operation_invalid"


def form(db, card, cfg, actor, now, token) -> dict:
    """Read selectable posts from the exact rendered manifest on a borrowed snapshot."""
    if not enabled(cfg, actor):
        return {"error": "stamp_not_allowed"}
    if card["kind"] != "thread" or card["delivery_state"] == "revoked":
        return {"error": "stamp_target_invalid"}
    patient = db.execute("SELECT is_archived FROM patients WHERE project_id=?", (card["project_id"],)).fetchone()
    tok = db.execute("SELECT * FROM notification_action_tokens WHERE token=?", (token,)).fetchone()
    if (patient is None or patient[0] or tok is None or tok["action"] not in ("stamp", "stamp_press")
            or tok["card_id"] != card["card_id"]):
        return {"error": "stamp_target_invalid"}
    if tok["expires_at"] <= now:
        return {"error": "token_expired"}
    scope = notify_scope.delivery_scope(cfg)
    if scope is None or not notify_scope.scope_matches(card, scope):
        return {"error": "scope_mismatch"}
    manifest = db.execute("SELECT shown FROM notification_view_manifests WHERE manifest_id=? "
                          "AND card_id=? AND source_generation=?", (tok["need_manifest_id"],
                          card["card_id"], tok["need_source_gen"])).fetchone()
    try:
        mids = json.loads(manifest[0]) if manifest else []
    except (ValueError, TypeError):
        mids = []
    if not isinstance(mids, list) or any(not positive(m) for m in mids):
        return {"error": "stamp_target_invalid"}
    posts = []
    for mid in mids[:MAX_FORM_POSTS]:
        row = db.execute("SELECT message_id,parent_id,body_state,content_hash,posted_at,sender_name "
                         "FROM messages WHERE message_id=? AND project_id=?", (mid, card["project_id"])).fetchone()
        if (row is None or row["body_state"] != "full" or not valid_hash(row["content_hash"])
                or row["parent_id"] != (None if mid == card["root_message_id"] else card["root_message_id"])):
            continue
        own = _own(get_message_metadata(db, mid))
        prior = _latest(db, mid)
        if prior and prior.get("state") not in TERMINAL:
            own["state"] = "pending"
        at = row["posted_at"] or ""
        attached = db.execute("SELECT 1 FROM attachments WHERE message_id=? LIMIT 1", (mid,)).fetchone()
        # The sender tells same-minute replies apart; the existing layout is kept
        # (LINE WORKS numbers choices itself, so the label carries no number).
        sender = " ".join(str(row["sender_name"] or "").split())[:12]
        posts.append({"opt": f"p{len(posts) + 1}", "message_id": mid,
                      "source_hash": row["content_hash"], "own": own,
                      "label": f"{at[5:16].replace('T', ' ')} "
                               + ("根元" if mid == card["root_message_id"] else "返信")
                               + (f" {sender}" if sender else "")
                               + ("（添付あり）" if attached else "")})
    if not posts:
        return {"error": "stamp_target_invalid"}
    # types keep MCS's own order and names; emoji is a separate key so older UIs ignore it.
    result = {"posts": posts, "types": [list(kv) for kv in REACTION_LABELS.items()],
              "emoji": dict(STAMP_EMOJI),
              "project_id": card["project_id"], "card_id": card["card_id"], "token": token,
              "mcs_user_id": mcs_account.account_user_id(cfg)}
    # Other posts' re-observation must not void a confirm: the selected post's
    # own state is matched separately against expected_own at admission.
    result["form_hash"] = _form_hash(result)
    return result


def _form_hash(value, *, legacy=False):
    excluded = {"own"} if legacy else {"own", "source_hash", "label"}
    return payload_hash({**{k: v for k, v in value.items() if k != "form_hash"}, "posts": [
        {k: v for k, v in post.items() if k not in excluded} for post in value["posts"]]})


def refresh_rejected(ledger, req, result, cfg, now=None):
    """Refresh an authorized stale stamp card without replacing its rejected intent."""
    if (result.get("outcome") != "rejected"
            or result.get("error") not in {"stale_source", "source_changed", "stamp_target_changed", "stamp_own_changed"}
            or not enabled(cfg, req.get("actor"))):
        return result
    try:
        now = time.time() if now is None else now
        db = ledger.db
        tok = db.execute("SELECT * FROM notification_action_tokens WHERE token=?",
                         (req.get("token"),)).fetchone()
        if tok is None or tok["action"] not in {"stamp", "stamp_press"} or tok["expires_at"] <= now:
            return result
        card = notify_scope.card_row(db, tok["card_id"])
        scope = notify_scope.delivery_scope(cfg)
        if (card is None or card["kind"] != "thread" or card["delivery_state"] == "revoked"
                or scope is None or not notify_scope.scope_matches(card, scope)
                or req.get("card_id", card["card_id"]) != card["card_id"]
                or req.get("project_id", card["project_id"]) != card["project_id"]):
            return result
        patient = db.execute("SELECT is_archived FROM patients WHERE project_id=?",
                             (card["project_id"],)).fetchone()
        mid = req.get("message_id", card["root_message_id"])
        member = db.execute("SELECT 1 FROM messages WHERE message_id=? AND project_id=? "
                            "AND (message_id=? OR parent_id=?)", (mid, card["project_id"],
                            card["root_message_id"], card["root_message_id"])).fetchone()
        if patient is None or patient[0] or member is None:
            return result
        import notify_cards
        notify_cards.rerender_message_cards(ledger, cfg, card["project_id"], mid, now=now)
        return {**result, "stamp_reselect": True}
    except Exception as exc:
        # Rendering is best effort; the original refusal remains authoritative.
        return {**result, "rerender_error": type(exc).__name__}


def validate_operation(req, base):
    fields = {"card_id", "token", "message_id", "source_hash", "form_hash", "expected_own",
              "reason", "mcs_user_id", "op", "reaction_type", "confirmed_at"}
    if req.keys() - (base | fields):
        return "unknown_field"
    if any(not positive(req.get(k)) for k in ("card_id", "message_id", "mcs_user_id")):
        return "stamp_target_invalid"
    if (not isinstance(req.get("token"), str) or _TOKEN.fullmatch(req["token"]) is None
            or not valid_hash(req.get("source_hash")) or not valid_hash(req.get("form_hash"))):
        return "stamp_target_invalid"
    if not valid_text(req.get("reason"), 200):
        return "reason_required"
    at = req.get("confirmed_at")
    # Absent only on envelopes from before confirmed_at existed; an explicit null is malformed.
    if "confirmed_at" in req and (type(at) not in (int, float) or not math.isfinite(at) or at <= 0):
        return "stamp_target_invalid"
    own = req.get("expected_own")
    if (not isinstance(own, dict) or set(own) != {"type", "observed_at"}
            or (own["type"] is not None and (not isinstance(own["type"], str)
                                             or own["type"] not in REACTION_LABELS))
            or type(own["observed_at"]) not in (int, float)
            or not math.isfinite(own["observed_at"]) or own["observed_at"] <= 0):
        return "stamp_observation_required"
    if req.get("op") == "add":
        return (None if isinstance(req.get("reaction_type"), str)
                and req["reaction_type"] in REACTION_LABELS else "stamp_type_invalid")
    if req.get("op") == "cancel" and "reaction_type" not in req and own["type"] is not None:
        return None
    return "stamp_operation_invalid"


def _private_dir(path):
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    meta = path.lstat()
    if not stat.S_ISDIR(meta.st_mode) or meta.st_mode & 0o077 or meta.st_uid != os.getuid():
        raise StampRefused("stamp_witness_invalid")
    # Repair a prior mkdir whose parent fsync failed before allowing any wire call.
    fsync_dir(path.parent)
    return path


def _json(path):
    from mcs_requests import parse_command
    value = parse_command(read_private_bytes(path))
    if not isinstance(value, dict):
        raise StampRefused("stamp_witness_invalid")
    return value


def _namespace(db, root, *, create=False):
    directory = Path(root) / "stamp_operations"
    saved = db.execute("SELECT content FROM artifacts WHERE kind=? ORDER BY artifact_id DESC LIMIT 1",
                       (INSTANCE_KIND,)).fetchone()
    if saved is not None:
        expected = json.loads(saved[0])["namespace"]
        if not isinstance(expected, str) or str(uuid.UUID(expected)) != expected:
            raise StampRefused("stamp_restore_hold")
        if _json(directory / "instance.json") != {"namespace": expected}:
            raise StampRefused("stamp_restore_hold")
        _private_dir(directory)
        return directory, expected
    if not create:
        raise StampRefused("stamp_restore_hold")
    _private_dir(directory)
    marker = directory / "instance.json"
    if not marker.exists():
        publish_new_bytes(marker, canonical({"namespace": str(uuid.uuid4())}))
    value = _json(marker)
    namespace = value.get("namespace")
    if set(value) != {"namespace"} or str(uuid.UUID(namespace)) != namespace:
        raise StampRefused("stamp_witness_invalid")
    fsync_dir(directory)
    # A DB copied with pre-existing operations needs its original namespace.
    if db.execute("SELECT 1 FROM artifacts WHERE kind=? LIMIT 1", (KIND,)).fetchone():
        raise StampRefused("stamp_restore_hold")
    db.execute("INSERT INTO artifacts(kind,content,meta,created_at) VALUES(?,?,'{}',?)",
               (INSTANCE_KIND, canonical(value).decode(), time.time()))
    return directory, namespace


def _live_post_state(db, req):
    """The live-ledger own-stamp state of the target post, or a refusal code."""
    row = db.execute("SELECT project_id, body_state, content_hash FROM messages WHERE message_id=?",
                     (req["message_id"],)).fetchone()
    if row is None or row["project_id"] != req["project_id"]:
        return None, "stamp_target_invalid"
    patient = db.execute("SELECT is_archived FROM patients WHERE project_id=?", (req["project_id"],)).fetchone()
    if patient is None or patient["is_archived"]:
        return None, "stamp_target_invalid"
    from message_observations import get_message_metadata
    meta = get_message_metadata(db, req["message_id"])
    try:
        rows = normalize_reactions(meta["reactions"]) if meta.get("reactions") is not None else None
    except (ValueError, TypeError, KeyError):
        rows = None
    if rows is None or meta.get("reactions_observed_at") is None:
        return {"type": None, "state": "unknown", "observed_at": None}, None
    own = [r["type"] for r in rows if r["self_reacted"]]
    if len(own) > 1 or any(k not in REACTION_LABELS for k in own):
        return {"type": None, "state": "unknown", "observed_at": None}, None
    return {"type": own[0] if own else None, "state": "observed",
            "observed_at": meta["reactions_observed_at"]}, None


def _check_live_intent_local(db, req, cfg, root, now, value):
    """Live re-verification for the resident-screen command: no card, no token, no form.

    The source hash stays what it was — audit evidence of what the operator saw —
    while the send decision uses only the live state."""
    if not enabled_local(cfg, req["actor"]) or mcs_account.account_user_id(cfg) != req["mcs_user_id"]:
        raise StampRefused("stamp_not_allowed")
    import notify_spool
    if notify_spool.restore_pending(root) is not None:
        raise StampRefused("stamp_restore_hold")
    if now - value["queued_at"] > INTENT_MAX_AGE_S:
        raise StampRefused("stamp_intent_expired")
    own, error = _live_post_state(db, req)
    if error is not None:
        raise StampRefused(error)
    if own["state"] != "observed":
        raise StampRefused("stamp_observation_required")
    if req["op"] == "cancel" and own["type"] is None:
        raise StampRefused("stamp_own_changed")


def enqueue_tx(db, req, cfg, root, now):
    """Validate and enqueue on the receipt owner's transaction; never perform HTTP."""
    if req["cmd"] == "ops.mcs_reaction_local":
        return _enqueue_local_tx(db, req, cfg, root, now)
    if not enabled(cfg, req["actor"]) or root is None:
        return "stamp_not_allowed", {}
    card = notify_scope.card_row(db, req["card_id"])
    if card is None:
        return "card_missing", {}
    current = form(db, card, cfg, req["actor"], now, req["token"])
    if current.get("error"):
        return current["error"], {}
    if req["mcs_user_id"] != current["mcs_user_id"]:
        return "stamp_account_mismatch", {}
    if req["project_id"] != current["project_id"]:
        return "scope_mismatch", {}
    post = next((p for p in current["posts"] if p["message_id"] == req["message_id"]), None)
    if post is None:
        return "stamp_target_invalid", {}
    if req["form_hash"] not in (current["form_hash"], _form_hash(current, legacy=True)):
        return "stamp_target_changed", {}
    if post["own"]["state"] == "pending":
        return "stamp_result_unknown", {}
    if post["own"]["state"] != "observed":
        return "stamp_observation_required", {}
    if (req["expected_own"]["type"] != post["own"]["type"]
            or post["own"]["observed_at"] < req["expected_own"]["observed_at"]):
        return "stamp_own_changed", {}
    try:
        directory, namespace = _namespace(db, root, create=True)
        _, witnesses = _scope_witnesses(directory, req, namespace)
        if len(witnesses) >= MAX_SCOPE_OPERATIONS:
            return "stamp_witness_capacity", {}
        if any(w["state"] not in TERMINAL for w in witnesses.values()):
            return "stamp_result_unknown", {}
    except StampRefused as exc:
        return str(exc), {}
    except (OSError, ValueError, KeyError, TypeError):
        return "stamp_restore_hold", {}
    # The intent ages from the human confirm, not from when the runner got to it.
    confirmed = req.get("confirmed_at", now)
    if not now - INTENT_MAX_AGE_S <= confirmed <= now + 60:
        return "stamp_intent_expired", {}
    value = {"request": req, "namespace": namespace, "state": "queued", "queued_at": min(confirmed, now),
             "frontier": payload_hash(witnesses)}
    db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,meta,created_at) "
               "VALUES(?,?,?,?,?,?)", (KIND, req["project_id"], req["message_id"],
               canonical(value).decode(), canonical({"command_id": req["command_id"]}).decode(), now))
    return None, {"cmd": req["cmd"], "stamp_state": "queued", "scheduled": True, "stamp_op": req["op"]}


def _scope_witnesses(directory, req, namespace):
    scope = _private_dir(directory / f"{req['project_id']}-{req['message_id']}-{req['mcs_user_id']}")
    found = {}
    with os.scandir(scope) as entries:
        for index, entry in enumerate(entries):
            if index >= MAX_SCOPE_OPERATIONS * 2:
                raise StampRefused("stamp_witness_capacity")
            if entry.name.startswith(STAGING_PREFIXES) and entry.name.endswith(STAGING_SUFFIX):
                # Unpublished safe_io staging may survive a crash; it grants no attempt.
                read_private_bytes(scope / entry.name)
                continue
            if len(found) >= MAX_SCOPE_OPERATIONS or not entry.name.endswith(".json"):
                raise StampRefused("stamp_witness_capacity")
            key = entry.name[:-5]
            try:
                value = _json(scope / entry.name) if str(uuid.UUID(key)) == key else {}
            except ValueError:    # a bad name or an unreadable/non-JSON record (StampRefused too)
                value = {}
            if (value.get("namespace") != namespace or value.get("command_id") != key
                    or value.get("scope") != [req[k] for k in ("project_id", "message_id", "mcs_user_id")]
                    or not valid_hash(value.get("payload_hash"))
                    or value.get("state") not in {"started", "unknown", "confirmed", "rejected"}
                    or not valid_text(value.get("error"), 64, nullable=True)):
                raise StampRefused("stamp_witness_invalid")
            found[key] = value
    return scope, found


def _approved(db, req):
    from mcs_requests import parse_command, validate
    try:
        if validate(req) is not None:
            return False
        row = db.execute("SELECT payload_hash,outcome,receipt_json FROM command_receipts "
                         "WHERE command_id=?", (req["command_id"],)).fetchone()
        if row is None or row["outcome"] != "applied" or row["payload_hash"] != payload_hash(req):
            return False
        receipt = parse_command(row["receipt_json"])
        return (isinstance(receipt, dict) and receipt.get("scheduled") is True
                and receipt.get("cmd") in ("ops.mcs_reaction", "ops.mcs_reaction_local") \
                and receipt.get("outcome") == "applied"
                and receipt.get("command_id") == req["command_id"]
                and receipt.get("payload_hash") == row["payload_hash"]
                and receipt.get("actor") == req["actor"] and receipt.get("project_id") == req["project_id"])
    except (ValueError, KeyError, TypeError):
        return False


def _save_outcome(ledger, artifact_id, value, state, error=None):
    settled = state in TERMINAL and value.get("state") != state
    value = {**value, "state": state, "error": error, "updated_at": time.time(),
             "result_published": False}
    if settled:
        # A newly settled result re-enters publication as a first attempt; the
        # same state's replay keeps the retry slot it already had.
        value["publish_attempts"] = 0
        value["publish_next_at"] = value["updated_at"]
    req = value["request"]
    if not _approved(ledger.db, req):
        raise StampRefused("stamp_receipt_invalid")
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET content=? WHERE artifact_id=? AND kind=?",
                          (canonical(value).decode(), artifact_id, KIND))
        row = ledger.db.execute("SELECT receipt_json FROM command_receipts WHERE command_id=?",
                                (req["command_id"],)).fetchone()
        if row:
            receipt = json.loads(row[0])
            receipt.update(stamp_state=state, stamp_error=error)
            ledger.db.execute("UPDATE command_receipts SET receipt_json=? WHERE command_id=?",
                              (canonical(receipt).decode(), req["command_id"]))
    return value


def receipt_result(receipt):
    """The answer a stamp receipt gives: an execution-time rejection ends the command as rejected."""
    result = dict(receipt)
    if result.get("stamp_state") == "rejected":
        result.update(outcome="rejected", error=result.get("stamp_error") or "stamp_target_changed")
    return result


def watch_result(db, command_id, request_id):
    """Route a queued press's later result to its click followup; False when it cannot."""
    try:
        if str(uuid.UUID(request_id)) != request_id:
            return False
        with db:
            # Keep earlier clicks, including the single ID written by older versions.
            # A JSON object makes concurrent or repeated registration of the same ID idempotent.
            return db.execute(
                "UPDATE artifacts SET meta=json_insert(meta, '$.followup_request_id', ?1, ?2, 1) "
                "WHERE kind=?3 AND json_extract(meta,'$.command_id')=?4 "
                "AND json_extract(content,'$.state')='queued'",
                (request_id, f'$.followup_request_ids."{request_id}"', KIND, command_id),
            ).rowcount > 0
    except (AttributeError, TypeError, ValueError, sqlite3.Error):
        return False


def _publish_result(ledger, root, value):
    """Publish committed status on the existing private followup channel."""
    import notify_spool
    req = value["request"]
    if not _approved(ledger.db, req):
        raise StampRefused("stamp_receipt_invalid")
    row = ledger.db.execute("SELECT receipt_json FROM command_receipts WHERE command_id=?",
                            (req["command_id"],)).fetchone()
    if row is None:
        return
    result = receipt_result(json.loads(row[0]))
    notify_spool.ensure_dirs(root)
    results = notify_spool.notify_dirs(root)["cmd_results"]
    notify_spool.publish_file(results, req["command_id"] + ".json", canonical(result))
    if result.get("stamp_state") != "queued":
        row = ledger.db.execute("SELECT meta FROM artifacts WHERE kind=? AND json_extract(meta,'$.command_id')=?",
                                (KIND, req["command_id"])).fetchone()
        if row:
            meta = json.loads(row[0])
            clicks = (meta.get("followup_request_id"), *meta.get("followup_request_ids", {}))
            for click in dict.fromkeys(clicks):
                if isinstance(click, str):
                    notify_spool.publish_file(results, str(uuid.UUID(click)) + ".json",
                                              canonical({**result, "request_id": click}))
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET content=json_set(content,'$.result_published',json('true')) "
                          "WHERE kind=? AND json_extract(meta,'$.command_id')=?",
                          (KIND, req["command_id"]))


def _publish_state(value, now):
    """(attempts, due, repaired) from stored retry bookkeeping; corrupt -> due now."""
    attempts = value.get("publish_attempts", 0)
    repaired = False
    # The reservation below writes attempts + 1, so a counter already at the
    # SQLite INTEGER bound cannot store it — repair like any other corruption.
    if type(attempts) is not int or attempts < 0 or attempts >= 2**63 - 1:
        if "publish_attempts" in value:
            repaired = True
        attempts = 0
    due = value.get("publish_next_at")
    if due is None:
        eligible = True                     # old rows are due from creation time
    elif type(due) in (int, float) and math.isfinite(due) and 0 <= due <= now + PUBLISH_BACKOFF_CAP_S:
        eligible = due <= now
    else:
        eligible, repaired = True, True
    return attempts, eligible, repaired


def _reserve_publish(ledger, artifact_id, attempts, now):
    """Commit the retry slot for this attempt before the publication can fail."""
    delay = min(PUBLISH_BACKOFF_BASE_S * 2 ** min(attempts, 6), PUBLISH_BACKOFF_CAP_S)
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET content=json_set(content,'$.publish_attempts',?,"
                          "'$.publish_next_at',?) WHERE artifact_id=? AND kind=?",
                          (attempts + 1, now + delay, artifact_id, KIND))


def _publish_diagnostics(db, counts, now):
    row = db.execute("SELECT COUNT(*),MIN(COALESCE(json_extract(content,'$.updated_at'),created_at)) "
                     "FROM artifacts WHERE kind=? AND json_valid(content) "
                     "AND json_extract(content,'$.state') IN ('confirmed','rejected') "
                     "AND json_extract(content,'$.result_published') IS NOT 1", (KIND,)).fetchone()
    counts["publish_pending"] = row[0]
    counts["publish_oldest_wait_s"] = 0 if row[1] is None else max(0, int(now - row[1]))
    return counts


def _fresh_post(adapter, ledger, req):
    row = ledger.db.execute("SELECT parent_id,body_state FROM messages WHERE message_id=? AND project_id=?",
                            (req["message_id"], req["project_id"])).fetchone()
    if row is None:
        raise StampRefused("source_missing")
    # Card-issued operations bind the post to its notification card; local-screen ones carry
    # no card — the live-ledger observation and the expected evidence are their binding instead.
    if req.get("card_id") is not None:
        card = notify_scope.card_row(ledger.db, req["card_id"])
        if card is None or card["project_id"] != req["project_id"] or row["parent_id"] != (
                None if req["message_id"] == card["root_message_id"] else card["root_message_id"]):
            raise StampRefused("stamp_target_invalid")
    if row["body_state"] != "full":
        raise StampRefused("stamp_target_invalid")
    post = adapter.fetch_message_metadata(req["project_id"], req["message_id"], parent_id=row[0])
    if (post.message_id != req["message_id"] or post.project_id != req["project_id"]
            or post.parent_id != row[0] or post.body_state != "full"):
        raise StampRefused("stamp_target_invalid")
    now = time.time()
    captured = {key: {"value": value, "observed_at": now} for key, value in post.metadata.items()}
    own = _own(decode_metadata((canonical(captured).decode(), now,
                               ",".join(post.metadata_errors) or None)))
    if own["state"] != "observed":
        raise StampRefused("stamp_observation_required")
    ledger.save_metadata_shadow(post, publish=True)
    return own["type"]


def _enqueue_local_tx(db, req, cfg, root, now):
    """Validate and enqueue a resident-screen stamp command on the live ledger; never perform HTTP."""
    if root is None or not enabled_local(cfg, req["actor"]) \
            or mcs_account.account_user_id(cfg) != req["mcs_user_id"]:
        return "stamp_not_allowed", {}
    own, error = _live_post_state(db, req)
    if error is not None:
        return error, {}
    if own["state"] != "observed":
        return "stamp_observation_required", {}
    if (req["expected_own"]["type"] != own["type"]
            or own["observed_at"] < req["expected_own"]["observed_at"]):
        return "stamp_own_changed", {}
    if req["op"] == "cancel" and own["type"] is None:
        return "stamp_own_changed", {}
    try:
        directory, namespace = _namespace(db, root, create=True)
        _, witnesses = _scope_witnesses(directory, req, namespace)
        if len(witnesses) >= MAX_SCOPE_OPERATIONS:
            return "stamp_witness_capacity", {}
        if any(w["state"] not in TERMINAL for w in witnesses.values()):
            return "stamp_result_unknown", {}
    except StampRefused as exc:
        return str(exc), {}
    except (OSError, ValueError, KeyError, TypeError):
        return "stamp_restore_hold", {}
    confirmed = req.get("confirmed_at", now)
    if not now - INTENT_MAX_AGE_S <= confirmed <= now + 60:
        return "stamp_intent_expired", {}
    value = {"request": req, "namespace": namespace, "state": "queued", "queued_at": min(confirmed, now),
             "frontier": payload_hash(witnesses)}
    db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,meta,created_at) "
               "VALUES(?,?,?,?,?,?)", (KIND, req["project_id"], req["message_id"],
               canonical(value).decode(), canonical({"command_id": req["command_id"]}).decode(), now))
    return None, {"cmd": req["cmd"], "stamp_state": "queued", "scheduled": True, "stamp_op": req["op"]}


def _check_authorized(req, cfg, root):
    if not enabled(cfg, req["actor"]) or mcs_account.account_user_id(cfg) != req["mcs_user_id"]:
        raise StampRefused("stamp_not_allowed")
    import notify_spool
    if notify_spool.restore_pending(root) is not None:
        raise StampRefused("stamp_restore_hold")


def _check_live_intent(db, req, cfg, root, now, value):
    _check_authorized(req, cfg, root)
    if now - value["queued_at"] > INTENT_MAX_AGE_S:
        raise StampRefused("stamp_intent_expired")
    card = notify_scope.card_row(db, req["card_id"])
    if card is None:
        raise StampRefused("card_missing")
    current = form(db, card, cfg, req["actor"], now, req["token"])
    if current.get("error"):
        raise StampRefused(current["error"])
    if current["project_id"] != req["project_id"] or not any(
            p["message_id"] == req["message_id"]
            for p in current["posts"]):
        raise StampRefused("stamp_target_invalid")


def _check_reconciliation(db, req, cfg, root):
    _check_authorized(req, cfg, root)
    card = notify_scope.card_row(db, req["card_id"])
    scope = notify_scope.delivery_scope(cfg)
    if (card is None or card["project_id"] != req["project_id"]
            or card["delivery_state"] == "revoked" or scope is None
            or not notify_scope.scope_matches(card, scope)):
        raise StampRefused("scope_mismatch")


def _execute(ledger, adapter, cfg, root, row, now, deadline):
    value = json.loads(row["content"])
    req = value["request"]
    if (not _approved(ledger.db, req) or row["project_id"] != req["project_id"]
            or row["message_id"] != req["message_id"]):
        raise StampRefused("stamp_receipt_invalid")
    directory, namespace = _namespace(ledger.db, root)
    if namespace != value["namespace"]:
        raise StampRefused("stamp_restore_hold")
    scope, witnesses = _scope_witnesses(directory, req, namespace)
    prior = witnesses.get(req["command_id"])
    digest = payload_hash(req)
    if prior and prior["payload_hash"] != digest:
        raise StampRefused("stamp_witness_invalid")
    if prior is None and value["state"] != "queued":
        raise StampRefused("stamp_witness_invalid")
    if prior is not None and prior["state"] in TERMINAL:
        # Restore replays the original observed outcome, not the post's later state.
        # Only the server-refusal path writes a rejected witness; older ones carry no error.
        _save_outcome(ledger, row["artifact_id"], value, prior["state"], prior.get("error") or (
            "stamp_server_rejected" if prior["state"] == "rejected" else None))
        return prior["state"]
    try:
        # Reconciliation remains GET-only after intent expiry; authorization and
        # patient scope still apply, but a stale token never grants another POST.
        if prior is None:
            if req["cmd"] == "ops.mcs_reaction_local":
                _check_live_intent_local(ledger.db, req, cfg, root, now, value)
            else:
                _check_live_intent(ledger.db, req, cfg, root, now, value)
            if len(witnesses) >= MAX_SCOPE_OPERATIONS:
                raise StampRefused("stamp_witness_capacity")
        elif req["cmd"] == "ops.mcs_reaction_local":
            if not enabled_local(cfg, req["actor"]) \
                    or mcs_account.account_user_id(cfg) != req["mcs_user_id"]:
                raise StampRefused("stamp_not_allowed")
            _, error = _live_post_state(ledger.db, req)
            if error is not None:
                raise StampRefused(error)
        else:
            _check_reconciliation(ledger.db, req, cfg, root)
        if any(k != req["command_id"] and w["state"] not in TERMINAL for k, w in witnesses.items()):
            raise StampRefused("stamp_result_unknown")
        # the core module stays byte-identical (its digest feeds extraction fingerprints)
        # Write proof is the direct /users/self id only: the shared facility
        # account is excluded from staff rosters by design, so the is_self
        # roster fallback can never prove it and is not consulted. A response
        # without a direct id cannot prove the account — writes stay off.
        from self_identity import normalize_sender_id
        profile = adapter.self_profile()
        account = normalize_sender_id(profile.get("sender_id"))
        if account is None or account != req["mcs_user_id"]:
            raise StampRefused("stamp_account_mismatch")
        actual = _fresh_post(adapter, ledger, req)
        if prior is None:
            if req["cmd"] == "ops.mcs_reaction_local":
                _check_live_intent_local(ledger.db, req, cfg, root, time.time(), value)
            else:
                _check_live_intent(ledger.db, req, cfg, root, time.time(), value)
    except StampRefused as exc:
        # A pending restore holds the approved intent (drain keeps it queued) instead of ending it.
        if prior is None and str(exc) != "stamp_restore_hold":
            _save_outcome(ledger, row["artifact_id"], value, "rejected", str(exc))
            return "rejected"
        raise
    desired = req.get("reaction_type") if req["op"] == "add" else None
    path = scope / (req["command_id"] + ".json")
    attempted_at = prior.get("attempted_at") if prior else None
    if type(attempted_at) not in (int, float) or not math.isfinite(attempted_at):
        attempted_at = now
    witness = {"command_id": req["command_id"], "payload_hash": digest,
               "namespace": namespace, "scope": [req[k] for k in ("project_id", "message_id", "mcs_user_id")],
               "state": "started", "attempted_at": attempted_at}
    outcome_error = None
    if prior is not None:
        # Even after DB rollback, an attempted operation is reconciled by GET only.
        if actual == desired:
            state = "confirmed"
        elif now - attempted_at >= RECONCILE_WINDOW_S:
            state, outcome_error = "rejected", "stamp_reconcile_expired"
        else:
            state = "unknown"
    elif actual == desired:
        state = "confirmed"
    else:
        if (value["state"] != "queued" or actual != req["expected_own"]["type"]
                or value.get("frontier") != payload_hash(witnesses)):
            error = "stamp_own_changed" if actual != req["expected_own"]["type"] else "stamp_target_changed"
            _save_outcome(ledger, row["artifact_id"], value, "rejected", error)
            return "rejected"
        if time.monotonic() + 2 >= deadline:
            raise TimeoutError("stamp_wait_deadline")
        publish_new_bytes(path, canonical(witness))
        refused = False
        try:
            try:
                adapter.write_reaction(req["message_id"], req.get("reaction_type"), cancel=req["op"] == "cancel")
            except MCSError as error:
                # A definite client refusal; session, throttling and server errors stay unknown.
                if not (type(error) is MCSError and error.kind == "http_error"
                        and isinstance(error.status, int) and 400 <= error.status < 500
                        and error.status not in (401, 403, 408, 429)):
                    raise
                refused = True
            actual = _fresh_post(adapter, ledger, req)
            if actual == desired:
                state = "confirmed"
            elif refused and actual == req["expected_own"]["type"]:
                # Refused and read back unchanged: terminal, so the post is not locked forever.
                state, outcome_error = "rejected", "stamp_server_rejected"
            else:
                state = "unknown"
        except Exception:
            state = "unknown"
    witness["state"] = state
    witness["error"] = outcome_error
    if prior is None and not path.exists():
        publish_new_bytes(path, canonical(witness))
    else:
        atomic_write(str(path), lambda f: f.write(canonical(witness).decode()), mode=0o600, makedirs=False)
    _save_outcome(ledger, row["artifact_id"], value, state, witness["error"])
    return state


def _move_behind(ledger, artifact_id):
    """Re-order a row behind the others in the drain windows so a failing row cannot starve them."""
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET content=json_set(content,'$.updated_at',?) "
                          "WHERE artifact_id=? AND kind=?", (time.time(), artifact_id, KIND))


def drain(ledger, adapter, cfg, root, deadline):
    """Execute bounded queued work and reconcile unknowns; caller holds run.lock."""
    counts = {"confirmed": 0, "unknown": 0, "rejected": 0, "held": 0,
              "publish_pending": 0, "publish_oldest_wait_s": 0,
              "publish_failed": 0, "publish_retry_repaired": 0}
    if not configured(cfg):
        return counts
    # Distinct windows stop old unknowns starving newly approved other posts.
    seen = set()
    for state in ("queued", "unknown", "publish"):
        if state == "publish":
            now = time.time()           # settled during this drain -> due at once
            rows = ledger.db.execute(
                "SELECT artifact_id,project_id,message_id,content FROM ("
                "SELECT artifact_id,project_id,message_id,content," + _PUBLISH_DUE +
                " AS due_at FROM artifacts WHERE kind=? AND json_valid(content) "
                "AND json_extract(content,'$.state') IN ('confirmed','rejected') "
                "AND json_extract(content,'$.result_published') IS NOT 1) "
                "WHERE due_at<=? ORDER BY due_at,artifact_id LIMIT 4",
                (now + PUBLISH_BACKOFF_CAP_S, now, KIND, now)).fetchall()
        else:
            rows = ledger.db.execute("SELECT artifact_id,project_id,message_id,content FROM artifacts WHERE kind=? "
                                     "AND json_valid(content) AND json_extract(content,'$.state')=? "
                                     "ORDER BY COALESCE(json_extract(content,'$.updated_at'),created_at),artifact_id "
                                     "LIMIT 4", (KIND, state)).fetchall()
        for row in rows:
            if row["artifact_id"] in seen:
                continue
            seen.add(row["artifact_id"])
            if time.monotonic() + 5 >= deadline:
                return _publish_diagnostics(ledger.db, counts, time.time())
            try:
                if state != "publish":
                    counts[_execute(ledger, adapter, cfg, root, row, time.time(), deadline)] += 1
            except Exception:
                # Invalid/absent external state never grants a fresh wire attempt.
                counts["held"] += 1
                value = json.loads(row["content"])
                if (isinstance(value, dict) and isinstance(value.get("request"), dict)
                        and _approved(ledger.db, value["request"])):
                    _save_outcome(ledger, row["artifact_id"], value, state, "stamp_check_held")
                else:
                    _move_behind(ledger, row["artifact_id"])
            value = json.loads(ledger.db.execute(
                "SELECT content FROM artifacts WHERE artifact_id=?", (row["artifact_id"],)).fetchone()[0])
            try:
                attempts, eligible, repaired = _publish_state(value, time.time())
                if not eligible:
                    continue                        # publication backoff has not matured
                counts["publish_retry_repaired"] += repaired
                _reserve_publish(ledger, row["artifact_id"], attempts, time.time())
                _publish_result(ledger, root, value)
            except Exception:
                # A failed publication already committed its next retry slot.
                counts["held"] += 1
                counts["publish_failed"] += 1
                continue
            try:
                rerender = value.get("state") in {"confirmed", "unknown"}
                if value.get("state") == "rejected":
                    refreshed = refresh_rejected(ledger, value["request"],
                                                 {"outcome": "rejected", "error": value.get("error")}, cfg)
                    rerender = not refreshed.get("stamp_reselect")    # a reselect card replaces it
                if rerender:
                    import notify_cards
                    notify_cards.rerender_message_cards(
                        ledger, cfg, value["request"]["project_id"], value["request"]["message_id"])
            except Exception:
                # The durable outcome stays authoritative if followup/render publication fails;
                # spool recovery owns rerender, so this is not a publication failure.
                counts["held"] += 1
                _move_behind(ledger, row["artifact_id"])    # a failing row must not pin the 4-row window
    return _publish_diagnostics(ledger.db, counts, time.time())

"""通知パートの添付ファイルの同一性を封印・受領・手動確認の証跡から求める。"""
from __future__ import annotations

import json
from mcs_util import payload_hash, strict_json, valid_hash
from notify_scope import scope_fields, scope_keys_allowed, scope_matches, stored_scope
from notify_body_coverage import _body_witness_proofs, _attachment_identity_witness_proofs


def _sealed_attachment_identity(row, card, *, manual_edit=False):
    """Validate one delivered part against its sealed render and receipt."""
    try:
        spec = strict_json(row["spec_json"])
        delivery = spec["delivery"]
        manifest = spec["parts"]["manifest"]
        if (not isinstance(spec, dict) or not isinstance(delivery, dict)
                or not isinstance(manifest, list)
                or (row["part_error"] is not None and not (
                    manual_edit and row["part_error"] == "operator_part_resolve"))
                or type(row["part_attachment_id"]) is not int or row["part_attachment_id"] <= 0
                or not isinstance(row["name"], str) or not 0 < len(row["name"]) <= 200
                or type(spec.get("render_rev")) is not int or spec["render_rev"] < 1
                or type(delivery.get("route_epoch")) is not int or delivery["route_epoch"] < 1
                or payload_hash(spec) != row["payload_hash"]
                or any(spec.get(key) != row[key] for key in ("delivery_id", "render_rev", "op"))
                or any(delivery.get(key) != row[key] for key in ("route_epoch", "correlation"))
                or spec.get("card_key") != card["card_key"]
                or spec.get("logical_intent_id") != card["card_key"]
                or spec.get("kind") != card["kind"]
                or not scope_matches(row, delivery)
                or (row["op"] == "update" and
                    (delivery.get("thread_id") != card["thread_id"]
                     or delivery.get("message_id") != card["message_id"]))
                or (row["op"] != "update" and delivery.get("thread_id") not in (None, card["thread_id"]))):
            return None
        entries = [part for part in manifest if isinstance(part, dict)
                   and part.get("part_id") == row["part_id"]]
        if len(entries) != 1:
            return None
        part = entries[0]
        expected = (("kind", "kind"), ("index", "part_index"),
                    ("attachment_id", "part_attachment_id"), ("sha256", "payload_sha256"),
                    ("bytes", "part_bytes"), ("name", "name"))
        unavailable = part.get("unavailable") is True
        if (type(part.get("index")) is not int or type(part.get("attachment_id")) is not int
                or ("unavailable" in part and type(part["unavailable"]) is not bool)
                or (not unavailable and (type(part.get("bytes")) is not int
                    or part["bytes"] < 0 or not valid_hash(part.get("sha256"))))
                or (unavailable and (part.get("bytes") is not None or part.get("sha256") is not None
                    or not isinstance(part.get("caption"), str) or not part["caption"].strip()))
                or any(part.get(key) != row[column] for key, column in expected)
                or part.get("prior_remote_id") not in (None, row["remote_id"])
                or part.get("edit_only") is True and part.get("prior_remote_id") != row["remote_id"]
                or manual_edit and (row["op"] != "update" or unavailable or part.get("edit_only") is not True)):
            return None
        return (row["part_id"], row["part_attachment_id"], row["payload_sha256"],
                row["part_bytes"], row["name"], ("private_operator_edit" if manual_edit else "private_stage")
                if not unavailable and (spec["parts"].get("slack") or {}).get("file_group") is True else
                "operator_edit" if manual_edit else "unavailable" if unavailable else "file",
                row["render_rev"], part.get("edit_only") is True,
                not unavailable and part.get("prior_remote_id") is None)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None


def _collected_attachment_identity(row):
    """Keep GC metadata only to compare with a later sealed edit receipt."""
    try:
        raw = row["spec_json"]
        if raw is not None:
            witness = strict_json(raw)
            if (not isinstance(witness, dict) or not witness
                    or set(witness) - {"body_delivery_coverage", "attachment_identity"}
                    or "body_delivery_coverage" in witness and _body_witness_proofs(raw, row) is None
                    or "attachment_identity" in witness and _attachment_identity_witness_proofs(raw, row) is None):
                return None
        if (row["part_error"] is not None or not valid_hash(row["payload_hash"])
                or not valid_hash(row["payload_sha256"])
                or type(row["part_bytes"]) is not int or row["part_bytes"] < 0
                or type(row["part_attachment_id"]) is not int or row["part_attachment_id"] <= 0
                or type(row["render_rev"]) is not int or row["render_rev"] < 1
                or not isinstance(row["part_id"], str) or not row["part_id"]
                or not isinstance(row["name"], str) or not 0 < len(row["name"]) <= 200
                or not isinstance(row["remote_id"], str) or not row["remote_id"]):
            return None
        return (row["part_id"], row["part_attachment_id"], row["payload_sha256"],
                row["part_bytes"], row["name"], "collected", row["render_rev"], False, row["op"] == "create")
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None


def _part_resolution_request(saved, receipt, row, *, part_state):
    """Reconstruct only an exact validated human request for the stored outcome."""
    from notify_recovery import validate_card_part_resolve
    try:
        if (part_state not in ('delivered', 'not_sent')
                or receipt['kind'] != 'ops.card_part_resolve' or receipt['outcome'] != 'applied'
                or receipt['part_state'] != part_state or receipt['command_id'] != saved['command_id']
                or receipt['attempt_id'] != row['part_attempt']
                or receipt['manifest_sha256'] != row['payload_hash']
                or receipt['payload_sha256'] != row['payload_sha256']
                or receipt['delivery_id'] != row['delivery_id'] or receipt['part_id'] != row['part_id']
                or not scope_keys_allowed(receipt['scope'])
                or not scope_matches(row, receipt['scope'])):
            return None
        base = {'version': 1, 'cmd': 'ops.card_part_resolve', 'human_confirmed': True,
                **receipt['scope'], **{k: receipt[k] for k in (
                    'command_id', 'actor', 'reason', 'delivery_id', 'part_id', 'attempt_id',
                    'manifest_sha256', 'payload_sha256', 'evidence')}}
        # The original receipt omits expected_state. Its digest proves which
        # allowed request was approved; this never infers a delivery outcome.
        states = ('unknown',) if part_state == 'delivered' else ('unknown', 'pending', 'not_sent')
        try:
            prior = row["prior_remote_id"]
        except (KeyError, IndexError):
            prior = None
        if prior is None:
            from notify_recovery import _sealed_prior_remote_id
            try:
                prior = _sealed_prior_remote_id(row, row['part_id'])
            except (KeyError, IndexError, TypeError, AttributeError, ValueError, RecursionError):
                prior = None
        for expected in states:
            remotes = ({'remote_id': row['remote_id']},) if part_state == 'delivered' else ({}, {'remote_id': None})
            for remote in remotes:
                req = {**base, 'expected_state': expected, **remote,
                       'result': 'mark_' + part_state}
                # Plans sealed before prior_remote_id existed hash without the
                # key; newer plans always carry it, even as null.
                for candidate in (req, {**req, 'prior_remote_id': prior}):
                    if (validate_card_part_resolve(candidate) is None
                            and payload_hash(candidate) == saved['payload_hash']):
                        return candidate
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        pass
    return None


def _manual_edit_receipts(db, rows):
    """Bind a manual caption edit to the exact human-approved command digest."""
    if not any(row["part_error"] == "operator_part_resolve" for row in rows):
        return {}
    matches = {}
    for saved in db.execute(
            "SELECT command_id,payload_hash,receipt_json,"
            "json_extract(receipt_json,'$.delivery_id') AS target_delivery,"
            "json_extract(receipt_json,'$.part_id') AS target_part FROM command_receipts WHERE outcome='applied' "
            "AND CASE WHEN json_valid(receipt_json) THEN "
            "json_extract(receipt_json,'$.kind')='ops.card_part_resolve' AND "
            "json_extract(receipt_json,'$.delivery_id') IN "
            "(SELECT delivery_id FROM notification_renders WHERE card_id=?) ELSE 0 END", (rows[0]["card_id"],)):
        key = (saved["target_delivery"], saved["target_part"])
        try:
            receipt = strict_json(saved["receipt_json"])
        except (ValueError, TypeError, RecursionError):
            receipt = None
        matches.setdefault(key, []).append((saved, receipt))
    verified = {}
    for row in rows:
        if row["part_error"] != "operator_part_resolve":
            continue
        key = (row["delivery_id"], row["part_id"])
        candidates = matches.get(key, [])
        if len(candidates) != 1:
            continue
        saved, receipt = candidates[0]
        if _part_resolution_request(saved, receipt, row, part_state='delivered') is not None:
            verified[key] = True
    return verified


def _confirmed_upload_identities(db, card):
    """Human-attested collected upload identities for this card, from applied receipts only.

    A stored receipt is re-validated end to end before any proof is honoured:
    the original request is reconstructed from the receipt, run through the
    command validator, and its digest must equal the stored payload_hash for the
    same command_id — a tampered or forged receipt_json alone never promotes."""
    import notify_attachment_confirm
    confirmed = set()
    for raw, stored_digest, command_id in db.execute(
            "SELECT receipt_json,payload_hash,command_id FROM command_receipts WHERE outcome='applied' "
            "AND CASE WHEN json_valid(receipt_json) THEN "
            "json_extract(receipt_json,'$.kind')='ops.attachment_identity_confirm' AND "
            "json_extract(receipt_json,'$.card_id')=? ELSE 0 END", (card["card_id"],)):
        try:
            receipt = strict_json(raw)
        except (ValueError, TypeError, RecursionError):
            continue
        if (not isinstance(receipt, dict) or receipt.get("command_id") != command_id
                or receipt.get("card_id") != card["card_id"]
                or type(receipt.get("attachment_id")) is not int
                or not valid_hash(receipt.get("sha256"))
                or type(receipt.get("bytes")) is not int or receipt["bytes"] < 0
                or not isinstance(receipt.get("name"), str) or not 0 < len(receipt["name"]) <= 200
                or not isinstance(receipt.get("remote_id"), str) or not receipt["remote_id"]):
            continue
        scope = receipt.get("scope")
        if (not scope_keys_allowed(scope)
                or not scope_matches(card, scope)):
            continue
        req = {"version": 1, "cmd": "ops.attachment_identity_confirm",
               "command_id": command_id, "actor": receipt.get("actor"),
               "human_confirmed": True, "reason": receipt.get("reason"),
               "transport": scope.get("transport", "slack"),
               "card_id": receipt.get("card_id"), "card_key": receipt.get("card_key"),
               "thread_id": receipt.get("thread_id"), "message_id": receipt.get("message_id"),
               "root_message_id": receipt.get("root_message_id"),
               "source_fp": receipt.get("source_fp"), "route_epoch": receipt.get("route_epoch"),
               "correlation": receipt.get("correlation"),
               "history_sha256": receipt.get("history_sha256"),
               "through_rev": receipt.get("through_rev"),
               "delivery_id": receipt.get("delivery_id"), "part_id": receipt.get("part_id"),
               "attachment_id": receipt.get("attachment_id"), "sha256": receipt.get("sha256"),
               "bytes": receipt.get("bytes"), "name": receipt.get("name"),
               "remote_id": receipt.get("remote_id"),
               "manifest_sha256": receipt.get("manifest_sha256"),
               "payload_sha256": receipt.get("payload_sha256"), "expected_state": "held",
               "evidence": receipt.get("evidence"),
               **{key: scope.get(key) for key in scope_fields("slack")}}
        if (notify_attachment_confirm.validate_attachment_identity_confirm(req) is not None
                or payload_hash(req) != stored_digest):
            continue
        # The digest-verified request is the only identity source: history is
        # read from it, never from the receipt's unverified top-level copy.
        history = notify_attachment_confirm._confirmed_history_rows(
            db, card, req["part_id"], req["attachment_id"],
            req["sha256"], req["bytes"], through_rev=req["through_rev"])
        if (not history or notify_attachment_confirm._confirmed_history_digest(history)
                != req["history_sha256"]):
            continue
        # Promotion is bound to the exact rows the approval attested — a later
        # delivered row carrying the same tuple is never promoted by it.
        confirmed.update(
            (row["delivery_id"], row["part_id"], row["render_rev"],
             row["attachment_id"], row["payload_sha256"], row["bytes"],
             row["name"], row["remote_id"]) for row in history)
    return confirmed


def _attachment_identity_proof(row, card, kind, edit_only, uploaded):
    return payload_hash({"delivery_id": row["delivery_id"], "render_rev": row["render_rev"],
                         "payload_hash": row["payload_hash"], "scope": stored_scope(row),
                         "op": row["op"], "route_epoch": row["route_epoch"], "correlation": row["correlation"],
                         "card_key": card["card_key"], "card_kind": card["kind"], "thread_id": card["thread_id"],
                         "message_id": card["message_id"], "part_id": row["part_id"],
                         "index": row["part_index"], "attachment_id": row["part_attachment_id"],
                         "sha256": row["payload_sha256"], "bytes": row["part_bytes"],
                         "name": row["name"], "remote_id": row["remote_id"], "attempt": row["part_attempt"],
                         "kind": kind, "edit_only": edit_only, "uploaded": uploaded})


def attachment_identity_witness(db, delivery_id):
    """Keep hash-bound sealed attachment identities after GC."""
    from notify_scope import card_row, render_row
    render = render_row(db, delivery_id)
    card = card_row(db, render["card_id"]) if render is not None and render["card_id"] else None
    if (card is None or card["transport"] != "slack" or not card["thread_id"]
            or not scope_matches(render, stored_scope(card))):
        return None
    rows = db.execute("""SELECT p.kind,p.part_id,p.name,p.remote_id,p.payload_sha256,
        p.bytes AS part_bytes,p.attachment_id AS part_attachment_id,p.idx AS part_index,
        p.error_code AS part_error,p.attempt_id AS part_attempt,p.prior_remote_id,r.*,
        EXISTS(SELECT 1 FROM notification_render_parts g WHERE g.delivery_id=r.delivery_id
               AND g.kind='file_group') AS private_stage_render
        FROM notification_render_parts p JOIN notification_renders r ON r.delivery_id=p.delivery_id
        WHERE r.delivery_id=? AND r.state='delivered' AND p.kind='attachment_part'
          AND p.state='delivered' AND p.remote_id IS NOT NULL
          AND EXISTS(SELECT 1 FROM notification_render_parts t WHERE t.delivery_id=r.delivery_id
                     AND t.kind='thread' AND t.state='delivered' AND t.remote_id=?)""",
                      (delivery_id, card["thread_id"])).fetchall()
    approved = _manual_edit_receipts(db, rows)
    proofs = set()
    for row in rows:
        manual = approved.get((row["delivery_id"], row["part_id"]), False)
        identity = _sealed_attachment_identity(row, card, manual_edit=manual)
        if identity is not None:
            proofs.add(_attachment_identity_proof(row, card, identity[5], identity[7], identity[8]))
    proofs = sorted(proofs)
    return {"version": 1, "payload_hash": render["payload_hash"], "proofs": proofs} if proofs else None


def _same_thread_delivered_parts(db, card):
    """Earlier delivered parts with this card's current scope and thread receipt."""
    body, attachments, identities = {}, {}, {}
    if card["transport"] not in ("slack", "discord") or not card["thread_id"]:
        return body, attachments, identities
    rows = db.execute("""SELECT p.kind,p.part_id,p.name,p.remote_id,p.payload_sha256,
        p.bytes AS part_bytes,p.attachment_id AS part_attachment_id,p.idx AS part_index,
        p.error_code AS part_error,p.attempt_id AS part_attempt,p.prior_remote_id,r.*,
        EXISTS(SELECT 1 FROM notification_render_parts g WHERE g.delivery_id=r.delivery_id
               AND g.kind='file_group') AS private_stage_render
        FROM notification_render_parts p JOIN notification_renders r ON r.delivery_id=p.delivery_id
        WHERE r.card_id=? AND r.state='delivered' AND p.kind IN ('body_part','attachment_part')
          AND p.state='delivered' AND p.remote_id IS NOT NULL
          AND EXISTS(SELECT 1 FROM notification_render_parts t WHERE t.delivery_id=r.delivery_id
                     AND t.kind='thread' AND t.state='delivered' AND t.remote_id=?)
        ORDER BY r.render_rev,p.idx""", (card["card_id"], card["thread_id"])).fetchall()
    manual = _manual_edit_receipts(db, rows) if card["transport"] == "slack" else {}
    confirmed = _confirmed_upload_identities(db, card) if card["transport"] == "slack" else ()
    for row in rows:
        if not scope_matches(row, stored_scope(card)):
            continue
        if row["kind"] == "body_part" and row["name"] is not None:
            body[row["name"]] = (str(row["remote_id"]), row["payload_sha256"])
        elif row["kind"] == "attachment_part":
            if card["transport"] == "slack":
                operator = manual.get((row["delivery_id"], row["part_id"]), False)
                identity = _sealed_attachment_identity(row, card, manual_edit=operator)
                proofs = None
                if identity is None and (row["part_error"] is None or operator):
                    proofs = _attachment_identity_witness_proofs(row["spec_json"], row)
                    collected = _collected_attachment_identity({**dict(row), "part_error": None, "spec_json": None})
                    if (collected is None and not operator and row["payload_sha256"] is None
                            and row["part_bytes"] is None and type(row["part_attachment_id"]) is int
                            and row["part_attachment_id"] > 0 and isinstance(row["name"], str)
                            and 0 < len(row["name"]) <= 200 and isinstance(row["part_id"], str)
                            and row["part_id"] and type(row["render_rev"]) is int and row["render_rev"] > 0
                            and valid_hash(row["payload_hash"])):
                        collected = (row["part_id"], row["part_attachment_id"], None, None,
                                     row["name"], "collected", row["render_rev"], False, False)
                    private = (("private_operator_edit", True, False), ("private_stage", True, False)) if operator else (
                        ("private_stage", False, True), ("private_stage", False, False),
                        ("private_stage", True, False))
                    candidates = private + ((("operator_edit", True, False),) if operator else (
                        ("file", False, True), ("file", False, False), ("file", True, False),
                        ("unavailable", False, False), ("unavailable", True, False)))
                    if proofs is not None and collected is not None:
                        for kind, edit_only, uploaded in candidates:
                            if _attachment_identity_proof(row, card, kind, edit_only, uploaded) in proofs:
                                identity = (*collected[:5], kind, collected[6], edit_only, uploaded)
                                break
                if identity is not None and operator and identity[5] == "private_stage":
                    identity = (*identity[:5], "private_operator_edit", *identity[6:])
                if identity is None and not operator and proofs is None and not row["private_stage_render"]:
                    identity = _collected_attachment_identity(row)
                confirmed_key = (row["delivery_id"], row["part_id"], row["render_rev"],
                                 row["part_attachment_id"], row["payload_sha256"],
                                 row["part_bytes"], row["name"], str(row["remote_id"]))
                if (identity is not None and identity[5] == "collected"
                        and confirmed_key in confirmed):
                    # An applied ops.attachment_identity_confirm receipt attests
                    # this collected upload — distinguishable from a sealed file
                    # proof and never auto-promoted.
                    identity = (*identity[:5], "operator_verified", *identity[6:])
                elif (identity is None and confirmed_key in confirmed
                        and type(row["part_attachment_id"]) is int and row["part_attachment_id"] > 0
                        and valid_hash(row["payload_sha256"])
                        and type(row["part_bytes"]) is int and row["part_bytes"] >= 0
                        and isinstance(row["part_id"], str) and row["part_id"]
                        and isinstance(row["name"], str) and 0 < len(row["name"]) <= 200
                        and type(row["render_rev"]) is int and row["render_rev"] > 0):
                    # The same digest-bound receipt also attests a delivered row no
                    # sealed or collected path could prove — e.g. an
                    # operator_part_resolve delivery on a create render. Only the
                    # exact tuple the approval covered is promoted; a None proof
                    # would otherwise poison every later reuse of this remote.
                    identity = (row["part_id"], row["part_attachment_id"], row["payload_sha256"],
                                row["part_bytes"], row["name"], "operator_verified",
                                row["render_rev"], False, row["op"] == "create")
                if (identity is None and operator and row["payload_sha256"] is None
                        and row["part_bytes"] is None
                        and type(row["part_attachment_id"]) is int and row["part_attachment_id"] > 0
                        and isinstance(row["part_id"], str) and row["part_id"]
                        and isinstance(row["name"], str) and 0 < len(row["name"]) <= 200
                        and type(row["render_rev"]) is int and row["render_rev"] > 0):
                    # A validated ops.card_part_resolve receipt binds this exact
                    # unavailable caption to this exact remote. Its approval is
                    # stronger than a GC witness: the human result is the proof.
                    identity = (row["part_id"], row["part_attachment_id"], None, None,
                                row["name"], "unavailable", row["render_rev"], False, False)
                if (identity is not None and row["private_stage_render"]
                        and identity[5] in ("file", "collected")):
                    identity = None  # Private preparation never proves public delivery.
                identities.setdefault(str(row["remote_id"]), []).append(identity)
            try:
                old = json.loads(row["spec_json"])
                caption = next((part.get("caption") for part in old["parts"]["manifest"]
                                if part["part_id"] == row["part_id"]), None)
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                caption = None
            attachments[row["part_id"]] = (str(row["remote_id"]), row["payload_sha256"], caption)
    return body, attachments, identities

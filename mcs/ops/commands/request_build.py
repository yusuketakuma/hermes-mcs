"""Transport-independent construction and verification of human-confirmed request commands.

Shared by the chat adapters (Slack/Discord/LINE WORKS) and the resident local screen:
source-message and revision inspection, loop_ref derivation and staleness checks, payload
assembly, and the read-only receipt lookup against the live ledger.  Nothing here knows
about any chat transport — the actor arrives as an already-resolved string.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path


def source_row(view, project_id: int, message_id: int):
    row = view.db.execute(
        "SELECT message_id,content_hash,body_state FROM messages "
        "WHERE project_id=? AND message_id=?", (project_id, message_id)).fetchone()
    if row is None:
        raise ValueError("source_missing")
    if row["body_state"] != "full":
        raise ValueError("source_incomplete")
    from mcs_util import valid_hash
    if not valid_hash(row["content_hash"]):
        raise ValueError("source_hash_missing")
    return row


def current_request(view, project_id: int, request_id: int):
    row = view.db.execute(
        "SELECT r.request_id,r.project_id,r.revision,r.source_message_id,"
        "r.source_hash,m.content_hash AS current_source_hash,m.body_state "
        "FROM requests r LEFT JOIN messages m ON m.project_id=r.project_id "
        "AND m.message_id=r.source_message_id "
        "WHERE r.project_id=? AND r.request_id=?", (project_id, request_id)).fetchone()
    if row is None:
        raise ValueError("request_not_found")
    from mcs_util import valid_hash
    if (row["body_state"] != "full"
            or not valid_hash(row["current_source_hash"])):
        raise ValueError("source_incomplete")
    return row


def reason_error(fields: dict) -> str | None:
    if "reason" not in fields:
        return "reason_required"
    reason = fields["reason"]
    if (not isinstance(reason, str) or not reason.strip()
            or len(reason) > 2000 or "\x00" in reason):
        return "bad_reason"
    return None


def loop_input_error(fields: dict) -> str | None:
    has_artifact = "loop_artifact_id" in fields
    has_confirmation = "loop_match_confirmed" in fields
    if not has_artifact and not has_confirmation:
        return None
    if type(fields.get("loop_artifact_id")) is not int \
            or fields["loop_artifact_id"] <= 0:
        return "bad_loop_artifact_id"
    if fields.get("loop_match_confirmed") is not True:
        return "loop_match_required"
    return None


def current_loop_candidate(view, project_id: int, artifact_id: int,
                           source_message_id: int):
    import request_loops

    try:
        return (request_loops.current_candidate(
            view.db, project_id, artifact_id, source_message_id), None)
    except ValueError as error:
        return None, str(error)


def loop_ref_of(candidate: dict) -> dict:
    """The loop_ref a preview carries and confirm re-derives; one builder keeps them equal."""
    return {
        "artifact_id": candidate["artifact_id"],
        "source_fingerprint": candidate["source_fingerprint"],
        "policy_fingerprint": candidate["policy_fingerprint"],
        "match_confirmed": True,
    }


def loop_ref(data: dict, view, project_id: int, source_message_id: int):
    error = loop_input_error(data)
    if error:
        return None, None, error
    if "loop_artifact_id" not in data:
        return None, None, None
    candidate, error = current_loop_candidate(
        view, project_id, data["loop_artifact_id"], source_message_id)
    if error:
        return None, None, error
    return loop_ref_of(candidate), candidate["candidate"], None


def verify_loop_ref(payload: dict, view, project_id: int,
                    source_message_id: int) -> str | None:
    if "loop_ref" not in payload:
        return None
    ref = payload["loop_ref"]
    import request_loops
    error = request_loops.validate_loop_ref(ref)
    if error:
        return error
    current, error = current_loop_candidate(
        view, project_id, ref["artifact_id"], source_message_id)
    if error:
        return error
    if ref != loop_ref_of(current):
        return "loop_candidate_stale"
    return None


def command_base(actor: str, fields: dict, project_id, command: str) -> dict:
    """Shared head of every human-confirmed payload — the runner
    re-validates command_id, so both sides reject a malformed one."""
    command_id = fields.get("command_id") or str(uuid.uuid4())
    from mcs_util import valid_uuid
    if not valid_uuid(command_id):
        raise ValueError("bad_command_id")
    return {
        "version": 1, "cmd": command, "command_id": command_id,
        "actor": actor, "human_confirmed": True,
        "project_id": project_id,
    }


def new_command(actor: str, fields: dict, project_id: int, command: str,
                *, source_hash: str | None = None, revision: int | None = None,
                loop_ref_value: dict | None = None) -> dict:
    payload = command_base(actor, fields, project_id, command)
    if command == "request.create":
        payload.update({
            "source_message_id": fields.get("source_message_id"),
            "source_hash": source_hash,
            "title": fields.get("title"),
            "reason": fields.get("reason"),
        })
        for key in ("assignee", "due_date"):
            if key in fields:
                payload[key] = fields[key]
    else:
        payload.update({
            "request_id": fields.get("request_id"),
            "expected_revision": revision,
            "expected_source_hash": source_hash,
            "patch": fields.get("patch"),
            "reason": fields.get("reason"),
        })
    if loop_ref_value is not None:
        payload["loop_ref"] = loop_ref_value
    import mcs_requests
    error = mcs_requests.validate(payload)
    if error:
        raise ValueError(error)
    return payload


def verify_request_state(payload: dict, view, project_id: int) -> str | None:
    """Confirm-time re-inspection of the snapshot for request.create/update:
    the same state errors the chat adapters deny with."""
    if payload.get("cmd") == "request.create":
        try:
            source = source_row(view, project_id, payload["source_message_id"])
        except ValueError as error:
            return str(error)
        if source["content_hash"] != payload["source_hash"]:
            return "source_changed"
        return verify_loop_ref(payload, view, project_id, payload["source_message_id"])
    try:
        current = current_request(view, project_id, payload["request_id"])
    except ValueError as error:
        return str(error)
    if (current["revision"] != payload["expected_revision"]
            or current["current_source_hash"] != payload["expected_source_hash"]):
        return "snapshot_changed"
    return verify_loop_ref(payload, view, project_id, current["source_message_id"])


RECEIPT_FIELDS = ("outcome", "error", "request_id", "revision", "project_id")


def lookup_command_receipt(ledger_path, command_id: str, digest: str) -> dict:
    """The authoritative outcome of one enqueued command, read from the LIVE ledger's
    command_receipts over a read-only connection — never from the snapshot, which lags.

    Fixed outcomes: ``applied``/``rejected`` from the stored receipt itself,
    ``not_processed`` (no row yet — never a success), ``command_id_conflict`` (the id
    was used for a different payload), ``receipt_corrupt`` (unparseable stored JSON),
    ``result_unavailable`` (the ledger cannot be opened or its schema is not the
    request schema).  A stored receipt is answered with its outcome fields and its
    ``project_id`` only, so the caller can scope and record the read; its request
    content (reason, before/after) never leaves the ledger here."""
    from mcs_util import valid_hash, valid_uuid
    if not valid_uuid(command_id) or not valid_hash(digest):
        return {"outcome": "unknown", "error": "bad_request"}
    try:
        db = sqlite3.connect(Path(ledger_path).resolve().as_uri() + "?mode=ro", uri=True)
    except (OSError, sqlite3.Error, ValueError):
        return {"outcome": "result_unavailable"}
    try:
        db.row_factory = sqlite3.Row
        try:
            version = db.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.Error:
            return {"outcome": "result_unavailable"}
        if version < 5:
            # requests/command_receipts landed in schema v5 — anything else is not the live ledger
            return {"outcome": "result_unavailable"}
        try:
            row = db.execute(
                "SELECT payload_hash,receipt_json FROM command_receipts WHERE command_id=?",
                (command_id,)).fetchone()
        except sqlite3.Error:
            return {"outcome": "result_unavailable"}
        if row is None:
            return {"outcome": "not_processed"}
        if row["payload_hash"] != digest:
            return {"outcome": "rejected", "error": "command_id_conflict"}
        try:
            stored = json.loads(row["receipt_json"])
        except (ValueError, TypeError):
            return {"outcome": "unknown", "error": "receipt_corrupt"}
        if not isinstance(stored, dict) or "outcome" not in stored:
            return {"outcome": "unknown", "error": "receipt_corrupt"}
        return {key: stored.get(key) for key in RECEIPT_FIELDS}
    finally:
        db.close()

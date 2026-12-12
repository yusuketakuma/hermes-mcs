"""Validate human operation payloads and retry decisions without mutating the ledger."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import date

from mcs_util import canonical, positive, valid_hash, valid_text, valid_uuid
from update_policy import release_tag

REFSTAT_APPROVAL_KIND = "refstat_approval_v1"
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def refstats_dir(data_dir) -> str:
    return os.path.join(str(data_dir), "refstats")


def valid_reference_name(name: str) -> bool:
    return isinstance(name, str) and bool(_NAME_RE.fullmatch(name))


def reference_path(data_dir, name: str, stage: str) -> str:
    return os.path.join(refstats_dir(data_dir), stage, name + ".json")



_MAX_ADDITIONAL_ATTEMPTS = 3

_FEATURE = "semantic"
RETRY_PAYLOAD_MAX_BYTES = 1024 * 1024


def retry_job_row(db, project_id, job_id):
    """Identify one semantic job and its unshadowed SQLite rowid."""
    if not db.in_transaction:
        raise sqlite3.DatabaseError("retry_snapshot_required")
    for schema in ('main', 'temp'):
        if db.execute(f"SELECT 1 FROM {schema}.sqlite_schema WHERE type='trigger' "
                      "AND tbl_name='fetch_jobs' COLLATE NOCASE LIMIT 1").fetchone():
            raise sqlite3.DatabaseError("retry_job_trigger_unverified")
    fields = list(db.execute("PRAGMA main.table_xinfo(fetch_jobs)"))
    columns = {row[1].lower() for row in fields}
    alias = next((name for name in ("rowid", "_rowid_", "oid") if name not in columns), None)
    if alias is None:
        raise sqlite3.DatabaseError("retry_job_rowid_unavailable")
    indexes = list(db.execute("PRAGMA main.index_list(fetch_jobs)"))
    table = next((row for row in db.execute("PRAGMA main.table_list(fetch_jobs)")
                  if row[0] == 'main' and row[1] == 'fetch_jobs' and row[2] == 'table'), None)
    pk = [row for row in fields if row[5]]
    rowid_pk = (table is not None and table[4] == 0 and len(pk) == 1
                and pk[0][1].lower() == 'job_id' and pk[0][2].upper() == 'INTEGER'
                and not any(row[3] == 'pk' for row in indexes))
    index = None
    if not rowid_pk:
        for entry in indexes:
            if not entry[2] or entry[4]:
                continue
            name = entry[1].replace('"', '""')
            keys = [row for row in db.execute(f'PRAGMA main.index_xinfo("{name}")') if row[5]]
            if (len(keys) == 1 and isinstance(keys[0][2], str)
                    and keys[0][2].lower() == 'job_id' and keys[0][4] == 'BINARY'):
                index = name
                break
        if index is None:
            raise sqlite3.DatabaseError("retry_job_unique_index_required")
    indexed = '' if rowid_pk else f' INDEXED BY "{index}"'
    select = (f'SELECT "{alias}" AS retry_rowid,\'{alias}\' AS retry_rowid_alias,'
              'job_id,kind,project_id,state,attempts,'
              + ('created_at,' if 'created_at' in columns else 'NULL AS created_at,')
              + ('updated_at,' if 'updated_at' in columns else 'NULL AS updated_at,')
              + f"typeof(payload) AS payload_type FROM main.fetch_jobs{indexed} "
              "WHERE project_id=? AND job_id=? COLLATE BINARY AND kind='semantic' LIMIT 2")
    rows = db.execute(select, (project_id, job_id)).fetchall()
    if len(rows) > 1:
        return None, "invalid_payload"
    if rows and type(rows[0]["retry_rowid"]) is not int:
        raise sqlite3.DatabaseError("retry_job_rowid_unavailable")
    return (rows[0], None) if rows else (None, "job_not_found")


def retry_payload_codec(db):
    encoding = db.execute("PRAGMA encoding").fetchone()[0]
    codec = {"utf-8": "utf-8", "utf-16le": "utf-16-le",
             "utf-16be": "utf-16-be"}.get(encoding.lower() if isinstance(encoding, str) else "")
    if codec is None:
        raise sqlite3.DatabaseError("retry_payload_encoding_unsupported")
    return codec


def _RetryObjectFactory():
    # The stored payload historically accepts duplicate non-version keys.
    # Retain that behavior, but never choose a version from an ambiguous
    # top-level marker (including escaped spellings of the same JSON key).
    from inference_version import VERSION_KEY
    class _RetryObject(dict):
        def __init__(self, pairs):
            super().__init__(pairs)
            self.ambiguous_version = sum(k == VERSION_KEY for k, _ in pairs) > 1
    return _RetryObject


def parse_retry_payload(raw):
    """Parse a stored retry payload under the shared writer/preview contract.

    Returns the decoded JSON value on success (dicts carry an
    ``ambiguous_version`` flag) and ``None`` on malformed input.  Callers
    reject non-dict results and ambiguous version markers themselves.
    """
    try:
        return json.loads(raw, object_pairs_hook=_RetryObjectFactory())
    except (ValueError, TypeError, RecursionError):
        return None


def read_retry_payload(db, row, *, max_bytes=RETRY_PAYLOAD_MAX_BYTES):
    """Read at most the retry payload limit without copying a larger value."""
    if row["payload_type"] != "text":
        return None
    try:
        with db.blobopen("fetch_jobs", "payload", row["retry_rowid"], readonly=True) as blob:
            if len(blob) > max_bytes:
                return None
            raw = blob.read()
        decoded = raw.decode(retry_payload_codec(db))
        return decoded if decoded else None
    except UnicodeError:
        return None


def retry_updated_payload(payload, command_id: str, additional_attempts, attempts: int):
    """Canonical stored payload the retry writer saves for this command.

    Adds ``retry_command_id`` and, for a manual extension,
    ``manual_attempt_limit`` — the same fields the writer appends — so the
    preview/confirm path can apply the writer's stored-size limit to the
    exact bytes it would persist.  Raises ValueError/TypeError on values
    the canonical encoder rejects (e.g. non-finite numbers).
    """
    updated = dict(payload)
    updated["retry_command_id"] = command_id
    if additional_attempts is not None:
        updated["manual_attempt_limit"] = attempts + additional_attempts
    return canonical(updated).decode("utf-8")


class _RetryObject(dict):
    def __init__(self, pairs):
        super().__init__(pairs)
        from inference_version import VERSION_KEY
        self.ambiguous_version = sum(k == VERSION_KEY for k, _ in pairs) > 1


def parse_retry_object(raw):
    """Parse stored semantic payload text with the one contract preview and writer share."""
    if raw is None:
        return None
    # The writer historically accepts duplicate non-version keys.  Retain
    # that behavior, but never choose a version from an ambiguous top-level
    # marker (including escaped spellings of the same JSON key).
    try:
        payload = json.loads(raw, object_pairs_hook=_RetryObject)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(payload, dict) or payload.ambiguous_version:
        return None
    return payload


def bounded_integer(value, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def retry_error(row, payload: dict, additional_attempts=None) -> str | None:
    """Validate an ordinary or explicitly extended semantic retry.

    The same predicate is used by the Discord preview and the receipt writer;
    keeping it here prevents a preview from promising a retry that the writer
    would reject.  A manual extension is valid only for a failed, exhausted
    row and never changes its accumulated attempt or input-generation state.
    """
    if not isinstance(payload, dict):
        return "invalid_payload"
    if 'targets' in payload:
        targets = payload['targets']
        if not isinstance(targets, list) or not targets or any(not positive(mid) for mid in targets):
            return "invalid_payload"
    from inference_version import CURRENT_VERSION, LEGACY_VERSION, read_version
    if read_version(payload) not in (CURRENT_VERSION, LEGACY_VERSION):
        return "unsupported_inference_version"
    state = row["state"] if not isinstance(row, dict) else row.get("state")
    attempts = row["attempts"] if not isinstance(row, dict) \
        else row.get("attempts")
    if state not in {"failed", "pending"}:
        return "job_not_retryable"
    if type(attempts) is not int or attempts < 0:
        return "invalid_attempts"
    from semantic_runtime import MAX_SQL_INTEGER, attempt_limit
    limit = attempt_limit(payload)
    if additional_attempts is None:
        return "attempt_limit" if attempts >= limit else None
    if not bounded_integer(additional_attempts, 1, _MAX_ADDITIONAL_ATTEMPTS):
        return "bad_additional_attempts"
    if state != "failed" or attempts < limit:
        return "additional_attempts_not_allowed"
    if attempts > MAX_SQL_INTEGER - additional_attempts:
        return "attempt_limit_overflow"
    return None


def _v_scan(req: dict, base: set) -> str | None:
    if req.keys() - (base | {"days", "pages"}):
        return "unknown_field"
    if "days" in req and not bounded_integer(req["days"], 1, 365):
        return "bad_days"
    if "pages" in req and not bounded_integer(req["pages"], 1, 40):
        return "bad_pages"
    return None


def _v_retry(req: dict, base: set) -> str | None:
    allowed = base | {"job_id", "expected_payload_hash",
                      "additional_attempts", "reason", "diagnosis_hash", "remediation"}
    if req.keys() - allowed:
        return "unknown_field"
    if not positive(req.get("job_id")):
        return "bad_job_id"
    if not valid_hash(req.get("expected_payload_hash")):
        return "bad_payload_hash"
    if "diagnosis_hash" in req or "remediation" in req:
        if not valid_hash(req.get("diagnosis_hash")):
            return "bad_diagnosis_hash"
        if req.get("remediation") not in ("permission", "scope", "source", "budget", "quality", "model", "jev", "investigate"):
            return "bad_remediation"
        if not valid_text(req.get("reason"), 2000):
            return "bad_reason"
    if "additional_attempts" in req:
        if not bounded_integer(req["additional_attempts"],
                            1, _MAX_ADDITIONAL_ATTEMPTS):
            return "bad_additional_attempts"
        if not valid_text(req.get("reason"), 2000):
            return "bad_reason"
    elif "reason" in req and not valid_text(req["reason"], 2000):
        return "bad_reason"
    return None


def _v_semantic_retire(req: dict, base: set) -> str | None:
    allowed = base | {"job_id", "expected_payload_hash", "min_age_days", "reason"}
    if req.keys() - allowed:
        return "unknown_field"
    if not positive(req.get("job_id")):
        return "bad_job_id"
    if not valid_hash(req.get("expected_payload_hash")):
        return "bad_payload_hash"
    if not bounded_integer(req.get("min_age_days"), 1, 3650):
        return "bad_min_age_days"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    return None


def _v_pause_resume(req: dict, base: set) -> str | None:
    if req.keys() - (base | {"feature"}):
        return "unknown_field"
    if req.get("feature") != _FEATURE:
        return "bad_feature"
    return None


def _v_cloud_control(req: dict, base: set) -> str | None:
    if req.get("project_id") is not None:
        return "bad_project_id"
    if req.keys() - (base | {"reason"}):
        return "unknown_field"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    return None


def _v_slack_setup_discard(req: dict, base: set) -> str | None:
    if req.get("project_id") is not None:
        return "bad_project_id"
    if req.keys() - (base | {"reason", "request_id"}):
        return "unknown_field"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    if not valid_uuid(req.get("request_id")):
        return "bad_request_id"
    return None


def _v_provider_pending_finalize(req: dict, base: set) -> str | None:
    if req.get("project_id") is not None:
        return "bad_project_id"
    if req.keys() - (base | {"reason", "operation"}):
        return "unknown_field"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    if not isinstance(req.get("operation"), str) or re.fullmatch(r"[0-9a-f]{32}", req["operation"]) is None:
        return "bad_operation"
    return None


def _v_adopt_summary(req: dict, base: set) -> str | None:
    allowed = base | {"message_id", "summary_artifact_id",
                      "comparison_hash", "reason"}
    if req.keys() - allowed:
        return "unknown_field"
    if not positive(req.get("message_id")):
        return "bad_message_id"
    if not positive(req.get("summary_artifact_id")):
        return "bad_summary_artifact_id"
    if not valid_hash(req.get("comparison_hash")):
        return "bad_comparison_hash"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    return None


# 🚫 structured dismissal reasons (ROADMAP #19) — optional; a command
# without reason_code keeps working (free-text reason only)
DISMISS_REASON_CODES = ("false_positive", "already_handled", "duplicate",
                        "out_of_scope", "other")


def _v_signal_dismiss(req: dict, base: set) -> str | None:
    allowed = base | {"signal_key", "reason", "reason_code",
                      "expected_signal_artifact_id"}
    if req.keys() - allowed:
        return "unknown_field"
    if not valid_text(req.get("signal_key"), 300):
        return "bad_signal_key"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    if "reason_code" in req and req["reason_code"] not in DISMISS_REASON_CODES:
        return "bad_reason_code"
    if "expected_signal_artifact_id" in req \
            and not positive(req["expected_signal_artifact_id"]):
        return "bad_expected_artifact_id"
    return None


ROUND_CONFIRMATION_STATES = ("confirmed", "assigned", "deferred_to_summary", "external_done")


def _v_round_confirmation(req: dict, base: set) -> str | None:
    allowed = base | {"message_id", "state", "source_hash", "reason"}
    if req.keys() - allowed:
        return "unknown_field"
    if not positive(req.get("message_id")):
        return "bad_message_id"
    if req.get("state") not in ROUND_CONFIRMATION_STATES:
        return "bad_state"
    if not valid_hash(req.get("source_hash")):
        return "bad_source_hash"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    return None


def _v_daily_close(req: dict, base: set) -> str | None:
    allowed = base | {"close_date", "input_hash", "project_ids", "reason"}
    if req.keys() - allowed:
        return "unknown_field"
    try:
        if not isinstance(req.get("close_date"), str) or date.fromisoformat(req["close_date"]).isoformat() != req["close_date"]:
            return "bad_close_date"
    except ValueError:
        return "bad_close_date"
    if not valid_hash(req.get("input_hash")):
        return "bad_input_hash"
    project_ids = req.get("project_ids")
    if project_ids is not None and (
            not isinstance(project_ids, list) or len(project_ids) > 1000
            or any(not positive(pid) for pid in project_ids) or len(set(project_ids)) != len(project_ids)):
        return "bad_project_ids"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    return None


def _v_round_confirmation_batch(req: dict, base: set) -> str | None:
    allowed = base | {"entries", "reason"}
    if req.keys() - allowed:
        return "unknown_field"
    entries = req.get("entries")
    if not isinstance(entries, list) or not entries or len(entries) > 100:
        return "bad_entries"
    commands = set()
    messages = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"message_id", "source_hash", "entry_command_id"}:
            return "bad_entry"
        if not positive(entry.get("message_id")) or not valid_hash(entry.get("source_hash")):
            return "bad_entry"
        if not valid_uuid(entry.get("entry_command_id")):
            return "bad_entry"
        if entry["entry_command_id"] in commands or entry["message_id"] in messages:
            return "duplicate_entry"
        commands.add(entry["entry_command_id"])
        messages.add(entry["message_id"])
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    return None


def _v_round_confirmation_withdraw(req: dict, base: set) -> str | None:
    allowed = base | {"message_id", "confirmation_command_id", "confirmation_record", "card_id", "reason"}
    if req.keys() - allowed:
        return "unknown_field"
    if not positive(req.get("message_id")):
        return "bad_message_id"
    if not valid_uuid(req.get("confirmation_command_id")):
        return "bad_confirmation_command_id"
    if req.get("confirmation_record") not in (None, "round_confirmations", "notification_triage"):
        return "bad_confirmation_record"
    if req.get("card_id") is not None and not positive(req.get("card_id")):
        return "bad_card_id"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    return None



# MCSの外で済んだ対応の手段。自由文ではなく集計できる固定語だけを保存する。
HANDLED_OUTSIDE_CHANNELS = ("phone", "fax", "in_person", "other")
HANDLED_OUTSIDE_TARGETS = ("signal", "loop", "task", "message")


def _v_handled_outside(req: dict, base: set) -> str | None:
    allowed = base | {"target_kind", "channel", "reason", "note", "signal_key",
                      "expected_signal_artifact_id", "loop_artifact_id",
                      "request_id", "expected_revision", "message_id"}
    if req.keys() - allowed:
        return "unknown_field"
    if req.get("target_kind") not in HANDLED_OUTSIDE_TARGETS:
        return "bad_target_kind"
    if req.get("channel") not in HANDLED_OUTSIDE_CHANNELS:
        return "bad_channel"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    if "note" in req and not valid_text(req.get("note"), 500, nullable=True):
        return "bad_note"
    target = req["target_kind"]
    for field in ("signal_key", "expected_signal_artifact_id", "loop_artifact_id",
                  "request_id", "expected_revision", "message_id"):
        required = (target == "signal" and field in ("signal_key", "expected_signal_artifact_id")) \
            or (target == "loop" and field == "loop_artifact_id") \
            or (target == "task" and field in ("request_id", "expected_revision")) \
            or (target == "message" and field == "message_id")
        present = field in req
        if required and not present:
            return "bad_" + field
        if present and not required:
            return "unknown_field"
    if target == "signal":
        if not valid_text(req.get("signal_key"), 300):
            return "bad_signal_key"
        if not positive(req.get("expected_signal_artifact_id")):
            return "bad_expected_artifact_id"
    elif target == "loop":
        if not positive(req.get("loop_artifact_id")):
            return "bad_loop_artifact_id"
    elif target == "task":
        if not positive(req.get("request_id")) or not positive(req.get("expected_revision")):
            return "bad_revision_or_id"
    elif not positive(req.get("message_id")):
        return "bad_message_id"
    return None


# ⚠ report target parts (card modal select) — stored verbatim
EXTRACT_FEEDBACK_FIELDS = ("summary", "urgency", "meds", "symptoms",
                           "requests", "vitals", "patient_context", "labs",
                           "events", "other")


def _v_extract_feedback(req: dict, base: set) -> str | None:
    if req.keys() - (base | {"message_id", "artifact_id", "field",
                             "reason", "source_key"}):
        return "unknown_field"
    if not positive(req.get("message_id")) \
            or not positive(req.get("artifact_id")):
        return "bad_extract_ref"
    if req.get("field") not in EXTRACT_FEEDBACK_FIELDS:
        return "bad_field"
    if 'source_key' in req:
        from attachment_feedback import valid_key
        if not valid_key(req['source_key']):
            return 'bad_extract_ref'
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    return None


def _v_signal_policy(req: dict, base: set) -> str | None:
    if req.keys() - (base | {"policy", "reason"}):
        return "unknown_field"
    if (not isinstance(req.get("policy"), dict)
            or not req["policy"]
            or not all(isinstance(k, str) for k in req["policy"])):
        return "bad_policy"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    return None


def _v_refstat_approve(req: dict, base: set) -> str | None:
    if req.keys() - (base | {"name", "file_hash", "reason"}):
        return "unknown_field"
    if not valid_reference_name(req.get("name")):
        return "bad_refstat_name"
    if not valid_hash(req.get("file_hash")):
        return "bad_file_hash"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    return None


def _v_restore_approve(req: dict, base: set) -> str | None:
    # Per-restore consent for a schema-bump DB replace — bound to
    # the exact loss report (report_id) + backup bytes/schema, so an
    # earlier update/rollback approval can never substitute. Same
    # projectless lifecycle surface as the update ops.
    if req.get("project_id") is not None:
        return "bad_project_id"
    allowed = base | {"report_id", "backup_sha256", "backup_schema",
                      "reason"}
    if req.keys() - allowed:
        return "unknown_field"
    if not valid_hash(req.get("report_id")):
        return "bad_report_id"
    if not valid_hash(req.get("backup_sha256")):
        return "bad_backup_sha256"
    if type(req.get("backup_schema")) is not int \
            or req["backup_schema"] < 0:
        return "bad_backup_schema"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    return None


def _v_update(req: dict, base: set) -> str | None:
    # System-wide lifecycle ops — no project_id (the mcs_requests
    # early-return routes them here before the positive-pid gate).
    # tag/target_sha/base_sha pin WHAT is being approved so a moved
    # tag can never silently redirect the apply (F5/S18).
    if req.get("project_id") is not None:
        return "bad_project_id"
    if req.get("cmd") == "ops.update_apply":
        allowed = base | {"tag", "reason", "target_sha", "base_sha"}
    else:
        # rollback only needs an optional tag hint — silently
        # accepted-but-ignored fields are worse than a rejection
        allowed = base | {"tag", "reason"}
    if req.keys() - allowed:
        return "unknown_field"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    if req.get("cmd") == "ops.update_apply" and "tag" not in req:
        return "bad_tag"
    # the updater's grammar, so a notified (opted-in prerelease) tag is
    # approvable; the opt-in itself is enforced in _apply_update_op_tx
    if "tag" in req and not release_tag(req["tag"]):
        return "bad_tag"
    for k in ("target_sha", "base_sha"):
        if k in req and (not isinstance(req[k], str)
                         or not re.fullmatch(r"[0-9a-f]{40}",
                                             req[k])):
            return "bad_sha"
    return None



def _v_patient_notify_level(req: dict, base: set) -> str | None:
    if req.keys() - (base | {"level", "reason", "review_after_days"}):
        return "unknown_field"
    if req.get("level") not in ("all", "reduced", "digest_only"):
        return "bad_notify_level"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    if "review_after_days" in req and not bounded_integer(req["review_after_days"], 1, 365):
        return "bad_review_after_days"
    return None

def _v_previsit(req: dict, base: set) -> str | None:
    command = req.get("cmd")
    if command == "ops.previsit_assignment_set":
        allowed = base | {"staff_id", "transport", "account_scope", "recipient_id",
                          "expected_revision", "reason"}
        if req.keys() - allowed:
            return "unknown_field"
        if (not isinstance(req.get("staff_id"), str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", req["staff_id"])):
            return "bad_staff_id"
        if req.get("transport") not in ("lineworks", "slack", "discord"):
            return "bad_transport"
        recipient = req.get("recipient_id")
        if (not isinstance(recipient, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,63}", recipient)):
            return "bad_recipient_id"
        scope = req.get("account_scope")
        scope_fields = {"profile", "application_id", "team_id", "route_epoch"}
        if not isinstance(scope, dict) or scope.keys() != scope_fields:
            return "bad_account_scope"
        if any(not isinstance(scope.get(key), str)
               or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", scope[key])
               for key in ("profile", "application_id", "team_id")):
            return "bad_account_scope"
        if type(scope.get("route_epoch")) is not int or scope["route_epoch"] < 1:
            return "bad_account_scope"
    elif command == "ops.previsit_assignment_revoke":
        allowed = base | {"expected_revision", "reason"}
        if req.keys() - allowed:
            return "unknown_field"
    elif command == "ops.previsit_visit_date_set":
        allowed = base | {"visit_date", "expected_revision", "reason"}
        if req.keys() - allowed:
            return "unknown_field"
        try:
            if (not isinstance(req.get("visit_date"), str)
                    or date.fromisoformat(req["visit_date"]).isoformat() != req["visit_date"]):
                return "bad_visit_date"
        except ValueError:
            return "bad_visit_date"
    else:
        return "unknown_ops_cmd"
    if type(req.get("expected_revision")) is not int or req["expected_revision"] < 0:
        return "bad_expected_revision"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    return None


def _v_local_rebuild(req, base):
    from extract_llm_local_rebuild import validate_operation
    return validate_operation(req, base)


def _v_patient_context_reset(req, base):
    from patient_context_reset import validate_operation
    return validate_operation(req, base)


def _v_drug_alias(req, base):
    from drug_alias import validate_operation
    return validate_operation(req, base)


def _v_jev_model(req, base):
    from jev_model_setup import validate_operation
    return validate_operation(req, base)


def _v_external_transfer(req, base):
    from external_transfer import validate_operation
    return validate_operation(req, base)


def _v_settings_apply(req, base):
    from settings_ops import validate_operation
    return validate_operation(req, base)


_OPS_VALIDATORS = {
    "ops.drug_alias_apply": _v_drug_alias,
    "ops.drug_alias_rollback": _v_drug_alias,
    "ops.external_transfer_acknowledge": _v_external_transfer,
    "ops.cloud_stop": _v_cloud_control,
    "ops.cloud_resume": _v_cloud_control,
    "ops.cloud_local_rebuild_approve": _v_local_rebuild,
    "ops.patient_context_reset": _v_patient_context_reset,
    "ops.slack_setup_discard": _v_slack_setup_discard,
    "ops.provider_pending_finalize": _v_provider_pending_finalize,
    "ops.jev_model_set": _v_jev_model,
    "ops.settings_apply": _v_settings_apply,
    "ops.scan": _v_scan,
    "ops.retry": _v_retry,
    "ops.semantic_retire": _v_semantic_retire,
    "ops.pause": _v_pause_resume,
    "ops.resume": _v_pause_resume,
    "ops.adopt_summary": _v_adopt_summary,
    "ops.signal_dismiss": _v_signal_dismiss,
    "ops.round_confirmation": _v_round_confirmation,
    "ops.daily_close": _v_daily_close,
    "ops.round_confirmation_batch": _v_round_confirmation_batch,
    "ops.round_confirmation_withdraw": _v_round_confirmation_withdraw,
    "ops.handled_outside": _v_handled_outside,
    "ops.extract_feedback": _v_extract_feedback,
    "ops.signal_policy": _v_signal_policy,
    "ops.refstat_approve": _v_refstat_approve,
    "ops.restore_approve": _v_restore_approve,
    "ops.update_apply": _v_update,
    "ops.update_rollback": _v_update,
    "ops.previsit_assignment_set": _v_previsit,
    "ops.previsit_assignment_revoke": _v_previsit,
    "ops.previsit_visit_date_set": _v_previsit,
    "ops.patient_notify_level_set": _v_patient_notify_level,
}


def validate_ops(req: dict, common: set[str]) -> str | None:
    """Validate the operation-specific portion after common identity checks."""
    base = set(common)
    if req.get("cmd") == "ops.mcs_reaction":
        from stamp_write import validate_operation
        return validate_operation(req, base)
    if req.get("cmd") == "ops.mcs_reaction_local":
        from stamp_write import validate_local_operation
        return validate_local_operation(req, base)
    handler = _OPS_VALIDATORS.get(req.get("cmd"))
    return handler(req, base) if handler else "unknown_ops_cmd"

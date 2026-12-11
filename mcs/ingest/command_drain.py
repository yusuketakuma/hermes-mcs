"""data/cmd に置かれた依頼ファイルを検証し、受領記録・取得ジョブへ取り込んでから消費する。

解析できない書きかけのファイルは次の取込みまで残し、決まった理由で受け付けられない
ファイルは .invalid へ退避する（Oracle B12）。
"""
import os
import sqlite3
import time
from contextlib import suppress

import mcs_requests
from job_ops import _valid_history_payload
from mcs_requests import QUEUED_REQUEST_RE
from mcs_util import HOME, loads_dict, payload_hash, positive, valid_uuid

CMD_DIR = os.path.join(HOME, "data", "cmd")
CMD_TORN_S = 3600


def _valid_cmd(req) -> tuple[bool, str]:
    """Strict command schema — malformed input must never raise (Oracle B12)."""
    if not isinstance(req, dict) or req.get("cmd") != "import":
        return False, "unknown_cmd"
    pid = req.get("project_id")
    if not positive(pid):
        return False, "bad_project_id"
    for k, lo, hi in (("days", 1, 365), ("pages", 1, 40)):
        if k not in req:
            continue
        v = req[k]
        if type(v) is not int or not (lo <= v <= hi):
            return False, f"bad_{k}"
    return True, ""


def _restart_import(ledger, req, now):
    """Validate and restart failed full-history imports in one short owner transaction."""
    import initial_import_state
    if ledger.db.in_transaction:
        raise RuntimeError("import_command_transaction_active")
    with ledger.db:
        ledger.db.execute("UPDATE fetch_jobs SET job_id=job_id WHERE 0")
        if ledger.db.execute("SELECT 1 FROM patients WHERE project_id=?", (req["project_id"],)).fetchone() is None:
            return "project_not_found"
        job = ledger.db.execute("SELECT * FROM fetch_jobs WHERE kind='history' AND project_id=? "
                                "AND message_id=0 AND state='failed'", (req["project_id"],)).fetchone()
        try:
            payload = initial_import_state.failed_history_restart(ledger.db, req["project_id"], job)
        except ValueError:
            return "invalid_payload"
        if payload is None:
            return None
        payload["pages"] = max(payload.get("pages", 10), req.get("pages", 10))
        initial_import_state.restart_history_tx(ledger.db, req["project_id"], job["job_id"], payload, now)
        return "restarted"


def _asserts_never_started(req) -> bool:
    """An approved card/part resolve that settles on the journal's
    ``no_journal_started`` proof (the operator's not-sent attestation)."""
    evidence = req.get("evidence") if isinstance(req, dict) else None
    return (isinstance(evidence, dict) and evidence.get("proof") == "no_journal_started"
            and req.get("result") == "mark_not_sent" and req.get("cmd") in ("ops.card_resolve", "ops.card_part_resolve"))


def drain_commands(ledger, result, cmd_dir: str = CMD_DIR, *, consent_only=False):
    """Consume queued bot requests into durable fetch_jobs FIRST. Files may
    arrive mid-write (producer writes non-atomically): a parse failure is
    left in place for the next drain, never consumed."""
    try:
        import notify_spool
        consent_only = consent_only or notify_spool.restore_awaiting_consent(
            os.path.dirname(cmd_dir)) is not None
        # While the restore marker stands, the journal-vs-DB reconcile has not
        # finished: a "never started" approval could still be refuted by it.
        reconcile_pending = notify_spool.restore_pending(os.path.dirname(cmd_dir)) is not None
    except Exception:
        # Preserve queued writes when the restore guard cannot be read.
        consent_only = reconcile_pending = True
    try:
        # A writer holding the queue lock is publishing an earlier command: wait for the
        # next drain instead of overtaking it (mcs_requests.queue_lock).
        with mcs_requests.queue_lock(cmd_dir, wait=False) as locked:
            if not locked:
                return
            # Legacy queued input predates numbered requests; keep each group's lexical order.
            names = sorted(os.listdir(cmd_dir), key=lambda name: (bool(QUEUED_REQUEST_RE.match(name)), name))
    except OSError:
        return
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(cmd_dir, name)
        try:
            req = mcs_requests.read_command(path)
        except (OSError, ValueError, RecursionError):
            # WatchPaths can fire while a producer is still writing. Never
            # consume a request until it is complete enough to validate.
            # One still unparsable after CMD_TORN_S is a torn write, not
            # an in-flight one — quarantine it instead of re-reading forever.
            with suppress(OSError):
                if time.time() - os.path.getmtime(path) > CMD_TORN_S:
                    os.replace(path, path + ".invalid")
                    result["errors"].append("cmd_invalid: unparsable")
            continue
        if consent_only and (not isinstance(req, dict)
                             or req.get("cmd") != "ops.restore_approve"):
            # All writes, including legacy imports, stay queued while a
            # restore can replace this database after human consent.
            continue
        if reconcile_pending and _asserts_never_started(req):
            continue
        if isinstance(req, dict) and isinstance(req.get("cmd"), str) \
                and (req["cmd"].startswith("request.")
                     or req["cmd"].startswith("ops.")):
            try:
                if not valid_uuid(req.get("command_id")):
                    raise ValueError("bad_command_id")
                payload_hash(req)
            except (ValueError, UnicodeError, RecursionError):
                os.replace(path, path + ".invalid")
                result["errors"].append("cmd_invalid: bad_request_identity")
                continue
            # Retryable storage exceptions propagate: do not consume a command whose commit failed.
            # ops.card_resolve carries no normal project_id — its scope is
            # derived from the stored render/coverage — so it must branch
            # before the common apply_command validation would reject it.
            try:
                if req["cmd"] == "ops.card_part_tracking_ack":
                    import notify_tracking_ack
                    receipt = notify_tracking_ack.apply(ledger, req)
                elif req["cmd"] == "ops.card_part_resolve":
                    import notify_recovery
                    import notify_attachment_confirm
                    import notify_card_resolve
                    receipt = notify_recovery.apply_card_part_resolve(ledger, req)
                elif req["cmd"] == "ops.attachment_identity_confirm":
                    import notify_recovery
                    import notify_attachment_confirm
                    import notify_card_resolve
                    receipt = notify_attachment_confirm.apply_attachment_identity_confirm(ledger, req)
                elif req["cmd"] == "ops.card_resolve":
                    import notify_recovery
                    import notify_attachment_confirm
                    import notify_card_resolve
                    receipt = notify_card_resolve.apply_card_resolve(ledger, req)
                else:
                    receipt = mcs_requests.apply_command(ledger, req)
            except mcs_requests.AliasCommitUnknown:
                # Keep the command for receipt-first reconciliation; other
                # commands can run only if the database has closed its TX.
                result['errors'].append('drug_alias_commit_unknown')
                if ledger.db.in_transaction:
                    raise
                continue
            except mcs_requests.AliasRecoveryRequired:
                # The config switch could not be verified or restored: the
                # journal and config need explicit recovery, as for an
                # uncertain commit. Never swallow this into a per-command error.
                result['errors'].append('drug_alias_recovery_required')
                if ledger.db.in_transaction:
                    raise
                continue
            except mcs_requests.AliasRetirementUnavailable as error:
                # Hold only the affected alias apply; never continue on a
                # connection whose transaction could still be committed.
                if error.reason not in result['errors']:
                    result['errors'].append(error.reason)
                if ledger.db.in_transaction:
                    raise
                continue
            except (ValueError, TypeError, KeyError, UnicodeError,
                    RecursionError, sqlite3.IntegrityError,
                    sqlite3.DataError) as e:
                # a deterministic data failure (a corrupt stored receipt,
                # a payload the handler cannot read) would re-fire on
                # every drain and fail each tick: quarantine the file.
                # A constraint/data error from SQLite is just as
                # per-command. Busy/locked storage, a damaged file and a
                # not-ready schema (RuntimeError) still propagate so the
                # command is never consumed.
                with suppress(sqlite3.Error):
                    getattr(ledger, "db", ledger).rollback()
                os.replace(path, path + ".invalid")
                result["errors"].append(
                    f"cmd_invalid: apply_failed {type(e).__name__}")
                continue
            if receipt["outcome"] == "rejected":
                result["errors"].append("cmd_invalid: " + receipt["error"])
            elif receipt.get("scheduled") is True \
                    and receipt.get("cmd") in (
                        "ops.update_apply", "ops.update_rollback",
                        "ops.restore_approve"):
                # The committed receipt is the approval boundary — spawn
                # the detached updater only AFTER commit, never inside
                # apply_tx (S9). The spawned process re-verifies via
                # receipt scan; argv/loop state is never trusted. A
                # restore consent re-enters the held rollback at once
                # instead of waiting for the next scheduled check.
                try:
                    import update_launch
                    update_launch.spawn_detached(
                        root=HOME, data_dir=os.path.join(HOME, "data"),
                        hermes_wrapper=update_launch.HERMES_WRAPPER,
                        environment=os.environ)
                except Exception:
                    result["errors"].append("update_spawn_failed")
            # Receipt makes the next drain idempotent.
            with suppress(OSError):
                os.unlink(path)
            result["command_commands"] = result.get("command_commands", 0) + 1
            bucket = ("request_commands" if req["cmd"].startswith("request.")
                      else "ops_commands")
            result[bucket] = result.get(bucket, 0) + 1
            continue
        ok, reason = _valid_cmd(req)
        restarted = False
        if ok:
            outcome = _restart_import(ledger, req, time.time())
            restarted = outcome == "restarted"
            if outcome is not None and not restarted:
                ok, reason = False, outcome
        if ok and not restarted:
            since = int(time.time() - req.get("days", 14) * 86400)
            floor = ledger.history_floor(req["project_id"])
            if floor and floor <= since:
                ok, reason = False, "already_floored"
            else:
                # A deeper request must revisit the old cutoff page: rows
                # below that cutoff were filtered out before persistence.
                existing = ledger.history_job(req["project_id"])
                if existing:
                    try:
                        pl = loads_dict(existing["payload"] or "{}")
                        if not _valid_history_payload(pl):
                            raise ValueError
                    except ValueError:
                        ledger.job_fail(existing["job_id"],
                                        reason_code="invalid_payload")
                        existing = None
                if existing:
                    if since < pl["since"]:
                        pl["page"] = 1
                        pl["stalls"] = 0
                        pl.pop("walk", None)
                    pl["since"] = min(since, pl.get("since", since))
                    pl["pages"] = max(pl.get("pages", 10),
                                      req.get("pages", 10))
                    pl["trickle"] = False
                    if existing["state"] == "failed":
                        ledger.db.execute("UPDATE fetch_jobs SET state='pending' WHERE job_id=?", (existing["job_id"],))
                    ledger.job_defer(existing["job_id"], 0, payload=pl)
                else:
                    ledger.job_add("history", req["project_id"], payload={
                        "since": since, "page": 1,
                        "pages": req.get("pages", 10), "cmd": name})
        if ok:
            with suppress(OSError):
                os.unlink(path)
        else:
            with suppress(OSError):
                os.replace(path, path + ".invalid")
        if not ok:
            result["errors"].append(f"cmd_invalid: {reason}")

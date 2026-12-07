"""Publish committed notification specs and restore gates to the worker filesystem.

The caller owns borrowed SQLite lifetime and commits new renders before
publish_specs. Publication witnesses commit in bounded groups after the files are durable. Recovery repairs
already committed stored bytes; it never sends or consumes worker claims.
The caller's run lock serializes publication with restore reconciliation.
"""
from __future__ import annotations

import json
import os
import time
from contextlib import suppress

import mcs_runtime
from mcs_util import canonical
from safe_io import atomic_write, read_json_nofollow
import notify_scope
import update_journal

RESTORE_MARKER = "restore_pending.json"


RESTORE_RECEIPT = "restore_reconcile.json"


def data_root(ledger) -> str:
    """The ledger's own data dir (…/.mcs/data) — derived, never assumed."""
    main = getattr(ledger, "db", ledger).execute(
        "PRAGMA database_list").fetchone()["file"]
    return os.path.dirname(os.path.abspath(main))


def notify_dirs(root: str) -> dict:
    return {name: os.path.join(root, name) for name in
            ("discord_render", "discord_state", "slack_render", "slack_state",
             "lineworks_render", "lineworks_state", "flags",
             "cmd_int", "cmd_results", "restore_specs")}


def ensure_dirs(root: str) -> None:
    for path in notify_dirs(root).values():
        os.makedirs(path, mode=0o700, exist_ok=True)


def restore_pending(root: str) -> dict | None:
    """A restore marker blocks every send grant until reconcile runs.
    A corrupt or unreadable marker still blocks — fail closed."""
    path = os.path.join(root, RESTORE_MARKER)
    backup_restore = any(os.path.lexists(os.path.join(root, name)) for name in (
        "restore.json", "backup_restore_approval.json",
        "backup_restore_resume.json", "backup_restore_blocked.json"))
    try:
        data = read_json_nofollow(path, 1024 * 1024)
    except FileNotFoundError:
        return {"unreadable": True} if backup_restore or os.path.lexists(path) else None
    except (OSError, ValueError, RecursionError):
        return {"unreadable": True}
    if (backup_restore or isinstance(data, dict)
            and data.get("by") == "mcs_backup_restore") and (
            not isinstance(data, dict)
            or data.get("by") != "mcs_backup_restore"
            or data.get("phase") != "awaiting_consent"):
        return {"unreadable": True}
    if isinstance(data, dict) and (
            data.get("phase") in ("restored", "awaiting_consent")
            or ("phase" not in data and "restored_at" in data)):
        return data
    return {"unreadable": True}


def mark_restored(root: str, backup_path=None, by="manual",
                  now=None, phase="restored", report_id=None) -> str:
    """Durable 'a restore happened' witness — written by every restore
    path so the runner can hold sends until reconcile completes.
    phase='awaiting_consent' holds sends while a schema-bump rollback
    waits on its per-restore human approval; nothing was swapped yet,
    so restored_at stays unset and reconcile must NOT clear it."""
    marker = {"v": 1, "phase": phase, "backup_path": backup_path,
              "by": by, "at": now if now is not None else time.time()}
    if phase == "restored":
        marker["restored_at"] = marker["at"]
    if report_id is not None:
        marker["report_id"] = report_id
    return publish_file(root, RESTORE_MARKER, canonical(marker))


def restore_awaiting_consent(root: str) -> dict | None:
    """Hold writers for pending consent or an unreadable restore phase."""
    marker = restore_pending(root)
    if isinstance(marker, dict) and marker.get("by") == "mcs_backup_restore":
        from mcs_restore import writers_resumed
        if writers_resumed(root):
            # Adoption does not authorize delivery or reconciliation. Keep the
            # awaiting_consent marker intact for both of those independent gates.
            return None
    if isinstance(marker, dict) \
            and (marker.get("phase") == "awaiting_consent"
                 or marker.get("unreadable")):
        return marker
    return None


def restore_writer_hold(root: str) -> dict | None:
    """Writers must stay stopped while a restore is unresolved: an
    awaiting_consent or unreadable restore phase, or an updater/recover-owned
    unfinished restore witness. An adopted backup restore resumes writers
    through writers_resumed while delivery stays held, so it never answers
    here. Kept beside the other restore gates so standalone, CLI entry
    points and the updater share one reading."""
    state = update_journal.load_state(os.path.join(root, "update_state.json"))
    if state.get("_corrupt"):
        return {"unreadable": True}
    if "restore_consent" in state or (state.get("applying") or {}).get("restore_incomplete"):
        return {"journal_hold": True}
    marker = restore_awaiting_consent(root)
    if marker is not None:
        return marker
    marker = restore_pending(root)
    if marker is not None and marker.get("by") in ("mcs_update", "mcs_recover"):
        return marker
    return None


def clear_restore_pending(root: str) -> None:
    marker = restore_pending(root)
    if ((marker or {}).get("by") == "mcs_backup_restore"
            or os.path.lexists(os.path.join(root, "restore.json"))):
        raise ValueError("backup_restore_delivery_remains_held")
    with suppress(FileNotFoundError):
        os.unlink(os.path.join(root, RESTORE_MARKER))


def publish_file(directory: str, name: str, raw: bytes) -> str:
    """mkstemp -> fsync -> os.replace -> dir fsync. Never a partial file."""
    path = os.path.join(directory, name)
    atomic_write(path, lambda stream: stream.write(raw), binary=True,
                 tmp_prefix=".pub-", tmp_suffix="", makedirs=False,
                 require_dir=False)
    return path


def _notify_flags(cfg: dict, root: str) -> dict:
    """The effective interactive/kill-switch state flags/notify.json states (no time)."""
    n = notify_scope.notify_cfg(cfg)
    route_list = notify_scope.routes(cfg)
    return {
        "interactive": notify_scope.interactive_enabled(cfg),
        "kill_switch": not notify_scope.interactive_enabled(cfg),
        "transport": notify_scope.active_transport(cfg),
        "route_epoch": notify_scope.route_epoch(cfg),
        "routes": [dict(route) for route in route_list],
        "route_epochs": {route["route_id"]: notify_scope.route_epoch(cfg, route["route_id"])
                         for route in route_list if route["route_id"] != "default"},
        "card_thread": n.get("card_thread") is True,
        "restore_pending": restore_pending(root) is not None,
        # the Hermes plugin stands down when MCS runs its own connector
        "runtime_mode": mcs_runtime.mode(cfg),
    }


def _flags_published(root: str, name: str, flags: dict) -> bool:
    """Whether flags/<name> already holds ``flags`` (its "at" time aside)."""
    try:
        with open(os.path.join(notify_dirs(root)["flags"], name), "rb") as f:
            prior = json.loads(f.read())
        if not isinstance(prior, dict):
            return False
        prior.pop("at", None)
        # a stored NaN or a too-deep value cannot be compared: replace it
        return canonical(prior) == canonical(flags)
    except (OSError, ValueError, RecursionError):
        return False


def _publish_flags_file(root: str, name: str, flags: dict) -> bool:
    if _flags_published(root, name, flags):
        return False
    publish_file(notify_dirs(root)["flags"], name, canonical({**flags, "at": time.time()}))
    return True


def notify_flags_current(cfg: dict, root: str) -> bool:
    """Whether flags/notify.json already states ``cfg``'s effective flags (read only)."""
    return _flags_published(root, "notify.json", _notify_flags(cfg, root))


def publish_flags(cfg: dict, root: str) -> bool:
    """flags/notify.json — the plugin's DB-free view of the effective
    interactive/kill-switch state. Published only when it changes."""
    return _publish_flags_file(root, "notify.json", _notify_flags(cfg, root))


def publish_restore_holds(ledger, root: str) -> bool:
    """flags/restore_holds.json — delivery_ids under an unreleased
    restore hold. The delivery worker reads it DB-free at every pre-send
    check, so a held delivery's spec (kept as reconcile evidence) can
    never turn into a send. Published only when it changes."""
    db = getattr(ledger, "db", ledger)
    held = sorted(str(r[0]) for r in db.execute(
        "SELECT delivery_id FROM notification_restore_holds "
        "WHERE released_at IS NULL AND delivery_id IS NOT NULL"))
    return _publish_flags_file(root, "restore_holds.json", {"held_delivery_ids": held})


def _spec_publication_blocked(db, delivery_id, transport):
    """A held resource part, a part a restore beyond the journal horizon
    made unknown, or an unstarted Slack file group keeps its delivery off
    the spool: the worker replays a spec from the journal alone, and the
    compacted journal cannot show that such a part never ran."""
    restore_reasons = (notify_scope.RESTORE_BEYOND_JOURNAL_HORIZON,
                       *notify_scope.RESTORE_UNRESOLVABLE_PART_REASONS)
    marks = ",".join("?" for _ in restore_reasons)
    return db.execute(
        "SELECT 1 FROM notification_render_parts WHERE delivery_id=? AND ("
        "(state='held' AND error_code IN ('thread_cleanup_budget_exceeded','part_budget_exceeded',"
        "'blank_part_unrepresentable','attachment_upload_identity_unverified')) OR "
        f"(state='unknown' AND error_code IN ({marks})) OR "
        "(?='slack' AND state='pending' AND kind='file_group' AND attempt_id IS NULL AND error_code=?)) "
        "LIMIT 1", (delivery_id, *restore_reasons, transport, notify_scope.RESTORE_BEYOND_JOURNAL_HORIZON),
    ).fetchone() is not None


def _mark_published(db, marks):
    with db:
        db.executemany(
            "UPDATE notification_renders SET spec_published=1,"
            "first_published_at=COALESCE(first_published_at,?),"
            "updated_at=? WHERE delivery_id=?", marks)


def publish_specs(db, dirs, specs, now) -> list:
    """Publish durable committed specs, then acknowledge each bounded successful prefix."""
    if db.in_transaction:
        raise ValueError("notification_publication_transaction_active")
    published, marks = [], []
    try:
        for spec in specs:
            transport = spec["delivery"].get("transport", "discord")
            if _spec_publication_blocked(db, spec["delivery_id"], transport):
                continue
            path = publish_file(dirs[transport + "_render"],
                                spec["delivery_id"] + ".json", canonical(spec))
            marks.append((now, now, spec["delivery_id"]))
            published.append(path)
            if len(marks) == 10:
                ready, marks = marks, []
                _mark_published(db, ready)
    finally:
        # Preserve a durable prefix even when a later atomic file publish fails.
        if marks:
            _mark_published(db, marks)
    return published


def publish_committed(ledger, db, specs, now) -> list:
    """Publish specs of a committed render transaction; call only after the commit."""
    if not specs:
        return []
    root = data_root(ledger)
    ensure_dirs(root)
    return publish_specs(db, notify_dirs(root), specs, now)


RECOVER_INTERVAL_S = 60   # recovery is periodic repair, not command-latency work


def recover(ledger, cfg, result) -> dict:
    """Startup/periodic recovery for the file-published plane: republish
    queued/held renders and delivered plans with pending parts whose
    spec file is missing, repair the flags file, and surface stale
    claims for the health layer. Never consumes
    .claimed work — a claim is not proof the worker is dead.
    Runs at most once per RECOVER_INTERVAL_S (persisted in the ledger, so a
    restart does not reset the cadence): a commands pass with work queued
    can run every few seconds and the scan cost must not hold the run lock
    each time."""
    db = getattr(ledger, "db", ledger)
    root = data_root(ledger)
    dirs = notify_dirs(root)
    ensure_dirs(root)
    now = time.time()
    fixed = {"republished": 0, "missing_claimed": 0}
    # The current send policy and restore holds must be visible before every command.
    publish_flags(cfg, root)
    publish_restore_holds(ledger, root)
    last = db.execute(
        "SELECT last_run_at FROM notify_recovery_state WHERE singleton=1").fetchone()
    if last is not None and isinstance(last[0], (int, float)) and 0 <= now - last[0] < RECOVER_INTERVAL_S:
        fixed["deferred"] = "interval"
        return fixed
    # Read and publish outside any write transaction (stat + fsync per
    # render must not hold the ledger lock), then one short transaction
    # that updates only rows still in the state that was read.
    marks = []
    for r in db.execute(
            "SELECT delivery_id,spec_json,transport,state FROM notification_renders r "
            "WHERE (state IN ('queued','held') OR (state='delivered' "
            "AND r.delivery_id IN (SELECT delivery_id FROM notification_render_parts "
            "WHERE state='pending'))) "
            "AND NOT EXISTS (SELECT 1 FROM notification_restore_holds h "
            "WHERE h.released_at IS NULL AND (h.delivery_id=r.delivery_id "
            "OR h.card_id=r.card_id))").fetchall():
        if _spec_publication_blocked(db, r["delivery_id"], r["transport"]):
            continue
        path = os.path.join(dirs[r["transport"] + "_render"],
                            r["delivery_id"] + ".json")
        if os.path.isfile(path):
            marks.append((r, False))
        elif r["spec_json"]:
            publish_file(dirs[r["transport"] + "_render"],
                         r["delivery_id"] + ".json",
                         r["spec_json"].encode("utf-8"))
            marks.append((r, True))
    with db:
        db.execute("BEGIN IMMEDIATE")
        for r, republished in marks:
            if republished:
                n = db.execute(
                    "UPDATE notification_renders SET spec_published=1,"
                    "first_published_at=COALESCE(first_published_at,?),"
                    "updated_at=? WHERE delivery_id=? AND state=?",
                    (now, now, r["delivery_id"], r["state"])).rowcount
                fixed["republished"] += n
            else:
                db.execute(
                    "UPDATE notification_renders SET spec_published=1 "
                    "WHERE delivery_id=? AND state=?",
                    (r["delivery_id"], r["state"]))
    retired = notify_scope.retired_transports(cfg)
    stale = {"live": 0, "retired": 0}
    for t in notify_scope.SUPPORTED_TRANSPORTS:
        try:
            names = [os.path.join(dirs[t + "_render"], n)
                     for n in os.listdir(dirs[t + "_render"])
                     if n.endswith(".json.claimed")]
        except OSError:
            continue
        for n in names:
            with suppress(OSError):
                if now - os.stat(n).st_mtime > 60:
                    stale["retired" if t in retired else "live"] += 1
    # a claim left on a transport switched away from is disclosed,
    # never live delivery trouble (the claim itself is kept)
    fixed["missing_claimed"] = stale["live"]
    fixed["retired_claimed"] = stale["retired"]
    if stale["live"]:
        result.setdefault("errors", []).append(
            f"claimed_specs_stale:{stale['live']}")
    with db:
        db.execute("INSERT INTO notify_recovery_state(singleton,last_run_at) VALUES(1,?) "
                   "ON CONFLICT(singleton) DO UPDATE SET last_run_at=excluded.last_run_at",
                   (now,))
    return fixed

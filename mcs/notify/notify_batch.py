"""Batch ordinary per-patient posts into the existing threaded card pipeline."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from mcs_queries import JST
import notify_levels

MARKER = "_patient_batch"
DEFAULT_WINDOW_MINUTES = 120


def settings(cfg) -> dict | None:
    """Validated runtime batch settings, or None while the default-off feature is off."""
    notify = (cfg or {}).get("notify") if isinstance(cfg, dict) else None
    batch = notify.get("batch") if isinstance(notify, dict) else None
    if not isinstance(batch, dict) or batch.get("enabled") is not True:
        return None
    window = batch.get("window_minutes", DEFAULT_WINDOW_MINUTES)
    if type(window) is not int or not 15 <= window <= 720:
        window = DEFAULT_WINDOW_MINUTES
    start = batch.get("night_start_hour", 22)
    end = batch.get("night_end_hour", 7)
    for key, value in (("night_start_hour", start), ("night_end_hour", end)):
        if type(value) is not int or not 0 <= value <= 23:
            if key == "night_start_hour":
                start = 22
            else:
                end = 7
    grouping = batch.get("grouping", "patient")
    if grouping not in ("patient", "facility", "unit"):
        grouping = "patient"
    return {"window_s": window * 60, "night_start_hour": start, "night_end_hour": end,
            "grouping": grouping}


def _open_homecare():
    import os
    import homecare_store
    path = os.environ.get("MCS_HOMECARE_DB", os.path.expanduser("~/.mcs/data/homecare.db"))
    if not os.path.exists(path):
        return None
    try:
        return homecare_store.connect_readonly(path)
    except Exception:
        return None


def residency_group(cfg, project_id: int, *, today: str) -> tuple[str, int] | None:
    """The facility or unit grouping key of a project's residents on ``today``,
    or None when no linked patient is resident. ``patient`` grouping never applies here."""
    stg = settings(cfg)
    if stg is None or stg["grouping"] == "patient" or not project_id:
        return None
    hc = _open_homecare()
    if hc is None:
        return None
    try:
        import homecare_links
        patients = homecare_links.patients_of(hc, project_id)
        if not patients:
            return None
        marks = ",".join("?" for _ in patients)
        row = hc.execute(
            "SELECT facility_id,unit_id FROM patient_residencies r WHERE r.patient_id IN (" + marks + ")"
            " AND r.started_on<=? AND (r.ended_on IS NULL OR r.ended_on>=?)"
            " ORDER BY r.residency_id LIMIT 1", (*patients, today, today)).fetchone()
        if row is None:
            return None
        if stg["grouping"] == "unit":
            if row["unit_id"]:
                return ("unit", row["unit_id"])
            return ("facility", row["facility_id"])
        return ("facility", row["facility_id"])
    finally:
        hc.close()


def _night_adjusted(end_ts: float, start_hour: int, end_hour: int) -> float:
    """Move a window end inside the quiet-night interval to the next morning hour."""
    if start_hour == end_hour:
        return end_ts
    moment = datetime.fromtimestamp(end_ts, JST)
    for _ in range(3):
        quiet = (moment.hour >= start_hour or moment.hour < end_hour)             if start_hour > end_hour else start_hour <= moment.hour < end_hour
        if not quiet:
            break
        morning = moment.replace(hour=end_hour, minute=0, second=0, microsecond=0)
        if moment.hour >= start_hour and start_hour > end_hour:
            morning += timedelta(days=1)
        elif moment >= morning:
            morning += timedelta(days=1)
        moment = morning
    return moment.timestamp()


def _batch_payload(row) -> dict | None:
    try:
        payload = json.loads(row["payload"])
    except (json.JSONDecodeError, TypeError, KeyError):
        return None
    if not isinstance(payload, dict) or payload.get(MARKER) is not True:
        return None
    ids = payload.get("message_ids")
    if not isinstance(ids, list) or not all(type(x) is int and x > 0 for x in ids):
        return None
    return payload


def _active_batch(db, project_id: int):
    """Latest unsealed scheduled batch for one patient in the caller transaction."""
    rows = db.execute(
        """SELECT event_id,payload,next_try FROM notify_outbox o
           WHERE kind='new_messages' AND project_id=? AND route='interactive'
             AND state IN ('pending','failed')
             AND NOT EXISTS(SELECT 1 FROM notification_intent_batches b
                            WHERE b.event_id=o.event_id)
           ORDER BY event_id DESC LIMIT 10""",
        (project_id,)).fetchall()
    for row in rows:
        payload = _batch_payload(row)
        if payload is not None:
            return row, payload
    return None, None


def merge_messages(ledger, db, project_id: int, message_ids: list[int], now: float, stg: dict) -> int:
    """Merge ids into the patient's scheduled batch event atomically with the caller."""
    ids = sorted(set(message_ids))
    row, payload = _active_batch(db, project_id)
    if row is not None:
        merged = sorted(set(payload["message_ids"]) | set(ids))
        payload["message_ids"] = merged
        db.execute(
            "UPDATE notify_outbox SET payload=?,updated_at=? WHERE event_id=?",
            (json.dumps(payload, ensure_ascii=False), now, row["event_id"]))
        return row["event_id"]
    end = _night_adjusted(now + stg["window_s"], stg["night_start_hour"], stg["night_end_hour"])
    payload = {"message_ids": ids, MARKER: True,
               "batch_window_end": end}
    return ledger.outbox_add_tx("new_messages", project_id, payload,
                                next_try=end, route="interactive")


def split_immediate(db, project_id: int, message_ids: list[int], cfg) -> tuple[list[int], list[int]]:
    """(immediate, batchable) ids for the patient's current notification level."""
    if notify_levels.current_level(db, project_id) == "all":
        return list(message_ids), []
    immediate, batchable = [], []
    for mid in message_ids:
        (immediate if notify_levels.must_deliver_immediately(db, mid, cfg) else batchable).append(mid)
    return immediate, batchable




def pending_message_ids(db, project_id: int) -> set[int]:
    """Ids still waiting in unsealed patient batches; ordinary cards must not leak them early."""
    rows = db.execute(
        """SELECT o.payload FROM notify_outbox o
           WHERE o.kind='new_messages' AND o.project_id=? AND o.route='interactive'
             AND o.state IN ('pending','failed')
             AND NOT EXISTS(SELECT 1 FROM notification_intent_batches b
                            WHERE b.event_id=o.event_id)
           ORDER BY o.event_id LIMIT 100""", (project_id,)).fetchall()
    ids = set()
    for row in rows:
        payload = _batch_payload({"payload": row[0]})
        if payload is not None:
            ids.update(payload["message_ids"])
    return ids

def release_immediate(ledger, cfg, now: float) -> int:
    """Move posts that became immediate out of every unsealed scheduled batch.

    Reclassification and level changes are rare, so one bounded sweep at the
    start of a flush is enough; removal and the immediate replacement event
    land in one transaction, keeping exclusion atomic.
    """
    if settings(cfg) is None:
        return 0
    db = ledger.db
    released = 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            """SELECT o.event_id,o.project_id,o.payload FROM notify_outbox o
               WHERE o.kind='new_messages' AND o.route='interactive'
                 AND o.state IN ('pending','failed')
                 AND NOT EXISTS(SELECT 1 FROM notification_intent_batches b
                                WHERE b.event_id=o.event_id)
               ORDER BY o.event_id LIMIT 100""").fetchall()
        for row in rows:
            payload = _batch_payload(row)
            if payload is None:
                continue
            immediate, batchable = split_immediate(db, row["project_id"], payload["message_ids"], cfg)
            if not immediate:
                continue
            replacement = ledger.outbox_add_tx(
                "new_messages", row["project_id"], {"message_ids": sorted(immediate)},
                next_try=now, route="interactive")
            if batchable:
                payload["message_ids"] = sorted(batchable)
                db.execute("UPDATE notify_outbox SET payload=?,updated_at=? WHERE event_id=?",
                           (json.dumps(payload, ensure_ascii=False), now, row["event_id"]))
            else:
                db.execute("""UPDATE notify_outbox SET state='accepted',next_try=NULL,
                              accepted_ref=?,updated_at=? WHERE event_id=?""",
                           (f"patient_batch_release:{replacement}", now, row["event_id"]))
            released += len(immediate)
    return released

def apply(ledger, db, row, frozen: dict, cfg, now: float):
    """Delay batchable ids into one scheduled new_messages batch.

    Returns ``(frozen_payload, fully_batched)``. Splitting and the batch-event
    merge happen in the caller's write transaction, so a crash cannot lose or
    duplicate the delayed ids.
    """
    stg = settings(cfg)
    if stg is None or row["kind"] != "new_messages" or frozen.get(MARKER) is True:
        return frozen, False
    project_id = row["project_id"]
    ids = frozen.get("message_ids")
    if type(project_id) is not int or not isinstance(ids, list)             or not all(type(x) is int and x > 0 for x in ids):
        return frozen, False
    immediate, batchable = split_immediate(db, project_id, sorted(set(ids)), cfg)
    if not batchable:
        return frozen, False
    batch_event = merge_messages(ledger, db, project_id, batchable, now, stg)
    if immediate:
        return {**frozen, "message_ids": immediate}, False
    progress = json.dumps({"batched": True, "batch_event_id": batch_event},
                          ensure_ascii=False)
    db.execute(
        """UPDATE notify_outbox SET state='accepted',next_try=NULL,
             accepted_ref=?,progress=?,updated_at=? WHERE event_id=?""",
        (f"patient_batch:{batch_event}", progress, now, row["event_id"]))
    return None, True

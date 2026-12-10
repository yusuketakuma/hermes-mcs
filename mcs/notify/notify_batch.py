"""Batch ordinary per-patient posts into the existing threaded card pipeline."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from mcs_queries import JST
import notify_homecare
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


def residency_group(cfg, project_id: int, *, today: str) -> tuple[str, int] | None:
    """The facility or unit grouping key of a project's residents on ``today``, or None
    when no linked patient is resident or the ledger cannot answer; ``patient`` grouping never applies."""
    stg = settings(cfg)
    if stg is None or stg["grouping"] == "patient" or not project_id:
        return None
    def query(hc):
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
        if stg["grouping"] == "unit" and row["unit_id"]:
            return ("unit", row["unit_id"])
        return ("facility", row["facility_id"])

    # An older ledger (no link kinds yet) or an unreadable one groups by patient:
    # this runs inside the outbox claim transaction and must never fail the tick.
    return notify_homecare.read(query)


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


_UNSEALED_BATCH_SQL = """SELECT event_id,project_id,payload,next_try FROM notify_outbox o
           WHERE kind='new_messages' AND route='interactive'
             AND state IN ('pending','failed')
             AND o.payload LIKE '%_patient_batch%'
             AND NOT EXISTS(SELECT 1 FROM notification_intent_batches b
                            WHERE b.event_id=o.event_id)
"""


def _unsealed_batches(db, predicate="", params=()):
    """Unsealed scheduled batch rows in the caller transaction, newest-first.
    ``predicate`` may prefilter rows, but must not exclude anything the exact
    Python check would accept."""
    return db.execute(
        _UNSEALED_BATCH_SQL + predicate + " ORDER BY event_id DESC", params).fetchall()


def _unsealed_batch_page(db, after: int, limit=100):
    """One keyset page of unsealed scheduled batches, oldest-first."""
    return db.execute(
        _UNSEALED_BATCH_SQL + " AND o.event_id>? ORDER BY o.event_id LIMIT ?",
        (after, limit)).fetchall()


def payload_groups(payload: dict, project_id: int) -> dict[int, list[int]]:
    """{project_id: [message_id]} of a batch payload; legacy single-project payloads
    predate the groups map and resolve to their outbox project."""
    groups = payload.get("groups")
    if isinstance(groups, dict) and groups:
        out = {}
        for key, ids in groups.items():
            try:
                pid = int(key)
            except (TypeError, ValueError):
                continue
            if pid > 0 and isinstance(ids, list) and all(type(x) is int and x > 0 for x in ids):
                out[pid] = sorted(set(ids))
        if out:
            return out
    return {project_id: sorted(set(payload["message_ids"]))} if project_id else {}


def payload_group_key(payload: dict, project_id: int) -> tuple[str, int]:
    """The grouping key a batch event serves; legacy payloads are patient-keyed."""
    key = payload.get("group")
    if isinstance(key, list) and len(key) == 2 and key[0] in ("patient", "facility", "unit")             and type(key[1]) is int and key[1] > 0:
        return (key[0], key[1])
    return ("patient", project_id)


def _active_batch(db, group_key: tuple[str, int]):
    """Latest unsealed scheduled batch for one grouping key in the caller transaction."""
    rows = _unsealed_batches(
        db,
        """AND CASE WHEN json_valid(o.payload) THEN
             CASE WHEN json_type(o.payload,'$.group')='array'
                   AND json_array_length(o.payload,'$.group')=2
                   AND json_extract(o.payload,'$.group[0]') IN ('patient','facility','unit')
                   AND json_type(o.payload,'$.group[1]')='integer'
                   AND json_extract(o.payload,'$.group[1]')>0
               THEN json_extract(o.payload,'$.group[0]')=?
                    AND json_extract(o.payload,'$.group[1]')=?
               ELSE ?='patient' AND o.project_id=? END
             ELSE 0 END""",
        (group_key[0], group_key[1], group_key[0], group_key[1]))
    for row in rows:
        payload = _batch_payload(row)
        if payload is not None and payload_group_key(payload, row["project_id"]) == group_key:
            return row, payload
    return None, None


def _today_jst(now: float) -> str:
    return datetime.fromtimestamp(now, JST).strftime("%Y-%m-%d")


def _routes_to_own_assignee(cfg, project_id: int) -> bool:
    """Whether the patient's routine posts must leave the facility batch for their assignee.

    A facility batch delivers to the shared and on-duty routes only. With ``shared=replace``
    routine posts never reach the shared route once any assignee route resolves, the office
    default (no care team: every pharmacist) included, so all such patients stay patient-keyed.
    With ``shared=keep`` only an explicit care team leaves: office-default patients stay grouped,
    since the shared route keeps their copy anyway."""
    import notify_assignment
    stg = notify_assignment.settings(cfg)
    if stg is None:
        return False
    office_default = stg["shared"] == "replace"
    return notify_assignment.assigned_route_id(cfg, project_id, office_default=office_default) is not None


def merge_messages(ledger, db, project_id: int, message_ids: list[int], now: float, stg: dict,
                   cfg=None) -> int:
    """Merge ids into the grouping key's scheduled batch event atomically with the caller.
    Patient-level posts and patients routed to their own assignee stay patient-keyed; a facility
    or unit grouping key shares one event across the other residents' projects."""
    ids = sorted(set(message_ids))
    group = residency_group(cfg, project_id, today=_today_jst(now)) if cfg is not None else None
    if group is not None and _routes_to_own_assignee(cfg, project_id):
        group = None
    group_key = group or ("patient", project_id)
    row, payload = _active_batch(db, group_key)
    if row is not None:
        merged = sorted(set(payload["message_ids"]) | set(ids))
        payload["message_ids"] = merged
        groups = payload_groups(payload, row["project_id"])
        mine = sorted(set(groups.get(project_id, [])) | set(ids))
        groups[project_id] = mine
        payload["groups"] = {str(pid): gids for pid, gids in sorted(groups.items())}
        db.execute(
            "UPDATE notify_outbox SET payload=?,updated_at=? WHERE event_id=?",
            (json.dumps(payload, ensure_ascii=False), now, row["event_id"]))
        return row["event_id"]
    end = _night_adjusted(now + stg["window_s"], stg["night_start_hour"], stg["night_end_hour"])
    payload = {"message_ids": ids, MARKER: True,
               "batch_window_end": end, "group": [group_key[0], group_key[1]],
               "groups": {str(project_id): ids}}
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
    """Ids of one project still waiting in unsealed batches; ordinary cards must not leak them early.
    A facility-keyed batch covers several projects, so the scan is not project-scoped."""
    ids = set()
    if not project_id:
        return ids
    rows = _unsealed_batches(
        db,
        """AND (o.project_id=? OR CASE WHEN json_valid(o.payload) THEN EXISTS(
             SELECT 1 FROM json_each(o.payload,'$.groups') g
             WHERE g.key=?
                OR CAST(g.key AS INTEGER)<=0
                OR g.key != CAST(CAST(g.key AS INTEGER) AS TEXT)
           ) ELSE 0 END)""",
        (project_id, str(project_id)))
    for row in rows:
        payload = _batch_payload(row)
        if payload is not None:
            ids.update(payload_groups(payload, row["project_id"]).get(project_id, []))
    return ids

def release_immediate(ledger, cfg, now: float, *, telemetry=None) -> int:
    """Move posts that became immediate out of every unsealed scheduled batch.

    Removal and the immediate replacement event land in one transaction, keeping
    exclusion atomic. The keyset scan covers every unsealed batch in one sweep;
    ``telemetry['scan_pages']`` records how many non-empty pages that took.
    With batching turned off, every post still waiting in a batch is released at
    once instead of staying hidden from ordinary cards until its window ends.
    """
    db = ledger.db
    off = settings(cfg) is None
    if off and not _unsealed_batch_page(db, 0, limit=1):
        if telemetry is not None:
            telemetry["scan_pages"] = 0
        return 0
    released = 0
    scan_pages = 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        after = 0
        while True:
            rows = _unsealed_batch_page(db, after)
            if not rows:
                break
            scan_pages += 1
            after = rows[-1]["event_id"]
            for row in rows:
                payload = _batch_payload(row)
                if payload is None:
                    continue
                groups = payload_groups(payload, row["project_id"])
                immediate_by_pid, batchable_groups = {}, {}
                for pid, gids in groups.items():
                    immediate, batchable = (gids, []) if off else split_immediate(db, pid, gids, cfg)
                    if immediate:
                        immediate_by_pid[pid] = sorted(immediate)
                    if batchable:
                        batchable_groups[pid] = sorted(batchable)
                if not immediate_by_pid:
                    continue
                refs = []
                for pid, imids in sorted(immediate_by_pid.items()):
                    refs.append(str(ledger.outbox_add_tx(
                        "new_messages", pid, {"message_ids": imids},
                        next_try=now, route="interactive")))
                    released += len(imids)
                if batchable_groups:
                    payload["message_ids"] = sorted({m for gids in batchable_groups.values() for m in gids})
                    payload["groups"] = {str(pid): gids for pid, gids in sorted(batchable_groups.items())}
                    db.execute("UPDATE notify_outbox SET payload=?,updated_at=? WHERE event_id=?",
                               (json.dumps(payload, ensure_ascii=False), now, row["event_id"]))
                else:
                    db.execute("""UPDATE notify_outbox SET state='accepted',next_try=NULL,
                                  accepted_ref=?,updated_at=? WHERE event_id=?""",
                               (f"patient_batch_release:{','.join(refs)}", now, row["event_id"]))
    if telemetry is not None:
        telemetry["scan_pages"] = scan_pages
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
    batch_event = merge_messages(ledger, db, project_id, batchable, now, stg, cfg)
    if immediate:
        return {**frozen, "message_ids": immediate}, False
    progress = json.dumps({"batched": True, "batch_event_id": batch_event},
                          ensure_ascii=False)
    db.execute(
        """UPDATE notify_outbox SET state='accepted',next_try=NULL,
             accepted_ref=?,progress=?,updated_at=? WHERE event_id=?""",
        (f"patient_batch:{batch_event}", progress, now, row["event_id"]))
    return None, True

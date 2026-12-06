"""Atomic batches of visit writes, their idempotency keys and person-confirmed reversal."""
from __future__ import annotations

import json
import time

import homecare_records as records
import homecare_store
import homecare_visits as visits

MAX_OPERATIONS = 200
CORE_KINDS = {"core.series", "core.facility_visit", "core.absence", "core.proposal", "core.reassign", "core.revert"}
VISIT_FIELDS = ("staff_id", "kind", "visit_date", "start_time", "status", "note")


def batch(db, batch_id):
    row = db.execute("SELECT b.*, s.name AS actor_name FROM visit_batches b JOIN staff s ON s.staff_id=b.actor_staff_id "
                     "WHERE batch_id=?", (batch_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    answer = dict(row)
    answer["items"] = [dict(item) for item in db.execute(
        "SELECT i.*, v.visit_date, v.start_time, v.status, v.version AS current_version, p.name AS patient_name "
        "FROM visit_batch_items i JOIN visits v USING(visit_id) JOIN patients p USING(patient_id) "
        "WHERE batch_id=? ORDER BY item_order", (batch_id,))]
    return answer


def list_batches(db, *, visit_id=None, day=None, kind=None, absence_id=None, limit=50):
    """Recent batches with their item count, optionally narrowed to one visit, visit day, kind or source absence."""
    where, params, item = [], [], []
    if visit_id is not None:
        item.append("i.visit_id=?")
        params.append(visit_id)
    if day:
        item.append("v.visit_date=?")
        params.append(day)
    if item:
        where.append("EXISTS (SELECT 1 FROM visit_batch_items i JOIN visits v USING(visit_id) WHERE i.batch_id=b.batch_id AND "
                     + " AND ".join(item) + ")")
    if kind:
        where.append("b.kind=?")
        params.append(kind)
    if absence_id is not None:
        where.append("json_extract(b.source_json,'$.absence_id')=?")
        params.append(absence_id)
    sql = ("SELECT b.*, s.name AS actor_name, (SELECT count(*) FROM visit_batch_items c WHERE c.batch_id=b.batch_id) "
           "AS item_count FROM visit_batches b JOIN staff s ON s.staff_id=b.actor_staff_id")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY b.at DESC,b.batch_id DESC LIMIT ?"
    return [dict(row) for row in db.execute(sql, (*params, limit))]


def _check_kind(registry, kind):
    if kind in CORE_KINDS:
        return
    module = kind.split(".", 1)[0] if isinstance(kind, str) else ""
    if not isinstance(kind, str) or "." not in kind or module not in {item.name for item in registry.modules}:
        raise records.InvalidFields(["kind"])


def _existing(db, request_key):
    if request_key is None:
        return None
    row = db.execute("SELECT batch_id FROM visit_batches WHERE request_key=?", (request_key,)).fetchone()
    return None if row is None else batch(db, row["batch_id"])


def apply_tx(db, registry, kind, operations, *, actor, source=None, request_key=None, recheck=None):
    """The checked batch application inside a caller's transaction; every visit write uses the one-visit checks."""
    if not db.in_transaction:
        raise RuntimeError("visit batch write outside transaction")
    records.require_actor(db, actor)
    _check_kind(registry, kind)
    if not isinstance(operations, list) or not 1 <= len(operations) <= MAX_OPERATIONS:
        raise records.InvalidFields(["operations"])
    if request_key is not None and (not isinstance(request_key, str) or not 8 <= len(request_key) <= 120):
        raise records.InvalidFields(["request_key"])
    found = _existing(db, request_key)
    if found is not None:
        return {"batch": found, "reused": True,
                "visits": [visits.visit(db, item["visit_id"]) for item in found["items"]]}
    if recheck is not None and not recheck(db):
        raise homecare_store.Conflict("batch_stale")
    source_json = None if source is None else json.dumps(source, ensure_ascii=False, separators=(",", ":"))
    batch_id = db.execute("INSERT INTO visit_batches(kind,actor_staff_id,at,source_json,request_key) VALUES(?,?,?,?,?)",
                          (kind, actor, time.time(), source_json, request_key)).lastrowid
    written = []
    try:
        for index, operation in enumerate(operations, 1):
            if not isinstance(operation, dict) or records.unknown_fields(operation, ("op", "visit_id", "values", "expected_version")):
                raise records.InvalidFields(["operations"])
            action = operation.get("op")
            values = operation.get("values")
            if not isinstance(values, dict) or (action == "update" and ("patient_id" in values or "round_id" in values)):
                raise records.InvalidFields(["operations"])
            before = None
            if action == "create":
                row = visits.create_tx(db, registry, values, actor=actor)
            elif action == "update":
                if type(operation.get("visit_id")) is not int or type(operation.get("expected_version")) is not int:
                    raise records.InvalidFields(["operations"])
                before = visits.visit(db, operation.get("visit_id"))
                row = visits.update_tx(db, registry, operation.get("visit_id"), values,
                                       expected_version=operation.get("expected_version"), actor=actor)
            else:
                raise records.InvalidFields(["operations"])
            db.execute("INSERT INTO visit_batch_items(batch_id,visit_id,operation,before_json,after_version,item_order) "
                       "VALUES(?,?,?,?,?,?)",
                       (batch_id, row["visit_id"], action,
                        None if before is None else json.dumps(before, ensure_ascii=False, separators=(",", ":")),
                        row["version"], index))
            written.append(row)
    except (records.InvalidFields, ValueError, homecare_store.Conflict) as exc:
        setattr(exc, "batch_index", len(written) + 1)
        raise
    created = batch(db, batch_id)
    homecare_store.audit(db, actor, "visit_batch.apply", batch_id, None,
                         {"kind": kind, "count": len(written), "visit_ids": [row["visit_id"] for row in written]})
    return {"batch": created, "reused": False, "visits": written}


def apply(db, registry, kind, operations, *, actor, source=None, request_key=None, recheck=None):
    with homecare_store.transaction(db):
        return apply_tx(db, registry, kind, operations, actor=actor, source=source,
                        request_key=request_key, recheck=recheck)


def revert_plan(db, batch_id):
    """Which items of a confirmed batch can still be reversed, and why the others cannot."""
    current = batch(db, batch_id)
    rows = []
    for item in current["items"]:
        row = db.execute("SELECT v.status,v.version,r.status AS round_status FROM visits v "
                         "LEFT JOIN visit_rounds r USING(round_id) WHERE v.visit_id=?", (item["visit_id"],)).fetchone()
        reason = None
        if row["version"] != item["after_version"]:
            # This also covers an item an earlier partial revert of the same batch already restored.
            reason = "changed_after_batch"
        elif row["status"] == "done":
            reason = "already_done"
        elif row["round_status"] not in (None, "planned"):
            reason = "round_not_planned"
        rows.append({**item, "revertible": reason is None, "skip_reason": reason})
    return {"batch": current, "items": rows}


def _values_before(row):
    return {field: row.get(field) for field in VISIT_FIELDS}


def revert(db, registry, batch_id, *, actor):
    """Reverse the still-unchanged planned items of one batch in one transaction, as a core.revert batch.

    The batch is marked reverted only when nothing was skipped, so a partly reverted batch stays confirmed."""
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        plan = revert_plan(db, batch_id)
        original = plan["batch"]
        if original["kind"] == "core.revert":
            raise homecare_store.Conflict("batch_revert_not_allowed")
        if original["status"] != "confirmed":
            raise homecare_store.Conflict("batch_already_reverted")
        reversible = [item for item in plan["items"] if item["revertible"]]
        skipped = [item for item in plan["items"] if not item["revertible"]]
        if not reversible:
            raise homecare_store.Conflict("batch_nothing_to_revert")
        reverse_id = db.execute("INSERT INTO visit_batches(kind,actor_staff_id,at,source_json) VALUES('core.revert',?,?,?)",
                                (actor, time.time(), json.dumps({"reverts": batch_id}, separators=(",", ":")))).lastrowid
        written = []
        for index, item in enumerate(reversible, 1):
            if item["operation"] == "create":
                values = {"status": "cancelled"}
            else:
                values = _values_before(json.loads(item["before_json"]))
            before = visits.visit(db, item["visit_id"])
            row = visits.update_tx(db, registry, item["visit_id"], values,
                                   expected_version=item["after_version"], actor=actor)
            db.execute("INSERT INTO visit_batch_items(batch_id,visit_id,operation,before_json,after_version,item_order) "
                       "VALUES(?,?,?,?,?,?)",
                       (reverse_id, row["visit_id"], "update",
                        json.dumps(before, ensure_ascii=False, separators=(",", ":")), row["version"], index))
            written.append(row)
        if not skipped:
            db.execute("UPDATE visit_batches SET status='reverted',reverted_by=?,reverted_at=? WHERE batch_id=?",
                       (actor, time.time(), batch_id))
        homecare_store.audit(db, actor, "visit_batch.revert", batch_id, original,
                             {"reverted_items": [row["visit_id"] for row in written],
                              "skipped": [{key: item[key] for key in ("visit_id", "skip_reason")} for item in skipped]})
    return {"batch": batch(db, batch_id), "reverted": written, "skipped": skipped}

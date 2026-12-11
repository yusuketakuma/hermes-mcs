"""台帳のお知らせ: 保存する記録ではなく、台帳の今の状態から読むたびに計算する。確認済みの事実だけを残す。"""
from __future__ import annotations

import time

from homecare_records import InvalidFields, calendar_date, require_actor, text_field
from homecare_store import audit, transaction

# The core's rules; modules add theirs to the module declaration's ``notices`` slot.
# Weights: high=要対応 (act), normal=要確認 (confirm what happened).
RULES = {"core.no_next_visit": {"label": "次の訪問が決まっていない", "priority": "high"},
         "core.overdue_visit": {"label": "予定日を過ぎた訪問が残っている", "priority": "normal"}}
_KIND = {"high": "要対応", "normal": "要確認"}

# Modules register their own rules here; the core never changes for a module's notice.
# A rule is (label, priority, compute(db, registry, today, actives) -> rows like the core's).
_EXTRA_RULES = {}


def register_rule(code, label, priority, compute_rows):
    """Add a module's notice rule; ``code`` starts with the module's namespace."""
    if priority not in _KIND:
        raise ValueError("bad priority")
    _EXTRA_RULES[code] = {"label": label, "priority": priority, "compute": compute_rows}


def _rules():
    return {**RULES, **{code: rule for code, rule in _EXTRA_RULES.items()}}


def _overdue(db, today):
    """Planned visits whose day has passed, one notice per visit."""
    rows = db.execute(
        "SELECT visit_id, patient_id, kind, visit_date FROM visits WHERE status='planned' AND visit_date<?",
        (today,)).fetchall()
    return [{"rule": "core.overdue_visit", "module": "core", "patient_id": row["patient_id"],
             "key": f"visit:{row['visit_id']}", "visit_id": row["visit_id"],
             "due": row["visit_date"], "detail": f"{row['visit_date']}の予定（{row['kind']}）が予定のまま残っています"}
            for row in rows]


def _no_next(db, registry, today, actives):
    """Active patients without a next planned visit, counted per module's visit-kind prefix."""
    visits = db.execute("SELECT patient_id, kind, status, visit_date FROM visits").fetchall()
    # core.other is the overflow kind, not a care relationship: it suppresses the notice but never creates affinity.
    modules = [module for module in registry.modules if module.visit_kinds and module.name != "core"]
    single = len(modules) <= 1
    out = []
    for module in (modules or [None]):
        prefix = tuple() if module is None else tuple(module.visit_kinds)
        if single:
            candidates = set(actives)
        else:
            candidates = {row["patient_id"] for row in visits if row["kind"] in prefix}
        has_planned = {row["patient_id"] for row in visits
                       if row["status"] == "planned" and row["visit_date"] >= today
                       and (single or row["kind"] in prefix)}
        for patient_id in sorted(candidates - has_planned):
            if patient_id not in actives:
                continue
            out.append({"rule": "core.no_next_visit", "module": "core", "patient_id": patient_id,
                        "key": f"patient:{patient_id}" if single or module is None else f"patient:{patient_id}/{module.name}",
                        "visit_id": None, "due": "",
                        "detail": "次の訪問が決まっていません" if single or module is None
                        else f"{module.label}の次の訪問が決まっていません"})
        if single:
            break
    return out


def compute(db, registry, today):
    """Every live notice of the ledger, computed in a fixed number of queries regardless of patient count."""
    actives = {row["patient_id"]: row for row in db.execute(
        "SELECT patient_id, name FROM patients WHERE status='active'").fetchall()}
    rows = _overdue(db, today) + _no_next(db, registry, today, actives)
    for code, rule in _EXTRA_RULES.items():
        for row in rule["compute"](db, registry, today, actives):
            row.setdefault("rule", code)
            row.setdefault("module", code.split(".", 1)[0])
            rows.append(row)
    for row in rows:
        rule = _rules()[row["rule"]]
        row["priority"] = rule["priority"]
        row["label"] = rule["label"]
        row["notice_id"] = f"{row['module']}:{row['rule']}:{row['key']}"
    return rows


def live_acks(db, today):
    """Acks that suppress a notice right now: not undone, and either key-bound or not yet expired."""
    out = {}
    rows = db.execute(
        "SELECT notice_key, ack_id, until, note, acked_by, acked_at FROM notice_acks WHERE unacked_at IS NULL "
        "ORDER BY ack_id").fetchall()
    for row in rows:  # the newest acknowledgement of a key is its current state
        out[row["notice_key"]] = dict(row)
    return {key: row for key, row in out.items() if not row["until"] or row["until"] >= today}


def listing(db, registry, today, *, include_acked=False):
    """Notices for the screen: live ones minus suppressed, with counts by weight."""
    rows = compute(db, registry, today)
    acks = live_acks(db, today)
    names = {row["patient_id"]: row["name"] for row in db.execute(
        "SELECT patient_id, name FROM patients WHERE patient_id IN (%s)"
        % ",".join(str(int(pid)) for pid in sorted({row["patient_id"] for row in rows}) or [0])).fetchall()}
    for row in rows:
        row["patient"] = names.get(row["patient_id"], "")
    items, acked = [], []
    for row in rows:
        ack = acks.get(row["notice_id"])
        (acked if ack else items).append({**row, **({"ack": ack} if ack else {})})
    result = {"items": items,
              "counts": {"high": sum(1 for row in items if row["priority"] == "high"),
                         "normal": sum(1 for row in items if row["priority"] == "normal"),
                         "acked": len(acked)},
              "rules": {code: {"label": rule["label"], "priority": rule["priority"]}
                        for code, rule in _rules().items()}}
    if include_acked:
        result["acked_items"] = acked
    return result


def ack_tx(db, values, *, actor):
    """The checked acknowledgement inside a caller's transaction; it names the exact notice it covers."""
    if not db.in_transaction:
        raise RuntimeError("notice write outside transaction")
    if not isinstance(values, dict):
        raise InvalidFields(["values"])
    bad = []
    require_actor(db, actor)
    key = values.get("notice_id")
    if not isinstance(key, str) or not key:
        bad.append("notice_id")
    until = values.get("until") or ""
    if until and not calendar_date(until):
        bad.append("until")
    note = text_field(values, bad, "note", 200)
    if not until and not note:
        # An acknowledgement carries when it ends or why, so a notice never just disappears.
        bad.append("until")
    if bad:
        raise InvalidFields(sorted(set(bad)))
    parts = key.split(":", 2)
    if len(parts) != 3:
        raise InvalidFields(["notice_id"])
    module, rule, _target = parts
    # The notice must exist right now; acknowledging a phantom hides nothing but writes a lie.
    today = values.get("today") or time.strftime("%Y-%m-%d", time.localtime())
    registry = values.get("_registry")
    current = {row["notice_id"]: row for row in compute(db, registry, today)}
    if key not in current:
        raise ValueError("not_found")
    patient_id = current[key]["patient_id"]
    now = time.time()
    ack_id = db.execute(
        "INSERT INTO notice_acks(notice_key,rule,module,patient_id,acked_by,acked_at,until,note) VALUES(?,?,?,?,?,?,?,?)",
        (key, rule, module, patient_id, actor, now, until, note)).lastrowid
    audit(db, actor, "notice.ack", ack_id, None, {"notice_key": key, "until": until, "note": note})
    return {"ack_id": ack_id, "notice_key": key, "until": until}


def ack(db, values, *, actor):
    """Acknowledge one notice with its end date or a reason; it comes back when the date passes or the state changes."""
    with transaction(db):
        return ack_tx(db, values, actor=actor)


def unack_tx(db, ack_id, *, actor):
    """The checked undo of an acknowledgement inside a caller's transaction; nothing is deleted."""
    if not db.in_transaction:
        raise RuntimeError("notice write outside transaction")
    require_actor(db, actor)
    if type(ack_id) is not int:
        raise InvalidFields(["ack_id"])
    row = db.execute("SELECT * FROM notice_acks WHERE ack_id=?", (ack_id,)).fetchone()
    if row is None or row["unacked_at"] is not None:
        raise ValueError("not_found")
    db.execute("UPDATE notice_acks SET unacked_by=?, unacked_at=? WHERE ack_id=?", (actor, time.time(), ack_id))
    audit(db, actor, "notice.unack", ack_id, dict(row), None)
    return {"ack_id": ack_id, "notice_key": row["notice_key"]}


def unack(db, ack_id, *, actor):
    """Undo an acknowledgement; the notice shows again."""
    with transaction(db):
        return unack_tx(db, ack_id, actor=actor)


def counts(db, registry, today, *, staff_id=None):
    """Per-rule counts of the live notices: code, label, weight and number only — never a patient id or name.

    ``staff_id`` narrows the count to the patients of that staff member's open care-team rows (#686).
    """
    rows = compute(db, registry, today)
    acks = live_acks(db, today)
    if staff_id is not None:
        mine = {row["patient_id"] for row in db.execute(
            "SELECT patient_id FROM care_team WHERE staff_id=? AND ended_at IS NULL", (staff_id,)).fetchall()}
        rows = [row for row in rows if row["patient_id"] in mine]
    out = {}
    order = {"high": 0, "normal": 1}
    for row in rows:
        if row["notice_id"] in acks:
            continue
        rule = _rules()[row["rule"]]
        entry = out.setdefault(row["rule"], {"rule": row["rule"], "label": rule["label"],
                                             "priority": rule["priority"], "count": 0})
        entry["count"] += 1
    return sorted(out.values(), key=lambda entry: (order.get(entry["priority"], 2), entry["rule"]))

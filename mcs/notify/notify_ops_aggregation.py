"""運用系通知の重複判定と日次要約のoutbox記録を扱う。"""
from __future__ import annotations

from datetime import datetime, time as day_time, timedelta
import json
import time

from mcs_queries import JST
from mcs_util import loads_dict
import notify_system_text

# 運用通知の分類表。classification は daily_summary（同日の同種を1通へ）、
# immediate（個別に即時）、patient_notice（患者向けで運用集約の対象外）。
# health_watch は既定を強めない: 全理由を immediate とし、未知・将来の理由も同じ扱いにする。
OPERATIONAL_NOTIFICATION_POLICY = (
    {"family": "update_notice", "type": "available", "classification": "daily_summary",
     "delivery": "outbox", "basis": "確認だけでよい更新通知"},
    {"family": "update_notice", "type": "applied", "classification": "daily_summary",
     "delivery": "outbox", "basis": "確認だけでよい更新通知"},
    {"family": "update_notice", "type": "recovery_completed", "classification": "daily_summary",
     "delivery": "outbox", "basis": "確認だけでよい更新通知"},
    {"family": "update_notice", "type": "aborted", "classification": "immediate",
     "delivery": "outbox", "basis": "失敗・復旧・人手の確認が必要な更新通知"},
    {"family": "update_notice", "type": "rolled_back", "classification": "immediate",
     "delivery": "outbox", "basis": "失敗・復旧・人手の確認が必要な更新通知"},
    {"family": "update_notice", "type": "rollback_failed", "classification": "immediate",
     "delivery": "outbox", "basis": "失敗・復旧・人手の確認が必要な更新通知"},
    {"family": "update_notice", "type": "recovery_required", "classification": "immediate",
     "delivery": "outbox", "basis": "失敗・復旧・人手の確認が必要な更新通知"},
    {"family": "update_notice", "type": "runtime_rolled_back", "classification": "immediate",
     "delivery": "outbox", "basis": "失敗・復旧・人手の確認が必要な更新通知"},
    {"family": "update_notice", "type": "gateway_restart_failed", "classification": "immediate",
     "delivery": "outbox", "basis": "失敗・復旧・人手の確認が必要な更新通知"},
    {"family": "update_notice", "type": "lineworks_restart_failed", "classification": "immediate",
     "delivery": "outbox", "basis": "失敗・復旧・人手の確認が必要な更新通知"},
    {"family": "update_notice", "type": "standalone_restart_failed", "classification": "immediate",
     "delivery": "outbox", "basis": "失敗・復旧・人手の確認が必要な更新通知"},
    {"family": "update_notice", "type": "delivery_reconcile_held", "classification": "immediate",
     "delivery": "outbox", "basis": "失敗・復旧・人手の確認が必要な更新通知"},
    {"family": "update_notice", "type": "drug_master_changed", "classification": "immediate",
     "delivery": "outbox", "basis": "失敗・復旧・人手の確認が必要な更新通知"},
    {"family": "update_notice", "type": "drug_insert_changed", "classification": "immediate",
     "delivery": "outbox", "basis": "失敗・復旧・人手の確認が必要な更新通知"},
    {"family": "update_notice", "type": "unknown", "classification": "immediate",
     "delivery": "outbox", "basis": "失敗・復旧・人手の確認が必要な更新通知"},
    {"family": "system_alert", "type": "session_expired", "classification": "immediate",
     "delivery": "outbox", "basis": "稼働の継続や監視証跡に関わる警報"},
    {"family": "system_alert", "type": "session_recovered", "classification": "immediate",
     "delivery": "outbox", "basis": "稼働の継続や監視証跡に関わる警報"},
    {"family": "system_alert", "type": "run_failed", "classification": "immediate",
     "delivery": "outbox", "basis": "稼働の継続や監視証跡に関わる警報"},
    {"family": "system_alert", "type": "health_write_failed", "classification": "immediate",
     "delivery": "outbox", "basis": "稼働の継続や監視証跡に関わる警報"},
    {"family": "system_alert", "type": "health_watch_stalled", "classification": "immediate",
     "delivery": "outbox", "basis": "稼働の継続や監視証跡に関わる警報"},
    {"family": "system_alert", "type": "backup_receipt", "classification": "daily_summary",
     "delivery": "outbox", "basis": "確認だけでよい保存完了の控え"},
    {"family": "health_watch", "type": "*", "classification": "immediate",
     "delivery": "direct", "basis": "episode dedup済みでも人の確認が必要な稼働警報"},
    {"family": "card_notice", "type": "daily_digest", "classification": "patient_notice",
     "delivery": "interactive_notice", "basis": "患者向けの日次一覧"},
    {"family": "card_notice", "type": "urgent_notice", "classification": "patient_notice",
     "delivery": "interactive_notice", "basis": "患者の緊急確認の通知"},
)


def _policy_rows(family):
    return tuple(row for row in OPERATIONAL_NOTIFICATION_POLICY if row["family"] == family)


def operational_classification(family, notice_type):
    """The explicit delivery classification for an operational notice type."""
    exact = [row for row in _policy_rows(family) if row["type"] == notice_type]
    wildcard = [row for row in _policy_rows(family) if row["type"] == "*"]
    row = (exact or wildcard or [None])[0]
    if row is not None:
        return row["classification"]
    if family in {"update_notice", "system_alert", "health_watch", "card_notice"}:
        return "immediate"       # an uncatalogued operational type is never summarized by default
    return None


def _classification_set(family, classification):
    return frozenset(row["type"] for row in _policy_rows(family)
                     if row["classification"] == classification and row["type"] != "*")


OPS_NOTICE_POLICY = {
    family: {
        "summary": _classification_set(family, "daily_summary"),
        "immediate": (
            _classification_set(family, "immediate")
            | (frozenset({"*"}) if any(row["type"] == "*" for row in _policy_rows(family)) else frozenset())
        ),
    }
    for family in ("update_notice", "system_alert", "health_watch", "card_notice")
}
ROUTINE_UPDATE_NOTICE_CODES = OPS_NOTICE_POLICY["update_notice"]["summary"]
ACTION_REQUIRED_UPDATE_NOTICE_CODES = OPS_NOTICE_POLICY["update_notice"]["immediate"]


def _row_dict(row):
    return {key: row[key] for key in row.keys()}


def _same_day_bounds(stamp):
    day = datetime.fromtimestamp(stamp, JST).date()
    start = datetime.combine(day, day_time.min, tzinfo=JST).timestamp()
    return day.isoformat(), start, start + timedelta(days=1).total_seconds()


def _backup_receipt_type(payload):
    """The backup receipt type only while its redacted payload shape is exactly safe."""
    if not isinstance(payload, dict):
        return None
    import backup_receipt_notice
    bare = {key: value for key, value in payload.items() if key != "ops_aggregate"}
    return "backup_receipt" if backup_receipt_notice.valid_payload(bare) else None


def _notice_identity(kind, payload):
    """The daily repeat identity required for operational notices: the classified notice type."""
    if not isinstance(payload, dict):
        return None
    if kind == "update_notice":
        code = notify_system_text._update_event(payload)[0]
        return (code,) if code is not None else None
    if kind == "backup_receipt":
        code = _backup_receipt_type(payload)
        sha256 = payload.get("sha256")
        return (code, sha256) if code is not None and isinstance(sha256, str) else None
    return None


def _summary_type(kind, payload):
    """The catalogued routine type eligible for daily aggregation."""
    if kind == "update_notice":
        code = notify_system_text._update_event(payload)[0] if isinstance(payload, dict) else None
        return code if code in ROUTINE_UPDATE_NOTICE_CODES else None
    if kind == "backup_receipt" and kind in OPS_NOTICE_POLICY["system_alert"]["summary"]:
        return _backup_receipt_type(payload)
    return None


def _accepted_operational_notices(db, kind, identity, start, end, exclude_id):
    if kind == "backup_receipt":
        rows = db.execute(
            "SELECT event_id,payload,created_at FROM notify_outbox WHERE kind=? AND state='accepted' "
            "AND event_id<>? ORDER BY event_id",
            (kind, exclude_id)).fetchall()
    else:
        rows = db.execute(
            "SELECT event_id,payload,created_at FROM notify_outbox WHERE kind=? AND state='accepted' "
            "AND created_at>=? AND created_at<? AND event_id<>? ORDER BY event_id",
            (kind, start, end, exclude_id)).fetchall()
    individual, summary = [], []
    code = identity[0]
    for row in rows:
        payload = loads_dict(row["payload"])
        if (_notice_identity(kind, payload) != identity
                or not _in_notice_day(kind, payload, row["created_at"], start, end)):
            continue
        aggregate = payload.get("ops_aggregate") if isinstance(payload, dict) else None
        if isinstance(aggregate, dict) and aggregate.get("notice_code") == code:
            summary.append(row["event_id"])
        else:
            individual.append(row["event_id"])
    return individual, summary


def _unsent_operational_notices(db, kind, identity, start, end, after_id, now):
    if kind == "backup_receipt":
        rows = db.execute(
            "SELECT event_id,payload,created_at FROM notify_outbox WHERE kind=? "
            "AND state IN ('pending','failed') "
            "AND event_id>? AND next_try<=? AND progress IS NULL ORDER BY event_id",
            (kind, after_id, now)).fetchall()
    else:
        rows = db.execute(
            "SELECT event_id,payload,created_at FROM notify_outbox WHERE kind=? "
            "AND state IN ('pending','failed') AND created_at>=? AND created_at<? "
            "AND event_id>? AND next_try<=? AND progress IS NULL ORDER BY event_id",
            (kind, start, end, after_id, now)).fetchall()
    matches = []
    for row in rows:
        payload = loads_dict(row["payload"])
        if (_notice_identity(kind, payload) == identity
                and _in_notice_day(kind, payload, row["created_at"], start, end)):
            matches.append(row["event_id"])
    return matches


def _payload_notice_created_at(kind, payload, row_created_at):
    """The notice's evidence time; backup backlog must not adopt the enqueue day."""
    if kind == "backup_receipt" and isinstance(payload, dict):
        created = payload.get("created_at")
        if type(created) in (int, float):
            return created
    return row_created_at


def _in_notice_day(kind, payload, row_created_at, start, end):
    created = _payload_notice_created_at(kind, payload, row_created_at)
    return type(created) in (int, float) and start <= created < end


def _same_day_notice_count(db, kind, identity, start, end, current_event_id):
    if kind == "backup_receipt":
        rows = db.execute(
            "SELECT payload,created_at FROM notify_outbox WHERE kind=? "
            "AND state IN ('pending','in_flight','accepted','failed','suppressed') "
            "AND event_id<>?",
            (kind, current_event_id)).fetchall()
    else:
        rows = db.execute(
            "SELECT payload,created_at FROM notify_outbox WHERE kind=? "
            "AND state IN ('pending','in_flight','accepted','failed','suppressed') "
            "AND event_id<>? AND created_at>=? AND created_at<?",
            (kind, current_event_id, start, end)).fetchall()
    count = 1
    for row in rows:
        payload = loads_dict(row["payload"])
        if (_notice_identity(kind, payload) == identity
                and _in_notice_day(kind, payload, row["created_at"], start, end)):
            count += 1
    return count


def prepare_operational_notice(ledger, ev):
    """まとめ対象の運用通知を必要に応じて日次要約へ変える。

    Returns ``(action, event_or_none, suppressed_count)`` where action is
    ``send``, ``suppressed``, ``skip`` or ``ignore`` (already terminal).
    The original row is never deleted: repeats stay in the outbox as ``suppressed`` rows,
    while the summary row records how many same-day rows it folded.
    """
    if ev["kind"] not in ("update_notice", "backup_receipt") or ev["project_id"] is not None or ev["progress"]:
        return "send", None, 0
    initial = loads_dict(ev["payload"])
    if initial is None or _summary_type(ev["kind"], initial) is None:
        return "send", None, 0
    if ledger.db.in_transaction:
        raise ValueError("ops_aggregation_transaction_active")
    with ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        row = ledger.db.execute("SELECT * FROM notify_outbox WHERE event_id=?", (ev["event_id"],)).fetchone()
        if (row is not None and row["state"] in ("accepted", "suppressed", "withdrawn")
                and row["payload"] == ev["payload"]):
            return "ignore", None, 0
        if (row is None or row["state"] != ev["state"] or row["payload"] != ev["payload"]
                or row["next_try"] != ev["next_try"] or row["progress"] != ev["progress"]):
            return "skip", None, 0
        payload = loads_dict(row["payload"])
        code = _summary_type(ev["kind"], payload) if payload is not None else None
        if code is None:
            return "send", None, 0
        identity = _notice_identity(ev["kind"], payload)
        if identity is None:
            return "send", None, 0
        row_created = row["created_at"] if type(row["created_at"]) in (int, float) else time.time()
        created = _payload_notice_created_at(ev["kind"], payload, row_created)
        day, start, end = _same_day_bounds(created)
        individual, summaries = _accepted_operational_notices(
            ledger.db, ev["kind"], identity, start, end, row["event_id"])
        if summaries:
            ledger.db.execute(
                "UPDATE notify_outbox SET state='suppressed',next_try=NULL,updated_at=? WHERE event_id=?",
                (time.time(), row["event_id"]))
            return "suppressed", None, 1
        unsent = _unsent_operational_notices(
            ledger.db, ev["kind"], identity, start, end, row["event_id"], time.time())
        if not individual and not unsent:
            return "send", None, 0
        summary_payload = dict(payload)
        summary_payload["ops_aggregate"] = {
            "v": 1, "day": day, "notice_code": code,
            "count": _same_day_notice_count(ledger.db, ev["kind"], identity, start, end, row["event_id"]),
            "first_event_id": individual[0] if individual else row["event_id"],
        }
        frozen = json.dumps(summary_payload, ensure_ascii=False)
        changed = ledger.db.execute(
            "UPDATE notify_outbox SET payload=?,updated_at=? WHERE event_id=? AND state=? AND payload=? "
            "AND next_try IS ? AND progress IS ?",
            (frozen, time.time(), row["event_id"], row["state"], row["payload"],
             row["next_try"], row["progress"])).rowcount
        if changed != 1:
            return "skip", None, 0
        for duplicate in unsent:
            ledger.db.execute(
                "UPDATE notify_outbox SET state='suppressed',next_try=NULL,updated_at=? "
                "WHERE event_id=? AND state IN ('pending','failed')",
                (time.time(), duplicate))
        replacement = _row_dict(row)
        replacement["payload"] = frozen
        return "send", replacement, len(unsent)

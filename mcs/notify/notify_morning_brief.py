"""Shared read-only aggregation for the morning digest and periodic brief."""
from __future__ import annotations

import re
import sqlite3
import time
from datetime import datetime

import attachment_ocr_ack
import followup_queue
import homecare_links
import homecare_rounds
import homecare_visits
import mcs_queries
import notify_homecare
import self_identity
import signal_store
from message_observations import get_message_metadata
from addressee import own_target_words, target_text_matches
from medication_queries import CHANGE_ACTIONS, med_capability_evidence, med_is_patient_current

DAY_S = 86400
EXCLUDED_SIGNALS = frozenset({"request_overdue", "request_aging",
                              "rx_period_expiry", "rx_period_lapsed"})
_PHARMACY_TEXT = re.compile(r"薬剤師|薬局|調剤|処方|残薬|一包化")
_ADHERENCE_KEYS = frozenset({
    "actual_dose", "actual_frequency", "residual_quantity", "missed_doses", "swallowing", "self_management",
    "supporter", "support_method", "medication_manager", "storage_status", "storage_place"})


def patient_items(facts, key) -> list:
    items = facts.get(key) if isinstance(facts.get(key), list) else []
    return [i for i in items if isinstance(i, dict) and i.get("negated") is not True
            and i.get("subject") in (None, "patient", "unknown")]


def event_kinds(facts) -> set:
    if isinstance(facts.get("event_records"), list) and facts["event_records"]:
        return {r["kind"] for r in patient_items(facts, "event_records") if isinstance(r.get("kind"), str)
                and r.get("status") not in ("past", "conditional") and r.get("unverified") is not True}
    return {e for e in facts.get("events") or [] if isinstance(e, str)} \
        if isinstance(facts.get("events"), list) else set()


def clinical_section(facts, row, own_names, summary, target_words) -> str:
    """The one clinical bucket a summarized post is reported under."""
    events = event_kinds(facts)
    for key, kinds in (("eol", {"eol"}), ("admission", {"admission"}), ("discharge", {"discharge", "transfer"})):
        if events & kinds:
            return key
    meds = patient_items(facts, "meds")
    if any(m.get("action") in CHANGE_ACTIONS and med_is_patient_current(m)
           and not med_capability_evidence(m.get("evidence")) for m in meds):
        return "med_change"
    if any(c.get("category") == "medication_management" and c.get("unverified", False) is False
           and any(isinstance(d, dict) and isinstance(d.get("key"), str) and d["key"] in _ADHERENCE_KEYS
                   for d in (c["details"] if isinstance(c.get("details"), list) else ()))
           for c in patient_items(facts, "patient_context")):
        return "adherence"
    requests = facts.get("requests") if isinstance(facts.get("requests"), list) else []
    if (meds or "prescription_inquiry" in events
            or any(isinstance(r, dict) and target_text_matches(r.get("to"), target_words) for r in requests)):
        return "pharmacy"
    text = f"{row['body_text'] or ''}\n{summary or ''}"
    if row["organization"] in own_names or any(name in text for name in own_names):
        return "own"
    return "pharmacy" if _PHARMACY_TEXT.search(text) else "other"


def _ocr_counts(db, cfg):
    try:
        db.execute("SAVEPOINT digest_ocr_read")
        try:
            counts = attachment_ocr_ack.failure_counts(
                db, cfg=cfg, deadline=time.monotonic() + 2.0)
        except (sqlite3.Error, ValueError, TypeError, KeyError, OSError, RecursionError):
            db.execute("ROLLBACK TO digest_ocr_read")
            counts = None
        finally:
            db.execute("RELEASE digest_ocr_read")
    except sqlite3.Error:
        counts = None
    if counts is None:
        return {"state": "unreadable", "unacknowledged_failed": 0,
                "pending_failed": 0, "exhausted_failed": 0, "queue_status": "partial"}
    queue_status = counts.get("queue_status", "partial")
    return {"state": "partial" if queue_status == "partial" else "ok",
            "unacknowledged_failed": counts.get("unacknowledged_pending_failed", 0),
            "pending_failed": counts.get("pending_failed", 0),
            "exhausted_failed": counts.get("exhausted_failed", 0),
            "queue_status": queue_status}


def _visit_rows(day):
    def query(hc):
        links = homecare_links.current_rows(hc)
        by_patient = {row["patient_id"]: row for row in links}
        rows, seen = [], set()

        def add(visit):
            key = visit.get("visit_id") or (visit.get("patient_id"), visit.get("start_time"), visit.get("kind"))
            if key in seen or visit.get("status") != "planned":
                return
            link = by_patient.get(visit["patient_id"])
            if link is None:
                return
            seen.add(key)
            rows.append({"project_id": link["project_id"],
                         "visit_time": visit.get("start_time") or "時刻未定",
                         "place_kind": link.get("kind") or "patient_room",
                         "absence_kind": visit.get("absence_kind"),
                         "patient_id": visit["patient_id"]})

        for round_ in homecare_rounds.for_day(hc, day):
            if round_.get("status") != "planned":
                continue
            for visit in round_.get("visits") or []:
                add(visit)
        for visit in homecare_visits.for_day(hc, day):
            add(visit)
        rows.sort(key=lambda row: (row["visit_time"] == "時刻未定", row["visit_time"]))
        return rows
    return notify_homecare.read_with_state(query, [])


def _clinical_counts(db, cfg, since, until, ok):
    rows = db.execute(
        """SELECT m.message_id,m.project_id,m.organization,m.posted_at_ts,m.first_seen,m.body_text
           FROM messages m JOIN patients p ON p.project_id=m.project_id
           WHERE m.first_seen>=? AND m.first_seen<? AND COALESCE(p.is_archived,0)=0
             AND COALESCE(m.body_state,'')!='deleted'""", (since, until))
    sig_cfg = (cfg or {}).get("signals")
    own_names = self_identity.self_sets(sig_cfg, db)[0]
    target_words = own_target_words(sig_cfg, db)
    counts, projects = {}, set()
    for row in rows:
        if not ok(row["project_id"]):
            continue
        facts = mcs_queries.current_message_facts(db, row["message_id"])
        if not isinstance(facts, dict):
            continue
        summary = facts.get("summary") if isinstance(facts.get("summary"), str) else None
        section = clinical_section(facts, row, own_names, summary, target_words)
        if section != "other":
            counts[section] = counts.get(section, 0) + 1
            projects.add(row["project_id"])
    return counts, projects


def snapshot(db, cfg, since: float, until: float, *, ok=None, latest=None,
             previous_metrics=None) -> dict:
    """The numeric morning snapshot. It stores ids and counts only, never names or bodies."""
    ok = (lambda _pid: True) if ok is None else ok
    rows = followup_queue.new_message_rows(db, since, until, ok)
    urgent = followup_queue.urgent_rows(db, since, until, ok, rows=rows)
    today = datetime.fromtimestamp(until, mcs_queries.JST).date().isoformat()
    tasks = followup_queue.task_due_rows(db, today, ok)
    late = [t["project_id"] for t in tasks if t["due_date"] and t["due_date"] < today]
    due = [t["project_id"] for t in tasks if t["due_date"] == today]
    sig = (cfg or {}).get("signals")
    signals_on = isinstance(sig, dict) and sig.get("notify") is True
    latest = signal_store.latest_signal_states(db) if signals_on and latest is None else latest
    stale = followup_queue.stale_unacked(db, until, latest=latest) if signals_on else []
    stale_count = sum(1 for _key, c in stale if ok(c["project_id"]))
    addressed = followup_queue.addressed_unanswered_rows(
        db, until, ok, self_identity.self_sender_id(db), signals_on,
        latest=latest if signals_on else followup_queue.UNREAD)
    rx_today = 0
    if signals_on:
        import signal_policy
        today_date = datetime.fromtimestamp(until, mcs_queries.JST).date()
        rx_rows = followup_queue.rx_period_rows(
            latest, ok, set(), today_date,
            signal_policy.resolved_thresholds(db)["expiry_ahead_days"])
        rx_today = sum(1 for _archived, end_day, _pid in rx_rows if end_day <= today_date)
    ocr = _ocr_counts(db, cfg)
    visits, visit_state = _visit_rows(today)
    gaps = mcs_queries.coverage_gaps(db)
    held = db.execute("SELECT count(*) FROM notify_outbox WHERE state='failed' AND next_try IS NULL").fetchone()[0]
    metrics = {"open_tasks": len(tasks), "late_tasks": len(late), "stale_alerts": stale_count,
               "urgent": len(urgent), "ocr_unacked": ocr["unacknowledged_failed"]}
    delta = None
    if isinstance(previous_metrics, dict):
        delta = {key: metrics[key] - previous_metrics[key]
                 for key in metrics if type(previous_metrics.get(key)) is int
                 and metrics[key] != previous_metrics[key]}
    clinical, clinical_pids = _clinical_counts(db, cfg, since, until, ok)
    archived = {row[0] for row in db.execute("SELECT project_id FROM patients WHERE is_archived=1")}
    flags_by_pid = {}
    for pid in late:
        flags_by_pid.setdefault(pid, set()).add("late_task")
    for pid in due:
        flags_by_pid.setdefault(pid, set()).add("due_task")
    for pid, _mid, _source in urgent:
        flags_by_pid.setdefault(pid, set()).add("urgent")
    for row in rows:
        flags_by_pid.setdefault(row["project_id"], set()).add("recent_post")
    visit_items = []
    for row in visits:
        pid = row["project_id"]
        if not ok(pid) or pid in archived:
            continue
        flags = set(flags_by_pid.get(pid, set()))
        if row.get("absence_kind"):
            flags.add("absence")
        if pid in clinical_pids or flags:
            counts = {"late": late.count(pid), "due": due.count(pid),
                      "urgent": sum(1 for p, _m, _u in urgent if p == pid),
                      "recent": sum(1 for r in rows if r["project_id"] == pid)}
            visit_items.append({**row, "flags": sorted(flags), "counts": counts})
    stamp_states = [get_message_metadata(db, row["message_id"])["reactions_status"]
                        for row in rows if row["project_id"] not in archived]
    stamp_unfetched = stamp_states.count("not_fetched")
    stamp_invalid = stamp_states.count("invalid")
    quiet_health = not any((gaps["partial_bodies"], gaps["reply_gaps"], held,
                            ocr["unacknowledged_failed"], stamp_unfetched, stamp_invalid)) \
        and ocr["state"] == "ok"
    quiet_action = not any((late, due, stale_count, urgent, addressed["rows"], rx_today))
    periodic_on = isinstance((cfg or {}).get("periodic_summary"), dict) \
        and (cfg or {}).get("periodic_summary", {}).get("enabled") is True
    quiet_new = bool(rows) is False or periodic_on
    quiet = bool(quiet_action and quiet_health and quiet_new
                 and visit_state in ("ok", "missing") and not visit_items)
    return {"date": today, "since": since, "until": until,
            "today_visits": {"state": visit_state, "items": visit_items},
            "action": {"late_tasks": late, "due_tasks": due, "stale_alerts": stale_count,
                       "urgent_posts": urgent, "addressed_unanswered": addressed["rows"]},
            "health": {"gaps": gaps, "held_outbox": held, "ocr": ocr,
                       "stamps": {"unfetched": stamp_unfetched, "invalid": stamp_invalid}},
            "periodic_bridge": {"enabled": periodic_on, "counts": clinical,
                                "total_listed": sum(clinical.values())},
            "metrics": metrics, "delta": delta or None,
            "new_posts_24h": len(rows), "quiet_morning": quiet}

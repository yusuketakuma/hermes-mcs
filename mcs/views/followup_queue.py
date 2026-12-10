"""Shared read-model rows for follow-up lists and the daily digest."""
import json
from datetime import datetime

import clinical_urgency
import self_identity
import signal_store
from addressee import addressed_to_us
from message_metadata import mentions_own_station, mentions_self
from message_observations import get_message_metadata
from stamp_format import others_reaction_count


def norm_name(text) -> str:
    return "".join(str(text or "").split())


def assignee_matches(assignee, name) -> bool:
    """Stored assignee match for a display name, whitespace-insensitive."""
    who = norm_name(name)
    stored = norm_name(assignee)
    return bool(who) and (stored == who or stored.split("（", 1)[0] == who)


DAY_S = 86400
OWN_POST_DAYS = 7
STALE_ALERT_D = 3
UNREAD = object()


def new_message_rows(db, since, until, ok, floor=None):
    """Rows first seen in the window, filtered to the caller's project scope."""
    return [r for r in db.execute(
        """SELECT m.message_id, m.project_id, m.profession, m.posted_at_ts
           FROM messages m JOIN patients p ON p.project_id=m.project_id
           WHERE m.first_seen>=? AND m.first_seen<?
             AND COALESCE(m.body_state,'')!='deleted'
           ORDER BY COALESCE(p.is_archived,0), m.first_seen, m.message_id""",
        (since, until))
        if ok(r["project_id"])
        and (floor is None or not r["posted_at_ts"] or r["posted_at_ts"] >= floor)]


def urgent_rows(db, since, until, ok, floor=None, rows=None):
    """Urgent rows as ``(project_id, message_id, source)``."""
    rows = new_message_rows(db, since, until, ok, floor) if rows is None else rows
    return [(r["project_id"], r["message_id"], u) for r in rows
            if (u := clinical_urgency.message_urgency(db, r["message_id"]))]


def task_due_rows(db, today, ok, mine_name=None):
    """Open task rows visible to the scope; ``mine_name`` applies the recorded assignee match."""
    return [t for t in db.execute(
        "SELECT request_id, project_id, assignee, due_date, revision FROM requests "
        "WHERE status IN ('open','in_progress') ORDER BY request_id")
        if ok(t["project_id"])
        and (mine_name is None or assignee_matches(t["assignee"], mine_name))]


def open_signal_counts(latest, ok, archived, excluded):
    """Open signal counts split into active/archived patients."""
    by_type = {False: {}, True: {}}
    for c in latest.values():
        if c and c["state"] == "open" and ok(c["project_id"]) \
                and c["type"] not in excluded:
            part = by_type[c["project_id"] in archived]
            part[c["type"]] = part.get(c["type"], 0) + 1
    return by_type


def stale_unacked(db, now, latest=UNREAD):
    """Open alert keys first detected more than STALE_ALERT_D days ago and never acked."""
    if latest is UNREAD:
        latest = signal_store.latest_signal_states(db)
    open_by_key = {k: c for k, c in latest.items()
                   if c and c["state"] == "open"}
    if not open_by_key:
        return []
    stale = set()
    for k, first_open in db.execute(
            "SELECT json_extract(meta,'$.key'), MIN(created_at) "
            "FROM artifacts WHERE kind='signal_v1' AND json_valid(meta) "
            "GROUP BY json_extract(meta,'$.key')"):
        if k in open_by_key and type(first_open) in (int, float) \
                and now - first_open >= STALE_ALERT_D * DAY_S:
            stale.add(k)
    acked = set()
    for (shown,) in db.execute(
            "SELECT m.shown FROM notification_acknowledgements a "
            "JOIN notification_view_manifests m "
            "ON m.manifest_id=a.manifest_id "
            "WHERE a.withdrawn_at IS NULL"):
        try:
            shown_keys = json.loads(shown or "[]")
        except (ValueError, TypeError, RecursionError):
            continue
        if isinstance(shown_keys, list):
            acked.update(k for k in shown_keys if isinstance(k, str))
    return [(k, open_by_key[k]) for k in stale - acked]


def recent_posts(db, until, ok, where="", params=(), days=OWN_POST_DAYS):
    """Recent non-deleted posts in active patient rooms."""
    return [r for r in db.execute(
        "SELECT m.message_id,m.project_id,m.parent_id,m.sender_id,m.posted_at_ts "
        "FROM messages m JOIN patients p ON p.project_id=m.project_id "
        "WHERE m.posted_at_ts>=? AND m.posted_at_ts<? "
        "AND COALESCE(p.is_archived,0)=0 AND COALESCE(m.body_state,'')!='deleted' "
        + where + " ORDER BY m.posted_at_ts,m.message_id",
        (until - days * DAY_S, until, *params)) if ok(r["project_id"])]


def response_state(db, row, self_id, as_of):
    """Response observation facts for one post: (self replied, self reaction, state token)."""
    meta = get_message_metadata(db, row["message_id"], as_of=as_of)
    observed = meta["response_observation"]
    replied = observed["reply"]["state"] == "observed"
    stamp_state = observed["self_reaction"]["state"]
    mine = (bool(observed["self_reaction"]["types"])
            if stamp_state == "observed" else None)
    stamp = ("reaction_invalid" if meta["reactions_status"] == "invalid"
             else "reaction_failed" if stamp_state == "failed"
             else "reaction_missing") if mine is None \
        else ("reaction_present" if mine else "reaction_absent")
    reply = ("reply_present" if replied else "reply_unknown"
             if observed["reply"]["state"] == "unknown" or self_id is None else "reply_absent")
    return replied, mine, (reply, stamp)


def own_unreacted_rows(db, until, ok, self_id):
    """Self-authored root posts with no observed reaction from others."""
    if self_id is None:
        return {"rows": [], "unfetched": 0, "invalid": 0, "self_id_missing": True}
    rows, unfetched, invalid = [], 0, 0
    for r in recent_posts(db, until, ok, "AND m.parent_id IS NULL"):
        if self_identity.normalize_sender_id(r["sender_id"]) != self_id:
            continue
        meta = get_message_metadata(db, r["message_id"])
        others = others_reaction_count(meta)
        if others is None:
            invalid += meta["reactions_status"] == "invalid"
            unfetched += meta["reactions_status"] != "invalid"
        elif others == 0:
            rows.append({"project_id": r["project_id"], "message_id": r["message_id"],
                         "posted_at_ts": r["posted_at_ts"], "metadata": meta})
    return {"rows": rows, "unfetched": unfetched, "invalid": invalid,
            "self_id_missing": False}


def addressed_unanswered_rows(db, until, ok, self_id, signals_on,
                              archived=frozenset(), *, latest=UNREAD):
    """Addressed posts without a later self reply/self reaction.

    Returns row facts and acquisition counts; Japanese lines stay in the caller.
    """
    rows, signal_mids = [], set()
    if signals_on:
        if latest is UNREAD:
            latest = signal_store.latest_signal_states(db)
        for c in latest.values():
            mids = ((c.get("evidence") or {}).get("message_ids") or []) if c else []
            if not (c and c["state"] == "open" and ok(c["project_id"])
                    and c["type"] == "pharmacist_request_unanswered" and mids):
                continue
            msg = db.execute("SELECT message_id,project_id,parent_id,posted_at_ts "
                             "FROM messages WHERE message_id=? AND project_id=?",
                             (mids[0], c["project_id"])).fetchone()
            if not (msg and type(msg["posted_at_ts"]) in (int, float)
                    and until - OWN_POST_DAYS * DAY_S <= msg["posted_at_ts"] < until):
                continue
            signal_mids.add(msg["message_id"])
            state = response_state(db, msg, self_id, until)[2] if self_id else ("reply_unknown", "reaction_missing")
            rows.append({"project_id": c["project_id"], "message_id": msg["message_id"],
                         "kind": "signal", "state": state, "posted_at_ts": msg["posted_at_ts"]})
    unknown, station_own, station_other, scanned = 0, 0, 0, 0
    own_users = self_identity.own_sender_ids(db)
    station_ids = self_identity.own_station_ids(db)
    if self_id is not None or own_users or station_ids:
        candidates = recent_posts(db, until, ok, "")
        scanned = len(candidates)
        for r in candidates:
            if self_id is not None and self_identity.normalize_sender_id(r["sender_id"]) == self_id:
                continue
            meta = get_message_metadata(db, r["message_id"])
            hit = addressed_to_us(
                db, r["message_id"], metadata=meta, self_id=self_id,
                own_user_ids=own_users, station_ids=station_ids)
            if hit is None:
                unknown += 1
                continue
            # Without own station IDs a station mention stays undecided; it is
            # never reported as another facility's.
            own_station_hit = mentions_own_station(meta, station_ids)
            if own_station_hit is True:
                station_own += 1
            elif own_station_hit is False and any(m["type"] == "station" for m in meta["mentions"]):
                station_other += 1
            if not hit or r["message_id"] in signal_mids:
                continue
            replied, mine, state = response_state(db, r, self_id, until)
            if not replied and not mine:
                if own_station_hit is True:
                    addressed_kind = "station"
                elif mentions_self(meta, self_id) is True:
                    addressed_kind = "self"
                else:
                    addressed_kind = "staff"
                rows.append({"project_id": r["project_id"], "message_id": r["message_id"],
                             "kind": "mention", "addressed_kind": addressed_kind,
                             "state": state, "posted_at_ts": r["posted_at_ts"]})
    else:
        scanned = len(recent_posts(db, until, ok, ""))
    rows.sort(key=lambda r: r["project_id"] in archived)
    return {"rows": rows, "station": station_own + station_other,
            "station_own": station_own, "station_other": station_other,
            "unknown": unknown,
            "self_id_missing": self_id is None,
            "own_identity_known": bool(own_users or station_ids),
            "scanned": scanned}


def rx_period_rows(latest, ok, archived, today, ahead):
    """Open period-expression signal rows as sorted ``(archived, end_date, project_id)``."""
    ends = []
    for c in latest.values():
        if not c or c["state"] != "open" or c["type"] not in ("rx_period_expiry", "rx_period_lapsed") \
                or not ok(c["project_id"]):
            continue
        try:
            end_d = datetime.strptime(str((c.get("evidence") or {}).get("end")), "%Y-%m-%d").date()
        except ValueError:
            continue
        if (end_d - today).days <= ahead:
            ends.append((c["project_id"] in archived, end_d, c["project_id"]))
    return sorted(set(ends))


def self_reaction_counts(db, since, until, keep=None) -> tuple:
    """Count current self reactions on posts whose capture observation is in the window."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                      "AND name='message_metadata'").fetchone():
        return 0, {}
    rows = db.execute(
        "SELECT x.message_id,m.project_id FROM message_metadata x "
        "JOIN messages m ON m.message_id=x.message_id "
        "JOIN patients p ON p.project_id=m.project_id "
        "WHERE x.source='capture' AND json_valid(x.content) "
        "AND json_extract(x.content,'$.reactions.observed_at')>=? "
        "AND json_extract(x.content,'$.reactions.observed_at')<? "
        "AND COALESCE(p.is_archived,0)=0 AND COALESCE(m.body_state,'')!='deleted'",
        (since, until))
    posts, counts = 0, {}
    for row in rows:
        if keep is not None and row["project_id"] not in keep:
            continue
        meta = get_message_metadata(db, row[0])
        types = {r["type"] for r in meta["reactions"] or [] if r["self_reacted"]}
        if not types:
            continue
        posts += 1
        for reaction_type in types:
            counts.setdefault(reaction_type, set()).add(row["message_id"])
    return posts, counts

"""Post inflow and first-confirmation statistics over one snapshot generation."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from datetime import datetime

import clinical_urgency
import mcs_queries
import self_identity
import stats_contract
from mcs_queries import DAY_S, JST

INFLOW_DAYS = 30
_CONFIRMED_ACK_STATES = ("assigned", "deferred")


def _window(scope):
    end = scope["until"] if scope["until"] is not None else scope["as_of"]
    start = scope["since"] if scope["since"] is not None else end - INFLOW_DAYS * DAY_S
    return start, end


def _scope_sql(scope, start, end, col="m.posted_at_ts"):
    sql = f" AND {col} >= ? AND {col} < ?"
    params = [start, end]
    if scope["project_id"] is not None:
        sql += " AND m.project_id = ?"
        params.append(scope["project_id"])
    return sql, params


def _rows(db, scope, start, end):
    w, p = _scope_sql(scope, start, end)
    return db.execute(
        f"""SELECT m.message_id,m.project_id,m.parent_id,m.sender_id,m.profession,
                   m.posted_at_ts,m.body_state
            FROM messages m WHERE m.posted_at_ts IS NOT NULL{w}""", p).fetchall()


def _jst_day(ts):
    return datetime.fromtimestamp(ts, JST).date()


def _percentile(values, q):
    if not values:
        return None
    values = sorted(values)
    pos = (len(values) - 1) * q
    low = int(pos)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (pos - low)


def _dest_key(transport, team_id, channel_id):
    # The raw destination identifiers never leave the report. This keyed-looking
    # opaque key is stable for the large snowflake/channel ID spaces used by the
    # transports; it is not a reversible encoding of the IDs.
    raw = "\0".join(str(x or "") for x in (transport, team_id, channel_id))
    return "dst_" + hashlib.sha256(("mcs-inflow-v1\0" + raw).encode()).hexdigest()[:16]


def _posted_rows_by_day(rows):
    days = Counter()
    weekdays = Counter()
    outside = timed = 0
    for row in rows:
        dt = datetime.fromtimestamp(row["posted_at_ts"], JST)
        days[dt.date().isoformat()] += 1
        weekdays[dt.weekday()] += 1
        timed += 1
        if dt.weekday() >= 5 or not 8 <= dt.hour < 20:
            outside += 1
    return days, weekdays, outside, timed


def _request_rows(db, mids):
    if not mids:
        return {"extracted_posts": 0, "loop_candidates": 0,
                "assignee_recorded": stats_contract.ratio(0, 0, "loop_candidates")}
    marks = ",".join("?" for _ in mids)
    # one per post, from the extracts the summary shows: the selected facts, and
    # the rule extract only where the facts carry no request field
    extracted = 0
    for mid in mids:
        facts = mcs_queries.current_message_facts(db, mid) or {}
        requests = facts.get("requests")
        if requests in (None, []):
            requests = (mcs_queries.current_message_extract(db, "extract_v1", mid) or {}).get("requests")
        if isinstance(requests, list) and requests:
            extracted += 1
    loops = []
    try:
        rows = db.execute(
            f"SELECT content,meta FROM artifacts WHERE kind='loop_candidate'"
            f" AND message_id IN ({marks})", mids).fetchall()
    except sqlite3.Error:
        rows = []
    for content, meta in rows:
        try:
            candidate = json.loads(content or "{}")
            meta_doc = json.loads(meta or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if meta_doc.get("invalidated"):
            continue
        loops.append(candidate)
    assigned = sum(1 for row in loops if row.get("assignee_text") or (row.get("origin") or {}).get("assignee_text"))
    return {"extracted_posts": extracted, "loop_candidates": len(loops),
            "assignee_recorded": stats_contract.ratio(assigned, len(loops), "loop_candidates")}


def _card_confirmation(db, scope, start, end):
    # Both are bounded at the period end. notification_triage keeps one row per
    # card, so its time is the last change: it proves confirmation, not its time.
    try:
        rows = db.execute(
            """SELECT c.card_id,c.kind,c.project_id,c.root_message_id,c.created_at,
                      (SELECT MIN(a.created_at) FROM notification_acknowledgements a
                       WHERE a.card_id=c.card_id AND a.withdrawn_at IS NULL AND a.created_at < ?) ack_at,
                      EXISTS(SELECT 1 FROM notification_triage t
                       WHERE t.card_id=c.card_id AND t.state IN ('assigned','deferred')
                       AND t.updated_at < ?) triaged
               FROM notification_cards c WHERE c.created_at >= ? AND c.created_at < ?""",
            (end, end, start, end)).fetchall()
    except sqlite3.Error:
        return {"cards": 0, "by_kind": {}, "confirmed": stats_contract.ratio(0, 0, "cards"), "events": {}}
    rows = [dict(zip(("card_id", "kind", "project_id", "root_message_id", "created_at",
                      "ack_at", "triaged"), r)) for r in rows]
    if scope["project_id"] is not None:
        rows = [r for r in rows if r["project_id"] == scope["project_id"]]
    by_kind = Counter(r["kind"] or "unknown" for r in rows)
    confirmed = [r for r in rows if r["ack_at"] is not None or r["triaged"]]
    return {"cards": len(rows), "by_kind": dict(by_kind),
            "confirmed": stats_contract.ratio(len(confirmed), len(rows), "cards"),
            "rows": rows}


def _own_response_times(db, rows, own_ids, end):
    """(response lag by post, observation state, posts whose own response could not be read)."""
    if not own_ids:
        return {}, {"state": "unknown", "reason": "self_identity_unknown"}, {r["message_id"] for r in rows}
    response_at = {}
    unreadable = set()
    for row in rows:
        mid, pid, root = row["message_id"], row["project_id"], row["parent_id"] or row["message_id"]
        posted = row["posted_at_ts"]
        candidates = []
        try:
            for (at,) in db.execute(
                    "SELECT posted_at_ts FROM messages WHERE project_id=? AND parent_id=?"
                    " AND sender_id IN (SELECT value FROM json_each(?))"
                    " AND posted_at_ts IS NOT NULL AND posted_at_ts>? AND posted_at_ts<?"
                    " AND COALESCE(body_state,'')!='deleted'",
                    (pid, root, json.dumps(sorted(own_ids)), posted, end)):
                candidates.append(at)
            for (at,) in db.execute(
                    "SELECT MIN(observed_at) FROM message_reaction_actors"
                    " WHERE message_id=? AND actor_id IN (SELECT value FROM json_each(?))"
                    " AND removed_at IS NULL AND observed_at<?",
                    (mid, json.dumps(sorted(own_ids)), end)):
                if at is not None:
                    candidates.append(at)
        except sqlite3.Error:
            unreadable.add(mid)
            continue
        if candidates:
            response_at[mid] = min(candidates) - posted
    state = {"state": "ok"} if not unreadable else {"state": "partial", "unreadable_posts": len(unreadable)}
    return response_at, state, unreadable


def _delivery_destinations(db, scope, start, end):
    where, params = "", []
    if scope["project_id"] is not None:
        where, params = " WHERE c.project_id=?", [scope["project_id"]]
    try:
        rows = db.execute(
            """SELECT r.delivery_id,r.op,r.transport,r.team_id,r.channel_id,r.state,
                      a.state attempt_state,a.finished_at
               FROM notification_renders r
               LEFT JOIN notification_cards c ON c.card_id=r.card_id
               LEFT JOIN notification_delivery_attempts a ON a.delivery_id=r.delivery_id""" + where,
            params).fetchall()
    except sqlite3.Error:
        return {"status": "unavailable", "reason": "notification_tables_missing"}
    rows = [dict(zip(("delivery_id", "op", "transport", "team_id", "channel_id", "state",
                      "attempt_state", "finished_at"), r)) for r in rows]
    grouped = {}
    seen_success = set()
    for row in rows:
        key = (row["transport"], row["team_id"], row["channel_id"])
        item = grouped.setdefault(key, {"create": Counter(), "update": Counter(),
                                        "not_sent": 0, "unknown": 0})
        if row["attempt_state"] == "delivered" and row["finished_at"] is not None \
                and start <= row["finished_at"] < end and row["op"] in ("create", "update"):
            success_key = (row["delivery_id"], row["op"])
            if success_key not in seen_success:
                seen_success.add(success_key)
                item[row["op"]][datetime.fromtimestamp(row["finished_at"], JST).date().isoformat()] += 1
        elif row["attempt_state"] in ("not_sent", "unknown") and row["finished_at"] is not None \
                and start <= row["finished_at"] < end:
            item[row["attempt_state"]] += 1
    out = []
    for key, item in sorted(grouped.items(), key=lambda pair: tuple(str(x or "") for x in pair[0])):
        create_total = sum(item["create"].values())
        update_total = sum(item["update"].values())
        out.append({"destination_key": _dest_key(*key), "create": create_total,
                    "update": update_total,
                    "create_by_date": dict(sorted(item["create"].items())),
                    "update_by_date": dict(sorted(item["update"].items())),
                    "not_sent": item["not_sent"], "unknown": item["unknown"]})
    return {"status": "ok", "destinations": out,
            "notes": ["successful deliveries counted once per render, by finished_at in JST",
                      "not_sent and unknown renders are counted by the attempt finished_at that recorded the outcome"]}


def _st_inflow_impl(db, scope):
    start, end = _window(scope)
    raw_rows = _rows(db, scope, start, end)
    rows = [dict(zip(("message_id", "project_id", "parent_id", "sender_id", "profession",
                      "posted_at_ts", "body_state"), r)) for r in raw_rows]
    countable = [r for r in rows if r["body_state"] in (None, "full")]
    incomplete = len(rows) - len(countable)
    days, weekdays, outside, timed = _posted_rows_by_day(countable)
    period_days = max(1, (_jst_day(end - 1) - _jst_day(start)).days + 1) if end > start else 0
    total = len(countable)
    daily_values = list(days.values())
    by_patient = Counter(r["project_id"] for r in countable)
    rooms_with_any_post = {r["project_id"] for r in rows}
    try:
        pw = " WHERE is_archived=0" + (" AND project_id=?" if scope["project_id"] is not None else "")
        pp = [scope["project_id"]] if scope["project_id"] is not None else []
        room_states = db.execute(f"SELECT project_id,COALESCE(fetch_state,'') FROM patients{pw}", pp).fetchall()
    except sqlite3.Error:
        room_states = []
    incomplete_rooms = sum(1 for _, state in room_states if state != "complete")
    # zero only where the room is fully fetched and has no post at all in the window;
    # a room with only unavailable posts or an incomplete fetch is not a verified zero
    zero_rooms = sum(1 for pid, state in room_states if state == "complete" and pid not in rooms_with_any_post)
    active_rooms = len(by_patient)
    top_n = max(1, (active_rooms + 9) // 10) if active_rooms else 0
    top_posts = sum(n for _, n in by_patient.most_common(top_n))
    professions = Counter(r["profession"] or "unknown" for r in countable)
    own_ids = self_identity.own_sender_ids(db)
    own_posts = sum(1 for r in countable if r["sender_id"] in own_ids) if own_ids else 0
    urgency = Counter()
    for row in countable:
        details = clinical_urgency.message_urgency_details(db, row["message_id"])
        if details["source"] in ("llm", "rule"):
            urgency["high"] += 1
        elif details["raw_verdict"] == "routine":
            urgency["normal"] += 1
        elif details["raw_verdict"] in ("high", "unclear"):
            urgency["unknown"] += 1
        else:
            urgency["unextracted"] += 1
    cards = _card_confirmation(db, scope, start, end)
    response_times, response_state, response_unknown = _own_response_times(db, countable, own_ids, end)
    confirmation_times = dict(response_times)
    posted_by_id = {r["message_id"]: r["posted_at_ts"] for r in countable}
    triage_confirmed = set()
    for card in cards.get("rows", []):
        root = card["root_message_id"]
        if root not in posted_by_id:
            continue
        if card["triaged"]:
            triage_confirmed.add(root)
        if card["ack_at"] is not None:
            lag = card["ack_at"] - posted_by_id[root]
            if lag >= 0 and (root not in confirmation_times or lag < confirmation_times[root]):
                confirmation_times[root] = lag
    try:
        state_rows = db.execute("SELECT project_id,COALESCE(fetch_state,'') FROM patients").fetchall()
        complete_rooms = {pid for pid, state in state_rows if state == "complete"}
    except sqlite3.Error:
        complete_rooms = {r["project_id"] for r in countable}
    metadata_unknown = set()
    metadata_confirmed = set()
    try:
        for row in countable:
            meta = db.execute("SELECT content,last_error FROM message_metadata WHERE message_id=? AND source='capture'", (row["message_id"],)).fetchone()
            status = "not_fetched"
            if meta is not None and not meta["last_error"]:
                try:
                    field = (json.loads(meta["content"] or "{}").get("reactions") or {})
                    if (isinstance(field.get("value"), list)
                            and field.get("observed_at") is not None
                            and field["observed_at"] < end):
                        status = "observed"
                        if any(isinstance(reaction, dict) and reaction.get("self_reacted")
                               for reaction in field["value"]):
                            metadata_confirmed.add(row["message_id"])
                except (TypeError, json.JSONDecodeError):
                    status = "invalid"
            if status != "observed" and row["message_id"] not in confirmation_times:
                metadata_unknown.add(row["message_id"])
    except sqlite3.Error:
        metadata_unknown = {r["message_id"] for r in countable if r["message_id"] not in confirmation_times}
    proven = set(confirmation_times) | metadata_confirmed | triage_confirmed
    # without a readable own-station response, only a post proven confirmed is counted
    unknown = (metadata_unknown | response_unknown) - proven
    confirmable = [r for r in countable if r["project_id"] in complete_rooms and r["message_id"] not in unknown]
    uncounted_confirmation = len(countable) - len(confirmable)
    confirmable_ids = {row["message_id"] for row in confirmable}
    confirmed_ids = proven & confirmable_ids
    all_times = [confirmation_times[mid] for mid in confirmable_ids if mid in confirmation_times]
    confirmed_countable = len(confirmed_ids)
    none_count = len(confirmable) - confirmed_countable
    over_24 = sum(1 for row in confirmable
                  if row["message_id"] not in confirmed_ids and row["posted_at_ts"] <= end - DAY_S)
    delivery = _delivery_destinations(db, scope, start, end)
    result = {
        "period": {"since": start, "until": end, "days": period_days,
                   "definition": "JST calendar days; default is 30 days ending at as_of"},
        "posts": {
            "total": total,
            "uncountable_posts": incomplete,
            "per_day": {"average": total / period_days if period_days else None,
                        "max": max(daily_values, default=0),
                        "by_date": dict(sorted(days.items())),
                        "by_weekday": {str(k): weekdays[k] for k in sorted(weekdays)}},
            "outside_weekday_8_20": stats_contract.ratio(outside, timed, "posts")},
        "patients": {
            "rooms_with_posts": active_rooms,
            "zero_post_rooms": zero_rooms,
            "uncountable_only_rooms": len(rooms_with_any_post - set(by_patient)),
            "top10_share": stats_contract.ratio(top_posts, total, "posts"),
            "incomplete_fetch_rooms_excluded_from_confirmation": incomplete_rooms},
        "senders": {
            "by_profession": dict(professions),
            "own_station_posts": (stats_contract.ratio(own_posts, total, "posts") if own_ids else
                                  {"state": "unknown", "reason": "self_identity_unknown"})},
        "urgency": dict(urgency),
        "requests": _request_rows(db, [r["message_id"] for r in countable]),
        "confirmation": {
            "cards": cards["cards"], "card_by_kind": cards["by_kind"],
            "card_confirmed": cards["confirmed"],
            "own_response_observation": response_state,
            "posts_with_any_confirmation": confirmed_countable,
            "posts_without_confirmation": none_count,
            "uncountable_confirmation_posts": uncounted_confirmation,
            "unconfirmed_over_24h": over_24,
            "first_confirmation_seconds": {
                "median": _percentile(all_times, 0.5),
                "p90": _percentile(all_times, 0.9),
                "observed": len(all_times)}},
        "deliveries_by_destination": delivery,
        "notes": [
            "counts are volume/flow measurements, never proof of no care",
            "body-unavailable posts and incompletely fetched rooms are separate from zero",
            "confirmation is bounded at the period end; missing or failed reaction acquisition is uncounted, never unconfirmed",
            "reaction aggregate self_reacted and card assignment prove confirmation but not its first time; they are excluded from timing percentiles",
            "without a readable own-station roster, a post with no other confirmation evidence is uncounted, never unconfirmed"]}
    return stats_contract.stat_result("ok", scope, result)


def st_inflow(db, scope):
    """MP-01: inflow, concentration, confirmation lag and delivery distribution."""
    old_factory = db.row_factory
    db.row_factory = sqlite3.Row
    try:
        return _st_inflow_impl(db, scope)
    finally:
        db.row_factory = old_factory

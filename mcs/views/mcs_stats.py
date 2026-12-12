"""Cross-project statistics over the published ledger snapshot.

Implements the foundation tiers of MCS-STAT-PROSPECTIVE-20260921:
registry + shared calculation contract + T0/T1 stats, and the med
stats that the extract_llm artifact set can support today.

Rules carried over from the spec:
- Read-only: every function takes the View's already-validated read
  connection. No writes, no own connections, no job scheduling (INV-02).
- One fixed input: stats run against the single snapshot generation the
  caller opened — never re-open mid-run, never fall back to the live DB.
- Ratios always carry numerator/denominator/unit; a zero denominator is
  null + reason, never 0% and never NaN/Infinity (A-7).
- Missing capability is reported as unavailable/unsupported with a
  reason — never faked as an empty success (INV-06, §12).
- Details carry ids only (project_id / message_id); bodies and patient
  names stay on the protected per-patient views (§11).
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from mcs_queries import DAY_S, JST
from extraction_predicates import EXTRACT_FEEDBACK_KIND, FACT_KINDS_SQL, current_fact_pred, json_or_null
import extraction_audit
import stats_contract
import clinical_urgency
from inflow_stats import st_inflow
import mcs_queries
from stats_interaction import _validate_interaction_options, st_interaction_latency
from stats_medications import (
    st_adherence_events, st_med_change_burden, st_med_change_followup,
    st_med_mentions, st_meds, st_rx_expiry, st_transition_reconciliation)
from signal_feedback_stats import (
    SIGNAL_FEEDBACK_MIN_N as SIGNAL_FEEDBACK_MIN_N,
    _FeedbackSegment as _FeedbackSegment,
    _FeedbackEpisode as _FeedbackEpisode,
    _FeedbackLatest as _FeedbackLatest,
    _feedback_ratio as _feedback_ratio,
    _feedback_episodes as _feedback_episodes,
    _feedback_evidence as _feedback_evidence,
    _feedback_suppression as _feedback_suppression,
    _feedback_by_type as _feedback_by_type,
    st_signal_feedback as st_signal_feedback,
)

# ---------------- T0 ----------------

def st_data_quality(db, scope):
    """ST-002: three-stage coverage — fetched / parsed / stat-ready."""
    w, p = stats_contract.message_scope_sql(scope)
    body_states = db.execute(
        f"SELECT COALESCE(body_state,'null'), COUNT(*) FROM messages m"
        f" WHERE 1=1{w} GROUP BY 1", p).fetchall()
    # the per-state counts partition the scope, so they also give both totals
    total = sum(n for _, n in body_states)
    fetched = sum(n for state, n in body_states if state == "full")
    # parsed = the message has a current extraction of any fact
    # generation — the same current_fact_pred rule the fact stats read,
    # so a v4-current message (no current extract_llm row by design)
    # is not undercounted or reported stale
    current = (f"SELECT 1 FROM artifacts a WHERE a.kind IN ({FACT_KINDS_SQL})"
               f" AND a.message_id=m.message_id"
               f" {current_fact_pred(content=False)}")
    parsed = db.execute(
        f"""SELECT COUNT(*) FROM messages m WHERE 1=1{w}
            AND EXISTS ({current})""",
        p).fetchone()[0]
    stale = db.execute(
        f"""SELECT COUNT(*) FROM messages m WHERE 1=1{w}
            AND EXISTS (SELECT 1 FROM artifacts a
                        WHERE a.kind IN ({FACT_KINDS_SQL})
                          AND a.message_id=m.message_id
                          AND json_valid(a.meta)
                          AND json_extract(a.meta,'$.hash')!=m.content_hash)
            AND NOT EXISTS ({current})""",
        p).fetchone()[0]
    timed = db.execute(
        f"SELECT COUNT(*) FROM messages m WHERE posted_at_ts NOT NULL{w}",
        p).fetchone()[0]
    # extract artifacts whose meta is not valid JSON: invisible to both
    # 'parsed' and 'stale_parsed' yet permanently unparsed upstream
    meta_bad = db.execute(
        f"""SELECT COUNT(*) FROM artifacts a JOIN messages m
            ON m.message_id=a.message_id
            WHERE a.kind='extract_llm' AND NOT json_valid(a.meta){w}""",
        p).fetchone()[0]
    # low-signal prefilter markers: 'parsed' includes them (the message
    # IS processed — never pending again), but the count stays visible
    # so "no extraction" is never conflated with "extracted nothing"
    prefiltered = db.execute(
        f"""SELECT COUNT(*) FROM artifacts a JOIN messages m
            ON m.message_id=a.message_id
            WHERE a.kind='extract_llm' AND json_valid(a.meta)
              AND json_extract(a.meta,'$.prefilter') IS NOT NULL{w}""",
        p).fetchone()[0]
    return stats_contract.stat_result("ok", scope, {
        "urgency_rule_outcomes": _urgency_rule_outcomes(db, w, p),
        "stages": {
            "fetched": stats_contract.ratio(fetched, total, "messages"),
            "parsed_current_revision": stats_contract.ratio(parsed, total, "messages"),
            "stat_ready_timestamped": stats_contract.ratio(timed, total, "messages")},
        "body_states": dict(body_states),
        "stale_parsed": stale,
        "extract_meta_unparseable": meta_bad,
        "extract_prefiltered": prefiltered,
        "notes": ["body_absent_vs_unparsed kept separate",
                  "stale_parsed = extraction exists but for an older "
                  "content revision",
                  "extract_prefiltered = marked no-signal without an "
                  "LLM call",
                  "urgency_rule_outcomes = what the shared urgency reading "
                  "did with current lexical-rule highs; llm_routine_"
                  "suppressed counts 🚨 hidden by an AI routine verdict "
                  "(not a measured miss rate); human_urgency_reports counts "
                  "⚠ reports on the urgency field"]})


def _urgency_rule_outcomes(db, w, p) -> dict:
    """Counts only: how current rule-high posts are displayed, so the owner
    can watch how often an AI 'routine' verdict suppresses the 🚨 net and
    how often a QC audit disagrees with a displayed AI high."""
    mids = [r[0] for r in db.execute(
        f"""SELECT DISTINCT m.message_id FROM artifacts a JOIN messages m
            ON m.message_id=a.message_id
            WHERE a.kind='extract_v1'
              AND json_extract({json_or_null('a.content')},'$.urgency')='high'{w}""",
        p)]
    out = {"rule_high": 0, "llm_high": 0, "llm_high_qc_disagreed": 0,
           "rule_only": 0, "llm_routine_suppressed": 0,
           "request_only": 0, "scope_or_evidence_held": 0,
           # ⚠ 誤り報告（緊急度）: the human labels #19 starts from
           "human_urgency_reports": db.execute(
               f"""SELECT COUNT(*) FROM artifacts h JOIN messages m
                   ON m.message_id=h.message_id
                   WHERE h.kind='{EXTRACT_FEEDBACK_KIND}'
                     AND json_extract({json_or_null('h.content')},'$.field')
                         ='urgency'{w}""", p).fetchone()[0]}
    for mid in mids:
        if (mcs_queries.current_message_extract(db, "extract_v1", mid) or {}).get(
                "urgency") != "high":
            continue                     # only the current rule generation
        out["rule_high"] += 1
        details = clinical_urgency.message_urgency_details(db, mid)
        shown = details["source"]
        if shown == "llm":
            out["llm_high"] += 1
            if clinical_urgency.urgency_qc_disagreement(db, mid):
                out["llm_high_qc_disagreed"] += 1
        elif shown == "rule":
            out["rule_only"] += 1
        elif details["kind"] == "request":
            out["request_only"] += 1
        elif details["raw_verdict"] == "routine":
            out["llm_routine_suppressed"] += 1
        else:
            out["scope_or_evidence_held"] += 1
    return out


# ---------------- T1 ----------------

def st_overview(db, scope):
    """ST-001: rooms / patients / posts / senders / orgs / period."""
    w, p = stats_contract.message_scope_sql(scope)
    # a project-scoped caller sees only its own room, never deployment totals
    pw, pp = ((" WHERE project_id = ?", [scope["project_id"]])
              if scope["project_id"] is not None else ("", []))
    state_rows = db.execute(
        "SELECT CASE WHEN is_archived=1 THEN 'archived' "
        "       WHEN fetch_state IS NULL THEN 'unknown' "
        f"       ELSE fetch_state END s, COUNT(*) FROM patients{pw} "
        "GROUP BY s", pp).fetchall()
    rooms = sum(n for _, n in state_rows)
    posts = db.execute(
        f"SELECT COUNT(*) FROM messages m WHERE 1=1{w}", p).fetchone()[0]
    active_rooms = db.execute(
        f"SELECT COUNT(DISTINCT m.project_id) FROM messages m"
        f" WHERE 1=1{w}", p).fetchone()[0]
    senders = db.execute(
        f"SELECT COUNT(DISTINCT m.sender_id) FROM messages m"
        f" WHERE sender_id IS NOT NULL{w}", p).fetchone()[0]
    orgs = db.execute(
        f"SELECT COUNT(DISTINCT m.organization) FROM messages m"
        f" WHERE organization NOT NULL AND organization!=''{w}",
        p).fetchone()[0]
    rng = db.execute(
        f"SELECT MIN(posted_at_ts), MAX(posted_at_ts) FROM messages{pw}", pp
    ).fetchone()
    return stats_contract.stat_result("ok", scope, {
        "rooms_total": rooms,
        "rooms_by_state": dict(state_rows),
        # rooms ≠ confirmed patients — never reported as patient count
        "patient_count_note": "rooms, not confirmed patients",
        "rooms_with_posts_in_scope": active_rooms,
        "posts_in_scope": posts,
        "distinct_senders_in_scope": senders,
        "distinct_organizations_in_scope": orgs,
        "stored_range": {"first_posted_ts": rng[0],
                         "last_posted_ts": rng[1]}})


def st_patient_activity(db, scope):
    """ST-003: per-room post counts over 7/14/30d windows ending as_of."""
    out = {}
    for days in (7, 14, 30):
        since = scope["as_of"] - days * DAY_S
        w = " AND m.posted_at_ts >= ? AND m.posted_at_ts < ?"
        params = [since, scope["as_of"]]
        if scope["project_id"] is not None:
            w += " AND m.project_id = ?"
            params.append(scope["project_id"])
        rows = db.execute(
            f"""SELECT m.project_id, COUNT(*) posts,
                       COUNT(DISTINCT date(m.posted_at_ts,'unixepoch','+9 hours')) active_days,
                       COUNT(DISTINCT m.sender_id) senders,
                       COUNT(DISTINCT NULLIF(m.profession,'')) professions,
                       COUNT(DISTINCT NULLIF(m.organization,'')) orgs
                FROM messages m WHERE 1=1{w}
                GROUP BY m.project_id ORDER BY posts DESC""",
            params).fetchall()
        out[f"last_{days}d"] = stats_contract.limited_items(
            [{"project_id": r[0], "posts": r[1], "active_days": r[2],
              "senders": r[3], "professions": r[4], "orgs": r[5]}
             for r in rows], scope["limit"])
    return stats_contract.stat_result("ok", scope, {
        "windows": out,
        "notes": ["post volume is not severity",
                  "active_days = days with at least one post, JST",
                  "windows are fixed N*86400s ending at as_of; "
                  "--since/--until do not apply"]})


def st_professions(db, scope):
    """ST-004: posts / senders / rooms by recorded profession."""
    w, p = stats_contract.message_scope_sql(scope)
    rows = db.execute(
        f"""SELECT COALESCE(NULLIF(m.profession,''),'unknown') prof,
                   COUNT(*) posts, COUNT(DISTINCT m.sender_id) senders,
                   COUNT(DISTINCT m.project_id) rooms
            FROM messages m WHERE 1=1{w}
            GROUP BY prof ORDER BY posts DESC""", p).fetchall()
    return stats_contract.stat_result("ok", scope, {
        "by_profession": stats_contract.limited_items(
            [{"profession": r[0], "posts": r[1], "senders": r[2],
              "rooms": r[3]} for r in rows], stats_contract.CATEGORY_LIMIT),
        "notes": ["raw recorded profession values — no profession_map "
                  "normalization yet",
                  "non-posting staff never appear; not a roster"]})


def st_poster_gaps(db, scope):
    """ST-021: per room and posting organization, days since its last post as of as_of —
    a candidate for a quiet link, never proof that anyone stopped caring (no post ≠ no care)."""
    w, params = "", [scope["as_of"]]
    if scope["project_id"] is not None:
        w, params = " AND m.project_id = ?", params + [scope["project_id"]]
    rows = db.execute(
        f"""SELECT m.project_id, m.organization, MAX(m.posted_at_ts) last_ts, COUNT(*) posts,
                   COUNT(DISTINCT COALESCE(m.sender_id, m.sender_name)) senders
            FROM messages m WHERE m.posted_at_ts <= ? AND NULLIF(m.organization,'') IS NOT NULL
                  AND m.body_state IS NOT 'deleted'{w}
            GROUP BY m.project_id, m.organization ORDER BY last_ts ASC, m.project_id""", params).fetchall()
    return stats_contract.stat_result("ok", scope, {
        "by_organization": stats_contract.limited_items(
            [{"project_id": r[0], "organization": r[1], "last_posted_at_ts": r[2],
              "days_since_last": int((scope["as_of"] - r[2]) // DAY_S), "posts": r[3], "senders": r[4]}
             for r in rows], scope["limit"]),
        "notes": ["no post is not no involvement — a candidate only",
                  "organizations as written on posts; deleted posts excluded; not normalized",
                  "--since/--until do not apply; as_of only"]})


def st_workload(db, scope):
    """ST-005: JST weekday x time-band distribution."""
    w, p = stats_contract.message_scope_sql(scope)
    rows = db.execute(
        f"SELECT m.posted_at_ts, m.project_id FROM messages m"
        f" WHERE m.posted_at_ts NOT NULL{w}", p).fetchall()
    untimed = db.execute(
        f"SELECT COUNT(*) FROM messages m"
        f" WHERE m.posted_at_ts IS NULL{w}", p).fetchone()[0]
    bands = {}
    room_seen = {}
    for ts, pid in rows:
        try:
            dt = datetime.fromtimestamp(ts, JST)
        except (ValueError, OverflowError, OSError) as error:
            return stats_contract.stat_result("unavailable", scope, {},
                           reason=f"data_error:{type(error).__name__}")
        weekend = dt.weekday() >= 5
        day = 8 <= dt.hour < 18
        band = ("weekend" if weekend else
                "weekday_day" if day else "weekday_night")
        key = (dt.weekday(), dt.strftime("%a"), band)
        bands[key] = bands.get(key, 0) + 1
        room_seen.setdefault(key, set()).add(pid)
    by_day_band = [{"weekday": k[1], "band": k[2], "posts": n,
                    "rooms": len(room_seen[k])}
                   for k, n in sorted(bands.items())]
    return stats_contract.stat_result("ok", scope, {
        "by_weekday_band": stats_contract.limited_items(by_day_band, stats_contract.BUCKET_LIMIT),
        "untimed_posts_excluded": untimed,
        "band_definition": "weekday_day=Mon-Fri 08:00-18:00 JST; "
                           "weekday_night=other weekday hours; "
                           "weekend=Sat/Sun",
        "notes": ["public holidays not distinguished — no holiday "
                  "calendar wired in",
                  "night posts do not imply night work or urgency"]})


def st_doc_burden(db, scope):
    """ST-006: sender concentration — top1/5/10 share + HHI."""
    w, p = stats_contract.message_scope_sql(scope)
    # group by sender_id — same display name ≠ same sender
    rows = db.execute(
        f"""SELECT COALESCE(m.sender_id,-1) sid, COUNT(*) n,
                   SUM(m.sender_name IS NULL) nameless
            FROM messages m WHERE 1=1{w}
            GROUP BY sid ORDER BY n DESC""", p).fetchall()
    total = sum(n for _, n, _ in rows)
    def share(k):
        return stats_contract.ratio(sum(n for _, n, _ in rows[:k]), total, "posts")
    hhi = sum((n / total) ** 2 for _, n, _ in rows) if total else None
    return stats_contract.stat_result("ok", scope, {
        "top1_share": share(1), "top5_share": share(5),
        "top10_share": share(10),
        "hhi": round(hhi, 4) if hhi is not None else None,
        "hhi_reason": None if hhi is not None else "denominator_zero",
        "sender_count": len(rows),
        # F24: identity missing is a ROW-level sender_id absence (the -1
        # bucket), not "some post lacked a display name"; name gaps are
        # a separate metric now — one NULL name no longer marks every
        # post by that sender unknown
        "unknown_sender_posts": sum(n for sid, n, _ in rows if sid == -1),
        "nameless_sender_posts": sum(nl or 0 for _, _, nl in rows),
        "notes": ["post count is not a performance score; "
                  "delegate posting and division of labour skew it",
                  "grouped by sender_id — distinct senders sharing a "
                  "display name stay separate"]})


# ---------------- meds (extract_llm source) ----------------

def st_open_loop_aging(db, scope):
    """ST-024 (formal side only): open requests by overdue-age bucket.
    Text-derived candidates require interaction_links — reported
    separately as unavailable. due_date is stored as a validated
    YYYY-MM-DD (mcs_requests), but out-of-band rows may not parse —
    those surface as due_unparseable, not silently as no_due."""
    rows = db.execute(
        "SELECT request_id, project_id, status, due_date FROM requests "
        "WHERE status IN ('open','in_progress') "
        # as_of freeze: requests registered later did not exist yet;
        # status itself is the snapshot's, not the status at as_of
        "AND (created_at IS NULL OR created_at <= ?)" +
        (" AND project_id = ?" if scope["project_id"] is not None else ""),
        [scope["as_of"]] +
        ([scope["project_id"]] if scope["project_id"] is not None else [])
    ).fetchall()
    buckets = {"not_yet_due": 0, "0-7d": 0, "8-30d": 0, "31-90d": 0,
               "over_90d": 0, "no_due": 0}
    as_of_day = stats_contract.as_of_day(scope)
    if as_of_day is None:
        return stats_contract.stat_result("unavailable", scope, {}, reason="data_error:timestamp_unrepresentable")
    items = []
    for rid, pid, status, due in rows:
        age_d = None
        unparseable = False
        if due is not None:
            try:
                # whole JST calendar days past the due date — a request
                # is not overdue on its own due day
                due_day = datetime.fromtimestamp(
                    stats_contract.parse_timestamp(str(due)), JST).date()
                age_d = (as_of_day - due_day).days
            except (ValueError, TypeError, OverflowError, OSError):
                unparseable = True
        if due is None:
            buckets["no_due"] += 1
        elif unparseable:
            buckets["no_due"] += 1  # counted but flagged, not hidden
        elif age_d <= 0:
            buckets["not_yet_due"] += 1
        else:
            buckets["over_90d" if age_d > 90 else
                    "31-90d" if age_d > 30 else
                    "8-30d" if age_d > 7 else "0-7d"] += 1
        items.append({"request_id": rid, "project_id": pid,
                      "status": status, "due_date": due,
                      "due_unparseable": unparseable or None,
                      "days_since_due": age_d})
    items.sort(key=lambda r: (r["days_since_due"] is None,
                              -(r["days_since_due"] or 0)))
    return stats_contract.stat_result("partial", scope, {
        "formal_open_requests": stats_contract.limited_items(items, scope["limit"]),
        "age_buckets": buckets,
        "oldest_open_due": min((i["due_date"] for i in items
                                if i["due_date"] is not None
                                and not i["due_unparseable"]), default=None),
        "text_candidates": {"status": "unavailable",
                            "reason": "needs interaction_links"},
        "notes": ["overdue age measured from due date, not creation",
                  "--since/--until do not filter the request register"],
        },
        reason="text-derived open-loop candidates not computable; "
               "formal request register only")


def st_canonical_facts(db, scope):
    """ST-T5: verified canonical facts carried by current
    canonical_projection artifacts — the coverage pharmacists actually
    read. Counting never re-derives claims: facts are enumerated once
    per fact_id on the newest current projection; a stale projection
    (hash drift / invalidated) contributes nothing."""
    w, p = stats_contract.message_scope_sql(scope)
    rows = db.execute(
        f"""SELECT a.content FROM artifacts a
            JOIN messages m ON m.message_id=a.message_id
            WHERE a.kind IN ('canonical_projection','semantic_facts_v4')
              {current_fact_pred()}
              AND json_array_length({json_or_null('a.content')},
                                    '$.canonical_facts')>0{w}
            ORDER BY a.artifact_id DESC""", p).fetchall()
    total = evidenced = 0
    by_kind: dict = {}
    seen: set = set()
    for (content,) in rows:
        facts = json.loads(content).get("canonical_facts") or []
        for f in facts:
            if not isinstance(f, dict):
                continue
            fid = f.get("fact_id")
            if not isinstance(fid, str) or not fid or fid in seen:
                continue
            seen.add(fid)
            total += 1
            kind = f.get("kind") or "unknown"
            by_kind[kind] = by_kind.get(kind, 0) + 1
            if f.get("evidence_quote"):
                evidenced += 1
    return stats_contract.stat_result("ok", scope, {
        "total": total, "evidenced": evidenced, "by_kind": by_kind,
        "notes": ["facts counted once per fact_id on the newest "
                  "current projection — stale/invalidated generations "
                  "are excluded by the shared current_fact_pred rule",
                  "kinds with no legacy slot (allergy/adverse/vitals/"
                  "preference/observation) appear only here"]})


def st_card_parts(db, scope):
    """ST-T7: durable render-part coverage — planned vs delivered parts
    across every issued render. A render's plan is 'incomplete' while
    any part remains pending or reached a non-delivered terminal state,
    so a delivered card can never masquerade as a complete render."""
    rows = db.execute(
        "SELECT state, COUNT(*) c FROM notification_render_parts "
        "GROUP BY state").fetchall()
    by_state = {r["state"]: r["c"] for r in rows}
    renders = db.execute(
        "SELECT parts_state, COUNT(*) c FROM notification_renders "
        "WHERE parts_state IS NOT NULL AND parts_state != 'none' "
        "GROUP BY parts_state").fetchall()
    by_render = {r["parts_state"]: r["c"] for r in renders}
    incomplete = by_render.get("pending", 0) + by_render.get("incomplete", 0)
    return stats_contract.stat_result("ok", scope, {
        "total_parts": sum(by_state.values()),
        "by_state": by_state,
        "renders_complete": by_render.get("complete", 0),
        "renders_incomplete": incomplete,
        "notes": ["complete requires every planned part delivered — "
                  "a settled card alone never counts",
                  "--as-of/--since/--until/--project do not apply: counts "
                  "are every render's current part state in the snapshot",
                  "unavailable attachments are pre-settled not_sent "
                  "parts: visible in by_state, never silently omitted"]})


CLOSING_WINDOW_DAYS = 365


def st_daily_closing(db, scope):
    """Daily-closing record coverage: latest version per close date, with zero-unconfirmed-day ratio."""
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_closings'").fetchone()
    if exists is None:
        return stats_contract.stat_result("unavailable", scope, {
            "reason": "daily_closings_table_absent",
            "notes": ["snapshots published before the closing feature carry no closing records"]})
    rows = db.execute(
        """SELECT close_date,version,counts_json,unconfirmed_json,uncounted_json FROM daily_closings
           WHERE close_date>=date((SELECT MAX(close_date) FROM daily_closings),?)
           ORDER BY close_date,version""", (f"-{CLOSING_WINDOW_DAYS - 1} days",)).fetchall()
    latest = {}
    for row in rows:
        latest[row["close_date"]] = row
    malformed = 0
    totals = {name: 0 for name in ("confirmed", "assigned", "deferred", "external_done", "unconfirmed")}
    zero_unconfirmed = 0
    uncounted_days = 0
    for row in latest.values():
        try:
            counts = json.loads(row["counts_json"] or "{}")
            unconfirmed = json.loads(row["unconfirmed_json"] or "[]")
            uncounted = json.loads(row["uncounted_json"] or "[]")
        except (TypeError, ValueError, RecursionError):
            malformed += 1
            continue
        if not isinstance(counts, dict) or not isinstance(unconfirmed, list) or not isinstance(uncounted, list):
            malformed += 1
            continue
        for name in totals:
            value = counts.get(name, 0)
            if type(value) is int and value >= 0:
                totals[name] += value
        if not unconfirmed:
            zero_unconfirmed += 1
        if uncounted:
            uncounted_days += 1
    days = len(latest)
    return stats_contract.stat_result("ok", scope, {
        "close_days": days,
        "closing_rows": len(rows),
        "latest_versions": max((row["version"] for row in latest.values()), default=0),
        "zero_unconfirmed_days": stats_contract.ratio(zero_unconfirmed, days, "close_days"),
        "category_totals": totals,
        "days_with_uncounted_rooms": uncounted_days,
        "malformed_rows": malformed,
        "notes": [f"reads the {CLOSING_WINDOW_DAYS} days ending at the newest close date",
                  "only the newest version of each close date enters the ratios",
                  "latest_versions is the highest version any close date reached",
                  "closing records do not mean clinical work finished",
                  "--as-of/--since/--until/--project do not apply: records already bind their date and scope"]})


REGISTRY = {
    "validation_drops": {"tier": "T1", "needs": ["extraction_audit"]},   # served by extraction_audit.collect
    "prefilter_cue_conflict": {"tier": "T1", "needs": ["extraction_audit"]},   # served by extraction_audit.collect
    "thin_residual": {"tier": "T1", "needs": ["extraction_audit"]},   # served by extraction_audit.collect
    "feedback_by_field": {"tier": "T1", "needs": ["extraction_audit"]},   # served by extraction_audit.collect
    "omission_proxy": {"tier": "T1", "needs": ["extraction_audit"]},   # served by extraction_audit.collect
    "attachment_share": {"tier": "T1", "needs": ["extraction_audit"]},   # served by extraction_audit.collect
    "request_loop_state": {"tier": "T1", "needs": ["extraction_audit"]},   # served by extraction_audit.collect
    # name -> {tier, needs, fn}
    "overview": {"tier": "T1", "needs": ["metadata"], "fn": st_overview},
    "data_quality": {"tier": "T0", "needs": ["metadata"],
                     "fn": st_data_quality},
    "patient_activity": {"tier": "T1", "needs": ["metadata"],
                         "fn": st_patient_activity},
    "professions": {"tier": "T1", "needs": ["metadata", "profession_map"],
                    "fn": st_professions},
    "poster_gaps": {"tier": "T1", "needs": ["metadata"], "fn": st_poster_gaps},
    "workload": {"tier": "T1", "needs": ["metadata"], "fn": st_workload},
    "inflow": {"tier": "T1", "needs": ["metadata", "notifications"], "fn": st_inflow},
    "doc_burden": {"tier": "T1", "needs": ["metadata"], "fn": st_doc_burden},
    "meds": {"tier": "T1", "needs": ["med_events", "drug_map"],
             "fn": st_meds},
    "med_mentions": {"tier": "T1", "needs": ["med_events", "drug_map"],
                     "fn": st_med_mentions},
    "med_change_burden": {"tier": "T1", "needs": ["med_events"],
                          "fn": st_med_change_burden},
    "adherence_events": {"tier": "T1", "needs": ["valid_facts"],
                         "fn": st_adherence_events},
    "rx_expiry": {"tier": "T1",
                  "needs": ["med_periods (extract_v1 surface forms)"],
                  "fn": st_rx_expiry},
    "open_loop_aging": {"tier": "T2",
                        "needs": ["interaction_links", "episode_links"],
                        "fn": st_open_loop_aging},
    "med_change_followup": {"tier": "T2", "needs": ["med_events"],
                            "fn": st_med_change_followup},
    "transition_reconciliation": {"tier": "T2",
                                  "needs": ["med_events"],
                                  "fn": st_transition_reconciliation},
    "canonical_facts": {"tier": "T2",
                        "needs": ["canonical_projection"],
                        "fn": st_canonical_facts},
    "card_parts": {"tier": "T2",
                   "needs": ["notification_render_parts"],
                   "fn": st_card_parts},
    "daily_closing": {"tier": "T1",
                      "needs": ["daily_closings"],
                      "fn": st_daily_closing},
    "signal_feedback": {"tier": "T2", "needs": ["signal_v1", "notification_manifests"],
                        "fn": st_signal_feedback},
    "interaction_latency": {"tier": "T2",
                            "needs": ["thread_reply", "project_metadata_v1 care_team",
                                      "profession_map", "owner_privacy_policy"],
                            "fn": st_interaction_latency},
}

PRESETS = {
    "extraction_audit": list(extraction_audit.STAT_NAMES),
    "operational": ["data_quality", "patient_activity",
                    "med_change_burden", "open_loop_aging",
                    "med_change_followup", "rx_expiry",
                    "transition_reconciliation", "daily_closing"],
    "pharmacy": ["meds", "med_mentions", "adherence_events"],
}


def run_stats(db, snapshot_ts: int, args: dict) -> dict:
    """Dispatch --stat / --preset / --list over one snapshot generation."""
    names = []
    if args.get("list"):
        return {"registry": [
            {"name": n, "tier": d["tier"], "needs": d["needs"]}
            for n, d in REGISTRY.items()]}
    if args.get("stat"):
        if args["stat"] not in REGISTRY:
            raise ValueError("unknown_stat")
        names = [args["stat"]]
    elif args.get("preset"):
        if args["preset"] not in PRESETS:
            raise ValueError("unknown_preset")
        names = PRESETS[args["preset"]]
    else:
        raise ValueError("stat_or_preset_required")
    scope = stats_contract.resolve_scope(args, snapshot_ts)
    stats = {}
    audit_results = None
    for name in names:
        if name == "interaction_latency":
            _validate_interaction_options(args.get("profession_map"),
                                          args.get("interaction_privacy_policy"))
        try:
            if name in extraction_audit.STAT_NAMES:
                if audit_results is None:
                    audit_results = extraction_audit.collect(db, scope)
                stats[name] = audit_results[name]
            elif name == "interaction_latency":
                stats[name] = st_interaction_latency(
                    db, scope, profession_map=args.get("profession_map"),
                    privacy_policy=args.get("interaction_privacy_policy"))
            else:
                stats[name] = REGISTRY[name]["fn"](db, scope)
        except (ValueError, RecursionError, TypeError, KeyError,
                AttributeError, OverflowError, OSError, sqlite3.Error) as e:
            stats[name] = stats_contract.stat_result("unavailable", scope, {},
                                  reason=f"data_error:{type(e).__name__}")
            if name in extraction_audit.STAT_NAMES:
                audit_results = {key: stats[name] for key in extraction_audit.STAT_NAMES}
    return {"stats": stats}

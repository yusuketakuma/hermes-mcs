"""MCS 統計の薬剤系 stat（服薬・処方・薬剤候補・移行時の突合）。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import TypedDict

from mcs_queries import DAY_S, JST
from extraction_predicates import FACT_KINDS_SQL, current_fact_pred
from medication_queries import (CHANGE_ACTIONS, MED_ACTIONS, iter_period_ends, med_capability_evidence,
                                med_is_patient_current, med_period_artifacts, transition_cooccurrences)
import drug_map
import stats_contract
from clinical_values import patient_item_scope

def _med_messages(db, scope, extra_sql="", extra_params=()):
    """(project_id, message_id, posted_at_ts, meds) per message with a
    current-revision fact artifact carrying meds, in scope. artifacts has
    no UNIQUE(kind, message_id), so duplicate current-hash rows are
    deduplicated per message_id here rather than double-counted — the
    NEWEST row wins, as in every display reader (structured_view)."""
    w, p = stats_contract.message_scope_sql(scope)
    rows = db.execute(
        f"""SELECT m.project_id, m.message_id, m.posted_at_ts, a.content,
                   m.body_text, pt.patient_name
            FROM artifacts a JOIN messages m ON m.message_id=a.message_id
            LEFT JOIN patients pt ON pt.project_id=m.project_id
            WHERE a.kind IN ({FACT_KINDS_SQL})
              {current_fact_pred()}
              {extra_sql}{w}
            ORDER BY a.artifact_id DESC""",
        [*extra_params, *p])
    seen = set()
    for pid, mid, ts, content, body, name in rows:
        if mid in seen:
            continue
        # a corrupt newest row still claims the message: an older row is not its current reading
        seen.add(mid)
        try:
            doc = json.loads(content)
        except (json.JSONDecodeError, TypeError, RecursionError):
            continue
        meds = doc.get("meds") if isinstance(doc, dict) else None
        if not isinstance(meds, list):
            continue
        # the same source-span patient scope the signal detectors apply (_patient_fact_keys)
        # Dictionary refs use source positions, including excluded mentions.
        meds = [(i, x) for i, x in enumerate(meds) if isinstance(x, dict)
                and patient_item_scope(x, body, patient_name=name, surface=x.get("name")) == "patient"]
        if meds:
            yield pid, mid, ts, meds


def _med_rows(db, scope, msgs=None):
    """(project_id, message_id, med_dict, posted_at_ts) for the
    patient's current med mentions in scope (see _med_messages);
    ``msgs`` reuses an already-materialized _med_messages list."""
    for pid, mid, ts, meds in (_med_messages(db, scope) if msgs is None
                               else msgs):
        for _i, med in meds:
            # negated / other-person / historical-report mentions are
            # not the patient's current medication activity — the same
            # predicate the prospective signal applies
            if not med_is_patient_current(med):
                continue
            yield pid, mid, med, ts


def st_meds(db, scope):
    """ST-007: med actions by raw name x month. Names are NOT normalized
    to ingredients; dictionary candidates are a separate annotation."""
    per_month = {}
    action_counts = {}
    names = set()
    # one scan feeds both the name/month table and the candidate block
    msgs = list(_med_messages(db, scope))
    for _pid, _mid, med, ts in _med_rows(db, scope, msgs):
        month = datetime.fromtimestamp(ts, JST).strftime("%Y-%m") \
            if ts is not None else "unknown"
        name = (med.get("name") or "").strip() or "(unnamed)"
        action = med.get("action") if med.get("action") in MED_ACTIONS \
            else "other"
        names.add(name)
        action_counts[action] = action_counts.get(action, 0) + 1
        key = (name, month)
        per_month[key] = per_month.get(key, 0) + 1
    top = sorted(per_month.items(), key=lambda kv: -kv[1])
    return stats_contract.stat_result("ok", scope, {
        "action_totals": action_counts,
        "distinct_names": len(names),
        "by_name_month": stats_contract.limited_items(
            [{"name": k[0], "month": k[1], "mentions": n}
             for k, n in top], stats_contract.CATEGORY_LIMIT),
        **_med_candidate_breakdown(db, msgs),
        "notes": ["names are raw surface forms, NOT ingredient-normalized",
                  "ingredient annotations are dictionary candidates, unconfirmed",
                  "mention counts, not deduplicated change events",
                  "'none' = mentioned without a change action"]})


class DrugCandidateItem(TypedDict):
    dict_id: str
    dict_sha256: str
    resolver_version: str
    system: str
    code: str
    display: str
    candidate: bool
    mentions: int
    share: dict


class DrugCandidateBreakdown(TypedDict):
    status: str
    mentions: int
    by_resolution: dict[str, dict]
    items: dict


class DrugReviewItem(TypedDict):
    name: str
    status: str
    reason: str
    mentions: int
    share: dict


def _med_candidate_breakdown(db, msgs):
    """One candidate pass supplies three identity kinds and a local review queue."""
    counts = dict.fromkeys(
        ("resolved", "ambiguous", "unresolved", "generic", "unavailable"), 0)
    kinds = {"ingredient": {}, "general_name": {}, "product": {}}
    review = {}
    total = 0
    progress = drug_map.read_annotation_progress(db)
    for _pid, mid, _ts, meds in msgs:
        rows = drug_map.current_refs_with_progress(db, mid, progress)
        refs = {ref["i"]: ref for ref in rows}
        for i, med in meds:
            if not med_is_patient_current(med):
                continue
            total += 1
            ref = refs.get(i)
            status = ref["status"] if ref and ref["name"] == med.get("name") \
                else "unavailable"
            counts[status] += 1
            if status in ("unresolved", "ambiguous"):
                name = (med.get("name") or "").strip() or "(unnamed)"
                key = (name, status)
                review[key] = review.get(key, 0) + 1
            if status != "resolved" or ref is None:
                continue
            for cand in ref["cands"]:
                if cand["kind"] not in kinds or cand["candidate"] is not True:
                    continue
                key = (ref["dict_id"], ref["dict_sha256"],
                       ref["resolver_version"], cand["system"],
                       cand["code"], cand["display"])
                target = kinds[cand["kind"]]
                target[key] = target.get(key, 0) + 1
    status = "ok" if total > counts["unavailable"] else "unavailable"
    resolution = {key: stats_contract.ratio(value, total, "mention_share")
                  for key, value in counts.items()}
    output = {}
    for kind, identities in kinds.items():
        items: list[DrugCandidateItem] = [
            {"dict_id": key[0], "dict_sha256": key[1], "resolver_version": key[2],
             "system": key[3], "code": key[4], "display": key[5],
             "candidate": True, "mentions": n,
             "share": stats_contract.ratio(n, total, "mention_share")}
            for key, n in sorted(identities.items(), key=lambda kv: (-kv[1], kv[0]))]
        block: DrugCandidateBreakdown = {"status": status, "mentions": total,
            "by_resolution": resolution, "items": stats_contract.limited_items(items, stats_contract.CATEGORY_LIMIT)}
        output["by_" + kind + "_candidate"] = block
    reason = None
    review_status = "ok"
    if progress is None and status != "ok":
        review_status, reason = "unconfigured", "dictionary_generation_unrecorded"
    elif progress is not None and progress.get("invalid"):
        review_status, reason = "unavailable", "dictionary_generation_invalid"
    elif progress is not None and progress.get("dictionary") is None:
        review_status, reason = "unavailable", "dictionary_disabled_or_unavailable"
    elif progress is not None and progress["dictionary"][2]:
        review_status, reason = "unavailable", "synthetic_dictionary"
    elif total and status != "ok":
        review_status, reason = "unavailable", "current_annotation_unavailable"
    review_items: list[DrugReviewItem] = [
        {"name": key[0], "status": key[1], "reason":
         "no_exact_dictionary_match" if key[1] == "unresolved" else "multiple_identity_candidates",
         "mentions": n, "share": stats_contract.ratio(n, total, "mention_share")}
        for key, n in sorted(review.items(), key=lambda kv: (-kv[1], kv[0]))]
    output["drug_map_review"] = {"status": review_status, "reason": reason,
        "mentions": total,
        "review_mentions": counts["unresolved"] + counts["ambiguous"],
        "unavailable_mentions": counts["unavailable"],
        "items": stats_contract.limited_items(review_items, stats_contract.CATEGORY_LIMIT),
        "notes": ["raw names are not merged; candidate review is not clinical approval",
                  "missing current annotations are excluded from the curation queue"]}
    return output


def st_med_mentions(db, scope):
    """ST-008: distinct med names per room in scope."""
    per_room = {}
    for pid, _mid, med, _ts in _med_rows(db, scope):
        name = (med.get("name") or "").strip()
        if name:
            per_room.setdefault(pid, set()).add(name)
    rows = sorted(({"project_id": pid, "distinct_med_names": len(s)}
                   for pid, s in per_room.items()),
                  key=lambda r: -r["distinct_med_names"])
    return stats_contract.stat_result("ok", scope, {
        "rooms_with_mentions": len(rows),
        "by_room": stats_contract.limited_items(rows, scope["limit"]),
        "notes": ["distinct names in period ≠ currently used drugs",
                  "negated / other-person / historical mentions are "
                  "excluded by med_is_patient_current"]})


def st_med_change_burden(db, scope):
    """ST-009: med change actions per room over 7/14/30d windows.
    Windows are JST calendar days ending on the as_of date — unlike
    patient_activity's exact N*86400s epoch windows (noted below)."""
    changes = {}  # (pid, day) -> count ; pid -> total
    for pid, _mid, med, ts in _med_rows(db, scope):
        # capability statements (「〜は出来ない」) are not change events —
        # the same exclusion the signals and transition stats apply
        if med.get("action") not in CHANGE_ACTIONS \
                or med_capability_evidence(med.get("evidence")):
            continue
        day = datetime.fromtimestamp(ts, JST).date().isoformat() \
            if ts is not None else "unknown"
        key = (pid, day)
        changes[key] = changes.get(key, 0) + 1
    as_of_day = datetime.fromtimestamp(scope["as_of"], JST) \
        .date().isoformat()
    out = {}
    for days in (7, 14, 30):
        cutoff = (datetime.fromtimestamp(scope["as_of"], JST)
                  - timedelta(days=days - 1)).date().isoformat()
        per_room = {}
        for (pid, day), n in changes.items():
            if (day != "unknown" and cutoff <= day <= as_of_day
                    and (scope["project_id"] is None
                         or pid == scope["project_id"])):
                per_room[pid] = per_room.get(pid, 0) + n
        out[f"last_{days}d"] = stats_contract.limited_items(
            [{"project_id": pid, "change_mentions": n}
             for pid, n in sorted(per_room.items(), key=lambda x: -x[1])],
            scope["limit"])
    busiest = sorted((({"project_id": pid, "day": day, "changes": n}
                       for (pid, day), n in changes.items())),
                     key=lambda r: -r["changes"])
    return stats_contract.stat_result("ok", scope, {
        "windows": out,
        "busiest_days": stats_contract.limited_items(busiest, scope["limit"]),
        "notes": ["mention-level dedup only — the same change reported "
                  "by three professions counts three times",
                  "change count is not clinical instability",
                  "windows are JST calendar days ending on the as_of "
                  "date; patient_activity uses exact N*86400s windows "
                  "instead"]})


def st_adherence_events(db, scope):
    """ST-010: adherence problem mentions (残薬/飲み忘れ etc.) need
    valid_facts polarity; extract_llm events don't carry them."""
    return stats_contract.stat_result("unavailable", scope, {},
                   reason="needs valid_facts (fact-level polarity); "
                          "extract_llm events cannot distinguish "
                          "present/absent/improved adherence problems")


def st_rx_expiry(db, scope):
    """ST-012: extract_v1 med_periods ending within the horizon, per
    room. Period expressions are parsed surface forms (e.g. '4/8-4/21')
    — NOT verified prescription periods, and not linked to specific
    drug names."""
    today = stats_contract.as_of_day(scope)
    if today is None:
        return stats_contract.stat_result("unavailable", scope, {}, reason="data_error:timestamp_unrepresentable")
    try:
        horizon = today + timedelta(days=14)
    except OverflowError:
        return stats_contract.stat_result("unavailable", scope, {}, reason="data_error:timestamp_unrepresentable")
    per_room = {}
    items = []
    seen = set()
    posted_ok = {}
    for pid, mid, content in med_period_artifacts(db):
        for p, end_d in iter_period_ends(content):
            if not (today <= end_d <= horizon):
                continue
            key = (pid, mid, p.get("raw") or p["end"])
            if key in seen:
                continue
            seen.add(key)
            if scope["project_id"] is not None \
                    and pid != scope["project_id"]:
                continue
            if mid not in posted_ok:
                # as_of freeze: a period posted after as_of did not
                # exist yet; undated rows keep their treatment (stats_contract.message_scope_sql)
                posted_ok[mid] = db.execute(
                    "SELECT 1 FROM messages WHERE message_id=? AND "
                    "(posted_at_ts IS NULL OR posted_at_ts <= ?)",
                    (mid, scope["as_of"])).fetchone() is not None
            if not posted_ok[mid]:
                continue
            per_room[pid] = per_room.get(pid, 0) + 1
            items.append({"project_id": pid, "message_id": mid,
                          "raw": p.get("raw"), "start": p.get("start"),
                          "end": p["end"],
                          "days_left": (end_d - today).days})
    items.sort(key=lambda r: r["days_left"])
    return stats_contract.stat_result("ok", scope, {
        "expiring_periods": stats_contract.limited_items(items, scope["limit"]),
        "rooms_with_expiring": len(per_room),
        "horizon_days": 14,
        "notes": ["surface-form period expressions from extract_v1 — "
                  "not verified prescription periods",
                  "periods are not linked to specific drug names",
                  "a period without an end date cannot be evaluated"]})


def st_med_change_followup(db, scope):
    """ST-T2: count med change mentions aged at least the approved follow-up window.

    Use the same window (default 7 days) for subsequent room posts. 'No follow-up
    record found' — never 'no follow-up happened'. A request row
    referencing the message counts as a visible follow-up."""
    from signal_policy import resolved_thresholds
    window_days = resolved_thresholds(db)["followup_days"]
    window = window_days * DAY_S
    cutoff = scope["as_of"] - window
    total, no_follow = 0, []
    # archived rooms are excluded as in the med_change_no_followup signal
    for pid, mid, ts, meds in _med_messages(
            db, scope, "AND m.posted_at_ts IS NOT NULL"
            " AND m.posted_at_ts <= ? AND COALESCE(pt.is_archived,0)=0", (cutoff,)):
        # CHANGE_ACTIONS only — a "none" (no-change) mention is not a
        # change; negated/other-person/historical mentions are filtered
        # by the same predicate the signal detector uses
        if not any(med_is_patient_current(x)
                   and x.get("action") in CHANGE_ACTIONS
                   and not med_capability_evidence(x.get("evidence"))
                   for _i, x in meds):
            continue
        total += 1
        tracked = db.execute(
            "SELECT 1 FROM requests WHERE source_message_id=? "
            "AND created_at<=? LIMIT 1", (mid, scope["as_of"])).fetchone()
        if tracked:
            continue
        follow = db.execute(
            "SELECT 1 FROM messages WHERE project_id=? "
            "AND posted_at_ts > ? AND posted_at_ts <= ? "
            "AND body_state IS NOT 'deleted' LIMIT 1",
            (pid, ts, ts + window)).fetchone()
        if not follow:
            no_follow.append({"project_id": pid, "message_id": mid})
    return stats_contract.stat_result("ok", scope, {
        # a count kept in the export's ratio shape (value is 1.0 whenever
        # counted); never derive a no-follow-up rate from it
        "window_days": window_days,
        "change_mentions_7d_plus": stats_contract.ratio(total, total, "messages"),
        "no_followup_record": stats_contract.limited_items(
            sorted(no_follow, key=lambda r: r["message_id"]),
            scope["limit"]),
        "notes": [f"approved follow-up window: {window_days} days; "
                  "change_mentions_7d_plus is a legacy key and uses window_days "
                  "for both minimum mention age and subsequent room posts",
                  "'follow-up record' = any later room post OR a "
                  "request registered against the message — neither "
                  "proves a clinical response occurred",
                  "absence is reported as 'not confirmable in records', "
                  "not as missed work",
                  "change_mentions_7d_plus counts mentions in its numerator; "
                  "its value is 1.0 when mentions are counted and is not a follow-up or "
                  "missed-work rate"]})


def st_transition_reconciliation(db, scope):
    """ST-T2: typed discharge/transfer events (extract_llm `events`)
    co-occurring with med change-action mentions within ±14 days in
    the same room. Co-occurrence count only — reconciliation need is
    a human decision."""
    w, p = stats_contract.message_scope_sql(scope, "d.posted_at_ts")
    # the ±14d window must not reach past the frozen window end either:
    # a med change posted after until/as_of did not exist yet
    if scope["until"] is not None:
        op = "<=" if scope.get("until_clamped") else "<"
        w, p = w + f" AND m.posted_at_ts {op} ?", [*p, scope["until"]]
    elif scope.get("as_of") is not None:
        w, p = w + " AND m.posted_at_ts <= ?", [*p, scope["as_of"]]
    grouped = transition_cooccurrences(
        db, win_s=14 * DAY_S, extra_where=w, params=p)
    items = [{"project_id": pid, "discharge_message_id": dmid,
              "med_change_message_ids": sorted(mids)}
             for dmid, (pid, mids) in grouped.items()]
    return stats_contract.stat_result("ok", scope, {
        "cooccurrences": stats_contract.limited_items(items, scope["limit"]),
        "notes": ["co-occurrence of typed LLM events + med mentions — "
                  "not proof that reconciliation is needed or missing",
                  "discharge/transfer detected via extract_llm events; "
                  "coverage limited to extracted messages"]})

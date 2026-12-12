"""シグナルの各検出器（応答が見つからない投稿・服薬・転院などの候補を作る関数）を持つ。"""
from __future__ import annotations
import json
import re
import unicodedata
import itertools
from datetime import datetime

import clinical_scope


from mcs_queries import DAY_S, JST, REPLY_GAP
import fetch_job_kinds
from health_policy import COVERAGE_STALL_S
from extraction_predicates import FACT_KINDS_SQL, current_fact_pred, json_or_null
from medication_queries import (CHANGE_ACTIONS, CHANGE_ACTIONS_SQL, ITEM_CONFIRMED_SQL, JSON_OBJECT_SQL,
                                MED_NOT_CAPABILITY_SQL, MED_PATIENT_CURRENT_SQL, TRANSITION_EVENTS_SQL,
                                iter_period_ends, med_capability_evidence, med_is_patient_current,
                                med_period_artifacts, item_unverified, transition_cooccurrences)
from clinical_medication_text import MED_FORMS
from clinical_values import patient_item_scope

from addressee import own_target_words, target_sql
from self_identity import self_sets
from signal_evidence_queries import (
    _member_sql,
    _self_author_pred,
    _engagement_checker,
    _self_reaction_response,
    _archived_pids,
    _patient_period,
    _patient_transition,
    _patient_change_message,
)

from signal_notices import _med_followup_note


def _key(type_, pid, anchor):
    return f"{type_}:{pid}:{anchor}"


def _med_excludes(sig_cfg):
    """signals.med_exclude_names: med surface forms never treated as
    change candidates (e.g. 在宅酸素 — a therapy, not a dispensed
    drug). Exact match after whitespace normalization."""
    sc = sig_cfg if isinstance(sig_cfg, dict) else {}
    v = sc.get("med_exclude_names")
    if not isinstance(v, list):
        return set()
    return {re.sub(r"\s+", "", x) for x in v
            if isinstance(x, str) and x.strip()}




def _patient_fact_keys(db, key, horizon):
    """Source-bound item identities for SQL detectors, before latest-episode grouping."""
    valid = []
    for aid, index, raw, body, name in db.execute(
            f"SELECT a.artifact_id,je.key,je.value,m.body_text,p.patient_name "
            "FROM artifacts a JOIN messages m ON m.message_id=a.message_id "
            "JOIN patients p ON p.project_id=m.project_id "
            f"JOIN json_each({json_or_null('a.content')},?) je "
            f"WHERE a.kind IN ({FACT_KINDS_SQL}) {current_fact_pred()} "
            "AND m.posted_at_ts>=? AND je.type='object'", ("$." + key, horizon)):
        item = json.loads(raw)
        if patient_item_scope(item, body, patient_name=name, surface=item.get("name")) == "patient":
            valid.append(f"{aid}:{index}")
    return json.dumps(valid)


def _med_followup(db, now, th, sig_cfg):
    """Per (room, med surface form) episodes: flag when the LATEST
    change-action mention of a med in a non-archived room has passed the
    follow-up window with no later room post and no registered request
    on it — 'no follow-up record could be confirmed', not 'no follow-up
    happened'. Mentions beyond followup_max_age_d are historical, and a
    later mention that DID get a response suppresses the episode (the
    med is visibly being tracked).

    Episode-level keys keep one candidate per drug per room instead of
    one per message — repeated mentions of the same med were stacking
    into duplicate signals. There is no incremental watermark: the
    qualifying condition is time-dependent and trickle imports can land
    old posts inside any past window, so every run rescans the mentions
    within followup_max_age_d.

    Exclusions beyond the shared patient-current predicate: mentions
    authored by configured self_organizations (our own reports are not
    review candidates for us), capability-evidence spans like
    「〜は出来ない」 (those are adherence_concern, not changes), and
    configured med_exclude_names (non-dispensed therapies)."""
    orgs, _, _ = self_sets(sig_cfg, db)
    self_pred, self_params = _self_author_pred(orgs)
    excludes = _med_excludes(sig_cfg)
    # streamed: one statement consumed before any other read, so the
    # snapshot is the same as fetchall without holding every Row
    rows = db.execute(
        f"""WITH med_msgs AS MATERIALIZED (
                SELECT m.project_id AS pid, m.message_id AS mid,
                       m.posted_at_ts AS ts,
                       TRIM(json_extract({JSON_OBJECT_SQL},'$.name')) AS med
                FROM artifacts a
                JOIN messages m ON m.message_id=a.message_id
                JOIN patients p ON p.project_id=m.project_id
                JOIN json_each({json_or_null('a.content')},'$.meds') je
                WHERE a.kind IN ({FACT_KINDS_SQL})
                  {current_fact_pred()}
                  AND (a.artifact_id || ':' || je.key) IN (SELECT value FROM json_each(?))
                  AND m.posted_at_ts IS NOT NULL
                  AND m.posted_at_ts >= ?
                  AND COALESCE(p.is_archived,0)=0
                  {self_pred}
                  AND json_extract({JSON_OBJECT_SQL},'$.action')
                      IN ({CHANGE_ACTIONS_SQL})
                  AND json_type({JSON_OBJECT_SQL},'$.name')='text'
                  AND TRIM(json_extract({JSON_OBJECT_SQL},'$.name'))!=''
                  -- a negated / other-person / historical-report med
                  -- mention is not a change needing follow-up
                  AND {MED_PATIENT_CURRENT_SQL}
                  -- 「〜は出来ない」 capability spans are not changes
                  AND {MED_NOT_CAPABILITY_SQL})
            -- pending: window elapsed with no visible follow-up
            SELECT DISTINCT mm.pid, mm.med, mm.mid, mm.ts,
                   mm.ts <= ?
                   AND NOT EXISTS (SELECT 1 FROM requests r
                                   WHERE r.source_message_id=mm.mid)
                   AND NOT EXISTS (SELECT 1 FROM messages m2
                                   WHERE m2.project_id=mm.pid
                                     AND m2.posted_at_ts > mm.ts
                                     AND m2.posted_at_ts <= mm.ts + ?
                                     AND m2.body_state IS NOT 'deleted')
            FROM med_msgs mm""",
        (_patient_fact_keys(db, "meds", now - th["followup_max_age_d"] * DAY_S),
         now - th["followup_max_age_d"] * DAY_S, *self_params,
         now - th["followup_days"] * DAY_S,
         th["followup_days"] * DAY_S))
    # Group in Python: SQL TRIM keeps inner/U+3000 whitespace, so spelling
    # variants must share one key for the latest-mention gate as well.
    mentions = {}
    for pid, med, mid, ts, pending in rows:
        if re.sub(r"\s+", "", med) in excludes:
            continue                 # configured non-dispensed name
        name = " ".join(med.split())
        if name:
            mentions.setdefault((pid, name), {})[(ts, mid)] = bool(pending)
    episodes = {}
    for key, found in mentions.items():
        # gate: the LATEST mention must itself still be pending
        if found[max(found)]:
            episodes[key] = [mid for (_, mid), pending in sorted(found.items()) if pending]
    for (pid, med), mids in sorted(episodes.items()):
        yield _key("med_change_no_followup", pid, med), {
            "type": "med_change_no_followup", "project_id": pid,
            "evidence": {"med": med, "message_ids": mids[-10:],
                         "mention_count": len(mids)},
            "context": {"window_days": th["followup_days"]},
            "note": _med_followup_note([med], th["followup_days"])}


def _median(values):
    ordered = sorted(values)
    if not ordered:
        return 0
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def concentration_baselines(db, project_ids, now, th):
    """{project_id: (threshold, baseline posts, median same-window count)} with one baseline read."""
    pids = sorted({pid for pid in project_ids if type(pid) is int})
    if not pids:
        return {}
    window_s = th["conc_window_h"] * 3600
    baseline_s = th["conc_baseline_days"] * DAY_S
    end = now - window_s
    full_windows = int(baseline_s // window_s)
    window_start = end - full_windows * window_s
    marks = ",".join("?" for _ in pids)
    rows = db.execute(
        "SELECT project_id,posted_at_ts FROM messages WHERE project_id IN (" + marks + ") "
        "AND posted_at_ts>=? AND posted_at_ts<? AND body_state IS NOT 'deleted'",
        (*pids, end - baseline_s, end)).fetchall()
    totals = {pid: 0 for pid in pids}
    counts = {pid: [0] * full_windows for pid in pids}
    for row in rows:
        pid, posted = row["project_id"], row["posted_at_ts"]
        if type(posted) not in (int, float):
            continue
        totals[pid] += 1
        if full_windows:
            bucket = int((posted - window_start) // window_s)
            if 0 <= bucket < full_windows:
                counts[pid][bucket] += 1
    out = {}
    for pid in pids:
        expected = (_median(counts[pid]) if full_windows
                    else totals[pid] * window_s / baseline_s)
        threshold = max(th["conc_min_posts"], -(-expected * th["conc_baseline_ratio"] // 1))
        out[pid] = (int(threshold), totals[pid], expected)
    return out


def concentration_threshold(db, pid, now, th):
    """(threshold, baseline posts, median same-window count) for one room.

    The patient's baseline is the median of non-overlapping windows of the
    current window's length in the preceding baseline period. A missing
    baseline never lowers the fixed floor."""
    return concentration_baselines(db, [pid], now, th).get(
        pid, (th["conc_min_posts"], 0, 0))


def _profession_expansions(db, project_ids, now, th):
    """{project_id: professions in the current window but absent from the baseline} in one read."""
    pids = sorted({pid for pid in project_ids if type(pid) is int})
    if not pids:
        return {}
    window_s = th["conc_window_h"] * 3600
    baseline_s = th["conc_baseline_days"] * DAY_S
    end = now - window_s
    marks = ",".join("?" for _ in pids)
    rows = db.execute(
        "SELECT project_id,profession,posted_at_ts FROM messages WHERE project_id IN (" + marks + ") "
        "AND posted_at_ts>=? AND posted_at_ts<? AND body_state IS NOT 'deleted' "
        "AND profession IS NOT NULL AND TRIM(profession)<>''",
        (*pids, end - baseline_s, now)).fetchall()
    baseline = {pid: set() for pid in pids}
    current = {pid: set() for pid in pids}
    for row in rows:
        if type(row["posted_at_ts"]) not in (int, float):
            continue
        profession = " ".join(row["profession"].split())
        if not profession:
            continue
        target = current if row["posted_at_ts"] >= end else baseline
        target[row["project_id"]].add(profession)
    return {pid: sorted(current[pid] - baseline[pid]) if baseline[pid] else []
            for pid in pids}


def _profession_expansion(db, pid, now, th):
    """Professions present in the current window but absent from the preceding baseline.

    An empty baseline profession set means the room's ordinary mix is unknown, not that
    every current profession is new."""
    return _profession_expansions(db, [pid], now, th).get(pid, [])


def _comm_concentration(db, now, th, sig_cfg):
    """Non-archived rooms whose recent volume exceeds the patient baseline, or whose
    current window brings at least two professions absent from the preceding baseline.
    Volume is not severity."""
    # fetchall kept: GROUP BY project_id yields at most one row per room
    rows = db.execute(
        """SELECT m.project_id, COUNT(*) FROM messages m
           JOIN patients p ON p.project_id=m.project_id
           WHERE m.posted_at_ts >= ? AND m.posted_at_ts < ?
             AND m.body_state IS NOT 'deleted'
             AND COALESCE(p.is_archived,0)=0
           GROUP BY m.project_id""",
        (now - th["conc_window_h"] * 3600, now)).fetchall()
    pids = [pid for pid, _n in rows]
    baselines = concentration_baselines(db, pids, now, th)
    expansions = _profession_expansions(db, pids, now, th)
    for pid, n in rows:
        threshold, baseline, median_window_posts = baselines.get(
            pid, (th["conc_min_posts"], 0, 0))
        expanded_professions = expansions.get(pid, [])
        new_professions = expanded_professions if len(expanded_professions) >= 2 else []
        volume_reason = n >= threshold
        profession_reason = len(new_professions) >= 2
        if not volume_reason and not profession_reason:
            continue
        reasons = []
        if volume_reason:
            reasons.append("volume_above_baseline")
        if profession_reason:
            reasons.append("profession_expansion")
        note_parts = []
        if volume_reason:
            if baseline and median_window_posts:
                comparison = (f"（いつもは{median_window_posts:g}件前後。"
                              f"平常の{th['conc_baseline_ratio']:g}倍を超えています）")
            else:
                comparison = "（比較できる過去の記録がまだ少ない部屋です）"
            note_parts.append(f"直近{th['conc_window_h']}時間の記録が{n}件です{comparison}")
        if profession_reason:
            note_parts.append("直前の記録になかった職種"
                              f"（{'・'.join(new_professions)}）が直近{th['conc_window_h']}時間に現れています")
        yield _key("comm_concentration", pid, "current"), {
            "type": "comm_concentration", "project_id": pid,
            "evidence": {"project_id": pid},
            "context": {"posts": n, "window_hours": th["conc_window_h"],
                        "threshold": threshold, "fixed_minimum": th["conc_min_posts"],
                        "baseline_posts": baseline, "baseline_days": th["conc_baseline_days"],
                        "baseline_window_median": median_window_posts,
                        "baseline_ratio": th["conc_baseline_ratio"],
                        "new_professions": new_professions, "reasons": reasons},
            "note": "。".join(note_parts)}


def _coverage_gap_projects(db, now):
    """Rooms with any recorded acquisition gap; never proof of missing source posts."""
    job_marks = ",".join("?" for _ in fetch_job_kinds.SOURCE_GAP_JOB_KINDS)
    gaps = {row[0] for row in db.execute(
        "SELECT DISTINCT project_id FROM fetch_jobs WHERE "
        f"(kind IN ({job_marks}) AND state IN ('pending','failed')) "
        "OR (kind='history_head' AND (state='failed' OR "
        "(state='pending' AND COALESCE(updated_at,0)<?)))",
        (*fetch_job_kinds.SOURCE_GAP_JOB_KINDS, now - COVERAGE_STALL_S))}
    gaps.update(row[0] for row in db.execute(
        "SELECT DISTINCT project_id FROM messages WHERE COALESCE(body_state,'') NOT IN ('full','deleted')"))
    gaps.update(row[0] for row in db.execute(
        f"SELECT DISTINCT project_id FROM messages m WHERE {REPLY_GAP}"))
    return gaps


def _posting_silence(db, now, th, sig_cfg):
    """Patients with an established posting rhythm whose observed posts have stopped
    for at least the configured multiple of their ordinary gap. Only a complete fetch whose history walk has
    reached the floor is observed zero; pending, incomplete, failed, forbidden and
    partially backfilled acquisition are not silence."""
    baseline_s = th["silence_baseline_days"] * DAY_S
    coverage_gaps = _coverage_gap_projects(db, now)
    for row in db.execute(
            "SELECT project_id,fetch_state,history_floor FROM patients WHERE COALESCE(is_archived,0)=0"):
        if row["fetch_state"] != "complete" or row["history_floor"] != -1:
            continue
        pid = row["project_id"]
        if pid in coverage_gaps:
            continue
        last = db.execute(
            "SELECT MAX(posted_at_ts) FROM messages WHERE project_id=? AND posted_at_ts<? "
            "AND body_state IS NOT 'deleted'",
            (pid, now)).fetchone()[0]
        if last is None:
            continue
        # The baseline ends at the last observed post; counting the silent days as part of
        # the ordinary rhythm would dilute exactly the cessation this detector looks for.
        rows = db.execute(
            "SELECT posted_at_ts FROM messages WHERE project_id=? AND posted_at_ts>=? AND posted_at_ts<=? "
            "AND body_state IS NOT 'deleted' ORDER BY posted_at_ts",
            (pid, last - baseline_s, last)).fetchall()
        if len(rows) < th["silence_min_posts"]:
            continue
        post_days = sorted({datetime.fromtimestamp(row[0], JST).date()
                            for row in rows if type(row[0]) in (int, float)})
        gaps = [(post_days[index] - post_days[index - 1]).days
                for index in range(1, len(post_days))]
        if not gaps:
            continue
        gaps.sort()
        middle = len(gaps) // 2
        ordinary_gap = gaps[middle] if len(gaps) % 2 else (gaps[middle - 1] + gaps[middle]) / 2
        silence_days = int((now - last) / DAY_S)
        needed = max(th["silence_min_days"], ordinary_gap * th["silence_ratio"])
        if silence_days < needed:
            continue
        ordinary_text = str(int(ordinary_gap)) if ordinary_gap == int(ordinary_gap) else str(ordinary_gap)
        yield _key("posting_silence", pid, "current"), {
            "type": "posting_silence", "project_id": pid,
            "evidence": {"project_id": pid, "last_posted_at": last},
            "context": {"silence_days": silence_days, "needed_days": needed,
                        "baseline_posts": len(rows), "baseline_days": th["silence_baseline_days"],
                        "ordinary_gap_days": ordinary_gap,
                        "fetch_state": "complete", "observed_zero": True},
            "note": f"直近の投稿の記録が{silence_days}日ありません（いつもは{ordinary_text}日ごと）。"
                    "取得完了済みの範囲で観測された0件です"}


def _request_overdue(db, now, th, sig_cfg):
    """Formal register fact: open/in_progress requests past due_date."""
    # streamed: no other read happens while the rows are consumed
    rows = db.execute(
        "SELECT request_id, project_id, due_date FROM requests "
        "WHERE status IN ('open','in_progress') AND due_date IS NOT NULL")
    today = datetime.fromtimestamp(now, JST).date()
    for rid, pid, due in rows:
        try:
            due_d = datetime.strptime(str(due), "%Y-%m-%d").date()
        except (ValueError, TypeError):
            continue             # unparseable due can't ground a signal
        days = (today - due_d).days
        if days <= 0:
            continue
        yield _key("request_overdue", pid, rid), {
            "type": "request_overdue", "project_id": pid,
            "evidence": {"request_id": rid, "due_date": str(due)},
            "context": {"days_overdue": days},
            "note": f"期限日を{days}日過ぎた未完了の依頼登録があります"
                    "（依頼登録の状態であり、対応の実施有無は原記録の"
                    "確認が必要です）"}


def _request_aging(db, now, th, sig_cfg):
    """Open register items whose created_at is older than the aging
    threshold — regardless of due_date (register fact only)."""
    # streamed: no other read happens while the rows are consumed
    rows = db.execute(
        "SELECT request_id, project_id, created_at FROM requests "
        "WHERE status IN ('open','in_progress') AND created_at <= ?",
        (now - th["req_age_days"] * DAY_S,))
    for rid, pid, created in rows:
        days = int((now - created) / DAY_S)
        yield _key("request_aging", pid, rid), {
            "type": "request_aging", "project_id": pid,
            "evidence": {"request_id": rid},
            "context": {"days_since_created": days},
            "note": f"登録から{days}日経過した未完了の依頼登録がありま"
                    "す（登録上の状態です）"}


def _rx_period_expiry(db, now, th, sig_cfg):
    """extract_v1 med_periods whose end date lands within the horizon.
    These are parsed surface expressions (e.g. '4/8-4/21'), not
    verified prescription periods. Scans all current artifacts — the
    horizon is relative to now, so no incremental watermark applies."""
    today = datetime.fromtimestamp(now, JST).date()
    seen = set()
    archived = _archived_pids(db)
    for pid, mid, content in med_period_artifacts(db):
        if pid in archived:
            continue
        for p, end_d in iter_period_ends(content):
            if not _patient_period(db, pid, mid, p):
                continue
            days = (end_d - today).days
            if not (0 <= days <= th["expiry_ahead_days"]):
                continue
            anchor = f"{mid}:{p.get('raw') or p['end']}"
            if (mid, p.get("raw")) in seen:
                continue             # duplicate artifact copies
            seen.add((mid, p.get("raw")))
            yield _key("rx_period_expiry", pid, anchor), {
                "type": "rx_period_expiry", "project_id": pid,
                "evidence": {"message_id": mid, "raw": p.get("raw"),
                             "start": p.get("start"), "end": p["end"]},
                "context": {"days_left": days},
                "note": f"記録上の期間表現の終了日まで{days}日です"
                        "（抽出された表現であり、処方期間の確定では"
                        "ありません）"}


def _rx_period_lapsed(db, now, th, sig_cfg):
    """Patients whose furthest-out recorded period expression has
    already ended with no later period mention — the prescription may
    have lapsed ('内服切れ'). Alerting is bound to `rx_lapsed_days`
    days past the end: beyond that, the missing renewal is a chronic
    record style rather than a fresh alert."""
    today = datetime.fromtimestamp(now, JST).date()
    latest = {}                    # pid -> (end_d, mid, raw)
    archived = _archived_pids(db)
    for pid, mid, content in med_period_artifacts(db):
        if pid in archived:
            continue
        for p, end_d in iter_period_ends(content):
            if not _patient_period(db, pid, mid, p):
                continue
            cur = latest.get(pid)
            if cur is None or (end_d, mid) > (cur[0], cur[1]):
                latest[pid] = (end_d, mid, p.get("raw"))
    for pid, (end_d, mid, raw) in latest.items():
        days = (today - end_d).days
        if not (1 <= days <= th["rx_lapsed_days"]):
            continue
        yield _key("rx_period_lapsed", pid, f"{mid}:{end_d}"), {
            "type": "rx_period_lapsed", "project_id": pid,
            "evidence": {"message_id": mid, "raw": raw,
                         "end": end_d.isoformat()},
            "context": {"days_since_end": days},
            "note": f"記録上の期間表現の終了日を{days}日過ぎており、"
                    "新しい期間表現の記録はありません（抽出された表現"
                    "であり、処方の継続・切れは原記録で確認してくださ"
                    "い）"}


def _transition_reconciliation(db, now, th, sig_cfg):
    """Rooms where a typed discharge/transfer event (extract_llm
    `events`, not a body substring — '退院できません' etc. does not
    match) co-occurs with a med change-action mention within ±N days.
    Co-occurrence is a review prompt — whether reconciliation is needed
    is a human decision. Coverage is limited to messages carrying a
    current extract_llm artifact, same as the med side. Discharge posts
    authored by configured self_organizations are excluded — our own
    reports are not review candidates for us."""
    lookback = now - th["transition_lookback_d"] * DAY_S
    win = th["transition_med_window_d"] * DAY_S
    orgs, _, _ = self_sets(sig_cfg, db)
    self_pred, self_params = _self_author_pred(orgs, "d")
    grouped = transition_cooccurrences(
        db, win_s=win,
        extra_where="AND d.posted_at_ts >= ? AND d.posted_at_ts <= ?"
                    + self_pred,
        params=(lookback, now, *self_params), exclude_archived=True)
    for dmid, (pid, mids) in grouped.items():
        if not _patient_transition(db, pid, dmid):
            continue
        change_ids = sorted(mid for mid in mids if _patient_change_message(db, pid, mid))
        if change_ids:
            yield _key("transition_reconciliation", pid, dmid), {
                "type": "transition_reconciliation", "project_id": pid,
                "evidence": {"discharge_message_id": dmid,
                             "med_change_message_ids": change_ids},
                "context": {"window_days": th["transition_med_window_d"]},
                "note": "退院の言及の前後に薬変更の言及があります — "
                        "処方内容の照合が必要か原記録で確認してください"}


# A bare 薬 match would sweep in task-like free-text targets (「薬の
# 確認」), so own-office matching is restricted to the centralized
# profession/facility words and exact request_targets in addressee.py.
# a poster's own plan is not a request somebody must answer — neither
# detector fires on it (#20 order 3); a question addressed to the
# pharmacy is still a consultation that needs a reply, so it counts
REQ_ACTIONABLE_SQL = (f"COALESCE(json_extract({JSON_OBJECT_SQL},'$.kind'),'') "
                      "<> 'self_plan'")


def _pharmacist_request(db, now, th, sig_cfg):
    """extract_llm requests addressed to the pharmacy (a pharmacist-role
    target or configured request_targets) whose mention passed the
    response window with no visible responder post — 'no response could
    be confirmed on the record', never 'ignored'. Response = a post by
    self_professions/self_organizations or a registered request, plus —
    only with signals.self_reaction_response === true — the user's own
    承知/完了 stamp on the request post."""
    orgs, profs, _targets = self_sets(sig_cfg, db)
    self_reaction = (isinstance(sig_cfg, dict)
                     and sig_cfg.get("self_reaction_response") is True)
    target = target_sql(f"json_extract({JSON_OBJECT_SQL},'$.to')",
                        own_target_words(sig_cfg, db))
    # Empty/不明 targets never count as own-office-addressed.
    # streamed: one statement consumed before any other read, so the
    # snapshot is the same as fetchall without holding every Row
    rows = db.execute(
        f"""SELECT m.project_id, m.message_id, m.posted_at_ts,
                   json_extract({JSON_OBJECT_SQL},'$.action') AS act
            FROM artifacts a
            JOIN messages m ON m.message_id=a.message_id
            JOIN patients p ON p.project_id=m.project_id
            JOIN json_each({json_or_null('a.content')},'$.requests') je
            WHERE a.kind IN ({FACT_KINDS_SQL})
              {current_fact_pred()}
              AND m.posted_at_ts IS NOT NULL
              AND m.posted_at_ts >= ?
              AND m.posted_at_ts <= ?
              AND COALESCE(p.is_archived,0)=0
              AND {ITEM_CONFIRMED_SQL}
              AND {REQ_ACTIONABLE_SQL}
              AND {target.sql}
            ORDER BY m.project_id, m.message_id""",
        (now - th["fyi_max_age_d"] * DAY_S,
         now - th["request_response_days"] * DAY_S,
         *target.params))
    groups = {}
    for pid, mid, ts, act in rows:
        groups.setdefault((pid, mid, ts), []).append(act)
    engaged = _engagement_checker(db, groups, profs, orgs)
    for (pid, mid, ts), acts in groups.items():
        if engaged(pid, mid, ts):
            continue
        if self_reaction and _self_reaction_response(db, mid):
            continue
        days = int((now - ts) / DAY_S)
        acts = [a for a in acts if isinstance(a, str) and a]
        if not acts:
            continue                 # an action-less request is too thin
        yield _key("pharmacist_request_unanswered", pid, mid), {
            "type": "pharmacist_request_unanswered", "project_id": pid,
            "evidence": {"message_ids": [mid], "request_actions": acts},
            "context": {"days_unanswered": days},
            "note": f"薬剤師宛の依頼・相談の言及（「{'」「'.join(acts)}」）"
                    f"から{th['request_response_days']}日以上経過し、記録上"
                    "の応答を確認できませんでした"}


def _rx_request_visibility(db, now, th, sig_cfg):
    """Med-related requests directed at OTHER professions — early
    visibility into the prescription pipeline (a nurse asking the
    doctor for a drug is tomorrow's dispense). FYI only; pharmacist-
    addressed requests belong to pharmacist_request_unanswered."""
    orgs, profs, _targets = self_sets(sig_cfg, db)
    target = target_sql(f"json_extract({JSON_OBJECT_SQL},'$.to')",
                        own_target_words(sig_cfg, db))
    # the pharmacy's own inquiries belong to pharmacist_inquiry_unanswered
    own_pred, own_params = _self_author_pred(orgs, "m")
    # streamed: one statement consumed before any other read, so the
    # snapshot is the same as fetchall without holding every Row
    rows = db.execute(
        f"""SELECT m.project_id, m.message_id, m.posted_at_ts,
                   json_extract({JSON_OBJECT_SQL},'$.to') AS rto,
                   json_extract({JSON_OBJECT_SQL},'$.action') AS act
            FROM artifacts a
            JOIN messages m ON m.message_id=a.message_id
            JOIN patients p ON p.project_id=m.project_id
            JOIN json_each({json_or_null('a.content')},'$.requests') je
            WHERE a.kind IN ({FACT_KINDS_SQL})
              {current_fact_pred()}
              AND m.posted_at_ts IS NOT NULL
              AND m.posted_at_ts >= ?
              AND COALESCE(p.is_archived,0)=0
              AND {ITEM_CONFIRMED_SQL}
              AND {REQ_ACTIONABLE_SQL}
              AND NOT {target.sql}
              AND COALESCE(json_extract({JSON_OBJECT_SQL},'$.to'),'')
                  NOT IN ('','不明')
              AND (json_extract({JSON_OBJECT_SQL},'$.action') LIKE '%処方%'
                   OR json_extract({JSON_OBJECT_SQL},'$.action') LIKE '%薬%'
                   OR json_extract({JSON_OBJECT_SQL},'$.action') LIKE '%内服%'
                   OR json_extract({JSON_OBJECT_SQL},'$.action') LIKE '%残薬%'
                   OR json_extract({JSON_OBJECT_SQL},'$.action') LIKE '%一包化%')
              {own_pred}
            ORDER BY m.project_id, m.message_id""",
        (now - th["fyi_max_age_d"] * DAY_S, *target.params, *own_params))
    groups = {}
    for pid, mid, ts, rto, act in rows:
        groups.setdefault((pid, mid, ts), []).append((rto, act))
    engaged = _engagement_checker(db, groups, profs, orgs)
    for (pid, mid, ts), reqs in groups.items():
        if engaged(pid, mid, ts):
            continue
        detail = "」「".join(
            f"{a}（{t}宛）" if isinstance(t, str) and t else f"{a}"
            for t, a in reqs if isinstance(a, str) and a)
        if not detail:
            continue
        yield _key("rx_request_visibility", pid, mid), {
            "type": "rx_request_visibility", "project_id": pid,
            "evidence": {"message_ids": [mid],
                         "request_actions": [a for _, a in reqs]},
            "context": {},
            "note": f"他職種宛の処方関連依頼の言及があります — 「{detail}」"
                    "（薬局側の準備・照合の機会としての記録上の言及です）"}


# requests.to values meaning 'addressed to a physician' (the extractor's
# enum is 医師; free spellings like 主治医・往診医師 also occur). Whole values,
# not substrings: 医療事務 or a therapist called 先生 is not a physician.
PHYSICIAN_TARGETS = frozenset(("医師", "ドクター", "Dr", "Dr.",
                               *(f"{role}医{tail}" for role in ("主治", "担当", "往診", "訪問", "在宅")
                                 for tail in ("", "師"))))
# A medication word, or the name of a medicine extracted from the same post,
# in the request's summary or quote is required: 変更・中止・提案・照会 alone
# also describe visit scheduling and other non-medication requests.
INQUIRY_DRUG_WORDS = ("処方", "薬", "製剤", "内服", "服用", "用量", "用法", "錠", "頓服", "疑義", "残薬", "一包化")
# job titles and places that contain 薬 without naming a medicine
NON_DRUG_TERMS = ("薬剤師", "薬局", "薬剤部")
_KATAKANA_TAIL = re.compile(r"[ァ-ヺー]")
# a dose written right after a Latin-ending name: 200mL, 2.5mg, 10単位
_DOSE_AFTER = re.compile(r"\d+(?:\.\d+)?\s*(?:mg|mL|ml|g|μg|mcg|IU|%|単位|錠|包|本|枚|滴|cc)", re.I)
# a known dosage form right after the name: ロキソニンテープ. Whatever follows
# the form (テープケース, テープカット) is not judged: a request to a physician
# naming a medicine with its form is about that medicine, as 錠 alone counts.
_FORM_AFTER = re.compile(rf"(?:{MED_FORMS})", re.I)


def _names_medicine(text, name):
    """The medicine name as a word of text: not the head of a longer
    katakana or Latin word (「アセス」 is not in 「アセスメント」); a known
    dosage form (「ロキソニンテープ」) or a dose (「ラコールNF200mL」) written
    right after it still names it."""
    start = text.find(name)
    while start >= 0:
        rest = text[start + len(name):]
        after, head = rest[:1], unicodedata.normalize("NFKC", rest[:16])
        latin = name[-1].isascii() and name[-1].isalnum() and after.isascii() and after.isalnum()
        joined = (_KATAKANA_TAIL.fullmatch(name[-1]) and _KATAKANA_TAIL.fullmatch(after)) or latin
        if not after or not joined or _FORM_AFTER.match(head) or (latin and _DOSE_AFTER.match(head)):
            return True
        start = text.find(name, start + 1)
    return False


def _med_names(raw):
    """Medicine names of the stored meds array (JSON TEXT); [] when unreadable."""
    try:
        meds = json.loads(raw) if raw is not None else []
    except (TypeError, ValueError, RecursionError):
        return []
    return [m["name"].strip() for m in meds if isinstance(m, dict)
            and isinstance(m.get("name"), str) and m["name"].strip()] if isinstance(meds, list) else []


def _medication_inquiry(action, quote, med_names):
    text = "\n".join(t for t in (action, quote) if isinstance(t, str))
    plain = text
    for term in NON_DRUG_TERMS:
        plain = plain.replace(term, "\n")
    return (any(word in plain for word in INQUIRY_DRUG_WORDS)
            or any(_names_medicine(text, name) for name in med_names))


def _inquiry_replied(db, pid, mid, ts, orgs):
    """A later post by a physician anywhere in the room (own organization
    included), or in the same thread by another sender of a known
    organization outside the own ones."""
    other = "".join(f" AND {_member_sql('reply.organization')}=0" for _ in orgs)
    return db.execute(
        "SELECT 1 FROM messages reply, messages m WHERE m.message_id=? "
        "AND reply.project_id=? AND reply.posted_at_ts>? "
        "AND reply.body_state IS NOT 'deleted' "
        # one profession element, so 歯科医師 is not a physician
        f"AND ({_member_sql('reply.profession')}>0 "
        "OR (reply.parent_id=COALESCE(m.parent_id,m.message_id) "
        "AND reply.sender_id IS NOT m.sender_id "
        "AND TRIM(COALESCE(reply.organization,''))<>''" + other + ")) LIMIT 1",
        (mid, pid, ts, "医師", *orgs)).fetchone() is not None


def _pharmacist_inquiry(db, now, th, sig_cfg):
    """Medication inquiries and proposals posted by a configured own
    organization to a physician, with no later reply in the thread by
    someone else and no later physician post in the room — 'a reply
    could not be confirmed on the record' (phone/fax replies are
    outside the record). Without self_organizations nothing fires:
    the pharmacy's own posts cannot be told apart."""
    orgs, _, _ = self_sets(sig_cfg, db)
    if not orgs:
        return
    # The exact PHYSICIAN_TARGETS check below is the whole target filter;
    # own-office words are not consulted for outgoing inquiries.
    own = " OR ".join(f"{_member_sql('m.organization')}>0" for _ in orgs)
    # streamed: one statement consumed before any other read
    rows = db.execute(
        f"""SELECT m.project_id, m.message_id, m.posted_at_ts,
                   json_extract({JSON_OBJECT_SQL},'$.to') AS target,
                   json_extract({JSON_OBJECT_SQL},'$.action') AS act,
                   json_extract({JSON_OBJECT_SQL},'$.evidence') AS quote,
                   json_extract({json_or_null('a.content')},'$.meds') AS meds
            FROM artifacts a
            JOIN messages m ON m.message_id=a.message_id
            JOIN patients p ON p.project_id=m.project_id
            JOIN json_each({json_or_null('a.content')},'$.requests') je
            WHERE a.kind IN ({FACT_KINDS_SQL})
              {current_fact_pred()}
              AND m.posted_at_ts IS NOT NULL
              AND m.posted_at_ts >= ?
              AND m.posted_at_ts <= ?
              AND COALESCE(p.is_archived,0)=0
              AND ({own})
              AND {ITEM_CONFIRMED_SQL}
              AND {REQ_ACTIONABLE_SQL}
            ORDER BY m.project_id, m.message_id""",
        (now - th["fyi_max_age_d"] * DAY_S,
         now - th["request_response_days"] * DAY_S, *orgs))
    groups = {}
    for pid, mid, ts, target, act, quote, meds in rows:
        if not isinstance(target, str) or target.strip() not in PHYSICIAN_TARGETS:
            continue
        if _medication_inquiry(act, quote, _med_names(meds)):
            groups.setdefault((pid, mid, ts), []).append(act)
    for (pid, mid, ts), acts in groups.items():
        acts = [a for a in acts if isinstance(a, str) and a]
        if not acts or _inquiry_replied(db, pid, mid, ts, orgs):
            continue
        days = int((now - ts) / DAY_S)
        yield _key("pharmacist_inquiry_unanswered", pid, mid), {
            "type": "pharmacist_inquiry_unanswered", "project_id": pid,
            "evidence": {"message_ids": [mid], "request_actions": acts},
            "context": {"days_unanswered": days},
            "note": f"薬局から医師への照会・提案の言及（「{'」「'.join(acts)}」）から"
                    f"{th['request_response_days']}日以上経過し、記録上の返答を確認できませんでした"
                    "（電話・FAXなど記録外の返答は含みません。MCSの外で対応済みなら記録できます）"}


# body phrases that flag adherence/management difficulty even when the
# extractor never produced a meds item — chosen in affirming forms so
# plain negations (〜なし/ない/ありません/ません/ていない) do not match
ADHERENCE_PATTERNS = ("飲み忘れ", "飲みのこし", "飲んでいない",
                      "飲めていない", "飲めない", "飲みきれない", "残薬が",
                      "残薬あり", "残薬がある", "自己中断", "自己中止",
                      "服薬管理が難し", "管理できな")
# capability claims ending in a negation ARE the concern — the tail
# check would eat the ない that completes them, so these match as-is
ADHERENCE_TERMINAL = ("管理は出来ない", "管理はできない",
                      "管理は出来ません", "管理はできません",
                      "管理が出来ない", "管理ができない",
                      "管理が出来ません", "管理ができません",
                      "服薬管理出来ない", "服薬管理できない",
                      "服薬管理出来ません", "服薬管理できません")
# てい/してい covers 「飲み忘れていない」「飲み忘れはしていない」;
# ません covers 「残薬ありません」 (the pattern consumes the あり);
# an adverb may sit before the negation: 「飲み忘れは特にない」「残薬が全くない」;
# く covers the adjective stem 「服薬管理が難し」+「くない/くありません」;
# the lookahead keeps double negations, uncertainty tails and worry
# (「ないわけじゃない」「なくはない」「ないとは言えない」「ないはずがない」
# 「ないか心配」「ないと断言できない」) as concerns; the と-branches require
# a negative ending so 「とは言えます」「と断言できる」 stay plain negations;
# か心配 accepts 「かと」, a particle before the negation
# (「心配はしていません」) and a negated worry proposition
# (「心配しているわけではありません」), while worry double negations
# (「心配しないわけではありません」) still keep the concern
_NEGATE_RE = re.compile(
    r"[はがも、。\s]*(?:(?:特に|全く|ほとんど|あまり|今のところ)[は、\s]*)?"
    r"(?:く|してい|てい|て)?(ない|なし|ありません|なく|ません)"
    r"(?!\s*(?:(?:わけ|訳|こと|事)(?:では|でも|じゃ|は|が|も)?(?:ない|ありません|なく)"
    r"|は(?:ない|ありません)"
    r"|と(?:は)?(?:言え|いえ|限ら|限り|思え)(?:ない|ません|ぬ|ん)"
    r"|と(?:は)?(?:(?:断言|断定)でき|言い切れ)(?:ない|ません|ぬ|ん)"
    r"|はず(?:が|は)?(?:ない|ありません)"
    r"|か(?:と)?心配(?!\s*(?:"
    r"(?:は|も)?(?:している|する|した)"
    r"(?:(?:わけ|訳)(?:では|でも|じゃ|は|が|も)?|はず(?:が|は)?)(?:ありません|ない|ぬ)"
    r"|(?:は|も)?(?:(?:で(?:は|も)?|じゃ)?(?:ありません|ない|ぬ)"
    r"|(?:していません|していない|してません|しません|しない))"
    r"(?!\s*(?:(?:わけ|訳|こと|事)(?:では|でも|じゃ|は|が|も)?|はず(?:が|は)?)"
    r"(?:ありません|ない|ぬ|ん))"
    r"))))")


def _adherence_phrases(text, *, patient_name=None):
    hits = []
    for pat in ADHERENCE_TERMINAL:
        for match in re.finditer(re.escape(pat), text):
            if clinical_scope.patient_source_scope(text, match.start(), match.end(), patient_name=patient_name) == "patient":
                hits.append(pat)
                break
    for pat in ADHERENCE_PATTERNS:
        i = text.find(pat)
        while i >= 0:
            if not _NEGATE_RE.match(text, i + len(pat)) and clinical_scope.patient_source_scope(
                    text, i, i + len(pat), patient_name=patient_name) == "patient":
                hits.append(pat)
                break
            i = text.find(pat, i + 1)
    return hits


def _adherence_concern(db, now, th, sig_cfg):
    """Medication-management difficulty / non-use mentions — the
    dispensing pharmacist's intervention domain (一包化・管理支援・
    残薬調整の検討余地). Sources: extracted meds marked negated or
    carrying capability evidence (「〜は出来ない」 — the same spans
    med_change_no_followup now excludes), and body phrases that never
    become meds items. Self-authored mentions are excluded."""
    orgs, profs, _ = self_sets(sig_cfg, db)
    self_pred, self_params = _self_author_pred(orgs)
    horizon = now - th["fyi_max_age_d"] * DAY_S
    groups = {}
    # streamed: one statement consumed before any other read, so the
    # snapshot is the same as fetchall without holding every Row
    rows = db.execute(
        f"""SELECT m.project_id, m.message_id, m.posted_at_ts,
                   TRIM(json_extract({JSON_OBJECT_SQL},'$.name')) AS med
            FROM artifacts a
            JOIN messages m ON m.message_id=a.message_id
            JOIN patients p ON p.project_id=m.project_id
            JOIN json_each({json_or_null('a.content')},'$.meds') je
            WHERE a.kind IN ({FACT_KINDS_SQL})
              {current_fact_pred()}
              AND (a.artifact_id || ':' || je.key) IN (SELECT value FROM json_each(?))
              AND m.posted_at_ts IS NOT NULL
              AND m.posted_at_ts >= ?
              AND COALESCE(p.is_archived,0)=0
              {self_pred}
              AND json_type({JSON_OBJECT_SQL},'$.name')='text'
              AND TRIM(json_extract({JSON_OBJECT_SQL},'$.name'))!=''
              AND COALESCE(json_extract({JSON_OBJECT_SQL},'$.subject'),
                           'patient')='patient'
              AND COALESCE(json_extract({JSON_OBJECT_SQL},'$.status'),
                           'current')!='past'
              AND {ITEM_CONFIRMED_SQL}
              AND (json_extract({JSON_OBJECT_SQL},'$.negated') IS 1
                   OR NOT ({MED_NOT_CAPABILITY_SQL}))
            ORDER BY m.project_id, m.message_id""",
        (_patient_fact_keys(db, "meds", horizon), horizon, *self_params))
    for pid, mid, ts, med in rows:
        groups.setdefault((pid, mid, ts), []).append(med)
    # SQL-side prefilter narrows the Python phrase scan to rows that
    # could contain a pattern at all (LIKE on the raw pattern text)
    like_pred = " OR ".join(
        ["m.body_text LIKE ?"] * (len(ADHERENCE_PATTERNS)
                                + len(ADHERENCE_TERMINAL)))
    # streamed: only phrase hits are kept, never every matching body
    phrase_rows = db.execute(
        f"""SELECT m.project_id, m.message_id, m.posted_at_ts,
                   m.body_text, p.patient_name
            FROM messages m
            JOIN patients p ON p.project_id=m.project_id
            WHERE m.posted_at_ts IS NOT NULL AND m.posted_at_ts >= ?
              AND COALESCE(p.is_archived,0)=0 AND m.body_text IS NOT NULL
              AND m.body_state='full'
              AND ({like_pred})
              {self_pred}""",
        (horizon,
         *(f"%{p}%" for p in ADHERENCE_PATTERNS + ADHERENCE_TERMINAL),
         *self_params))
    for pid, mid, ts, body, name in phrase_rows:
        hits = _adherence_phrases(body or "", patient_name=name)
        if hits:
            groups.setdefault((pid, mid, ts), []).extend(hits)
    engaged = _engagement_checker(db, groups, profs, orgs)
    for (pid, mid, ts), found in groups.items():
        if engaged(pid, mid, ts):
            continue
        detail = "」「".join(dict.fromkeys(found))
        yield _key("adherence_concern", pid, mid), {
            "type": "adherence_concern", "project_id": pid,
            "evidence": {"message_ids": [mid],
                         "mentions": list(dict.fromkeys(found))},
            "context": {},
            "note": f"服薬管理・残薬等に関する言及があります — 「{detail}」"
                    "（介入の検討余地を示す記録上の言及です）"}


def _discharge_notice(db, now, th, sig_cfg):
    """Bare discharge/transfer mentions with no med-change
    co-occurrence (co-occurring ones are transition_reconciliation) —
    the heads-up that a prescription-reconciliation window may be
    open. Resolves when a co-occurrence appears (the sibling signal
    takes over), when a responder posts, or at the lookback edge."""
    lookback = now - th["transition_lookback_d"] * DAY_S
    win = th["transition_med_window_d"] * DAY_S
    orgs, profs, _ = self_sets(sig_cfg, db)
    self_pred, self_params = _self_author_pred(orgs, "d")
    grouped = transition_cooccurrences(
        db, win_s=win,
        extra_where="AND d.posted_at_ts >= ? AND d.posted_at_ts <= ?",
        params=(lookback, now), exclude_archived=True)
    covered = {mid for mid, (pid, mids) in grouped.items()
               if _patient_transition(db, pid, mid)
               and any(_patient_change_message(db, pid, item) for item in mids)}
    rows = db.execute(
        f"""SELECT DISTINCT d.project_id, d.message_id, d.posted_at_ts
            FROM messages d
            JOIN patients p ON p.project_id=d.project_id
            JOIN artifacts da ON da.message_id=d.message_id
            JOIN json_each({json_or_null('da.content')},'$.events') ev
            WHERE da.kind IN ({FACT_KINDS_SQL})
              {current_fact_pred('da', 'd')}
              AND ev.value IN ({TRANSITION_EVENTS_SQL})
              AND d.posted_at_ts >= ?
              AND COALESCE(p.is_archived,0)=0
              {self_pred}
            ORDER BY d.project_id, d.message_id""",
        (lookback, *self_params))

    # the checker reads ahead in bounded batches over the same cursor, so
    # tee holds only that lag; the source-scope filters stay in the loop so
    # a later row's error still surfaces after the earlier rows' signals
    for_checker, for_loop = itertools.tee(rows)
    engaged = _engagement_checker(db, for_checker, profs, orgs)
    for pid, mid, ts in for_loop:
        if mid in covered:
            continue                    # transition_reconciliation owns it
        if not _patient_transition(db, pid, mid):
            continue
        if engaged(pid, mid, ts):
            continue
        yield _key("discharge_notice", pid, mid), {
            "type": "discharge_notice", "project_id": pid,
            "evidence": {"discharge_message_id": mid},
            "context": {},
            "note": "退院・転院の言及があります — 処方変更の有無を原記録で確認してください"}


def _symptom_after_med(db, now, th, sig_cfg):
    """Same-post coupling: a change-action med mention AND a new or
    ongoing non-negated patient symptom in ONE message — an ADR-triage
    prompt. Coupling is deliberately strict (same extraction): a loose
    room-level window paired almost everything and meant nothing."""
    orgs, profs, _ = self_sets(sig_cfg, db)
    self_pred, self_params = _self_author_pred(orgs)
    rows = db.execute(
        f"""SELECT m.project_id, m.message_id, m.posted_at_ts, a.content,
                   m.body_text, p.patient_name
            FROM artifacts a
            JOIN messages m ON m.message_id=a.message_id
            JOIN patients p ON p.project_id=m.project_id
            WHERE a.kind IN ({FACT_KINDS_SQL})
              {current_fact_pred()}
              AND m.posted_at_ts IS NOT NULL
              AND m.posted_at_ts >= ?
              AND COALESCE(p.is_archived,0)=0
              {self_pred}
            ORDER BY m.project_id, m.message_id""",
        (now - th["fyi_max_age_d"] * DAY_S, *self_params))
    # Stream the content/body rows and keep only the coupled findings, so
    # the window's documents are never all held at once.
    found = []
    for pid, mid, ts, content_s, body, name in rows:
        try:
            content = json.loads(content_s)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(content, dict):
            continue
        med_items = content.get("meds")
        symptom_items = content.get("symptoms")
        if not isinstance(med_items, list) or not isinstance(symptom_items, list):
            continue
        meds = [m2["name"].strip() for m2 in med_items
                if isinstance(m2, dict)
                and m2.get("action") in CHANGE_ACTIONS
                and med_is_patient_current(m2)
                and patient_item_scope(m2, body, patient_name=name, surface=m2.get("name")) == "patient"
                and not med_capability_evidence(m2.get("evidence"))
                and isinstance(m2.get("name"), str) and m2["name"].strip()]
        if not meds:
            continue
        symps = [s["text"].strip() for s in symptom_items
                 if isinstance(s, dict) and not s.get("negated")
                 and not item_unverified(s)
                 and s.get("status") in ("new", "ongoing")
                 and s.get("subject", "patient") in ("patient", None)
                 and patient_item_scope(s, body, patient_name=name, surface=s.get("text")) == "patient"
                 and isinstance(s.get("text"), str) and s["text"].strip()]
        if symps:
            found.append((pid, mid, ts, meds, symps))
    engaged = _engagement_checker(db, (row[:3] for row in found), profs, orgs)
    for pid, mid, ts, meds, symps in found:
        if engaged(pid, mid, ts):
            continue
        yield _key("symptom_after_med_change", pid, mid), {
            "type": "symptom_after_med_change", "project_id": pid,
            "evidence": {"message_ids": [mid], "meds": meds,
                         "symptoms": symps},
            "context": {},
            "note": f"薬変更言及（{'・'.join(meds)}）と同じ投稿で症状言及"
                    f"（{'・'.join(symps)}）があります — 関連を原記録で確認してください"}

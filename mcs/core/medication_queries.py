"""服薬の変化・期間・本人の現行服薬と抽出項目の確認状態を読む共有述語と読取りを所有する。"""
import json
from datetime import datetime

from extraction_predicates import FACT_KINDS_SQL, current_extract_pred, current_fact_pred, json_or_null


# extract_llm med `action` values meaning "the prescription changed"
# ('none' = mentioned without a change — counted in stats, never a
# signal). Kept in one place so both readers share the same change set.
CHANGE_ACTIONS = ("start", "stop", "change", "increase", "decrease")
MED_ACTIONS = CHANGE_ACTIONS + ("none",)
CHANGE_ACTIONS_SQL = ",".join(f"'{a}'" for a in CHANGE_ACTIONS)
TRANSITION_EVENTS_SQL = "'discharge','transfer'"


def med_period_artifacts(db):
    """Current extract_v1 artifacts carrying med_periods — the only
    source of period expressions today. Returned as the open cursor: one
    statement, consumed row by row (same snapshot and order as fetchall,
    without holding every document); callers must not write meanwhile."""
    return db.execute(
        "SELECT m.project_id, m.message_id, a.content "
        "FROM artifacts a JOIN messages m ON m.message_id=a.message_id "
        "WHERE a.kind='extract_v1'"
        f"{current_extract_pred(error_check=False)} "
        f"AND json_array_length({json_or_null('a.content')},"
        "'$.med_periods')>0")


def med_is_patient_current(med) -> bool:
    """extract_llm med dict predicate: the mention counts as the
    patient's own actionable medication — not negated, not another
    person's, not a historical (past-status) report. Mirrors
    MED_PATIENT_CURRENT_SQL so Python-side stats agree with SQL-side
    filters (med_change_no_followup / transition co-occurrence)."""
    return isinstance(med, dict) \
        and not med.get("negated") \
        and not item_unverified(med) \
        and med.get("subject", "patient") == "patient" \
        and med.get("status", "current") != "past"


# SQL twin of med_is_patient_current, evaluated inside
# json_each(a.content,'$.meds') — the alias `je` is part of the
# contract. `IS NOT 1` matches `not med.get("negated")` because
# _validate admits only strict booleans (JSON true -> SQLite 1);
# absent keys on pre-v2 rows read as NULL and pass. ``unverified`` is
# checked with ITEM_CONFIRMED_SQL instead, the fail-closed twin of
# item_unverified.
# Raw JSON strings from json_each are not JSON documents. Guard at the
# operand so safety does not depend on SQLite predicate evaluation order.
JSON_OBJECT_SQL = "CASE WHEN je.type='object' THEN je.value ELSE '{}' END"
# SQL twin of ``not item_unverified(item)``: missing or JSON false only.
ITEM_CONFIRMED_SQL = (f"COALESCE(json_type({JSON_OBJECT_SQL},'$.unverified'),"
                      "'false')='false'")
MED_PATIENT_CURRENT_SQL = (
    f"json_extract({JSON_OBJECT_SQL},'$.negated') IS NOT 1 "
    f"AND {ITEM_CONFIRMED_SQL} "
    f"AND COALESCE(json_extract({JSON_OBJECT_SQL},'$.subject'),"
    "'patient')='patient' "
    f"AND COALESCE(json_extract({JSON_OBJECT_SQL},'$.status'),"
    "'current')!='past'")

# Evidence spans reading as capability/feasibility statements rather
# than actual prescription events — the LLM sometimes maps
# 「〜は出来ない」「〜管理はできない」 onto a change action (stop etc.).
# Change-claim readers (signals, transition stats) exclude these; the
# adherence_concern detector picks the same mentions up as a
# different, honestly-labelled signal.
MED_CAPABILITY_PATTERNS = ("出来ない", "できない", "出来ません", "できません")
MED_NOT_CAPABILITY_SQL = " AND ".join(
    f"COALESCE(json_extract({JSON_OBJECT_SQL},'$.evidence'),'') NOT LIKE '%{pattern}%'"
    for pattern in MED_CAPABILITY_PATTERNS)


def med_capability_evidence(ev) -> bool:
    """Python twin of `NOT MED_NOT_CAPABILITY_SQL` — True when the
    evidence span is a capability statement, not a prescription event."""
    return isinstance(ev, str) and any(p in ev
                                       for p in MED_CAPABILITY_PATTERNS)


def item_unverified(r: dict) -> bool:
    """An extracted item (request/symptom/med) reads as confirmed only when
    its ``unverified`` flag is missing (pre-flag and rule rows) or
    literally False — any other value fails closed."""
    return r.get("unverified", False) is not False


def iter_period_ends(content: str):
    """(period_dict, end_date) for each med_periods entry whose 'end'
    parses as YYYY-MM-DD. Undated or unparseable entries are skipped —
    a period that cannot be dated cannot be evaluated."""
    try:
        doc = json.loads(content)
    except (ValueError, TypeError, RecursionError):
        return
    periods = doc.get("med_periods") if isinstance(doc, dict) else None
    if not isinstance(periods, list):
        return
    for p in periods:
        if not isinstance(p, dict) or not p.get("end"):
            continue
        try:
            end_d = datetime.strptime(str(p["end"]), "%Y-%m-%d").date()
        except (ValueError, TypeError):
            continue
        yield p, end_d


def transition_cooccurrences(db, *, win_s: int, extra_where: str = "",
                             params=(), exclude_archived: bool = False):
    """{discharge_mid: (project_id, {med_mid, ...})} — typed
    discharge/transfer extract_llm events co-occurring with a med
    change-action mention within ±win_s seconds in the same room.

    CROSS JOIN pins messages-first order, preventing the planner from
    starting with the unbounded artifacts side.
    `extra_where` appends caller-specific filters (signal lookback vs
    stats scope) — both reference the d/m aliases below."""
    join_p = ("CROSS JOIN patients p ON p.project_id=d.project_id "
              if exclude_archived else "")
    pred_p = ("AND COALESCE(p.is_archived,0)=0 "
              if exclude_archived else "")
    rows = db.execute(
        f"""SELECT DISTINCT d.project_id, d.message_id, m.message_id
            FROM messages d
            {join_p}CROSS JOIN artifacts da ON da.message_id=d.message_id
            CROSS JOIN json_each({json_or_null('da.content')},'$.events') ev
            CROSS JOIN messages m ON m.project_id=d.project_id
                 AND m.posted_at_ts BETWEEN d.posted_at_ts-?
                                        AND d.posted_at_ts+?
            CROSS JOIN artifacts a ON a.message_id=m.message_id
            WHERE da.kind IN ({FACT_KINDS_SQL})
              {current_fact_pred('da', 'd')}
              AND ev.value IN ({TRANSITION_EVENTS_SQL})
              AND a.kind IN ({FACT_KINDS_SQL})
              {current_fact_pred('a', 'm')}
              {pred_p}AND EXISTS
                  (SELECT 1 FROM json_each({json_or_null('a.content')},
                                           '$.meds') je
                   WHERE json_extract({JSON_OBJECT_SQL},'$.action')
                       IN ({CHANGE_ACTIONS_SQL})
                     AND {MED_PATIENT_CURRENT_SQL}
                     AND {MED_NOT_CAPABILITY_SQL})
              {extra_where}
            ORDER BY d.message_id, m.message_id""",
        (win_s, win_s, *params)).fetchall()
    grouped = {}
    for pid, dmid, mid in rows:
        grouped.setdefault(dmid, (pid, set()))[1].add(mid)
    return grouped

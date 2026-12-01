"""MCS 統計の interaction_latency stat（職種間の反応時間）。"""
from __future__ import annotations

import math
import statistics

from mcs_queries import thread_reply_pairs
from project_metadata_view import get_project_metadata
import stats_contract

def _validate_interaction_options(profession_map, privacy_policy):
    roles = {"doctor", "nurse", "pharmacist", "care_manager", "care_worker",
             "family", "other"}
    if profession_map is not None:
        if (not isinstance(profession_map, dict)
                or any(not isinstance(k, str) or not k or not isinstance(v, str) or v not in roles
                       for k, v in profession_map.items())):
            raise ValueError("bad_profession_map")
    if privacy_policy is not None:
        keys = {"min_pairs", "min_actors", "min_projects"}
        if (not isinstance(privacy_policy, dict) or set(privacy_policy) != keys
                or any(type(v) is not int or v < 2 for v in privacy_policy.values())):
            raise ValueError("bad_interaction_privacy_policy")


def st_interaction_latency(db, scope, *, profession_map=None, privacy_policy=None):
    """Structural first thread-reply latency; owner policy gates all role cells.

    Policy requires min_pairs, min_actors (per endpoint) and min_projects, each
    >=2. These are owner inputs, not claimed privacy guarantees. Map destinations
    are fixed role categories, never caller-supplied free text. Multiple recorded
    professions form one sorted role-set cell, without duplication or weighting.
    """
    _validate_interaction_options(profession_map, privacy_policy)
    mapping = {"医師": "doctor", "看護師": "nurse", "薬剤師": "pharmacist",
               "ケアマネ": "care_manager", "介護士": "care_worker", "家族": "family"}
    if profession_map is not None:
        mapping = profession_map

    def timed(ts):
        return type(ts) is int and 0 < ts <= 253402300799

    roster = {}
    sources = {"message_profession": 0, "care_team": 0, "unknown": 0}

    def role(pid, actor, actor_type, raw, ts):
        if type(actor) is not int or actor <= 0:
            sources["unknown"] += 1
            return None
        names = raw.split(", ") if isinstance(raw, str) and raw else None
        source = "message_profession"
        if names is None:
            if pid not in roster:
                roster[pid] = get_project_metadata(db, pid, "care_team", now=scope["as_of"])
            metadata = roster[pid]
            matches = [row for row in metadata["rows"] if row["id"] == actor]
            # Current roster is not evidence of past employment or past role.
            if (metadata["current_known"] and timed(ts)
                    and metadata["last_complete_at"] <= ts and len(matches) == 1
                    and actor_type and matches[0]["type"] == actor_type):
                names = matches[0]["professions"]
                source = "care_team"
        if (not names or any(not isinstance(n, str) or n not in mapping for n in names)):
            sources["unknown"] += 1
            return None
        sources[source] += 1
        return tuple(sorted({mapping[n] for n in names}))

    rows = thread_reply_pairs(db, since=scope["since"], until=scope["until"],
                              as_of=scope["as_of"], project_id=scope["project_id"])
    counts = dict.fromkeys(("roots", "unplaced_root_time", "incomplete_source",
                            "no_observed_reply", "invalid_reply_time",
                            "negative_latency", "valid_time_pairs", "unknown_role_pairs"), 0)
    groups = {}
    residual_roots, residual_replies, residual_projects = set(), set(), set()
    for row in rows:
        counts["roots"] += 1
        if not timed(row["root_ts"]):
            counts["unplaced_root_time"] += 1
            continue
        if (row["root_state"] != "full" or type(row["reply_count"]) is not int
                or row["reply_count"] < 0
                or row["reply_count"] > row["stored_full_replies"]):
            counts["incomplete_source"] += 1
            continue
        if row["reply_id"] is None:
            counts["no_observed_reply"] += 1
            continue
        if not timed(row["reply_ts"]):
            counts["invalid_reply_time"] += 1
            continue
        latency = row["reply_ts"] - row["root_ts"]
        if latency < 0:
            counts["negative_latency"] += 1
            continue
        counts["valid_time_pairs"] += 1
        if privacy_policy is None:
            continue
        start = role(row["project_id"], row["root_actor"], row["root_actor_type"],
                     row["root_profession"], row["root_ts"])
        end = role(row["project_id"], row["reply_actor"], row["reply_actor_type"],
                   row["reply_profession"], row["reply_ts"])
        if start is None or end is None:
            counts["unknown_role_pairs"] += 1
            if type(row["root_actor"]) is int and row["root_actor"] > 0:
                residual_roots.add(row["root_actor"])
            if type(row["reply_actor"]) is int and row["reply_actor"] > 0:
                residual_replies.add(row["reply_actor"])
            residual_projects.add(row["project_id"])
            continue
        group = groups.setdefault((start, end), {"times": [], "roots": set(),
                                               "replies": set(), "projects": set()})
        group["times"].append(latency)
        group["roots"].add(row["root_actor"])
        group["replies"].add(row["reply_actor"])
        group["projects"].add(row["project_id"])
    cells = []
    suppressed = False
    for (start, end), group in sorted(groups.items()):
        if (privacy_policy is None
                or len(group["times"]) < privacy_policy["min_pairs"]
                or min(len(group["roots"]), len(group["replies"])) < privacy_policy["min_actors"]
                or len(group["projects"]) < privacy_policy["min_projects"]):
            suppressed = True
            residual_roots.update(group["roots"])
            residual_replies.update(group["replies"])
            residual_projects.update(group["projects"])
            continue
        times = sorted(group["times"])
        cells.append({"from_roles": list(start), "to_roles": list(end), "n": len(times),
                      "median_s": statistics.median(times),
                      "p90_s": times[math.ceil(len(times) * .9) - 1]})
    # No suppressed cell labels/counts or grand-total latency: avoid subtraction.
    # valid - unknown - released n (or 2*valid - role_sources) would expose the
    # suppressed count, so both are withheld whenever a cell can be suppressed.
    # valid itself is roots minus the other exclusions, so the residual
    # valid - released n (= unknown + suppressed) gets complementary
    # suppression: the residual must meet every owner threshold too.
    if privacy_policy is None or suppressed:
        counts["unknown_role_pairs"] = None
        sources = None
    residual = counts["valid_time_pairs"] - sum(c["n"] for c in cells)
    if cells and suppressed and (
            residual < privacy_policy["min_pairs"]
            or min(len(residual_roots), len(residual_replies)) < privacy_policy["min_actors"]
            or len(residual_projects) < privacy_policy["min_projects"]):
        cells = []
    result = stats_contract.stat_result("partial", scope, {
        "coverage": counts, "role_sources": sources,
        "valid_time_share": stats_contract.ratio(counts["valid_time_pairs"], counts["roots"], "roots"),
        "role_cells": cells,
        "role_cells_reason": ("owner_policy_required" if privacy_policy is None else
                              "small_cell" if suppressed else None),
        "privacy_policy": privacy_policy,
        "definitions": {
            "cohort": "root posting time in [since,until); replies through as_of",
            "latency": "first stored full thread reply posting time minus root posting time",
            "multiple_roles": "one role-set pair per root, no weighting or duplication",
            "care_team": "fresh complete roster, exact actor ID, acquired no later than post",
            "coverage": "unplaceable roots included separately; incomplete sources excluded"},
        "notes": ["Posting time is not care action time or clinical completion.",
                  "No observed reply does not mean no care or no response.",
                  "History completeness is not verified; first observed reply may not be first actual reply.",
                  "Do not use for individual performance evaluation; no automatic export."]})
    result["scope"].pop("project_id")
    result["scope"]["project_filter_applied"] = scope["project_id"] is not None
    return result

"""患者ロールアップの依頼に、現在の返信関係の証拠だけを結び付ける。"""
import json

from self_identity import normalize_sender_id


# Only current Loop relation evidence may qualify a request reply.
# This remains a read annotation, never a request status transition.
_REPLY_STAGE = {k: i for i, k in enumerate(
    ("ack", "intent", "progress", "answer", "done", "cancel"))}


def _match_request_replies(db, project_id, req_thread, requests, messages, now, *, cfg=None):
    """Annotate uniquely matched requests with current Loop relation evidence, and mark unevaluable replies."""
    from request_loops import effective_loop_states, latest_policy
    import semantic_jev as jev

    kinds = {"acknowledges": "ack", "progress_report": "progress",
             "answers_question": "answer", "completion_report": "done",
             "cancellation_report": "cancel"}
    counts = {}
    for row in requests:
        if not isinstance(row.get("ctx"), str):
            continue
        key = (row["mid"], row["ctx"])
        counts[key] = counts.get(key, 0) + 1
    wanted = {(row["mid"], row["ctx"]) for row, _root, _ts, sender in req_thread
              if isinstance(row.get("ctx"), str) and sender is not None
              and counts[(row["mid"], row["ctx"])] == 1}
    candidates = {}
    policy = latest_policy(db)
    sources = [] if not wanted else db.execute(
        "SELECT artifact_id,project_id,message_id,content,meta FROM artifacts a "
        "WHERE kind='loop_candidate' AND project_id=? AND EXISTS ("
        "SELECT 1 FROM json_each(?) requested WHERE "
        "a.message_id=json_extract(requested.value,'$[0]') AND "
        "CASE WHEN json_valid(a.content) THEN json_extract(a.content,'$.description') END="
        "json_extract(requested.value,'$[1]'))", (project_id, json.dumps(sorted(wanted)))).fetchall()
    source_mids = {source["artifact_id"]: source["message_id"] for source in sources}
    for loop in effective_loop_states(db, sources, policy=policy,
                                     relation_limit=None, eligible_only=True):
        key = (source_mids[loop["artifact_id"]], loop["description"])
        candidates.setdefault(key, []).append(loop)
    by_id = {m["message_id"]: m for m in messages}
    threads = {}
    for m in messages:
        threads.setdefault(m["parent_id"] or m["message_id"], []).append(m)
    for row, root, ts, sender in req_thread:
        if not isinstance(row.get("ctx"), str):
            continue
        key = (row["mid"], row["ctx"])
        matched = candidates.get(key, [])
        # A post the request itself replies to is structurally prior: it cannot
        # be an answer to the request even when the request's own date is unknown.
        ancestors = set()
        node = by_id.get(row["mid"])
        steps = 0
        while node is not None and steps < len(messages):
            parent = node["parent_id"] if not isinstance(node, dict) else node.get("parent_id")
            if not parent:
                break
            ancestors.add(parent)
            node = by_id.get(parent)
            steps += 1
        # Later posts by someone else in the thread: the replies a relation evaluation must cover.
        # An undated request cannot be ordered against thread replies: a dated
        # reply may answer it, so the reply evaluation is unknown rather than
        # a false "no reply recorded".
        # An undated thread post cannot be ordered against the request either:
        # it may answer the request, so it makes the evaluation unknown rather
        # than being silently ignored (記録が見つからない≠対応がなかった).
        later = {m["message_id"] for m in threads.get(root, ())
                 if m["message_id"] != row["mid"] and m["message_id"] not in ancestors
                 and m["body_state"] != "deleted"
                 and (m["posted_at_ts"] is None
                      or 0 < ts < m["posted_at_ts"] <= now
                      or (not ts and m["posted_at_ts"] is not None and m["posted_at_ts"] <= now))
                 and (sender is None or normalize_sender_id(m["sender_id"]) != sender)}
        if sender is None or counts[key] != 1 or len(matched) != 1:
            if later:  # replies exist but none could be matched to this request
                row["reply_evaluation"] = "unavailable"
                row["reply_evaluation_unavailable"] = len(later)
            continue
        seen = []
        reply_events = []
        # Only a current, valid, conclusive relation evaluation covers a
        # trigger: unclear, stale or invalid evidence leaves the reply
        # unevaluated. `unrelated` evaluations are hidden from
        # relation_events; request_loops exposes their current trigger ids
        # on the candidate so no per-request query is needed.
        evaluated = set(matched[0].get("unrelated_trigger_ids") or ())
        for event in matched[0]["relation_events"]:
            relation = event.get("relation")
            kind = kinds.get(relation) if isinstance(relation, str) else None
            trigger = by_id.get(event.get("trigger_message_id"))
            confidence = jev.finite_value(event.get("confidence"))
            if (event.get("stale") or relation == "unclear" or not trigger
                    or type(event.get("loop_artifact_id")) is not int
                    or event["loop_artifact_id"] != matched[0]["artifact_id"]
                    or not isinstance(event.get("trigger_revision"), str)
                    or not event["trigger_revision"]
                    or confidence is None or not 0 <= confidence <= 1
                    or not isinstance(event.get("reported_relation"), str)
                    or event["reported_relation"] not in jev.LOOP_RELATION_OPTIONS
                    or event["reported_relation"] != relation
                    or trigger["body_state"] not in (None, "full")
                    or (trigger["parent_id"] or trigger["message_id"]) != root):
                continue
            evaluated.add(event.get("trigger_message_id"))
            if not kind:
                continue
            other = normalize_sender_id(trigger["sender_id"])
            at = trigger["posted_at_ts"]
            if other is not None and other != sender and at is not None and 0 < ts < at <= now:
                seen.append((at, kind))
                reply_events.append({"message_id": trigger["message_id"],
                                     "revision": event["trigger_revision"],
                                     "loop_artifact_id": event["loop_artifact_id"],
                                     "posted_at": trigger["posted_at"],
                                     "posted_at_ts": at, "relation": relation,
                                     "reply_state": kind})
        if seen:
            reply_events.sort(key=lambda event: (event["posted_at_ts"], event["message_id"], event["relation"]))
            times = {}
            for event in reply_events:
                times[event["posted_at_ts"]] = times.get(event["posted_at_ts"], 0) + 1
            for event in reply_events:
                event["same_time_unordered"] = times[event["posted_at_ts"]] > 1
            row["reply_events"] = reply_events
            row["reply_state"] = max((kind for _, kind in seen), key=_REPLY_STAGE.get)
            if {kind for _, kind in seen} >= {"done", "cancel"}:
                row["reply_conflict"] = True
        elif later - evaluated:
            # not yet evaluated, rejected or stale: unknown, not "no reply"
            row["reply_evaluation"] = "unavailable"
            row["reply_evaluation_unavailable"] = len(later - evaluated)

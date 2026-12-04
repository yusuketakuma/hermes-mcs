"""Request replies require current, request-specific relation evidence."""
import extract_llm_runner
import extract_llm_source_contract
import extract_llm_store
import json
import sqlite3
import time

import pytest

import rollup
import rollup_request_replies
import rollup_builder
import semantic_policy
import semantic_store
import semantic_loops
from semantic_testkit import _cfg, _message, _pending_fact, _seeded


def seed_loop_replies(store):
    """Explicit synthetic request relations; no real inference or external access."""
    import hashlib
    from mcs_queries import current_extraction_blobs, decode_current_extractions
    from inference_version import CURRENT_VERSION, VERSION_KEY

    policy = hashlib.sha256(b"synthetic-request-relations").hexdigest()
    store.artifact_add("semantic_policy", policy)
    projects = list(store.db.execute("SELECT DISTINCT project_id FROM messages"))
    mapping = {"ack": "acknowledges", "intent": "acknowledges", "progress": "progress_report",
               "answer": "answers_question", "done": "completion_report", "cancel": "cancellation_report"}
    for project in projects:
        pid = project[0]
        messages = list(store.db.execute("SELECT * FROM messages WHERE project_id=?", (pid,)))
        blobs = current_extraction_blobs(store.db, pid)
        for source in messages:
            root = source["parent_id"] or source["message_id"]
            bundle = semantic_store.thread_bundle(store.db, pid, root)
            if not bundle:
                continue
            meta = {VERSION_KEY: CURRENT_VERSION, "fingerprint": bundle["source_fingerprint"], "policy_fingerprint": policy}
            member = next(m for m in bundle["members"] if m["message_id"] == source["message_id"])
            body = member["body_original"]
            v1, lm, _, _ = decode_current_extractions(blobs.get(source["message_id"], {}))
            requests = [*v1.get("requests", []), *lm.get("requests", [])]
            for index, request in enumerate(requests):
                action = request.get("action", request.get("ctx"))
                if not isinstance(action, str) or not body:
                    continue
                evidence = {"evidence_id": "synthetic", "message_id": source["message_id"],
                            "revision_id": source["content_hash"], "start_codepoint": 0,
                            "end_codepoint": len(body), "quote": body}
                candidate = {"description": action, "origin": {"message_id": source["message_id"],
                             "revision": source["content_hash"], "evidence_refs": ["synthetic"],
                             "evidence": evidence}, "state": "PROPOSED", "root_id": root,
                             "project_id": pid, "loop_id": f"synthetic-{source['message_id']}-{index}"}
                existing = store.db.execute(
                    "SELECT artifact_id FROM artifacts WHERE kind='loop_candidate' "
                    "AND project_id=? AND message_id=? AND content=? AND meta=? LIMIT 1",
                    (pid, source["message_id"], json.dumps(candidate), json.dumps(meta, ensure_ascii=False))).fetchone()
                aid = existing[0] if existing else store.artifact_add(
                    "loop_candidate", json.dumps(candidate), project_id=pid,
                    message_id=source["message_id"], meta=meta)
                for trigger in messages:
                    if (trigger["parent_id"] or trigger["message_id"]) != root:
                        continue
                    _, _, llm, _ = decode_current_extractions(blobs.get(trigger["message_id"], {}))
                    content = llm if isinstance(llm, dict) else json.loads(llm) if llm else {}
                    kind = (content.get("reply") or {}).get("kind")
                    relation = mapping.get(kind) if isinstance(kind, str) else None
                    if not relation:
                        continue
                    event = {"loop_artifact_id": aid, "loop_origin_id": source["message_id"],
                             "origin_revision": source["content_hash"],
                             "trigger_message_id": trigger["message_id"],
                             "trigger_revision": trigger["content_hash"], "relation": relation,
                             "reported_relation": relation, "confidence": .9}
                    store.artifact_add("loop_event", json.dumps(event), project_id=pid,
                                       message_id=trigger["message_id"], meta=meta)


def _setup(tmp_path, relation="completion_report", *, extra=(), times=None):
    db = _seeded(tmp_path)
    if extra:
        db.save_messages([_message(mid, parent=1, body=f"合成返信{mid}") for mid in extra], project_id=1)
    db.db.execute("UPDATE messages SET sender_id=message_id,posted_at_ts=100+message_id")
    for mid, at in (times or {}).items():
        db.db.execute("UPDATE messages SET posted_at_ts=? WHERE message_id=?", (at, mid))
    bundle = semantic_store.thread_bundle(db.db, 1, 1)
    config, _ = semantic_policy.semantic_config(_cfg())
    policy = semantic_policy.policy_fingerprint(config)
    db.artifact_add("semantic_policy", policy)
    facts = _pending_fact(bundle["members"][0])
    semantic_loops.update_loops(db, 1, bundle, {1: facts}, None, config, time.monotonic() + 30)
    candidate = db.artifacts("loop_candidate", message_id=1)[-1]
    event = {"loop_artifact_id": candidate["artifact_id"], "loop_origin_id": 1,
             "origin_revision": bundle["members"][0]["revision"],
             "trigger_message_id": 2, "trigger_revision": bundle["members"][1]["revision"],
             "relation": relation, "reported_relation": relation, "confidence": .9}
    meta = {"fingerprint": bundle["source_fingerprint"], "policy_fingerprint": policy}
    row = {"mid": 1, "ctx": facts[0]["statement"]}
    return db, event, meta, row


@pytest.mark.parametrize("fault", [None, "no_event", "stale", "same_sender", "unknown_sender",
                                 "future", "other_request", "duplicate", "other_patient", "policy",
                                 "invalid_confidence", "deleted", "unrelated", "mismatched_relation"])
def test_only_current_relation_to_unique_request_counts(tmp_path, fault):
    db, event, meta, row = _setup(tmp_path)
    try:
        if fault == "stale":
            event["trigger_revision"] = "old"
        if fault == "policy":
            meta["policy_fingerprint"] = "old-policy"
        if fault == "invalid_confidence":
            event["confidence"] = True
        if fault == "mismatched_relation":
            event["reported_relation"] = "acknowledges"
        if fault == "unrelated":
            event["relation"] = event["reported_relation"] = "unrelated"
        if fault == "other_patient":
            db.ensure_patient(2)
            db.save_messages([_message(3, pid=2, body="架空の別患者返信")], project_id=2)
            event["trigger_message_id"] = 3
            event["trigger_revision"] = db.db.execute(
                "SELECT content_hash FROM messages WHERE message_id=3").fetchone()[0]
        if fault != "no_event":
            db.artifact_add("loop_event", json.dumps(event), project_id=2 if fault == "other_patient" else 1,
                            message_id=3 if fault == "other_patient" else 2, meta=meta)
        if fault == "other_request":
            row["ctx"] = "架空の別依頼"
        messages = list(db.db.execute("SELECT * FROM messages WHERE project_id=1"))
        if fault in ("same_sender", "unknown_sender", "deleted"):
            messages = [dict(m) for m in messages]
            trigger = next(m for m in messages if m["message_id"] == 2)
            if fault == "deleted":
                trigger["body_state"] = "deleted"
            else:
                trigger["sender_id"] = 1 if fault == "same_sender" else None
        requests = [row, {"mid": 1, "ctx": "架空の別件"}]
        if fault == "duplicate":
            requests.append(dict(row))
        before = db.db.total_changes
        rollup_request_replies._match_request_replies(db.db, 1, [(r, 1, 101, 1) for r in requests],
                                      requests, messages, 101.5 if fault == "future" else 1000)
        assert row.get("reply_state") == ("done" if fault is None else None)
        if fault is None:
            [reply] = row["reply_events"]
            assert reply["message_id"] == 2 and reply["revision"] == event["trigger_revision"]
            assert reply["loop_artifact_id"] == event["loop_artifact_id"]
            assert reply["relation"] == "completion_report" and reply["reply_state"] == "done"
            assert reply["posted_at_ts"] == 102 and reply["same_time_unordered"] is False
        else:
            assert "reply_events" not in row
        assert "reply_state" not in requests[1]
        assert db.db.total_changes == before
    finally:
        db.close()


@pytest.mark.parametrize("fault", ["unclear", "stale", "invalid_confidence",
                                    "mismatched_relation", "unrelated_stale"])
def test_inconclusive_or_invalid_reply_evidence_is_unavailable(tmp_path, fault):
    db, event, meta, row = _setup(tmp_path)
    try:
        if fault == "unclear":
            event["relation"] = event["reported_relation"] = "unclear"
        elif fault == "stale":
            event["trigger_revision"] = "old"
        elif fault == "invalid_confidence":
            event["confidence"] = True
        elif fault == "mismatched_relation":
            event["reported_relation"] = "acknowledges"
        elif fault == "unrelated_stale":
            event["relation"] = event["reported_relation"] = "unrelated"
            event["trigger_revision"] = "old"
        db.artifact_add("loop_event", json.dumps(event), project_id=1, message_id=2, meta=meta)
        messages = list(db.db.execute("SELECT * FROM messages WHERE project_id=1"))
        rollup_request_replies._match_request_replies(db.db, 1, [(row, 1, 101, 1)], [row], messages, 1000)
        assert row.get("reply_evaluation") == "unavailable"
        assert row["reply_evaluation_unavailable"] == 1
        assert "reply_state" not in row and "reply_events" not in row
    finally:
        db.close()


def test_reply_events_keep_all_accepted_sources_and_do_not_order_equal_times(tmp_path):
    db, event, meta, row = _setup(tmp_path, extra=(3, 4, 5), times={3: 103, 4: 103, 5: 104})
    try:
        revisions = {m["message_id"]: m["content_hash"] for m in db.db.execute(
            "SELECT message_id,content_hash FROM messages WHERE project_id=1")}
        for mid, relation in ((5, "completion_report"), (4, "progress_report"),
                              (3, "cancellation_report"), (2, "acknowledges")):
            db.artifact_add("loop_event", json.dumps({**event, "trigger_message_id": mid,
                "trigger_revision": revisions[mid], "relation": relation,
                "reported_relation": relation}), project_id=1, message_id=mid, meta=meta)
        messages = list(db.db.execute("SELECT * FROM messages WHERE project_id=1"))
        before = db.db.total_changes
        rollup_request_replies._match_request_replies(db.db, 1, [(row, 1, 101, 1)], [row], messages, 1000)
        events = row["reply_events"]
        assert [item["message_id"] for item in events] == [2, 3, 4, 5]
        assert [item["reply_state"] for item in events] == ["ack", "cancel", "progress", "done"]
        assert [item["same_time_unordered"] for item in events] == [False, True, True, False]
        assert [item["revision"] for item in events] == [revisions[mid] for mid in (2, 3, 4, 5)]
        assert all(item["loop_artifact_id"] == event["loop_artifact_id"] for item in events)
        assert row["reply_state"] == "cancel"  # legacy highest-stage view
        assert row["reply_conflict"] is True  # cancellation does not prove or erase later completion
        assert db.db.total_changes == before
    finally:
        db.close()


def test_paged_rollup_preserves_cross_page_same_time_loop_relations(tmp_path):
    from inference_version import CURRENT_VERSION, VERSION_KEY
    import extract_llm

    db, event, meta, row = _setup(tmp_path, extra=(3, 4), times={3: 103, 4: 103})
    try:
        revisions = {m['message_id']: m['content_hash'] for m in db.db.execute(
            'SELECT message_id,content_hash FROM messages WHERE project_id=1')}
        db.artifact_add('extract_llm', json.dumps({'requests': [{'to': '合成担当', 'action': row['ctx']}]}),
                        project_id=1, message_id=1, meta={VERSION_KEY: CURRENT_VERSION,
                        'hash': revisions[1], 'extract_version': extract_llm.EXTRACT_VERSION})
        for mid, relation in ((3, 'cancellation_report'), (4, 'completion_report')):
            db.artifact_add('loop_event', json.dumps({**event, 'trigger_message_id': mid,
                'trigger_revision': revisions[mid], 'relation': relation, 'reported_relation': relation}),
                project_id=1, message_id=mid, meta=meta)
        # These independent source rows place the request and replies on
        # opposite sides of the 64-row page boundary.
        db.save_messages([_message(mid, body=f'無関係な完全合成投稿{mid}') for mid in range(10, 80)], project_id=1)
        db.db.execute('UPDATE messages SET posted_at_ts=102 WHERE message_id BETWEEN 10 AND 79')
        db.db.commit()
        result = rollup.build_rollup(db.db, 1, request_limit=None)
        [request] = [item for item in result['recent_requests'] if item['mid'] == 1]
        assert request['reply_state'] == 'cancel' and request['reply_conflict'] is True
        assert [item['message_id'] for item in request['reply_events']] == [3, 4]
        assert [item['reply_state'] for item in request['reply_events']] == ['cancel', 'done']
        assert all(item['same_time_unordered'] for item in request['reply_events'])
    finally:
        db.close()


def test_legacy_reply_kind_cannot_answer_multiple_requests_without_relations(tmp_path, monkeypatch):
    import extract_llm
    from inference_dependency_loss import source_binding

    db = _seeded(tmp_path)
    try:
        db.save_messages([
            _message(1, body="本人の架空依頼Aと架空依頼Bの確認をお願いします。"),
            _message(2, parent=1, body="両方の確認が完了しました。"),
        ], project_id=1)
        db.db.execute("UPDATE messages SET sender_id=message_id,posted_at_ts=100+message_id")
        db.db.commit()  # _replace_current owns its writer transaction.
        monkeypatch.setattr(extract_llm.writer_lock, "updater_state", lambda: (False, 1))
        monkeypatch.setattr(extract_llm, "_WRITER_STATE", (False, 1))
        monkeypatch.setattr(extract_llm_runner, '_WRITER_STATE', extract_llm._WRITER_STATE)
        monkeypatch.setattr(extract_llm_source_contract, '_WRITER_STATE', extract_llm._WRITER_STATE)
        monkeypatch.setattr(extract_llm, "_rerender_cards", lambda *args, **kwargs: None)
        monkeypatch.setattr(extract_llm_store, '_rerender_cards', extract_llm._rerender_cards)
        for mid, document in ((1, {"requests": [
                {"action": "架空依頼A", "evidence": "架空依頼A"},
                {"action": "架空依頼B", "evidence": "架空依頼B"}]}),
                (2, {"reply": {"kind": "done"}})):
            row = dict(db.db.execute("SELECT * FROM messages WHERE message_id=?", (mid,)).fetchone())
            row["_source_binding"] = source_binding(db.db, 1, mid)
            assert extract_llm._replace_current(db, row, json.dumps(document))
        result = rollup.build_rollup(db.db, 1)
        assert len(result["recent_requests"]) == 2
        assert {row["ctx"] for row in result["recent_requests"]} == {"架空依頼A", "架空依頼B"}
        assert all("reply_state" not in row for row in result["recent_requests"])
        assert all("reply_events" not in row for row in result["recent_requests"])
    finally:
        db.close()


def test_cached_request_refresh_failure_is_not_replaced_with_empty_requests(tmp_path, monkeypatch):
    db = _seeded(tmp_path)
    try:
        cached = {"recent_requests": [{"mid": 1, "ctx": "架空依頼", "reply_state": "done"}]}

        def unreadable(*_args, **_kwargs):
            raise sqlite3.OperationalError("synthetic unreadable source")

        monkeypatch.setattr(rollup, "build_rollup", unreadable)
        with pytest.raises(sqlite3.OperationalError, match="synthetic unreadable source"):
            rollup.current_cached_refs(db.db, 1, cached,
                                       {"period_check_version": rollup_builder.PERIOD_CHECK_VERSION - 1})
        assert cached["recent_requests"][0]["ctx"] == "架空依頼"
    finally:
        db.close()


def test_request_matching_batches_only_current_requested_candidates(tmp_path, monkeypatch):
    import request_loops

    db, event, meta, _original = _setup(tmp_path)
    try:
        template_row = db.db.execute("SELECT * FROM artifacts WHERE kind='loop_candidate'").fetchone()
        template = json.loads(template_row["content"])
        wanted_ids = []
        for index in range(12):
            description = f"架空の対象依頼{index}"
            aid = db.artifact_add("loop_candidate", json.dumps({**template, "description": description}),
                                  project_id=1, message_id=1, meta=meta)
            wanted_ids.append(aid)
            db.artifact_add("loop_event", json.dumps({**event, "loop_artifact_id": aid}),
                            project_id=1, message_id=2, meta=meta)
        messages = list(db.db.execute("SELECT * FROM messages WHERE project_id=1"))

        def match():
            rows = [{"mid": 1, "ctx": f"架空の対象依頼{i}"} for i in range(12)]
            rollup_request_replies._match_request_replies(db.db, 1, [(row, 1, 101, 1) for row in rows],
                                          rows, messages, 1000)
            return rows

        before = match()
        assert all(row.get("reply_state") == "done" for row in before)
        for index in range(120):
            unrelated = db.artifact_add("loop_candidate", json.dumps({**template, "description": f"無関係な架空依頼{index}"}),
                                        project_id=1, message_id=1, meta=meta)
            db.artifact_add("loop_event", json.dumps({**event, "loop_artifact_id": unrelated}),
                            project_id=1, message_id=2, meta=meta)
            db.artifact_add("loop_candidate", json.dumps({**template, "description": f"架空の対象依頼{index % 12}"}),
                            project_id=1, message_id=1, meta={**meta, "fingerprint": "old"})
        evaluated = []
        actual = request_loops._effective_loop_state

        def observe(conn, source, *args, **kwargs):
            evaluated.append(source["artifact_id"])
            return actual(conn, source, *args, **kwargs)

        monkeypatch.setattr(request_loops, "_effective_loop_state", observe)
        trace = []
        db.db.set_trace_callback(trace.append)
        assert match() == before
        db.db.set_trace_callback(None)
        assert len(evaluated) == len(wanted_ids)
        assert set(evaluated) == set(wanted_ids)
        assert sum("FROM artifacts" in sql and "'loop_event'" in sql for sql in trace) == 1
        assert sum("FROM messages WHERE project_id=" in sql and "content_hash" in sql
                   and " root " in sql for sql in trace) == 1
    finally:
        db.close()


def test_origin_only_relations_do_not_answer_two_distinct_requests(tmp_path):
    db, event, meta, first = _setup(tmp_path)
    try:
        source = db.db.execute("SELECT * FROM artifacts WHERE kind='loop_candidate'").fetchone()
        second = {"mid": 1, "ctx": "架空の別の依頼"}
        template = json.loads(source["content"])
        db.artifact_add("loop_candidate", json.dumps({**template, "description": second["ctx"]}),
                        project_id=1, message_id=1, meta=meta)
        legacy = dict(event)
        legacy.pop("loop_artifact_id")
        db.artifact_add("loop_event", json.dumps(legacy), project_id=1, message_id=2, meta=meta)
        messages = list(db.db.execute("SELECT * FROM messages WHERE project_id=1"))
        requests = [first, second]

        def match():
            rollup_request_replies._match_request_replies(db.db, 1, [(row, 1, 101, 1) for row in requests],
                                          requests, messages, 1000)

        match()
        assert all("reply_state" not in row for row in requests)
        db.artifact_add("loop_event", json.dumps(event), project_id=1, message_id=2, meta=meta)
        match()
        assert first["reply_state"] == "done"
        assert "reply_state" not in second
    finally:
        db.close()

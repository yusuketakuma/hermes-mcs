#!/usr/bin/env python3
"""Publish-time materialization of the patient read model into immutable snapshots.

Every row is the output of the same function a live read would run on that
exact snapshot, so no computation semantics are reimplemented here. This
module lives outside core/ because it composes feature-layer readers; core's
snapshot preparation receives it as an injected callable.
"""
import sqlite3
from contextlib import suppress
from time import monotonic


def materialize_read_model(dst: sqlite3.Connection, deadline: float | None) -> None:
    """Precompute the immutable snapshot's per-patient read-model rows.

    Every row is the output of the same function a live read would run on this
    exact snapshot; the coverage rows are keyed by the settings fingerprint.
    Missing rows (deadline or per-patient failure) fall back to live reads
    when one patient is opened; the patient list shows them as not counted. A catastrophic failure drops both tables rather than publishing
    partial state under a false key, but never fails the publish itself."""
    import json

    try:
        import rollup_builder
        import patient_context_refresh
        import patient_context_view
        from notify_render import patient_heading
        from notify_card_identity import project_identity
        from mcs_util import load_config
    except BaseException:
        return
    dst.row_factory = sqlite3.Row
    try:
        cfg = load_config()
    except BaseException:
        cfg = None
    fingerprint = None
    if isinstance(cfg, dict):
        from mcs_util import coverage_cfg_fingerprint
        fingerprint = coverage_cfg_fingerprint(cfg)
    try:
        with dst:
            dst.execute("DROP TABLE IF EXISTS patient_request_rollup")
            dst.execute("DROP TABLE IF EXISTS patient_inference_coverage")
            dst.execute("DROP TABLE IF EXISTS patient_replies")
            dst.execute("DROP TABLE IF EXISTS patient_reply_counts")
            dst.execute("DROP TABLE IF EXISTS patient_list_identity")
            dst.execute("CREATE TABLE patient_request_rollup("
                        "project_id INTEGER PRIMARY KEY,payload TEXT NOT NULL)")
            dst.execute("CREATE TABLE patient_inference_coverage("
                        "project_id INTEGER NOT NULL,cfg_fingerprint TEXT NOT NULL,payload TEXT NOT NULL,"
                        "PRIMARY KEY(project_id,cfg_fingerprint))")
            dst.execute("CREATE TABLE patient_replies("
                        "project_id INTEGER PRIMARY KEY,payload TEXT NOT NULL)")
            dst.execute("CREATE TABLE patient_reply_counts("
                        "project_id INTEGER PRIMARY KEY,requests INTEGER NOT NULL,"
                        "not_found INTEGER NOT NULL,unknown INTEGER NOT NULL,valid_until REAL NOT NULL)")
            dst.execute("CREATE TABLE patient_list_identity("
                        "project_id INTEGER PRIMARY KEY,heading TEXT NOT NULL,"
                        "is_group INTEGER NOT NULL,group_name TEXT NOT NULL)")
        # Latest activity first, as the patient list opens: a deadline leaves the rows it shows last unbuilt.
        rows = dst.execute(
            "SELECT p.project_id,(SELECT max(m.posted_at_ts) FROM messages m WHERE m.project_id=p.project_id) "
            "AS latest FROM patients p ORDER BY latest IS NULL,latest DESC,p.project_id").fetchall()
        for row in rows:
            if deadline is not None and monotonic() >= deadline:
                break
            pid = row["project_id"]
            try:
                roll = rollup_builder.build_request_rollup(dst, pid, cfg=cfg, deadline=deadline)
                payload = json.dumps(roll, ensure_ascii=False, sort_keys=True)
            except (sqlite3.Error, ValueError, TypeError, KeyError, RecursionError, OverflowError):
                roll = payload = None
            if payload is not None:
                with dst:
                    dst.execute("INSERT OR REPLACE INTO patient_request_rollup(project_id,payload) "
                                "VALUES(?,?)", (pid, payload))
            try:
                # The replies view derives from the same request rollup: reuse the one
                # computation instead of scanning this patient's messages twice.
                replies_obj = (patient_context_view._replies_view(dst, pid, roll) if roll is not None
                               else patient_context_view.replies(dst, pid))
                replies = json.dumps(replies_obj, ensure_ascii=False, sort_keys=True)
            except (sqlite3.Error, ValueError, TypeError, KeyError, RecursionError, OverflowError):
                replies = None
            if replies is not None:
                with dst:
                    dst.execute("INSERT OR REPLACE INTO patient_replies(project_id,payload) "
                                "VALUES(?,?)", (pid, replies))
                try:
                    waiting = patient_context_view._open_requests(json.loads(replies))
                    with dst:
                        dst.execute("INSERT OR REPLACE INTO patient_reply_counts("
                                    "project_id,requests,not_found,unknown,valid_until) VALUES(?,?,?,?,?)",
                                    (pid, len(json.loads(replies)["items"]),
                                     len(waiting["unanswered"]), len(waiting["reply_unknown"]),
                                     replies_obj["valid_until"]))
                except (sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
                    pass
            try:
                identity = project_identity(dst, pid) or {"group": False, "group_name": ""}
                heading = patient_heading(dst, pid)
            except (sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
                heading = None
            if heading is not None:
                with dst:
                    dst.execute("INSERT OR REPLACE INTO patient_list_identity("
                                "project_id,heading,is_group,group_name) VALUES(?,?,?,?)",
                                (pid, heading, 1 if identity["group"] else 0, identity["group_name"] or ""))
            if fingerprint is not None:
                try:
                    coverage = json.dumps(patient_context_refresh.inference_coverage(dst, pid, cfg),
                                          ensure_ascii=False, sort_keys=True)
                except (sqlite3.Error, ValueError, TypeError, KeyError, RecursionError, OverflowError):
                    coverage = None
                if coverage is not None:
                    with dst:
                        dst.execute("INSERT OR REPLACE INTO patient_inference_coverage("
                                    "project_id,cfg_fingerprint,payload) VALUES(?,?,?)",
                                    (pid, fingerprint, coverage))
    except BaseException:
        with suppress(BaseException):
            with dst:
                dst.execute("DROP TABLE IF EXISTS patient_request_rollup")
                dst.execute("DROP TABLE IF EXISTS patient_inference_coverage")
                dst.execute("DROP TABLE IF EXISTS patient_replies")
                dst.execute("DROP TABLE IF EXISTS patient_reply_counts")
                dst.execute("DROP TABLE IF EXISTS patient_list_identity")


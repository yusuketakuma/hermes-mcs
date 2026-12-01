"""MCS snapshot 閲覧の status・operations ビュー（取得状態・ジョブ・添付状態の集計）。"""
import json

from mcs_queries import incomplete_reply_roots
from karte_summary_queries import karte_summary_bound
from mcs_util import loads_dict, payload_hash

REASONS = frozenset({
    "schema_error", "network_error", "http_error", "session_expired", "no_token",
    "forbidden", "bad_snapshot_ts", "mark_result_unknown", "bootstrap_error", "response_too_large",
    "pages_exceeded", "unread_capped", "thread_incomplete", "replies_missing",
    "parent_body_incomplete",
    "download_failed", "download_too_large", "download_empty", "disk_full",
    "url_not_allowed", "db_write_failed",
    "deadline_exceeded", "fs_OSError", "fs_PermissionError", "fs_FileNotFoundError",
    "OperationalError", "IntegrityError", "DatabaseError",
})


def _reason(value):
    return value if value in REASONS else "not_recorded" if not value else "other_error"


def status(view, pid, limit, cursor):
    from ledger_jobs import job_reason_class, job_reason_code

    reason_column = ("reason_code" if any(
        col[1] == "reason_code" for col in view.db.execute(
            "PRAGMA table_info(fetch_jobs)")) else "NULL")
    sql = """SELECT project_id AS _key,project_id,fetch_state,fetch_reason,
      last_complete_fetch AS last_successful_unread_fetch,last_seen,
      coverage_ts,history_floor,history_target,history_page FROM patients WHERE 1=1"""
    params = []
    if pid is not None:
        sql += " AND project_id=?"
        params.append(pid)
    page = view._page(sql, params, ["project_id"], ["status", pid], limit, cursor)
    from ledger_audit import guard_status
    page["ledger_guards"] = guard_status(view.db)
    for row in page["items"]:
        pid = row["project_id"]
        row["fetch_reason"] = _reason(row["fetch_reason"])
        from mcs_queries import paused
        row["semantic_paused"] = paused(view.db, pid)
        floor = row["history_floor"]
        row["history_record"] = "natural_end_recorded" if floor == -1 else \
            "cutoff_recorded" if floor and floor > 0 else "no_completion_record"
        row["gapless_verified"] = False
        row["exact_missing_ranges"] = None
        row["karte_summary_at"], row["karte_summary_empty"] = \
            karte_summary_state(view, pid)
        row["messages"] = dict(view.db.execute("""
          SELECT count(*) AS stored,min(posted_at_ts) AS earliest,max(posted_at_ts) AS latest,
            count(CASE WHEN body_state IS NOT 'full' THEN 1 END) AS incomplete_bodies,
            min(CASE WHEN body_state IS NOT 'full' THEN posted_at_ts END) AS incomplete_body_first,
            max(CASE WHEN body_state IS NOT 'full' THEN posted_at_ts END) AS incomplete_body_last
          FROM messages WHERE project_id=?
        """, (pid,)).fetchone())
        row["incomplete_reply_roots"] = incomplete_reply_roots(
            view.db, pid)
        row["jobs"] = [dict(r) for r in view.db.execute("""
          SELECT kind,state,count(*) AS count,max(attempts) AS max_attempts,min(next_try) AS next_try
          FROM fetch_jobs WHERE project_id=? GROUP BY kind,state
        """, (pid,))]
        job_reasons = {}
        for kind, state, code, count in view.db.execute(f"""
          SELECT kind,state,{reason_column},COUNT(*) FROM fetch_jobs
          WHERE project_id=? GROUP BY kind,state,{reason_column}
        """, (pid,)):
            counts = job_reasons.setdefault((kind, state), {})
            code = job_reason_code(code) or "not_recorded"
            counts[code] = counts.get(code, 0) + count
        row["known_gaps"] = []
        for job in row["jobs"]:
            counts = job_reasons[(job["kind"], job["state"])]
            job["reason"] = next(iter(counts)) if len(counts) == 1 else "multiple"
            job["reason_codes"] = counts
            job["reason_classes"] = {}
            for code, count in counts.items():
                reason_class = job_reason_class(code)
                job["reason_classes"][reason_class] = (
                    job["reason_classes"].get(reason_class, 0) + count)
                if job["state"] == "failed":
                    row["known_gaps"].append({
                        "kind": job["kind"], "reason": code,
                        "reason_class": reason_class, "count": count,
                        "status": "verification_failed"})
        row["attachment_states"] = [dict(r) for r in view.db.execute("""
          SELECT a.state,count(*) AS count FROM attachments a JOIN messages m USING(message_id)
          WHERE m.project_id=? GROUP BY a.state
        """, (pid,))]
        reasons = {}
        for reason, count in view.db.execute("""
          SELECT a.error,count(*) FROM attachments a JOIN messages m USING(message_id)
          WHERE m.project_id=? AND a.state!='downloaded' GROUP BY a.error
        """, (pid,)):
            code = _reason(reason)
            reasons[code] = reasons.get(code, 0) + count
        row["attachment_failure_reasons"] = reasons
        row["history_jobs"] = []
        for job in view.db.execute("SELECT payload,state FROM fetch_jobs WHERE project_id=? AND kind='history'", (pid,)):
            payload = loads_dict(job["payload"]) or {}
            row["history_jobs"].append({"state": job["state"], **{
                key: payload.get(key) if type(payload.get(key)) is int else None
                for key in ("since", "page", "pages")}})
    return page


def karte_summary_state(view, pid):
    """(fetched_at, empty) of the newest 連携サマリー artifact, (None, None) when never fetched.

    A summary bound to another karte_id than the patient's current one is not fetched.
    The comment itself never leaves the artifact."""
    patient = view.db.execute("SELECT * FROM patients WHERE project_id=?", (pid,)).fetchone()
    karte_id = patient["karte_id"] if patient and "karte_id" in patient.keys() else None
    row = view.db.execute(
        "SELECT content,meta FROM artifacts WHERE kind='karte_summary' "
        "AND project_id=? "
        "ORDER BY artifact_id DESC LIMIT 1", (pid,)).fetchone()
    if not row:
        return None, None
    content, meta = loads_dict(row["content"]), loads_dict(row["meta"])
    if content is None or not karte_summary_bound(meta, karte_id):
        return None, None
    at = meta.get("fetched_at")
    empty = content.get("empty")
    return (at if type(at) in (int, float) else None,
            empty if isinstance(empty, bool) else None)


def operations(view, pid, limit, cursor):
    from mcs_queries import paused
    from semantic_runtime import attempt_limit
    page = view._page(
        "SELECT j.job_id AS _key,j.job_id,j.kind,j.state,j.attempts,j.next_try,j.payload "
        "FROM fetch_jobs j WHERE j.project_id=? AND j.kind IN ('semantic','history')",
        [pid], ["j.job_id"], ["operations", pid], limit, cursor)
    for row in page["items"]:
        raw = row.pop("payload")
        try:
            payload = json.loads(raw or "{}")
            if not isinstance(payload, dict):
                raise ValueError("bad_payload")
            row["payload_hash"] = payload_hash(payload)
            if row["kind"] == "semantic":
                row["attempt_limit"] = attempt_limit(payload)
        except (ValueError, TypeError, UnicodeError, RecursionError):
            row["payload_hash"] = None
        row["payload_valid"] = row["payload_hash"] is not None
    return {**page, "semantic_paused": paused(view.db, pid)}

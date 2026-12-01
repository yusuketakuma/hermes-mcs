"""fetch_jobs の再試行単位（追加・延期・失敗・理由コード）を借りた台帳接続で扱う。"""
import json
import re
import time

import initial_import_state
from ledger_capture import TERMINAL_BODY_STATES
from mcs_util import RETRY_LATER_4XX, loads_dict


JOB_REASON_CODES = frozenset({
    "invalid_payload", "schema_error", "fetch_error", "network_error",
    "worker_error", "worker_timeout", "deadline_exceeded", "session_expired",
    "replies_missing", "window_stalled", "waiting_replies",
})


def job_reason_code(value: object) -> str | None:
    """Recognized acquisition reason, without raw exception text."""
    if isinstance(value, str) and (
            value in JOB_REASON_CODES or re.fullmatch(r"http_[45][0-9]{2}", value)):
        return value
    return None


def job_reason_class(value: object) -> str:
    """Classify availability without claiming an absent clinical action."""
    code = job_reason_code(value)
    if code is None:
        return "unknown"
    if code in ("schema_error", "invalid_payload"):
        return "structural"
    if code in ("replies_missing", "window_stalled"):
        return "incomplete"
    if code == "session_expired":
        return "authentication"
    if code == "waiting_replies":
        return "deferred"
    if code.startswith("http_") and int(code[5:]) < 500 \
            and int(code[5:]) not in RETRY_LATER_4XX:
        return "unavailable"
    return "transient"


class LedgerJobsMixin:
    def _reply_job_unread(self, m) -> bool:
        """An open reply job flagged {"unread": true} (stage_thread_read
        acknowledged the reply before it was stored)."""
        row = self.db.execute(
            "SELECT payload FROM fetch_jobs WHERE kind='reply' "
            "AND project_id=? AND message_id=? AND state != 'done'",
            (m.project_id, m.message_id)).fetchone()
        return bool(row) and (loads_dict(row["payload"] or "{}")
                              or {}).get("unread") is True

    def _retire_reply_job(self, m, now: float):
        """A terminal body landing in the ledger retires any queued reply
        job for it — same commit as the save, so a burnt-out or pending
        job can never outlive the body it exists to fetch (Oracle F05).
        Non-terminal replies are NOT enqueued here — the walk's merge and
        the reply-job drain own that decision."""
        if m.body_state in TERMINAL_BODY_STATES:
            self._retire_reply_job_id(m.project_id, m.message_id, now)

    def _retire_reply_job_id(self, project_id, message_id, now: float):
        """Close any open reply job for one message (no commit; the caller's save owns it)."""
        self.db.execute(
            "UPDATE fetch_jobs SET state='done',reason_code=NULL,updated_at=? "
            "WHERE kind='reply' AND project_id=? AND message_id=? AND state != 'done'",
            (now, project_id, message_id))

    # ---------- fetch jobs (durable retry units) ----------

    def job_add_tx(self, kind: str, project_id: int, message_id: int = 0,
                    parent_id: int | None = None, payload: dict | None = None,
                    next_try: float = 0, reset_pending: bool = False,
                    revive_failed: bool = True):
        """job_add's INSERT ... ON CONFLICT without the commit — for callers
        holding `with self.db` (e.g. the archive-transition reservation).
        reset_pending=True also replaces a pending row's payload/cursor —
        reserved for transition events where the queued walk no longer
        covers what the new transition demands (Oracle F02).
        revive_failed=False leaves a burnt-out (failed) row alone."""
        now = time.time()
        kept = [] if reset_pending else ["'pending'"]
        if not revive_failed:
            kept.append("'failed'")
        where = (f"WHERE fetch_jobs.state NOT IN ({','.join(kept)})"
                 if kept else "")
        return self.db.execute(f"""
          INSERT INTO fetch_jobs(kind,project_id,message_id,
            parent_id,payload,state,next_try,created_at,updated_at)
          VALUES(?,?,?,?,?,'pending',?,?,?)
          ON CONFLICT(kind,project_id,message_id) DO UPDATE SET
            state='pending',payload=excluded.payload,attempts=0,reason_code=NULL,
            next_try=excluded.next_try,updated_at=excluded.updated_at
          {where}
        """, (kind, project_id, message_id, parent_id,
              json.dumps(payload or {}), next_try or now, now, now))

    def job_add(self, kind: str, project_id: int, message_id: int = 0,
                parent_id: int | None = None, payload: dict | None = None,
                next_try: float = 0, revive_failed: bool = True) -> int | None:
        # a done/failed job for the same key must be REVIVED by a new
        # request — plain INSERT OR IGNORE would silently drop re-import
        # requests forever. An in-flight job keeps its progress.
        # revive_failed=False is for periodic re-discovery (not a request).
        cur = self.job_add_tx(kind, project_id, message_id, parent_id,
                               payload, next_try,
                               revive_failed=revive_failed)
        self.db.commit()
        if cur.rowcount < 1:  # kept an in-flight row; lastrowid is stale here
            return None
        return self.db.execute(
            "SELECT job_id FROM fetch_jobs WHERE kind=? AND project_id=?"
            " AND message_id=?", (kind, project_id, message_id)).fetchone()[0]

    def job_set_flag(self, kind: str, project_id: int, message_id: int,
                     key: str) -> None:
        """Set payload[key]=true on a pending job — job_add keeps a
        pending row's payload, so a flag must be merged in separately."""
        row = self.job_pending(kind, project_id, message_id)
        if row is None:
            return
        pl = loads_dict(row["payload"] or "{}")
        if pl is None or pl.get(key) is True:
            return
        pl[key] = True
        self.db.execute("UPDATE fetch_jobs SET payload=? WHERE job_id=?",
                        (json.dumps(pl), row["job_id"]))
        self.db.commit()

    def _commit_job_update(self, job_id):
        try:
            row = self.db.execute("SELECT project_id,kind FROM fetch_jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is not None and row["kind"] in ("history", "reply", "thread"):
                try:
                    initial_import_state.refresh_capture_tx(self, row[0], time.time())
                except ValueError as exc:
                    if str(exc) != "initial_import_invalid":
                        raise
                    self.db.execute("UPDATE fetch_jobs SET state='failed',reason_code='schema_error' WHERE job_id=?",
                                    (job_id,))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def job_done(self, job_id: int):
        self.db.execute(
            "UPDATE fetch_jobs SET state='done',reason_code=NULL,updated_at=? WHERE job_id=?",
            (time.time(), job_id))
        self._commit_job_update(job_id)

    def job_defer(self, job_id: int, retry_in: float,
                  payload: dict | None = None, *, reason_code: str | None = None,
                  reset_attempts: bool = False):
        """Reschedule WITHOUT consuming an attempt — used for progress
        checkpoints and waiting on sub-jobs, not failures."""
        if reason_code is not None and job_reason_code(reason_code) is None:
            raise ValueError("invalid_job_reason")
        if reset_attempts:
            # a rotating job's budget is per pass, not per lifetime
            self.db.execute("UPDATE fetch_jobs SET attempts=0 WHERE job_id=?",
                            (job_id,))
        if payload is not None:
            self.db.execute(
                "UPDATE fetch_jobs SET payload=?,next_try=?,updated_at=?,reason_code=? "
                "WHERE job_id=?",
                (json.dumps(payload), time.time() + retry_in,
                 time.time(), reason_code, job_id))
        else:
            self.db.execute(
                "UPDATE fetch_jobs SET next_try=?,updated_at=?,reason_code=? "
                "WHERE job_id=?", (time.time() + retry_in,
                                  time.time(), reason_code, job_id))
        self._commit_job_update(job_id)

    def job_retry(self, job_id: int, retry_in: float = 300,
                  max_attempts: int = 8, *, payload: dict | None = None,
                  reason_code: str | None = None, fail_fast: bool = True):
        if reason_code is not None and job_reason_code(reason_code) is None:
            raise ValueError("invalid_job_reason")
        if payload is not None:
            self.db.execute(
                "UPDATE fetch_jobs SET payload=? WHERE job_id=?",
                (json.dumps(payload), job_id))
        self.db.execute(
            "UPDATE fetch_jobs SET attempts=attempts+1,next_try=?,updated_at=?,reason_code=? "
            "WHERE job_id=?", (time.time() + retry_in, time.time(), reason_code, job_id))
        # permanent classes (4xx except 429, schema/payload mismatch) cannot
        # heal by retrying: fail on the first attempt, like attachment_failed
        # fail_fast=False keeps a rotating job (reconcile) on the plain
        # attempt budget while still recording the code in this commit
        permanent = fail_fast and job_reason_class(reason_code) in (
            "unavailable", "structural")
        self.db.execute(
            "UPDATE fetch_jobs SET state='failed' "
            "WHERE job_id=? AND (attempts>=? OR ?)",
            (job_id, max_attempts, permanent))
        self._commit_job_update(job_id)

    def job_fail(self, job_id: int, *, reason_code: str | None = None):
        if reason_code is not None and job_reason_code(reason_code) is None:
            raise ValueError("invalid_job_reason")
        self.db.execute(
            "UPDATE fetch_jobs SET state='failed',updated_at=?,reason_code=? WHERE job_id=?",
            (time.time(), reason_code, job_id))
        self._commit_job_update(job_id)

    def history_jobs_due(self) -> list:
        """All due history jobs, least-recently-touched first. Every
        defer/retry bumps updated_at, so a job that was just worked moves
        to the back — a repeatedly incomplete patient cannot starve the
        rest of the queue (Oracle F8). A history_head with no coverage lag
        (nothing stored past verified coverage) is a re-certification the
        backfill re-queues every tick — it goes behind every job that can
        close a real gap."""
        return self.db.execute("""
          SELECT * FROM fetch_jobs j
          WHERE kind IN ('history','history_head')
            AND state='pending' AND next_try <= ?
          ORDER BY j.job_id IS NOT (
            SELECT h.job_id FROM fetch_jobs h
            WHERE h.kind='history_head' AND h.state='pending' AND h.next_try <= ?1
              AND h.message_id>0
              AND json_extract(CASE WHEN json_valid(h.payload) THEN h.payload END,'$.page')=1
            ORDER BY h.created_at DESC,h.job_id DESC LIMIT 1
          ), kind='history_head' AND message_id=0 AND
            COALESCE((SELECT MAX(posted_at_ts) FROM messages m
                      WHERE m.project_id=j.project_id),0)
            <= COALESCE((SELECT coverage_ts FROM patients p
                         WHERE p.project_id=j.project_id),0),
            updated_at, job_id
        """, (time.time(),)).fetchall()

    def history_job(self, project_id: int) -> dict | None:
        return self.job_pending("history", project_id)

    def job_state(self, kind: str, project_id: int,
                  message_id: int = 0) -> str | None:
        row = self.db.execute(
            "SELECT state FROM fetch_jobs WHERE kind=? AND project_id=? "
            "AND message_id=? LIMIT 1", (kind, project_id, message_id)
        ).fetchone()
        return row["state"] if row else None

    def job_payload(self, kind: str, project_id: int,
                    message_id: int = 0) -> dict | None:
        """Parsed payload of the job row in ANY state (pending/done/
        failed) — for resume rules that must inspect a failed job's
        last cursor. Malformed payloads return None."""
        r = self.db.execute(
            "SELECT payload FROM fetch_jobs WHERE kind=? AND project_id=? "
            "AND message_id=? LIMIT 1", (kind, project_id, message_id)
        ).fetchone()
        if not r:
            return None
        return loads_dict(r["payload"] or "{}")

    def job_pending(self, kind: str, project_id: int,
                    message_id: int = 0) -> dict | None:
        """Active (state='pending') job of `kind` for a patient
        (message_id=0 sentinel for patient/system-level jobs)."""
        r = self.db.execute("""
          SELECT * FROM fetch_jobs
          WHERE kind=? AND project_id=? AND message_id=? AND state='pending'
          ORDER BY job_id DESC LIMIT 1
        """, (kind, project_id, message_id)).fetchone()
        return dict(r) if r else None


    def pending_reply_jobs(self, project_id: int) -> int:
        """Live reply-fetch work only. 'failed' rows are terminal
        give-ups — merge revives them to 'pending' when a later walk
        re-encounters the incomplete reply, so counting them here
        would block floor certification forever on a burnt-out job."""
        r = self.db.execute("""
          SELECT COUNT(*) c FROM fetch_jobs
          WHERE kind IN ('reply','thread') AND project_id=? AND state='pending'
        """, (project_id,)).fetchone()
        return r["c"]

    def replies_without_job(self, limit: int = 50) -> list:
        """Stored non-terminal replies with NO reply fetch_job in any
        state — replies saved outside a merge (unread path, sibling
        saves) never got a retry reservation and would stay
        'snippet'/'unknown' forever. A 'done' or burnt-out 'failed'
        row counts as reconciled — only the never-queued get seeded."""
        return self.db.execute("""
          SELECT m.message_id,m.project_id,m.parent_id FROM messages m
          WHERE m.parent_id IS NOT NULL
            AND (m.body_state IS NULL
                 OR m.body_state NOT IN ('full','deleted'))
            AND NOT EXISTS(SELECT 1 FROM fetch_jobs j
              WHERE j.kind='reply' AND j.project_id=m.project_id
                AND j.message_id=m.message_id)
          LIMIT ?
        """, (limit,)).fetchall()

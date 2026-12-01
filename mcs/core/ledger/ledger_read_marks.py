"""患者とスレッドの既読化の意図・結果の記録と、スレッド既読化の候補選定を借りた台帳接続で扱う。"""
import json
import time


class LedgerReadMarksMixin:
    # ---------- read marks ----------

    def mark_read(self, project_id: int, ts: int, status: str = "unknown"):
        self.db.execute("""
          INSERT INTO read_marks(project_id,snapshot_ts,marked_at,status)
          VALUES(?,?,?,?)
          ON CONFLICT(project_id,snapshot_ts) DO UPDATE SET
            marked_at=excluded.marked_at,status=excluded.status
        """, (project_id, ts, time.time(), status))
        self.db.commit()

    def was_marked(self, project_id: int, ts: int) -> bool:
        r = self.db.execute("""
          SELECT 1 FROM read_marks
          WHERE project_id=? AND snapshot_ts=? AND status='confirmed'
        """, (project_id, ts)).fetchone()
        return r is not None

    def thread_read_candidates(self, since: float, limit: int, *, exclude_projects=()) -> list:
        """(project_id, parent_id, last_reply_id) of threads holding a
        stored reply newer than their last confirmed read — newest first.
        Only stored replies qualify: a thread is never cleared before
        its replies (and their notify intents) are in the ledger."""
        return self.db.execute("""
          SELECT m.project_id, m.parent_id, MAX(m.message_id) AS last_reply_id
          FROM messages m
          LEFT JOIN thread_read_marks t ON t.parent_id=m.parent_id
          WHERE m.parent_id IS NOT NULL AND m.first_seen>=?
            AND NOT EXISTS (SELECT 1 FROM json_each(?) excluded WHERE excluded.value=m.project_id)
            AND NOT EXISTS (SELECT 1 FROM fetch_jobs j WHERE j.kind='semantic_intake_unstored_v1'
                            AND j.project_id=m.project_id AND j.message_id=0)
            AND (t.parent_id IS NULL OR t.status!='confirmed'
                 OR m.message_id>t.last_reply_id)
          GROUP BY m.project_id, m.parent_id
          ORDER BY MAX(m.first_seen) DESC LIMIT ?
        """, (since, json.dumps(sorted(set(exclude_projects))), limit)).fetchall()

    def stored_reply_ids(self, parent_id: int, *, project_id: int | None = None) -> set:
        """Replies settled for a thread clear: full/deleted bodies, plus
        stored incomplete ones whose reply job burnt out — waiting on a
        failed job would block the thread (and a THREAD_READ_MAX slot)
        until it ages out of the window."""
        return {r[0] for r in self.db.execute("""
          SELECT m.message_id FROM messages m
          WHERE m.parent_id=? AND (? IS NULL OR m.project_id=?)
            AND (m.body_state IN ('full','deleted')
            OR EXISTS(SELECT 1 FROM fetch_jobs j WHERE j.kind='reply'
                      AND j.project_id=m.project_id
                      AND j.message_id=m.message_id AND j.state='failed'))
        """, (parent_id, project_id, project_id))}

    def mark_thread_read(self, project_id: int, parent_id: int,
                         last_reply_id: int, status: str) -> None:
        self.db.execute("""
          INSERT INTO thread_read_marks(parent_id,project_id,last_reply_id,
                                        status,marked_at)
          VALUES(?,?,?,?,?)
          ON CONFLICT(parent_id) DO UPDATE SET
            project_id=excluded.project_id,
            last_reply_id=excluded.last_reply_id,
            status=excluded.status, marked_at=excluded.marked_at
        """, (parent_id, project_id, last_reply_id, status, time.time()))
        self.db.commit()

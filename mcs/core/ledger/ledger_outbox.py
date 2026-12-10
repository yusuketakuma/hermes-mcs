"""通知 outbox の登録・取り出し・送信結果の記録を借りた台帳接続で扱う。"""
import json
import time

from mcs_util import loads_dict
from notify_outbox_contract import INTERACTIVE_KINDS


class LedgerOutboxMixin:
    def _outbox_insert(self, kind, project_id, payload, next_try=None,
                       route=None):
        """In-transaction outbox insert — caller must hold `with self.db`.
        next_try delays when the drain first picks the event up
        (scheduled digests); default is immediately."""
        now = time.time()
        # eligible kinds are marked 'interactive' at insert; the
        # interactive flag itself is evaluated at delivery time, so a
        # kill switch never strands a sealed card pipeline
        if route not in ("interactive", "text"):
            route = "interactive" if kind in INTERACTIVE_KINDS else "text"
        cur = self.db.execute("""
          INSERT INTO notify_outbox(kind,project_id,payload,state,next_try,
            route,created_at,updated_at)
          VALUES(?,?,?,'pending',?,?,?,?)
        """, (kind, project_id, json.dumps(payload, ensure_ascii=False),
              next_try if next_try is not None else now, route, now, now))
        return cur.lastrowid

    def pending_notify_message_ids(self) -> list[int]:
        """message_ids referenced by unsent notify events — their
        attachments jump the download queue so flush() can attach them."""
        from mcs_util import positive
        out = []
        for r in self.db.execute("""
          SELECT payload FROM notify_outbox
          WHERE kind='new_messages' AND state IN ('pending','failed')
            AND next_try IS NOT NULL
        """):
            p = loads_dict(r["payload"])
            ids = p.get("message_ids") if p is not None else None
            if isinstance(ids, list):
                out.extend(m for m in ids if positive(m))
        return out

    # ---------- notify outbox ----------

    def outbox_add_tx(self, kind: str, project_id: int | None,
                      payload: dict, next_try: float | None = None,
                      route: str | None = None) -> int:
        """outbox_add's INSERT without the commit — callers holding
        `with self.db` can land a notification intent in the same
        transaction as the artifacts that justify it (spec §18.3).
        next_try delays first pickup (scheduled digests)."""
        return self._outbox_insert(kind, project_id, payload, next_try,
                                   route)

    def outbox_add(self, kind: str, project_id: int | None, payload: dict,
                   next_try: float | None = None) -> int:
        rid = self.outbox_add_tx(kind, project_id, payload, next_try)
        self.db.commit()
        return rid

    def outbox_due(self, limit: int = 20, *, history_fair: bool = False,
                   arrivals_after: int | None = None, interactive_arrivals_only: bool = False) -> list:
        now = time.time()
        sql = ("SELECT event_id,kind,project_id,payload,attempts,progress,route,state,next_try "
               "FROM notify_outbox WHERE state IN ('pending','failed') AND next_try <= ? ")
        if arrivals_after is not None:
            if interactive_arrivals_only:
                sql += "AND route='interactive' "
            return self.db.execute(
                sql + "AND kind='new_messages' AND event_id>? ORDER BY event_id LIMIT ?",
                (now, arrivals_after, limit)).fetchall()
        if not history_fair or limit <= 0:
            return self.db.execute(sql + "ORDER BY event_id LIMIT ?", (now, limit)).fetchall()
        # Nothing produces patient_history any more: this split (and the
        # cancel path in notification_cancel) only drains rows older releases left.
        live_sql = sql + "AND kind!='patient_history' ORDER BY event_id LIMIT ?"
        live = self.db.execute(live_sql, (now, max(1, limit - 2))).fetchall()
        history = self.db.execute(
            sql + "AND kind='patient_history' ORDER BY event_id LIMIT ?",
            (now, limit - len(live))).fetchall()
        if len(history) + len(live) < limit:
            live = self.db.execute(live_sql, (now, limit - len(history))).fetchall()
        # A short flush must reach live work before cleaning up legacy history notices.
        return live + history

    def outbox_progress(self, event_id: int, next_chunk: int,
                        sent_ids: list, fingerprint: str,
                        sending: int | None = None):
        """Partial-send receipt: resume a multi-chunk event where it stopped
        instead of resending already-accepted chunks (Oracle B25).
        `sending` marks the chunk whose send just began but is not yet
        acknowledged — a crash inside that window leaves an uncertain
        delivery the next flush must hold, not resend (F19)."""
        self.db.execute("""
          UPDATE notify_outbox SET progress=?,updated_at=? WHERE event_id=?
        """, (json.dumps({"next": next_chunk, "sent": sent_ids,
                           "fingerprint": fingerprint,
                           "sending": sending}),
              time.time(), event_id))
        self.db.commit()

    def outbox_set_payload(self, event_id: int, payload: str):
        """Fix an event's payload before its first part is sent, so a resumed send relays it unchanged."""
        self.db.execute("UPDATE notify_outbox SET payload=?,updated_at=? WHERE event_id=?",
                        (payload, time.time(), event_id))
        self.db.commit()

    def outbox_hold(self, event_id: int, reason: str | None = None,
                    detail_code: str | None = None):
        """Quarantine an event whose partial-send receipt is unsafe;
        `reason` is a stable code recorded as progress.hold_reason.
        `detail_code` is a second fixed machine code, never message text."""
        from mcs_queries import HOLD_PROGRESS_SET
        if detail_code is not None and not (0 < len(detail_code) <= 64 and all(c in 'abcdefghijklmnopqrstuvwxyz0123456789_' for c in detail_code)):
            detail_code = None
        if reason is None:
            self.db.execute(
                "UPDATE notify_outbox SET state='failed',next_try=NULL,"
                "updated_at=? WHERE event_id=?", (time.time(), event_id))
        else:
            self.db.execute(
                "UPDATE notify_outbox SET state='failed',next_try=NULL,"
                f"{HOLD_PROGRESS_SET},updated_at=? WHERE event_id=?",
                (reason, time.time(), event_id))
            if detail_code:
                self.db.execute(
                    "UPDATE notify_outbox SET progress=json_set(progress,'$.hold_detail',?) "
                    "WHERE event_id=?", (detail_code, event_id))
        self.db.commit()

    def outbox_defer(self, event_id: int, delay: float, commit: bool = True):
        """Push a still-pending event's next pickup out by ``delay``
        seconds — no attempt consumed, state unchanged."""
        now = time.time()
        self.db.execute(
            "UPDATE notify_outbox SET next_try=?,updated_at=? "
            "WHERE event_id=?", (now + delay, now, event_id))
        if commit:
            self.db.commit()

    def outbox_suppress(self, event_id: int):
        """Terminal drop for events that must never reach Discord —
        e.g. queued before the patient was archived (Oracle F2). Unlike
        outbox_mark it consumes no attempt and leaves no retry timer."""
        self.db.execute(
            "UPDATE notify_outbox SET state='suppressed',next_try=NULL,"
            "updated_at=? WHERE event_id=?", (time.time(), event_id))
        self.db.commit()

    def outbox_mark(self, event_id: int, state: str, accepted_ref: str = "",
                    retry_in: float = 60):
        self.db.execute("""
          UPDATE notify_outbox SET state=?,attempts=attempts+1,
            next_try=?,accepted_ref=?,updated_at=? WHERE event_id=?
        """, (state, time.time() + retry_in, accepted_ref,
              time.time(), event_id))
        self.db.commit()

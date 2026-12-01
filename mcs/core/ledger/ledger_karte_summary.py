"""連携サマリーの保存・取得期限・再取得対象の選定を借りた台帳接続で扱う。"""
import hashlib
import json
import os
import sqlite3
import sys
import time
import uuid
from contextlib import suppress
from time import monotonic

from mcs_queries import karte_summary_current, karte_summary_row


# a failed 連携サマリー GET keeps its project out of the due/fill
# selection this long, so one broken karte cannot burn every tick's cap
KARTE_SUMMARY_BACKOFF_S = 6 * 3600
KARTE_SUMMARY_REFRESH_S = 24 * 3600  # deep runs refresh source summaries daily

# Karte write transactions holding a write lock past this are reported as
# karte_tx_hold events (same survey threshold as the ledger intake hold).
_TX_HOLD_REPORT_S = 5.0


class LedgerKarteSummaryMixin:
    # ---------- 連携サマリー (karte_summary artifacts) ----------

    def karte_id(self, project_id: int) -> int | None:
        r = self.db.execute(
            "SELECT karte_id FROM patients WHERE project_id=?",
            (project_id,)).fetchone()
        return r["karte_id"] if r else None


    def karte_summary_store(self, project_id: int, karte_id: int,
                            payload: dict | None) -> bool:
        """Persist a fetched 連携サマリー; False when it matches the stored one.

        payload=None is the unregistered form and is stored as
        empty=true/comment=null so 空 (fetched, nothing registered) stays
        distinct from 未取得 (never fetched). An unchanged summary (same
        sha256 and karte_id) writes no new artifact — only the newest row's
        fetched_at moves. Either way the project's due flag is cleared."""
        p = payload or {}
        user = p.get("user") or {}
        content = {
            "comment": p.get("comment"),
            "updated_at": p.get("updated_at") or "",
            "updater": {"profession": user.get("profession") or "",
                        "name": user.get("name") or ""},
            "is_editable": p.get("is_editable"),
            "empty": payload is None,
        }
        text = json.dumps(content, ensure_ascii=False, sort_keys=True)
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        now = time.time()
        row = karte_summary_row(self.db, project_id)
        unchanged = None
        if row:
            with suppress(ValueError, TypeError, RecursionError):
                meta = json.loads(row["meta"] or "{}")
                # karte_id too: readers bind the newest row to patients.karte_id
                if (isinstance(meta, dict) and meta.get("sha256") == sha
                        and meta.get("karte_id") == karte_id):
                    meta["fetched_at"] = now
                    unchanged = (json.dumps(meta, ensure_ascii=False), row["artifact_id"])
        if unchanged is not None:
            self._karte_summary_write(project_id, lambda: self.db.execute(
                "UPDATE artifacts SET meta=? WHERE artifact_id=?", unchanged), source_changed=False)
            return False
        meta = {"karte_id": karte_id, "fetched_at": now, "sha256": sha}
        self._karte_summary_write(project_id, lambda: self.artifact_add_tx(
            "karte_summary", text, project_id=project_id, meta=meta))
        return True

    def _karte_summary_write(self, project_id: int, write, *, source_changed=True) -> None:
        """Run write() and the due clear as one unit, then commit as before.

        A caller's already-open transaction is committed with it on success
        (the method has always owned that commit); on failure only this unit
        is undone through a savepoint, so the caller's earlier writes stay.

        When this method owns the transaction it first captures the
        dependency-loss footprint on a deferred read transaction — the
        patient-wide context parse runs off the writer lock. The write
        transaction then re-proves the captured read set through a fence
        digest; only a real mid-flight change falls back to capturing inside
        the write transaction as before."""
        own_tx = not self.db.in_transaction
        savepoint = f"karte_summary_{uuid.uuid4().hex}" if not own_tx else None
        if savepoint:
            self.db.execute(f"SAVEPOINT {savepoint}")    # fails before anything is written
        hold_started = capture_s = fence_fresh = None
        try:
            import inference_dependency_loss as dependency_loss
            footprint = fence = None
            if source_changed and own_tx:
                self.db.execute('BEGIN')
                try:
                    capture_started = monotonic()
                    footprint = dependency_loss.capture_current_karte_tx(self.db, project_id)
                    fence = dependency_loss.karte_capture_fence(self.db, project_id, footprint)
                    capture_s = monotonic() - capture_started
                finally:
                    if self.db.in_transaction:
                        self.db.rollback()
            if not self.db.in_transaction:
                self.db.execute('BEGIN IMMEDIATE')
                hold_started = monotonic()
            if source_changed:
                if fence is not None:
                    fence_fresh = dependency_loss.karte_capture_fresh(self.db, project_id, fence)
                    if not fence_fresh:
                        capture_started = monotonic()
                        footprint = dependency_loss.capture_current_karte_tx(self.db, project_id)
                        capture_s = monotonic() - capture_started
                elif not own_tx:
                    capture_started = monotonic()
                    footprint = dependency_loss.capture_current_karte_tx(self.db, project_id)
                    capture_s = monotonic() - capture_started
            write()
            if footprint is not None:
                dependency_loss.record_tx(self.db, footprint)
            self._clear_karte_summary_due(project_id)
            if source_changed:
                self.bump_inference_source_epoch_tx()
            self.db.commit()
        except BaseException:
            if self.db.in_transaction:                    # SQLite may already have rolled back
                self._undo_karte_summary_write(savepoint)
            raise
        finally:
            if hold_started is not None:
                held = monotonic() - hold_started
                if held >= _TX_HOLD_REPORT_S:
                    # stderr: same drain path as intake_tx_hold (survey only).
                    print(json.dumps({"event": "karte_tx_hold", "pid": os.getpid(),
                                      "ts": time.time(), "project_id": project_id,
                                      "capture_s": round(capture_s, 2) if capture_s is not None else None,
                                      "fence_fresh": fence_fresh,
                                      "hold_s": round(held, 2)}),
                          file=sys.stderr, flush=True)

    def _undo_karte_summary_write(self, savepoint) -> None:
        """Undo the unit; if that fails, drop the whole uncommitted transaction,
        and if even that fails close the connection so nothing can commit it."""
        if savepoint:
            try:
                self.db.execute(f"ROLLBACK TO {savepoint}")
                self.db.execute(f"RELEASE {savepoint}")
                return
            except sqlite3.Error:
                pass                                     # the caller's open writes are lost below
        try:
            self.db.rollback()
        except sqlite3.Error:
            self.db.close()

    def _clear_karte_summary_due(self, project_id: int):
        self.db.execute(
            "UPDATE patients SET karte_summary_due=0,"
            "karte_summary_failed_at=NULL WHERE project_id=?",
            (project_id,))

    def karte_summary_failed(self, project_id: int):
        """Record a failed 連携サマリー GET; the project sits out selection for KARTE_SUMMARY_BACKOFF_S."""
        self.db.execute(
            "UPDATE patients SET karte_summary_failed_at=? WHERE project_id=?",
            (time.time(), project_id))
        self.db.commit()

    def karte_summary_mark_due(self, project_id: int, due: bool = True):
        """Flag (or unflag) a project for a 連携サマリー GET on the next run.

        Durable: set by the save paths that stored new chat (unread root,
        reply job, self-probe import) and kept when the stage defers or
        fails a GET retryably; cleared by karte_summary_store, or by the
        stage on a non-retryable failure (the next new message re-arms
        it). The flag persists for a project whose karte_id is still
        unknown and fires once it is."""
        try:
            self.db.execute(
                "UPDATE patients SET karte_summary_due=? WHERE project_id=?",
                (1 if due else 0, project_id))
            self.db.commit()
        except Exception:
            # A failed commit leaves the implicit transaction open; the next
            # writer probe then trips transaction_open. Close it before raising.
            self.db.rollback()
            raise

    def karte_summary_due(self) -> list:
        """Projects flagged for a summary GET that have a karte_id, newest last_seen first.

        Newest first so a project that just stored chat wins the per-tick
        cap over an older carry-over."""
        return [r["project_id"] for r in self.db.execute(
            "SELECT project_id FROM patients WHERE karte_summary_due=1 "
            "AND karte_id IS NOT NULL AND COALESCE(is_archived,0)=0 "
            "AND COALESCE(karte_summary_failed_at,0)"
            "<? ORDER BY last_seen DESC, project_id",
            (time.time() - KARTE_SUMMARY_BACKOFF_S,))]

    def karte_summary_current(self, project_id: int) -> dict | None:
        """Newest stored summary using this ledger connection."""
        return karte_summary_current(self.db, project_id)

    def karte_summary_missing(self, limit: int) -> list:
        """Live projects with a karte_id and no karte_summary artifact, oldest last_seen first."""
        return [r["project_id"] for r in self.db.execute("""
            SELECT project_id FROM patients p
            WHERE karte_id IS NOT NULL AND is_archived=0
              AND COALESCE(karte_summary_failed_at,0)<? AND NOT EXISTS(
              SELECT 1 FROM artifacts a
              WHERE a.kind='karte_summary' AND a.project_id=p.project_id)
            ORDER BY last_seen, project_id LIMIT ?""",
            (time.time() - KARTE_SUMMARY_BACKOFF_S, limit))]

    def karte_summary_stale(self, limit: int) -> list:
        """Live fetched summaries due for a daily refresh, oldest successful fetch first."""
        now = time.time()
        return [r["project_id"] for r in self.db.execute("""
            SELECT p.project_id, CASE WHEN json_valid(a.meta)
                  THEN CASE WHEN json_type(a.meta,'$.fetched_at') IN ('integer','real')
                            THEN json_extract(a.meta,'$.fetched_at') END
                  END fetched_at
            FROM patients p JOIN artifacts a ON a.artifact_id=(
              SELECT MAX(s.artifact_id) FROM artifacts s
              WHERE s.kind='karte_summary' AND s.project_id=p.project_id)
            WHERE p.karte_id IS NOT NULL AND COALESCE(p.is_archived,0)=0
              AND COALESCE(p.karte_summary_failed_at,0)<?
              AND (fetched_at IS NULL OR fetched_at<=? OR fetched_at>?)
            ORDER BY CASE WHEN fetched_at BETWEEN 0 AND ? THEN fetched_at ELSE 0 END,
                     p.last_seen, p.project_id LIMIT ?""",
            (now - KARTE_SUMMARY_BACKOFF_S, now - KARTE_SUMMARY_REFRESH_S,
             now, now, limit))]

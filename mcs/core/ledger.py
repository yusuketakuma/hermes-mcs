"""SQLite ledger for MCS unread capture + history archive.

Schema v12 (reuse-oriented):
  runs          : one row per check run (kind: tick | init)
  patients      : per-project fetch state + history_floor (deepest completed
                  cutoff) + history_page (resume cursor for deep imports)
  messages      : dedup by message_id; body_html + body_text (pre-stripped,
                  for display/FTS/LLM reuse); body_state snippet|full|unknown|deleted;
                  posted_at + posted_at_ts (epoch, indexed range queries);
                  is_unread flag preserved; content_hash for edit detection
  messages_fts  : FTS5 index over body_text/sender_name (trigger-maintained)
  attachments   : file records w/ sha256+bytes+state
  artifacts     : derived data store — LLM summaries, triage, tags, exports
  notify_outbox : durable pending/in_flight/accepted/failed notify events
  read_marks    : read-acknowledgement intents + results (unknown != success)

Transactions: save_patient()/save_messages() run inside `with self.db` —
a mid-write failure rolls back the whole block.
"""
import json
import os
import sqlite3
import sys
import time
from time import monotonic
from pathlib import Path
from contextlib import contextmanager


import ledger_cloud_usage_guard
import ledger_relation_guards
import ledger_schema
import ledger_static_contract
import sql_deadline
from ledger_capture import (
    LedgerCaptureMixin,
    TERMINAL_BODY_STATES as TERMINAL_BODY_STATES,
    _ATTACH_PERMANENT as _ATTACH_PERMANENT,
    _patient_name_for_write as _patient_name_for_write,
    message_write_failure_diagnostic as message_write_failure_diagnostic,
)
from ledger_semantic_sources import (
    LedgerSemanticSourcesMixin,
    _bump_inference_epoch_tx as _bump_inference_epoch_tx,
    bump_inference_analysis_epoch_tx as bump_inference_analysis_epoch_tx,
    bump_semantic_job_state_epoch_tx as bump_semantic_job_state_epoch_tx,
)
from ledger_jobs import LedgerJobsMixin
from ledger_karte_summary import LedgerKarteSummaryMixin
from ledger_outbox import LedgerOutboxMixin
from ledger_read_marks import LedgerReadMarksMixin
import initial_import_state
from ledger_migrations import MigrationError  # noqa: F401 - retained construction exception API
from mcs_queries import iter_artifacts
from snapshots import publish_snapshot  # noqa: F401 - retained public ledger API
from writer_lock import TX_HOLD_REPORT_S as TX_HOLD_REPORT_S  # intake_tx_hold threshold; tests patch it here


SCHEMA_VERSION = 13
# overlap between a verified boundary and an archived patient's final
# head reconciliation walk
HEAD_SYNC_OVERLAP_S = 120

# WAL size a checkpoint truncates back to (bytes)
JOURNAL_SIZE_LIMIT = 64 * 1024 * 1024


class Ledger(LedgerCaptureMixin, LedgerSemanticSourcesMixin, LedgerJobsMixin,
             LedgerOutboxMixin, LedgerKarteSummaryMixin, LedgerReadMarksMixin):
    def __init__(self, path: str, *, notify_all_replies: bool = False,
                 busy_timeout_ms: int = 30000):
        self.notify_all_replies = notify_all_replies is True
        self.db = sqlite3.connect(path, timeout=busy_timeout_ms / 1000)
        try:
            os.chmod(path, 0o600)   # PHI store: never umask-loose
            self.db.row_factory = sqlite3.Row
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            tables = {r[0] for r in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            ledger_schema.preflight(self.db, tables, version=version,
                                    schema_version=SCHEMA_VERSION)
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
            # macOS fsync() leaves data in the drive cache; no-ops elsewhere.
            # Set before _init so the first schema writes/migration are covered.
            self.db.execute("PRAGMA fullfsync=ON")
            self.db.execute("PRAGMA checkpoint_fullfsync=ON")
            self._fts = ledger_schema.initialize(self.db, schema_version=SCHEMA_VERSION)
            ledger_relation_guards.install_relation_guards(self.db,
                new_database=not tables, audit=version != SCHEMA_VERSION)
            ledger_cloud_usage_guard.install_cloud_usage_guard(self.db)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            # a checkpoint truncates the -wal file back to this size; without
            # it one long reader leaves a WAL at its high-water mark forever
            self.db.execute(f"PRAGMA journal_size_limit={JOURNAL_SIZE_LIMIT}")
            for side in (path + "-wal", path + "-shm"):
                if os.path.exists(side):
                    os.chmod(side, 0o600)
        except BaseException:
            self.db.close()
            raise


    # ---------- runs ----------

    def begin_run(self, snapshot_ts: int | None, kind: str = "tick", *,
                  interrupt_reason=None) -> int:
        """Close any unfinished run as crashed, then open a new running row.

        ``interrupt_reason(run_id, started_at)`` may name what stopped an
        unfinished row; it is called before any write, so no write lock is
        held while it reads its evidence. A failure or a non-code answer
        leaves the row's error untouched (read as cause unknown)."""
        # caller holds the process lock — any 'running' row is a crashed run
        detected = time.time()
        unfinished = self.db.execute(
            "SELECT run_id,started_at FROM runs WHERE status='running'").fetchall()
        for row in unfinished:
            reason = None
            if interrupt_reason is not None:
                try:
                    reason = interrupt_reason(row[0], row[1])
                except Exception:
                    reason = None
            if not (isinstance(reason, str) and 0 < len(reason) <= 32):
                reason = None
            self.db.execute(
                "UPDATE runs SET status='crashed',finished_at=?,error=COALESCE(?,error) "
                "WHERE run_id=? AND status='running'", (detected, reason, row[0]))
        cur = self.db.execute(
            "INSERT INTO runs(started_at,snapshot_ts,status,kind) "
            "VALUES(?,?,?,?)",
            (time.time(), snapshot_ts, "running", kind))
        self.db.commit()
        return cur.lastrowid

    def finish_run(self, run_id: int, status: str, error: str = ""):
        self.db.execute(
            "UPDATE runs SET finished_at=?,status=?,error=? WHERE run_id=?",
            (time.time(), status, error[:500], run_id))
        self.db.commit()

    # ---------- patients + messages ----------

    @contextmanager
    def _intake_transaction(self, *, stage=None):
        """Identify failures after a held intent was attempted, including commit errors."""
        previous = getattr(self, '_intake_hold_touched', False)
        self._intake_hold_touched = False
        prev_stage_times = getattr(self, '_tx_stage_times', None)
        self._tx_stage_times = {}
        started = monotonic()
        try:
            with self.db:
                yield
        except Exception as exc:
            if self._intake_hold_touched:
                exc.semantic_intake_hold_write_failed = True
            raise
        finally:
            self._intake_hold_touched = previous
            stage_times, self._tx_stage_times = self._tx_stage_times, prev_stage_times
            held = monotonic() - started
            if held >= TX_HOLD_REPORT_S:
                # stderr: stdout stays clean for --json consumers; the drainer
                # captures both streams into mcs.log for the tx-hold survey.
                event = {"event": "intake_tx_hold", "pid": os.getpid(),
                         "ts": time.time(), "stage": stage,
                         "hold_s": round(held, 2)}
                if stage_times:
                    event["stages"] = {k: round(v, 2)
                                       for k, v in stage_times.items()}
                print(json.dumps(event), file=sys.stderr, flush=True)

    def _tx_stage_mark(self, name: str, started: float) -> float:
        """Accumulate time since ``started`` under a sub-stage label and
        return the new mark — attribution for the tx-hold survey."""
        now = monotonic()
        marks = getattr(self, '_tx_stage_times', None)
        if marks is not None:
            marks[name] = marks.get(name, 0.0) + (now - started)
        return now


    def is_archived(self, project_id: int) -> bool:
        r = self.db.execute(
            "SELECT is_archived a FROM patients WHERE project_id=?",
            (project_id,)).fetchone()
        return bool(r and r["a"])

    def _update_group_metadata_tx(self, p):
        """Store only a group identity that belongs to the observed group id."""
        from mcs_contract import valid_group_name, valid_id

        observed_type = getattr(p, "project_type", None)
        if observed_type != "group":
            if isinstance(observed_type, str) and observed_type.strip():
                self.db.execute(
                    "UPDATE patients SET group_id=NULL,group_name=NULL WHERE project_id=? "
                    "AND project_type='group' AND (group_id IS NOT NULL OR group_name IS NOT NULL)",
                    (p.project_id,))
            return
        id_present = getattr(p, "group_id_present", False) is True
        name_present = getattr(p, "group_name_present", False) is True
        if not (id_present or name_present):
            return
        row = self.db.execute(
            "SELECT group_id,group_name FROM patients WHERE project_id=? AND project_type='group'",
            (p.project_id,)).fetchone()
        if row is None:
            return
        old_id, old_name = row["group_id"], row["group_name"]
        group_id, name = old_id, old_name
        observed_name = valid_group_name(getattr(p, "group_name", None))
        if id_present:
            observed_id = getattr(p, "group_id", None)
            group_id = observed_id if valid_id(observed_id) else None
            if group_id is None:
                name = None
            elif group_id != old_id:
                name = observed_name if name_present else None
            elif name_present:
                name = observed_name
        elif name_present and observed_name is None:
            name = None
        if group_id != old_id or name != old_name:
            self.db.execute(
                "UPDATE patients SET group_id=?,group_name=? WHERE project_id=? "
                "AND project_type='group' AND group_id IS ? AND group_name IS ?",
                (group_id, name, p.project_id, old_id, old_name))

    def update_group_metadata(self, p):
        """Refresh existing group display metadata without changing collection state."""
        with self.db:
            self._update_group_metadata_tx(p)

    def upsert_patient_info(self, p, is_archived=None, *, notify_new=False,
                            observation_ts: int | None = None, observation_source="server"):
        """Identity fields only — for history imports; does NOT touch
        fetch_state/fetch_reason/last_complete_fetch.

        is_archived=None preserves the flag; True/False writes it inside
        the SAME upsert statement, so archive state can never be
        half-registered by a crash between two commits (Oracle F1).
        notify_new reserves a notifying history walk for a new/reappearing
        live project in that same transaction. New cohorts aggregate initial
        history; older patients retain the existing age-bound intent behavior.

        Returns (created, archive_transitioned): archive_transitioned is
        True when the row ends up archived and was not before — covers
        both a live 0 -> 1 flip and a brand-new archived registration;
        both need the atomic history_head reservation."""
        with self.db:
            self.db.execute('UPDATE patients SET project_id=project_id WHERE 0')
            return self._upsert_patient_info_tx(p, is_archived, notify_new, observation_ts, observation_source)

    def register_listed_projects(self, projects, observation_ts):
        """Reserve each newly listed live project's cohort and job in one snapshot commit.

        Returns ``(project_id, code)`` per project left unregistered: ``db_write_failed``
        for a database error, else ``patient_write_failed:`` followed by the registered
        error code or the exception type name (both codes collection_diagnostics knows)."""
        failures = []
        if not projects:
            return failures
        from mcs_util import safe_error_code
        with self.db:
            self.db.execute('UPDATE patients SET project_id=project_id WHERE 0')
            for p in projects:
                self.db.execute("SAVEPOINT listed_project")
                try:
                    self._upsert_patient_info_tx(p, False, True, observation_ts, "server")
                except Exception as error:
                    self.db.execute("ROLLBACK TO listed_project")
                    failures.append((p.project_id, "db_write_failed" if isinstance(error, sqlite3.Error)
                                     else f"patient_write_failed:{safe_error_code(error)}"))
                self.db.execute("RELEASE listed_project")
        return failures

    def _upsert_patient_info_tx(self, p, is_archived, notify_new, observation_ts, observation_source):
        flag = None if is_archived is None else int(bool(is_archived))
        now = time.time()
        row = self.db.execute(
            "SELECT is_archived a,project_type,karte_id,patient_name FROM patients WHERE project_id=?",
            (p.project_id,)).fetchone()
        prev = bool(row["a"]) if row else False
        import inference_dependency_loss as dependency_loss
        old_karte = (dependency_loss.capture_current_karte_tx(self.db, p.project_id)
            if row is not None and getattr(p, 'karte_id', None) is not None
            and row['karte_id'] != p.karte_id else None)
        # VALUES gets COALESCE(flag,0) for the NOT NULL column on
        # fresh inserts; the UPDATE side re-binds the raw flag so
        # NULL means "preserve" rather than "clear" (COALESCE against
        # excluded.is_archived would never see NULL)
        self.db.execute("""
          INSERT INTO patients(project_id,project_type,patient_name,disease,
            station_name,url,karte_id,is_archived,last_seen,created_at)
          VALUES(?,?,?,?,?,?,?,COALESCE(?,0),?,?)
          ON CONFLICT(project_id) DO UPDATE SET
            group_id=CASE WHEN patients.project_type IS NOT excluded.project_type
                          THEN NULL ELSE patients.group_id END,
            group_name=CASE WHEN patients.project_type IS NOT excluded.project_type
                            THEN NULL ELSE patients.group_name END,
            project_type=excluded.project_type,
            patient_name=excluded.patient_name,
            disease=excluded.disease,
            station_name=excluded.station_name,
            url=excluded.url,
            karte_id=COALESCE(excluded.karte_id, patients.karte_id),
            is_archived=COALESCE(?, patients.is_archived),
            last_seen=excluded.last_seen
        """, (p.project_id, p.project_type, _patient_name_for_write(p, row), p.disease,
              p.station_name, p.url, getattr(p, "karte_id", None),
              flag, now, now, flag))
        if getattr(p, "project_type", None) == "group":
            self._update_group_metadata_tx(p)
        if old_karte is not None:
            dependency_loss.record_tx(self.db, old_karte)
        if (row is None or flag is not None and bool(flag) != prev
                or row['project_type'] != p.project_type
                or getattr(p, 'karte_id', None) is not None and row['karte_id'] != p.karte_id):
            self.bump_inference_source_epoch_tx()
        if flag == 1 and not prev:
            # live -> archived transition: the final head-sync
            # reservation must be durable in the SAME commit —
            # a separate job_add could be lost to a crash, leaving a
            # floored patient that nothing re-visits (Oracle R1).
            # 'history_head' is a distinct job kind so a pending
            # deep-walk never absorbs it (R2). A pending head from a
            # PREVIOUS archive cycle must still restart at page 1 —
            # new posts arrived during reactivation (F02) — and keep
            # the deeper (smaller) since of the two reservations.
            since = self.archive_head_since(p.project_id)
            old = self.job_payload("history_head", p.project_id)
            if old and type(old.get("since")) is int:
                since = min(since, old["since"])
            self.job_add_tx("history_head", p.project_id, payload={
                "since": since, "page": 1, "trickle": True},
                reset_pending=True)
        if notify_new and flag == 0 and row is None:
            self._start_initial_import_tx(p.project_id, observation_ts, now,
                                          observation_source=observation_source)
        if notify_new and flag == 0 and prev:
            # Registration and its first notifying walk must survive together.
            self.job_add_tx("history", p.project_id, payload={
                "since": 0, "page": 1, "pages": 3, "trickle": False,
                "notify": True, "notify_source": "discovery"},
                reset_pending=prev)
        return (row is None, bool(flag) and not prev)

    def _start_initial_import_tx(self, project_id, observation_ts, now, *, observation_source="server"):
        initial_import_state.start_tx(
            self, project_id, observation_ts if observation_ts is not None else int(now), now,
            boundary_source=observation_source if observation_ts is not None else "local")
        self.job_add_tx("history", project_id, payload={
            "since": 0, "page": 1, "pages": 3, "trickle": False,
            "notify": True, "notify_source": "discovery"})

    def archive_head_since(self, project_id: int) -> int:
        """Anchor for an archived patient's final head reconciliation.
        coverage_ts is the VERIFIED upper boundary — everything at or
        below it was fetched by a completed walk. floor=-1 alone does
        NOT certify the current high watermark: a later unread-path
        store bumps the watermark past verified coverage without
        fetching the gap below (Oracle F01). No boundary (0) falls
        back to a conservative full walk."""
        return max(0, self.coverage_ts(project_id) - HEAD_SYNC_OVERLAP_S)

    def ensure_patient(self, project_id: int) -> bool:
        """Bare row so history_floor/cursor writes never no-op on an
        unknown project (e.g. cmd-queue import targets).
        Returns True when the row was newly created."""
        cur = self.db.execute("""
          INSERT OR IGNORE INTO patients(project_id,last_seen,created_at)
          VALUES(?,?,?)
        """, (project_id, time.time(), time.time()))
        self.db.commit()
        return cur.rowcount > 0

    def history_floor(self, project_id: int) -> int:
        r = self.db.execute(
            "SELECT history_floor f FROM patients WHERE project_id=?",
            (project_id,)).fetchone()
        return (r and r["f"]) or 0

    def unread_cap_cleared(self, project_id: int, oldest_id: int) -> bool:
        """An unread-capped patient may be acknowledged only when the
        history walk has certified everything the unread screen could
        not show: the server's oldest unread message is stored with a
        full (or server-deleted) body, the certified floor reaches
        at/below its posting time (or the whole timeline, -1), verified
        coverage is contiguous up to the newest stored message, all
        parent bodies in the unread time range are full or deleted, and no
        reply fetch is pending. Anything less keeps the patient
        incomplete (never acknowledged)."""
        row = self.db.execute(
            "SELECT posted_at_ts FROM messages WHERE project_id=? "
            "AND message_id=? AND body_state IN ('full','deleted')",
            (project_id, oldest_id)).fetchone()
        if row is None or type(row["posted_at_ts"]) is not int:
            return False
        floor = self.history_floor(project_id)
        if not (floor == -1 or 0 < floor <= row["posted_at_ts"]):
            return False
        wm = self.high_watermark(project_id)
        if not (wm > 0 and self.coverage_ts(project_id) >= wm):
            return False
        # History traversal may certify unknown/bodyless roots. That is not
        # enough to acknowledge the unread range; old roots outside it do not
        # block today's acknowledgement, but an unknown posting time does.
        if self.db.execute(
                "SELECT 1 FROM messages WHERE project_id=? "
                "AND COALESCE(parent_id,0)=0 "
                "AND COALESCE(body_state,'') NOT IN ('full','deleted') "
                "AND (typeof(posted_at_ts)!='integer' OR posted_at_ts>=?) "
                "LIMIT 1", (project_id, row["posted_at_ts"])).fetchone():
            return False
        # a reply whose fetch gave up ('failed' is not pending) still
        # holds only its snippet — acknowledging would hide it for good
        if self.db.execute(
                "SELECT 1 FROM messages WHERE project_id=? "
                "AND COALESCE(parent_id,0)!=0 "
                "AND COALESCE(body_state,'') NOT IN ('full','deleted') "
                "LIMIT 1", (project_id,)).fetchone():
            return False
        return self.pending_reply_jobs(project_id) == 0

    def set_history_floor(self, project_id: int, floor: int):
        # floor <= 0 means the walk reached the END of the timeline —
        # store -1 so "fully imported" stays distinguishable from
        # "never floored" (0/NULL), and -1 <= any since so all the
        # `floor <= since` skip checks behave correctly.
        # Monotonic: -1 is absorbing, and a positive floor may only
        # deepen — a shallow re-completion must never regress it (R5).
        new = -1 if floor <= 0 else floor
        self.db.execute(
            "UPDATE patients SET history_floor=? WHERE project_id=? AND "
            "(history_floor IS NULL OR history_floor=0 "
            "OR ? < history_floor)",
            (new, project_id, new))
        if new == -1:
            self.patient_fetch_completed(project_id)
        self.db.commit()

    def history_cursor(self, project_id: int) -> int:
        r = self.db.execute(
            "SELECT history_page p FROM patients WHERE project_id=?",
            (project_id,)).fetchone()
        return (r and r["p"]) or 0

    def set_history_cursor(self, project_id: int, page: int):
        self.db.execute(
            "UPDATE patients SET history_page=? WHERE project_id=?",
            (page, project_id))
        self.db.commit()

    def history_target(self, project_id: int) -> int:
        """The `since` epoch the current history_page cursor is walking
        toward — updated on each run so the view reflects the active
        deepen target (P-3)."""
        r = self.db.execute(
            "SELECT history_target t FROM patients WHERE project_id=?",
            (project_id,)).fetchone()
        return (r and r["t"]) or 0

    def set_history_target(self, project_id: int, target: int):
        self.db.execute(
            "UPDATE patients SET history_target=? WHERE project_id=?",
            (target, project_id))
        self.db.commit()

    def reset_history_cursor(self, project_id: int, target: int):
        """Create the patient row and bind target+cursor atomically."""
        now = time.time()
        with self.db:
            self.db.execute("""
              INSERT OR IGNORE INTO patients(project_id,last_seen,created_at)
              VALUES(?,?,?)
            """, (project_id, now, now))
            self.db.execute("""
              UPDATE patients SET history_target=?,history_page=1
              WHERE project_id=?
            """, (target, project_id))


    def patient_fetch_completed(self, project_id: int):
        """Stamp a fully walked history as a completed fetch.

        The unread path is the only other place that sets fetch_state='complete',
        so a patient acquired entirely by the history walk would stay 'pending'
        forever. Only a clean 'pending' row is upgraded: 'incomplete'/'failed'/
        'forbidden' keep their explicit reason and recovery path. Caller owns
        the transaction.
        """
        self.db.execute(
            "UPDATE patients SET fetch_state='complete' WHERE project_id=? "
            "AND fetch_state='pending' AND fetch_reason IS NULL",
            (project_id,))

    def patient_fetch_failed(self, project_id: int, reason: str):
        with self.db:
            # Never create a stub: it would bypass atomic initial-history registration.
            previous = self.db.execute('SELECT fetch_reason FROM patients WHERE project_id=?', (project_id,)).fetchone()
            self.db.execute("""
              UPDATE patients SET fetch_state='incomplete',fetch_reason=?,last_seen=? WHERE project_id=?
            """, (reason[:200], time.time(), project_id))
            if previous is not None and (previous[0] == 'forbidden') != (reason[:200] == 'forbidden'):
                self.bump_inference_source_epoch_tx()

    def known_patients(self) -> list:
        return self.db.execute(
            "SELECT project_id,patient_name FROM patients").fetchall()

    def frontier_patients(self) -> list:
        """Patients eligible for per-tick frontier/backfill polling —
        archived patients are excluded; they are imported once via
        durable history jobs, not re-walked every tick (Oracle Q2)."""
        return self.db.execute(
            "SELECT project_id,patient_name FROM patients "
            "WHERE is_archived=0 ORDER BY project_id").fetchall()

    def high_watermark(self, project_id: int) -> int:
        """Epoch of the newest stored message posted_at (0 if none)."""
        r = self.db.execute(
            "SELECT MAX(posted_at_ts) p FROM messages WHERE project_id=?",
            (project_id,)).fetchone()
        return int(r["p"] or 0) if r else 0

    def has_message(self, message_id: int) -> bool:
        return bool(self.db.execute(
            "SELECT 1 FROM messages WHERE message_id=?",
            (message_id,)).fetchone())

    def probe_marker(self, project_id: int) -> int | None:
        """Last `latest`-probed message id for this project — lets the
        self-probe skip an id it already fetched for but could not store
        (e.g. a reply only reachable via its thread), instead of
        re-running the bounded history fetch every tick."""
        r = self.db.execute(
            "SELECT probe_mid FROM patients WHERE project_id=?",
            (project_id,)).fetchone()
        return r["probe_mid"] if r else None

    def set_probe_marker(self, project_id: int, message_id: int):
        self.db.execute(
            "UPDATE patients SET probe_mid=? WHERE project_id=?",
            (message_id, project_id))
        self.db.commit()

    def coverage_ts(self, project_id: int) -> int:
        """Confirmed-complete history coverage watermark (epoch). Distinct
        from high_watermark: a stored newer message must never advance the
        *verified* range (Oracle B06)."""
        r = self.db.execute(
            "SELECT coverage_ts c FROM patients WHERE project_id=?",
            (project_id,)).fetchone()
        return (r and r["c"]) or 0

    def set_coverage(self, project_id: int, ts: int):
        self.db.execute(
            "UPDATE patients SET coverage_ts=MAX(COALESCE(coverage_ts,0),?) "
            "WHERE project_id=?", (ts, project_id))
        self.db.commit()

    def coverage_lag(self, project_id: int) -> int:
        """Seconds between newest stored message and confirmed coverage —
        the observability signal for unfetched gaps."""
        wm = self.high_watermark(project_id)
        return max(0, wm - self.coverage_ts(project_id))

    def message_owners(self, message_ids) -> dict:
        """Stored project_id of each given message id, whatever its body state
        or parent: saves refuse to move a message to another project."""
        ids = list(message_ids)
        owners = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            owners.update((r[0], r[1]) for r in self.db.execute(
                "SELECT message_id,project_id FROM messages WHERE message_id IN ("
                + ",".join("?" * len(chunk)) + ")", chunk))
        return owners

    # ---------- reuse queries ----------

    def search(self, fts_query: str, limit: int = 50) -> list:
        """FTS5 search over message bodies/senders. Query syntax is FTS5's
        (words, AND/OR, "phrases", prefix*). Returns message rows joined with
        patient names — ids/dates only where possible."""
        if not self._fts:
            return []
        return self.db.execute("""
          SELECT m.message_id, m.project_id, m.parent_id, m.sender_name,
                 m.posted_at, m.body_text, m.body_state,
                 p.patient_name
          FROM messages_fts f
          JOIN messages m ON m.message_id = f.rowid
          LEFT JOIN patients p ON p.project_id = m.project_id
          WHERE messages_fts MATCH ?
          ORDER BY m.posted_at_ts DESC LIMIT ?
        """, (fts_query, limit)).fetchall()

    def artifact_add_tx(self, kind: str, content: str,
                        project_id: int = None, message_id: int = None,
                        model: str = "", meta: dict | None = None) -> int:
        """artifact_add's INSERT without the commit — callers holding
        `with self.db` can commit artifacts together with the job state
        transition they belong to (spec §18.3, INV-16)."""
        cur = self.db.execute("""
          INSERT INTO artifacts(kind,project_id,message_id,content,model,
            meta,created_at) VALUES(?,?,?,?,?,?,?)
        """, (kind, project_id, message_id, content, model,
              json.dumps(meta or {}, ensure_ascii=False), time.time()))
        return cur.lastrowid

    def artifact_add(self, kind: str, content: str, project_id: int = None,
                     message_id: int = None, model: str = "",
                     meta: dict | None = None) -> int:
        rid = self.artifact_add_tx(kind, content, project_id, message_id,
                                   model, meta)
        self.db.commit()
        return rid

    def artifacts(self, kind: str, project_id: int = None,
                  message_id: int = None) -> list:
        return list(self.iter_artifacts(kind, project_id, message_id))

    def iter_artifacts(self, kind: str, project_id: int = None,
                       message_id: int = None, *, descending: bool = False):
        """Read artifact history using this ledger connection."""
        return iter_artifacts(self.db, kind, project_id, message_id,
                              descending=descending)

    def close(self):
        completed = self.__dict__.pop("_patient_context_completed", None)
        try:
            if completed is not None:
                completed.close()
        finally:
            self.__dict__.pop("_cloud_usage_tally", None)
            self.__dict__.pop("_cloud_window_tally", None)
            self.db.close()


class LedgerReader(Ledger):
    """Read-only view for sandboxed consumers (CCO in Docker).
    Opens mode=ro, runs NO migrations/DDL/DML — the original Ledger
    constructor writes on open (migration + FTS backfill), which
    breaks the read-only contract (Oracle B13). Any write attempt fails
    closed at the sqlite layer."""

    def __init__(self, path: str):
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        self.db = sqlite3.connect(uri, uri=True,
                                  timeout=30)
        try:
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA busy_timeout=30000")
            self._fts = self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='messages_fts'").fetchone() is not None
        except BaseException:
            self.db.close()
            raise


def valid_mcs_db(path: str, *, deadline: float | None = None) -> bool:
    """Validate a static recovery/publication candidate without sidecars."""
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        return False
    if deadline is not None and monotonic() >= deadline:
        return False
    uri = Path(path).resolve().as_uri() + "?mode=ro&immutable=1"
    try:
        db = sqlite3.connect(uri, uri=True)
        try:
            if deadline is not None:
                sql_deadline.stop_at(db, deadline, clock=monotonic)
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok" \
                    or not ledger_static_contract.static_contract_ok(db, schema_version=SCHEMA_VERSION):
                return False
            return deadline is None or monotonic() < deadline
        finally:
            db.close()
    except (OSError, sqlite3.DatabaseError):
        return False

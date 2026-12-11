"""既存台帳を版ごとの順序で失わずに移行する手順を所有する。"""

import re
import time

from ledger_table_ddl import (NOTIFICATION_SCHEMA, PATIENT_LIST_STATS_SCHEMA,
                              PATIENT_LIST_STATS_TRIGGERS, PATIENT_SIGNAL_STATS_SCHEMA,
                              PATIENT_SIGNAL_STATS_TRIGGERS, FOLLOWUP_ITEMS_SCHEMA, REQUEST_SCHEMA)
from mcs_queries import posted_epoch
from mcs_util import html_to_text, loads_dict


class MigrationError(RuntimeError):
    """Fail closed when an existing schema cannot be migrated losslessly."""


def _script(db, s: str):
    """Run a ;-separated DDL/DML script inside the caller's transaction
    (executescript commits implicitly — do NOT use it mid-migration)."""
    for st in s.split(";"):
        if st.strip():
            db.execute(st)


def _migrate(db, *, schema_version: int, fts: bool, fts_created: bool = False):
    """Normalize a supported pre-existing db without lossy recovery.
    The v3 backfill runs only on an upgrade (old user_version) or
    when this open created messages_fts — e.g. a DB written by a
    Python without FTS5 — since current writers fill the derived
    columns and triggers keep the index in sync."""
    def cols(t):
        return {r[1] for r in
                db.execute(f"PRAGMA table_info({t})")}
    # duplicate-key fence: preflight already ran before initialize
    # the schema version fence moves WITH the migration commit — a
    # crash must never leave "new columns, old version" behind, or an
    # old writer would keep writing a DB whose one-time backfills
    # already ran (Oracle F03)
    old_version = db.execute("PRAGMA user_version").fetchone()[0]
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    try:
        rebuilt_cards = _migrate_body(db, cols, old_version)
        if old_version < schema_version or fts_created:
            backfill_v3(db, fts=fts)
        if rebuilt_cards:
            for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall():
                name = row[0].replace('"', '""')
                if any(fk[2] == "notification_cards" for fk in db.execute(f'PRAGMA foreign_key_list("{name}")')):
                    if db.execute(f'PRAGMA foreign_key_check("{name}")').fetchone() is not None:
                        raise MigrationError("notification card foreign key violation during migration")
        db.execute(f"PRAGMA user_version={schema_version}")
        db.commit()
    except Exception:
        db.rollback()
        raise


def _migrate_body(db, cols, old_version: int):
    db.execute(PATIENT_LIST_STATS_SCHEMA)
    db.execute(PATIENT_SIGNAL_STATS_SCHEMA)
    followup_index = db.execute(
        "SELECT sql FROM sqlite_schema WHERE type='index' AND name='idx_followup_items_open'").fetchone()
    if followup_index is not None and followup_index[0] and "first_seen_at" not in followup_index[0]:
        db.execute("DROP INDEX idx_followup_items_open")
    followup_table = db.execute(
        "SELECT sql FROM sqlite_schema WHERE type='table' AND name='followup_items'").fetchone()
    needs_followup_rebuild = (
        followup_table is not None and followup_table[0]
        and ("'loop'" not in followup_table[0] or "notify_review" not in followup_table[0]))
    if needs_followup_rebuild:
        # CHECK constraints cannot be altered. Rebuild once, preserving every durable row;
        # opened_at is carried only when the pre-rebuild table already has it.
        existing = cols("followup_items")
        kept = ["item_id", "source_key", "kind", "project_id", "message_id", "signal_key", "priority",
                "first_seen_at", "last_seen_at", "closed_at"]
        if "opened_at" in existing:
            kept.append("opened_at")
        columns = ",".join(kept)
        db.execute("ALTER TABLE followup_items RENAME TO followup_items_pre_kinds")
        db.execute("DROP INDEX IF EXISTS idx_followup_items_open")
        db.execute("DROP INDEX IF EXISTS idx_followup_items_project")
        _script(db, FOLLOWUP_ITEMS_SCHEMA)
        db.execute(f"INSERT INTO followup_items({columns}) SELECT {columns} FROM followup_items_pre_kinds")
        db.execute("DROP TABLE followup_items_pre_kinds")
    else:
        _script(db, FOLLOWUP_ITEMS_SCHEMA)
    if "opened_at" not in cols("followup_items"):
        # additive: rows without it read their open time as last_seen_at (followup_items.page)
        db.execute("ALTER TABLE followup_items ADD COLUMN opened_at REAL")
    if old_version < 11 and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='notification_render_parts'").fetchone():
        # CHECK constraints cannot be altered: rebuild the parts table so
        # 'file_group' becomes a legal part kind on existing ledgers.
        db.execute("ALTER TABLE notification_render_parts RENAME TO notification_render_parts_v10")
        db.execute("""CREATE TABLE notification_render_parts(
            delivery_id TEXT NOT NULL,
            part_id TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('card','thread','body_part',
                                              'attachment_part','file_group')),
            idx INTEGER NOT NULL,
            payload_sha256 TEXT, bytes INTEGER, name TEXT, attachment_id INTEGER,
            state TEXT NOT NULL DEFAULT 'pending'
              CHECK(state IN ('pending','delivered','not_sent','unknown','held')),
            remote_id TEXT, error_code TEXT, attempt_id TEXT,
            updated_at REAL,
            PRIMARY KEY(delivery_id, part_id))""")
        db.execute("""INSERT INTO notification_render_parts
            (delivery_id,part_id,kind,idx,payload_sha256,bytes,name,attachment_id,
             state,remote_id,error_code,attempt_id,updated_at)
            SELECT delivery_id,part_id,kind,idx,payload_sha256,bytes,name,attachment_id,
                   state,remote_id,error_code,attempt_id,updated_at
            FROM notification_render_parts_v10""")
        db.execute("DROP TABLE notification_render_parts_v10")
    if "initial_import" not in cols("patients"):
        db.execute("ALTER TABLE patients ADD COLUMN initial_import TEXT")
    db.execute("""
          CREATE TABLE IF NOT EXISTS message_revisions(
            message_id INTEGER NOT NULL, seq INTEGER NOT NULL,
            content_hash TEXT NOT NULL, prev_content_hash TEXT,
            body_state TEXT NOT NULL, observed_at REAL NOT NULL,
            PRIMARY KEY(message_id,seq))
        """)
    if "reason_code" not in cols("fetch_jobs"):
        db.execute("ALTER TABLE fetch_jobs ADD COLUMN reason_code TEXT")
    db.execute("""
          CREATE TABLE IF NOT EXISTS message_metadata(
            message_id INTEGER NOT NULL REFERENCES messages(message_id),
            source TEXT NOT NULL CHECK(source IN ('capture','shadow')),
            content TEXT NOT NULL, checked_at REAL NOT NULL,
            last_error TEXT,
            PRIMARY KEY(message_id,source))
        """)
    db.execute("""
          CREATE TABLE IF NOT EXISTS message_reaction_actors(
            message_id INTEGER NOT NULL, actor_id INTEGER NOT NULL,
            reaction_type TEXT NOT NULL, profession TEXT,
            observed_at REAL NOT NULL,
            PRIMARY KEY(message_id,actor_id,reaction_type))
        """)
    actor_cols = {r[1] for r in db.execute(
        "PRAGMA table_info(message_reaction_actors)")}
    for col in ("actor_name", "organization", "removed_at"):
        if col not in actor_cols:   # additive within the current schema
            kind = "REAL" if col == "removed_at" else "TEXT"
            db.execute(
                f"ALTER TABLE message_reaction_actors ADD COLUMN {col} {kind}")
    # per-thread read acknowledgement: a reply's unread state lives
    # on its thread, not on the project flag the unread stage clears
    db.execute("""
          CREATE TABLE IF NOT EXISTS daily_closings(
            closing_id INTEGER PRIMARY KEY AUTOINCREMENT,
            close_date TEXT NOT NULL,
            version INTEGER NOT NULL,
            actor TEXT NOT NULL,
            command_id TEXT NOT NULL UNIQUE,
            input_hash TEXT NOT NULL,
            counts_json TEXT NOT NULL,
            unconfirmed_json TEXT NOT NULL,
            uncounted_json TEXT NOT NULL,
            at REAL NOT NULL)
        """)
    db.execute("""
          CREATE INDEX IF NOT EXISTS idx_daily_closings_date
            ON daily_closings(close_date,version)
        """)
    db.execute("""
          CREATE TABLE IF NOT EXISTS round_confirmations(
            confirmation_id INTEGER PRIMARY KEY AUTOINCREMENT,
            message_id INTEGER NOT NULL,
            project_id INTEGER NOT NULL,
            actor TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('confirmed','assigned','deferred_to_summary','external_done')),
            command_id TEXT NOT NULL UNIQUE,
            receipt_ref TEXT,
            at REAL NOT NULL,
            withdrawn_at REAL)
        """)
    db.execute("""
          CREATE INDEX IF NOT EXISTS idx_round_confirmations_message
            ON round_confirmations(message_id,at)
        """)
    db.execute("""
          CREATE TABLE IF NOT EXISTS thread_read_marks(
            parent_id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL,
            last_reply_id INTEGER NOT NULL, status TEXT NOT NULL,
            marked_at REAL NOT NULL)
        """)
    db.execute("""
          CREATE TABLE IF NOT EXISTS message_reaction_actor_fetch(
            message_id INTEGER PRIMARY KEY, complete_at REAL,
            checked_at REAL NOT NULL, last_error TEXT)
        """)
    c = cols("patients")
    adds = []
    for col, ddl in [("fetch_state",
                      "ALTER TABLE patients ADD COLUMN fetch_state TEXT DEFAULT 'pending'"),
                     ("fetch_reason",
                      "ALTER TABLE patients ADD COLUMN fetch_reason TEXT"),
                     ("last_complete_fetch",
                      "ALTER TABLE patients ADD COLUMN last_complete_fetch REAL"),
                     ("created_at",
                      "ALTER TABLE patients ADD COLUMN created_at REAL"),
                     ("coverage_ts",
                      "ALTER TABLE patients ADD COLUMN coverage_ts INTEGER"),
                     ("history_target",
                      "ALTER TABLE patients ADD COLUMN history_target INTEGER"),
                     ("karte_id",
                      "ALTER TABLE patients ADD COLUMN karte_id INTEGER"),
                     ("group_id",
                      "ALTER TABLE patients ADD COLUMN group_id INTEGER"),
                     ("group_name",
                      "ALTER TABLE patients ADD COLUMN group_name TEXT"),
                     ("karte_summary_due",
                      "ALTER TABLE patients ADD COLUMN karte_summary_due "
                          "INTEGER NOT NULL DEFAULT 0"),
                     ("karte_summary_failed_at",
                      "ALTER TABLE patients ADD COLUMN "
                          "karte_summary_failed_at REAL"),
                     ("is_archived",
                      "ALTER TABLE patients ADD COLUMN is_archived INTEGER NOT NULL DEFAULT 0")]:
        if col not in c:
            adds.append(ddl)
    if adds:
        _script(db, ";".join(adds) + ";")
    c = cols("messages")
    adds = []
    for col, ddl in [("body_state",
                      "ALTER TABLE messages ADD COLUMN body_state TEXT"),
                     ("content_hash",
                      "ALTER TABLE messages ADD COLUMN content_hash TEXT"),
                     ("updated_seen",
                      "ALTER TABLE messages ADD COLUMN updated_seen REAL")]:
        if col not in c:
            adds.append(ddl)
    if adds:
        _script(db, ";".join(adds) + ";")
    if "last_seen" in cols("messages"):
        db.execute(
          "UPDATE messages SET updated_seen=last_seen "
              "WHERE updated_seen IS NULL AND last_seen IS NOT NULL")
    # attachments: v1 PK/file_id shape != v2 attachment_id — rebuild
    if "attachment_id" not in cols("attachments"):
        _script(db, """
              ALTER TABLE attachments RENAME TO attachments_v1;
              CREATE TABLE attachments(
                attachment_id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id INTEGER, file_id TEXT, name TEXT,
                url TEXT, local_path TEXT, bytes INTEGER, sha256 TEXT,
                state TEXT DEFAULT 'pending',
                downloaded_at REAL, created_at REAL);
              INSERT INTO attachments(message_id,file_id,name,url,
                local_path,state,downloaded_at,created_at)
                SELECT message_id,file_id,name,url,downloaded_path,
                  CASE WHEN downloaded_path IS NOT NULL
                       THEN 'downloaded' ELSE 'pending' END,
                  first_seen,first_seen FROM attachments_v1;
              DROP TABLE attachments_v1;
            """)
    for col, ddl in [("attempts",
                      "ALTER TABLE attachments ADD COLUMN attempts INTEGER DEFAULT 0"),
                     ("next_try",
                      "ALTER TABLE attachments ADD COLUMN next_try REAL"),
                     ("error",
                      "ALTER TABLE attachments ADD COLUMN error TEXT")]:
        if col not in cols("attachments"):
            db.execute(ddl)
    # read_marks: v1 has surrogate id PK; v2 needs (project_id,snapshot_ts)
    if "id" in cols("read_marks"):
        _script(db, """
              ALTER TABLE read_marks RENAME TO read_marks_v1;
              CREATE TABLE read_marks(
                project_id INTEGER, snapshot_ts INTEGER, marked_at REAL,
                status TEXT DEFAULT 'unknown',
                PRIMARY KEY(project_id, snapshot_ts));
              INSERT INTO read_marks(project_id,snapshot_ts,
                marked_at,status)
                SELECT project_id,snapshot_ts,marked_at,
                  COALESCE(status,'unknown') FROM read_marks_v1;
              DROP TABLE read_marks_v1;
            """)
    elif "status" not in cols("read_marks"):
        db.execute(
          "ALTER TABLE read_marks ADD COLUMN status TEXT DEFAULT 'unknown'")
    if "history_floor" not in cols("patients"):
        db.execute(
          "ALTER TABLE patients ADD COLUMN history_floor INTEGER")
    if "history_page" not in cols("patients"):
        db.execute(
          "ALTER TABLE patients ADD COLUMN history_page INTEGER DEFAULT 0")
    if "probe_mid" not in cols("patients"):
        db.execute(
          "ALTER TABLE patients ADD COLUMN probe_mid INTEGER")
    if "progress" not in cols("notify_outbox"):
        db.execute(
          "ALTER TABLE notify_outbox ADD COLUMN progress TEXT")
    c = cols("messages")
    adds = []
    for col, ddl in [
            ("posted_at_ts",
             "ALTER TABLE messages ADD COLUMN posted_at_ts INTEGER"),
            ("is_unread",
             "ALTER TABLE messages ADD COLUMN is_unread INTEGER"),
            ("body_text",
             "ALTER TABLE messages ADD COLUMN body_text TEXT")]:
        if col not in c:
            adds.append(ddl)
    if adds:
        _script(db, ";".join(adds) + ";")
    if "notify_age_excluded" not in cols("messages"):
        db.execute("ALTER TABLE messages ADD COLUMN notify_age_excluded INTEGER")
    if "notified_at" not in cols("messages"):
        db.execute(
            "ALTER TABLE messages ADD COLUMN notified_at REAL")
    if old_version < 7:
        from mcs_util import positive
        # reconstruct the old "stored == notified" boundary precisely:
        # mark read messages (can never notify) plus every message
        # already covered by an outbox intent. Unread messages with no
        # intent stay NULL and will notify once when next observed —
        # that also recovers anything a reply-job drain stored
        # silently before the unread-only intent existed (R4).
        # Keyed on old_version, not column presence: a DB that was
        # interrupted between the ALTER and the version bump re-runs
        # this idempotent fill safely (F03). Runs AFTER the is_unread
        # column add above — older schemas may not have it yet.
        intended = set()
        for r in db.execute(
                "SELECT payload FROM notify_outbox "
                    "WHERE kind='new_messages'"):
            pl = loads_dict(r["payload"] or "{}")
            if pl is None:
                # a quarantined non-object payload must not abort the
                # whole migration (F07) — it carries no usable ids
                continue
            ids = pl.get("message_ids")
            if isinstance(ids, list):
                intended.update(i for i in ids if positive(i))
        now = time.time()
        db.execute(
            "UPDATE messages SET notified_at=? WHERE is_unread=0",
            (now,))
        if intended:
            ids = list(intended)
            # Keep every statement below the legacy SQLite 999-variable limit.
            for offset in range(0, len(ids), 900):
                batch = ids[offset:offset + 900]
                db.execute(
                    "UPDATE messages SET notified_at=? WHERE message_id IN ("
                    + ",".join("?" * len(batch)) + ")",
                    [now, *batch])
    if "kind" not in cols("runs"):
        db.execute(
          "ALTER TABLE runs ADD COLUMN kind TEXT DEFAULT 'tick'")
    _script(db, REQUEST_SCHEMA)
    # Interactive delivery uses module-SCHEMA, like mcs_requests;
    # this table does not require its own schema-version bump.
    if "route" not in cols("notify_outbox"):
        db.execute(
          "ALTER TABLE notify_outbox ADD COLUMN route TEXT NOT NULL"
              " DEFAULT 'text'")
    _script(db, NOTIFICATION_SCHEMA)
    if "remote_file_id" not in cols("notification_render_parts"):
        db.execute("ALTER TABLE notification_render_parts ADD COLUMN remote_file_id TEXT")
    if "prior_remote_id" not in cols("notification_render_parts"):
        db.execute("ALTER TABLE notification_render_parts ADD COLUMN prior_remote_id TEXT")
    # Additive transport scope: old rows and immutable spec bytes remain
    # Discord. A Slack workspace is never stored in the guild column.
    for table in ("notification_cards", "notification_renders",
                  "notification_intent_batches"):
        if "transport" not in cols(table):
            db.execute(
                f"ALTER TABLE {table} ADD COLUMN transport TEXT "
                    "NOT NULL DEFAULT 'discord'")
        column = "scope_json" if table == "notification_intent_batches" else "team_id"
        if column not in cols(table):
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
    # Card face layout: rows from before it keep layout 1 forever
    if "layout" not in cols("notification_cards"):
        db.execute(
            "ALTER TABLE notification_cards ADD COLUMN layout INTEGER "
                "NOT NULL DEFAULT 1")
    # Delivery routes are additive: rows sealed before multiple routes remain
    # on the legacy default route, and a rollback writer can ignore the column.
    for table in ("notification_cards", "notification_renders"):
        if "route_id" not in cols(table):
            db.execute(f"ALTER TABLE {table} ADD COLUMN route_id TEXT NOT NULL DEFAULT 'default'")
    rebuilt_cards = _expand_card_kinds(db)
    # Durable per-part rollup (T7): 'none' marks renders planned
    # before the part ledger existed.
    if "parts_state" not in cols("notification_renders"):
        db.execute(
            "ALTER TABLE notification_renders ADD COLUMN parts_state "
                "TEXT NOT NULL DEFAULT 'none'")
    # 📊 daily summary notices (#31) are card-less renders: the
    # outbox event they deliver, kept after gc strips spec_json
    if "intent_event_id" not in cols("notification_renders"):
        db.execute(
            "ALTER TABLE notification_renders ADD COLUMN "
                "intent_event_id INTEGER")
    # ☐/✅ 確認 toggle: a withdrawn ack stays as an audit row
    if "withdrawn_at" not in cols("notification_acknowledgements"):
        db.execute(
            "ALTER TABLE notification_acknowledgements "
                "ADD COLUMN withdrawn_at REAL")
    _install_stats_triggers(db)

    return rebuilt_cards


def _install_stats_triggers(db):
    """Install each list-stats trigger only when it is missing or its definition changed."""
    # Every open runs this; any DDL moves the schema cookie, which the snapshot
    # change marker treats as urgent, so an unchanged trigger is left alone.
    # Trigger names match without case, so a differently cased copy is replaced too.
    installed = dict(db.execute(
        "SELECT lower(name),sql FROM main.sqlite_schema WHERE type='trigger'").fetchall())
    for name, ddl in (PATIENT_LIST_STATS_TRIGGERS | PATIENT_SIGNAL_STATS_TRIGGERS).items():
        if installed.get(name) != ddl:
            db.execute(f"DROP TRIGGER IF EXISTS main.{name}")
            db.execute(ddl)


def _expand_card_kinds(db):
    """Rebuild the card parent without renaming it out from under child FKs."""
    sql = db.execute("SELECT sql FROM sqlite_schema WHERE name='notification_cards'").fetchone()[0]
    if "'patient_history'" in sql:
        return False
    if db.execute("PRAGMA foreign_keys").fetchone()[0]:
        raise MigrationError("card migration requires owner FK isolation")
    updated, count = re.subn(
        r"CHECK\s*\(\s*kind\s+IN\s*\(\s*'thread'\s*,\s*'signal'\s*,\s*'digest'\s*\)\s*\)",
        "CHECK(kind IN ('thread','signal','digest','patient_history'))", sql, flags=re.I)
    if count != 1:
        raise MigrationError("unsupported notification card constraint")
    objects = [r[0] for r in db.execute(
        "SELECT sql FROM sqlite_schema WHERE tbl_name='notification_cards' "
        "AND type IN ('index','trigger') AND sql IS NOT NULL")]
    seq = db.execute("SELECT seq FROM sqlite_sequence WHERE name='notification_cards'").fetchone()
    columns = ','.join('"' + r[1].replace('"', '""') + '"'
                       for r in db.execute("PRAGMA table_info(notification_cards)"))
    # sqlite_schema's CREATE prefix may quote the original name.
    updated = re.sub(r'(?i)^(CREATE TABLE\s+)(?:"notification_cards"|notification_cards)',
                     r'\1notification_cards_new', updated, count=1)
    db.execute(updated)
    db.execute(f"INSERT INTO notification_cards_new({columns}) SELECT {columns} FROM notification_cards")
    db.execute("DROP TABLE notification_cards")
    db.execute("ALTER TABLE notification_cards_new RENAME TO notification_cards")
    for statement in objects:
        db.execute(statement)
    if seq is not None:
        db.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='notification_cards'", (seq[0],))
    return True


def backfill_v3(db, *, fts: bool):
    """Idempotently fill derived columns for pre-v3 rows."""
    rows = db.execute(
        "SELECT message_id, posted_at, posted_at_ts, body_html,"
            " body_text IS NULL AS no_text FROM messages "
            "WHERE posted_at_ts IS NULL OR posted_at_ts=0 OR body_text IS NULL").fetchall()
    for r in rows:
        epoch = posted_epoch(r["posted_at"])
        if epoch is None and r["posted_at_ts"] is None \
                and not r["no_text"]:
            # an unparseable posted_at stays NULL — rewriting it on
            # every open only churns rows and the FTS trigger
            continue
        db.execute(
            "UPDATE messages SET posted_at_ts=CASE WHEN posted_at_ts IS NULL OR posted_at_ts=0 "
                "THEN ? ELSE posted_at_ts END,"
                " body_text=COALESCE(body_text,?) WHERE message_id=?",
            (epoch, html_to_text(r["body_html"]), r["message_id"]))
    if fts:
        db.execute("""
              INSERT INTO messages_fts(rowid, body_text, sender_name)
              SELECT message_id, body_text, sender_name FROM messages
              WHERE body_text IS NOT NULL AND message_id NOT IN
                (SELECT rowid FROM messages_fts)""")

"""台帳の親子関係ガード(g1 トリガー・監査表・再集計の記録)を所有する。"""

import sqlite3
import time
from contextlib import suppress


_GUARD_RELATIONS = (
    ("artifacts", "message_id, project_id",
     "a.message_id IS NOT NULL AND NOT EXISTS "
     "(SELECT 1 FROM messages m WHERE m.message_id=a.message_id "
     "AND (a.project_id IS NULL OR m.project_id=a.project_id))"),
    ("attachments", "message_id",
     "NOT EXISTS (SELECT 1 FROM messages m "
     "WHERE m.message_id=a.message_id)"),
)
# a shadow relation's orphan count is health evidence, not a gate: an
# open within this window of the last confirmed recount trusts it
RELATION_RECOUNT_S = 3600
_GUARD_TRIGGERS = frozenset(
    [f"g1_{table}_msg_{suffix}" for table, _, _ in _GUARD_RELATIONS
     for suffix in ("ins", "upd")]
    + [f"relation_audit_messages_{suffix}" for suffix in ("del", "upd", "replace")])


def relation_guards_current(db) -> bool:
    """True when no recorded guard decision or evidence would change.

        Read-only (WAL readers never block writers). An ``enforce`` relation
        is trusted without a recount while its triggers exist and its
        ``ledger_relation_audit`` mode still matches: the only paths that can
        orphan an enforced child (a messages DELETE, key UPDATE or replacement
        in another project) clear that row through the ``relation_audit_messages_*`` triggers. ``shadow``
        relations are recounted because ``existing_count`` is health evidence
        — at most once per RELATION_RECOUNT_S: every process opens the
        ledger, and a full orphan COUNT on each open grew with the corpus.
        A recount that confirms the evidence refreshes its timestamp.
        """
    recounted = False
    db.execute("BEGIN")
    try:
        try:
            guards = {r[0]: (r[1], r[2]) for r in db.execute(
                "SELECT relation,mode,existing_count FROM ledger_relation_guards")}
            verified = dict(db.execute(
                "SELECT relation,mode FROM ledger_relation_audit").fetchall())
        except sqlite3.OperationalError:
            return False
        triggers = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'")}
        if not _GUARD_TRIGGERS <= triggers:
            return False
        fresh = _relation_recount_fresh(db, _relation_marker(db))
        for table, _columns, condition in _GUARD_RELATIONS:
            mode, existing = guards.get(table, (None, None))
            if mode is None or verified.get(table) != mode:
                return False
            if mode == "shadow" and not fresh:
                recounted = True
                if db.execute(
                        f"SELECT COUNT(*) FROM {table} a WHERE {condition}"
                ).fetchone()[0] != existing:
                    return False
    finally:
        db.commit()
    if recounted:
        _mark_relation_recount(db)
    return True


def _relation_marker(db) -> str:
    """Cheap evidence of changes that can move a shadow count without
    clearing ledger_relation_audit: new shadow observations, and new
    parent messages at any id (which can resolve an orphan). Child deletions
    are covered only by the RELATION_RECOUNT_S bound."""
    shadow = db.execute(
        "SELECT COALESCE(SUM(shadow_count),0) FROM ledger_relation_guards"
    ).fetchone()[0]
    # MCS ids are not insertion-ordered: a backfilled parent can land
    # below MAX(message_id), so the row count moves the marker too
    newest, total = db.execute(
        "SELECT MAX(message_id), COUNT(*) FROM messages").fetchone()
    return f"{shadow}:{newest}:{total}"


def _relation_recount_fresh(db, marker: str) -> bool:
    """True when shadow evidence was confirmed within RELATION_RECOUNT_S
    and nothing in ``marker`` moved since."""
    try:
        row = db.execute(
            "SELECT counted_at,marker FROM ledger_relation_recount "
                "WHERE singleton=1").fetchone()
    except sqlite3.OperationalError:
        return False
    if row is None or row[1] != marker:
        return False
    at = row[0]
    return (isinstance(at, (int, float)) and not isinstance(at, bool)
            and 0 <= time.time() - at < RELATION_RECOUNT_S)


def _mark_relation_recount(db) -> None:
    """Record a confirmed recount (best effort: only skips future work)."""
    with suppress(sqlite3.Error):
        with db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS ledger_relation_recount("
                    "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                    "counted_at REAL NOT NULL, marker TEXT NOT NULL)")
            db.execute(
                "INSERT INTO ledger_relation_recount(singleton,counted_at,marker) "
                    "VALUES(1,?,?) ON CONFLICT(singleton) DO UPDATE SET "
                    "counted_at=excluded.counted_at,marker=excluded.marker",
                (time.time(), _relation_marker(db)))


def install_relation_guards(db, *, new_database: bool = False,
                             audit: bool = False) -> None:
    # Audit and activation share a writer lock: no unguarded write can
    # slip between the zero-count check and trigger installation.
    # Dirty relations stay shadow-only, including after observed shadow
    # violations are repaired; their counters require owner review.
    # The writer lock is taken only when the read-only check finds a
    # decision/evidence change; the recount then repeats under the lock.
    if not audit and relation_guards_current(db):
        return
    relations = _GUARD_RELATIONS
    db.execute("BEGIN IMMEDIATE")
    with db:
        db.execute("""
                CREATE TABLE IF NOT EXISTS ledger_relation_guards(
                  relation TEXT PRIMARY KEY,
                  mode TEXT NOT NULL CHECK(mode IN ('shadow','enforce')),
                  existing_count INTEGER NOT NULL,
                  shadow_count INTEGER NOT NULL DEFAULT 0)
            """)
        for table, columns, condition in relations:
            count = db.execute(
                f"SELECT COUNT(*) FROM {table} a WHERE {condition}"
            ).fetchone()[0]
            db.execute("""
                    INSERT INTO ledger_relation_guards(relation,mode,existing_count)
                    VALUES(?, ?, ?)
                    ON CONFLICT(relation) DO UPDATE SET
                      existing_count=excluded.existing_count,
                      mode=CASE WHEN ledger_relation_guards.mode='enforce'
                                     AND excluded.existing_count=0
                                     AND ledger_relation_guards.shadow_count=0
                                THEN 'enforce' ELSE 'shadow' END
                    WHERE existing_count!=excluded.existing_count
                       OR mode!=CASE WHEN mode='enforce'
                                     AND excluded.existing_count=0 AND shadow_count=0
                                     THEN 'enforce' ELSE 'shadow' END
                """, (table, "enforce" if new_database and not count else "shadow", count))
            for suffix, event in (
                    ("ins", "INSERT"), ("upd", f"UPDATE OF {columns}")):
                db.execute(f"""
                        CREATE TRIGGER IF NOT EXISTS g1_{table}_msg_{suffix}
                        BEFORE {event} ON {table}
                        WHEN {condition.replace('a.', 'NEW.')}
                        BEGIN
                          SELECT RAISE(ABORT,'g1: {table} message relation')
                          WHERE (SELECT mode FROM ledger_relation_guards
                                 WHERE relation='{table}')='enforce';
                          UPDATE ledger_relation_guards
                          SET shadow_count=shadow_count+1
                          WHERE relation='{table}' AND mode='shadow';
                        END
                    """)
        db.execute("""
                CREATE TABLE IF NOT EXISTS ledger_relation_audit(
                  relation TEXT PRIMARY KEY, mode TEXT NOT NULL)
            """)
        db.execute("DELETE FROM ledger_relation_audit")
        db.execute("""
                INSERT INTO ledger_relation_audit(relation,mode)
                SELECT relation,mode FROM ledger_relation_guards
                WHERE relation IN ('artifacts','attachments')
            """)
        # Parent-side changes can orphan children the g1 triggers already
        # admitted; they invalidate the audit so the next open recounts.
        for suffix, event, when in (
                ("del", "DELETE", "1"),
                ("upd", "UPDATE OF message_id, project_id",
                 "OLD.message_id IS NOT NEW.message_id "
                 "OR OLD.project_id IS NOT NEW.project_id")):
            db.execute(f"""
                    CREATE TRIGGER IF NOT EXISTS relation_audit_messages_{suffix}
                    AFTER {event} ON messages WHEN {when}
                    BEGIN DELETE FROM ledger_relation_audit; END
                """)
        # REPLACE skips DELETE triggers with SQLite's default settings.
        # Probe before replacement, while the previous parent still exists.
        db.execute("""
                CREATE TRIGGER IF NOT EXISTS relation_audit_messages_replace
                BEFORE INSERT ON messages
                WHEN EXISTS(SELECT 1 FROM messages
                            WHERE message_id=NEW.message_id
                              AND project_id IS NOT NEW.project_id)
                BEGIN DELETE FROM ledger_relation_audit; END
            """)
    _mark_relation_recount(db)

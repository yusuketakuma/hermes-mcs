"""静的な台帳(バックアップ・復旧候補)が満たす表・列・重複キーの契約を所有する。"""

import sqlite3


# Static recovery-DB contract, one copy for valid_mcs_db, preflight,
# ledger_audit and the bounded backup inventory. Source columns are the ones
# recovery cannot reconstruct (_migrate_body adds derived columns, not these).
STATIC_SOURCE_COLUMNS = {
    "runs": frozenset({"run_id", "started_at", "finished_at",
                       "snapshot_ts", "status", "error"}),
    "patients": frozenset({"project_id", "project_type", "patient_name",
                           "disease", "station_name", "url", "last_seen"}),
    "messages": frozenset({"message_id", "project_id", "parent_id",
                           "sender_id", "sender_name", "sender_type",
                           "profession", "organization", "posted_at",
                           "body_html", "reply_count", "first_seen"}),
}
STATIC_BASE_COLUMNS = {
    "attachments": frozenset({"attachment_id", "message_id", "file_id",
                              "name", "url", "local_path", "bytes",
                              "sha256", "state", "downloaded_at",
                              "created_at"}),
    "read_marks": frozenset({"project_id", "snapshot_ts", "marked_at"}),
    "notify_outbox": frozenset({"event_id", "kind", "project_id", "payload",
                                "state", "attempts", "next_try",
                                "accepted_ref", "created_at", "updated_at"}),
    "artifacts": frozenset({"artifact_id", "kind", "project_id", "message_id",
                            "content", "model", "meta", "created_at"}),
    "fetch_jobs": frozenset({"job_id", "kind", "project_id", "message_id",
                             "parent_id", "payload", "state", "attempts",
                             "next_try", "created_at", "updated_at"}),
    "message_metadata": frozenset({"message_id", "source", "content",
                                   "checked_at", "last_error"}),
}
# Pre-attachment_id table layout (no attachment_id column).
LEGACY_ATTACHMENT_COLUMNS = frozenset({"message_id", "file_id", "name", "url",
                                       "downloaded_path", "first_seen"})
# table: (marker column, key) — with the marker, a duplicate key is ambiguous.
KEY_FENCES = {"attachments": ("attachment_id", "message_id,file_id"),
              "read_marks": ("id", "project_id,snapshot_ts")}


def static_required_tables(version: int) -> set[str]:
    """Tables a static ledger of this schema version must have.

    Older backups may lack later tables; initialize creates them on reopen."""
    required = set(STATIC_SOURCE_COLUMNS)
    if version >= 5:
        required |= {"attachments", "notify_outbox", "read_marks",
                     "artifacts", "fetch_jobs"}
    if version >= 8:
        required.add("message_metadata")
    return required


def static_required_columns(table: str, columns: set[str], *, version: int) -> frozenset[str]:
    """Columns a present contract table needs, given the columns it has."""
    if table == "attachments" and "attachment_id" not in columns:
        return LEGACY_ATTACHMENT_COLUMNS
    required = STATIC_SOURCE_COLUMNS.get(table) or STATIC_BASE_COLUMNS[table]
    if table == "patients" and version >= 10:
        required |= {"initial_import"}
    if table == "read_marks" and "id" in columns:
        required |= {"status"}
    return required


def _key_fence_breached(db: sqlite3.Connection, table: str, columns: set[str]) -> bool:
    """True when a fenced table with its marker column has a duplicate key."""
    fence = KEY_FENCES.get(table)
    return bool(fence and fence[0] in columns and db.execute(
        f'SELECT 1 FROM "{table}" GROUP BY {fence[1]} '
        "HAVING COUNT(*) > 1 LIMIT 1").fetchone())


def static_contract_ok(db: sqlite3.Connection, *, schema_version: int) -> bool:
    """True when an open static candidate meets the recovery schema contract.

    Checks journal_mode=delete, the supported version, no interrupted
    migration, the version's required tables, each present table's columns
    and the ambiguous-key fences. SQLite errors propagate, so each caller
    keeps its own budget, connection and failure mapping."""
    if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
        return False
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if not 0 <= version <= schema_version:
        return False
    tables = {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if ({"attachments_v1", "read_marks_v1"} & tables
            or not static_required_tables(version) <= tables):
        return False
    for table in (*STATIC_SOURCE_COLUMNS, *STATIC_BASE_COLUMNS):
        if table not in tables:
            continue  # initialize creates absent tables for older backups.
        columns = {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}
        if (not static_required_columns(table, columns, version=version) <= columns
                or _key_fence_breached(db, table, columns)):
            return False
    return True

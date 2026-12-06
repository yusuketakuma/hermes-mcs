"""Project already-derived patient list rows into immutable snapshots."""
import sqlite3


def materialize_read_model(dst: sqlite3.Connection, deadline: float | None) -> None:
    """Copy current derived list rows without rescanning patient messages.

    Publish is not a derivation step: request/reply scans belong to rollup
    rebuilds or on-demand patient reads. The rows copied here are small,
    already-maintained projections, so large ledgers do not multiply the
    snapshot copy by a full per-patient message scan."""
    try:
        import patient_list_stats
        from mcs_util import load_config
    except BaseException:
        return
    dst.row_factory = sqlite3.Row
    try:
        cfg = load_config()
    except BaseException:
        cfg = None
    digest = patient_list_stats.settings_digest(cfg) if isinstance(cfg, dict) else None
    try:
        with dst:
            dst.execute("DROP TABLE IF EXISTS patient_reply_counts")
            dst.execute("CREATE TABLE patient_reply_counts("
                        "project_id INTEGER PRIMARY KEY,requests INTEGER NOT NULL,"
                        "not_found INTEGER NOT NULL,unknown INTEGER NOT NULL,valid_until REAL NOT NULL)")
            if digest is not None:
                ids = [row[0] for row in dst.execute("SELECT project_id FROM patient_list_stats")]
                rows = patient_list_stats.current_reply_rows(dst, ids, digest)
                dst.executemany(
                    "INSERT INTO patient_reply_counts(project_id,requests,not_found,unknown,valid_until) "
                    "VALUES(?,?,?,?,?)",
                    [(pid, row["requests"], row["not_found"], row["unknown"], row["valid_until"])
                     for pid, row in rows.items()])
    except sqlite3.Error:
        return

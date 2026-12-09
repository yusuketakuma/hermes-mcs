"""Share patient availability checks and borrowed read-only snapshots for patient reads."""
from contextlib import contextmanager
import sqlite3


@contextmanager
def read_snapshot(db, name, changed):
    """Hold one SAVEPOINT for reads only, failing with ``changed`` if anything was written.

    ``name`` is a fixed identifier of the calling read, never data.

    On failure the snapshot is undone; when SQLite has already unwound it (interrupt, I/O
    error) the cleanup error is dropped so the caller still sees the original failure."""
    before = db.total_changes
    db.execute(f"SAVEPOINT {name}")
    try:
        yield
        if db.total_changes != before:
            raise RuntimeError(changed)
    except BaseException:
        try:
            db.execute(f"ROLLBACK TO {name}")
            db.execute(f"RELEASE {name}")
        except sqlite3.Error:
            pass  # Preserve the original failure after an automatic rollback.
        raise
    db.execute(f"RELEASE {name}")


def patient_scope_valid(db, project_id):
    """Check patient availability without materializing unbounded source fields."""
    row = db.execute("SELECT CASE WHEN typeof(is_archived)!='integer' OR is_archived!=0 "
                     "OR typeof(fetch_state) NOT IN ('null','text') "
                     "OR typeof(fetch_reason) NOT IN ('null','text') "
                     "OR COALESCE(octet_length(fetch_state),0)>1024 "
                     "OR COALESCE(octet_length(fetch_reason),0)>1024 THEN 0 "
                     "WHEN fetch_state='forbidden' OR fetch_reason IN "
                     "('forbidden','permission_denied','access_revoked') THEN 0 ELSE 1 END "
                     "FROM patients WHERE project_id=?", (project_id,)).fetchone()
    return row is not None and row[0] == 1

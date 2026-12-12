"""派生処理の入力の変更を、本文を読まずに識別する。"""
import hashlib
import json

# Signal and medication derivation read these artifact kinds as inputs;
# bookkeeping rows (signal evaluation, cursors, rollups) are deliberately
# outside this list. Medication mapping reads only these artifacts and the
# messages they belong to. Signal detectors also read message bodies, patient
# columns such as the name, and message_metadata reactions; the fingerprint
# sees those only through message counts, revisions and the archive flag, so
# signal evaluation re-runs on its own schedule as well (mcs_signals).
SOURCE_ARTIFACT_KINDS = (
    "semantic_facts_v4",
    "canonical_projection",
    "extract_llm",
    "extract_v1",
    "self_profile_v1",
    "station_staff_v1",
    "signal_policy_v1",
)


def fingerprint(db) -> str:
    """Cheap conservative identity of the ledger inputs derive reads.

    The fingerprint contains counts, ids, revisions and hashes only — never
    message or artifact bodies. Fact writers mostly append a replacement
    artifact; the one in-place rewrite of an extraction (the intervention
    reconcile in extract.py) bumps the analysis epoch, which is included here.
    It is not a cryptographic proof over other direct rewrites of content.
    """
    artifacts = []
    for row in db.execute(
            "SELECT kind,COUNT(*),COALESCE(MAX(artifact_id),0) FROM artifacts "
            "WHERE kind IN (%s) GROUP BY kind ORDER BY kind"
            % ",".join("?" * len(SOURCE_ARTIFACT_KINDS)),
            SOURCE_ARTIFACT_KINDS):
        artifacts.append([row[0], row[1], row[2]])
    messages = db.execute(
        "SELECT COUNT(*),COALESCE(MAX(message_id),0) FROM messages").fetchone()
    revision = db.execute(
        "SELECT COALESCE(MAX(rowid),0) FROM message_revisions").fetchone()[0]
    requests = db.execute(
        "SELECT COUNT(*),COALESCE(MAX(request_id),0),COALESCE(SUM(revision),0),"
        "COALESCE(MAX(updated_at),0) FROM requests").fetchone()
    epochs = [0, 0, False, False]
    row = db.execute(
        "SELECT payload FROM fetch_jobs WHERE kind='semantic_sched' "
        "AND project_id=0 AND message_id=0").fetchone()
    if row is not None:
        try:
            payload = json.loads(row[0] or "{}")
        except (TypeError, ValueError, RecursionError):
            payload = {}
        if isinstance(payload, dict):
            epochs = [payload.get("source_epoch") if type(payload.get("source_epoch")) is int else 0,
                      payload.get("analysis_epoch") if type(payload.get("analysis_epoch")) is int else 0,
                      payload.get("source_epoch_invalid") is True,
                      payload.get("analysis_epoch_invalid") is True]
    patient_hash = hashlib.sha256()
    patient_count = 0
    for pid, archived in db.execute(
            "SELECT project_id,COALESCE(is_archived,0) FROM patients ORDER BY project_id"):
        patient_count += 1
        patient_hash.update(f"{pid}:{int(bool(archived))};".encode())
    payload = {
        "v": 1,
        "artifacts": artifacts,
        "epochs": epochs,
        "messages": [messages[0], messages[1]],
        "message_revisions": revision,
        "requests": [requests[0], requests[1], requests[2] or 0, requests[3]],
        "patients": [patient_count, patient_hash.hexdigest()],
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


_PROBE_TABLE = "mcs_derive_input_writes"
_ARTIFACT_KIND_SQL = ",".join("'%s'" % kind.replace("'", "''") for kind in SOURCE_ARTIFACT_KINDS)


def _probe_trigger(name, event, table, input_name, when=None):
    condition = f"WHEN {when}" if when else ""
    return f"""
        CREATE TEMP TRIGGER {name} AFTER {event} ON main.{table}
        {condition} BEGIN
          INSERT INTO {_PROBE_TABLE}(input) VALUES ('{input_name}');
        END"""


_PROBE_TRIGGER_SPECS = (
    ("mcs_di_artifacts_i", "INSERT", "artifacts", "artifact", f"NEW.kind IN ({_ARTIFACT_KIND_SQL})"),
    ("mcs_di_artifacts_d", "DELETE", "artifacts", "artifact", f"OLD.kind IN ({_ARTIFACT_KIND_SQL})"),
    ("mcs_di_messages_i", "INSERT", "messages", "message", None),
    ("mcs_di_messages_d", "DELETE", "messages", "message", None),
    ("mcs_di_revisions_i", "INSERT", "message_revisions", "message_revision", None),
    ("mcs_di_revisions_d", "DELETE", "message_revisions", "message_revision", None),
    ("mcs_di_requests_i", "INSERT", "requests", "request", None),
    ("mcs_di_requests_u", "UPDATE OF revision,updated_at", "requests", "request", None),
    ("mcs_di_requests_d", "DELETE", "requests", "request", None),
    ("mcs_di_patients_i", "INSERT", "patients", "patient", None),
    ("mcs_di_patients_u", "UPDATE OF is_archived", "patients", "patient", None),
    ("mcs_di_patients_d", "DELETE", "patients", "patient", None),
    ("mcs_di_sched_i", "INSERT", "fetch_jobs", "semantic_epoch",
     "NEW.kind='semantic_sched' AND NEW.project_id=0 AND NEW.message_id=0"),
    ("mcs_di_sched_u", "UPDATE OF payload", "fetch_jobs", "semantic_epoch",
     "OLD.kind='semantic_sched' AND OLD.project_id=0 AND OLD.message_id=0"),
    ("mcs_di_sched_d", "DELETE", "fetch_jobs", "semantic_epoch",
     "OLD.kind='semantic_sched' AND OLD.project_id=0 AND OLD.message_id=0"),
)
_PROBE_TRIGGERS = {name: _probe_trigger(name, event, table, input_name, when)
                   for name, event, table, input_name, when in _PROBE_TRIGGER_SPECS}


class InputWriteProbe:
    """Connection-local record of derive-input rows this run actually writes.

    SQLite temp triggers on main tables fire only for the connection that owns
    them. That separates this jobs-only run's writes from the resident workers'
    concurrent writes, which share the same global fingerprint but must not wake
    the deep derive scan by themselves.
    """

    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db.execute(f"CREATE TEMP TABLE {_PROBE_TABLE}(input TEXT)")
        try:
            for sql in _PROBE_TRIGGERS.values():
                self.db.execute(sql)
        except Exception:
            self.close()
            raise
        return self

    def wrote_input(self) -> bool:
        return self.db.execute(
            f"SELECT 1 FROM temp.{_PROBE_TABLE} LIMIT 1").fetchone() is not None

    def close(self):
        for name in _PROBE_TRIGGERS:
            self.db.execute(f"DROP TRIGGER IF EXISTS temp.{name}")
        self.db.execute(f"DROP TABLE IF EXISTS temp.{_PROBE_TABLE}")

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def input_write_probe(db):
    return InputWriteProbe(db)

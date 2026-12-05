"""患者一覧のopen signal件数をproof付きで保存・読取りする。"""
import hashlib
import json
import time

from self_identity import latest_self_profile
from signal_policy import approved_policy
from signal_store import latest_signal_states

SCHEMA_VERSION = 1
_SIGNAL_CONFIG_KEYS = (
    "med_exclude_names",
    "request_targets",
    "self_organizations",
    "self_professions",
    "self_reaction_response",
)


def settings_digest(db, cfg) -> str:
    """Canonical identity of the settings and policy inputs signal evaluation reads."""
    if not isinstance(cfg, dict):
        return "unavailable"
    signals = cfg.get("signals") if isinstance(cfg.get("signals"), dict) else {}
    config = {key: signals[key] for key in _SIGNAL_CONFIG_KEYS if key in signals}
    profile = latest_self_profile(db)
    identity = {
        "organizations": profile.get("organizations") or [],
        "professions": profile.get("professions") or [],
    }
    approved = approved_policy(db)
    policy = approved[1].get("policy") if approved is not None else None
    raw = json.dumps({"config": config, "identity": identity, "policy": policy},
                     sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                     allow_nan=False).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def write_open_counts_tx(db, cfg, complete_eval_at, now=None, latest=None) -> None:
    """Replace per-patient open-signal counts in the evaluator's transaction."""
    if complete_eval_at is None:
        return
    now = time.time() if now is None else now
    latest = latest_signal_states(db) if latest is None else latest
    counts = {}
    for state in latest.values():
        if state is not None and state["state"] == "open":
            pid = state["project_id"]
            counts[pid] = counts.get(pid, 0) + 1
    digest = settings_digest(db, cfg)
    rows = [(row[0], SCHEMA_VERSION, complete_eval_at, digest, counts.get(row[0], 0), now)
            for row in db.execute("SELECT project_id FROM patients")]
    db.execute("DELETE FROM patient_signal_stats")
    db.executemany(
        "INSERT INTO patient_signal_stats("
        "project_id,schema_version,complete_eval_at,settings_digest,open_count,built_at) "
        "VALUES(?,?,?,?,?,?)", rows)


def current_open_counts(db, cfg, complete_eval_at):
    """All valid per-patient counts, or None when any patient lacks current proof."""
    if complete_eval_at is None:
        return None
    digest = settings_digest(db, cfg)
    rows = db.execute(
        "SELECT s.project_id,s.open_count FROM patient_signal_stats s "
        "JOIN patients p ON p.project_id=s.project_id "
        "WHERE s.schema_version=? AND s.complete_eval_at=? AND s.settings_digest=?",
        (SCHEMA_VERSION, complete_eval_at, digest)).fetchall()
    patient_count = db.execute("SELECT count(*) FROM patients").fetchone()[0]
    if len(rows) != patient_count:
        return None
    return {row[0]: row[1] for row in rows}

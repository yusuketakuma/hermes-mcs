"""患者一覧のproof付き集計行を読み書きする。"""
import time

import inference_version as inference

SCHEMA_VERSION = 1


def settings_digest(cfg) -> str:
    """Canonical settings identity for the rollup inputs these counts depend on."""
    if not isinstance(cfg, dict):
        return "unavailable"
    from rollup_coverage import config_generation
    try:
        generation = config_generation(cfg)
    except ValueError:
        return "unverified"
    return generation


def write_reply_stats_tx(db, project_id, *, rollup_artifact_id, cfg, counts):
    """Replace one patient's list counts in the rollup writer's transaction."""
    db.execute(
        "INSERT OR REPLACE INTO patient_list_stats("
        "project_id,schema_version,rollup_artifact_id,settings_digest,message_count,latest_at,"
        "requests,not_found,unknown,built_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (project_id, SCHEMA_VERSION, rollup_artifact_id, settings_digest(cfg),
         counts["message_count"], counts["latest_at"],
         counts["requests"], counts["not_found"], counts["unknown"], time.time()))


def current_proof_sql(proof):
    """SQL holding when ``proof`` is the current, unexpired rollup behind a stats row; binds the time now."""
    return (f"{proof}.kind='patient_rollup' AND " + inference.current_meta_pred(f"{proof}.meta") +
            f" AND json_type({proof}.meta,'$.valid_until') IN ('integer','real')"
            f" AND json_extract({proof}.meta,'$.valid_until')>?")


def current_reply_rows(db, project_ids, digest):
    """Valid list-count rows keyed by project.

    The counts were evaluated at the rollup's build time, so a row lasts only
    until that rollup's own expiry (``valid_until``: the next day boundary or
    the first post whose timestamp was still ahead)."""
    ids = list(project_ids)
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    rows = db.execute(
        "SELECT s.project_id,s.rollup_artifact_id,s.message_count,s.latest_at,s.requests,s.not_found,s.unknown,"
        "json_extract(a.meta,'$.valid_until') "
        "FROM patient_list_stats s JOIN artifacts a "
        "ON a.artifact_id=s.rollup_artifact_id AND a.project_id=s.project_id "
        f"WHERE s.project_id IN ({marks}) AND s.schema_version=? AND s.settings_digest=? "
        "AND " + current_proof_sql("a"),
        (*ids, SCHEMA_VERSION, digest, time.time())).fetchall()
    return {row[0]: {"rollup_artifact_id": row[1], "message_count": row[2], "latest_at": row[3],
                     "requests": row[4], "not_found": row[5], "unknown": row[6], "valid_until": row[7]}
            for row in rows}


def projects_missing_current_rows(db, digest):
    """Patients whose current rollup has no valid proof-bearing stats row, latest activity first.

    The derive step rebuilds these within its deadline, so the patients the
    list shows first (by latest post) get their rows ahead of the rest."""
    rows = db.execute(
        "SELECT a.project_id,"
        "s.project_id IS NOT NULL AND json_type(a.meta,'$.valid_until') IN ('integer','real')"
        " AND json_extract(a.meta,'$.valid_until')>?,"
        "(SELECT max(m.posted_at_ts) FROM messages m WHERE m.project_id=a.project_id) AS latest "
        "FROM artifacts a LEFT JOIN patient_list_stats s "
        "ON s.project_id=a.project_id AND s.rollup_artifact_id=a.artifact_id AND s.schema_version=? AND s.settings_digest=? "
        "WHERE a.kind='patient_rollup' AND " + inference.current_meta_pred("a.meta") +
        " ORDER BY latest IS NULL,latest DESC,a.project_id", (time.time(), SCHEMA_VERSION, digest)).fetchall()
    return [row[0] for row in rows if not row[1]]

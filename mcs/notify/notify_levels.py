"""Patient notification levels and the fail-open immediate-delivery gate."""
from __future__ import annotations

import addressee
import clinical_urgency
import mcs_queries

LEVELS = frozenset({"all", "reduced", "digest_only"})
DEFAULT_LEVEL = "all"


def current_level(db, project_id: int) -> str:
    """Current append-only level for one patient; malformed rows fail open to all."""
    row = db.execute(
        "SELECT level FROM patient_notify_levels WHERE project_id=? "
        "ORDER BY change_id DESC LIMIT 1", (project_id,)).fetchone()
    if row is None:
        return DEFAULT_LEVEL
    level = row[0]
    return level if level in LEVELS else DEFAULT_LEVEL


def review_due(db, now: float) -> list[tuple[int, float]]:
    """(project_id, review_after) pairs whose current non-default level is due for review."""
    return [(r[0], r[1]) for r in db.execute(
        """SELECT project_id, review_after FROM patient_notify_levels current
           WHERE change_id=(SELECT max(change_id) FROM patient_notify_levels
                            WHERE project_id=current.project_id)
             AND level!='all' AND review_after IS NOT NULL AND review_after<=?
           ORDER BY project_id""", (now,))]


def _facts(db, message_id: int) -> dict:
    document = mcs_queries.current_message_facts(db, message_id)
    if document:
        return document
    return mcs_queries.current_message_extract(db, "extract_llm", message_id) or {}


def must_deliver_immediately(db, message_id: int, cfg) -> bool:
    """Whether patient-level batching must never delay this message.

    Every undecided input fails open: missing/unclear urgency, malformed
    extraction, an actionable request whose target is undecided, and an
    own-office mention all stay immediate.
    """
    details = clinical_urgency.message_urgency_details(db, message_id)
    if details.get("verdict") != "routine" or details.get("held"):
        return True
    document = _facts(db, message_id)
    if not document:
        return True
    requests = document.get("requests")
    if requests is None:
        return False
    if not isinstance(requests, list):
        return True
    actionable = [item for item in requests if isinstance(item, dict)
                  and item.get("kind") != "self_plan"]
    if not actionable:
        return False
    signals = (cfg or {}).get("signals") if isinstance(cfg, dict) else None
    words = addressee.own_target_words(signals, db)
    explicit_target = False
    for item in actionable:
        target = item.get("to")
        if not isinstance(target, str) or not target or target == "不明":
            return True
        explicit_target = True
        if addressee.target_text_matches(target, words):
            return True
    if explicit_target:
        return addressee.addressed_to_us(db, message_id) is True
    return True

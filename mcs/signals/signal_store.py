"""署名シグナルartifactの保存形式・最新状態の読取り・通知階層を扱う。"""
from __future__ import annotations
import json
import time

ARTIFACT_KIND = "signal_v1"


def _insert(db, key, sig):
    db.execute(
        "INSERT INTO artifacts(kind,project_id,message_id,content,"
        "model,meta,created_at) VALUES(?,?,?,?,?,?,?)",
        (ARTIFACT_KIND, sig["project_id"],
         sig["evidence"].get("message_id")
         or sig["evidence"].get("discharge_message_id"),
         json.dumps(sig, ensure_ascii=False), "mcs_signals",
         json.dumps({"key": key, "type": sig["type"]}), time.time()))


def signal_content(content_s, stored_pid):
    """Validate a stored lifecycle row before reading or extending it."""
    try:
        content = json.loads(content_s)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(content, dict):
        return None
    pid = content.get("project_id")
    detected = content.get("detected_at", 0)
    if (type(pid) is not int or not 0 < pid <= 2**63 - 1
            or (stored_pid is not None and stored_pid != pid)
            or content.get("state") not in ("open", "resolved", "dismissed")
            or not isinstance(content.get("type"), str)
            or not isinstance(content.get("evidence"), dict)
            or type(detected) not in (int, float) or not 0 <= detected < 1e12):
        return None
    return content


def latest_signal_states(db):
    # Keep a tombstone for an unreadable latest row. Falling back to an
    # older open row could revive a dismissed signal or duplicate a notice.
    latest = {}
    for pid, content_s, meta_s in db.execute(
            "SELECT project_id, content, meta FROM artifacts "
            "WHERE kind=? ORDER BY artifact_id", (ARTIFACT_KIND,)):
        try:
            meta = json.loads(meta_s)
        except (ValueError, TypeError, RecursionError):
            continue
        key = meta.get("key") if isinstance(meta, dict) else None
        if isinstance(key, str) and key:
            latest[key] = (content_s, pid)
    # parse in place so each raw document is freed as its parsed form
    # replaces it, instead of holding both copies of every signal
    for key in latest:
        latest[key] = signal_content(*latest[key])
    return latest


def signal_message_ids(sig):
    """Stored message evidence only; never expand it to unrelated room posts."""
    ev = sig.get("evidence") or {}
    values = [ev.get("message_id"), ev.get("discharge_message_id")]
    for field in ("message_ids", "med_change_message_ids"):
        if isinstance(ev.get(field), list):
            values.extend(ev[field])
    return sorted({mid for mid in values if type(mid) is int and mid > 0})


# notification tier per signal type — 'immediate' sends its own intent
# now; 'digest' accumulates into ONE periodic digest intent listing
# every still-open member. urgency:high on the source mention
# escalates any type to immediate. signals.tiers overrides per type;
# signals.digest:false turns batching off (everything immediate);
# signals.digest_interval_h sets the flush delay (default 24h).
SIGNAL_TIERS = {
    "pharmacist_request_unanswered": "immediate",
    "discharge_notice": "immediate",
    "transition_reconciliation": "immediate",
    "med_change_no_followup": "digest",
    "rx_request_visibility": "digest",
    "pharmacist_inquiry_unanswered": "digest",
    "adherence_concern": "digest",
    "symptom_after_med_change": "digest",
    "request_overdue": "digest",
    "request_aging": "digest",
    "comm_concentration": "digest",
    "posting_silence": "digest",
    "rx_period_expiry": "digest",
    "rx_period_lapsed": "digest",
}
DIGEST_INTERVAL_H = 24


def _signal_tier(sig_cfg, stype):
    """Configured signals.tiers override, else SIGNAL_TIERS, else immediate."""
    sc = sig_cfg if isinstance(sig_cfg, dict) else {}
    overrides = sc.get("tiers") if isinstance(sc.get("tiers"), dict) else {}
    return overrides.get(stype, SIGNAL_TIERS.get(stype, "immediate"))


def open_signal_rows(db, keys):
    """signal_keys -> [(key, latest content)] for keys still open. The
    send path's member check and the digest-rescue path share this —
    'open' is always the latest artifact row's state, never the frozen
    payload's."""
    out = []
    for k in keys:
        if not isinstance(k, str) or not k:
            continue
        row = db.execute(
            """SELECT project_id, content FROM artifacts
               WHERE kind='signal_v1'
                 AND CASE WHEN json_valid(meta) THEN
                     json_extract(meta,'$.key')=? ELSE 0 END
               ORDER BY artifact_id DESC LIMIT 1""", (k,)).fetchone()
        s = signal_content(row["content"], row["project_id"]) if row else None
        if isinstance(s, dict) and s.get("state") == "open":
            out.append((k, s))
    return out

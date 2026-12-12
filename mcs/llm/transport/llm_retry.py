"""Share bounded retry classification and the common cloud retry ceiling."""
import math


# One shared cloud retry ceiling across provider chat, semantic analysis,
# patient-context work and Jev: after the first attempt, up to five retries.
CLOUD_MAX_RETRIES = 5
CLOUD_MAX_ATTEMPTS = CLOUD_MAX_RETRIES + 1


def retry_after(headers):
    try:
        value = next((v for k, v in headers.items() if str(k).lower() == "retry-after"), None)
        seconds = float(value)
        return seconds if math.isfinite(seconds) and seconds >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def http_error(status):
    """Return a fixed error kind and retry flag, never provider response text."""
    if status in (401, 403):
        return "auth_error", False
    if status == 402:
        return "payment_required", False
    if status == 429:
        return "rate_limited", True
    if status >= 500:
        return "transport", True
    if 400 <= status < 500:
        return "contract_error", False
    return "protocol_error", False


# One shared bound for congestion-exempt retries across extract and semantic:
# a timeout with /slots-observed contention retries free of the attempt
# ceiling at most this many times per input, then charges like any other.
CONGESTION_EXEMPT_CAP = 5
# The exempt row returns soon instead of walking the escalation back into
# the same congested hour.
CONGESTION_RETRY_S = 300


def congestion_exemption(spent: int) -> tuple[bool, int]:
    """The one congestion-exemption decision both callers share: given the
    exemptions this input already spent, (whether this failure retries
    free, the count to record). The cap decided here is per input; the
    caller owns where the count is stored."""
    spent = spent if type(spent) is int and spent >= 0 else 0
    free = spent < CONGESTION_EXEMPT_CAP
    return free, spent + 1 if free else spent


def exemption_count_select(rows_from: str, meta_expr: str) -> str:
    """The one SELECT-MAX both extract and semantic shape their own scope
    around: the highest exemption count over an input's bookkeeping rows.
    Callers append their own scope predicate (version, hash, generation)."""
    return ("SELECT COALESCE(MAX(CASE WHEN json_type(" + meta_expr + ",'$.congestion_exemptions')='integer' "
            "THEN json_extract(" + meta_expr + ",'$.congestion_exemptions') ELSE 0 END),0) " + rows_from)


def record_exemption(ledger, *, kind: str, project_id: int, message_id: int,
                     generation: str, job_id: int, count: int):
    """Fold-then-write the one live count row of this job input: every
    prior row of the job's kind is withdrawn first — an old generation's
    count is meaningless once the input re-seeds, so at most one row per
    job ever lives and the ledger never accumulates them. Never commits:
    the caller owns the transaction so the count and the retry transition
    it pays for land or roll back together."""
    import json as _json
    ledger.db.execute(
        "DELETE FROM artifacts WHERE kind=? AND project_id=? AND message_id=?",
        (kind, project_id, message_id))
    ledger.artifact_add_tx(
        kind, _json.dumps({"job_id": job_id}),
        project_id=project_id, message_id=message_id,
        model="", meta={"congestion_exemptions": count, "generation": generation})

"""Progress receipts and in-flight send state for notify_flush."""
from __future__ import annotations

import json

import mcs_util


def _has_sent_progress(ev) -> bool:
    raw = ev["progress"]
    if raw is None or raw == "":
        return False
    try:
        progress = mcs_util.strict_json(raw)
        if not isinstance(progress, dict) or "invalid_progress" in progress:
            return True
        count, sent = progress.get("next", 0), progress.get("sent", [])
        if (type(count) is not int or count < 0 or not isinstance(sent, list)
                or len(sent) != count or any(not isinstance(item, str) or not item.isdigit() for item in sent)):
            return True
        return count > 0 or progress.get("sending") is not None
    except (TypeError, ValueError, UnicodeError, RecursionError, OverflowError):
        return True


def _send_never_began(ev) -> bool:
    """No delivery could have happened: the progress receipt is absent
    entirely (the pre-send marker write precedes any subprocess) or it
    records no accepted AND no in-flight chunk. An UNPARSEABLE receipt
    is ambiguous — a corrupted record of a real send — so it fails
    safe (False)."""
    raw = ev["progress"]
    if raw is None or raw == "":
        return True
    try:
        progress = mcs_util.strict_json(raw)
    except (TypeError, ValueError, UnicodeError, RecursionError, OverflowError):
        return False
    if not isinstance(progress, dict) or "invalid_progress" in progress or "hold_reason" in progress:
        return False
    count, sent = progress.get("next", 0), progress.get("sent", [])
    return (type(count) is int and count == 0 and isinstance(sent, list) and not sent
            and progress.get("sending") is None
            and (progress.get("fingerprint") is None or isinstance(progress["fingerprint"], str)))


def _owned_progress(ev, next_chunk, sent_ids, fingerprint, sending=None):
    if isinstance(ev, dict) and ev.get('kind') == 'semantic_notice':
        ev['_failure_progress'] = json.dumps({'next': next_chunk, 'sent': list(sent_ids),
                                              'fingerprint': fingerprint, 'sending': sending})


def _progress(raw: str, count: int) -> tuple[int, list[str], str | None,
                                            int | None]:
    try:
        d = mcs_util.strict_json("{}" if raw is None or raw == "" else raw)
    except (TypeError, ValueError, UnicodeError, RecursionError, OverflowError):
        raise ValueError("progress_invalid") from None
    if (not isinstance(d, dict) or "invalid_progress" in d or "hold_reason" in d
            or type(d.get("next", 0)) is not int):
        raise ValueError("progress_invalid")
    next_chunk = d.get("next", 0)
    sent = d.get("sent", [])
    fingerprint = d.get("fingerprint")
    sending = d.get("sending")
    if (next_chunk < 0 or next_chunk > count or not isinstance(sent, list)
            or len(sent) != next_chunk
            or any(not isinstance(x, str) or not x.isdigit() for x in sent)
            or (fingerprint is not None and not isinstance(fingerprint, str))
            or (sending is not None and (type(sending) is not int
                                         or sending != next_chunk + 1 or sending > count))):
        raise ValueError("progress_invalid")
    return next_chunk, sent, fingerprint, sending

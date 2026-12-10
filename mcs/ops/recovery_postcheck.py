"""独立の復旧ツールが「適用済み」を記録したあとの事後検証を、日次の保守から1回だけ行う。

復旧ツール（deployment/recovery/）は壊れた repo でも動く必要があるため検証を
持たない。代わりに適用の記録へ postcheck: pending を残し、本体側のこの
モジュールが update_execution._postcheck と同じ検証を後から1回だけ行い、
結果を data/recovery_postcheck.json へ記録する。失敗は health の理由
recovery_postcheck_failed として出る。検証そのものが起動できないときは
記録を残さず次回へ持ち越す。
"""
from __future__ import annotations

import os
import time

import json_state
from mcs_util import HOME

UPDATE_STATE = os.path.join(HOME, "data", "update_state.json")
RESULT_FILE = os.path.join(HOME, "data", "recovery_postcheck.json")
# applied の記録からこの時間だけ待ってから検証する（適用直後の再起動途中を
# 失敗と読まないため）。日次の保守が動く環境では翌朝の確認に相当する。
SETTLE_S = 4 * 3600


def _pending_entry(state: dict, now: float):
    """Newest executed entry the recovery tool left unverified, or None."""
    executed = state.get("executed")
    applied = state.get("applied")
    if not isinstance(executed, dict) or not isinstance(applied, list):
        return None
    shas = {}
    for entry in applied:
        if isinstance(entry, dict) and entry.get("command_id"):
            shas[entry["command_id"]] = entry.get("sha")
    newest = None
    for cid, record in executed.items():
        if not isinstance(record, dict):
            continue
        if record.get("result") != "applied" or record.get("postcheck") != "pending":
            continue
        at = record.get("at")
        if not isinstance(at, (int, float)) or now - at < SETTLE_S:
            continue
        if newest is None or at > newest[1]:
            newest = (cid, at, shas.get(cid))
    return newest


def _verified_ids() -> set:
    recorded = json_state.read_dict(RESULT_FILE) or {}
    verified = recorded.get("verified")
    return set(verified) if isinstance(verified, list) else set()


def verify_pending(now: float | None = None) -> dict | None:
    """Run the update postcheck once for a recovery-applied entry.

    Returns None when nothing is due. Broken or unreadable state files are
    treated as 'nothing pending', never as an exception."""
    now = time.time() if now is None else now
    state = json_state.read_dict(UPDATE_STATE)
    if not isinstance(state, dict):
        return None
    pending = _pending_entry(state, now)
    if pending is None:
        return None
    cid, at, sha = pending
    if cid in _verified_ids():
        return None
    if not sha:
        return _record(cid, at, now, failed=["postcheck_sha_unknown"])
    try:
        import update_execution
        raw = update_execution._postcheck_core(state, sha, _ledger_readonly_errors)
    except Exception:
        # the check itself could not start: carry over to the next pass
        return {"deferred": cid}
    # a recovery has no pre-update baseline: environment findings are recorded
    # for information but never decide pass/fail (they predate the recovery)
    failed = [e for e in raw if not e.startswith("new_env_error: ")]
    info = [e.removeprefix("new_env_error: ") for e in raw if e.startswith("new_env_error: ")]
    return _record(cid, at, now, failed=failed, info=info)


def _ledger_readonly_errors() -> list:
    """Read-only open probe: the recovery path never opens the ledger write-mode."""
    import sqlite3
    import update_execution
    path = update_execution.LEDGER
    try:
        if not update_execution.os.path.isfile(path):
            return []  # missing/invalid shapes are already reported by the core's stat checks
        con = sqlite3.connect("file:" + path + "?mode=ro", uri=True)
        try:
            con.execute("SELECT count(*) FROM sqlite_master")
        finally:
            con.close()
    except Exception:
        return ["ledger_open_failed"]
    return []


def _record(cid: str, applied_at: float, now: float, *, failed: list, info: list | None = None) -> dict:
    recorded = json_state.read_dict(RESULT_FILE) or {}
    verified = recorded.get("verified")
    info = info or []
    verified = list(verified) if isinstance(verified, list) else []
    if cid not in verified:
        verified.append(cid)
    entry = {"command_id": cid, "applied_at": applied_at, "checked_at": now,
             "result": "failed" if failed else "passed",
             "errors": failed, "environment": info or []}
    # a newer recovery whose postcheck passes supersedes an older failure:
    # the failure stops being current and the health alert clears
    last = recorded.get("last")
    if not failed and isinstance(last, dict) and last.get("result") == "failed" \
            and isinstance(last.get("applied_at"), (int, float)) and last["applied_at"] < applied_at:
        last = None
    out = {"verified": verified[-20:], "last": entry if failed else (last if isinstance(last, dict) and last.get("result") == "failed" else entry)}
    tmp = RESULT_FILE + ".tmp"
    try:
        import json
        with open(tmp, "w") as fh:
            json.dump(out, fh, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, RESULT_FILE)
    except OSError:
        pass
    return entry


def last_failed() -> dict | None:
    """The newest verification when it failed — health reads this.

    A failure stops being current when update_state.json records a newer
    applied entry that is not an unverified recovery: a normal update only
    reaches 'applied' after its own postcheck passed, so the broken state the
    failure describes has been superseded."""
    recorded = json_state.read_dict(RESULT_FILE)
    if not isinstance(recorded, dict):
        return None
    last = recorded.get("last")
    if not (isinstance(last, dict) and last.get("result") == "failed"):
        return None
    applied_at = last.get("applied_at")
    state = json_state.read_dict(UPDATE_STATE)
    if isinstance(state, dict) and isinstance(applied_at, (int, float)):
        executed = state.get("executed")
        if isinstance(executed, dict):
            for record in executed.values():
                if not isinstance(record, dict) or record.get("result") != "applied":
                    continue
                if record.get("postcheck") == "pending":
                    continue  # an unverified recovery proves nothing yet
                at = record.get("at")
                if isinstance(at, (int, float)) and at > applied_at:
                    return None
    return last

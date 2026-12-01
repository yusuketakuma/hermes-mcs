"""Close machine-proven historical notification non-deliveries without operator action."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

import notify_delivery_health
import notify_tracking_ack
import safe_io
import writer_lock
from mcs_util import strict_json
from stats_math import finite_number

STATE_REL = os.path.join("data", "notify_auto_repair.json")
SCHEMA = "notify-auto-repair/1"
PASS_INTERVAL_S = 600
SCAN_LIMIT = 200
CLOSE_LIMIT = notify_tracking_ack.MAX_TARGETS
SCAN_BUDGET_S = 8.0
AUTO_RECEIPT_BUDGET = 512
MAX_STATE_BYTES = 16 * 1024


def _stamp(value) -> bool:
    return finite_number(value) and 0 <= value < 1e12


def _valid_result(value) -> bool:
    if type(value) is not dict:
        return False
    counts = ("candidates", "scanned", "acknowledged", "eligible", "applied")
    if set(value) != {*counts, "deadline_exceeded", "errors"}:
        return False
    if any(type(value.get(key)) is not int or value[key] < 0 for key in counts):
        return False
    if type(value.get("deadline_exceeded")) is not bool:
        return False
    errors = value.get("errors")
    return (type(errors) is dict and all(
        type(key) is str and 1 <= len(key) <= 120 and key == key.lower()
        and key.replace("_", "").isalnum()
        and type(count) is int and count > 0
        for key, count in errors.items()))


def _valid_state(state) -> bool:
    return (type(state) is dict and set(state) == {"schema", "last_run_at", "cursor", "last_result"}
            and state["schema"] == SCHEMA and _stamp(state["last_run_at"])
            and type(state["cursor"]) is int and state["cursor"] >= 0
            and _valid_result(state["last_result"]))


def _initial_state():
    return {"schema": SCHEMA, "last_run_at": 0, "cursor": 0,
            "last_result": {"candidates": 0, "scanned": 0, "acknowledged": 0,
                            "eligible": 0, "applied": 0, "deadline_exceeded": False,
                            "errors": {}}}


def _load_state(home: str) -> dict:
    path = Path(home) / STATE_REL
    try:
        state = strict_json(safe_io.read_private_bytes(path, MAX_STATE_BYTES))
    except FileNotFoundError:
        if os.path.lexists(path):
            raise ValueError("state_unverified") from None
        return _initial_state()
    if not _valid_state(state):
        raise ValueError("state_unverified")
    return state


def _save_state(home: str, state: dict) -> None:
    if not _valid_state(state):
        raise ValueError("state_unverified")
    raw = json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(raw.encode()) > MAX_STATE_BYTES:
        raise ValueError("state_unverified")
    safe_io.atomic_write(os.path.join(home, STATE_REL), lambda stream: stream.write(raw),
                         mode=0o600, makedirs=False)


def _candidate_rows(db, cfg):
    rows = [row for row in notify_delivery_health._incomplete_part_rows(db, cfg)
            if row["state"] == "not_sent"
            and row["kind"] in ("attachment_part", "file_group")
            and row["error_code"] in ("operator_part_resolve", "stage_receipt_missing")]
    return sorted(rows, key=lambda row: (row["oldest"], row["delivery_id"], row["part_id"]))


def _request(targets):
    return {"version": 1, "cmd": notify_tracking_ack.AUTO_COMMAND,
            "command_id": str(uuid.uuid4()), "actor": notify_tracking_ack.AUTO_ACTOR,
            "reason": notify_tracking_ack.AUTO_REASON, "human_confirmed": False,
            "targets": targets}


def _apply_chunk(db, cfg, targets, now):
    receipt = notify_tracking_ack.apply(db, _request(targets), cfg, now)
    if receipt["outcome"] == "applied":
        return len(targets), {}
    error = receipt.get("error", "tracking_ack_unverified")
    if error == "tracking_ack_stale_plan" and len(targets) > 1:
        middle = len(targets) // 2
        left_applied, left_errors = _apply_chunk(db, cfg, targets[:middle], now)
        right_applied, right_errors = _apply_chunk(db, cfg, targets[middle:], now)
        errors = dict(left_errors)
        for key, count in right_errors.items():
            errors[key] = errors.get(key, 0) + count
        return left_applied + right_applied, errors
    return 0, {error: len(targets)}


def _drain(db, cfg, now, state, *, scan_limit=SCAN_LIMIT, close_limit=CLOSE_LIMIT,
           budget_s=SCAN_BUDGET_S):
    result = {"candidates": 0, "scanned": 0, "acknowledged": 0,
              "eligible": 0, "applied": 0, "deadline_exceeded": False, "errors": {}}
    receipt_count = notify_tracking_ack.applied_receipt_count(db, notify_tracking_ack.AUTO_COMMAND)
    remaining_receipts = AUTO_RECEIPT_BUDGET - receipt_count
    if remaining_receipts <= 0:
        result["errors"] = {"auto_receipt_budget_exceeded": 1}
        return result, state["cursor"]
    close_limit = min(close_limit, remaining_receipts)
    rows = _candidate_rows(db, cfg)
    result["candidates"] = len(rows)
    if not rows:
        return result, 0
    start = state["cursor"] % len(rows)
    ordered = list(rows[start:]) + list(rows[:start])
    deadline = time.monotonic() + budget_s
    try:
        receipts = notify_tracking_ack.receipt_targets(db)
    except ValueError:
        raise
    targets = []
    scanned = 0
    for row in ordered:
        if scanned >= scan_limit or len(targets) >= close_limit:
            break
        scanned += 1
        if time.monotonic() >= deadline:
            result["deadline_exceeded"] = True
            break
        if notify_tracking_ack.acknowledged(db, row, receipts, cfg=cfg):
            result["acknowledged"] += 1
            continue
        target = notify_tracking_ack.target(db, row["delivery_id"], row["part_id"], cfg=cfg)
        if "error" not in target:
            targets.append(target)
    result.update(scanned=scanned, eligible=len(targets))
    if targets:
        applied, errors = _apply_chunk(db, cfg, targets, now)
        result.update(applied=applied, errors=errors)
    return result, (start + scanned) % len(rows)


def run(home: str, cfg: dict, now: float, *, min_interval_s=PASS_INTERVAL_S) -> dict:
    """Run one bounded proof-only repair pass; unsafe or unverified states fail closed."""
    result = {"enabled": False, "actions": []}
    section = cfg.get("auto_recovery", {}) if isinstance(cfg, dict) else {}
    if type(section) is not dict:
        return {**result, "reason": "config_invalid"}
    if section.get("enabled", True) is not True:
        return result
    if not _stamp(now) or type(min_interval_s) not in (int, float) or not 0 <= min_interval_s <= 86400:
        return {**result, "reason": "observation_unverified"}
    try:
        state = _load_state(home)
    except (OSError, ValueError, TypeError, RecursionError, UnicodeError):
        return {**result, "enabled": True, "reason": "state_unverified"}
    if now < state["last_run_at"] or now - state["last_run_at"] < min_interval_s:
        return {**result, "enabled": True, "reason": "interval_pending",
                "last_result": state["last_result"]}
    try:
        fd = writer_lock.acquire_run_lock(os.path.join(home, "data", "run.lock"))
    except OSError:
        return {**result, "enabled": True, "reason": "run_lock_unavailable"}
    if fd is None:
        return {**result, "enabled": True, "reason": "writer_busy"}
    db = None
    try:
        import health_recovery
        if health_recovery._update_blocked(home):
            return {**result, "enabled": True, "reason": "update_or_restore_held"}
        path = os.path.join(home, "data", "ledger.db")
        if not os.path.isfile(path):
            return {**result, "enabled": True, "reason": "database_unavailable"}
        db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", timeout=30, uri=True)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=30000")
        repair, cursor = _drain(db, cfg, now, state)
        state.update(last_run_at=now, cursor=cursor, last_result=repair)
        try:
            _save_state(home, state)
        except (OSError, ValueError):
            return {**result, "enabled": True, "reason": "state_persist_failed",
                    "last_result": repair}
        action = {"action": "tracking_ack_repair", **repair}
        return {"enabled": True, "actions": [action], "last_result": repair}
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        return {**result, "enabled": True, "reason": "repair_unverified"}
    finally:
        if db is not None:
            db.close()
        os.close(fd)

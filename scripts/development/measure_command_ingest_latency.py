#!/usr/bin/env python3
"""Measure fully synthetic human-command enqueue-to-receipt latency through the real CLI paths.

Every run_check child gets a scrubbed environment: a temporary HOME and MCS_ROOT that this
script created, no inherited MCS_* settings, credentials or proxy variables, and never
``--mark-read``. The script refuses to start a child whose MCS_ROOT is anything else.
"""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "mcs"))
import _mcs_path  # noqa: E402,F401

import ledger  # noqa: E402
import mcs_requests  # noqa: E402

POLL_S = 0.005
TIMEOUT_S = 8.0
_SECRET_MARKS = ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "CREDENTIAL")


def scrubbed_env(root):
    """The child environment: only the temporary root and HOME, nothing that reaches a real install or service."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("MCS_") and not key.lower().endswith("_proxy")
           and not any(mark in key.upper() for mark in _SECRET_MARKS)}
    home = root / "home"
    home.mkdir(exist_ok=True)
    env.update(HOME=str(home), MCS_ROOT=str(root))
    return env


def refuse_unless_temporary(env, root):
    """Stop before any child runs unless MCS_ROOT is exactly the temporary root this script created."""
    target = Path(env.get("MCS_ROOT", "")).resolve()
    if (target != root.resolve() or not target.is_relative_to(Path(tempfile.gettempdir()).resolve())
            or not (target / "data" / "ledger.db").is_file()):
        raise SystemExit(f"refusing to run run_check outside the synthetic temporary root: {target}")


def case(root, inbox):
    data = root / "data"
    data.mkdir(parents=True)
    store = ledger.Ledger(str(data / "ledger.db"))
    source_hash = "ab" * 32
    store.db.execute("INSERT INTO messages(message_id,project_id,content_hash,body_state) VALUES(100,1,?,'full')",
                     (source_hash,))
    store.db.commit()
    store.close()
    (data / inbox).mkdir(parents=True)
    return data, source_hash


def payload(source_hash):
    return {"version": 1, "cmd": "ops.round_confirmation", "command_id": str(uuid.uuid4()),
            "actor": "homecare:1", "human_confirmed": True, "project_id": 1,
            "message_id": 100, "state": "confirmed", "source_hash": source_hash,
            "reason": "合成の確認"}


def receipt_outcome(db, command_id):
    try:
        con = sqlite3.connect(db, timeout=0.05)
        try:
            row = con.execute("SELECT outcome FROM command_receipts WHERE command_id=?", (command_id,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def measure(path, iteration):
    inbox = "cmd_int" if path == "cmd_int" else "cmd"
    args = [sys.executable, str(REPO / "mcs" / "ingest" / "run_check.py"), "--json"]
    if path == "cmd_int":
        args.append("--commands-only")
    else:
        args.append("--download-files")
    with tempfile.TemporaryDirectory() as tmp:
        data, source_hash = case(Path(tmp), inbox)
        req = payload(source_hash)
        started = time.monotonic()
        mcs_requests.enqueue(req, str(data / inbox))
        env = scrubbed_env(Path(tmp))
        refuse_unless_temporary(env, Path(tmp))
        process = subprocess.Popen(args, cwd=REPO, env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        outcome = None
        try:
            while time.monotonic() - started < TIMEOUT_S:
                outcome = receipt_outcome(data / "ledger.db", req["command_id"])
                if outcome is not None:
                    break
                time.sleep(POLL_S)
            elapsed = time.monotonic() - started
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
    return {"iteration": iteration + 1, "elapsed_s": round(elapsed, 6),
            "errors": 0 if outcome == "applied" else 1, "receipt": outcome}


def main():
    rows = []
    for iteration in range(5):
        for path in ("cmd", "cmd_int"):
            rows.append({"path": path, **measure(path, iteration)})
    print(json.dumps({"synthetic": True, "runs_per_path": 5,
                      "measured": "enqueue file through the real run_check CLI until the applied command receipt is visible",
                      "rows": rows}, ensure_ascii=False, indent=2))
    return 0 if all(row["errors"] == 0 for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())

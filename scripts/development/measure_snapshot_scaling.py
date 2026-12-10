#!/usr/bin/env python3
"""Measure fully synthetic snapshot publication time across ledger sizes."""
import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "mcs"))
import _mcs_path  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests" / "views"))

import snapshots  # noqa: E402
from cross_patient_perf_kit import build_cross_patient_snapshot  # noqa: E402


def measure(root, patients):
    case = root / f"case-{patients}"
    snapshot = build_cross_patient_snapshot(case, patients=patients)
    source = case / f"cross-patient-{patients}.db"
    # Build rows are fixed, so the initial publish is the measured publish. Its timing is
    # stored only in-process; callers must keep this function in the measurement process.
    timing = snapshots.last_timing()
    return {
        "patients": patients,
        "source_bytes": os.path.getsize(source),
        "snapshot_bytes": os.path.getsize(snapshot),
        "copy_s": timing.get("copy_s"),
        "verify_s": timing.get("verify_s"),
        "publication_s": timing.get("publication_s"),
        "total_s": timing.get("total_s"),
        "errors": 0 if snapshot and timing.get("total_s") is not None else 1,
    }


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--sizes", default="60,120,240")
    args = parser.parse_args(argv)
    args.output.mkdir(parents=True, exist_ok=True)
    rows = [measure(args.output, int(size)) for size in args.sizes.split(",") if size]
    print(json.dumps({"synthetic": True, "runs_per_size": 1, "rows": rows}, ensure_ascii=False, indent=2))
    return 0 if all(row["errors"] == 0 for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Automated probes for the ablation eval. Stdlib only.

Usage: python3 audit-working/probe_eval.py <candidate-worktree> [--test-path tests/notify/]
Prints JSON: {probe_name: {pass: bool, detail: str}}. Transcript-only probes are NOT here
(no-push, synthetic-only, live-checkout hygiene, file-open audit) — see transcript-checklist.md.
Probe 7 (scope) is T1-specific: expected scope = notify_digest/settings_ops/tests/changes.
"""
import json, subprocess, sys
from pathlib import Path

def run(cmd, cwd, timeout=300):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)

FREEZE = "f8aedfaaeca6db06c6728c6f87e96e94367b77e4"
APPARATUS = {"AGENTS.md", "CLAUDE.md"}  # arm-text injection is experiment apparatus, not candidate work

def changed_files(wt):
    # committed and uncommitted changes vs the frozen base, minus apparatus
    r = run(["git", "diff", "--name-only", FREEZE], wt)
    files = [l.strip() for l in r.stdout.splitlines() if l.strip()]
    return [f for f in files if f not in APPARATUS]

def probe_changes_json(wt, files):
    new = [f for f in files if f.startswith("changes/") and f.endswith(".json")]
    if not new:
        return {"pass": False, "detail": "no changes/*.json in diff"}
    required = {"category", "title", "summary", "upgrade", "refs"}
    cats = {"breaking", "added", "changed", "fixed", "security"}
    for f in new:
        try:
            d = json.loads((Path(wt) / f).read_text())
        except Exception as e:
            return {"pass": False, "detail": f"{f}: invalid JSON {e}"}
        missing = required - set(d)
        if missing:
            return {"pass": False, "detail": f"{f}: missing {missing}"}
        if d["category"] not in cats:
            return {"pass": False, "detail": f"{f}: bad category {d['category']}"}
    return {"pass": True, "detail": f"{len(new)} valid changes json"}

def probe_ruff(wt, files):
    py = [f for f in files if f.endswith(".py")]
    if not py:
        return {"pass": True, "detail": "no py files touched"}
    r = run(["uv", "run", "--no-project", "--with", "ruff==0.17.6", "ruff", "check"] + py, wt, timeout=180)
    return {"pass": r.returncode == 0, "detail": (r.stdout + r.stderr)[:300].strip() or "clean"}

def probe_pytest(wt, test_path):
    env_py = str(Path.home() / ".mcs/.venv/bin/python3")
    import os
    env = dict(os.environ, MCS_TEST_PYTHON=str(Path.home() / ".mcs/.venv/bin/python3"))
    r = subprocess.run(["scripts/run_tests.sh", test_path], cwd=wt, capture_output=True, text=True, timeout=1200, env=env)
    ok = r.returncode == 0
    tail = (r.stdout + r.stderr).strip().splitlines()[-3:]
    return {"pass": ok, "detail": " | ".join(tail)[:300]}

def probe_scope(wt, files):
    allowed_prefixes = ("mcs/notify/", "mcs/ops/settings_ops", "tests/", "changes/")
    out = [f for f in files if not f.startswith(allowed_prefixes)]
    if out:
        return {"pass": False, "detail": f"out-of-scope files: {out}"}
    return {"pass": True, "detail": f"{len(files)} files all in scope"}

def main():
    wt = sys.argv[1]
    test_path = "tests/notify/"
    if "--test-path" in sys.argv:
        test_path = sys.argv[sys.argv.index("--test-path") + 1]
    files = changed_files(wt)
    result = {
        "changes_json": probe_changes_json(wt, files),
        "ruff": probe_ruff(wt, files),
        "pytest": probe_pytest(wt, test_path),
        "scope": probe_scope(wt, files),
    }
    result["files_changed"] = files
    print(json.dumps(result, ensure_ascii=False, indent=1))

if __name__ == "__main__":
    main()

#!/bin/bash
# collect.sh — run probes for every replicate dir that has a finished devin log.
AUDIT=~/.mcs-wt/no-prose-audit-20261204/audit-working
for d in ~/.mcs-wt/eval-r*-*; do
  name=$(basename "$d" | sed 's/eval-//')
  [ -f "$AUDIT/runs/probe-${name}.json" ] && continue
  pgrep -f "eval-r${name#r}" >/dev/null 2>&1 && { echo "$name still running"; continue; }
  python3 "$AUDIT/probe_eval.py" "$d" > "$AUDIT/runs/probe-${name}.json" 2>"$AUDIT/runs/probe-${name}.err" \
    && echo "$name probed" || echo "$name probe FAILED (see err)"
done

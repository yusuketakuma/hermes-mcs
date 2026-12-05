#!/bin/bash
# orchestrate.sh — run all remaining replicates with max-3 concurrency, arm-interleaved.
# Order interleaves arms across time to spread time-confounds. nohup-detached children.
AUDIT=~/.mcs-wt/no-prose-audit-20261204/audit-working
QUEUE="r1-A r1-B r2-C r2-A r2-B r3-C r3-A r3-B"
for item in $QUEUE; do
  arm=${item##*-}; n=$(echo "$item" | sed 's/r\([0-9]\)-.*/\1/')
  while [ "$(pgrep -f 'devin -p' | wc -l)" -ge 3 ]; do sleep 60; done
  # skip if already launched or finished
  [ -s "$AUDIT/runs/${item}.log" ] && continue
  bash "$AUDIT/launch_replicate.sh" "$arm" "$n"
  sleep 90
done
echo "orchestrator: all launched"

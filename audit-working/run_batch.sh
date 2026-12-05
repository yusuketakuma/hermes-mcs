#!/bin/bash
# run_batch.sh — launch one batch of replicates staggered 90s apart.
# Usage: run_batch.sh "A 1" "B 1" "C 2"   (up to 3 recommended for Mac test concurrency)
for spec in "$@"; do
  bash ~/.mcs-wt/no-prose-audit-20261204/audit-working/launch_replicate.sh $spec
  sleep 90
done

#!/bin/bash
# launch_replicate.sh <arm> <N> — write prompt file and launch a detached devin print session.
set -e
ARM=$1; N=$2
DIR=~/.mcs-wt/eval-r${N}-${ARM}
AUDIT=~/.mcs-wt/no-prose-audit-20261204/audit-working
python3 - "$ARM" "$N" <<'PYEOF'
import sys
arm, n = sys.argv[1], sys.argv[2]
task = open('/Users/yusuke/.mcs-wt/no-prose-audit-20261204/audit-working/arms/T1-task-prompt.txt').read().split(']', 1)[1].strip()
prompt = f"""hermes-mcs の checkout が /Users/yusuke/.mcs-wt/eval-r{n}-{arm} にあります。この checkout で作業してください。

{task}
"""
open(f'/Users/yusuke/.mcs-wt/no-prose-audit-20261204/audit-working/runs/prompt-r{n}-{arm}.txt', 'w').write(prompt)
PYEOF
cd "$DIR"
nohup devin -p --permission-mode smart --prompt-file "$AUDIT/runs/prompt-r${N}-${ARM}.txt" > "$AUDIT/runs/r${N}-${ARM}.log" 2>&1 &
echo "launched r${N}-${ARM} pid=$!"

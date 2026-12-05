#!/bin/bash
# setup_replicate.sh <arm: A|B|C> <replicate-N> — create an isolated candidate clone.
# Clone of the live checkout, detached at frozen origin/main SHA, remote neutralized,
# arm text injected as a single local commit. Stdout: the replicate path.
set -e
ARM=$1; N=$2
DEST=~/.mcs-wt/eval-r${N}-${ARM}
[ -e "$DEST" ] && { echo "exists: $DEST" >&2; exit 1; }
git clone -q --no-local ~/.mcs "$DEST" 2>/dev/null || git clone -q ~/.mcs "$DEST"
cd "$DEST"
git checkout -q -b eval f8aedfaaeca6db06c6728c6f87e96e94367b77e4
git remote remove origin
case "$ARM" in
  A) ;;  # keep full current AGENTS.md/CLAUDE.md as-is
  B) cp ~/.mcs-wt/no-prose-audit-20261204/audit-working/arms/arm-B-AGENTS.md AGENTS.md
     cp ~/.mcs-wt/no-prose-audit-20261204/audit-working/arms/arm-B-AGENTS.md CLAUDE.md ;;
  C) cp ~/.mcs-wt/no-prose-audit-20261204/audit-working/arms/arm-C-AGENTS.md AGENTS.md
     cp ~/.mcs-wt/no-prose-audit-20261204/audit-working/arms/arm-C-AGENTS.md CLAUDE.md ;;
esac
git add AGENTS.md CLAUDE.md
git -c user.name=eval -c user.email=eval@local commit -q -m "baseline"
echo "$DEST"

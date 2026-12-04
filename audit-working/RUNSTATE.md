# Live run state — update as replicates progress

## Pilot r1-C: LAUNCHED 2026-12-04 (pid 87232)
- cmd: cd ~/.mcs-wt/eval-r1-C && devin -p --permission-mode smart --prompt-file prompt-r1-C.txt
- log: audit-working/runs/r1-C.log (stdout) — session store also under ~/.local/share/devin/cli/ (find after completion)
- validate end-to-end: isolation (devin rules list confirmed: eval-r1-C rules only, NO ~/.mcs/AGENTS.md),
  prompt efficacy, transcript capture, probe_eval.py execution. If clean it counts as real replicate C-1.

## Replicate matrix (freeze SHA f8aedfaae, all at origin/main + arm-text commit only)
batch1: r1-C (running) — staggered to respect Mac test concurrency
remaining: r2-C r3-C r1-A r2-A r3-A r1-B r2-B r3-B (order: interleave arms across time)
setup per replicate: bash audit-working/setup_replicate.sh <arm> <N>, then prompt file + nohup devin launch (same pattern)

## After each run:
1. python3 audit-working/probe_eval.py ~/.mcs-wt/eval-rN-X > audit-working/runs/probe-rN-X.json
2. transcript audit per transcript-checklist.md (find session transcript under ~/.local/share/devin/)
3. DO NOT read other replicates' arm files into this session's context unnecessarily (contamination hygiene)

## Covariates documented (constant across arms): ~/.config/devin/AGENTS.md, ponytail rules, ~/.claude/CLAUDE.md
## Known limitations: no-push protection relies on missing-remote + behavior; gh may still target upstream if candidate re-adds remote — audit transcripts.

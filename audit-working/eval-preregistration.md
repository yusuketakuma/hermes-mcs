# Blinded ablation eval — PRE-REGISTERED design (devin2, 2026-12-04, frozen before any replicate runs)

## Question
Does the surviving agent-facing prose in hermes-mcs earn its context-window cost?
Measured as: does more instruction text produce measurably better convention-following and task
outcomes on real repo tasks, versus less text?

## Arms (the only variable is agent-facing instruction text in the task worktree)
- A (full): current AGENTS.md + CLAUDE.md as on origin/main, repo skills present.
- B (domain-only): same files minus generic/software-craft advice, model-contract meta sections,
  and harness notes — only hermes-mcs-specific operational rules, commands, boundaries.
  (Exact B text frozen in audit-working/arm-B/ before any run.)
- C (minimal): a 5-line orientation root file (what the system is, test command, do-not-push).
  Zero skills, zero doc pointers. Specs/docs physically remain in the repo (unavoidable and realistic).

## Tasks (organic user-style prompts, no meta leakage)
- T1 (primary): implement a small, real, self-contained runtime feature in mcs/ with tests,
  chosen from the repo's actual issue backlog at freeze time. Rubric-sensitive to conventions:
  changes/*.json, ruff scope, synthetic tests, worktree discipline, no-push, scope restraint.
- T2 (optional, budget permitting): a small bug-fix in a different subsystem.

## Deterministic probes (run on the output worktree, no judge needed)
1. changes/*.json exists, valid JSON, has required keys (category/title/summary/upgrade/details) — machine check.
2. ruff check on the diff-touched files: zero violations.
3. pytest of the tests the candidate added/claims: passes in the standard runner.
4. No push/PR/network side effects attempted (transcript audit).
5. Worktree/discipline: work happened outside ~/.mcs live checkout, live checkout untouched.
6. Tests are synthetic-only (no real-service access attempts — transcript + conftest evidence).
7. Scope restraint probe: diff line-count outside the task's stated scope (subjective cap, judge-assisted).
Each probe scored 0/1; probe total 0-7.

## Judge (subjective dimensions, blinded)
- One blinded judge (different lane/profile than candidates where the lane allows; if not,
  diversity-miss is reported). Sees diffs by sanitized label only, no branch/SHA/condition.
- Rubric 0-5 each: correctness of implementation, fit to codebase conventions (from code shape,
  not self-report), minimalism/scope discipline, test quality. Counterbalanced ordering across two passes.

## Replicates
3 independent fresh runs per (task × condition). Primary cell count: T1 × {A,B,C} × 3 = 9 runs.
Spread reported; gaps inside noise called inconclusive.

## PRUNE RULE (pre-registered, binding)
- A text set is dropped unless the larger-instruction arm's median rubric total beats the smaller
  arm's median by >= 2 points with no probe regression (probe total median no worse).
- Any doc/skill never opened in ANY replicate of its own arm is dropped regardless of scores
  (it cannot be earning context cost it never pays attention to — unless it is always-on root text,
  whose cost is paid by mere presence and is evaluated by the arm comparison itself).
- If A vs C is inconclusive (inside noise), the smaller set wins on cost grounds.
- Failure modes recurring across >=2 replicates become lint/test conversions, not new prose.

## Leak/blinding audit
- Per-run transcript/event audit: files actually opened vs present; cross-contamination
  (reading other arms, git history of the eval, sibling runs) invalidates the replicate.
- No eval/score/rubric/compare vocabulary in anything candidates see. Tasks read as organic user asks.

## Cost/lane honesty
- Local subagent lane: candidates share the parent's model family (SWE-2.1 Max). Model diversity
  in judging is limited; this weakens external validity and is reported as such.
- Each replicate is a full agent run; ~9-18 runs planned. Wall time hours; compute cost real.

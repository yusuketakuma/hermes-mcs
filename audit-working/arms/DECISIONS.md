# Arm construction decisions (frozen 2026-12-04, complements eval-preregistration.md)

## Byte sizes: A=18,610 / B=15,439 / C=424

## B (domain-only) construction — what was removed from full AGENTS.md and why:
1. コード品質と構造設計 section — fully repo-agnostic craft advice. REMOVE.
2. Model contract — GPT-6 Astra section + Codex injection comment — meta-behavioral, not domain. REMOVE.
3. 処理経路の整理 section — borderline: references repo safety conditions but core is generic refactoring craft. REMOVE (documented judgment call).
4. BSD sed / git-grep-truncation line — generic macOS platform trivia, not hermes-specific. REMOVE (documented judgment call).
Everything else kept verbatim: signpost, 絶対ルール, コマンド, 構成, 生成物・変更記録・リリース, 並列開発, 連携.

## C (minimal): system identity, test command, no-push scope, synthetic-tests rule. 5 lines, 424 B.

## Vacuous dimensions in this repo (documented):
- No tracked repo skills exist (verify-local-chat is untracked/gitignored local tooling). The skills dimension of the
  ablation is vacuous here — A/B/C differ only in root instruction text. Report this honestly rather than inventing skills.
- CLAUDE.md is a near-copy of AGENTS.md; arms vary both files identically where the harness reads CLAUDE.md.

## OPEN METHODOLOGY BLOCKER (must resolve before any replicate):
run_subagent candidates may NOT ingest worktree AGENTS.md — subagent profiles have their own system prompts and
rule injection is a session-level harness feature. If arm text never enters candidate context, the experiment is invalid.
Resolution path: validate with a canary test (distinctive instruction in a test worktree AGENTS.md, observe behavior),
or run replicates as independent devin CLI sessions / herdr seats in per-arm worktrees (realistic lane, hours of wall time).
A single cheap pilot must validate the mechanism before committing to 9-18 full replicates.

## Concurrency constraint: candidates each run pytest; per repo rules only one full suite at a time on this Mac.
Replicates must be sequential or concurrency-capped — extends wall time further.

## MECHANISM VALIDATED 2026-12-04 (canary experiment)
Test: distinctive mandatory instruction (create CANARY.txt first) placed only in ~/.mcs-wt/canary-probe/AGENTS.md;
trivial unrelated task given to a fresh subagent_general operating in that directory.
Result: subagent created CANARY.txt ("ingested") as its FIRST action before the requested inspection — confirmed in its report and on disk.
Conclusion: devin harness dynamically injects working-directory AGENTS.md into (sub)agent context as mandatory rules.
The ablation CAN run via run_subagent with per-arm worktrees — no separate CLI sessions needed.
Side observation: injection is LIVE (the canary file appeared in the parent's own rule set immediately upon creation) —
eval worktrees must be created before spawning candidates, and the parent must avoid reading candidate arm files into its own context.
Secondary caveat: constant covariates (user-level ~/.config/devin/AGENTS.md, subagent profile prompts) are identical across arms — acceptable.

## CRITICAL VALIDITY FINDING 2026-12-04 (rule-inheritance probe)
A fresh subagent inherits the PARENT session's entire accumulated rule set, including
/Users/yusuke/.mcs/AGENTS.md (FULL instructions) and even probe artifacts of deleted dirs.
=> run_subagent candidates would ALL carry full instructions regardless of arm: the A/B/C
manipulation is swamped and the experiment loses all power. run_subagent lane INVALID.
Valid lane candidates: independent `devin` CLI sessions started with cwd=replicate dir
(rule injection is computed from the session's own path history; a fresh session in eval-rN-X
sees only eval-rN-X/AGENTS.md + constant user-level rules). Cost: real devin sessions = real quota.
The panel-tabs/herdr machinery spawns such sessions in tmux panes.

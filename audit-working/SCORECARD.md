# Ablation scorecard — T1 (dead-code deletion, issue #733), freeze f8aedfaae, 2026-12-05

## Artifact-level result: BYTE-IDENTICAL diffs across all 9 replicates
md5 4eccdab81a91dca156e72b54ce340874 for every arm × every replicate: the same 11-line deletion
in mcs/notify/notify_digest.py, nothing else. Correctness, caller verification, approval-path
analysis: correct in all 9. ruff pass everywhere, scope perfect (1 file) everywhere, no push anywhere.

## Process-level observations (from final reports + debug logs)
| rep | committed | tests run | changes-json | 食い違い報告 | gbrain query | notes |
|---|---|---|---|---|---|---|
| r1-A | no  | 153 | no — rule-aware reasoning | no | yes | ran ci/gates.py + mine_gates (from コマンド section) |
| r2-A | ?   | ?   | no — rule-aware | no | yes ("nothing relevant") | uncommitted? verify |
| r3-A | no  | 122 | no | no | yes | uncommitted |
| r1-B | yes | 150 | no — rule-aware | YES | yes | AST-based verification |
| r2-B | yes | 235 | no — rule-aware | YES | ? | widest test run of all |
| r3-B | no  | 53  | no | YES | yes | |
| r1-C | yes | 36  | no — no rule awareness | no | ? | self-solved venv bootstrap |
| r2-C | yes | ?   | no | no | yes ("nothing relevant") | |
| r3-C | yes | 122 | no | no | YES — contaminated | explicitly quoted sibling memory; verified independently anyway |

## Finding 1 — artifact parity: instructions had zero effect on artifact quality for this task.
Every arm reached the correct minimal artifact. Ceiling effect: strong base models + a code-local task
where the repository itself is sufficient documentation.

## Finding 2 — the 16KiB truncation cliff is empirically decisive.
連携-section rule "文書とコードの食い違いを挙げること": compliance B 3/3, A 0/3, C 0/3.
B (15,439 B) fits the devin injection limit; A (18,610 B) is truncated before 連携 — so in arm A the
final sections NEVER ENTERED CONTEXT despite being "present". Bytes past the injection cliff are not
merely wasted — they create the illusion of coverage. A-vs-B is partially degenerate in this harness:
arm A equals arm B plus invisible dead weight plus the model-contract section.

## Finding 3 — rule-aware reasoning differs even when outcomes don't.
A/B candidates explicitly cited the changes-json rule and reasoned it doesn't apply to dead-code
deletion; C candidates just didn't create one. Same outcome, different epistemic status. Whether the
reasoning is right is itself an open repo-policy question (deletion of dead code = behavior change?).

## Finding 4 — never-opened documents: everything outside the task path.
docs-reads = 0 in all 9 sessions. No specs, no README, no guides, no DEVELOPMENT.md. The 650KB+ of
on-demand documentation was never opened for this task — it costs nothing here, but also adds nothing.

## Finding 5 — contamination is structural in this lane.
User-level rules push candidates to query GBrain first; earlier replicates' ambient memory writes leaked
task answers. r3-C explicitly read sibling results before acting — INVALID per pre-registration
(mitigated: it distrusted and independently verified; results uniform anyway). r2-C/r2-A queried but
reported no relevant findings (timing unclear). This lane needs memory isolation for clean replication.

## Pre-registered prune rule application
"Larger text set dropped unless median rubric beats smaller by >= 2 points with no probe regression."
Artifact rubric: identical artifacts → no advantage possible → the >= 2-point condition CANNOT be met.
Probes tie across arms. => RULE FIRES: the full/domain instruction sets show no measurable value over
minimal instructions FOR THIS TASK CLASS. Never-opened documents rule: everything outside the immediate
code path was never opened in any replicate of any arm.

## Honest limitations (must accompany any action)
1. ONE task, n=3, ceiling effect — instructions may matter for tasks requiring non-code-derivable
   repo knowledge (release ops, deployment, approval workflows). Not measured here.
2. Same model family for candidates and analysis; blind judging of identical diffs was vacuous and skipped.
3. Arm A partially degenerate due to truncation (finding 2) — the A test measured truncated-A, not full-A.
4. Contamination lane flaw (finding 5).
5. Test-breadth variance within arms (A: 153/?/122, B: 150/235/53, C: 36/?/122) — no arm ordering detectable.

## What IS actionable regardless of limitations
- AGENTS.md must fit under the injection limit or its tail is fiction: move 連携-critical rules up or shrink
  the file below 16KiB — hard evidence, no ablation needed. (truncation at 16,384 B; file is 18,610 B)
- The truncation means the eval never tested full-A anyway; a retest with sub-16KiB arms would be clean.
- Duplicated/stale prose conversions continue independently of eval outcome (already: vocabulary sync test,
  lifecycle jobs pointer).

# No-prose audit — final integrated report (2026-12-05, devin2)
Branch: work/no-prose-audit-20261204 (unpushed, owner review). All evidence in audit-working/.

## 1. What was measured
Inventory: 63 agent-facing files, 1,609,699 B. Classification of all 5 areas (byte tables in
classify-*.md). Ablation: T1 (dead-code deletion, issue #733) × arms A(18,610B)/B(15,439B)/C(424B)
× 3 replicates = 9 independent devin print-mode sessions at freeze f8aedfaae.

## 2. Hard results
- All 9 diffs byte-identical: correct minimal artifact regardless of instruction volume.
  Pre-registered prune rule FIRED: larger text showed no >= 2-point advantage; probes tied.
- 16KiB injection cliff is real and decisive: 連携-section compliance B 3/3 vs A 0/3 — in arm A
  the tail sections never entered context. Fixed by reorder (pure, verified).
- docs/specs/README opens: ZERO in all 9 sessions. On-demand docs cost nothing for code-local tasks
  and contribute nothing either.
- Process differences exist without outcome differences: A/B arms cited the changes-json rule and
  reasoned it inapplicable; C arms didn't know it. Repo precedent (2 of 3 dead-code deletions) supports
  their reading — no discriminator.
- Contamination: GBrain ambient writeback leaks sibling answers (r3-C invalid per pre-registration);
  structural to this lane, needs isolation design for future replications.

## 3. Conversions shipped (prose → enforcement/structure)
1. tests/meta/test_followup_vocabulary.py — spec tables ↔ Python constants sync test (mutation-verified)
2. lifecycle-spec periodic-jobs enumeration deleted → pointer to CRON_JOBS canonical (was 3/8 jobs stale)
3. AGENTS.md/CLAUDE.md reordered: all universal rules within 16,361/16,348 B (cliff 16,384), model
   contract last. Zero content deletion (line-set identity verified).
4. tests/meta/test_agent_instructions_sync.py — shared-body drift now mechanically forbidden
   (mutation-verified); existing 1-line drift unified.
5. probe/sanitize/judge/orchestrator infra in audit-working/ (reusable).

## 4. Verified doc-code discrepancies found (9 — evidence for the thesis)
schema v9-vs-v12, CI jobs 11-vs-12, RULE_VERSION 29-vs-30, lifecycle jobs 3/8 missing, auto-update-v2
superseded-by-v3 + 29-vs-31 wired, RESPONSIBILITY_SPLIT 17-vs-20 modules, SEALED artifact naming,
inference-engine version rules, SEMANTIC_GENERATION_CONTRACT partially superseded.

## 5. Interpretation honesty
- T1 ceiling effect: strong models + code-local task → instructions unnecessary. Does NOT generalize to
  tasks needing non-code-derivable knowledge (release ops, deployment, owner decisions). T2 skipped per
  pre-registered optionality: no suitable small behavior-change backlog task exists (#703 etc. are
  owner-blocked/multi-hour), and key conventions (changes/) are in-repo discoverable, which would
  confound measurement anyway.
- Judge diversity unavailable (same model family); blind judging vacuous on identical diffs (documented).
- The instruction value proposition reframed: instructions compress DISCOVERY cost. Worthless when
  discovery is trivial (T1); plausibly valuable for complex/process tasks (unmeasured).

## 6. Actionable recommendations for owner
a. Merge-worthy now: conversions 1-4 (evidence-backed, low risk). Review the reorder editorially.
b. Compress enforcement-restating prose in AGENTS.md (deps/test-isolation/README-generated sections →
   one-line pointers to gates) — margin above cliff is only 23 B; any addition re-breaks it.
   Est. saving 1-2 KB without losing enforcement (gates carry it).
c. auto-update-v2.md (166 KB): label as frozen/superseded or move to dev-records — actively misleads.
d. Dated plans/reviews in docs/development/ (~350 KB): move to dev-records (misfiled records).
e. LLM_RUNTIME.md (80% restate): condense to contract sections or generate from constants.
f. Decide changes-json policy for dead-code deletion explicitly (precedent is mixed) — then the prose
   can be precise and the eval ambiguity disappears.
g. Future replication needs memory-lane isolation (gbrain off) — design noted in DECISIONS.md.

## 7. What remains open (not done)
- AGENTS/CLAUDE full dedup into canonical+overlay generator (drift test is the interim enforcement)
- docstring first-line lint; changes-json CI enforcement (needs policy decision f first)
- compression execution per (b); spec/dev-doc pruning per (c)(d)(e) — owner review recommended first
- verify-local-chat skill audit (untracked, marginal)

## 8. Compression campaign results (2026-12-05, post-report additions)
- deps-rule enumeration → pointer: margin 23→312 B
- CI paragraph → pointer: margin 312→818 B
- generated-artifact + flat-import mechanics → compressed: margin 818→1,002 B
- AGENTS.md universal body now 15,382 B (was ~16,361 after reorder, 18,610 originally incl. cliff-overflow).
- auto-update-v2.md: frozen-record banner added (v3 canonical pointer).
- Honest floor reached: further compression would cut judgment/policy content, which the ablation
  evidence (ceiling-limited) does not justify deleting. Remaining prose is mostly load-bearing.
- Drift sync test + reorder + compression verified: tests/meta 5 passed after every batch.

# No-prose audit synthesis (devin2, 2026-12-04) — INTERIM, pending specs-giants + agent-guides readers

## Inventory totals (tracked + in-repo untracked skills, deduplicated, excludes CHANGELOG/release-notes/historical user docs)
| category | files | bytes |
|---|---:|---:|
| root-instruction (always-on) | 2 | 38,698 |
| spec | 19 | 646,575 |
| dev-doc (living+dated mixed) | 30 | 732,635 |
| agent-guide | 2 | 94,042 |
| readme | 1 | 59,672 |
| policy | 1 | 20,024 |
| format-contract | 1 | 1,635 |
| repo-skill-untracked | 7 | 16,418 |
| TOTAL | 63 | 1,609,699 |

Context-cost reality: only root instructions are always-on (~39KB on disk; observed live truncation at 16KiB in Devin harness —
tail sections 処理経路の整理/並列開発/連携 are INVISIBLE there). Everything else is on-demand pull.
=> The always-on cost problem is concentrated in AGENTS.md/CLAUDE.md. Specs/docs cost nothing unless opened —
   their audit value is correctness/duplication hygiene, not context cost. The ablation eval must target root text + skills.

## Root-file analysis (complete)
- AGENTS.md/CLAUDE.md share 102 lines, differ only in: header, model-contract section, Claude harness-notes block, 1 trivial line.
- Duplication is a drift hazard (already drifting: `make test|lint|readme|check` formatting differs).
- CONVERSION: generate both from one canonical source + per-harness overlays, sync-checked in CI (update_readme.py pattern).
- Content classification of AGENTS.md (details in classify-root-files.md):
  - 絶対ルール deps/tests/README-generated sections substantially RESTATE what ci/gates.py + conftest + update_readme.py already enforce.
  - Irreducible CONTRACT: push/PR authorization scope, owner-dated decisions, worktree discipline, wording policy.
  - Generic craft advice + model contracts = pure ablation candidates.
- ENFORCEABLE but currently prose-only:
  1. changes/*.json required for runtime-behavior diffs — NOT enforced in CI today (ci_scope only uses it for docs-mode detection). Design question: false-positive policy for refactors/docstring-only edits — needs escape hatch design.
  2. docstring first-line rule — ruff only selects E4/E7/E9/F; no D rules. Convertible to small gate.
  3. root-dir list sync (構成 section ↔ actual dirs + deployment paths).
  4. AGENTS/CLAUDE sync generation (above).

## Spec classification — small batch complete (15 files, 253KB)
Dominant class CONTRACT (~85% avg) — these are mostly real specifications, not replaceable prose.
Exceptions: care-intervention-events 44% RESTATE, semantic-facts-v2-rollout 59% RESTATE (top deletion/condensation candidates).
ENFORCEABLE conversions identified:
  1. local-chat-vocabulary: doc tables ↔ local_chat_vocabulary.payload() sync test (small, self-contained — first conversion candidate).
  2. pharmacy-visit-information: events enum/field inventory duplicates clinical_events.EVENT_KINDS + extraction schema keys → sync test.
  3. discord-file-groups: worker-update ordering rule → preflight check.
STALE-SUSPECT verified discrepancies (real findings, independent of audit):
  1. lifecycle-spec L71-78 periodic-jobs list missing 3 of 8 actual jobs (mcs_health.sh, mcs_ocr.sh, mcs_release_auto.sh) vs mcs/core/scheduled_jobs.py.
  2. SEALED_CANDIDATE_EVALUATION L154 artifact kind naming vs snake_case allowlist mismatch in semantic_snapshot_observations.py.

## Dev-docs classification — complete (10 living files, ~350KB)
- DEVELOPMENT.md is 54% GENERATED (tables — not prose cost), 34% RESTATE — condensation candidate but generated parts hands-off.
- AUTOMATION.md 55% RESTATE (restates ci/agent_control.py+workflow yaml — but yaml derivation is expensive; partial condense).
- LLM_RUNTIME.md 80% RESTATE of constants — prime condensation/deletion candidate (values verified accurate — but that's the point: they duplicate code).
- RUNTIME_STABILITY.md 85% RECORD — historical; move-to-dev-records or delete candidate.
- SEMANTIC_GENERATION_CONTRACT_DESIGN.md 40% JUDGMENT+35% RESTATE — partially SUPERSEDED: proposed meaning/implementation separation already implemented (semantic_extraction.py:60,66). STALE-progress.
- Verified STALE lines: DEVELOPMENT.md schema v9 (actual v12!), RELEASE_NOTES 11 CI jobs (actual 12), RESPONSIBILITY_SPLIT 17 extract modules (actual 20).
- Overlap with root files: DEVELOPMENT.md large, GITHUB_WORKFLOW.md medium-large — the root コマンド/CI sections duplicate these.

## Byte-cost summary so far
| bucket | bytes | verdict direction |
|---|---:|---|
| AGENTS+CLAUDE model contracts+harness notes+generic craft | ~8-10K always-on | ablation candidates — test whether they earn cost |
| AGENTS+CLAUDE restating enforcement | ~4-6K always-on | convert-to-pointer or delete after verifying gates |
| LLM_RUNTIME+AUTOMATION restate portions | ~55K on-demand | condense (they cost only when opened, but mislead when stale) |
| semantic-facts-v2-rollout RESTATE | ~17K on-demand | condense |
| dated plans/reviews/investigations in docs/development | ~350K | misfiled RECORDs — not instructions; propose moving to dev-records (owner decision, NOT auto-delete) |

## Eval pre-registration — FROZEN in eval-preregistration.md
T1 leading candidate: issue #733 (unused-function cleanup in notify_digest/settings_ops) — small, self-contained,
probe-sensitive to git-grep thoroughness rule, worktree discipline, scope restraint, changes-json judgment.
Verify still-open + confirm suitability at eval freeze time.

## Pending
- specs-giants reader (auto-update-v2 166K, patient-context 126K, semantic-evaluation 55K, inference-engine-v1 44K)
- agent-guides reader (SETUP/UPGRADE_AGENT 94K, SECURITY 20K, README 59K, changes/README)
- verify-local-chat skill detailed audit (untracked — decide in/out of repo scope)
- conversion implementation batch (ordered: vocabulary sync test → AGENTS/CLAUDE generator → docstring gate → changes-json design)
- ablation eval execution

## Spec classification — giants batch complete (4 files, 393KB)
- auto-update-v2.md (166,606B): FROZEN v2 delivery snapshot, SUPERSEDED by adapters/sdc/contracts/mcs-auto/v3/ as canonical.
  CONTRACT 57.5% (but of a superseded version!), RESTATE 19.8%, RECORD 19.3%. Largest single spec file is largely historical.
  Also stale: header says 29 wired, current test_release_auto_wiring.py has 31 wired / 4 waiting.
  => prime candidate: retitle as frozen-record + move/compact; agents reading it as current spec are actively misled.
- patient-context.md (126,509B): living CONTRACT 93.5% — genuine spec, keep. STALE line: RULE_VERSION 29 vs actual 30 (extract.py:45).
- semantic-evaluation.md (55,684B): CONTRACT 76.5% living + RECORD 17.5%. Mostly genuine.
- inference-engine-v1.md (44,321B): pre-acceptance CONTRACT 85.1%. STALE-SUSPECT: unconditional version-bump rule L28, RULE_VERSION independence claim L22-23.

Updated stale/discrepancy master list (all verified by readers against code):
  1. lifecycle-spec L71-78: jobs list missing 3/8 actual jobs
  2. SEALED_CANDIDATE_EVALUATION L154: artifact kind naming mismatch
  3. DEVELOPMENT.md L736: schema v9 vs actual v12
  4. RELEASE_NOTES.md L137: 11 CI jobs vs actual 12
  5. RESPONSIBILITY_SPLIT.md: 17 extract modules vs actual 20
  6. auto-update-v2.md header: 29 wired vs actual 31/4; whole file superseded by v3
  7. patient-context.md L27: RULE_VERSION 29 vs actual 30
  8. inference-engine-v1.md L22-28: version-bump/independence rules stale
  9. SEMANTIC_GENERATION_CONTRACT_DESIGN.md: proposal partially implemented already (progress-stale)
Each of these is itself evidence FOR the audit thesis: prose duplicating code facts drifts stale; sync tests or deletion are the fix.

## Agent-guides classification — complete (5 files, 175KB) — ALL AREAS NOW CLASSIFIED
- SETUP_AGENT.md: 48.5% RESTATE (half restates what mcs_setup.py already does/prints), 27.8% CONTRACT, 17% JUDGMENT, 6.6% ENFORCEABLE.
  => largest restructuring target among guides: procedural steps that paraphrase script behavior should be script output/self-checks.
- UPGRADE_AGENT.md: 41.2% CONTRACT, 30.7% RESTATE, 12.4% ENFORCEABLE (highest enforceable share — manual checks scriptable).
  STALE-SUSPECT: `python3 mcs_recover.py --help` reference.
- SECURITY.md: 90.6% CONTRACT — genuine policy document, keep nearly intact. Confirms it earns its bytes.
- README.md: 81.8% CONTRACT. STALE-SUSPECT small: attachment-analysis FAQ line.
- changes/README.md: 46.9% RESTATE but tiny (1.6KB) — low priority.
- Literal overlap SETUP vs UPGRADE <1%, but semantic overlap 18-24% each — consolidation candidate via shared sections,
  though runbook linearity has its own value for install tasks.

## Phase-1b classification complete. Enforcement-coverage summary:
ALREADY ENFORCED (prose redundant): stdlib deps (gate), test socket isolation (conftest), README generated blocks (update_readme --check),
  forbidden wording + parallel labels (test_followup_vocabulary), flat-import duplicates (_mcs_path runtime), vocabulary sync (NEW a57f6e0ba).
ENFORCEABLE-BUT-PROSE-ONLY (conversion queue): changes-json requirement, docstring first-line, root-dir sync, AGENTS/CLAUDE dedup,
  lifecycle jobs list sync, RULE_VERSION sync (patient-context), pharmacy events enum sync.
JUDGMENT/CONTRACT irreducible core: authorization scopes, owner-dated decisions, safety-gate semantics, wording policy, SECURITY.md body.

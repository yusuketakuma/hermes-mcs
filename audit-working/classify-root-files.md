# Root instruction files — claim-level classification (by devin2, 2026-12-04)
# AGENTS.md 18,610 B / CLAUDE.md 20,088 B — 92% similar, shared body ~102 lines.
# Classes: RESTATE / ENFORCEABLE(already-enforced?/convertible?) / JUDGMENT / CONTRACT / RECORD

## AGENTS.md sections

### コード品質と構造設計 (lines 5-8, ~700 B)
- generic clean-code/modularization guidance — NOT repo-specific. JUDGMENT but generic-advice class.
  Ablation candidate: base models do this unprompted; value unproven. No conversion possible.

### Model contract — GPT-6 Astra (10-19, ~1.5 KB)
- meta-instructions for one harness; Devin/Claude read as "reference only". JUDGMENT/meta.
- Cost: paid by every harness including non-GPT ones. Unenforceable by nature.

### System signpost (23-26, ~400 B)
- navigation pointer to README/SECURITY/REPOSITORY_STRUCTURE + agent guides. CONTRACT-ish orientation. Tiny. Keep candidate.

### 絶対ルール (28-46, ~3.5 KB)
- L30-32 push/PR/merge authorization + group exception: CONTRACT (owner policy). Irreducible. Must stay.
- L33-37 stdlib-only deps: ALREADY ENFORCED by ci/gates.py gate_stdlib_only (text admits: "正確な許可リストは ci/gates.py が持つ").
  -> RESTATE-of-enforcement. Shrink to one line pointing at the gate. Conversion: none needed (already enforced).
- L38-39 tests synthetic-only: PARTIALLY enforced (conftest socket blocking per L102). fresh-install exception is CONTRACT.
  -> shrink; the enforcement is structural.
- L40 no patient data/secrets in repo: ENFORCEABLE-convertible? CI secret-scan partially possible but weak. Keep as policy line.
- L41 safety gates (snapshot timestamp/no-redirect/confirm-human): partially enforced by gates (snapshot_readonly etc). Mixed CONTRACT.
- L42-43 wording discipline in output: JUDGMENT, partially testable in view tests. Owner decision 2026-10-08 = CONTRACT element.
- L44 no mechanical split of ledger.py/mcs_adapter.py/semantic_drain.py: RECORD-ish correction from past incident.
  ENFORCEABLE-convertible: trivial lint = forbid new modules named ledger_*/mcs_adapter_* split? Weak. Likely delete-after-encoding-as-test? Debatable.
- L45-46 hermes plugin restart semantics + deployment/ not-applied: operational CONTRACT facts. Irreducible but compact.

### コマンド (48-84, ~4.5 KB)
- command block: entry points — CONTRACT workflow reference (cheaper than deriving from CI yaml). Keep condensed.
- L60 retest policy (owner 2026-10-31): CONTRACT.
- L61-77 worktree discipline + parallel-test exclusion on Mac: CONTRACT/policy. The worktree bash block is operational.
  NOTE: worktree discipline is partially enforceable? Hard. Stays.
- L78 BSD sed note: platform micro-fact. Borderline trivia — ablation candidate (does it change behavior? agents rediscover fast).
- L80-83 CI layout description: RESTATE-able from .github/workflows/ci.yml but cheaper as text. Condense candidate.

### 構成 (86-104, ~4 KB)
- architecture map with ownership semantics. Partially RESTATE of tree, but ownership/boundary semantics are CONTRACT.
  flat-import duplicate detection is runtime-SELF-ENFORCED by _mcs_path.py -> that prose is RESTATE-of-enforcement.
- "第一層ディレクトリを足したらこの節と deployment/ を更新" — ENFORCEABLE-convertible: CI check root dirs vs this list!

### 生成物・変更記録・リリース (106-119, ~2.5 KB)
- README GENERATED rules: ALREADY ENFORCED by update_readme.py --check + CI. RESTATE-of-enforcement partially.
- changes/*.json requirement: CONVERT candidate — verify if CI already requires a changes JSON for runtime diffs (check ci_scope/pr checks).
- docstring first-line rule: ENFORCEABLE-convertible lint (ruff pydocstyle or custom gate).
- release skill pointer: CONTRACT.

### 処理経路の整理 / 並列開発 / 連携 (rest, ~3 KB)
- process consolidation/parallel-dev discipline: JUDGMENT, generic-ish. Ablation candidate.
- agmsg devflow-mcs deprecation note: RECORD — one line, delete candidate once seats no longer exist? Actually prevents harm; tiny.
- 担当:* label semantics: CONTRACT (owner policy).

## CLAUDE.md-unique (20 lines beyond shared body)
- Model contract Fable + harness notes (model selection per role, Haiku test execution, compaction discipline):
  harness-specific operational CONTRACT/JUDGMENT. Claude-only value; costs nothing in non-Claude harnesses ONLY if they skip it (they don't — it's in the file they read).

## Structural findings
1. Two root files share ~102 lines but are edited independently -> drift risk. CONVERT: generate both from one canonical source with per-harness overlay blocks, enforced by a sync check script (same pattern as update_readme.py).
2. Much prose describes what gates.py already enforces -> shrink to pointers.
3. Root files exceed the 16 KiB rule-injection truncation limit (observed live: rule system truncated AGENTS.md at 16384 B and dropped CLAUDE.md entirely) -> byte cost is real, truncation means tail sections (連携!) are effectively invisible in some harnesses.

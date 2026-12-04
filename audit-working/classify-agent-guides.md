# Agent-facing guide prose classification

Audit target versions: `/Users/yusuke/.mcs` checkout matching `origin/main` at review time. Byte counts are file bytes. Class percentages are approximate: mixed sections were split into non-overlapping line spans; headings and blank lines were assigned to the adjacent claim group.

Class use here:

- `CONTRACT`: deterministic operational procedure, acceptance gate, invariant, or user-facing behavioral/policy contract for which this document is the source of truth.
- `JUDGMENT`: human authorization, legal/compliance judgment, risk acceptance, or context-dependent operational choice.
- `RESTATE`: behavior, schema, output, or commands already owned more precisely by code/scripts/types.
- `ENFORCEABLE`: prose currently asking the agent to hand-check or hand-route something that a script/test could check mechanically; the justification names the automation.
- `RECORD`: provenance, acceptance status, or historical narrative.
- `STALE-SUSPECT`: concrete contradiction with current repository reality.

## Byte-class summary

| file | bytes | RESTATE | CONTRACT | ENFORCEABLE | JUDGMENT | RECORD | STALE-SUSPECT |
|---|---:|---:|---:|---:|---:|---:|---:|
| docs/guides/SETUP_AGENT.md | 43129 | 20932 / 48.5% | 11994 / 27.8% | 2866 / 6.6% | 7337 / 17.0% | 0 / 0% | 0 / 0% |
| docs/guides/UPGRADE_AGENT.md | 50913 | 15654 / 30.7% | 20993 / 41.2% | 6334 / 12.4% | 7865 / 15.4% | 0 / 0% | 67 / 0.1% |
| SECURITY.md | 20024 | 86 / 0.4% | 18135 / 90.6% | 0 / 0% | 1532 / 7.7% | 271 / 1.4% | 0 / 0% |
| README.md | 59672 | 2757 / 4.6% | 48813 / 81.8% | 2123 / 3.6% | 4103 / 6.9% | 1531 / 2.6% | 345 / 0.6% |
| changes/README.md | 1635 | 766 / 46.9% | 446 / 27.3% | 0 / 0% | 423 / 25.9% | 0 / 0% | 0 / 0% |

## docs/guides/SETUP_AGENT.md — section/claim classification

| file | section | class | one-line justification |
|---|---|---|---|
| docs/guides/SETUP_AGENT.md | L1-14 title/orientation | CONTRACT | Guide selection, scope, unified entry, and no-new-clone routing are runbook-owned operating instructions. |
| docs/guides/SETUP_AGENT.md | L15-31 LINE WORKS note | RESTATE | `docs/guides/LINEWORKS.md` plus `lineworks_adapter` already own init/check/run/service behavior; keep a pointer, not a parallel summary. |
| docs/guides/SETUP_AGENT.md | L32-63 §0 execution contract | JUDGMENT | Approval scope, what is undecided, existing-state protection, and when to stop are contextual authorization judgments. |
| docs/guides/SETUP_AGENT.md | L64-85 §0-1 secret protocol | CONTRACT | Secret intake through tty/user terminal and the no-argv/no-chat boundary are canonical human procedure. |
| docs/guides/SETUP_AGENT.md | L86-112 question-screen guide | RESTATE | `mcs/ops/setup/setup_wizard.py` and `mcs/ops/mcs_setup.py` own prompts, defaults, courses, and API-key flow. |
| docs/guides/SETUP_AGENT.md | L113-154 Phase 1 preflight | RESTATE | `install.sh --preflight` already performs and prints these checks and remedies (`install.sh:1297-1600`). |
| docs/guides/SETUP_AGENT.md | L155-160 existing config decision | JUDGMENT | Preserve, resume, reconfigure, or investigate depends on ownership, user intent, and unknown file state. |
| docs/guides/SETUP_AGENT.md | L161-177 Phase 2 mode choice | JUDGMENT | Hermes versus standalone is a user operating-model choice, not a mechanical correctness check. |
| docs/guides/SETUP_AGENT.md | L178-190 install invocation | CONTRACT | The ordered `--mode hermes` dry-run/install invocation is the canonical execution procedure. |
| docs/guides/SETUP_AGENT.md | L191-196 install output interpretation | RESTATE | `install.sh` already reports completion, interruption, and resume commands. |
| docs/guides/SETUP_AGENT.md | L197-208 manual artifact checks | ENFORCEABLE | Add an installer postcheck or `mcs setup check --probe install` that verifies venv, plugin symlink, LLM endpoint, and recovery repo path. |
| docs/guides/SETUP_AGENT.md | L209-217 install failure semantics | RESTATE | Failure-stage text, resume behavior, and `install_progress.json` are already owned by `install.sh`. |
| docs/guides/SETUP_AGENT.md | L218-236 notify destination choice | JUDGMENT | Slack/Discord/LINE WORKS/off and treatment of existing jobs depend on user authorization and operating policy. |
| docs/guides/SETUP_AGENT.md | L237-259 Slack preparation | RESTATE | Init schema and `mcs/ops/setup/slack_channel_setup.py` already own required IDs, channel creation, holds, and mcslog separation. |
| docs/guides/SETUP_AGENT.md | L260-288 Discord preparation | CONTRACT | External Developer Portal bot creation, permissions, and ID collection are irreducible manual operations. |
| docs/guides/SETUP_AGENT.md | L289-324 init invocation and mode | CONTRACT | Interactive/noninteractive init command shape and the secret boundary are canonical setup procedure. |
| docs/guides/SETUP_AGENT.md | L325-334 corrupt config handling | RESTATE | `mcs/ops/mcs_setup.py` already enforces unreadable-config stop/backup conditions and prints the choice. |
| docs/guides/SETUP_AGENT.md | L335-348 post-init file checks | ENFORCEABLE | Replace the Python/ls/security snippet with machine-checked config parse, `.env` mode, and Keychain presence in `mcs setup check`. |
| docs/guides/SETUP_AGENT.md | L349-352 optional-feature prompt | RESTATE | `setup_wizard.wizard_optional_features` owns terminal detection, default, and `mcs setup features` behavior. |
| docs/guides/SETUP_AGENT.md | L353-364 services rerun decision | ENFORCEABLE | `mcs setup check` can emit one machine-readable `services-rerun-needed` state instead of the agent inferring necessity. |
| docs/guides/SETUP_AGENT.md | L365-383 service verification | ENFORCEABLE | `mcs/ops/services/service_contract.py` can validate exact launchd/cron ownership; manual grep/counting is brittle. |
| docs/guides/SETUP_AGENT.md | L384-392 manual Slack fallback | CONTRACT | Direct Hermes config mutation is the documented exceptional fallback when `init` cannot be used. |
| docs/guides/SETUP_AGENT.md | L393-432 check/doctor interpretation | RESTATE | `mcs/ops/mcs_setup.py:549-588` already orders errors and remedies; `setup_doctor.py` owns diagnostic scope/exit semantics. |
| docs/guides/SETUP_AGENT.md | L433-440 browser/login/account model | JUDGMENT | Human login, approval for real data, account model, and multi-user-CDP risk require context and authorization. |
| docs/guides/SETUP_AGENT.md | L441-455 first collection smoke test | CONTRACT | Approved real-data collection plus status/notification evidence is the canonical acceptance procedure. |
| docs/guides/SETUP_AGENT.md | L456-475 standalone install/check | CONTRACT | Exact standalone install commands, interpreter, check, and host-status validation are operational procedure. |
| docs/guides/SETUP_AGENT.md | L476-495 standalone caveats | RESTATE | Repeats §0, `STANDALONE.md`, `LINEWORKS.md`, and `mcs_standalone` ownership already implemented in code. |
| docs/guides/SETUP_AGENT.md | L496-499 Phase 7 gate | CONTRACT | The postinstall completion gate is runbook-owned acceptance policy. |
| docs/guides/SETUP_AGENT.md | L500-507 postinstall mechanism | RESTATE | `mcs/ops/setup/postinstall_watch.py` already implements polling, stable-count logic, and agent repair briefs. |
| docs/guides/SETUP_AGENT.md | L508-511 completion precondition | CONTRACT | “Do not report setup complete before postinstall exit 0” is a canonical acceptance rule. |
| docs/guides/SETUP_AGENT.md | L512-519 external-AI status | RESTATE | `mcs/ops/mcs_compliance.py` already exposes pending/acknowledged/not_required/unreadable status and ledger preconditions. |
| docs/guides/SETUP_AGENT.md | L520-526 facility confirmation | JUDGMENT | Contract terms, foreign-third-party basis, and patient notice require responsible-facility human judgment. |
| docs/guides/SETUP_AGENT.md | L527-537 acknowledge/replay procedure | CONTRACT | Receipted `--confirm-human` execution and command-id replay are canonical operational procedure. |
| docs/guides/SETUP_AGENT.md | L538-559 completion report | CONTRACT | Required completion evidence and residual-task reporting format are guide-owned. |

## docs/guides/UPGRADE_AGENT.md — section/claim classification

| file | section | class | one-line justification |
|---|---|---|---|
| docs/guides/UPGRADE_AGENT.md | L1-4 uv prerequisite | RESTATE | `install.sh` already validates/installs uv and emits the `--no-brew` remedy (`install.sh:1326-1331`, `1491-1498`). |
| docs/guides/UPGRADE_AGENT.md | L5-9 credential file permission audit | ENFORCEABLE | Add update/doctor preflight that scans `.env` ownership/type/size/mode and prints exact chmod targets; `mcs_util.py` already implements weak-file rejection. |
| docs/guides/UPGRADE_AGENT.md | L10-12 budget confirmation | JUDGMENT | Daily/monthly cloud spend is owner risk acceptance even though defaults are code-defined. |
| docs/guides/UPGRADE_AGENT.md | L13-15 settings migration/API keys/lanes | RESTATE | `provider_settings.py`, `mcs_setup.py`, and service definitions already own migration, key command, and three-lane worker shape. |
| docs/guides/UPGRADE_AGENT.md | L16-17 stamps/patient context/drug policy | JUDGMENT | Stamp enablement, patient-context exposure, and drug-dictionary acceptance depend on facility policy. |
| docs/guides/UPGRADE_AGENT.md | L18-19 CSDC defaults | RESTATE | `mcs setup features` and service configuration already encode CSDC defaults and stop behavior. |
| docs/guides/UPGRADE_AGENT.md | L20-23 Python/runtime migration rule | CONTRACT | Python 3.10 entry versus 3.14 runtime and interrupted-migration stop conditions are canonical compatibility policy. |
| docs/guides/UPGRADE_AGENT.md | L24-25 Hermes pin/custom checkout | RESTATE | The pin is already in `install.sh:795`, and `scripts/mcs_upgrade.py` validates `--keep-hermes-checkout`. |
| docs/guides/UPGRADE_AGENT.md | L26-30 purpose/orientation | CONTRACT | Document scope and the setup-versus-upgrade boundary are canonical routing instructions. |
| docs/guides/UPGRADE_AGENT.md | L31-42 §0 execution contract | JUDGMENT | Update authorization, dirty-state ownership, downtime disclosure, and stop/escalate decisions are contextual. |
| docs/guides/UPGRADE_AGENT.md | L43-44 target-version-code rule | CONTRACT | “Always run the target version’s updater” is a canonical safety invariant. |
| docs/guides/UPGRADE_AGENT.md | L45-54 repo/mode/Python identification | ENFORCEABLE | Add `mcs upgrade-locate` or doctor output that resolves repo_path/shim/plugin symlink/config and prints REPO/runtime/PY; `mcs_cli.py` already owns runtime selection. |
| docs/guides/UPGRADE_AGENT.md | L55-71 standalone interactive update flow | RESTATE | `mcs update`/`scripts/mcs_upgrade.py` already present the plan, confirmation, reinstall carry-over, and refusal conditions. |
| docs/guides/UPGRADE_AGENT.md | L72-75 standalone verification limits | JUDGMENT | Deciding whether real connection, notification arrival, and collection restart are acceptable requires operational judgment. |
| docs/guides/UPGRADE_AGENT.md | L76-87 target launcher extraction/plan | CONTRACT | Fetching the target tag’s updater into a private temp dir and planning without checkout mutation is canonical bootstrap procedure. |
| docs/guides/UPGRADE_AGENT.md | L88-101 plan JSON field explanations | RESTATE | `mcs/ops/update/update_planning.py` and the JSON schema own these fields and can generate/reference them. |
| docs/guides/UPGRADE_AGENT.md | L102-113 recovery_python remediation | CONTRACT | Owner-approved selection of a safe independent Python and migration stop conditions are canonical recovery policy. |
| docs/guides/UPGRADE_AGENT.md | L114-141 local candidate procedure | CONTRACT | Candidate/base SHA pinning, no-network verification, receipted apply, and no-bypass constraints are deterministic procedure. |
| docs/guides/UPGRADE_AGENT.md | L142-148 candidate production judgment | JUDGMENT | How long to observe production, whether it is releasable, and how to treat publication ancestry are release judgments. |
| docs/guides/UPGRADE_AGENT.md | L149-154 blocker loop | ENFORCEABLE | The wrapper can mechanically re-plan until `blockers=[]` and expose a blocker-empty gate. |
| docs/guides/UPGRADE_AGENT.md | L155-160 contextual blockers | JUDGMENT | Dirty tree, interrupted update, restore consent, and missing runtime require owner/context decisions. |
| docs/guides/UPGRADE_AGENT.md | L161-163 capacity/model blockers | ENFORCEABLE | Disk requirements and valid local-model names can be checked directly by update preflight/install validation. |
| docs/guides/UPGRADE_AGENT.md | L164-169 lineage/schema/mode blockers | JUDGMENT | Fast-forward exceptions, collisions, downgrade policy, auto-update policy, and legacy routing need owner decisions. |
| docs/guides/UPGRADE_AGENT.md | L170-180 reinstall/recovery blocker procedures | CONTRACT | Exceptional reinstall/recovery sequences and terminal stop handling are canonical operations. |
| docs/guides/UPGRADE_AGENT.md | L181-199 §3-A recovery-monitor migration | CONTRACT | Ordered stop, reinstall, hash/generation verification, and no-resume ambiguity rules are high-risk deterministic procedure. |
| docs/guides/UPGRADE_AGENT.md | L200-205 approval presentation | JUDGMENT | Whether the presented version, route, downtime, and notes are acceptable is owner authorization. |
| docs/guides/UPGRADE_AGENT.md | L206-250 install-args migration internals | RESTATE | Update/install-options machinery already owns locking, pending files, copying, validation, and stop behavior; this is not an agent checklist. |
| docs/guides/UPGRADE_AGENT.md | L251-252 schema/restart impact | JUDGMENT | Schema migration and restart impact affect approval of downtime/data risk. |
| docs/guides/UPGRADE_AGENT.md | L253-267 apply invocation | CONTRACT | Exact apply/reinstall command shape and install-arg forwarding are canonical execution procedure. |
| docs/guides/UPGRADE_AGENT.md | L268-275 apply pipeline internals | RESTATE | `mcs/ops/update/update_apply.py` already implements lock, backup, merge, service sync, migration, verification, and rollback ordering. |
| docs/guides/UPGRADE_AGENT.md | L276-286 Slack channel postupdate behavior | RESTATE | `slack_channel_setup.py` already owns mcslog completion, holds, discard flow, and patient/system separation. |
| docs/guides/UPGRADE_AGENT.md | L287-304 postupdate restart/process verification | ENFORCEABLE | Add a postupdate verifier for gateway receipt, adapter restart, worker start identity, status/check/replan noop, and temp-dir cleanup. |
| docs/guides/UPGRADE_AGENT.md | L305-312 recovery state recognition | RESTATE | `mcs_update.py recover` and recovery report/state files already encode interrupted-update recognition and completion. |
| docs/guides/UPGRADE_AGENT.md | L313-325 recovery guardrails | CONTRACT | No-bypass preservation, Hermes/runtime identity checks, and stop conditions are canonical safety policy. |
| docs/guides/UPGRADE_AGENT.md | L326-336 rollback failure handling | CONTRACT | Escalation, restore holds, writer restart constraints, and no forced marker deletion are deterministic recovery rules. |
| docs/guides/UPGRADE_AGENT.md | L337-341 rollback/install-failure decision | JUDGMENT | Whether to roll back after observed problems and how to resolve installer failures require owner approval and context. |
| docs/guides/UPGRADE_AGENT.md | L342-356 v1.0.0-1.0.2 manual path | CONTRACT | Conditional legacy stop/backup/merge/reinstall/rollback procedure remains canonical for those versions. |
| docs/guides/UPGRADE_AGENT.md | L357-367 completion report | CONTRACT | Required update evidence and unresolved-operation reporting format are guide-owned. |
| docs/guides/UPGRADE_AGENT.md | L368-374 Japanese CLI surface | RESTATE | `scripts/mcs_upgrade.py` help/output already owns Japanese guide behavior and JSON compatibility. |
| docs/guides/UPGRADE_AGENT.md | L375-375 recovery-help invocation | STALE-SUSPECT | Says plain `python3`; `deployment/recovery/mcs_recover.py:7-10` says use recorded recovery Python as `PY -I -B` and not standard python3. |
| docs/guides/UPGRADE_AGENT.md | L376-379 help safety notes | RESTATE | argparse/help behavior is implemented and covered by recovery tests; no prose hand-check is needed. |

## SECURITY.md — section/claim classification

| file | section | class | one-line justification |
|---|---|---|---|
| SECURITY.md | L1-13 data handling prohibitions | CONTRACT | Canonical policy for PHI/secrets/output that must never enter the repository. |
| SECURITY.md | L14-14 hygiene enforcement note | RESTATE | `.gitignore` and CI hygiene already mechanically inspect tracked-file contamination. |
| SECURITY.md | L15-16 operator as final defense | JUDGMENT | Recognizing contextually sensitive material before commit remains human judgment. |
| SECURITY.md | L17-40 core collection/network/stamp boundaries | CONTRACT | Canonical security invariants for read gates, redirect/proxy exceptions, stamp write, and evidence preservation. |
| SECURITY.md | L41-44 CDP multi-user boundary | JUDGMENT | Whether a Mac is single-user and acceptable for automatic login is an operational risk decision. |
| SECURITY.md | L45-90 adapter/runtime/network/AI-key boundaries | CONTRACT | Canonical security policy for local/remote adapters, secret files, notification content, external AI, and human receipts. |
| SECURITY.md | L91-95 auto-update trust boundary | JUDGMENT | Enabling `update.mode=auto` is explicit acceptance of remote-code-execution trust. |
| SECURITY.md | L96-105 recovery and analysis limits | JUDGMENT | Backup media, key escrow, retention, and acceptance of incomplete analysis are operational risk judgments. |
| SECURITY.md | L106-109 constraints provenance | RECORD | “Moved from README” is document-history metadata, not operative policy. |
| SECURITY.md | L110-131 detailed functional/operational limits | CONTRACT | Canonical limits for rollup, attachments/OCR, oversize input, backup/restore, and quality metrics. |
| SECURITY.md | L132-135 AI section provenance | RECORD | “Moved from README” is document-history metadata. |
| SECURITY.md | L136-177 AI use and data destinations | CONTRACT | Canonical data-flow/policy contract for local AI, Jev, Anthropic/OpenAI, export, and audit constraints. |
| SECURITY.md | L178-183 vulnerability reporting | CONTRACT | Canonical reporting channel and prohibition on including real data/secrets. |

## README.md — section/claim classification

`README.md` generated content: only the release block at L481-485 (`<!-- BEGIN GENERATED:release -->` through `<!-- END GENERATED:release -->`) is generated in this file by `scripts/development/update_readme.py`. That script documents other generated block types, but they target `docs/development/DEVELOPMENT.md`, not this README.

| file | section | class | one-line justification |
|---|---|---|---|
| README.md | L1-14 title/product introduction | CONTRACT | User-facing product scope and high-level behavior are canonical positioning/contract. |
| README.md | L15-22 AI-agent routing table | ENFORCEABLE | Add `mcs agent-route`/doctor logic that inspects config, repo_path, updater state, and prints the correct guide/section. |
| README.md | L23-25 standalone/existing-environment routing | ENFORCEABLE | Mode and existing-checkout state are mechanically detectable; the same route command could enforce no-new-clone. |
| README.md | L26-27 secret/approval/session instructions | JUDGMENT | Secret handling is fixed, but the scope of collection/notification/read-mark/service authorization requires judgment. |
| README.md | L28-38 collection cadence and notices | CONTRACT | User-facing operating behavior and privacy warning are canonical product contract. |
| README.md | L39-52 Slack screen overview | CONTRACT | User-facing UX/data contract, not an agent operational checklist. |
| README.md | L53-60 confirmation/owner card | CONTRACT | Canonical interpretation boundary for confirmation, ownership, and stamps. |
| README.md | L61-68 operation menu | CONTRACT | User-facing operation/visibility contract. |
| README.md | L69-79 task input/confirmation | CONTRACT | Canonical human-confirmation workflow. |
| README.md | L80-87 thread task state | CONTRACT | Canonical task-state semantics. |
| README.md | L88-101 patient information/search | CONTRACT | Canonical provisional-aggregation, source, privacy, and cloud-use contract. |
| README.md | L102-109 thread/evidence display | CONTRACT | User-facing display and evidence-boundary contract. |
| README.md | L110-115 homecare introduction/status | RECORD | “In development / not recommended” is current acceptance status rather than procedure. |
| README.md | L116-121 pre-visit patient view | CONTRACT | User-facing homecare screen/data contract. |
| README.md | L122-136 visit schedule/recording | CONTRACT | User-facing workflow and role requirement contract. |
| README.md | L137-159 ledger/prescription editing | CONTRACT | User-facing ledger, conflict, staff, and read-only MCS-boundary contract. |
| README.md | L160-197 Discord/LINE WORKS examples | CONTRACT | User-facing channel-specific delivery/task contract. |
| README.md | L198-239 capabilities | CONTRACT | Canonical product behavior and interpretation limits. |
| README.md | L240-243 optional local-support acceptance preamble | JUDGMENT | Acceptance, authorization, external GET, deployment, and key custody require explicit risk decisions. |
| README.md | L244-257 optional local-support table | CONTRACT | Canonical entry points, applicability, and opt-in constraints for local support features. |
| README.md | L258-315 use-case selection | CONTRACT | User-facing workflow guidance and interpretation limits. |
| README.md | L316-318 quickstart prerequisites | ENFORCEABLE | `install.sh --preflight` already mechanically checks OS, user, CLT, brew, disk, and related prerequisites. |
| README.md | L319-321 initial acceptance-candidate status | RECORD | Current acceptance-candidate/verification status is release state, not procedure. |
| README.md | L322-329 quickstart command block | CONTRACT | Minimal canonical install command sequence. |
| README.md | L330-333 setup diagram provenance | RECORD | Notes that the diagram is illustrative rather than measured/actual evidence. |
| README.md | L334-337 installer behavior explanation | RESTATE | `scripts/mcs`, `install.sh`, and setup wizard already own mode prompts, defaults, and resume text. |
| README.md | L338-338 browser login/external-AI acknowledgment | JUDGMENT | Human login plus facility contract/notice confirmation are irreducible. |
| README.md | L339-340 update pointer | CONTRACT | Canonical routing to target-version update procedure. |
| README.md | L341-351 AI delegation prompt | CONTRACT | User-facing canonical prompt/template and completion expectations. |
| README.md | L352-361 quickstart next-links | CONTRACT | Navigation/index contract for setup documentation. |
| README.md | L362-366 doctor diagnostic behavior | RESTATE | `mcs_setup.py doctor`/`setup_doctor.py` own probes, share output, and diagnostic semantics. |
| README.md | L367-435 architecture and information destinations | CONTRACT | Canonical user-facing data-flow, privacy, processing-limit, and cloud-use contract. |
| README.md | L436-439 human-judgment boundary preamble | JUDGMENT | Record absence and operational significance require human contextual judgment. |
| README.md | L440-447 technical human-boundary rules | CONTRACT | Canonical deterministic gates for read marking, stamps, access logs, attachments, network, and synthetic fixtures. |
| README.md | L448-459 FAQ: AI decision authority | JUDGMENT | The point is that clinical/operational interpretation cannot be mechanized. |
| README.md | L460-467 FAQ: attachment analysis | STALE-SUSPECT | Blanket “no semantic analysis” contradicts optional OCR in README L414-419, SECURITY L112, and `mcs/extract/attachment_ocr.py:1`. |
| README.md | L468-478 FAQ: backup sufficiency | JUDGMENT | Offsite media, escrow, drills, and restore authorization are operational risk judgments. |
| README.md | L479-485 generated release block | RESTATE | GENERATED:release; regenerated from release metadata by `scripts/development/update_readme.py`. |
| README.md | L486-490 post-release config/candidate review | JUDGMENT | Duplicate/invalid config can be linted, but semantic-candidate re-evaluation/re-approval is human judgment. |
| README.md | L491-507 documentation index | CONTRACT | Canonical navigation/index of current user, operations, specs, and development documents. |
| README.md | L508-509 release/dev records caveat | RECORD | Explicitly frames those records as historical evidence. |
| README.md | L510-515 license | JUDGMENT | External use depends on legal/contractual interpretation and individual written agreements. |

## changes/README.md — section/claim classification

| file | section | class | one-line justification |
|---|---|---|---|
| changes/README.md | L1-7 requirement to add fragments | CONTRACT | Canonical policy that runtime-behavior changes need a same-commit Japanese change record. |
| changes/README.md | L8-19 JSON example | RESTATE | Required keys/types/shape are machine-owned by `scripts/development/release_notes.py:88-116`; the example can be generated/validated. |
| changes/README.md | L20-20 category enum | RESTATE | Enum membership is already validated by `release_notes.py:92-93`. |
| changes/README.md | L21-21 upgrade-field semantics | JUDGMENT | Required operations, defaults, targets, and applicability need product/operations judgment. |
| changes/README.md | L22-22 refs requirement | RESTATE | Presence and allowed forms are already validated by `release_notes.py:106-110`. |
| changes/README.md | L23-24 measured-number/evidence rule | JUDGMENT | Whether a performance/accuracy claim has adequate measurement is evidence judgment. |
| changes/README.md | L25-26 archive behavior | RESTATE | Build/archive movement is implemented by `scripts/development/release_notes.py`. |
| changes/README.md | L27-28 version-number impact | JUDGMENT | Version bump significance requires assessment of feature and public-contract impact. |

## Duplication: SETUP_AGENT.md versus UPGRADE_AGENT.md

Exact textual duplication is low. A 20-character normalized-shingle comparison shared under 1% of each file’s shingles; the only close passages are boilerplate purpose text and command-shaped `--confirm-human` examples. Copy/paste is not the main issue.

Semantic duplication is material: roughly 8-10 KB of SETUP_AGENT (about 19-23%) and 9-12 KB of UPGRADE_AGENT (about 18-24%) cover counterpart topics, usually with different depth and version-specific caveats:

| duplicated topic | SETUP location | UPGRADE location | assessment |
|---|---|---|---|
| execution contract, approval reuse, state protection, secret boundary | §0, §0-1 | preface, §0 | Keep one shared contract or have UPGRADE link to SETUP as it already does for secrets. |
| Python interpreter separation, installer/preflight/failure semantics | Phase 1, Phase 3 | old-runtime note, §1, §2, §3 | Much of UPGRADE’s detail is internal updater/install behavior rather than agent action. |
| install opt-out discovery and reinstall carry-over | Phase 1/3/6 | §2, §4, §5 | UPGRADE owns migration edge cases, but large parts are restatements of update machinery. |
| service/check/doctor/gateway/LINE WORKS verification | Phase 5, Phase 7 | §1-A, §6, §7 | Both ask agents to hand-verify states that service inventory/postupdate checks could report. |
| Slack `mcslog` creation/holds and patient/system separation | Phase 4-2 | §6 | Same behavior described twice; implementation is `slack_channel_setup.py`. |
| completion/report evidence | §7-3 | §9 | Different required fields, but both manually assemble facts that successful commands already expose. |

## Concrete stale-suspect evidence and non-findings

- STALE-SUSPECT: `docs/guides/UPGRADE_AGENT.md:375` says `python3 ~/.mcs-recovery/mcs_recover.py --help`; `deployment/recovery/mcs_recover.py:7-10` explicitly requires the recorded recovery Python (`PY -I -B`) and says not to use standard `python3`.
- STALE-SUSPECT: `README.md:463` says attachments receive no semantic analysis without qualification; README L414-419, `SECURITY.md:112`, and `mcs/extract/attachment_ocr.py:1` establish optional local OCR/text extraction.
- No missing local Markdown links were found in the five audited files.
- The Hermes companion pin in UPGRADE_AGENT L24 is not stale evidence: the same commit appears in `install.sh:795`. The bridge commit in UPGRADE_AGENT L127 exists as a commit object in this repository.
- No concrete stale contradiction was established in SETUP_AGENT.md, SECURITY.md, or changes/README.md.

## Highest-value enforceability opportunities

1. Agent routing: one `mcs agent-route` command deriving new/resume/update/interrupted state and printing the exact guide/section.
2. Credential-file lint: update preflight/doctor check for `.env` owner, type, size, symlink status, and mode with exact safe remediation.
3. Installer/postinstall machine verdict: installer or `mcs setup check` verifies interpreter, plugin link, LLM endpoint, recovery path, service inventory, and emits machine-readable facts.
4. Upgrade blocker remedies: attach stable `remedy` objects or generated tables to `plan` output instead of maintaining a prose token-to-action lookup.
5. Postupdate verifier: one command checking update status, `check`, re-plan noop, gateway restart receipt, adapter restarts, and worker identity/start time.

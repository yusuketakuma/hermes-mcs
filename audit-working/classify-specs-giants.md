# Giant docs/specs classification — 2026-12-04

Scope: the four requested large files in `/Users/yusuke/.mcs` (live checkout):

- `docs/specs/auto-update-v2.md` — 166,606 bytes, 2,220 lines
- `docs/specs/patient-context.md` — 126,509 bytes, 311 lines (many very long lines)
- `docs/specs/semantic-evaluation.md` — 55,684 bytes, 447 lines
- `docs/specs/inference-engine-v1.md` — 44,321 bytes, 351 lines

Classes are mutually exclusive per section or coherent claim group. Line numbers are current-checkout boundaries. Byte shares are rough estimates computed from the line ranges assigned below; blank lines are negligible. `CONTRACT` is used for the document's normative contract inside its declared scope, even when the file-level note says that scope is frozen or superseded. `RESTATE` is reserved for prose whose better source is code, schema, fixtures, or tests. `ENFORCEABLE` means a precise rule still appears to need a machine gate rather than more prose. `STALE-SUSPECT` is used only where a concrete contradiction or missing referenced artifact was found.

Verification notes:

- auto-update: `adapters/sdc/contracts/mcs-auto/v3/contracts/README.md:3` says the CSDC v3 contract bundle is canonical and the MCS copy is a byte-identical mirror. `adapters/sdc/release_auto_contract.py:1-4,16,22,26-33` loads `contracts-v3.schema.json`, uses `MCS-AUTO-v3`, and defines v3 purposes. `adapters/sdc/contracts/mcs-auto/v3/07_CSDC_BACKEND.md:26` fixes eleven `/v3/mcs/releases/...` device POST paths, including health and consent paths absent from the v2 table. `contracts/contracts-v2.schema.json` does not exist in this repo. `docs/dev-records/auto-update-v2-task-map.md:7-18` records that the v2 machine-readable package files were never received. `tests/ops/test_release_auto_wiring.py:41-57` currently pins 31 wired v3 modules plus 4 waiting modules.
- patient-context: `mcs/core/inference_version.py:9` still has `LLM_EXTRACT_VERSION = 11` and `mcs/extract/llm/extract_llm_source_contract.py:103` still has `PATIENT_CONTEXT_VERSION = 4`, but `mcs/extract/rules/extract.py:45` now has `RULE_VERSION = 30`, not 29.
- inference-engine: `docs/development/INFERENCE_ENGINE_UPGRADE_PLAN_20261115.md:442-445` explicitly lists document/code mismatches, including RULE_VERSION independence. `:475-478` records owner decision O1 that public version 1.0 stays while internal generations advance, and `docs/development/BLK_X_PLAN_V3_20261117.md:671` says this interpretation is still not reflected in the spec.
- semantic-evaluation: `evaluation/request_following_review_manifest.json` still says `human_review_status: pending`, `case_count: 220`, and `promotion_eligible: false`, so the pending-assets status was not marked stale. The file is not mostly a measurement log: most bytes define evaluator, lifecycle, blind-review, migration, delivery, or acceptance contracts.

## Section classifications

### docs/specs/auto-update-v2.md

docs/specs/auto-update-v2.md | title/status L1-6 | RECORD | Dated 2026-11-10 delivery snapshot and then-current implementation status.
docs/specs/auto-update-v2.md | wiring-status note L7 | STALE-SUSPECT | The note's 2026-11-25 “current” census says 29 wired modules, while `tests/ops/test_release_auto_wiring.py` now pins 31; the test is the better source.
docs/specs/auto-update-v2.md | Codex handoff scope L13-20 | RECORD | Historical agent handoff for a task whose implementation has already advanced.
docs/specs/auto-update-v2.md | reading order L21-34 | STALE-SUSPECT | It directs agents to machine files such as `contracts/contracts-v2.schema.json` that are absent; the task map says they were never received.
docs/specs/auto-update-v2.md | first work L35-43 | RECORD | “First” implementation steps are no longer the current entry point after the v3 implementation.
docs/specs/auto-update-v2.md | prohibitions/blockers L44-52 | JUDGMENT | External-permission and backend-uncertainty constraints require operational judgment, though many echo repo-wide rules.
docs/specs/auto-update-v2.md | completion report instructions L53-63 | RECORD | Handoff/reporting procedure for the original delivery task.
docs/specs/auto-update-v2.md | SPEC title and baseline L64-70 | RECORD | Versioned document frame and dated baseline, not itself a behavioral rule.
docs/specs/auto-update-v2.md | 1. decisions L71-89 | CONTRACT | Owner architecture decisions: GitHub distribution, SDC control, signed grants, no backend assumption in this repo.
docs/specs/auto-update-v2.md | 2. required revisions from old spec L90-104 | RECORD | Explicit delta/migration note explaining how this delivery changed the prior design.
docs/specs/auto-update-v2.md | 3. normal-auto permission class L105-119 | CONTRACT | Owner policy for code-only compatible updates and the required compatibility evidence.
docs/specs/auto-update-v2.md | 4. non-goals L120-125 | CONTRACT | Negative scope decisions for automatic update behavior.
docs/specs/auto-update-v2.md | 5. invariants L126-150 | CONTRACT | Core safety invariants for signatures, one-shot starts, persistence, rollback, and unknown outcomes.
docs/specs/auto-update-v2.md | 6-7. trust boundaries and identifiers L151-176 | CONTRACT | Trust separation and operation/release/candidate identity rules.
docs/specs/auto-update-v2.md | 8. completion definition L177-188 | ENFORCEABLE | The aggregate completion gate could mechanically require the acceptance manifest plus v1 regression evidence; no single gate was identified.
docs/specs/auto-update-v2.md | 01 chapter and GitHub guarantees L189-211 | CONTRACT | External-system contract for what GitHub does and does not prove.
docs/specs/auto-update-v2.md | initial GitHub settings L212-222 | CONTRACT | Security/settings requirements for publication, even though execution needs separate approval.
docs/specs/auto-update-v2.md | workflow composition L223-265 | CONTRACT | Publisher workflow/job boundary, trusted inputs, and evidence flow.
docs/specs/auto-update-v2.md | trusted helper pinning L266-272 | CONTRACT | Helper closure and digest-pinning policy; implementation now also has publisher-toolchain machinery.
docs/specs/auto-update-v2.md | candidate and release acceptance L273-311 | CONTRACT | Candidate resolution, acceptance meaning, and API evidence interpretation.
docs/specs/auto-update-v2.md | bundle/assets and idempotent build L312-340 | CONTRACT | Artifact format, deterministic build, and asset identity requirements.
docs/specs/auto-update-v2.md | GitHub API operations and uncertainty L341-370 | CONTRACT | Exact external API operation semantics, uncertain-publication handling, and redirect policy.
docs/specs/auto-update-v2.md | OIDC and registration order L371-387 | CONTRACT | OIDC trust conditions and registration sequencing.
docs/specs/auto-update-v2.md | additional official counterexamples L388-404 | RECORD | Adversarial examples and decisions retained as design evidence.
docs/specs/auto-update-v2.md | 02 chapter note L405-409 | RECORD | Historical note about removed v1 implementation details.
docs/specs/auto-update-v2.md | device eligibility and bootstrap L410-420 | CONTRACT | Consent, eligibility, and bootstrap requirements for managed devices.
docs/specs/auto-update-v2.md | trusted closure and managed launcher L421-441 | CONTRACT | Separation of trusted sources and launcher lifecycle obligations.
docs/specs/auto-update-v2.md | persistent owner state L442-473 | CONTRACT | Durable local state and owner fields are migration-critical data contracts.
docs/specs/auto-update-v2.md | state transitions L474-493 | CONTRACT | Device update state machine and terminal-state semantics.
docs/specs/auto-update-v2.md | lock contract L494-528 | CONTRACT | Cross-process lock DAG, ownership, and acquisition ordering are core concurrency contracts.
docs/specs/auto-update-v2.md | STAGED/PREPARING/PREPARED L529-558 | CONTRACT | Non-disruptive preparation, private snapshot, and validation requirements.
docs/specs/auto-update-v2.md | PrivatePreparedWitness L559-564 | CONTRACT | Witness semantics bind preparation to exact files and capacity evidence.
docs/specs/auto-update-v2.md | grant acquisition and START L565-590 | CONTRACT | Signed grant, start intent, expiry, and retry semantics.
docs/specs/auto-update-v2.md | same-owner v2 effect L591-608 | CONTRACT | Effect execution boundaries and one-shot application semantics.
docs/specs/auto-update-v2.md | quarantine/activation/VERIFIED L609-629 | CONTRACT | Quarantine proof, activation, runtime verification, and rollback boundaries.
docs/specs/auto-update-v2.md | consecutive updates L630-636 | CONTRACT | Rules for continuing or refusing chained updates.
docs/specs/auto-update-v2.md | crash and recovery L637-653 | CONTRACT | Recovery invariants after process death and unknown outcomes.
docs/specs/auto-update-v2.md | v1-to-v2 migration L654-661 | CONTRACT | Migration compatibility rules, even though the migration itself is historical.
docs/specs/auto-update-v2.md | bounded operation and minimal disclosure L662-687 | CONTRACT | Resource bounds, operational constraints, and privacy-limited external reporting.
docs/specs/auto-update-v2.md | 03 structural encoding/hash/signature L688-750 | CONTRACT | Canonical bytes, hash domains, and signature purposes within the v2 wire scope.
docs/specs/auto-update-v2.md | SEM01-34 semantic validation L751-792 | CONTRACT | Semantic validation matrix for the wire contract; much of the substance survives into v3 but v3 is now canonical.
docs/specs/auto-update-v2.md | SDC API surfaces L793-838 | CONTRACT | Versioned v2 API shape and publisher/device endpoint semantics; current deployments must use the v3 paths instead.
docs/specs/auto-update-v2.md | central persistence and transactions L839-880 | CONTRACT | Logical tables and transaction boundaries for publication/start/abort/result.
docs/specs/auto-update-v2.md | local persistence and retry taxonomy L881-928 | CONTRACT | Multi-file local state boundaries and retry/error semantics.
docs/specs/auto-update-v2.md | fixed startup procedure L929-938 | RECORD | Historical implementation instruction, not a current entry point.
docs/specs/auto-update-v2.md | P0 inventory tasks L939-963 | RECORD | Completed inventory task specification and evidence collection plan.
docs/specs/auto-update-v2.md | work units L964-988 | RECORD | Original task decomposition; useful for archaeology, not current planning.
docs/specs/auto-update-v2.md | core algorithm procedures L989-1057 | RECORD | Implementation-time algorithm notes now superseded by the actual v3 modules and tests.
docs/specs/auto-update-v2.md | implementation ordering L1058-1063 | RECORD | Historical sequencing/parallelization guidance.
docs/specs/auto-update-v2.md | environment parameters and reporting L1064-1087 | RECORD | Delivery-time parameter/report instructions rather than a living contract.
docs/specs/auto-update-v2.md | test layers and schedule L1088-1107 | CONTRACT | Acceptance-test layering and required execution policy.
docs/specs/auto-update-v2.md | AT001-098 test list L1108-1211 | CONTRACT | Normative acceptance matrix inside the frozen v2 package; current v3 has an expanded machine-readable matrix.
docs/specs/auto-update-v2.md | completion conditions L1212-1224 | ENFORCEABLE | The all-tests/status aggregation could be a CI/manifest check rather than prose-only release evidence.
docs/specs/auto-update-v2.md | official sources L1225-1252 | RECORD | Source bibliography and retrieval context.
docs/specs/auto-update-v2.md | repository evidence L1253-1281 | RECORD | Then-current code evidence used to write the delivery; line-specific and time-bound.
docs/specs/auto-update-v2.md | adversarial review decisions L1282-1311 | RECORD | Decision log for counterexamples; operative outcomes are already in the contract sections.
docs/specs/auto-update-v2.md | accepted costs and residual risks L1312-1326 | JUDGMENT | Risk tradeoffs and residual operational judgment rather than mechanically checkable rules.
docs/specs/auto-update-v2.md | FIELD_CATALOG L1327-2168 | RESTATE | Generated field-by-field restatement of the v2 schema; the schema is absent here and the current v3 schema/catalog are the useful machine sources.
docs/specs/auto-update-v2.md | delivery validation L2169-2220 | RECORD | What the delivery environment did and did not validate, plus reproducibility notes.

File judgment: frozen delivery snapshot, not a living whole-file specification. The v2 wire schema/API details are superseded by the v3 bundle, while parts of the device protocol and safety invariants remain useful design context and are still referenced from v3-era work. An agent should not read the whole file by default: read the invariants/device-protocol sections needed for the task, then use `adapters/sdc/contracts/mcs-auto/v3/` for current wire/API truth. Skip the FIELD_CATALOG and delivery validation unless investigating the original handoff.

Byte-class estimate: CONTRACT 57.5%, RESTATE 19.8%, RECORD 19.3%, JUDGMENT 1.4%, ENFORCEABLE 0.7%, STALE-SUSPECT 1.3%.

### docs/specs/patient-context.md

docs/specs/patient-context.md | title and artifact boundary L1-6 | CONTRACT | Patient-context array is added to existing extraction artifacts without patient-table or schema changes.
docs/specs/patient-context.md | category row L7 | RESTATE | The 26-category enumeration is explicitly delegated to `patient_context.CATEGORIES`; the prose duplicates that constant.
docs/specs/patient-context.md | text/evidence/subject rows L8-10 | CONTRACT | Evidence identity, no inference beyond source text, and subject semantics are durable extraction contracts.
docs/specs/patient-context.md | details row L11 | RESTATE | The 35-key inventory is explicitly delegated to `patient_context.DETAIL_KEYS`; evidence semantics remain covered by adjacent contract rows.
docs/specs/patient-context.md | origin/free-text extraction rules L12-17 | CONTRACT | Heading extraction boundaries, non-exhaustiveness, LLM validation, and regeneration behavior are normative.
docs/specs/patient-context.md | role heading vocabulary L18-21 | CONTRACT | Heading-match semantics, category distinctions, scale handling, and prohibited inference are domain contracts.
docs/specs/patient-context.md | display role order L22 | RESTATE | Display order and labels are explicitly delegated to `patient_context_view.ROLE_ORDER` and `ROLE_LABELS`.
docs/specs/patient-context.md | participant/business roster L24-26 | CONTRACT | Observational roster semantics and prohibited inference about current responsibility or involvement.
docs/specs/patient-context.md | generation/status paragraph L27 | STALE-SUSPECT | It says `RULE_VERSION` is currently 29, but `mcs/extract/rules/extract.py:45` is now 30; LLM 11 and patient-context 4 still match.
docs/specs/patient-context.md | role-specific confirmation scope L29-41 | CONTRACT | Read/verification scope and authorization boundaries for role-specific patient information.
docs/specs/patient-context.md | reading and summarization L42-58 | CONTRACT | Rollup separation, latest-report aggregation, excerpt rules, owner decisions, and non-overclaiming semantics.
docs/specs/patient-context.md | validation scope L59-61 | JUDGMENT | Explains what synthetic tests do and do not prove and sets privacy-sensitive evidence limits.
docs/specs/patient-context.md | guide/review pointers L63 | RECORD | Navigation to historical review and user documentation.
docs/specs/patient-context.md | medication-management aggregation L65-75 | CONTRACT | Aggregation, reference-item eligibility, and provenance semantics for pharmacy state.
docs/specs/patient-context.md | supported detail information L76-93 | CONTRACT | Versioned detail-field rollout and clinical meaning of supported attributes.
docs/specs/patient-context.md | periodic retrieval enablement/resumption L94-115 | CONTRACT | GET-only clinical metadata retrieval, budgets, binding, chunking, progress, and no-current-state inference rules.
docs/specs/patient-context.md | large observation sets and caps L116-121 | CONTRACT | Page checksums, completion criteria, capacity limits, and partial-result prohibitions.
docs/specs/patient-context.md | next home-visit date L122-128 | CONTRACT | Date extraction, subject, cancellation, and no-guessing rules.
docs/specs/patient-context.md | patient-context architecture intro L129-130 | CONTRACT | High-level ownership and read-model boundaries for creation/display.
docs/specs/patient-context.md | module ownership paragraph L131 | RESTATE | The exact module/function responsibility list mirrors the current Python modules and is drift-prone implementation inventory.
docs/specs/patient-context.md | identifiers and backward compatibility L132-134 | CONTRACT | Persistent config/artifact/event/failure identifiers and legacy-key compatibility are durable migration contracts.
docs/specs/patient-context.md | processing contracts and provenance L135-146 | CONTRACT | Scan/summary contracts, source signatures, reuse boundaries, and artifact provenance determine when stored work remains valid.
docs/specs/patient-context.md | quality identity overview L147-149 | CONTRACT | `patient_quality_assessment_code()` composition and the deliberate exclusion of scan/summary contracts are identity contracts.
docs/specs/patient-context.md | quality function inventory L150 | RESTATE | Exact `QUALITY_FUNCTIONS`/`QUALITY_CONSTANTS` inventory is pinned more precisely by `tests/patients/test_context_quality_identity.py` and the code constants.
docs/specs/patient-context.md | narrowing rationale L151 | RECORD | Explains the previous over-broad identity and why it caused repeated invalidation.
docs/specs/patient-context.md | QA version and Python identity L152-156 | CONTRACT | Manual `QA_VERSION` bump criteria, Python bytecode/-O binding, and attachment extraction exclusion.
docs/specs/patient-context.md | performance note L157 | RECORD | Synthetic timing measurement for hash calculation.
docs/specs/patient-context.md | non-legacy fact_source issue L158 | JUDGMENT | Explicit unresolved owner-decision risk where `candidate_fingerprint` negates the narrowed identity benefit.
docs/specs/patient-context.md | evidence selection L160-169 | CONTRACT | `MAX_FACTS=256`, slot rotation, selection binding, and input evidence rules.
docs/specs/patient-context.md | processing and original retention L170-189 | CONTRACT | Inputs, storage shapes, quote validation, replacement semantics, and retention boundaries.
docs/specs/patient-context.md | cloud stop/defer/local switching L190-232 | CONTRACT | Owner-approved refusal classification, route decisions, replacement invalidation, cost handling, and pass telemetry.
docs/specs/patient-context.md | worker roles and night two-lane processing L233-253 | CONTRACT | Cloud/local roles, shared locks, patient sharding, selection locking, continuation, and bounded concurrency.
docs/specs/patient-context.md | overview generation count and processing right L254-268 | CONTRACT | Four-per-day generation identity, reservation transactions, clock/unverified-record holds, and returned diagnostics.
docs/specs/patient-context.md | erase and rebuild L269-283 | CONTRACT | Preconditions, backup receipt, read budgets, retained markers, usage carryover, and safe deletion rules.
docs/specs/patient-context.md | publication and expiry L284-291 | CONTRACT | Publication defaults, signature verification, source deletion/correction handling, legacy visibility, and change-window semantics.
docs/specs/patient-context.md | state counts and display wording L292-299 | CONTRACT | Doctor/progress/count semantics, stored-outcome basis, fixed states, and non-promissory display wording.
docs/specs/patient-context.md | staged evaluation L300-306 | JUDGMENT | R0-R3 evidence ladder requires human review, operational measurement, and publication judgment.
docs/specs/patient-context.md | second input source note L307-308 | RECORD | Explicitly unimplemented future input source and deferred owner scope decision.
docs/specs/patient-context.md | visit-time reading entry L309-311 | CONTRACT | `visit_brief` public entry and its relationship to notification projections.

File judgment: living contract-heavy specification. It is repeatedly cited as implementation rationale and its durable artifact/signature/publication rules remain important. It is too implementation-dense for a generic agent, but an agent touching patient-context creation, quality identity, cloud/local routing, deletion, or publication needs the relevant large middle sections, sometimes nearly the whole L129-299 arc. The extraction vocabulary and retrieval sections can be read selectively. The file is not frozen.

Byte-class estimate: CONTRACT 93.5%, RESTATE 3.2%, JUDGMENT 1.9%, RECORD 0.8%, STALE-SUSPECT 0.5%, ENFORCEABLE 0.0%.

### docs/specs/semantic-evaluation.md

docs/specs/semantic-evaluation.md | title and offline evaluator boundary L1-8 | CONTRACT | Offline JSONL evaluator boundary: no model client, attachments, bundle reads, requests, stdout, or source-text leakage.
docs/specs/semantic-evaluation.md | current activation delegation L10-16 | JUDGMENT | Explains that sealed-candidate evaluation owns activation evidence and that synthetic/offline outputs do not establish eligibility.
docs/specs/semantic-evaluation.md | pending review-asset status L18-34 | RECORD | Current queue status: 220 synthetic cases, zero human-verified labels, no promotion eligibility; manifest still agrees.
docs/specs/semantic-evaluation.md | basic evaluator invocation L36-44 | RESTATE | Example command duplicates CLI usage; the CLI and sealed runner are better operational sources.
docs/specs/semantic-evaluation.md | basic manifest format L46-58 | CONTRACT | Version binding and data-origin fields for the offline scorer, with explicit warning that this is not the complete sealed v2 manifest.
docs/specs/semantic-evaluation.md | JSONL cases and attachments L60-70 | CONTRACT | Case identifiers, split isolation, version binding, and metadata-only attachment semantics.
docs/specs/semantic-evaluation.md | labels, receipts, and claims L72-87 | CONTRACT | Human/synthetic provenance, reviewer receipt shape, claim annotations, and prohibition on trusting candidate self-labels.
docs/specs/semantic-evaluation.md | lifecycle stage sets and metrics L89-108 | CONTRACT | Verified/rendered/delivered chain, missing-stage fail-closed semantics, and report-schema v3 lifecycle rules.
docs/specs/semantic-evaluation.md | lifecycle snapshot production L110-153 | CONTRACT | Durable evidence sources for each lifecycle stage, read-only snapshot boundary, and unprovable-stage behavior.
docs/specs/semantic-evaluation.md | criteria example L155-189 | CONTRACT | Required metrics, thresholds, splits, minima/maxima, and explicit historical/non-current nature of the example.
docs/specs/semantic-evaluation.md | report and gate semantics L191-208 | CONTRACT | Metric shape, Wilson intervals, zero-denominator/critical/lifecycle failures, real-data G6 separation, and candidate binding.
docs/specs/semantic-evaluation.md | focused regression command L210-215 | RESTATE | Test invocation duplicates the repository test runner and named test file.
docs/specs/semantic-evaluation.md | loop and telemetry metric details L217-226 | CONTRACT | Loop denominators, schema-v2 additions, and telemetry-missing gate semantics.
docs/specs/semantic-evaluation.md | runtime measurement output L228-238 | CONTRACT | `run_due` measurement fields, monotonic timing, privacy exclusion, and limits of what the output proves.
docs/specs/semantic-evaluation.md | failed-job reasons and JSON validation L240-247 | CONTRACT | Fixed reason labels, strict JSON-answer boundary, and policy-fingerprint requirements.
docs/specs/semantic-evaluation.md | relation-evaluation acquisition failure L248-269 | CONTRACT | INCOMPLETE recording, retry caps, cache exclusion, human retry scope, and conservative display behavior.
docs/specs/semantic-evaluation.md | run JSONL and token aggregation L270-286 | CONTRACT | Runtime/Jev usage aggregation shapes, lower-bound semantics, missing-data handling, and rejection of inconsistent usage.
docs/specs/semantic-evaluation.md | three-method blind packet L288-300 | CONTRACT | Blind worksheet schema, permissions, randomization, provenance warnings, and fixed-bundle binding.
docs/specs/semantic-evaluation.md | explicit snapshot generation L302-313 | CONTRACT | Snapshot IDs, read-only transaction, approved-snapshot boundary, source context shape, and coordinator-key hash.
docs/specs/semantic-evaluation.md | post-human unblinding and criteria binding L314-323 | CONTRACT | Human-label shape, unblind validation, no model/DB access, and hash-bound criteria reporting.
docs/specs/semantic-evaluation.md | blinded claim IDs and label joining L324-338 | CONTRACT | Choice-local claim IDs, no artifact leakage, structured-label requirements, and mismatch rejection.
docs/specs/semantic-evaluation.md | old v1 quantitative comparison procedure L339-365 | RECORD | Explicitly historical v1 reproduction workflow; it does not create current v2 sealed-runner evidence.
docs/specs/semantic-evaluation.md | v4 design-record frame L367-370 | RECORD | States that the rest is a design record and points to an external Hermes plan.
docs/specs/semantic-evaluation.md | planning-time constraints/version table L371-381 | RECORD | Explicit 2026-09-25 constraint inventory, including corrections about then-current implementation details.
docs/specs/semantic-evaluation.md | primary inference through publication L383-394 | CONTRACT | S0-S8 pipeline, Jev audit, bounded repair, receipts, fail-closed publication, and lifecycle equality requirements.
docs/specs/semantic-evaluation.md | Slack original/attachment delivery L395-414 | CONTRACT | Thread/card placement, private upload staging, `file_group` evidence, update/reuse rules, and Slack API uncertainty.
docs/specs/semantic-evaluation.md | replacing v1/v2/v3 artifacts with v4 L415-424 | CONTRACT | Non-destructive migration, finite cohorts, atomic PASS replacement, old-artifact retention, and token-budget hold.
docs/specs/semantic-evaluation.md | slot-count historical framing L425-434 | RECORD | Explicitly old two-slot evaluation context and warning not to infer current three-lane settings from it.
docs/specs/semantic-evaluation.md | admission and capacity selection L436-439 | JUDGMENT | Requires empirical same-workload comparison and risk judgment about RT/background separation, memory, latency, and quality.
docs/specs/semantic-evaluation.md | staged introduction and acceptance gates L440-445 | CONTRACT | Contract/migration, shadow comparison, quality/performance gate, and explicit production stop points.
docs/specs/semantic-evaluation.md | evidence caveat L447 | RECORD | States that the design record is not proof of current acceptance and points to external investigation records.

File judgment: mixed but mostly living contract, not mostly a measurement log. The first large part is the contract for offline evaluation, lifecycle observation, blind comparison, and older reproduction workflows; the second is explicitly a design record but still contains normative v4 migration/delivery/acceptance requirements. An agent implementing evaluation tooling needs the relevant first-part sections plus `SEALED_CANDIDATE_EVALUATION.md`; an agent doing ordinary feature work does not need the whole file. Treat the old v1 procedure and planning-time table as historical.

Byte-class estimate: CONTRACT 76.5%, RECORD 17.5%, JUDGMENT 5.2%, RESTATE 0.7%, ENFORCEABLE 0.0%, STALE-SUSPECT 0.0%.

### docs/specs/inference-engine-v1.md

docs/specs/inference-engine-v1.md | title/status frame L1-7 | RECORD | Dated pre-acceptance status, baseline SHA, and review provenance.
docs/specs/inference-engine-v1.md | INF-01-07 scope statement L8 | CONTRACT | Owner decision that all seven areas are in v1.0 scope and cannot be deferred out of completion.
docs/specs/inference-engine-v1.md | current version pointer L9-10 | RESTATE | Current implementation version is better read from `mcs/core/inference_version.py`.
docs/specs/inference-engine-v1.md | version meanings L11-19 | CONTRACT | v0.1/v1.x/v2.0 compatibility meaning and re-evaluation obligations.
docs/specs/inference-engine-v1.md | canonical version and semantic engine version L20-21 | CONTRACT | The inference version has one canonical home and semantic `engine_version=4` is not rewritten.
docs/specs/inference-engine-v1.md | independent version counters L22-23 | STALE-SUSPECT | The claimed independence of `RULE_VERSION` and related counters is contradicted by the upgrade plan: rule extraction writes/expires by inference version.
docs/specs/inference-engine-v1.md | missing/malformed version handling L24-27 | CONTRACT | Missing key versus null/invalid/unknown versions and exact-string currentness rules.
docs/specs/inference-engine-v1.md | version-bump rule L28 | STALE-SUSPECT | Owner decision O1 keeps public 1.0 while internal generations change, but the spec still says semantic changes must bump the inference version.
docs/specs/inference-engine-v1.md | version/source digest inclusion L29 | CONTRACT | Candidate and loaded-source digests must include the canonical version and implementation.
docs/specs/inference-engine-v1.md | original text and evidence L33-42 | CONTRACT | Evidence identity, subject separation, reference context, negation, old-result protection, and no unsupported transformation.
docs/specs/inference-engine-v1.md | time and change semantics L43-58 | CONTRACT | Past/current/planned distinction, correction/cancellation relations, dependency loss, non-restorable history, and no last-write-wins.
docs/specs/inference-engine-v1.md | medication/symptom/test/vital semantics L59-66 | CONTRACT | Dose linkage, no external completion, subject/negation/time preservation, and uncertainty distinctions.
docs/specs/inference-engine-v1.md | requests and replies L67-74 | CONTRACT | Request attributes, deadlines, response states, partial/multiple replies, and no unproven non-response claims.
docs/specs/inference-engine-v1.md | completeness and summaries L75-91 | CONTRACT | Coverage states, atomic facts, selection/cache reuse, long-text handling, omission evaluation, and limited Jev role.
docs/specs/inference-engine-v1.md | full reprocessing contract L92-125 | CONTRACT | Whole-scope enumeration, finite batches, cursors, version binding, old-worker checks, artifact replacement, budgets, and preservation of receipts/human actions.
docs/specs/inference-engine-v1.md | initial/daily processing status caveat L126-130 | RECORD | Says the connected implementation and acceptance are still in progress.
docs/specs/inference-engine-v1.md | first-run and daily behavior L131-139 | CONTRACT | 24-hour initial processing, no midnight reset, reuse binding, local real-time continuation, and change revalidation.
docs/specs/inference-engine-v1.md | cloud/Jev stage table L140-145 | CONTRACT | Division of extraction, cross-post organization, patient context, and limited verification responsibilities.
docs/specs/inference-engine-v1.md | input granularity and Jev limits L146-150 | CONTRACT | Chunking/reference handling, structured retention, and no claim that Jev alone proves correctness or completeness.
docs/specs/inference-engine-v1.md | patient-context publication evidence L152-155 | CONTRACT | Per-patient completion evidence and no substitution of waiting/local/missing states for cloud completion.
docs/specs/inference-engine-v1.md | budget and API constraints L156-162 | CONTRACT | Existing accounting, Jev 10,000/day ceiling, no batch API, and no budget bypass.
docs/specs/inference-engine-v1.md | summary QC and bounded correction L163-168 | CONTRACT | Fixed failure evidence, no resampling until pass, preserved omissions, attempt recording, and finite repair.
docs/specs/inference-engine-v1.md | implementation status note L169 | RECORD | Explicitly says this added judgment/connection is still being implemented and accepted.
docs/specs/inference-engine-v1.md | B/C/A quality flow and evidence reuse L170-194 | CONTRACT | Source-level B, source audit C, patient overview A, question binding, answer reuse, snapshot/PASS write, and no evidence mixing.
docs/specs/inference-engine-v1.md | unaccepted load/quality note L195-196 | RECORD | Explicit unaccepted status for overview/publication read load and real-model quality.
docs/specs/inference-engine-v1.md | finite source-audit repair L198-251 | CONTRACT | Precise repair admission, one-send units, candidate separation, evidence retention, accounting holds, observational counters, and no hidden resend.
docs/specs/inference-engine-v1.md | evaluation and acceptance L252-269 | CONTRACT | Synthetic oracle, holdout separation, fixed comparison evidence, metric denominators, no precision gaming, and separation of synthetic/model/real-machine acceptance.
docs/specs/inference-engine-v1.md | read-sharing rules L270-274 | CONTRACT | Same-snapshot SCAN/CHUNK inspection and prohibition on reusing that inspection for later send/save/publication checks.
docs/specs/inference-engine-v1.md | first read-load measurement L276-290 | RECORD | Fixed-SHA synthetic benchmark setup/results and explicit limits on inference or fleet-wide conclusions.
docs/specs/inference-engine-v1.md | display/progress sharing rules L292-300 | CONTRACT | Read-model sharing, contract separation, borrowed-transaction boundaries, rollback, and one-pass answer loading.
docs/specs/inference-engine-v1.md | second read-load measurement L302-321 | RECORD | Fixed-SHA benchmark setup/results, allocation measurements, and untested scale/tail/model caveats.
docs/specs/inference-engine-v1.md | restore-hash measurement L323-328 | RECORD | Safety-condition benchmark for artifact-content hashing and its resource-measurement limits.
docs/specs/inference-engine-v1.md | INF-01-07 implementation units L330-341 | CONTRACT | Acceptance unit definitions and the machine/oracle evidence expected for each area.
docs/specs/inference-engine-v1.md | evidence-state ladder L342-349 | CONTRACT | Precise separation of implemented, synthetic-verified, real-generation evaluated, promoted, fully reprocessed, and production-applied states.
docs/specs/inference-engine-v1.md | current status L351 | RECORD | Current statement that INF-01-07 remain in implementation/evaluation and unfinished stages are not accepted.

File judgment: living pre-acceptance contract. It is not a frozen finished-system description; its purpose is to define the v1.0 target and prevent partial implementation from being treated as acceptance. An agent implementing INF work needs most of the file because the clinical, reprocessing, quality, and acceptance rules are interdependent. The benchmark subsections are optional unless touching read-load or restore performance. Narrow stale areas are the version-independence/version-bump lines, not the core clinical contract.

Byte-class estimate: CONTRACT 85.1%, RECORD 13.6%, STALE-SUSPECT 0.8%, RESTATE 0.5%, JUDGMENT 0.0%, ENFORCEABLE 0.0%.

## Cross-file stale or mismatch list

- `docs/specs/patient-context.md:27` says `RULE_VERSION` is 29; `mcs/extract/rules/extract.py:45` is 30.
- `docs/specs/inference-engine-v1.md:22-23` treats `RULE_VERSION` as independent of the inference version; `docs/development/INFERENCE_ENGINE_UPGRADE_PLAN_20261115.md:443` says rule extraction actually writes/expires by inference version (`rules/extract.py:401,566-592`).
- `docs/specs/inference-engine-v1.md:28` still states the unqualified version-bump rule; owner decision O1 (`INFERENCE_ENGINE_UPGRADE_PLAN_20261115.md:475-478`) interprets pre-acceptance 1.0 as amendable while internal generations advance, and `BLK_X_PLAN_V3_20261117.md:671` says the spec has not been updated.
- `docs/specs/inference-engine-v1.md:108` requires pre-revision pending jobs to keep notification eligibility, but `INFERENCE_ENGINE_UPGRADE_PLAN_20261115.md:444` says this is implemented only for the 0.1→1.0 transition. Because the spec is explicitly pre-acceptance, this was treated as an implementation gap rather than a stale claim.
- `INFERENCE_ENGINE_UPGRADE_PLAN_20261115.md:445` also notes that the fence can stop when `inference_version.py` mtime changes and that this behavior is not documented in the spec; it is another pre-acceptance documentation gap rather than a contradiction of a currentness claim.
- `docs/specs/auto-update-v2.md` remains internally coherent as a frozen v2 package, but current implementation uses v3: `contracts-v3.schema.json`, `MCS-AUTO-v3`, v3 purpose names, and eleven `/v3/mcs/releases/...` device paths. Do not implement v2 paths or `mcs.*.v2` schema constants from the old catalog as current truth.
- `docs/specs/auto-update-v2.md:7` says the 2026-11-25 wiring census had 29 wired v3 modules; `tests/ops/test_release_auto_wiring.py` currently pins 31. The waiting set remains the four named modules.
- `docs/specs/auto-update-v2.md:21-34` references machine-readable v2 package files that are absent; `docs/dev-records/auto-update-v2-task-map.md:7-18` confirms they were never received.

## Per-file byte-class summary

- `docs/specs/auto-update-v2.md` — 166,606 B: CONTRACT 57.5%, RESTATE 19.8%, RECORD 19.3%, JUDGMENT 1.4%, ENFORCEABLE 0.7%, STALE-SUSPECT 1.3%. Frozen delivery snapshot; use selected sections, not the whole file.
- `docs/specs/patient-context.md` — 126,509 B: CONTRACT 93.5%, RESTATE 3.2%, JUDGMENT 1.9%, RECORD 0.8%, STALE-SUSPECT 0.5%, ENFORCEABLE 0.0%. Living contract; subsystem agents need large selected arcs rather than every section.
- `docs/specs/semantic-evaluation.md` — 55,684 B: CONTRACT 76.5%, RECORD 17.5%, JUDGMENT 5.2%, RESTATE 0.7%, ENFORCEABLE 0.0%, STALE-SUSPECT 0.0%. Mixed living evaluation contract plus historical design record; read by task, with sealed-eval spec for activation.
- `docs/specs/inference-engine-v1.md` — 44,321 B: CONTRACT 85.1%, RECORD 13.6%, STALE-SUSPECT 0.8%, RESTATE 0.5%, JUDGMENT 0.0%, ENFORCEABLE 0.0%. Living pre-acceptance contract; INF implementers need most of it, benchmark records optional.

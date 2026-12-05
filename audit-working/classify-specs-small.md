# Small docs/specs classification — 2026-12-04

Scope: the 15 requested files in `/Users/yusuke/.mcs` (live checkout). Classes are mutually exclusive per section/claim-group. Line numbers are approximate section boundaries in the current checkout. "Needs whole file" means for an agent already working in that subsystem, not for a generic agent.

Verification notes: all relative Markdown links in these 15 files resolve. Spot checks were made against the named modules/constants/tests. Two limited stale suspects are called out below with evidence; no broader stale claim is made.

## Section classifications

### docs/specs/DRUG_MASTER_WORKFLOWS.md

docs/specs/DRUG_MASTER_WORKFLOWS.md | title/scope L1-4 | CONTRACT | Owner scope boundary: lookup/reconciliation aid only, never clinical equivalence or current-use truth.
docs/specs/DRUG_MASTER_WORKFLOWS.md | データと実行境界 L5-13 | CONTRACT | Data ownership, snapshot-only reads, private-output and generation-binding boundaries.
docs/specs/DRUG_MASTER_WORKFLOWS.md | 1. 同じ公式コードに属する名称を調べる L14-25 | CONTRACT | Public CLI/result semantics and non-merge rules for official identities; implemented by `mcs/medications/drug_map.py`.
docs/specs/DRUG_MASTER_WORKFLOWS.md | 2. 規格・剤形・単位を比較する L26-36 | CONTRACT | Comparison outcome vocabulary and explicit prohibition on dose/equivalence inference; `drug_map.compare_surfaces`.
docs/specs/DRUG_MASTER_WORKFLOWS.md | 3. 公式マスターの版差分と採用辞書への影響 L37-50 | CONTRACT | Official-master comparison inputs, categories, and no automatic approval/regeneration boundary.
docs/specs/DRUG_MASTER_WORKFLOWS.md | 4. 薬剤の変更経緯 L51-75 | CONTRACT | Timeline paging/coverage/item semantics and restrictions on grouping or current-prescription inference.
docs/specs/DRUG_MASTER_WORKFLOWS.md | 5. 構造化薬歴と投稿の照合 L76-92 | CONTRACT | Reconciliation semantics: unknown/stale/historical coverage, no absence proof, subject/context exclusions.
docs/specs/DRUG_MASTER_WORKFLOWS.md | 6. 薬剤の言及がある患者を横断して探す L93-111 | CONTRACT | Cross-patient query modes, privacy handling, formulary-change inputs, and coverage caveats.
docs/specs/DRUG_MASTER_WORKFLOWS.md | 7. 他の機能から使う医薬品の共通入口 L112-119 | CONTRACT | Stable read-only `drug_catalog` API and caller persistence obligations.
docs/specs/DRUG_MASTER_WORKFLOWS.md | 検証と未検証事項 L120-124 | RESTATE | Mostly an inventory of `tests/medications/test_drug_*.py`; the tests are the better source.

### docs/specs/SEALED_CANDIDATE_EVALUATION.md

docs/specs/SEALED_CANDIDATE_EVALUATION.md | title/implementation boundary L1-6 | CONTRACT | Canonical fallback behavior and evidence boundaries for sealed candidate evaluation.
docs/specs/SEALED_CANDIDATE_EVALUATION.md | 1. 正本と構成 L7-23 | RESTATE | Directory of owning modules and criteria files; the named code is more precise than the table.
docs/specs/SEALED_CANDIDATE_EVALUATION.md | 2. 候補の同一性と旧設定 L24-41 | CONTRACT | Candidate fingerprint, invalidation, token format, and approval reuse rules are canonical owner decisions.
docs/specs/SEALED_CANDIDATE_EVALUATION.md | 3. CLIと入力・出力境界 L42-77 | CONTRACT | Private-file, permission, JSON, model-route, receipt, and output-sealing contract.
docs/specs/SEALED_CANDIDATE_EVALUATION.md | 4. 由来、封印、split、人レビュー L78-97 | CONTRACT | Data-origin, holdout, split-registry, reviewer-receipt, and human-independence protocol.
docs/specs/SEALED_CANDIDATE_EVALUATION.md | 5. v2の合否と各metricの対象 L98-116 | CONTRACT | Activation thresholds and metric denominators are the canonical gate, backed by `evaluation/g6-criteria-v2.json`.
docs/specs/SEALED_CANDIDATE_EVALUATION.md | 6. 昇格と独立した人承認 L117-134 | CONTRACT | Promotion command, receipt separation, runtime rebinding, and fail-closed evidence rules.
docs/specs/SEALED_CANDIDATE_EVALUATION.md | 7. 項目11–15の受入状況 L135-144 | RECORD | Status table of implemented paths versus acceptance work still awaiting human/real-environment evidence.
docs/specs/SEALED_CANDIDATE_EVALUATION.md | 私有snapshotの観測adapter L145-153,155-162 | CONTRACT | Fixed sealed-observation schema and binding rules for artifacts, outbox, finals, loops, and lifecycle evidence.
docs/specs/SEALED_CANDIDATE_EVALUATION.md | 私有snapshot artifact-kind list L154 | STALE-SUSPECT | Read literally, hyphenated kinds such as `request-loop-link` contradict `mcs/semantic/eval/semantic_snapshot_observations.py`, whose allowlist uses `semantic_facts_v2`, `loop_candidate`, `loop_event`, `loop_relation_rejected`, `request_loop_link`; possibly shorthand, but unsafe in a schema contract.
docs/specs/SEALED_CANDIDATE_EVALUATION.md | 新runnerの二重盲検資料 L163-182 | CONTRACT | Blind worksheet/coordinator-key format, reviewer separation, adjudication, and output permission contract.
docs/specs/SEALED_CANDIDATE_EVALUATION.md | 8. 合成検証 L183-193 | RESTATE | Test inventory and restatement of the repository-wide synthetic-only test boundary; tests carry the executable detail.

### docs/specs/care-intervention-events.md

docs/specs/care-intervention-events.md | title/design boundary L1-4 | CONTRACT | Feature purpose plus constraints against new state DBs, external search, queues, and duplicate resolvers.
docs/specs/care-intervention-events.md | 1. fixed detail schema — schema table L7-15 | CONTRACT | `care_detail` field semantics, enum ownership, raw date preservation, and separation of workflow axes.
docs/specs/care-intervention-events.md | 1. fixed detail schema — verifier algorithm L16 | RESTATE | Detailed private parsing/validation mechanics already implemented more precisely in `mcs/extract/clinical/clinical_care_detail.py` and `clinical_events.py`.
docs/specs/care-intervention-events.md | 2. event_type 17種と語彙対応表 L18-41 | CONTRACT | Domain taxonomy and distinctions are the canonical extraction vocabulary, tied to external primary sources.
docs/specs/care-intervention-events.md | 誤採用の禁止 L42-49 | CONTRACT | Normative false-positive prohibitions for clinically different event types.
docs/specs/care-intervention-events.md | 一次資料一覧 L50-63 | CONTRACT | Authoritative external evidence base for the taxonomy; not derivable from code despite the dated verification note.
docs/specs/care-intervention-events.md | 3. 参加者と発言の結合 L64-72 | CONTRACT | Identity/attribution policy, roster observational limits, and no retroactive membership projection.
docs/specs/care-intervention-events.md | 4. canonical証拠と患者context統合 L73-81 | CONTRACT | Evidence-chain, no-fallback, read-only, patient-scope, and uncertainty presentation requirements.
docs/specs/care-intervention-events.md | 5. 状態の読取時導出 L82-85 | CONTRACT | Canonical non-persisted state derivation and prohibitions on inferred intervention endings.
docs/specs/care-intervention-events.md | 6. readonly証拠callgraph L86-138 | RESTATE | Explicit call graph and responsibilities mirror `patient_context_view.py`, `care_event_sources.py`, `semantic_publication.py`, and tests; high drift cost.
docs/specs/care-intervention-events.md | 7. 検証範囲 L139-141 | RESTATE | Detailed test inventory; executable tests are the better source.

### docs/specs/discord-file-groups.md

docs/specs/discord-file-groups.md | title/grouping contract L1-6 | CONTRACT | User-visible attachment placement and single-send/transactional receipt semantics.
docs/specs/discord-file-groups.md | 上限と保留 L7-10 | CONTRACT | Discord upload caps plus fail-closed hold behavior; constants also in `adapters/common/spec.py`.
docs/specs/discord-file-groups.md | 再利用と受領証拠 L11-16 | CONTRACT | File-ID reuse bindings, full receipt evidence, and no blind resend rules.
docs/specs/discord-file-groups.md | 人による復旧 L17-22 | CONTRACT | Human recovery inputs and evidence required for manual resolution.
docs/specs/discord-file-groups.md | 更新 L23-25 | ENFORCEABLE | Deployment-order rule is prose-only: preflight could compare live worker spec versions/DB schema and refuse migration until all workers are new and a backup exists.

### docs/specs/external-export-contract.md

docs/specs/external-export-contract.md | title/design boundary L1-12 | CONTRACT | Provider-neutral export is disabled by default; implementation split and local-only sinks are the governing design.
docs/specs/external-export-contract.md | Authorization L13-41 | CONTRACT | Canonical `mcs-ext-auth/1` schema, human authorization, scope, expiry, revocation, and unknown-field refusal.
docs/specs/external-export-contract.md | Envelope L42-74 | CONTRACT | Canonical `mcs-ext-export/1` identity, snapshot binding, aggregate projection, and forbidden-field rules.
docs/specs/external-export-contract.md | Explicit C1 envelope L75-114 | CONTRACT | Canonical `mcs-ext-export/2` profile, canonical JSON subset, body exception, splitting, caps, and sender classification.
docs/specs/external-export-contract.md | C0 golden fixtures L115-127 | RESTATE | Fixture counts/files/manifest hash are better represented by `tests/ops/fixtures/ext_contract_c0/`; spot check confirms the documented manifest hash matches.
docs/specs/external-export-contract.md | C0 counterpart caveat L128-130 | CONTRACT | Cross-repository agreement and production acceptance are explicitly outside the local fixture proof.
docs/specs/external-export-contract.md | Delivery outcomes L131-155 | CONTRACT | Journal-first delivery state machine and terminal/held/refused semantics.
docs/specs/external-export-contract.md | Receipts and manual handoff L156-180 | CONTRACT | Receipt schema, independent receipt import, staging cleanup, and compatibility boundaries.
docs/specs/external-export-contract.md | Manual local CLI L181-239 | CONTRACT | Operator-facing subcommands, exit statuses, batch semantics, receiver behavior, and retention maintenance contract.
docs/specs/external-export-contract.md | Withdrawal and deletion propagation L240-261 | CONTRACT | Delete directive schema, tombstones, per-part identity, and no redelivery semantics.
docs/specs/external-export-contract.md | Audit L262-268 | CONTRACT | Mandatory audit behavior for both sends and refusals.
docs/specs/external-export-contract.md | PHI classification and lifecycle L269-285 | CONTRACT | Privacy boundary for aggregate `/1` and narrow PHI-bearing `/2` exception.
docs/specs/external-export-contract.md | Incident response L286-294 | JUDGMENT | Operational incident guidance requiring human assessment; not a wire format or pure code invariant.
docs/specs/external-export-contract.md | deliberately excluded L295-300 | CONTRACT | Negative scope: no endpoint, credentials, scheduler, detail export, or silent retry.

### docs/specs/lifecycle-spec.md

docs/specs/lifecycle-spec.md | title/navigation L1-5 | CONTRACT | Lifecycle scope and pointers to the operator guides.
docs/specs/lifecycle-spec.md | 1. 対象範囲と非目標 L6-27 | CONTRACT | Deployment modes, standalone ownership, update blockers, and explicit non-goals.
docs/specs/lifecycle-spec.md | 2. 不変条件 L28-41 | CONTRACT | Owner safety invariants for dependencies, idempotence, locking, human gates, fail-closed behavior, data loss, and secrets.
docs/specs/lifecycle-spec.md | 3. コンポーネントとストアの地図 — general map L42-70 | RESTATE | Runtime layout/service inventory largely duplicates `deployment/`, `mcs/core/scheduled_jobs.py`, and service manifest code.
docs/specs/lifecycle-spec.md | 3. periodic-service inventory L71-78 | STALE-SUSPECT | The prose lists five cron jobs, but `mcs/core/scheduled_jobs.py:CRON_JOBS` currently has eight, including `mcs_health.sh`, `mcs_ocr.sh`, and `mcs_release_auto.sh`; the standalone eight-job statement is consistent, so the Hermes periodic list appears incomplete.
docs/specs/lifecycle-spec.md | 4. 初期インストール仕様 L80-139 | CONTRACT | Installer/init/check user-facing behavior, failure semantics, permissions, and service registration rules.
docs/specs/lifecycle-spec.md | 5. 更新仕様 L140-191 | CONTRACT | Update state machine, schema compatibility, rollback, independent recovery path, and human approval boundaries.
docs/specs/lifecycle-spec.md | 6. バックアップ仕様 L192-221 | CONTRACT | Backup objects, verification-before-publish, retention, offsite privacy, and excluded secrets/config contract.
docs/specs/lifecycle-spec.md | 7. 復旧仕様 L222-250 | CONTRACT | Failure-class recovery matrix and automatic-versus-human boundaries.
docs/specs/lifecycle-spec.md | 8. エラー時自動メンテナンス仕様 L251-275 | CONTRACT | Health interpretation and bounded automatic responses; destructive self-repair prohibition.
docs/specs/lifecycle-spec.md | 9. 通知・可観測性 L276-295 | CONTRACT | Patient/operations channel separation and bounded diagnostic content.
docs/specs/lifecycle-spec.md | 10. 責任分界 L296-310 | CONTRACT | Owner authorization boundary for automatic, human-approved, and never-automated actions.
docs/specs/lifecycle-spec.md | 中断復旧の完了条件 L311-315 | CONTRACT | Completion invariants for interrupted recovery and DB restore safety.

### docs/specs/local-chat-vocabulary.md

docs/specs/local-chat-vocabulary.md | title/scope L1-4 | CONTRACT | Shared vocabulary scope and prohibition on using labels as proof of care/non-care.
docs/specs/local-chat-vocabulary.md | 使い方の原則 L5-12 | CONTRACT | Required distinctions among missing records, acquisition failure, pending judgment, color, and patient identity.
docs/specs/local-chat-vocabulary.md | 対応待ちの種類 L13-27 | CONTRACT | Canonical meanings of follow-up kinds; machine labels mirrored in `mcs/views/local_chat_vocabulary.py`.
docs/specs/local-chat-vocabulary.md | 人の確認状態 L28-39 | CONTRACT | Canonical human-state meanings and non-overclaiming of `external_done`.
docs/specs/local-chat-vocabulary.md | 取得・判定の状態 L40-49 | CONTRACT | Canonical acquisition-state meanings and prohibition on treating them as zero count.
docs/specs/local-chat-vocabulary.md | 言い切らない文の型 L50-64 | CONTRACT | Required/forbidden wording patterns for uncertain evidence.
docs/specs/local-chat-vocabulary.md | 色の対応 L65-77 | CONTRACT | Canonical mapping of meaning to existing CSS tones without color-only signaling.
docs/specs/local-chat-vocabulary.md | 既存表示の対応 L78-97 | CONTRACT | Living migration/normalization mapping for legacy labels plus update-window fallback behavior.
docs/specs/local-chat-vocabulary.md | 解析パイプラインの状態との区別 L98-101 | CONTRACT | Required distinction between analysis progress and acquisition/judgment state.
docs/specs/local-chat-vocabulary.md | 機械可読の正本 L102-104 | ENFORCEABLE | The doc/Python same-PR rule is prose-only; concrete check: parse these tables and compare `local_chat_vocabulary.payload()`, plus fail duplicate label literals outside the fallback.

### docs/specs/ocr-processing.md

docs/specs/ocr-processing.md | 実行の責務 L3-16 | CONTRACT | Ownership split among OCR job, patient context, readers, human correction, scheduler, and deployment.
docs/specs/ocr-processing.md | 完了・保留・復旧 L17-43 | CONTRACT | Completion state machine, evidence reuse, unknown-outcome holds, fixed deferral reasons, and privacy boundaries.
docs/specs/ocr-processing.md | 独立ジョブと資源制御 L44-59 | CONTRACT | Budgets, lock scope, GPU ordering, memory checks, and no-throughput-guarantee resource policy.
docs/specs/ocr-processing.md | 表示・報告・監視 L60-76 | CONTRACT | User/operator-visible semantics for unsupported items, unrecovered tables, PCA, paging, reporting, and monitoring.
docs/specs/ocr-processing.md | ページの解析をやり直す条件 — regeneration contract L77-82,84-86 | CONTRACT | Canonical rule for when saved page analysis remains current or must be regenerated.
docs/specs/ocr-processing.md | ページの解析をやり直す条件 — digest guard L83 | RESTATE | The exact source-digest enforcement already lives in `tests/extract/test_attachment_contract_generation.py`.
docs/specs/ocr-processing.md | ローカルのモデルを変えたとき L87-93 | CONTRACT | Canonical producer/model identity rules for local versus cloud stages.
docs/specs/ocr-processing.md | OCRモデルの版固定 L94-103 | CONTRACT | OCR model pinning, installer reruns, cache use, and reprocessing rules.

### docs/specs/official-drug-master.md

docs/specs/official-drug-master.md | title/current source boundary L1-9 | CONTRACT | Owner-designated official source and anti-substitution rule; current bundle pointer.
docs/specs/official-drug-master.md | 2026-10-04の読取り確認 L10-28 | RECORD | Explicitly dated pin candidate and non-actions from that investigation.
docs/specs/official-drug-master.md | 一次仕様と意味 L29-44 | CONTRACT | External CSV/layout/change-status semantics and conversion interpretation rules.
docs/specs/official-drug-master.md | 利用条件と操作 L45-56 | CONTRACT | Licensing/provenance/approval boundary and offline report-only converter behavior.
docs/specs/official-drug-master.md | 2026-10-06追記: 全件容量対応 L57-101 | RECORD | Dated development-candidate capacity check, implementation status, test counts, and then-open approval state.
docs/specs/official-drug-master.md | 2026-10-06追記: リリース同梱方針 L102-112 | CONTRACT | Standing owner policy: check the official master every release, bundle reviewed originals, never activate without approval.
docs/specs/official-drug-master.md | 2026-10-11追記: 同梱原本からの辞書作成 L113-132 | CONTRACT | Current bundled-conversion inputs, approval fields, output permissions, activation separation, and status semantics.
docs/specs/official-drug-master.md | 2026-10-13追記 L133-155 | RECORD | Superseded 20261013 bundle facts and release migration notes.
docs/specs/official-drug-master.md | 初回更新で追加した防御と確認範囲 L156-195 | CONTRACT | Mostly living input, date, identity, corruption, generation, write-safety, and approval-inheritance defenses; includes limitations honestly.
docs/specs/official-drug-master.md | 更新・戻し・中断後の操作 L196-210 | JUDGMENT | Human operational judgment for rollback, temporary-file cleanup, and recovery after power/process loss.
docs/specs/official-drug-master.md | 初期設定での同梱辞書の採用 L211-223 | CONTRACT | Current init wizard behavior and preservation of explicit operator approval boundaries.
docs/specs/official-drug-master.md | 2026-11-19追記: 20261112版への更新 L224-244 | RECORD | Current-in-time but still a dated migration/verification record; `resources/drug-master/README.md` is the cleaner current index.

### docs/specs/patient-search.md

docs/specs/patient-search.md | title/scope L1-4 | CONTRACT | Search is saved-original-only and has no LLM/context-generation side effects.
docs/specs/patient-search.md | 検索対象と条件 L5-21 | CONTRACT | Corpus eligibility, OCR conditions, query syntax, normalization, filters, and date-meaning rules.
docs/specs/patient-search.md | 続きの検索と原資料の表示 L22-31 | CONTRACT | Result/page budgets, cursor binding, snapshot rechecks, MCS-link limits, and non-zero-count semantics.
docs/specs/patient-search.md | 非公開表示と操作の識別 L32-39 | CONTRACT | Transport-specific privacy, proof-of-delivery, read-only reference, and LINE WORKS input ownership rules.
docs/specs/patient-search.md | CLIと実装 — CLI/restart contract L40-43,46 | CONTRACT | Operator-facing CLI/cursor behavior plus restart/applicability boundary.
docs/specs/patient-search.md | CLIと実装 — implementation inventory L44-45 | RESTATE | Module/caller inventory duplicates `mcs/views/patient_search.py`, `mcs_queries.py`, and `notify_action_views.py`.

### docs/specs/pharmacy-visit-information.md

docs/specs/pharmacy-visit-information.md | title/catalog rules L1-9 | CONTRACT | Purpose as extraction-improvement source of truth plus provenance and prompt-injection treatment of web text.
docs/specs/pharmacy-visit-information.md | 出典一覧 L10-23 | CONTRACT | Canonical external legal/administrative source set, including which sources are secondary or unverified.
docs/specs/pharmacy-visit-information.md | 情報項目 — main PV table L24-69 | CONTRACT | Source-backed regulatory information requirements and their canonical mapping to extraction fields; this is the file's core value.
docs/specs/pharmacy-visit-information.md | 情報項目 — existing-field preamble L28 | ENFORCEABLE | The exact `events` enum and field inventory duplicate code; concrete check: parse this line/table preamble and compare `clinical_events.EVENT_KINDS`, extraction schema keys, and `patient_context` detail keys.
docs/specs/pharmacy-visit-information.md | semantic必須分類との対応 L70-93 | CONTRACT | Canonical non-equivalence between PV documentation duties and per-post mandatory semantic categories, plus cue limitations.
docs/specs/pharmacy-visit-information.md | 医療用チャットの役割 L94-102 | JUDGMENT | Legal/operational interpretation of chat as evidence source versus statutory record/report replacement; explicitly uncertain.
docs/specs/pharmacy-visit-information.md | 既存抽出で未対応の項目 L103-106 | RECORD | Current implementation gap/status snapshot for later tasks, not a stable contract.
docs/specs/pharmacy-visit-information.md | 未確認事項 L107-113 | RECORD | Open source-verification gaps and uncertainty register.

### docs/specs/private-previsit.md

docs/specs/private-previsit.md | title/feature boundary L1-6 | CONTRACT | Default-off LINE-WORKS-only private path with no shared-card or queue change.
docs/specs/private-previsit.md | Public service API L7-30 | CONTRACT | Preparation/dispatch windows, caller boundaries, no-LLM rule, strict config gate, and tick semantics.
docs/specs/private-previsit.md | Schedule, authorization and note pins L31-61 | CONTRACT | Schedule selection, human-confirmed assignment/revision binding, artifact pins, dedup transaction, and suppression rules.
docs/specs/private-previsit.md | Delivery and limitations L62-83 | CONTRACT | Provider/account/recipient rechecks, outbox unknown-outcome behavior, and explicit non-goals/test limits.
docs/specs/private-previsit.md | Release gate L84-89 | CONTRACT | Owner rollout gate: no real enablement or mappings until issue #250 approval is recorded.

### docs/specs/referral-timeline.md

docs/specs/referral-timeline.md | 対象と項目 L3-19 | CONTRACT | Target document recognition, item taxonomy, family-history separation, and non-inference rules.
docs/specs/referral-timeline.md | 日付と時系列 L20-45 | CONTRACT | Canonical date precision/validity/use semantics and prohibitions on completion or ordering inference.
docs/specs/referral-timeline.md | 保存済み資料との照合 L46-62 | CONTRACT | Read snapshot, eligibility, evidence binding, no mutation/export/billing, and bounded-scan rules.
docs/specs/referral-timeline.md | 表示と既存機能への影響 L63-72 | CONTRACT | Timeline presentation split and boundaries against registering vitals/medication/PCA facts.
docs/specs/referral-timeline.md | 参考資料 L73-78 | RECORD | Dated provenance for design references; useful evidence, not itself a living behavioral contract.

### docs/specs/semantic-facts-v2-rollout.md

docs/specs/semantic-facts-v2-rollout.md | title/roles L1-7 | CONTRACT | Canonical facts versus legacy compatibility/shadow/rollback roles.
docs/specs/semantic-facts-v2-rollout.md | Jevが利用できない場合 L8-17 | CONTRACT | SKIPPED artifact semantics, reader separation, reconciliation, and no evidence inflation.
docs/specs/semantic-facts-v2-rollout.md | Fact source modes L18-70 | CONTRACT | Mode semantics, canonical activation evidence, human approval, fingerprint invalidation, and sealed-runner boundaries.
docs/specs/semantic-facts-v2-rollout.md | Canonical pipeline — extraction/audit invariants L71-123 | CONTRACT | Required manifest, obligations, extraction, relation, audit, repair, rendering, and projection safety semantics.
docs/specs/semantic-facts-v2-rollout.md | Canonical pipeline — projection reimplementation detail L124-164 | RESTATE | Exact reprojection ordering/row reuse logic duplicates `semantic_publication.reproject_stale` and drain code/tests.
docs/specs/semantic-facts-v2-rollout.md | Artifacts L165-175 | CONTRACT | Internal durable artifact kinds and their compatibility roles.
docs/specs/semantic-facts-v2-rollout.md | Failure semantics L176-185 | CONTRACT | Fail-closed incomplete/pending semantics and prohibition on legacy fallback in canonical mode.
docs/specs/semantic-facts-v2-rollout.md | Evaluating Jev's incremental value L186-214 | JUDGMENT | Live API/budget operation requires explicit human authorization and judgment; report is not activation evidence.
docs/specs/semantic-facts-v2-rollout.md | Local model change — scope/open owner decision L215-233 | CONTRACT | Current legacy/shadow/canonical compatibility split and the recorded open owner decision, pinned by the strict xfail test.
docs/specs/semantic-facts-v2-rollout.md | Local model change — scoping/provenance rules L234-285 | RESTATE | Detailed config-model scope, fallback, assessment input, producer gating, and generation behavior mirror `semantic_transport.py`, `semantic_store.py`, and tests.
docs/specs/semantic-facts-v2-rollout.md | Local model change — fact/summary/candidate recovery L286-337 | RESTATE | Long implementation narrative duplicating `semantic_summary_stages.py`, `semantic_job_audit.py`, and regression tests.
docs/specs/semantic-facts-v2-rollout.md | Local model change — empty repair/resume/stage boundaries L338-449 | RESTATE | Very detailed crash/resume state machine is already executable code/tests; high drift and token cost with little standalone contract value.

### docs/specs/stamp-management.md

docs/specs/stamp-management.md | title/scope L1-6 | CONTRACT | Stamp read/write scope, file-to-message mapping, and non-proof limitation.
docs/specs/stamp-management.md | 責務と正本 L7-17 | CONTRACT | Canonical module ownership and I/O boundaries across `mcs/stamps/`, ledger decoding, payload normalization, and `MCSAdapter`.
docs/specs/stamp-management.md | 種別と観測の意味 L18-33 | CONTRACT | Five writable types, unknown/future-type handling, empty versus unknown observations, self exclusion, and freshness semantics.
docs/specs/stamp-management.md | 有効化と本人の確認 L34-47 | CONTRACT | Operator/account configuration, compatibility errors, live `users/self` proof, target/card rebinding, and human-approval protections.
docs/specs/stamp-management.md | 画面から受付まで L48-77 | CONTRACT | Transport UI layout, direct/menu/form flows, token/manifest/hash binding, dedup, receipt transactionality, and no reselect notifications.
docs/specs/stamp-management.md | 送信・取消・照合 L78-103 | CONTRACT | Single-attempt POST wire behavior, timing, unknown/rejected/confirmed semantics, GET-only reconciliation, and followup result handling.
docs/specs/stamp-management.md | DB復元と試行記録の保護 L104-115 | CONTRACT | Replay-protection store, namespace binding, file permissions, restore behavior, and no automatic deletion/recovery.
docs/specs/stamp-management.md | 公開クライアントの根拠 — wire evidence L116-123 | CONTRACT | External MCS client evidence for POST shapes and endpoints; not derivable from local code.
docs/specs/stamp-management.md | 公開クライアントの根拠 — verification scope L124-126 | RECORD | Dated static investigation and synthetic-test limitation statement, not a live guarantee of server behavior.
docs/specs/stamp-management.md | 常駐画面からの送信 L128-144 | CONTRACT | Local staff-session API, server-side actor/evidence derivation, command separation, runtime rechecks, and status semantics.

## Per-file status and reading need

| file | bytes | rough class mix | frozen/completed vs living | needs whole file? |
|---|---:|---|---|---|
| docs/specs/DRUG_MASTER_WORKFLOWS.md | 14,196 | CONTRACT 95% / RESTATE 5% | living | yes; small and safety constraints cross-cut all drug workflows |
| docs/specs/SEALED_CANDIDATE_EVALUATION.md | 23,950 | CONTRACT 81% / RESTATE 12% / RECORD 6% / STALE-SUSPECT 1% | living; real-data acceptance incomplete | yes for evaluation/promotion work |
| docs/specs/care-intervention-events.md | 24,148 | CONTRACT 56% / RESTATE 44% | living | mostly yes; §6 callgraph is optional implementation orientation |
| docs/specs/discord-file-groups.md | 2,873 | CONTRACT 89% / ENFORCEABLE 11% | living | yes; tiny and all parts interact |
| docs/specs/external-export-contract.md | 18,157 | CONTRACT 94% / RESTATE 4% / JUDGMENT 2% | `/1` compatibility frozen, `/2` and receiver agreement living | yes for export work |
| docs/specs/lifecycle-spec.md | 27,311 | CONTRACT 91% / RESTATE 7% / STALE-SUSPECT 2% | living | yes for install/update/recovery work; otherwise read relevant phase |
| docs/specs/local-chat-vocabulary.md | 6,781 | CONTRACT 95% / ENFORCEABLE 5% | living | yes; small canonical vocabulary |
| docs/specs/ocr-processing.md | 12,972 | CONTRACT 92% / RESTATE 8% | living | yes for OCR/attachment work |
| docs/specs/official-drug-master.md | 23,132 | CONTRACT 56% / RECORD 37% / JUDGMENT 7% | mixed: living boundary plus frozen dated migration records | no; current-work agent can skip superseded dated update sections after checking current bundle README |
| docs/specs/patient-search.md | 6,197 | CONTRACT 96% / RESTATE 4% | living | yes; small and privacy/cursor rules interact |
| docs/specs/pharmacy-visit-information.md | 26,929 | CONTRACT 87% / JUDGMENT 8% / RECORD 4% / ENFORCEABLE 1% | living reference catalog with dated verification gaps | no; read relevant PV rows plus applicability/unconfirmed sections |
| docs/specs/private-previsit.md | 4,868 | CONTRACT 100% | living while owner rollout gate remains closed | yes; tiny and gate affects every part |
| docs/specs/referral-timeline.md | 6,743 | CONTRACT 90% / RECORD 10% | living feature contract; references are dated provenance | yes; small |
| docs/specs/semantic-facts-v2-rollout.md | 29,217 | CONTRACT 36% / RESTATE 59% / JUDGMENT 5% | living rollout contract; local-model owner decision open | no; read modes/pipeline/failure sections always, local-model section only for that subsystem |
| docs/specs/stamp-management.md | 25,981 | CONTRACT 96% / RECORD 4% | living | yes for stamp write/UI work because receipt, UI, wire, and restore rules form one safety chain |

## Byte-class summary

| file | bytes | CONTRACT | RESTATE | ENFORCEABLE | JUDGMENT | RECORD | STALE-SUSPECT |
|---|---:|---:|---:|---:|---:|---:|---:|
| DRUG_MASTER_WORKFLOWS.md | 14,196 | 95% | 5% | 0% | 0% | 0% | 0% |
| SEALED_CANDIDATE_EVALUATION.md | 23,950 | 81% | 12% | 0% | 0% | 6% | 1% |
| care-intervention-events.md | 24,148 | 56% | 44% | 0% | 0% | 0% | 0% |
| discord-file-groups.md | 2,873 | 89% | 0% | 11% | 0% | 0% | 0% |
| external-export-contract.md | 18,157 | 94% | 4% | 0% | 2% | 0% | 0% |
| lifecycle-spec.md | 27,311 | 91% | 7% | 0% | 0% | 0% | 2% |
| local-chat-vocabulary.md | 6,781 | 95% | 0% | 5% | 0% | 0% | 0% |
| ocr-processing.md | 12,972 | 92% | 8% | 0% | 0% | 0% | 0% |
| official-drug-master.md | 23,132 | 56% | 0% | 0% | 7% | 37% | 0% |
| patient-search.md | 6,197 | 96% | 4% | 0% | 0% | 0% | 0% |
| pharmacy-visit-information.md | 26,929 | 87% | 0% | 1% | 8% | 4% | 0% |
| private-previsit.md | 4,868 | 100% | 0% | 0% | 0% | 0% | 0% |
| referral-timeline.md | 6,743 | 90% | 0% | 0% | 0% | 10% | 0% |
| semantic-facts-v2-rollout.md | 29,217 | 36% | 59% | 0% | 5% | 0% | 0% |
| stamp-management.md | 25,981 | 96% | 0% | 0% | 0% | 4% | 0% |

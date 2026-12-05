# docs/development/ エージェント向けプロセス文書の分類監査

対象: /Users/yusuke/.mcs (= origin/main)、2026-12-04 時点。読取専用で実施。

## クラス定義(省略形)

- RESTATE: コード・型・テスト・CI がより正確に言っている内容の翻訳(パスを記す)
- GENERATED: 機械生成ブロック(`<!-- BEGIN GENERATED:* -->`)。prose ではない
- CONTRACT: 正本となるプロセス/仕様(所有者決定・コードから導けない運用規則)
- ENFORCEABLE: 機械的に強制できるのに prose だけの規則(具体チェック名を記す)
- JUDGMENT: 還元できない判断・方針指針
- RECORD: 歴史的記述・状態記録。生きた指示ではない
- STALE-SUSPECT: 現実と矛盾(検証証拠つき)

## 検証済みの土台

- `ci/gates.py` のゲート一覧(10件): `stdlib_only` / `no_direct_platform_api` / `plugin_sandbox` / `snapshot_readonly` / `writer_lock` / `notify_fail_closed` / `install_pin` / `records_isolation` / `ext_contract_offline` / `tick_no_ext` (ci/gates.py:729-740)
- `ci/mine_gates.py --check`: dev-records の事故IDとゲート/回帰テストの対応を検査
- ci.yml の job は12個(scope・lint・pytest-linux・lint-test・hygiene・standalone-sdk・incident-gates・pytest-macos・macos・hermes-integration・publication-request・merge-gate-request)
- 既存の enforced 例: 生成表を PR が merge base のまま残すか(hygiene job「check generated docs on PR」ci.yml:292-298)、changes/*.json 要求(release-notes.yml:59-60「Require runtime change notes on PR」)、README 見直し記録(release-notes.yml:54,158 `readme_release.py --check`)、モジュール配置・import 禁止の一部(tests/meta/test_module_layout.py)、試行上限 `ATTEMPT_LIMIT = 5` (ci/agent_control.py:59)、size ラベル閾値 50/200/500/1000 (.github/workflows/labeler.yml:43-47)

---

## 1. DEVELOPMENT.md (142,676 bytes / 1425行)

| file | section | class | one-line justification |
|---|---|---|---|
| DEVELOPMENT.md | 冒頭ナビ L1-8 | CONTRACT | ROADMAP・リリース記録・CHANGELOG を正本と指定する canonical routing(コードから導けない) |
| DEVELOPMENT.md | 構成 L10-12 | CONTRACT | REPOSITORY_STRUCTURE.md を責務の正本と指定する routing |
| DEVELOPMENT.md | 目的からコードと資料を探す表 L14-28 | CONTRACT | 目的→配置の canonical 案内。ただし AGENTS.md「構成」と内容が重複(後述) |
| DEVELOPMENT.md | L29-31 flat import・v2/v3・復旧コピー | RESTATE | `_mcs_path` の重複停止と tests/meta/test_module_layout.py が強制済み。v2/v3 は tree に無く git 履歴のみ(AGENTS.md と同旨) |
| DEVELOPMENT.md | モジュール一覧 L33-605 | GENERATED | `GENERATED:modules`、51.0% を占める最大ブロック。update_readme.py 生成 |
| DEVELOPMENT.md | 関数内 import 使い分け L606-613 | JUDGMENT | 「先頭が原則」の style 判断は機械化困難。SDK 遅延 import 部分は ci/gates.py stdlib_only が強制済みでその限りでは RESTATE |
| DEVELOPMENT.md | データ・設定ファイル L614-640 | RESTATE | config キーと挙動は mcs/core/mcs_config.py・ingest/collection_stages.py・patients probe 実装が正確 |
| DEVELOPMENT.md | 運用 L641-690 | RESTATE | 冒頭自ら「正本は deployment/launchagents/README.md」と宣言。cron・trickle・discovery・exit code は run_check.py・fetch_jobs 実装が正本 |
| DEVELOPMENT.md | 運用 L690「生成ツールは稼働 checkout で実行しない」 | ENFORCEABLE | CI check 案: scripts/development/* が cwd/対象 checkout = `~/.mcs` (MCS_ROOT) を検出したら拒否。現状 text のみ(gates.py に無し) |
| DEVELOPMENT.md | 履歴取込 L692-706 | RESTATE | init_data.py の CLI・cursor・floor 挙動の翻訳 |
| DEVELOPMENT.md | 保存データの再利用 L707-730 | RESTATE | ledger.py・extract/rules・extract/llm・rollup.py の API 表面の翻訳 |
| DEVELOPMENT.md | 閲覧・依頼管理 冒頭 L731-736 | STALE-SUSPECT | L736「schema v5〜v9を読取り…現行schema v9へ移行」は矛盾: `mcs/core/ledger.py:59 SCHEMA_VERSION = 12`、mcs_view.py:56-62 のコメントは v6〜v12 を列挙 |
| DEVELOPMENT.md | mcs_view コマンド例 L738-752 | RESTATE | mcs_view argparse(= 直後の GENERATED:cli と二重) |
| DEVELOPMENT.md | コマンド一覧 L756-793 | GENERATED | `GENERATED:cli` |
| DEVELOPMENT.md | view 意味論 L794-824 | RESTATE | mcs_view・extract QC・再抽出の実装挙動(mcs/views/・extract/llm/) |
| DEVELOPMENT.md | 統計 intro L825-836 | RESTATE | mcs_stats CLI の翻訳 |
| DEVELOPMENT.md | 統計一覧 L837-871 | GENERATED | `GENERATED:stats` |
| DEVELOPMENT.md | 統計意味論 + mcs_refstats L872-943 | RESTATE | mcs/ops/mcs_refstats.py・views/mcs_stats.py・audit_cohort.py の挙動翻訳。承認経路は operation_contract が強制 |
| DEVELOPMENT.md | signals intro L944-954 | RESTATE | mcs_signals.evaluate の翻訳 |
| DEVELOPMENT.md | 検知器一覧 L955-975 | GENERATED | `GENERATED:signals` |
| DEVELOPMENT.md | signals 意味論 L976-1091 | RESTATE | 検知器・自己同一性・staff・view・digest・緊急度・却下・閾値 policy は mcs/signals/・mcs/notify/・clinical_urgency.py の実装が正本。最大の prose 塊(7.1%) |
| DEVELOPMENT.md | 抽出の誤り報告 L1092-1112 | RESTATE | extract_feedback・pending_pred 実装(extract/llm/・mcs_queries)の翻訳 |
| DEVELOPMENT.md | 依頼登録の承認规则 L1113-1124 | CONTRACT | 「エージェントは人の明示承認を得てから実行」は所有者プロセス規則。reason・command_id 等は operation_contract が検証済み |
| DEVELOPMENT.md | 依頼登録 JSON・receipt 意味論 L1126-1163 | RESTATE | mcs_requests/operation_contract の queue・receipt 実装が正本 |
| DEVELOPMENT.md | 認証 L1165-1177 | RESTATE | mcs_authentication・mcs_setup init の実装翻訳 |
| DEVELOPMENT.md | 安全ゲート L1178-1187 | RESTATE | no-redirect/snapshot 必須/writer lock は ci/gates.py(snapshot_readonly・writer_lock・no_direct_platform_api)とコードで強制済み。AGENTS.md 絶対ルールと重複 |
| DEVELOPMENT.md | 検証 L1188-1206 | CONTRACT | テスト隔離规则は所有者規則(AGENTS.md と重複・そちらが正本)。tmp_path 部分は pyproject/conftest の RESTATE |
| DEVELOPMENT.md | CIの構成と実行範囲 L1207-1253 | RESTATE | ci.yml・ci/ci_scope.py・ci/ci_gate.py が実行可能な正本。所有者決定部分(draft にテストを付けない方針等)は AGENTS.md に既出で重複 |
| DEVELOPMENT.md | CIの並列実行と診断 L1254-1313 | RESTATE | ci/run_pytest_groups.py・ci/pytest_shards.py・scripts/run_tests.sh・conftest の shard 機構の翻訳。durations 更新手順だけはコード外の運用知識(CONTRACT寄り) |
| DEVELOPMENT.md | hosted CI 不可時のローカル同等 L1314-1337 | CONTRACT | 代替実行を認める条件は所有者判断(AGENTS.md/RELEASE_NOTES.md と重複)。ci_local.sh の機構説明は RESTATE |
| DEVELOPMENT.md | 台帳・通知見出しの性能回帰 L1338-1354 | JUDGMENT | 性能評価の进め方の指針。索引仕様の説明部分は ledger_schema.py の RESTATE |
| DEVELOPMENT.md | 抽出品質の評価 L1355-1368 | RESTATE | extract_bench.py CLI の翻訳 |
| DEVELOPMENT.md | ubatch ベンチ L1369-1405 | CONTRACT | 所有者承認窓での手動手順・採用規則・最終判断は所有者、はコード外のプロセス契約。ガード挙動(exit 3/4)は llm_lane_bench.sh の RESTATE |
| DEVELOPMENT.md | 未検証残件 L1406-1411 | RECORD | 検証状態のスナップショット。生きた指示ではない |
| DEVELOPMENT.md | 技術資料 L1412-1425 | CONTRACT | 付録は他文書への routing(正本指定) |

per-file:
- bytes: 142,676
- クラス比(概算): GENERATED 54% / RESTATE 34% / CONTRACT 6% / JUDGMENT 2% / RECORD <1% / STALE-SUSPECT <1%(1行) / ENFORCEABLE <1%
- AGENTS.md/CLAUDE.md との重複: **大**。CI 構成(scope/full-ci/draft/6 lane/perf)・テスト隔離・安全ゲート・worktree 運用は AGENTS.md「コマンド」「絶対ルール」とほぼ同内容(AGENTS.md は詳細先として本書を指す)。目的表は AGENTS.md「構成」と重複

---

## 2. AUTOMATION.md (50,622 bytes / 444行)

| file | section | class | one-line justification |
|---|---|---|---|
| AUTOMATION.md | 冒頭 L1-5 | CONTRACT | 文書の scope 宣言(所有者プロセスの正本である自己指定) |
| AUTOMATION.md | 役割と入口 表+label排他 L7-15 | RESTATE | agent-control.yml `lock` job・ci/agent_control.py が排他・権限を実装済み |
| AUTOMATION.md | 担当交代・並行書込み禁止 L16-17 | CONTRACT | 人/エージェントの手順规则。コードは強制しない(並行は concurrency 設定が部分的に補助) |
| AUTOMATION.md | 投入前に指示らしき文を読む L18-23 | JUDGMENT | prompt injection への人的確認手順。機械化不能 |
| AUTOMATION.md | 相談モード L25-36 | RESTATE | agent-consult.yml の実装が正本。@codex 命名の理由は判断メモ(JUDGMENT) |
| AUTOMATION.md | 自動スキャン L38-54 | RESTATE | agent-scan.yml(cron `40 */2` 検証済)・ci/agent_scan.py の検査が実装。「内容を確かめてから担当を決める」は CONTRACT 要素 |
| AUTOMATION.md | agent-control.yml の構成 L56-66 | RESTATE | workflow yaml(ci.yml:workflow_run 等)の翻訳 |
| AUTOMATION.md | マージ判定ゲート L68-86 | RESTATE | ci/agent_control.py の merge-gate 判定・要人間承認パスリストが実装の正本 |
| AUTOMATION.md | 自動マージ予約の取り扱い L87-107 | RESTATE | ci/auto_merge.py `merge_pr`/`withdraw_inherited_reservations` が実装。ただし「AI エージェントは予約を付けない」(L105)は行動规则として CONTRACT 要素 |
| AUTOMATION.md | レビュー判定と merge-ready L108-155 | RESTATE | ci/agent_control.py `review_verdict`・merge-ready 判定が実装の正本。「席のレビューは数えない」等も実装済み |
| AUTOMATION.md | Dots つなぎマーカー L119-133 | CONTRACT | 外部エージェント(Dots)の行動を縛る運用契約。「マーカーを書くのは Dots だけ」はコードから導けない。形式自体は agent_control.py にも実装 |
| AUTOMATION.md | クラウド Claude レビュー L157-173 | RESTATE | agent-review.yml の実装が正本 |
| AUTOMATION.md | Dots の定期作業 L175-190 | CONTRACT | 運用者エージェントへの runbook。`--match-head-commit`・迂回禁止はコード外の行動契约 |
| AUTOMATION.md | 試行回数 L192-200 | RESTATE | `ATTEMPT_LIMIT = 5` (ci/agent_control.py:59) 検証済み。「分類は機械的に決められない」は JUDGMENT |
| AUTOMATION.md | CI 失敗の自動修正 L202-216 | RESTATE | agent-claude-repair.yml・agent-control.yml の実装が正本 |
| AUTOMATION.md | CodeRabbit Autofix L218-233 | RESTATE | coderabbit-autofix.yml・.coderabbit.yaml が正本。「使う前に Autofix を止める」は運用 CONTRACT 要素 |
| AUTOMATION.md | レビュー指摘の Claude 修正 L235-259 | RESTATE | agent-review-fix.yml の実装が正本 |
| AUTOMATION.md | main-sync・生成表 L261-285 | RESTATE | main-sync.yml が実装の正本。「生成表は PR に含めない」规则は hygiene job が強制済み(ci.yml:292-298)で、AGENTS.md にも重複 |
| AUTOMATION.md | issue-status L287-305 | RESTATE | issue-status.yml(cron `*/10` 検証済)・ci/issue_status.py が正本 |
| AUTOMATION.md | 停止スイッチ L307-326 | CONTRACT | 停止・再開の運用 runbook。変数の効力自体は ci/auto_merge.py:801,872・agent_control.py:498 が実装 |
| AUTOMATION.md | 自動マージ L328-354 | CONTRACT | 有効化前の8項目合成検証の要求・「マージ済み≠提供済み」は所有者プロセス決定。条件の機構は ci/auto_merge.py の RESTATE |
| AUTOMATION.md | 所有者が行う設定 L356-399 | CONTRACT | GitHub 設定の runbook。リポジトリ外の状態なのでコードから導けない canonical 手順 |
| AUTOMATION.md | event policy・#121 の記録 L400-405 | RECORD | 2026-12-02 の GitHub 仕様変更と作成済み policy の状態記録 |
| AUTOMATION.md | deploy key・tag ruleset L406-439 | CONTRACT | 所有者限定の設定 runbook(SECURITY.md のタグ信頼境界と連関) |
| AUTOMATION.md | データの扱い L441-444 | CONTRACT | 所有者ポリシー。AGENTS.md 絶対ルール(患者データを repo に入れない)と重複 |

per-file:
- bytes: 50,622
- クラス比(概算): RESTATE 55% / CONTRACT 30% / JUDGMENT 5% / RECORD 5% / ENFORCEABLE <2% / STALE-SUSPECT 0%
- AGENTS.md/CLAUDE.md との重複: **小〜中**。AGENTS.md「連携」は担当ラベル意味論の要約+本書への pointer のみ。患者データ规则・生成表规则は両方に重複記載

ENFORCEABLE 候補(現状 text のみ):
- 「担当交代時に旧担当の実行終了を確かめる」— CI check 案: label 付替イベント時に前担当の in-flight run 有無を agent-control lock job が検査。現状は人の手順
- 8項目の自動マージ受入試験 — 合成 E2E テストとして CI 化可能(現状は手動検証リスト)

---

## 3. REPOSITORY_STRUCTURE.md (34,767 bytes / 156行)

| file | section | class | one-line justification |
|---|---|---|---|
| REPOSITORY_STRUCTURE.md | 冒頭 L1-3 | CONTRACT | 文書間の正本関係を指定する routing |
| REPOSITORY_STRUCTURE.md | 設定や記録をどこから読むか L5-15 | CONTRACT | 「snapshot・配送記録・backup を設定の入力に使わない」等はアーキテクチャ规则。config.json キー部分は mcs_config.py の RESTATE 要素 |
| REPOSITORY_STRUCTURE.md | core 直下に残すファイルの規則 L19 | ENFORCEABLE | CI check 案: mcs/core/ 直下の .py を許可リストと照合する lint。tests/meta/test_module_layout.py が一部の配置を pin するが包括チェックは無し |
| REPOSITORY_STRUCTURE.md | 実行コードの所有先 表 L21-65 | RESTATE | 現行のモジュール編成の記述。docstring 先頭文を集めた DEVELOPMENT.md の GENERATED:modules 表が同じ情報を機械的正確さで持つ |
| REPOSITORY_STRUCTURE.md | homecare の import 方向规则 L51 | ENFORCEABLE | CI check 案: `mcs/homecare/pharmacy/` 等が `homecare/core` 以外のモジュールを import しない lint(homecare_catalog 経由の一方通行)。ci/gates.py に無し |
| REPOSITORY_STRUCTURE.md | 運用コード配置 L67-86 | RESTATE | ops/ 配下の現行配置の記述。test_module_layout.py が一部 pin 済み。残す規則部分は CONTRACT 要素 |
| REPOSITORY_STRUCTURE.md | 主要な依存方向 L88-115 | CONTRACT | 「正本は X」「CLI facade へ戻らない」等の設計规则は所有者の設計意図で、コードの現状からは導けない禁止方向。一部は test_module_layout.py が強制済み |
| REPOSITORY_STRUCTURE.md | 依存方向の個別禁止(遅延 import 禁止等) L97-103 | ENFORCEABLE | CI check 案: semantic/* が semantic CLI facade を遅延 import しない AST lint(gates.py の手法で実装可能)。現状 text のみ |
| REPOSITORY_STRUCTURE.md | 統括に残す状態と互換入口 L117-123 | CONTRACT | writer/lock/互換の所有は設計契约。借用 FD 等は JUDGMENT 要素 |
| REPOSITORY_STRUCTURE.md | 移植・拡張時の境界 表 L125-142 | CONTRACT | 「変更したい内容→最初に確認する正本」はエージェント向け canonical マップでコードから導けない |
| REPOSITORY_STRUCTURE.md | 残す互換契約 L144-150 | RESTATE | SCHEMA_VERSION/CARD_LAYOUT literal・validate_config の維持は tests/core/test_migration_bind_bounds.py・tests/meta fixture 群が検証済み |
| REPOSITORY_STRUCTURE.md | 検証と現在の制約 L152-156 | RESTATE | テスト隔離は AGENTS.md と重複。digest/指紋の変更検知规则は semantic_candidate._MODULES(検証済み・存在)と generation テストが強制 |

per-file:
- bytes: 34,767
- クラス比(概算): RESTATE 50% / CONTRACT 30% / ENFORCEABLE 10% / JUDGMENT 8% / RECORD 0% / STALE-SUSPECT 0%(抽样検証では核心/ledger の6 Mixin 等は正確)
- AGENTS.md/CLAUDE.md との重複: **中**。AGENTS.md「構成」は本書の圧縮版。homecare・依存方向の詳細は本書のみ

---

## 4. LLM_RUNTIME.md (22,716 bytes / 118行)

| file | section | class | one-line justification |
|---|---|---|---|
| LLM_RUNTIME.md | 冒頭 L1-8 | CONTRACT | specs/SECURITY/deployment を正本と指定し、本書は説明と断じる routing |
| LLM_RUNTIME.md | 呼出しから保存まで 表 L10-31 | RESTATE | extract/llm/・semantic/・patients/ のモジュール所有の翻訳(REPOSITORY_STRUCTURE と二重)。epoch 機構は semantic_reprocess・scheduler_state が正本 |
| LLM_RUNTIME.md | レーンと admission L33-44 | RESTATE | local_llm.LANES・llm_admission.DEFAULT_ROUTES が正本。「open_epoch の呼出元が本番に無い」は grep で検証済み(定義のみ、mcs/llm/admission/llm_admission.py:403)で現状正確だがコードから読める事実 |
| LLM_RUNTIME.md | 生成と再試行の上限 L46-68 | RESTATE | 定数を抽样検証済みで正確: TIMEOUT=300(extract_llm_source_contract.py:97)・MAX_TOKENS=1600(extract_llm_prompts.py:11)・LLM_TIMEOUT=600/LLM_MAX_TOKENS=4096(semantic_transport.py:637,642)・CALL_SECONDS=300(patient_context_refresh_state.py:85)。HOLD_EPOCH 規則は tests/extract/test_attachment_contract_generation.py が強制済み |
| LLM_RUNTIME.md | Jev と評価の境界 L70-99 | RESTATE | cloud_profile_contract・cloud_policy・semantic_jev の実装を極めて詳細に翻訳。既定モデル jev-1.14.0 は semantic_jev.py:65 で検証済み。最長の単一段落(L88-89)は実装の逐語的写し |
| LLM_RUNTIME.md | 評価の offline 判断 L101-107 | JUDGMENT | 「eval/local_only の名前だけで offline と判断せず引数と呼出先を確認」はエージェントの判断指針で機械化不能 |
| LLM_RUNTIME.md | 変更時の確認先 L109-118 | RESTATE | digest/指紋の確認规则は generation テストが強制済み。測定値の正直さ(欠測は null)は実装と RELEASE_NOTES 系の規則の翻訳 |

per-file:
- bytes: 22,716
- クラス比(概算): RESTATE 80% / JUDGMENT 10% / CONTRACT 8% / RECORD 2% / 他 0%
- AGENTS.md/CLAUDE.md との重複: **小**。AGENTS.md は LLM 枠の要約のみで本書を pointer。内容の重複はほぼ無し

---

## 5. GITHUB_WORKFLOW.md (22,197 bytes / 172行)

| file | section | class | one-line justification |
|---|---|---|---|
| GITHUB_WORKFLOW.md | 冒頭 L1-4 | CONTRACT | labels.json をラベル定義の正本と指定 |
| GITHUB_WORKFLOW.md | まず見る場所 L6-15 | CONTRACT | ラベル検索の canonical ナビ(人の運用规则) |
| GITHUB_WORKFLOW.md | ラベルの種類 L17-29 | CONTRACT | 軸ごとの付け方は所有者の運用規約。size/領域の自動付与の記述は labeler.yml の RESTATE 要素(閾値 50/200/500/1000 検証済み) |
| GITHUB_WORKFLOW.md | 版のラベルの意味 L31-38 | CONTRACT | 運用規約。labels.json の版ラベル(v1.2.0/v1.2.2/v1.3.4〜v1.13.0)と milestone(v1.2.0/v1.2.2 のみ)を検証済みで現状と一致 |
| GITHUB_WORKFLOW.md | 作業の流れ L40-46 | CONTRACT | issue/PR の作り方・Closes/Related の使い分けは所有者プロセス规则。実データ禁止は AGENTS.md と重複 |
| GITHUB_WORKFLOW.md | 実装グループ L48-73 | CONTRACT | 所有者決定(2026-11-17)の正本。期間/規模の上限・3本まで・merge commit はコードから導けない。AGENTS.md は要約+本書への pointer |
| GITHUB_WORKFLOW.md | 根拠リンク L70-73 | RECORD | DORA/Fowler 等の採用根拠の記録(2026-11-17確認) |
| GITHUB_WORKFLOW.md | 補助PR・検証結果の管理 L75-83 | CONTRACT | 検証の正直な記録规则は所有者规则(AGENTS.md 2026-10-31 规则と重複) |
| GITHUB_WORKFLOW.md | ラベルの追加・変更 L85-101 | CONTRACT | 一括変更の承認要件は所有者规则。同期機構の説明は labels-sync.yml/labeler.yml の RESTATE 要素 |
| GITHUB_WORKFLOW.md | 色と状態の読み方 L105-115 | JUDGMENT | 「色だけで判定せず」等は読み手の判断指針。rename 運用は規約要素 |
| GITHUB_WORKFLOW.md | 移行の検証と同時操作 L118-124 | RESTATE | check_labels_sync.py(hygiene job でも実行)が正本。競合の残る注意は JUDGMENT 要素 |
| GITHUB_WORKFLOW.md | 種別の選び方と検索 L127-139 | CONTRACT | 種別ラベルの運用規約。Qiita 参考記述は RECORD 要素 |
| GITHUB_WORKFLOW.md | 変更分だけの定義同期 L142-148 | RESTATE | labels-sync.yml の差分同期実装が正本 |
| GITHUB_WORKFLOW.md | 待ち理由と影響分類 L151-172 | CONTRACT | ラベル意味論と解除基準の canonical 規約 |

per-file:
- bytes: 22,197
- クラス比(概算): CONTRACT 60% / RESTATE 25% / JUDGMENT 8% / RECORD 7% / 他 0%
- AGENTS.md/CLAUDE.md との重複: **中〜大**。実装グループ・worktree 手順は AGENTS.md「コマンド」に圧縮版が重複(本書が詳細の正本)。検証記録の诚实规则も重複

---

## 6. RELEASE_NOTES.md (18,855 bytes / 180行)

| file | section | class | one-line justification |
|---|---|---|---|
| RELEASE_NOTES.md | 冒頭 L1-5 | CONTRACT | CHANGELOG を正本とする宣言 |
| RELEASE_NOTES.md | バージョン番号の方針 L7-40 | CONTRACT | SemVer 採用の所有者ポリシー(2026-10-23)。build の機械検査部分は release_notes.py が実装 |
| RELEASE_NOTES.md | 段落と順番 L42-61 | CONTRACT | 形式仕様の正本。release_notes.py check と release-notes.yml CI が実装側(因果は文書→コードで CONTRACT) |
| RELEASE_NOTES.md | 文章と見せ方 L63-76 | JUDGMENT | 書き方の品質指針(太字タイトル・1〜3文・目的ごとにまとめる)は機械化不能な編集判断 |
| RELEASE_NOTES.md | 変更の比較と視覚資料 L78-86 | CONTRACT | 毎回画像1点・PNG・ハッシュ照合は所有者のリリース要件。確認手順の性質上 CI 化が難しい |
| RELEASE_NOTES.md | 画像照合の確認 L86 | ENFORCEABLE | CI check 案: export 時に画像参照の SHA256 を同梱ファイルと照合する release_notes.py の検査(現状は手順書きどおりの手動照合。「CHANGELOGとReleaseの書出しで画像の参照先を検査する」とあるが参照先検査のみ実装) |
| RELEASE_NOTES.md | 開発時の記録 L88-95 | CONTRACT | changes/*.json 规则の正本(AGENTS.md と重複)。release-notes.yml:59-60 が PR で強制済み |
| RELEASE_NOTES.md | リリース準備 L97-130 | CONTRACT | release-mcs skill に従う手順の正本。QA_VERSION・薬価 runway(tests/release/test_cloud_price_runway.py が強制)部分は RESTATE/enforced 要素 |
| RELEASE_NOTES.md | 失敗項目の再検証と受入 L132-143 | CONTRACT | 所有者決定(2026-10-31)の正本。AGENTS.md「コマンド」と重複 |
| RELEASE_NOTES.md | L137「job は11個に増えました」 | STALE-SUSPECT | 矛盾: ci.yml の job は12個(検証済み)。DEVELOPMENT.md L1209「12個です」が正しい |
| RELEASE_NOTES.md | GitHub との自動同期 L145-155 | RESTATE | release-notes.yml・sync_release_notes.py の実装が正本 |
| RELEASE_NOTES.md | 文字数上限 L156-178 | RESTATE | release_notes.py の BODY_LIMIT/DETAILS_FILE_LIMIT 実装が正本。公開運用の判断部分は CONTRACT 要素 |

per-file:
- bytes: 18,855
- クラス比(概算): CONTRACT 50% / RESTATE 25% / JUDGMENT 15% / RECORD 3% / ENFORCEABLE 3% / STALE-SUSPECT 2%(1行)
- AGENTS.md/CLAUDE.md との重複: **中**。再検証ルール(2026-10-31)と changes/*.json 规则は AGENTS.md に重複記載(記録方法の正本は本書)

---

## 7. SEMANTIC_GENERATION_CONTRACT_DESIGN.md (17,211 bytes / 222行)

| file | section | class | one-line justification |
|---|---|---|---|
| SEMANTIC_GENERATION_CONTRACT_DESIGN.md | 目的 L3-7 | JUDGMENT | issue #739 の設計動機。再処理を止めず無関係な変更で全件再処理しない方針は設計判断 |
| SEMANTIC_GENERATION_CONTRACT_DESIGN.md | 用語 L9-15 | JUDGMENT | 意味契約/実装識別/実行条件の三分は設計提案(未採用の決まり事)。採用後は CONTRACT 化し得る |
| SEMANTIC_GENERATION_CONTRACT_DESIGN.md | 現行の識別値 L17-36 | RESTATE | semantic_runtime.execution_generation(存在検証済み semantic_runtime.py:180)の構成の翻訳。「現行」の記述ゆえドリフトリスク |
| SEMANTIC_GENERATION_CONTRACT_DESIGN.md | extraction v2 generation L38-48 | RESTATE | v2_generation(semantic_extraction.py:49)が inference version+model+prompt hash+plan+size から作られることを検証済みで正確 |
| SEMANTIC_GENERATION_CONTRACT_DESIGN.md | cloud provider contract L50-60 | RESTATE | cloud_profile_contract の現行 hash 構成の翻訳 |
| SEMANTIC_GENERATION_CONTRACT_DESIGN.md | candidate fingerprint L62-72 | RESTATE | semantic_candidate.candidate_fingerprint(_MODULES 存在検証済み)の翻訳+分割提案(JUDGMENT) |
| SEMANTIC_GENERATION_CONTRACT_DESIGN.md | 患者コンテキスト・proof generation L73-86 | RESTATE | semantic_reprocess._reprocess_proof_generation(存在検証済み semantic_reprocess.py:64)の翻訳+命名提案 |
| SEMANTIC_GENERATION_CONTRACT_DESIGN.md | 変更の分類表 L88-104 | JUDGMENT | 何が意味変更かの分類規準は設計の中核判断。機械化は「分類テスト」として構想があるのみ |
| SEMANTIC_GENERATION_CONTRACT_DESIGN.md | 互換性マトリクス L106-117 | JUDGMENT | 保存済み結果の扱いの設計判断 |
| SEMANTIC_GENERATION_CONTRACT_DESIGN.md | 設計 L119-171 | JUDGMENT | 3識別値・手で上げる世代・無失効移行・producer別現行性は設計提案。分類テスト構想は ENFORCEABLE 的だが未実装の設計内部 |
| SEMANTIC_GENERATION_CONTRACT_DESIGN.md | 移行手順 L173-183 | RECORD | 7段階の作業計画。双書きは部分的に着手中の形跡あり: v2_meaning_generation/chunk_implementation_identity が semantic_extraction.py:60,66 に存在し :738-739 で artifact meta に書込み済み(提案の一部実装。文書は未更新) |
| SEMANTIC_GENERATION_CONTRACT_DESIGN.md | 影響する保存状態 L185-194 | RESTATE | fetch_jobs payload・artifact の現行構造の翻訳 |
| SEMANTIC_GENERATION_CONTRACT_DESIGN.md | issue案 L196-207 | RECORD | 起票提案のリスト。項目2(extraction v2 の意味/実装分離)は上記の通り一部実装済みで陳腐化しつつある |
| SEMANTIC_GENERATION_CONTRACT_DESIGN.md | owner判断が必要な点 L209-214 | JUDGMENT | 明示的に所有者判断待ちの論点リスト |
| SEMANTIC_GENERATION_CONTRACT_DESIGN.md | 非目標 L216-222 | RECORD | スコープ宣言(他 issue への振り分け) |

per-file:
- bytes: 17,211
- クラス比(概算): JUDGMENT 40% / RESTATE 35% / RECORD 22% / CONTRACT 3% / 他 0%
- AGENTS.md/CLAUDE.md との重複: **無し**
- 備考: 「現行」記述は検証時点で正確だが、コードの進行(意味世代の双書き開始)で設計文書として陳腐化中。 living な契約文書ではなく issue #739 の設計記録としての性格が強い

---

## 8. RESPONSIBILITY_SPLIT.md (8,864 bytes / 65行)

| file | section | class | one-line justification |
|---|---|---|---|
| RESPONSIBILITY_SPLIT.md | 冒頭 L1-3 | RECORD | 自ら「2026-11-05の開発候補の配置…公開・本番適用の記録ではない」と日付つきスナップショットと宣言 |
| RESPONSIBILITY_SPLIT.md | 分離の単位と依存方向 L5-37 | RESTATE | 所有先表は living な REPOSITORY_STRUCTURE.md に重複(そちらが正本)。補助数「抽出17」は現在 extract_llm_*.py が20件で、日付つき記録ゆえ矛盾ではないが最新ではない |
| RESPONSIBILITY_SPLIT.md | 共有状態と移動後の互換性 L39-45 | RESTATE | _CALL_NOTES 等の所有先はコードが正本。SCHEMA_VERSION/CARD_LAYOUT literal の互換契约は tests/meta fixture が検証済みで REPOSITORY_STRUCTURE.md L150 に重複 |
| RESPONSIBILITY_SPLIT.md | 臨床処理の変更検知 L47-51 | RESTATE | digest 検知の対象は semantic_candidate._MODULES と generation テストが強制。「計33補助モジュール」は分割当時の数値 |
| RESPONSIBILITY_SPLIT.md | 導入物と独立復旧 L53-59 | CONTRACT | 復旧ツールの世代一体保持・入口単独差替え禁止は現在も効く運用契约(REPOSITORY_STRUCTURE.md L115,123 に重複)。install.sh/deployment/recovery が実装 |
| RESPONSIBILITY_SPLIT.md | 局所測定の範囲 L61-65 | RECORD | 1回限りの性能計測報告(0.04433→0.02591秒)。測定条件の限定は正直だが生きた指示ではない |

per-file:
- bytes: 8,864
- クラス比(概算): RESTATE 45% / RECORD 30% / CONTRACT 20% / JUDGMENT 5%
- AGENTS.md/CLAUDE.md との重複: **中**(間接)。直接の重複は少ないが、内容の大半が living な REPOSITORY_STRUCTURE.md と重複。冒頭の宣言どおり日付つき記録で、REPOSITORY_STRUCTURE.md L3 から「互換性の根拠」として参照される位置づけ

---

## 9. README_MAINTENANCE.md (7,909 bytes / 90行)

| file | section | class | one-line justification |
|---|---|---|---|
| README_MAINTENANCE.md | 冒頭 L1-5 | JUDGMENT | README の読者設計と訴求しない方針は編集方針の判断 |
| README_MAINTENANCE.md | 見せ方のルール L7-21 | CONTRACT | 画面例の扱い・Slack 推奨・合成図の区別は所有者の編集規約(AGENTS.md の画面規則と一部重複)。アンカー維持は CI 検査あり |
| README_MAINTENANCE.md | 自動生成する部分 L23-36 | RESTATE | GENERATED:release の同期は readme_release.py/update_readme.py が実装し update_readme.py --check が強制。「生成部分は手で編集しない」は AGENTS.md と重複する CONTRACT 要素 |
| README_MAINTENANCE.md | 同じ未公開版への追補 L38-56 | CONTRACT | 追補手順と検証記録の正直さ(失敗の読替え禁止・receipt 区別)は所有者プロセス规则。RELEASE_NOTES.md/AGENTS.md と重複 |
| README_MAINTENANCE.md | 毎回リリース時に見直す部分 L58-90 | CONTRACT | 5項目見直しと readme-review.json 記録はプロセス契约。release-notes.yml:54,158 の readme_release.py --check が版一致を強制済み。「何を照合したか」を書く中身は JUDGMENT 要素 |

per-file:
- bytes: 7,909
- クラス比(概算): CONTRACT 50% / RESTATE 25% / JUDGMENT 25%
- AGENTS.md/CLAUDE.md との重複: **中**。生成ブロック不手編集・画面再生成・検証記録の诚实さは AGENTS.md「生成物・変更記録・リリース」と重複(AGENTS.md は本書を pointer)

---

## 10. RUNTIME_STABILITY.md (7,435 bytes / 68行)

| file | section | class | one-line justification |
|---|---|---|---|
| RUNTIME_STABILITY.md | 冒頭 L1-4 | RECORD | 「2026-11-03の調査…22項目を追跡」「本番での解消を示すものではない」と状態記録を自己宣言 |
| RUNTIME_STABILITY.md | 今回の実装 L6-14 | RECORD | 当該変更候補がやったことの記録(現行コードの説明ではあるが変更記録の体裁) |
| RUNTIME_STABILITY.md | 全項目の対応表 L16-43 | RECORD | 「配備後に確認する」等の確認待ち状態を含む追跡表。1か月前の状態でフォロー形跡は文書に無し |
| RUNTIME_STABILITY.md | 過去の障害記録 L45-52 | RECORD | 障害群と対応の履歴 |
| RUNTIME_STABILITY.md | 適用と評価 L54-60 | RESTATE | 再起動が必要な対象は AGENTS.md 絶対ルール(Hermes plugin/LINE WORKS の再起動)に重複。比較計画部分は RECORD 要素 |
| RUNTIME_STABILITY.md | 検証結果 L63-68 | RECORD | 当時のテスト結果(1,721/1,730 等)と Devin レビュー未到着の記録 |

per-file:
- bytes: 7,435
- クラス比(概算): RECORD 85% / RESTATE 12% / CONTRACT 3%
- AGENTS.md/CLAUDE.md との重複: **小**(再起動規則のみ)
- 備考: 全体が日付つき追跡記録で living な指示をほぼ含まない。docs/dev-records/ への移管候補

---

## 全ファイル横断の所見

1. **GENERATED の扱い**: DEVELOPMENT.md は 54.3% が機械生成(modules/cli/stats/signals)。prose 監査の対象は残り 45.7%(約65 KB)。生成表を PR に含めない规则は hygiene job が強制済みで ENFORCEABLE ではない
2. **最大の RESTATE 塊**: DEVELOPMENT.md の signals/view/stats/運用(挙動記述)と LLM_RUNTIME.md の Jev/cloud 境界、AUTOMATION.md の workflow 機構説明。これらはコードが正本で、AGENTS.md L139「食い違うときはコードに従う」の対象。prose を削っても情報は失われないが、エージェントが1箇所で挙動を把握する索引価値はある
3. **真の CONTRACT 集中地**: GITHUB_WORKFLOW.md(実装グループ・ラベル運用)、AUTOMATION.md(停止・設定 runbook・Dots 行動契约)、RELEASE_NOTES.md(版番号・再検証ポリシー)。所有者決定の日付つき引用が正本の証
4. **STALE-SUSPECT は2件のみ**(両方とも検証済み): DEVELOPMENT.md L736 の schema v5〜v9(現行 v12)、RELEASE_NOTES.md L137 の job 11個(現行12個)
5. **ENFORCEABLE の主な未実装チェック**: (a) mcs/core/ 直下ファイルの許可リスト lint、(b) homecare の import 方向 lint、(c) semantic の CLI facade 遅延 import 禁止の AST lint、(d) 生成ツールの稼働 checkout 検出、(e) Release 画像 SHA256 照合の自動化、(f) 自動マージ受入8項目の合成 E2E 化。いずれも ci/gates.py に未収録
6. **RECORD 化している文書**: RUNTIME_STABILITY.md(全体)と RESPONSIBILITY_SPLIT.md(大半)は日付つき記録で、living 参照は REPOSITORY_STRUCTURE.md 側。SEMANTIC_GENERATION_CONTRACT_DESIGN.md は issue #739 の設計記録で、双書きが一部実装済み(semantic_extraction.py:60,66,738-739)のため進行に追随していない
7. **AGENTS.md/CLAUDE.md との重複マップ**: CI 構成・テスト隔離・安全ゲート・worktree/実装グループ・再検証ルール・changes 规则・生成物不手編集は AGENTS.md と docs/development/ 側で二重記載。現状は AGENTS.md が圧縮版+pointer となっており破綻は少ないが、docs 側の詳細もコードの RESTATE が多く、三重管理(コード/AGENTS/docs)の箇所がある

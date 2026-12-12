# CLAUDE.md — hermes-mcs

MCS の医療・介護チャットを収集・解析するローカルシステム。概要は `README.md`・`SECURITY.md`、構成と責務は `docs/development/REPOSITORY_STRUCTURE.md`、
文書の一覧は `docs/README.md`。このMacへの導入・更新・復旧の依頼は開発作業ではない。`docs/guides/AGENT_START.md` の分岐から
`docs/guides/SETUP_AGENT.md`（新規）か `docs/guides/UPGRADE_AGENT.md`（導入済み・復旧）を選んで従う。

## コード品質と構造設計

- 常にコードをクリーンに保ち、適切にモジュール化し、アーキテクチャと関心の分離を守る。依頼されたことだけを理由に機能や例外を継ぎ足さず、既存の責務・共通経路へ組み込む。
- 簡潔な実装が見つからずリファクタリングが必要なら、継ぎ足す前に該当する実装を止め、問題・推奨する整理・影響範囲を伝える。最小変更は構造の健全性と検証・互換性を満たす範囲で選ぶ。この方針は無関係な全面改修・安全ゲートの変更・外部操作の権限を追加しない。

## 絶対ルール

- push・PR・merge・tag・Release 公開・配備・常駐サービスの再起動・本番DBや実データの変更は、ユーザーが明示した範囲だけ行う。
  この文書はそれらの承認にならない。worktree の作成、読取り、ローカルの検証は確認なしで進めてよい。
  例外は1つだけ: 実装グループの作業PRは、CI が通れば担当エージェントが `group/<名前>` へマージしてよい（所有者 2026-11-17。main・release・その他のブランチへの merge は含まない。`docs/development/GITHUB_WORKFLOW.md`「実装グループ」）。
- 収集・解析コアは標準ライブラリのみ。新しい外部依存を足さない。例外の正確な許可リストは `ci/gates.py` が正本として
  持ち機械的に強制する（stdlib_only）。許可を通常の adapter へ広げない。Hermes モードでは Slack/Discord の独自 Bot・認証情報・REST 接続を作らない（no_direct_platform_api・plugin_sandbox）。
  standalone のトークンは root 配下の私有JSON（優先）か `.env`（0600）だけから読み、SDK は関数内で import し、proxy 環境変数は起動時に除去する。
- テストは一時DB+スタブのみ。実 MCS・Discord・Slack・LINE WORKS・Keychain・原本DB・ローカルLLM・Jev に一切アクセスしない。
  例外は `fresh-install.yml` だけで、毎回作り直す GitHub の macOS ランナーのキーチェーンで合成の値を登録・読み取りしてよい（所有者 2026-11-23）。
- 患者データ・秘密値を repo に入れない（`data/`・`.env`・`config.json` 等は ignore 済み）。ベンチ・few-shot・fixture は完全合成のみ（実投稿の匿名化も不可）。
- 安全ゲートを壊さない。既読化は snapshot timestamp 必須、通信は no-redirect/no-proxy（例外は `SECURITY.md` の添付取得だけ）、人承認操作は `--confirm-human`+`reason`+receipt 経路だけ。
- クラウドの費用上限の変更は、意図した設計として人の承認操作を要しません（SECURITY.md・docs/guides/CLOUD_LLM.md）。
- 「記録が見つからない」≠「対応がなかった」。未対応・未返信の候補は断定しない文言で区別し、未取得・取得失敗は明示する。
  観測済みの0件（スタンプなし等）は行ごと省略してよい。チャット表示に責任回避の但し書きや「AI判定」等の出所ラベルを付けない（所有者 2026-10-08）。
- `ledger.py`・`mcs_adapter.py`・`semantic_drain.py` を行数だけで機械分割しない。
- Hermes plugin の変更は gateway 再起動まで反映されず、旧 worker が新 spec を処理すると本文・添付が欠落し得る。LINE WORKS は独立アダプターの
  再起動が必要（`docs/guides/LINEWORKS.md`）。未適用なら報告する。`deployment/` の編集は実機に適用されない。

## コマンド

```bash
scripts/run_tests.sh [tests/<領域>/]  # tests/・integration/
make lint  # ruff（CI と同じ範囲）
python3 scripts/development/update_readme.py [--check]
python3 ci/gates.py
python3 ci/mine_gates.py --check
```

- worktree には `.venv` が無いので、pytest の入った Python を `MCS_TEST_PYTHON` に指定する。
- ユーザー指示（2026-10-31）により、失敗項目を修正して再検証が通れば、既存結果と合わせて全体を合格扱いとし、全体 suite・同一SHAの全6ジョブの再実行は必須にしない。実行済み・失敗後に再検証済み・未実行を区別し、実行していないCIを実測成功と記録しない（記録方法は `docs/development/RELEASE_NOTES.md`）。
- 作業は原則 git worktree で行う（所有者 2026-11-17）。作業（ブランチ）ごとに1つ作り、既存の checkout でブランチを切り替えない。終わったら片付ける。
  まとまった作業は実装グループ（`group/<名前>` ブランチとその worktree、main 向けの PR 1本）にまとめる（`docs/development/GITHUB_WORKFLOW.md`「実装グループ」）。
  置き場所は Mac では `~/.mcs-wt/<名前>`。Codex・Herdr などが自動で作る worktree はその既定の場所でよいが、稼働 checkout `~/.mcs` の配下には作らない。
  クラウドのセッションも同じで、最初の clone は割り当てられたブランチのまま使い、別のブランチ・PR・比較用の版は clone の外 `../hermes-mcs-wt/<名前>` に worktree を足して扱う。
  `main` は worktree に取り出さず、`origin/main`（別ブランチ向けの補助PRはその base のブランチ）から新しいブランチを作る。見るだけ・検証だけなら `--detach`。GitHub Actions のジョブでは worktree を作らない。

  ```bash
  git fetch origin
  git worktree add -b <branch> ~/.mcs-wt/<名前> origin/main  # 既存ブランチは: git worktree add ~/.mcs-wt/<名前> <branch>
  git worktree remove ~/.mcs-wt/<名前>  # merge 後。未commit変更があれば止まるので確かめてから
  git worktree prune  # 手で消したフォルダの登録を掃除
  ```

- 導入先 `~/.mcs`（`MCS_ROOT`）は稼働中の checkout で、原本DB・設定を持つ。開発・検証は worktree で行い、そこの未commit変更を巻き込まない。
  稼働中の Mac ではローカルで pytest を回さず、GitHub Actions で確かめる（所有者 2026-12-08。原本DBのある checkout では `run_tests.sh` が止まる）。稼働環境と切り離されたクラウドの実行環境では回してよく、並列にも走らせてよい（所有者 2026-11-16）。
- macOS の BSD `sed` は `\b` を扱わない。単語境界の置換は `perl -pi` を使う。改名後の呼出元確認は `git grep` の結果を切り詰めずに全件見る。
- Hermes 実SDKとの統合は CI の pinned Hermes 環境で別に検証される。ローカル pytest の成功と区別する。
- PR は下書きにしない。「全6ジョブ」は `ci.yml` の6つの必須 lane を指す（構成の正本は ci.yml と `docs/development/DEVELOPMENT.md`「CIの構成と実行範囲」）。
- `python3 mcs/ops/mcs_setup.py check` / `make setup-check` は実機診断。合成 fixture のテストの代わりに実行しない。

## 構成

- ディレクトリと責務は `docs/development/REPOSITORY_STRUCTURE.md`。LLM 枠・定期ジョブ・収集間隔・抽出世代・QC・公開条件・モデルの既定は要約から固定せず、
  仕様とコード（`mcs/llm/admission/llm_slot_schedule.py`・`mcs/core/scheduled_jobs.py`・`mcs/extract/`・`mcs/semantic/`）で確かめる。
- flat import を維持する。`mcs/` 直下の import モジュールは `_mcs_path.py` だけ。同名モジュールの重複は `_mcs_path` が起動時に止めるが、直下の旧ファイルはこの検査の対象外なので配備時に残さない。
- `ci/gates.py` の docstring_summary・no_eval_import・repo_layout が docstring・eval の import・ディレクトリ構成を検査する。第一層ディレクトリを足すときは `deployment/` のパス表記も更新する。
- 推奨通知先と README 先頭画面は Slack、Discord は対応する選択肢として残す。

## 生成物・変更記録・リリース

- 生成部分は手編集しない。`README.md` の `GENERATED:release` は `update_readme.py` で作り直して PR に含め、`DEVELOPMENT.md` の生成表は PR に含めない。
- Slack 画面例は完全合成の説明図。画面を変えたら SVG・PNG を一緒に再生成する（`docs/screenshots/slack-gallery/README.md`）。
- 実行時の挙動を追加・変更・修正・削除したら、同じ作業内で `changes/<識別子>.json` を日本語で作る（形式 `changes/README.md`）。summary は利用者への影響を先に、
  モデル・取得範囲・通知・既読化・承認条件・既定値の変更を省略せずに書き、根拠のない性能数値・実患者情報・実投稿の匿名化例は書かない。
- リリースは `release-mcs` skill（`~/.agents/skills/release-mcs/SKILL.md`）と `docs/development/RELEASE_NOTES.md`・`docs/development/README_MAINTENANCE.md` に従う。
  `resources/drug-master/` は公式 master の原本で、実患者データでも fixture でもない。同梱の更新確認・検証と私有辞書への変換・承認・有効化を分け、本番辞書を自動で承認・有効化しない。

## 処理経路の整理

- 機能追加・修正のたびに関連する複雑な処理経路と重複分岐を見直し、既存の共通経路へ段階的に集約し続ける。呼出元と互換性を確認し、認証・予算・人承認・データ保護の条件を維持する。経路ごとの例外や代替処理を足す前に、共通処理で解決できるかを検討する。

## 並列開発

- 独立した実装は所有ファイル・依存・受入条件を分けて並列で進め、共有ファイルを同時に編集しない。親は未完タスクを保持し、完了ごとに結果と差分を確かめて空いた担当へ次を渡す（全員の終了は待たない）。
- 成功済みの確認を無変更で繰り返さず、前提が変わった箇所は再計画して続ける。根拠のない範囲縮小・必須ゲートの省略はせず、並列化を安全ゲート・人承認・実データ非使用・必須検証を省く理由にしない。依存待ち・承認待ちは明示し、ほかのタスクを進める。

## 連携

- agmsg team `devflow-mcs` と devflow の運用は廃止済み（2026-10-02）。その座席・受信コマンド・フックを使わず、中央設定を推測で再作成しない。
- レビューの受入は技術的な受入で、merge・配備の許可ではない。
- 修正済みの issue は必ず close する（`docs/development/GITHUB_WORKFLOW.md`「修正済み issue の close」）。
- GitHub 上の AI 実装は `docs/development/AUTOMATION.md` に従う。所有者が Issue に付けた `担当:*` ラベルは、その Issue の範囲で `agent/`・`copilot/`・`codex/` ブランチへ push しPRを作る明示指示とみなす。PRは下書きにしない（所有者 2026-11-17）。merge・tag・Release・配備の許可は含まない。

ドキュメントと既存のコードが食い違うときはコードの書き方に従い、見つけた食い違いを最後の返答ですべて挙げること
## Model contract — Claude Fable 5.2

この節は Claude Fable 5.2 向け（Opus 5.5 にも概ね適用できる）で、ほかのモデルは本文の規約を正本とする。`AGENTS.md` は Codex などほかのエージェント向けの同じ規約。
一般的な作業規約は利用者の全体設定（`~/.claude/CLAUDE.md`）に従う。

### Claude Code harness notes

- Bashツールの `grep` は ugrep ラッパーで `.gitignore` 対象を飛ばす。改名・削除の呼出元網羅は `git grep` を使う。
- auto mode は共有資源への merge・fast-forward を拒否することがある。拒否されたら回避せずユーザーの明示承認を得る。
- 稼働中の Mac ではサブエージェントにテストを並行して走らせない。クラウドの実行環境では可能な最大数まで並列に走らせてよい（所有者 2026-11-16）。
- テストの実行は Haiku のサブエージェントに任せる（所有者 2026-11-16）。失敗の原因調査と修正は担当のモデルが行う。
- サブエージェントのモデルは役割で選ぶ（所有者 2026-11-16）。探索・テスト実行・機械的な編集は Haiku（effort low）。計画は Opus（high）、曖昧な設計判断と根本原因の調査は Fable。
  計画レビュー・差分レビューは書き手と別のモデル（Sonnet か Fable、high、読み取り専用）。実装は定型なら Sonnet、契約・会計・安全ゲートに触れるものは Opus（medium、エッジケースが多ければ high）。
  統合と最終判断は親が行う。同じ fan-out ではモデルと effort を揃えて prompt cache を共有する。
- 圧縮時は worktree・ブランチ・最新SHA・変更ファイル・実行テストと結果・未実施検証を残す。

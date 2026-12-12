# 文書を探す

操作する方は目的から、開発する方は仕様・構成から選んでください。
各版の受入結果や当時の計画は[リリース記録](releases/README.md)にまとめています。
導入した版の変更点は[CHANGELOG](../CHANGELOG.md)、現在の操作条件は対応するガイドとコードで確認できます。

収集の異常は[収集エラーと未取得本文の診断](guides/COLLECTION_DIAGNOSTICS.md)、保存済み添付の点検は[添付の整合と再取得候補](guides/ATTACHMENT_RECOVERY.md)を参照してください。
失敗した解析ジョブは[失敗ジョブの調査と再試行](guides/FAILED_JOBS.md)、解析への投入の保留は[投入保留の確認と解除](guides/SEMANTIC_INTAKE_RECOVERY.md)で確かめます。

## 導入・利用・復旧

| 目的 | 読む文書 |
|---|---|
| 初めて使う・日常の操作を知る | [初めての導入・更新](guides/EASY_SETUP.md) · [利用者ガイド](guides/USER_GUIDE.md) |
| 導入や接続を設定する | [詳細な導入手順](guides/INSTALLATION.md) · [Hermesを使わない導入](guides/STANDALONE.md) · [LINE WORKS接続](guides/LINEWORKS.md) |
| AIエージェントに新規導入を依頼する | [エージェントの入口](guides/AGENT_START.md) · [新規導入の手順](guides/SETUP_AGENT.md) · [一時フォルダから導入する場合](guides/LOCAL_AGENT_INSTALL.md) |
| 薬局のMacで訪問・処方を記録する | [MCS 訪問薬剤管理](guides/LOCAL_CHAT.md)（現時点では非推奨） · [在宅ケア画面の合成デモ](guides/HOMECARE_DEMO_SCREENS.md) · [職員の予定（訪問以外）](specs/homecare-staff-events.md) |
| 既存環境を更新・復旧する | [更新と中断時の復旧](guides/UPGRADE_AGENT.md) · [通知の個別復旧](guides/NOTIFICATION_RECOVERY.md) |
| バックアップや端末喪失に備える | [鍵の保管と復元](guides/BACKUP.md) |
| 外部AIの利用・対象・費用を設定する | [Jev・Anthropic・OpenAIの設定と利用状況](guides/CLOUD_LLM.md) |
| 医療情報システムとして法令・ガイドラインに対応する | [法令・ガイドライン対応](guides/COMPLIANCE.md) · [運用管理規程ひな形](guides/compliance/OPERATIONS_POLICY_TEMPLATE.md) |
| 実証先で導入前後の件数と聞き取りを行う | [実証先での流入計測と聞き取りの手順](guides/PILOT_MEASUREMENT.md) |

通知の個別復旧は、読取り専用の計画を確認してから対象を指定する管理者向けの手順です。通知の送信結果が不明な場合や復元の承認待ちは、診断だけで解除されません。

## 仕様・開発・保守

| 目的 | 読む文書 |
|---|---|
| コードの場所と検証方法を知る | [責務・依存・移植範囲](development/REPOSITORY_STRUCTURE.md) · [リポジトリ構成と開発リファレンス](development/DEVELOPMENT.md#構成) · [安全上の制約](../SECURITY.md) |
| 患者情報の整理と表示を確認する | [患者背景の構造化契約](specs/patient-context.md) · [在宅薬局で扱う情報](specs/pharmacy-visit-information.md) · [介護・医療介入イベントの記録契約](specs/care-intervention-events.md) · [ローカル管理画面の語と状態](specs/local-chat-vocabulary.md) |
| MCSスタンプの操作と安全条件を確認する | [スタンプ管理の設定・責務・送信契約](specs/stamp-management.md) |
| 通知の添付と訪問前ノートの配信を確認する | [Discordの原文と添付の一括配信](specs/discord-file-groups.md) · [訪問前ノートの個別配信（LINE WORKS）](specs/private-previsit.md) |
| 医薬品マスターの配布と利用を確認する | [公式マスターの契約](specs/official-drug-master.md) · [照会・更新の手順](specs/DRUG_MASTER_WORKFLOWS.md) · [同梱原本](../resources/drug-master/README.md) |
| 更新・復旧・外部出力の境界を確認する | [ライフサイクル仕様](specs/lifecycle-spec.md) · [外部出力契約](specs/external-export-contract.md) |
| 推論版と全件再処理の条件を確認する | [推論エンジンv1.0のルールと再処理契約](specs/inference-engine-v1.md)（開発中・受入前） |
| 推論の呼出し・保存・資源所有を調べる | [推論経路と処理結果の所有者](development/LLM_RUNTIME.md) · [レーンと起動構成](../deployment/launchagents/README.md#3レーン構成) · [OCR・ローカル・クラウド処理の連動](specs/ocr-processing.md) |
| 抽出・意味解析を評価する | [意味解析の評価](specs/semantic-evaluation.md) · [封印候補の評価と昇格](specs/SEALED_CANDIDATE_EVALUATION.md) · [段階導入の記録](specs/semantic-facts-v2-rollout.md) · [評価基準と資産](../evaluation/README.md) · [人手ラベルの記入手順](../evaluation/annotation-guide.md) |
| GitHub で計画・ラベル・PR を管理する | [GitHub の使い方](development/GITHUB_WORKFLOW.md) |
| リリースやREADMEを更新する | [変更記録の書き方](../changes/README.md) · [リリースノート規則](development/RELEASE_NOTES.md) · [README運用](development/README_MAINTENANCE.md) |
| 実機へ配置する資産を調べる | [配備資産](../deployment/README.md) · [接続アダプター](../adapters/README.md) |
| 計画を調べる | [ロードマップ](ROADMAP.md) · [残っている個別の計画と公開計画のJSON](roadmap/) |

ロードマップの冒頭は現行コードと収録記録の確認先を示し、個別の計画は記載された基準版・日付での判断を保持します。実装・合成検証・公開・本番反映は別の状態です。受入票に公開や配備の完了証拠が含まれるとは限りません。

## 画面例と過去の記録

| 種類 | 置き場所 |
|---|---|
| 現在の画面説明 | [画面例](screenshots/) · [Slack画像の更新手順](screenshots/slack-gallery/README.md) · [LINE WORKS画像の更新手順](screenshots/lineworks-gallery/README.md) |
| 構成や処理の説明図 | [図](assets/diagrams/) · [HTML原稿とSVGの対応](assets/diagrams/README.md) |
| 版ごとの計画・受入・公開時の画像 | [リリース記録の索引](releases/README.md) |

`development/` は現行の開発手順、`releases/v版番号/` はその版の記録を置く場所です。

開発リファレンスの生成表は `scripts/development/update_readme.py` が作り、main への合流後に `main-sync` ワークフローが更新します（PR には含めません）。現行READMEの見直し記録は `development/readme-review.json` で管理します。生成表は手で編集しません。

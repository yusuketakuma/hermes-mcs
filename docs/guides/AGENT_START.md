# AIエージェントの導入・更新・復旧の入口

このリポジトリのURLを渡されて導入・更新・復旧を頼まれたAIエージェントは、まず次の表でこのMacの状態を判断し、該当する手順書を最初から実行してください。

| このMacの状態 | 従う手順書 |
|---|---|
| `~/.mcs/config.json` も `~/.mcs-recovery/repo_path` も無い（新規） | [SETUP_AGENT.md](SETUP_AGENT.md)（[raw](https://raw.githubusercontent.com/yusuketakuma/hermes-mcs/main/docs/guides/SETUP_AGENT.md)）。一時フォルダに取得した場合は [LOCAL_AGENT_INSTALL.md](LOCAL_AGENT_INSTALL.md) |
| 設定ファイルはあるが初期設定が未完了 | 既存の checkout と導入状況を確認し、ソフトの準備が完了していれば [SETUP_AGENT.md](SETUP_AGENT.md) の初期設定から再開する。設定ファイルの存在だけで導入完了とは判断しない |
| 既存環境の更新・復旧 | [UPGRADE_AGENT.md](UPGRADE_AGENT.md)（[raw](https://raw.githubusercontent.com/yusuketakuma/hermes-mcs/main/docs/guides/UPGRADE_AGENT.md)）。checkout は `repo_path` の場所（`--no-recovery` で導入して無い場合は [§1](UPGRADE_AGENT.md#1-対象と-python-の特定) の手順で特定）を使い、新しく clone しない |
| 更新が途中で止まった・`mcs/ops/mcs_update.py status` の `applying` が `null` でない | [UPGRADE_AGENT.md §7 失敗時・巻戻し](UPGRADE_AGENT.md#7-失敗時巻戻し) |

「スタンドアローンで」と指定された新規導入では、`--mode standalone`を明示してHermesの導入手順を省いてください。既存環境ではcheckoutと設定を保持し、新しくcloneせず、更新か初期設定の再開として進めてください。方式の切替が必要なら、先に影響と残る確認事項を説明してください。

秘密値はチャットに書かせず、ユーザーの端末で入力してもらいます。投稿の収集・通知・既読化・サービス起動は依頼された範囲でだけ行います。ソフトの準備、設定の保存、ブラウザーと通知先の接続、利用開始の確認を分けて報告してください。新規導入では初期設定後の正常動作を確認するまで同じセッションを維持し、`mcs setup postinstall` の結果を確かめてください。

## 利用者へ提案する依頼文

AIに導入を任せる場合は、リポジトリを開いたエージェントに次のように依頼できます。デスクトップ版のClaude・Codexが一時フォルダへ取得した場合は、`python3 scripts/install_local.py` で恒久的な置き場所へ導入します（[手順](LOCAL_AGENT_INSTALL.md)）。

```text
https://github.com/yusuketakuma/hermes-mcs を読んで、このMacへスタンドアローンで導入してください。
SETUP_AGENT.mdに従い、必要な依存ソフトから初期設定まで、1段階ずつ結果と次の操作を案内してください。
既存環境があれば新しくcloneせず、既存checkoutから更新または設定の再開として進めてください。
決まっている回答は再利用し、通知先・操作を許可する人・対象範囲の未決事項だけ確認してください。
認証情報は私が端末へ直接入力します。収集・通知・既読化・サービス起動は依頼した範囲で行ってください。
ソフトの準備と実際の接続・通知の確認を分け、未完了の項目と再開コマンドを報告してください。
初期設定後は mcs setup postinstall で正常動作を確認するまでセッションを維持してください。
```

## MCS用Pythonと外部AI利用の確認

インストーラーが用意したPythonは、MCS単独なら次のように`PY`へ入れます。Hermes連携では`"<Hermesホーム>/hermes-agent/venv/bin/python"`（既定は`$HOME/.hermes`）を使います。

```bash
PY="$HOME/.mcs/venv/bin/python3"
```

新規導入で外部AI（Anthropic・OpenAI・Jev）を使う場合は、初回収集の後に、施設の責任者が契約と患者への周知を確認し、次の形式で確認を記録します。記録に含めたサービスにだけ送信が始まります。

```bash
"$PY" mcs/ops/mcs_compliance.py acknowledge --by 氏名 --reason 根拠 --services サービス --confirm-human
```

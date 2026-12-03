# 運用設定の確認と切替

`mcs settings` は、通知先・ローカル常駐画面・OCR・ローカルAIなどの運用設定を1つの入口で確認し、確認済みの変更だけを保存するコマンドです。AIエージェントに操作させる場合も、秘密値そのものではなく設定の意味状態を扱います。

## 現在値と診断

```bash
mcs settings list
mcs settings list --json
mcs settings doctor
```

`list` は、ローカルAI・Jev・Anthropic/OpenAIの設定を、実際に使われる値と、その値が設定に書かれたもの（設定）か既定か（環境変数で決まるものは環境変数）の組で表示します。Anthropic/OpenAIは mode・対象患者（件数か全患者。IDは表示しません）・処理経路・利用先・優先順位・同時送信数・日次と月次の費用上限・各期限を出します。ローカルAIは接続先（ホストとポートだけ）・モデル・admission・ディスク残量の下限を出します。`cloud_llm.mode` が設定に書かれていない場合は、キーの有無で決まった値を表示します。`off` のときはその理由（使えるキーがない、施設の確認待ち、日・月の費用上限の解除）をすべて表示します。キーがないときは、キーを登録しても残る理由も示します。`list` は設定を書き換えません。`mode` を明示する場合は `plan` / `apply` の `--set` で書きます。設定とは別に、手動の停止（`cloud-llm stop`）などの実行時の停止状態も1行で表示します。`--json` では、各項目が `{"value": ..., "source": "config" | "default" | "env"}` の形になります。送信しない理由は `cloud.off_reasons`（`key_missing`・`review_pending`・`cost_limit_required`）に、停止状態は `cloud_runtime.stop` に入ります。

`list` は秘密値を表示しません。Slack・Discord・LINE WORKSの認証情報は、登録ファイルがあるかだけを示します。`doctor` は設定JSONの誤り、選択した通知サービスに必要な接続設定、ローカル常駐画面とTailscale導入設定の差分をJSONで示します。

## 変更前の確認

変更は必ず先に `plan` で確認します。`plan` は設定を変えず、保存予定のキー、通知先変更によるroute_epoch更新、必要なサービス反映、installer側の不足に加え、確認時点の設定を指す `expected_config_hash` をJSONで返します。

```bash
mcs settings plan \
  --notify-card slack \
  --notify-text slack:C0123456789 \
  --notify-system slack:C0987654321 \
  --local-screen on
```

## 変更の適用

`apply` は人が内容を承認した記録として `--confirm-human` と200字以内の `--reason` を必要とします。`plan` の出力を使う場合は、そこに出た `expected_config_hash` を `--expected-config-hash` へ渡してください。plan確認後に設定が変わっていた場合は保存せず、planの取り直しを案内します。承認理由・変更キー・ローカル画面公開の指定は command receipt に記録されてから設定が保存されます。初回収集前などで ledger をまだ使えない環境では、記録なしの変更を防ぐため `apply` は停止します。通知先が変わると `notify.route_epoch` を自動で増やし、保存後に常駐サービスと接続プロセスへ反映します。ほかの設定保存が進行中の場合はPythonのエラー表示で止めず、同じ `command_id` での再試行を案内します。plan確認後に別の変更が保存されていた場合は、planと新しい `command_id` を取り直すよう案内します。`--actor` は既定 `local-human` で、実際に承認した人・エージェントが分かる名前へ変えられます。

```bash
mcs settings apply \
  --notify-card slack \
  --notify-text slack:C0123456789 \
  --notify-system slack:C0987654321 \
  --local-screen on \
  --expected-config-hash <planのexpected_config_hash> \
  --confirm-human --reason "利用者がSlackとローカル画面の併用を承認"
```

ローカル常駐画面は通知サービスではないため、Slack・Discord・LINE WORKSのいずれかと併用できます。`--local-screen on` は既存の `mcs setup remote` と同じ公開処理を使い、`--local-screen off` は公開停止を確認してから設定を消します。

## 通知接続範囲

既に接続設定があるサービスでは、次の項目を個別に変えられます。

```bash
mcs settings apply \
  --notify-card slack \
  --slack-channel C0123456789 \
  --slack-users U0123456789,U0987654321 \
  --slack-projects 101,102 \
  --confirm-human --reason "Slackチャンネル移行を承認"
```

Discordは `--discord-channel`・`--discord-guild`・`--discord-users`・`--discord-projects`、LINE WORKSは `--lineworks-channel`・`--lineworks-team`・`--lineworks-users`・`--lineworks-projects` を使います。初回のBot・認証情報・project範囲の作成は `mcs setup init` で行います。

## そのほかの設定

よく使う項目は専用オプションで変更できます。

```bash
mcs settings apply --preview-privacy initial --confirm-human --reason "画面例の露出を減らす"
mcs settings apply --ocr on --ocr-executable /path/to/ocr --confirm-human --reason "OCR利用を承認"
mcs settings apply --local-llm-url http://127.0.0.1:8080 --local-llm-model qwen --confirm-human --reason "ローカルAI接続先を承認"
mcs settings apply --semantic-mode shadow --confirm-human --reason "外部AIの比較運用を承認"
```

上記以外の設定は `SECTION.KEY=JSON` 形式で変更できます。通知接続範囲のような深い階層は専用オプションを使ってください。
`--set KEY=null` は、その項目を設定から削除します。値として `null` を保存するわけではありません。

```bash
mcs settings plan --set notify_max_age_h=24 --set notify.card_thread=false
```

## installerが担当するもの

Tailscale・Yomitoku・llama-server・Hermes pluginの導入自体はinstallerが担当します。`mcs settings doctor` は不足を表示しますが、ソフト導入や削除は自動で行いません。

- Tailscaleを今後も導入対象にする: `./install.sh --with-tailscale`
- Tailscale導入の引継ぎをやめる: `./install.sh --without-tailscale`
- Yomitokuを導入対象にする: `./install.sh --with-yomitoku`
- Yomitoku導入の引継ぎをやめる: `./install.sh --without-yomitoku`

`--without-*` は導入済みソフトを削除しません。ローカル常駐画面の公開を止めるだけなら `mcs settings apply --local-screen off` を使います。

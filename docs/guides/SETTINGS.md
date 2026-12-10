# 運用設定の確認と切替

`mcs settings` は、通知先・ローカル常駐画面・OCR・ローカルAIなどの運用設定を1つの入口で確認し、確認済みの変更だけを保存するコマンドです。AIエージェントに操作させる場合も、秘密値そのものではなく設定の意味状態を扱います。

## 現在値と診断

```bash
mcs settings list
mcs settings list --json
mcs settings doctor
```

`list` は、ローカルAI・Jev・Anthropic/OpenAIの設定を、実際に使われる値と出所の組で表示します。出所は設定に書かれた値なら「設定」、書かれていなければ「既定」、環境変数で決まる値なら「環境変数」です。`list` は設定を書き換えません。

- ローカルAI: 接続先（ホストとポートだけ）・モデル・admission・ディスク残量の下限を表示します。
- Jev: mode と判定者（`judge`）を表示します。設定に誤りがあれば、その誤りのコードも表示します。施設の確認で外部Jevを止めている場合は、その理由も表示します。キーがなくてもローカル意味解析は off になりません（外部確認は SKIPPED として記録されます）。`judge=local` は `--set 'semantic.judge="local"'` で指定する opt-in です。
- Anthropic/OpenAI: `cloud_llm` の全項目を表示します。対象患者と除外する患者は、件数か「全患者」だけを表示し、IDは表示しません。そのほか、処理経路・利用先・優先順位・モデル・同時送信数・1日の送信数の上限・日次と月次の費用上限・利用先ごとの費用上限・円換算のレート・利用期限・期間予算・保存済み投稿の各期限も表示します。
- 朝の配信: 次の朝にまとめ配信と日次サマリーがどの形で送られるかを1行で示し、`daily_digest.compact_with_periodic`・`daily_digest.skip_when_quiet`・`periodic_summary.morning_brief`・`periodic_summary.morning_brief_suppress_digest` の値と出所を表示します。4つとも既定はオンです。`mcs setup check` でも同じ配信形態を1行で示します。

Anthropic/OpenAIの「実際の動作」は、送信の判定と同じ関数で決めます。`cloud_llm.mode` に `on` を書いていても、キーがなければ `off` と表示します。送信を止める理由はほかの理由に隠れているものも含めてすべて表示します。表示する理由は、使えるキーがない、施設の確認に利用先が含まれていない（確認が未記録、または記録を読み取れない場合を含む）、日・月の費用上限の解除、`cloud_llm.until` の経過、期間予算の開始前、期間予算の開始から61日の経過、設定の誤り、`mode` に `off` を明示した場合です。止める理由がキーだけのときに限り、キーを使えるようにすると on になることも案内します。設定とは別に、手動の停止（`cloud-llm stop`）などの実行時の停止状態も1行で表示します。`cloud_llm.mode` が設定に書かれていない場合は、`mode` を `plan` / `apply` の `--set` で明示する方法も案内します。

`--json` では、各項目が `{"value": ..., "source": "config" | "default" | "env"}` の形になります。`cloud.decision.mode` は実際の動作、`cloud.decision.stops` は送信を止める理由のコードです。コードは `config_invalid`・`mode_off`・`key:<問題>`（例: `key:env_file_missing`）・`provider_not_approved`・`transfer_review_unreadable`・`cost_limit_required`・`expired`・`not_started`・`window_history_unverified` です。`cloud.config_errors` は設定の誤りの一覧です。Jevが off の理由は `semantic.off_cause`（`invalid`・`explicit`。on のときは `null`）に、設定の誤りは `semantic.config_errors` に入ります。実行時の停止状態は `cloud_runtime.stop` に入ります。`plan` の `current` と `doctor` の `state` も、同じ形で `local_ai`・`semantic`・`cloud` を返します（`cloud_runtime` は `list --json` だけが返します）。朝の配信形態は `morning_delivery`、4つの朝の設定は `daily_digest` と `periodic_summary` の下に入ります。

`list` は秘密値を表示しません。認証情報は登録の有無だけを示します。Slack・Discordは、standalone接続が実際に読み込める認証情報（`data/` の認証情報JSON、なければ `.env` のトークン）があるかを確かめます。LINE WORKSは登録ファイルがあるかを示します。`doctor` は設定JSONの誤り、選択した通知サービスに必要な接続設定、ローカル常駐画面とTailscale導入設定の差分をJSONで示します。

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
mcs settings apply --semantic-mode shadow --confirm-human --reason "意味解析の比較運用を承認"
```

朝の配信の既定の動きを個別に変える場合は、次の専用オプションを使います。4つとも既定はオンで、setup の詳細コースでも日次サマリー・まとめ配信が有効なときに確認できます。

```bash
mcs settings plan --digest-compact off          # まとめ配信と日次サマリーの重複表示を残す
mcs settings plan --digest-skip-quiet off       # 静かな朝も日次サマリーを送る
mcs settings plan --morning-brief off           # 朝のまとめ配信に要対応を載せない
mcs settings plan --morning-brief-suppress-digest off  # 朝のまとめ配信と日次サマリーを両方送る
```

上記以外の設定は `SECTION.KEY=JSON` 形式で変更できます。通知接続範囲のような深い階層は専用オプションを使ってください。現在値と同じ値は変更として扱いません。認証情報らしい名前（token・secret・password・credential・api_key を含む名前）のキーは、値のJSONの中にあっても `plan` の段階で拒否し、値を表示・保存しません。実行方式（`runtime_mode`）の切替も `mcs settings` では扱いません。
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

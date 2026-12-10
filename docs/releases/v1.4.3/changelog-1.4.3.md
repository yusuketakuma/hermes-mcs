## [1.4.3] — 2026-12-10

**朝の配信の作り直しと要約・抽出処理の効率化**

朝の配信を1通のブリーフへ統合し、要約の出力と局所抽出の処理を効率化します。更新通知の送信に失敗した場合は原因コードを記録します。

| 以前 | v1.4.3 | 利用者のメリット |
| --- | --- | --- |
| 日次サマリーと定期まとめが分かれ、静かな朝にも日次サマリーが届いた | まとめ配信が有効な環境では要対応と本日訪問の注意を朝の1通に合流し、完全に静かな朝は送信を省略 | 朝に見る場所を1つに絞り、必要な朝だけ通知を確認できます |
| 要約と抽出の処理が局所モデルの時間を長く使うことがあった | 要約の出力上限を抑え、lane2では抽出時間の下限を確保 | 残件が溜まりにくく、処理の偏りを抑えます |
| 更新通知の送信失敗が結果不明のまま残ることがあった | 配送前に確かめられる失敗へ固定の原因コードを記録 | 本文や宛先を残さず原因を追いやすくなります |

![v1.4.3の朝ブリーフ：日次サマリーと定期まとめに分かれていた朝の情報を1通へ合流し、静かな朝は送信しない流れ](https://github.com/yusuketakuma/hermes-mcs/releases/download/v1.4.3/morning-brief-v143.png)

図は合成の説明図で、実画面や測定結果ではありません。

### 改善

- **朝の配信を1通のブリーフへ統合**
  日次サマリーを2段構成の朝ブリーフへ刷新し、まとめ配信が有効な環境では朝の1通に要対応と本日訪問の注意を同梱します。重複整理・単独日次サマリーの抑止・静かな朝の省略は既定で有効です。設定画面と診断で配信形態と無効化方法を示します。

### 不具合修正

- **Hermes送信に失敗した通知へ原因コードを残すように修正**
  Hermes送信のJSON応答を読み、配送へ進む前に失敗したことが確かな場合だけ安全に再試行します。途中まで配送された可能性がある失敗は従来どおり自動再送せず、保持した通知の進捗へ経路・宛先・自由文を含まない固定の原因コードを残します。今回の観測では、配送前にHermes内部の非同期実行橋渡しが見つからない失敗（hermes_async_runner_missing）へ到達することを、実送信を行わない合成probeで確認しました。

- **Hermes再起動の直前に通知送信が始まることがある問題を修正**
  テキスト通知の各送信を始める直前にもHermes再起動の保留記録を確認し、再起動予定があれば送信子プロセスと送信中マーカーを作らず次回へ延期します。定期処理の開始時だけでは間に合わない競合を狭め、再起動と送信が重なったときに配送結果不明へ進むことを防ぎます。

- **lane2の抽出がsemanticに埋もれる停滞を修正**
  日中に抽出の残件が減りやすくなります。患者コンテキストの作成は変わりません。lane2だけ、移動1時間窓で抽出がlane時間の半分に届くまではsemantic passの開始を遅らせます。実行中の処理は中断しません。

- **意味要約の出力過長と形式修復の浪費を抑えるように修正**
  ローカル意味要約の出力上限を2048 tokenに絞り、上限に達した要約は8192 tokenへ増やして再実行せず、原文確認が必要な output_overlong として終了します。あわせて要約JSONの骨格をllama-serverのJSON schemaで強制し、形式修復には失敗理由ごとの固定指示だけを追加します。

### 更新時の注意

- 追加操作は不要です。すでに配送結果不明として保持されている通知の内容は、この変更では遡って分類されません。

- 追加操作は不要です。延期された通知は次回以降の定期処理で送信されます。

- fact_source=legacyでは追加の操作は不要です。fact_source=shadowまたはcanonicalの環境では候補指紋が変わります。canonicalでは承認を更新するまで意味解析が止まります。shadowでは保存済みの結果と品質確認の合格記録が現行として再利用されないため、新しい候補で再確認してください。lane2のログでは extraction_share、extraction_floor、semantic_extraction_floor を確認できます。

- 既定のfact_source=legacyでは追加操作は不要です。既存の要約は再生成されません。fact_source=shadowまたはcanonicalの環境では候補指紋が変わります。canonicalでは承認を更新するまで意味解析が止まります。shadowでは保存済みの結果と品質確認の合格記録が現行として再利用されないため、新しい候補で再確認してください。出力過長になった対象は従来どおり監査で要確認になり、自動公開されません。

- Hermes gatewayとworker、standaloneの常駐処理の再起動で適用され、朝の合流・単独の日次サマリーの抑止・静かな朝の省略は更新直後から既定で有効です。日次サマリー内の重複項目を省略しない場合はdaily_digest.compact_with_periodic=false、静かな朝も送る場合はdaily_digest.skip_when_quiet=false、朝スロットへ要対応を載せない場合はperiodic_summary.morning_brief=false、日次サマリーと朝ブリーフの両方を送る場合はperiodic_summary.morning_brief_suppress_digest=falseを設定してください。

### 技術詳細

<details>
<summary>技術詳細・根拠を表示</summary>

#### Hermes送信に失敗した通知へ原因コードを残すように修正

- Slack APIが明確なエラーコードを返した場合はslack_api_ にエラーコードを付けた形で残し、トークンや宛先ID、本文は保存しません。Hermes内部で配送前に停止した今回の形はhermes_async_runner_missingとして残ります。
- --jsonを知らない古いHermesからの引数エラーだけは送信前と証明できるため、その場合に一度だけ--jsonを外して送り直します。
- ネットワーク接続が確立する前に失敗したことがHermesのretryable応答で証明できる場合は、配送未開始として再試行します。
- 合成テストはtests/notify/test_notify_sender_boundary.py、test_notification_reliability.py、test_hold_event_progress.py、test_stab_transient_pre_send_hold.pyに残しています。
- 根拠: mcs/notify/notify_sender.py、mcs/notify/notify_flush.py、mcs/notify/notify_flush_errors.py、mcs/core/ledger/ledger_outbox.py、tests/notify/test_notify_sender_boundary.py、tests/notify/test_notification_reliability.py、tests/notify/test_hold_event_progress.py、tests/notify/test_stab_transient_pre_send_hold.py

#### Hermes再起動の直前に通知送信が始まることがある問題を修正

- LINE WORKS・standaloneの直接送信はHermes再起動の影響を受けないため、従来どおり送信します。
- 合成テストはtests/ingest/test_gateway_restart_pause.pyに残しています。
- 根拠: mcs/notify/notify_flush.py、mcs/notify/notify_sender.py、tests/ingest/test_gateway_restart_pause.py

#### lane2の抽出がsemanticに埋もれる停滞を修正

- 抽出turnとcarry処理をlane2の抽出時間として計ります。lane時間に対する割合が半分に届かず、選択可能な抽出がある間は、次のsemantic passを開始しません。開幕のJev-only semantic passも同じ境界で遅らせます。
- 新着と対話の優先は変えません。recent windowに選択可能な抽出がある間は新着優先を保ち、窓が空のときだけ通常のbackfillへ進みます。
- lane3、RT枠、患者コンテキストscanの上限、admission、lease、品質検査は変更していません。患者コンテキストの作成経路と上限も同じです。
- LLM circuitが開いている間、またはdiskが不足している間は抽出を進められないため、その間はsemanticをこの床で止めません。
- 状態はプロセス内のmonotonicな移動窓だけに保持し、DBや共有ファイルへは書き込みません。観測用にlane2のpass logへ3項目を追加しました。
- 根拠: mcs/extract/llm/extract_llm_resident.py、tests/extract/llm/test_resident_lane_fairness.py、tests/extract/llm/test_lane_slot_and_lock.py

#### 意味要約の出力過長と形式修復の浪費を抑えるように修正

- 成功した要約の本番の集計では predicted_n の中央値147.5・p95 1000で、2048を超えた成功例は2/56件（約3.6%）でした。この尾部を部分要約として採用せず、安全側の output_overlong に倒します。
- facts抽出の4096から8192への1回だけの長文retryは変更していません。summaryだけが専用の2048上限と終端判定を使います。
- schema非対応または拒否のserverでは既存のjson object/plainへの降格を使い、意味検証自体は従来どおり残します。schemaは品質保証ではなく形の強制です。
- 形式修復では、元の入力本文とスレッド文脈を再送信し、失敗理由に対応する固定指示を追加します。前回のモデル出力は再送信しません。合成テストはtests/semantic/test_summary_output_contract.pyと関連既存テストに残しています。
- 根拠: mcs/semantic/semantic_transport.py、mcs/semantic/semantic_llm.py、mcs/semantic/semantic_job_summary.py、mcs/semantic/semantic_job_processor.py、mcs/semantic/semantic_candidate.py、tests/semantic/test_summary_output_contract.py、tests/semantic/test_semantic_cloud_supersede.py

#### 朝の配信を1通のブリーフへ統合

- 朝のまとめ配信と通知行がDBへ保存できた日だけ単独の日次サマリーを抑止し、まとめ配信の失敗・無効・専用宛先の未設定時は日次サマリーへ戻ります。
- 要対応も新着もない完全に静かな朝は送信せず、日次サマリー側の省略はnotify_outboxへsuppressedとして記録します。
- morning_briefのartifactには患者名や本文を保存せず、project ID・区分・件数・時刻だけを保存します。表示時のprivacyとアーカイブ除外は新着一覧と同じ基準です。
- settings list・setupの詳細コース・setup checkで、朝の配信形態と4つの既定オン設定を確認・変更できます。
- 通知集計の共通部分はnotify_morning_brief.pyへ切り出し、日次サマリーとまとめ配信で同じ臨床区分判定を使います。
- 在宅台帳homecare.dbは読取り専用で、無い・読めない環境でも朝の配信全体は止めません。
- 根拠: mcs/notify/notify_morning_brief.py、mcs/notify/notify_digest.py、mcs/notify/notify_periodic_summary.py、mcs/core/summary_schedule.py、mcs/ingest/run_check.py、mcs/ops/settings_cli.py、mcs/ops/setup/setup_wizard.py、mcs/ops/mcs_setup.py、docs/guides/SETTINGS.md、docs/guides/USER_GUIDE.md

</details>

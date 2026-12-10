# 通知partの配送結果を確認する

> コマンド例の `PY` は導入方式のMCS用Pythonです。standalone は `PY="$HOME/.mcs/venv/bin/python3"`、Hermes連携は `PY="<Hermesホーム>/hermes-agent/venv/bin/python"`（既定は `$HOME/.hermes`）を設定してから使います。macOS標準の `python3` とは区別します。

この手順は、ローカルの運用者が、配送結果が`unknown`になった本文・添付等のpartを個別に確認するためのものです。後述のSlackグループ共有では、準備不足により実行しなかった記録がある`not_sent`も扱います。チャットの操作ツールには公開していません。カード全体の復旧は従来の`control card_resolve`を使います。

管理者は、保存された`data/health.json`の`cards.unknown_parts`で対象の配送IDとpart IDを確認できます。
一覧は最大20件で、保存時点の情報です。載っていない対象を配送済み・0件とは判断せず、
以下の公開snapshotと配送先の証拠で個別に確認してください。health全体には他の運用情報も含まれるため、
外部やチャットへそのまま貼り付けないでください。`mcs doctor`のworker起動・復元保留の表示だけでは、
個々のpartの配送結果は確定しません。

`data/health.json`の`cards.recovery_parts`は、個別の確認が必要なpartを探すための一覧です。
`unknown`のpartに加え、添付の配送先identity確認待ちで`held`のpartと、依存する記録がなく`not_sent`で止まったSlackの`file_group`を含みます。
各項目は`delivery_id`・`part_id`・`kind`・`state`・`transport`・固定の`error_code`・`attempt_id`・`age_s`・`flow`を持ちます。
`status=plannable`は対応する計画が実際に作れること、`status=blocked`は`blocker`の固定コードが計画できない理由を示します。
`flow`は計画に使う系統で、`card_part_resolve`は`card_part_plan`、`attachment_identity_confirm`は`attachment_identity_plan`に対応します。
`total`は一覧化前の候補総数、`truncated`は20件を超えて切り捨てたかどうかです。取消済みのrenderと退役した通知サービスは含みません。
Discordのグループ構成員が共有アンカーへ誘導される場合は`approval_part_id`と`group_approval`を示し、承認はグループ全体に対して行います。
一覧への掲載は承認・送信・配送成功を意味せず、実際の復旧可否は計画と適用時の再照合が決めます。

一覧が20件を超える場合は、公開snapshotに対してページ単位で続きを読めます。

```sh
"$PY" mcs/views/mcs_view.py --snapshot /absolute/path/ledger-snapshot.db \
  recovery_parts --offset 20 --limit 20
```

`--offset`は読み飛ばす件数、`--limit`は1〜20のページサイズです。並び順は更新時刻・配送ID・part IDで固定され、同じsnapshotではページ間で重複・欠落しません。`total`は全候補数、`truncated`は続きがあるかどうかです。healthの`recovery_parts`は先頭20件だけを示します。

### journalの証拠を事前に確認する

`card_part_check`は、計画が作れるpartについて、稼働中のデータ領域の配送journalだけを読み、証拠の状態を返す読み取り専用コマンドです。snapshotは計画の同一性にだけ使い、journalは`--data-dir`で明示したliveのデータルートから読みます。journalルートをsnapshotや`--cmd-dir`の親から推測することはありません。

```sh
"$PY" mcs/views/mcs_view.py --snapshot /absolute/path/ledger-snapshot.db \
  card_part_check --delivery-id DELIVERY_UUID --part-id PART_ID \
  --data-dir /absolute/path/to/live-data
```

`journal_check`は`passed`・`blocked`・`unknown`の3値で、証明ごとの結果は`journal_checks`に`passed`・`blocked`・`unknown`で分かれます。`passed`は確認済みのjournal上で少なくとも1つの証明に矛盾がないこと、`blocked`は全ての証明がjournal上の固定理由で拒否されること、`unknown`はjournalが読めない・不完全・読取り上限（32MiB・100000行・5秒）を超えた・対象範囲の行が無い・存在しない場合です。`journal.state`は`clean`・`incomplete`・`unreadable`・`read_limited`・`absent`で、`absent`は対象の配送・part範囲に対応するjournal行が0件だったことを示します。空のjournalや別の配送の行だけでは`passed`になりません。`journal`には対象範囲の行数・phase・開始・配送済み記録の有無など、固定語彙の事実だけを返し、journalの行そのものや例外文は返しません。観測できなかった項目は0やfalseではなく`null`で示し、部分的な証拠は採用しません。`proofs_checked`は照合した証明の一覧、`journal_blocked_reasons`は`blocked`の証明があるときの固定理由、`journal.reason`は読取り上限超過のとき`journal_read_limit`です。`journal_checks`の`passed`はその証明をjournalが否定しないことだけを意味し、`remote_absent`の配送先不在は外部確認が別途必要です。

`passed`でも配送結果・worker停止・人の承認・配送先のidentityは証明されません。それらは`required_external_checks`に固定で示し、適用時に全て再照合されます。`remote_absent`の証明はjournalだけでは配送先の不在を示さないため、外部での確認が別途必要です。heldのpartはこのコマンドの対象外で、`flow`に従い`attachment_identity_plan`側で確認します。計画が作れないpartは`card_part_plan`と同じ固定エラーを返します。

### カード本体が届いていても本文・添付が未完了の場合

送信待ちの一覧が0件でも、最新カードの本文・添付などが未完了の場合があります。
`data/health.json`の`notify.incomplete_parts`は、使用中の通知サービスでカード本体の配送が確認できた計画について、
本文・添付・スレッドの未完了件数と状態別の内訳を示します。
送信結果不明、未送信、保留、送信待ちの部品が残る間は、監視に`notification_parts_incomplete`が表示されます。
通常の送信中の一時的な状態で警報を繰り返さないよう、この未完了だけが原因の場合は、同じ理由を3回連続で観測してから警報を送ります。

古い計画に残る部品も同じカード・通知先・部品・内容の送達を後続の記録で確認できるまで件数に含めます。
カード本体だけを更新しても、古い本文・添付の未完了は解消しません。取消済み・削除済みのカードと、切替前の通知サービスはこの件数に含めません。
`by_plan.current`は、同じカードに、より新しいカード本体の配送成功記録がない計画の未完了部品です。
`by_plan.superseded`は、その記録がある古い計画の未完了部品です。新しい計画が送信待ち・保留・送信結果不明なら分類は変わりません。
どちらも未完了の総数に含み、古い計画に分類されたことだけでは配送済みや対応不要とは判断しません。
取得できない添付も後続の対応部品の送達を確認できなければ未完了に残します。取得不能による未送信と送信結果不明は、状態別の内訳で区別します。取得できないという記録だけでは説明文を利用者へ届けた証拠にしません。
観測が制限時間を超えた場合や記録を読めない場合は、`status=unknown`、件数は`null`となり、実測された未完了とは別の監視コード`notification_parts_unavailable`で測定できていないことを示します。観測できなかった状態を0件とは判断せず、未完了の有無も断定しません。
この監視は配送記録の確定や再送を行いません。結果が不明な部品は、以下の個別確認と人承認の手順で扱ってください。

配送結果が`unknown`の部品がある計画は、通知サービス・部品種別・エラー理由にかかわらず、保守処理で封印済みの本文・添付計画を削除しません。結果を確定すると通常の保守対象に戻ります。既に削除された計画の復元や、結果不明の部品の再送・成功扱いは行いません。未確定の間は、調査用の計画が私有データ領域に残ります。

監視が使う件数は`active_*`の項目です。`active_total`・`active_by_state`・`active_by_plan`・`active_cards`は、運用追跡を終了した部品（`acknowledged_unresolved_total`）を除いた件数です。
`total`・`by_state`・`by_plan`は終了分を含む未完了の総数です。`unknown_parts_total`はカード本体以外の`unknown`部品の全件で、
取消済みのカードや未配送・取消済みの計画、切替前の通知サービスの部品も含みます。`active_total`が0でも`unknown_parts_total`が1件以上なら同じ警報が出ます。
添付の配送先identity確認待ちで計画全体が保留（renderが`held`）の部品は、この件数には含まれず、`cards.recovery_parts`にだけ現れます。

### 未完了partの内訳から作業順を決める

部品が数十件ある場合は、まず内訳で同じ手順にまとまる部品を確認します。内訳は次の2か所で読めます。どちらも読み取り専用で、送信・確定・承認・enqueueは行いません。

- `data/health.json`の`notify.incomplete_parts.recovery_breakdown`：件数だけを示します。配送IDやpart IDは含みません。
- `mcs_view recovery_parts`の`summary`：同じ内訳に加え、まとめて承認できる配送IDの一覧（`summary.active.batches`、最大20件）と集団の内訳（`summary.population`）を示します。`--offset`を変えても`summary`は同じです。

```sh
"$PY" mcs/views/mcs_view.py --snapshot /absolute/path/ledger-snapshot.db recovery_parts
```

集計対象は、監視が数える`active_by_state`の`unknown`・`not_sent`・`held`です。`total`はその合計と一致し、送信中の可能性がある`pending`は分類せず`pending_not_classified`に件数だけを示します。
healthでは、本体の観測が`recorded`で対象が1件以上のときだけ内訳を付けます。本体の読取りが数えた監視対象の行をそのまま受け取り、追跡終了の再確認はせずに、ほかの観測の後の1秒以内の別枠で計画の適用可否だけを読みます。上限を超えた場合や、本体と異なる集団を読んだ場合（`reason=population_mismatch`）は`status=unknown`で件数を出しません。
本体が前回値の引継ぎ（`stale_measurement`）のときは、内訳も`status=stale_measurement`と`age_s`を付けて残します。1回に分類する部品は200件（viewでは1000件）までで、超えた分は`unclassified`に数え、`status=partial`になります。未分類を`none`や0件とは扱いません。

| 項目 | 内容 |
|---|---|
| `by_state`・`by_error_code`・`by_transport`・`by_kind` | 状態・固定エラーコード・通知サービス・部品種別ごとの件数。未登録のコードは`unknown`、未記録は`not_recorded`、未知のサービス・種別は`other` |
| `by_flow` | 実際に作れる計画の系統。`card_part_plan`・`attachment_identity_plan`・`card_part_tracking_plan`・`none`・`unclassified` |
| `by_flow_error_code` | 系統ごとの固定エラーコード別件数 |
| `card_part_plan.proof_candidates` | 部品を区別できる証明候補だけの件数。`local_preflight_rejected`（Slack添付で`error_code`が`edit_target_unverified`・`edit_history_unverified`）と`dependency_rejected`（依存拒否の`file_group`）。どの`unknown`にも当てはまる`no_journal_started`・`api_rejected`・`remote_absent`は数えません |
| `card_part_plan.distinct_plans`・`group_approval_members`・`group_anchors` | 必要な個別計画の数。Discordのグループ構成員は共有アンカーの1計画にまとまります |
| `card_part_plan.related_plans` | 同じSlack更新の添付説明を`related_plans`でまとめられる候補。`preflight_target_verified_*`は適用時と同じ配送先の照合（最新の更新・カードとスレッドの配送・元の配送先・保存spec）が通った束です。`unbatchable_parts`は同じカードに別の未確定部品があるなどでまとめられない部品です |
| `card_part_tracking_plan.targets` | 運用追跡を終了できる`not_sent`部品。1回の承認は最大20対象 |
| `none_by_blocker` | どの計画も作れない部品の固定理由別件数 |
| `sharing` | 同じカード・同じ配送計画に複数の部品があるカード数・配送数と、その部品数 |

`summary.population`は`unknown`部品の全件（`unknown_parts_total`）を、監視対象（`active_unknown`）、一覧には載るが監視対象外（`worklist_outside_active`。未配送・取消済みカード・後続の証拠で覆われた計画など）、一覧にも載らない（`unknown_outside_worklist`。取消済みの計画と切替前の通知サービス）に分けます。
`worklist_outside_active.held`は計画全体が保留された添付で、`attachment_identity_plan`で確認します。監視対象の`held`部品は計画が配送済みのため、identity確認の対象にはなりません（`none_by_blocker.part_not_confirmable`）。
監視対象が一覧に含まれないなど、集団の関係が崩れた場合は`status=unknown`・`reason=population_mismatch`を返します。追跡終了の記録を読めない場合も`summary`は`status=unknown`になり、一覧の`items`はそのまま返ります。

おすすめの作業順は次のとおりです。

1. `related_plans.preflight_target_verified_batches`：`summary.active.batches`の`batch=related_plans`の項目を、`card_part_plan --include-related`で読み、1回の承認で複数の添付説明を扱います（「同じカードで複数の添付説明が保留された場合」）。照合が通っていない候補は、先に`card_part_check`と配送先を確認します。
2. `group_anchors`：`batch=group_approval`の項目を、アンカーのpart IDで1回ずつ承認します。
3. `card_part_tracking_plan.targets`：「過去の未配送部品の運用追跡を終了する」の手順で、最大20対象を1回で承認します。追跡の終了だけで、配送の回収ではありません。
4. 残りの`card_part_plan`：`by_flow_error_code.card_part_plan`の多い固定コードから、`card_part_check`でjournalを確認し、配送先の証拠と照合して個別に承認します。LINE WORKSで`remote_absent`を使う場合は、重複送信のリスクの承認が別に必要です。
5. `none_by_blocker`：`part_not_resolvable`は試行記録がないためworker journalを調査します。`tracking_ack_successor_unverified`は後続カードの配送を待ちます。`part_not_confirmable`は計画が配送済みの`held`部品で、既存の承認計画では扱えないため、worker journalと配送先を調査します。
6. `unclassified`：上限を超えた分です。公開snapshotの`recovery_parts`で読み直します。

内訳への掲載は証明でも承認でもありません（`note=plan_eligibility_only_not_delivery_proof`）。証明候補は候補であり、journal・worker停止・復元保留・再送上限・人の承認は適用時に改めて照合されます。
計画が作れる部品も、承認のreceiptが適用されるまで`unknown`・`not_sent`のまま数えます。内訳から複数の部品を一括で書き込む経路と、自動再送はありません。配送結果`unknown`の自動確定は、次節「記録とSlackの照合で保留を自動で解く」の送信前拒否だけです。もう1つの例外は、元の人承認記録で未配送を証明でき、後続配送とpart内容の証拠も機械照合できる過去の添付部品・ファイルグループだけで、監視処理が運用追跡の終了receiptを自動で残します（「過去の未配送部品の運用追跡を終了する」）。この自動終了も配送の回収・再送・`unknown`の確定ではありません。本文部品は内容を自動判断できないため自動で閉じません。


## 1. 保存された計画を読む

公開snapshotを指定し、対象の配送IDとpart IDを照合します。

```sh
"$PY" mcs/views/mcs_view.py --snapshot /absolute/path/ledger-snapshot.db \
  card_part_plan --delivery-id DELIVERY_UUID --part-id PART_ID
```

結果はJSONです。保存された通知先scope、配送ID、part ID、attempt ID、manifestとpayloadのSHA256、期待状態を返します。期待状態は通常`unknown`で、後述のSlackグループ共有では`not_sent`と`pending`も対象です。患者本文や添付内容は返しません。対象なし・復旧対象外の状態・カード本体の場合はエラーと終了コード1になります。計画の表示は承認・enqueue・再送を行いません。

snapshotは保存時点の情報です。現行状態と異なれば適用時に拒否されます。古い計画のhashやattemptを手で書き換えて通してはいけません。

## 2. 人が配送先と証拠を照合する

対象workerを停止したことを確認し、配送先と保存journalを照合します。計画の通知先scopeと、実際に調べた配送先が同じであることを確認してください。

承認用JSONは計画のscope・ID・hash・`expected_state`を保ち、`version`と`cmd`を除いたものを基にします。次の項目を追加します。`human_confirmed`と`project_id`は入力に含めません。

| 項目 | 入力する内容 |
|---|---|
| `command_id` | 今回の操作を識別するUUID。成否不明の同じ操作を再確認する際は同じ値を使用 |
| `actor` | ローカル運用者の識別名 |
| `reason` | このpartの配送結果を確定する理由。患者本文や秘密値を含めない |
| `result` | `mark_delivered` または `mark_not_sent` |
| `remote_id` | `mark_delivered`の場合、照合済みの配送先投稿ID |
| `evidence.method` / `evidence.ref` | 確認方法と、非機密の証拠参照 |
| `evidence.worker_stopped` | 停止を確認した場合に限り`true` |
| `evidence.proof` | `mark_not_sent`の場合、`no_journal_started`・`api_rejected`・`remote_absent`のいずれか。保持期間（90日）を超えた復元で保留・結果不明になったカード・部品・attemptでは、`no_journal_started`は`journal_cannot_vouch`で拒否され、使えるのは`api_rejected`・`remote_absent`だけです。Slack添付説明の更新前拒否には下記の`local_preflight_rejected`、準備不足で実行しなかったグループ共有には`dependency_rejected`を使用 |
| `evidence.duplicate_risk_accepted` | LINE WORKSで`remote_absent`を根拠にする場合、重複リスクを人が受け入れた時だけ`true` |

送信結果が不明というだけで`mark_not_sent`を選ばないでください。既存journalの配送成功記録と矛盾する証拠、読めないjournal、古い計画は既存validatorと適用処理が拒否します。

### Slackの添付説明だけが更新できない場合

添付が表示されていることと、その説明の更新が成功したことは別です。元のアップロードの成功記録を、説明更新の成功証拠として使わないでください。

通知ワーカーの`edit_preflight_held`は、書込み前の照合で止まったことを示します。
`reason`は固定コードだけで、本文・氏名・ファイル名・通知先IDは記録しません。

| reason | 確認する条件 |
|---|---|
| `edit_scope_unverified` | 保存した通知先・スレッド・前回の送信先IDとの対応 |
| `edit_history_unverified` | スレッド履歴を上限内ですべて取得できたか |
| `edit_reference_missing` | 保存した投稿・ファイルIDが履歴にあるか |
| `edit_thread_mismatch` | 対象投稿が保存済みスレッド内にあるか |
| `edit_author_unverified` | 接続時に確認したBot自身の投稿か。ファイルの所有者だけでは確認不可 |
| `edit_file_name_mismatch` | 保存したファイル名と、同じファイルIDの現在の名前が一致するか |
| `edit_file_size_mismatch` | 保存したバイト数と、同じファイルIDの整数の容量が一致するか。差だけで元のupload失敗とは判断しない |
| `edit_file_hash_mismatch` | 保存した内容hashと明示されたremote hashが一致するか |
| `edit_file_mode_unverified` / `edit_file_external_unverified` / `edit_file_editability_unverified` | hashが返らない場合に、hosted・外部ファイルでない・編集不可の条件を確認できるか |
| `edit_file_info_unverified` / `edit_file_info_permission` | 同じファイルIDのメタデータを取得・検証できたか。権限不足を内容一致とは扱わない |
| `edit_target_ambiguous` | 同じファイルを持つ更新先が複数ないか |
| `edit_native_client_unverified` / `edit_timestamp_unverified` | 送信クライアント・対象時刻IDを検証できたか |

表の`reason`はworkerログの理由です。`local_preflight_rejected`を使えるかどうかは、partに保存された`error_code`で決まります。
このログ単独では配送記録を書き換えません。`edit_target_unverified`または
`edit_history_unverified`で保留されたSlackの添付説明には、
`result=mark_not_sent`と`evidence.proof=local_preflight_rejected`を指定できます。
この場合の「未送信」は説明の編集要求だけを指し、元のファイルを未送信とは扱いません。
`remote_id`を入力して更新先を指定することもできません。

適用処理が、完全なjournalの開始・更新前拒否・receipt、同じ試行のscopeとhash、
元のアップロード成功記録とスレッド・part・ファイル内容の一致を検証します。
別の未確定part、異なる送信結果、途切れた記録がある場合は拒否します。
過去の取消済み計画は、全partが未開始で、開始許可前の撤回をjournalとDBの両方で
確認できる場合だけ除外します。送信許可や開始後の撤回を未送信とは扱いません。
通知ワーカーを停止した証拠と人の承認は、この方法でも必要です。

承認が成立すると、**現在の内容**から既存投稿・添付を更新する計画を作り直します。
保存specが既に削除されていても、旧本文やhashを推測して復元しません。
新規投稿や再アップロードが必要な計画は拒否し、元の保留状態へ戻します。
承認receiptの`replacement_delivery_id`・`replacement_manifest_sha256`と
`content_basis=current_content`が新計画を示します。これは編集成功の証拠ではないため、
ワーカー復帰後に新しい配送receiptで結果を確認してください。

この2種類の添付説明保留は、解決までspecを私有領域に保持します。
その他の終端計画は従来どおり整理し、保留解決後はこの計画も整理対象へ戻ります。

### 同じカードで複数の添付説明が保留された場合

`card_part_plan`に`--include-related`を付けると、同じカードの最新のSlack更新にある
未確定添付を`related_plans`へまとめます。主対象は通常の項目に残り、関連項目は
それぞれのscope・配送ID・part ID・attempt ID・hash・期待状態を保持します。
これはsnapshotの計画表示だけで、journalの証明や人の承認、worker停止確認を代行しません。

`related_plans`は、`mark_not_sent`と`local_preflight_rejected`を使う場合だけ指定できます。
主対象と関連項目の集合が、そのカードの未確定部品すべてに一致する必要があります。
対象漏れ、重複、異なるカード・配送計画、本文など別種の未確定部品がある場合は拒否します。
既存の未開始取消の例外を除き、対象を分割して順番に解除することはできません。

適用時はjournal全体を1回読み、全添付について前節の証跡と元の配送先を検証します。
全件を同じトランザクションで確定し、現在内容の編集計画を1件だけ作ります。
1件でも証拠が不足する、配送先が重複する、再計画が新規投稿・uploadを必要とする場合は、
全対象の確定と再計画を取り消します。成功receiptの`resolved_parts`が全対象のID・hash・
元の配送先を示します。公開途中で止まっても、保存済みの同じ計画だけが通常の復旧で再公開されます。

承認済みJSON全体には既存の16,384 bytes上限が適用されます。上限を超える計画を分割して
通してはいけません。各対象を確認した人の承認とworker停止の証拠は、まとめる場合も必要です。

### Slackで添付の準備不足によりグループ共有を実行しなかった場合

新しい通知計画のカード本体を送信したワーカーが、添付の準備結果を確認できずに
グループ共有を実行しなかった場合、`file_group`を`not_sent`・`stage_receipt_missing`として記録します。
この記録は、グループ共有APIを呼ぶ前の拒否結果です。過去のjournalに記録がないことから推定しません。
結果不明の添付は`unknown`のままです。各添付を配送先の証拠で確認し、通常の個別復旧で確定してください。

全添付の結果が確定しても、添付を準備した記録だけではカードへの共有完了を示しません。
内容が変わっていない場合は、`card_part_plan`で対象の`file_group`を読み、
`expected_state=not_sent`の計画に`result=mark_not_sent`と
`evidence.proof=dependency_rejected`を指定して、運用者が別途承認してください。
`remote_id`と`related_plans`は指定できません。ワーカーの停止確認、理由、人の承認はこの操作でも必要です。

適用処理は、保存されたscope・hash・attemptと完全なjournalの開始・拒否結果・receiptを照合します。
カードとスレッド、全添付の配送結果が確認でき、元のファイルID集合を再利用できる場合だけ、
既存の再計画処理で後継通知を作ります。別のファイルの追加や新規アップロードを含む計画は拒否します。
ローカル原本が削除済み（`pruned`）の添付でも、配送済みのリモートファイルIDと
`sha256`・`bytes`が一致する記録があれば、再計画はそのファイルを新規アップロードせず
既存IDの再利用として扱います。リモート側の実在は従来どおり`files.info`で照合し、
一致を確認できない場合は`unknown`のままです。証明のない削除済みファイルや、
集合が本当に変わった計画は引き続き拒否し、`取得失敗`とは表示しません。
承認の適用や後継計画の発行は共有完了の証拠ではありません。ワーカー復帰後の配信結果を確認してください。

結果不明の添付が残る間は、通常の内容更新も待機します。全添付の配送結果が確定し、
グループ共有を実行しなかった記録がある場合は、内容の変更や新しい通知をきっかけに、
従来の送信条件で通常の更新が進むことがあります。

試行記録が一度もない古い`pending`のグループ共有は、journalがそのpartを開始していないことを
`no_journal_started`で証明できる場合に限り、`expected_state=pending`・`result=mark_not_sent`で解決できます。
この場合もワーカーの停止確認・理由・人の承認は必要で、全添付の配送結果とカード・スレッド・ファイルID集合の
照合は`not_sent`の場合と同じです。journalの保持期間外の復元では、復元点以前に作成した
各カードの最新renderにある、試行IDが未記録の`pending`のグループ共有に
`restore_beyond_journal_horizon`が付きます。MCSはワーカー向けの配送計画を取り下げ、照合用の計画をDBに保持します。対象は復元結果と復旧作業一覧に表示され、
`no_journal_started`は`journal_cannot_vouch`で拒否されます。

ワーカーを停止し、Slackで宛先とファイルの集合を照合してから、人の承認とともに次のいずれかを指定します。

- 未投稿を確認した場合は`result=mark_not_sent`と`evidence.proof=remote_absent`を指定します。
- 投稿済みを確認した場合は`result=mark_delivered`と、カードのメッセージIDを示す`remote_id`を指定します。

MCSは保存した計画とファイルIDを照合して配送結果を記録します。Slack上の確認は運用者が行います。
この操作から配送計画や再送は作成されません。保存状態やattemptを手で作らず、元の記録を保持してください。

## 3. 承認済みのJSONをenqueueする

承認用ファイルは運用者だけが読める場所へ0600で保存し、内容を確認した後に実行します。

```sh
"$PY" mcs/views/mcs_view.py --snapshot /absolute/path/ledger-snapshot.db \
  --cmd-dir /absolute/path/data/cmd \
  control card_part_resolve --confirm-human < /absolute/private/approved-part.json
```

CLIは`version`・`cmd`・`human_confirmed`を付け、既存のcommand inboxへenqueueします。`queued`は受付であり、適用や配送成功の証拠ではありません。worker停止の証拠、理由、LINE WORKSの重複リスク承認等を省略しても通りません。既存のcommand receiptで適用結果を確認してください。

適用時は最新のscope・hash・attempt・状態・journalを再照合します。`mark_not_sent`で計画を作り直す場合も、独立した復元保留や`update_failed`保留は解除しません。既存receiptのチャット向け表示も運用者限定のままです。

`control card_resolve --confirm-human`も引き続きproject指定なしで使えます。どちらの復旧操作もprojectは保存済みrenderから確定し、入力で変更しません。
カード本体の`card_resolve`では、Discordは従来どおり`transport`を省略し、`guild_id`を指定します。
Slackは`transport=slack`と`team_id`、LINE WORKSは`transport=lineworks`と`team_id`を指定します。
CLIが既存契約に従ってDiscord=1・Slack=2・LINE WORKS=3の版を付けるため、
入力JSONへ`version`を追加しないでください。part用の`card_part_resolve`は全接続先で版1のままです。
`card_resolve`の受付時にはsnapshot上のrenderの存在を追加条件にしません。
復元でrenderやattemptが失われた場合も、適用時に既存の復元保留・保存scope・journalを照合します。
90日より古いバックアップからの復元で、送信記録（attempt）の無いまま保留されたrenderは、`attempt_id`に`delivery_id`と同じ値を指定します。配送記録が消えている可能性があるため、`mark_not_sent`の`proof`は`remote_absent`か`api_rejected`に限られ、`no_journal_started`は拒否されます。送信記録が残っていてもjournalが見ていない保留（reasonは`unknown_attempt:beyond_horizon`）も同じ扱いで、`no_journal_started`は`journal_cannot_vouch`で拒否されます。保持期間内の復元で記録される従来の`unknown_attempt`の保留はこの対象ではなく、既存の保留の理由を書き換えないため、引き続き`no_journal_started`で解除できます。`mark_not_sent`で解除すると、そのカードの次のrenderを発行します。
`restore_reconcile.json`は実行ごとの結果に加えて、解除されていない全保留の一覧`active_holds`（hold_id・attempt_id・delivery_id・reason・card_id・scope）、その保留が閉じ込めている送信待ちの合計件数`active_events_held`、破損した保存記録の有無を示す`active_holds_incomplete`を含みます。再実行で新しい保留が無くても、未解除の保留と件数は同じ値で報告されます。
同じ復元で、カード本体は届いたもののスレッド・本文・添付の結果が記録されていない部品は、`restore_beyond_journal_horizon`の`unknown`になります（各カードの最新renderだけが対象です。以前のrenderは次の更新を止めないため変更しません）。`card_part_plan`で計画を出し、`card_part_resolve`で確認・解除すると、カードの次の更新を発行できます。記録が無いことは未送信の証拠ではないため、`not_sent`にはしません。同じ理由で、これらの部品を`mark_not_sent`で解除するときの`proof`は`remote_absent`か`api_rejected`に限られ、配送記録だけの`no_journal_started`は拒否されます。送信待ちのスレッドは作成済みの可能性があり、次の更新で2つ目のスレッドを作り得るため、従来は更新を止めなかった場合も`unknown`にして、確認まで次の更新を止めます。Discordの添付のまとまり（file_group）は、載せる面（カードか本文）と同じattemptで照合するため、まとまり全体を1つの計画で解除します。本文の面も結果不明なら、面を先に解除します。Slackの試行IDが未記録の`file_group`は`pending`のまま保留されます。解除は前節のSlackでの確認手順に従ってください。
Discordのまとまりで、保存済みの計画がrender・カード・payload hashと一致しない、面の部品が無い、面が配送済みでも結果不明でもないか送信記録が無い場合は、面のattemptで照合できないため`card_part_plan`の計画は作れません。これらはattemptを持たない`unknown`になり、`error_code`がそれぞれ`restore_group_spec_unverified`・`restore_group_surface_missing`・`restore_group_surface_unresolvable`になります。`restore_reconcile.json`では`parts_held`と別の`parts_unresolvable`に理由とともに載り、`delivery_reconcile_held`の通知に要調査の件数、部品の保留件数（`by_error_code`・`part_hold_report`）にも理由別に出ます。送信先とワーカーの記録を個別に調べて対応してください。
後から面の部品に送信記録がそろうと（面の結果が遅れて届いた、または面を`card_part_resolve`で解除した）、その時点で、また復元の照合が再実行されるたびに（送信記録が不完全で照合の印が残っている間）、まとまりの部品は面のattemptを受け取って`restore_beyond_journal_horizon`の`unknown`に移り、面の結果でそのまま決まるか、`card_part_plan`・`card_part_resolve`で解除できるようになります。
計画を作れないまま残った部品は、そのカードの次の更新を止め続けます。これを解除するコマンドはありません。送信先にファイルが届いているかと通知ワーカーの記録を確認してください。面の部品の結果が後から記録されれば、上のとおり解除できる状態に移ります。保存済みの計画がrender・カードと一致しない（`restore_group_spec_unverified`）場合や、面の部品が無い（`restore_group_surface_missing`）場合は、MCSの操作では解除できず、そのカードの更新は止まったままになります。
部品の固定エラーコードには、これらと`restore_beyond_journal_horizon`が含まれます。
受付できたことは、保留の解除や証拠の成立を意味しません。

## 4. 未発行の通知を送らず取り消す（Slack・Discord・LINE WORKS）

送信しないことを運用者が決めた場合は、`mcs/ops/notification_cancel.py`で対象の通知IDを指定します。
対象は、まだrenderへ発行していない更新通知（未発行の対応行が1件だけ）と、全送信試行が
`not_sent`で再送上限に達した集計通知に限ります。既に発行した通知、本文の部分送信記録がある通知、
配送結果不明の通知自体は拒否します。過去の別通知に結果不明の部品があっても、その記録は変更しません。
Slack・Discord・LINE WORKSの通知を扱い、それ以外の送信先は`unsupported_transport`で拒否します。

適用前に、対象通知の送信先ごとに配送側を停止します。停止の確認方法は送信先で異なります。

| 送信先 | 停止するもの | 適用時に確認する停止証跡 |
| --- | --- | --- |
| Slack・Discord | Hermes gatewayの通知ワーカー | `data/worker_status/<送信先>-*.json`の全起動記録が現行版で、記録されたプロセスが終了済み |
| LINE WORKS | 独立アダプター（例: `launchctl bootout "gui/$(id -u)/ai.mcs.lineworks"`、Linuxは`systemctl --user stop hermes-mcs-lineworks.service`） | `data/lineworks_state/send-*.lock`の全送信ロックを取得できる |

LINE WORKSアダプターは起動中ずっと送信ロックを持つため、ロックを取れれば停止済みです。
適用はそのロックを終了まで持ち続けるので、途中でアダプターが起動しても送信を始めません。
送信ロックが1つも無い（一度も起動していない）場合は`worker_stop_unverified`で拒否します。
複数の送信先を含む計画は、すべての送信先の停止証跡が必要です。

```sh
(umask 077
 "$PY" mcs/ops/notification_cancel.py --root /absolute/path/to/mcs \
   plan --event-id EVENT_ID > /absolute/private/cancel-plan.json)
# 通知ワーカーを正規の手順で停止し、停止を確認してから実行する。
"$PY" mcs/ops/notification_cancel.py --root /absolute/path/to/mcs apply \
  --plan /absolute/private/cancel-plan.json --command-id COMMAND_UUID \
  --actor OPERATOR --reason '運用者の指示で今回の通知を送らず取消' --confirm-human
```

計画ファイルは0600で保存します。適用は停止証跡・更新/実行ロック・計画と現在状態の一致を確認し、
変更前のDBを検証付きで退避してから、対象通知を取消状態（`suppressed`）へ変更します。
退避先は`data/backups/op-notification_cancel-*.db`です。台帳2つ分と空き容量の下限を合わせた空きがないときは、何も変えずに`backup_disk_low`で止まります。
取消を記録した実行の退避は、作成から7日を過ぎると日次の保守が自動で消します。取消を記録する前に止まった実行の退避は自動では消えません。
配送済み・未送信という事実の認定は行いません。集計の終端specは削除せず退避し、
DBと`data/notification_cancellations/COMMAND_UUID/receipt.json`に理由・結果を残します。
同じ計画とcommand IDでの再実行は同じreceiptを返し、途中で止まったspec退避だけを再開します。
退避完了を確認してからワーカー（LINE WORKSはアダプター）を戻します。原投稿・配送記録・設定は保持します。

### 送信結果不明のまま残る運用警報の取り下げ

通常の取消は配送結果不明の通知自体を拒否しますが、`restore_text_unverified`
または `send_outcome_unknown` で保留された運用警報（`run_failed`・
`session_expired`・`session_recovered`・`update_notice`・`health_write_failed`・
`health_watch_stalled`）には、証拠を消さない取り下げ経路があります。
送信の途中で処理が止まると、どの種類の運用警報も送信結果不明で保留されます。
保留は自動では解けず、health の `notification_held` に数えられ続けるので、
内容が古くなった警報はこの経路で取り下げます。
対象はテキスト経路・プロジェクト未指定・失敗状態かつ再送予定なし・
カード配送の記録（intent batch・card・render・delivery attempt）が一切無い
通知だけです。payload・progress・attempts・accepted_ref は byte 単位で保持し、
配送済み・未送信の認定は行いません。

```sh
(umask 077
 "$PY" mcs/ops/notification_cancel.py --root /absolute/path/to/mcs \
   plan --event-id EVENT_ID --action retire_operational_alert > /absolute/private/retire-plan.json)
# update/run の排他ロックと lifecycle marker が空いていることを確認してから実行する。
"$PY" mcs/ops/notification_cancel.py --root /absolute/path/to/mcs apply \
  --plan /absolute/private/retire-plan.json --command-id COMMAND_UUID \
  --actor OPERATOR --reason '送信結果が不明なまま残る運用警報を取り下げ' --confirm-human
```

この経路はカード配送の記録を持たないため送信先 transport が空になり、
通常取消が要求する通知ワーカー・アダプターの停止証跡は不要です。
適用時には update/run の排他ロック・lifecycle marker・復元処理の保留がないこと・
復元で保留された配送が残っていないこと・計画と現在状態の再照合・
変更前 DB の検証付き退避・`--confirm-human` の承認が引き続き必要です。
バックアップの復元を採用した環境では `data/restore_pending.json` が残り、
配送の保留を片付けても、この経路は `lifecycle_operation_pending` で拒否され続けます。
実際の送信子プロセスの終了は証明しないため、
孤児の送信子が後から配送する可能性は残ります。receipt には
`action: retire_operational_alert`・`delivery_outcome: unknown`・
`residual: orphan_delivery_unproven` が記録され、リモート投稿の取消・
削除・子プロセス停止は行いません。復元後の再照合で同じ保留理由の通知が
新たに見つかった場合も、この経路で個別に確認・適用します。


## OCR警報の運用受付と本文未回収

表の行列対応を確定できない表はその表だけを文字記録から除くため、`output_schema_table_overlap`の失敗は新しく記録されません。
表の失敗は、原本が残っていれば受付の有無に関係なく次のOCR実行で1回読み直します。3回失敗した`input_limits`は、実行契約や入力上限の契約が変わるまで自動では再試行しません。

`output_schema_table_overlap`、または現在の入力上限契約の`input_limits`で
自動再試行が3回に達した最新の失敗は、対象を明示して運用警報を受付できます。受付はOCRの成功、本文回収、
臨床職による原本確認を意味しません。元の失敗と欠落の表示は残します。
バックアップの復元を採用した環境では `data/restore_pending.json` が残り、
配送の保留を片付けても、OCR警報の受付は `lifecycle_operation_pending` で拒否され続けます。

1. `"$PY" mcs/ops/ocr_failure_ack.py --root "$HOME/.mcs" list` で未受付の
   失敗artifactのidと件数を確認します。件数はこのページの分です。
   `next_after_attachment_id` に数値があれば、同じコマンドの末尾に
   `--after-attachment-id <その数値>` を付けて次のページを表示します。
   受付の記録や最新のOCR記録を照合できないときはエラーが返ります。
   失敗元の証跡を照合できない失敗は一覧に載せず、`unverified_count` に数えます。この失敗は受付できないため、担当者に確認してもらいます。
   患者名・本文・元ファイル名を操作理由や共有する計画へ記載しないでください。
2. `"$PY" mcs/ops/ocr_failure_ack.py --root "$HOME/.mcs" plan --artifact-id <対象artifact>`
   で計画を作成し、非公開ファイルに保存します。対象は1回最大20件です。
3. 計画を確認後、`"$PY" mcs/ops/ocr_failure_ack.py --root "$HOME/.mcs" apply --plan <計画ファイル> --command-id <UUID> --actor <操作者> --reason <受付理由> --confirm-human`
   で適用します。必要な場合だけ `--wait-seconds 600` で実行ロックの空きを待てます。
4. receiptの `ocr_outcome=failed` と `source_coverage=unrecovered` を確認します。
   `receipt_state=pending` はDB保存済み・receiptファイル出力待ちです。
   同じUUIDと同じ計画・理由で再実行し、新しい受付として実行しないでください。

適用は変更前のDBを検証付きで`data/backups/op-ocr_ack-*.db`へ退避します。台帳2つ分と空き容量の下限を合わせた空きがないときは、何も変えずに`backup_disk_low`で止まります。
受付を記録した実行の退避は、作成から7日を過ぎると日次の保守が自動で消します。受付を記録できなかった実行の退避は、その場で消します。

原資料や失敗記録が変わると、古い受付記録を新しい失敗へ流用しません。
受付済みOCR以外の異常・照合不能・未観測部分は警報対象のままです。
同じ表セルの重複が生じる原因や、未回収本文の取得は、この受付では修復しません。


## 過去の未配送部品の運用追跡を終了する

Slackの過去の未配送部品は、同じ配送先で後続のカードが配送済みであることを確認して、運用上の追跡を終了できます。対象は長文拒否で確定した `not_sent` の本文部品と、元の人承認記録または自動確定（`notify.auto_part_resolve`）のreceiptで `not_sent` を証明できる添付部品、または元の人承認記録で `not_sent` を証明できるファイルグループです（自動確定の対象は添付部品だけで、ファイルグループにはそのグループ自身の人承認記録が必要です）。添付の計画に含まれる `resolution_command_id` は元の承認記録を指すため、変更せずに渡します。現行部品、送信結果不明、処理中、保留、復元保留中は対象になりません。過去の内容は未回収のままです。

監視処理は、`auto_recovery.enabled` が無効でない環境で、元の人承認記録または自動確定のreceiptを持つ添付部品・ファイルグループだけを10分間隔・1回最大20件で確認し、全対象の証拠を適用直前に再照合できた場合だけ自動で運用追跡を終了します。内部receiptは `actor=system:auto-recovery`・`human_confirmed=false` で人承認と区別されます。自動確定（`notify.auto_part_resolve`のreceipt）で未送信になった添付部品も、同じ証拠として再照合できれば対象です。証拠を再照合できない部品、更新・復元で保留中の部品、結果不明の部品、本文部品は自動で閉じません。自動receiptは512件の上限で安全停止します。監視集計の読取上限は手動分との合計で4096件ですが、自動処理はそのうち512件を超えて使いません。

手動で確認・適用する場合は、スナップショットから対象ごとの計画を作ります。

```bash
"$PY" mcs/views/mcs_view.py card_part_tracking_plan --delivery-id DELIVERY_ID --part-id PART_ID
```

返された `targets` に `actor` と `reason` を添えたJSONを、標準入力から次のコマンドへ渡します。`version` と `cmd` は計画を確認するための項目で、入力JSONからは除いてください。`command_id` は省略すると生成されます。1回につき最大20対象です。

```bash
"$PY" mcs/views/mcs_view.py control card_part_tracking_ack --confirm-human < approved-targets.json
```

既存のコマンド処理が採用時に証拠を再照合し、receiptを残します。配送部品・試行・送信権限は変更せず、再送もしません。後続カードの配送は過去の内容の回収を証明しません。未配送総数は保持し、監視の対象件数と「運用終了・未回収」の件数を分けます。結果不明は別に全件集計し、追跡終了では隠しません。配送先や証拠が変われば、古いreceiptだけで監視対象から除外しません。


## 記録とSlackの照合で保留を自動で解く

通知の書込み処理は、10分ごとの定期処理（`--no-notify` では行いません）で、次の2種類の保留を人の承認なしで解きます。照合は人の承認コマンドと同じ処理を通り、`auto_recovery.enabled` を `false` にすると止まります（既定は有効。監視の自動復旧と同じ設定です）。1回の処理で扱うのは種類ごとに最大5枚のカードです。復元保留中・journalを読めない、上限（5秒・32MiB・10万行）を超える、または壊れた行がある（この場合は定期処理の結果に`notify_auto_verify.held_back=1`と出ます）・カードに送信中の試行や部品がある・カードが取消済みの場合は、記録を残さず次回に回します。

| 保留 | 自動で解く条件 | 解いた後 |
| --- | --- | --- |
| Slackの添付説明の部品が`unknown`（`edit_target_unverified`・`edit_history_unverified`） | 「Slackの添付説明だけが更新できない場合」の`local_preflight_rejected`と同じ照合が通ること。journalに開始・送信前拒否・受領の3行がそろい、送達の記録（remote_id）がなく、編集先が受領記録から1つに決まる。拒否の理由はworkerが書込み前に編集先を確認できなかったことで、Slackが対象メッセージ不在を返した場合も含みます（どちらも内容は書き込まれていません） | `not_sent`に確定し、現在の内容から計画を作り直します（同じカードの関連部品もまとめます） |
| Slackの更新が`attachment_upload_identity_unverified`で保留 | 保留中のすべての添付で、記録上の配送先（ファイルIDと配送時の名前）が1つに絞れること。`attachment_identity_plan`が作れる条件と同じ | その既存ファイルの再利用（`edit_only`）として計画を封緘し直して送ります。workerは書き込む前に、ファイルグループではfiles.infoでBot自身のファイルか・名前・容量を（Slackがhashを返す場合はhashも）、説明の編集ではスレッド内のBot自身の投稿を確かめます。一致すれば配送済みになり、以後の更新は保留されません。一致しなければ書き込まずに`unknown`で止まります |

同じ対象への自動処理は1回だけです。送信前拒否は「部品・編集先」、添付の同一性は「添付・hash・ファイルID」の組ごとに、作り直した配送でまた失敗しても2回目は行いません。記録上の配送先が1つに絞れない保留など、候補にならないものは何も記録せず、これまでどおり人の承認待ちです。添付の保留でjournalに対象の配送の`delivered`・`unknown`の記録があるものは、受領記録を残さず人の確認に回します（候補の枠にも数えません）。一方、どの配送のjournalであっても破損した行・読取り上限の超過・読めない状態があれば、その回の自動処理はすべて見送り（結果の`held_back=1`）、次回に回します。journalが部品の未送信を証明できなかったものなど、記録した照合不成立と2回目の失敗も、これまでどおり`card_part_resolve`・`attachment_identity_confirm`の人の承認で解きます。

自動処理は`command_receipts`に記録を残します。送信前拒否は`kind=notify.auto_part_resolve`、添付の同一性は`kind=notify.attachment_identity_probe`で、`actor=system:auto-recovery`・`human_confirmed=false`により人の承認と区別できます。照合が通らなかった場合も`outcome=rejected`と理由を残します。自動で未送信に確定した部品は、人の承認で確定した部品と同じく、後続カードの配送を確認できれば運用追跡の終了（`card_part_tracking_ack`）の対象になります。設定中の通知先（チャンネル）と異なる旧通知先のカードは対象にしません。自動の封緘は添付の同一性を証明する記録ではなく、workerがSlackの実物と照合して配送できた受領だけが、以後の再利用の根拠になります。

workerの照合が一致しなかった添付は、書き込まれないまま`unknown`（`edit_file_unverified`）で止まり、後続の更新を待たせます。この場合は配送先で、記録上のファイルIDのファイルが今の添付と同じものか（名前・容量・内容）を人が確認し、確認できた場合に限り既存の`card_part_resolve`で`mark_delivered`（`remote_id`は記録上のファイルID）として解いてください。確認できないものは`unknown`のまま調査します。journalに開始行があるため`no_journal_started`では解けません。添付説明の編集で対象を確認できなかった場合（`edit_target_unverified`）やスレッド履歴を取得できなかった場合（`edit_history_unverified`）は、前記の自動確定の対象です。

workerとspecの形式は変わらないため、Hermesのgateway再起動は不要です。Discord・LINE WORKSと、`worker_crash`・`part_owner_ambiguous`などの理由の部品は対象外です。

## ジャーナルの健全性と事前検証の理由

- Slack の編集事前検証で止まったパート送信は、固定語彙の `preflight_reason` がジャーナルの結果行に残ります。`card_part_check` の `journal.preflight_reason` で読めます。語彙外の値は無効として null です。
- ヘルスレポートの notify 節にある `journal_state` は `clean` / `incomplete` / `unreadable` / `read_limited` / `absent` のいずれかです。`incomplete`・`unreadable` では状態理由に `notification_journal_incomplete` が加わります。`read_limited` は破損ではなくその tick の観測が予算内に終わらなかった読み切れですが、未解決の行でジャーナルが容量を超えたままだと後ろの壊れた行にいつまでも届かないため、状態理由に `notification_journal_unavailable` が加わります。単発の混雑で鳴らさないよう、警報は3回連続した場合に限られます。ワーカーは従来どおりジャーナルが読めない間は新規送信を止めます（このゲート自体は変わっていません）。破損したジャーナル行は `mcs_setup.py check`（setup check）が該当するファイルを列挙します。復旧は hermes_plugin/README.md の手順（ファイルの複製保存と人による照合）に従ってください。

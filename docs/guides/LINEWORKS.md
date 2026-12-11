# LINE WORKS 接続・導入手順

LINE WORKS は、このリポジトリの独自アダプターで接続します。Hermes の
LINE WORKS adapter、追加の Python パッケージは不要です。Slack と同じ
要約・原文・送信対象の添付をトークルームへ配信し、操作の確認は本人との
1:1 トークで行います。通知を有効にすると患者名・本文・添付が設定先へ
送られるため、施設の利用方針と配信対象を先に決めてください。

## 1. 先に本体を導入する

既存 checkout がある場合はそのルートを使います。新規の場合は
[インストールガイド](INSTALLATION.md)の導入形態を選び、本体を設定します。
LINE WORKS の通知には Hermes の通知 plugin・gateway を使いません。
既存の Slack/Discord plugin 設定や gateway を削除する必要もありません。

Hermesアドオン形態（Path A）の場合:

```bash
./install.sh --mode hermes --preflight
./install.sh --mode hermes
PY="$HOME/.hermes/hermes-agent/venv/bin/python"
```

`HERMES_HOME`を変更した場合は、`<Hermesホーム>/hermes-agent/venv/bin/python`を使います。

Hermesなしの形態（Path B）の場合は、同ガイドのB-1〜B-2で本体・Pythonと
定期実行を設定し、`PY="$HOME/.mcs/venv/bin/python3"`を使います。LINE WORKSの接続手順は共通です。
通知を送る実行には`--no-notify`を付けません。カード・操作を使う場合は、
`notify.interactive=lineworks`のとき独立hostがアダプターを起動するため、
別に常駐させません（二重起動になります）。テキストだけなら常駐は不要です。

設定とdataの既定保存先は本体と共通の `~/.mcs` です。checkoutが別の場所でも
同じ設定を使います。保存先を変更する場合は全コマンドへ `--root <保存先>` を
指定し、本体の保存先とも合わせます。ソースとPythonはcheckout側を使います。

本体の収集・定期実行を設定した後、以下の接続設定を行います。秘密値の
入力はユーザー自身の端末で行い、チャット・argv・ログには貼りません。

## 2. LINE WORKS 管理画面で準備する

1. Developer Console で API アプリを作り、`bot.message` scope、
   Client ID、Client Secret、Service Account、Private Key を用意します。
2. Developer Console で Bot を登録し、Bot ID と Bot Secret を控えます。
   複数人のトークルームへ招待できる Bot ポリシーを有効にします。
3. 管理者画面でも Bot をドメインへ登録し、「サービス中」にします。
4. 配信先トークルームに Bot を招待し、メニューからチャンネル ID を
   確認します。許可するユーザー ID、ドメイン ID、対象 MCS
   プロジェクト ID を確認します。
5. カード・操作を使う場合は、正規 CA の証明書を持つ公開 HTTPS の Callback URL を設定し、
   message と postback イベントを有効にします。公開 URL は
   reverse proxy からローカルの `127.0.0.1:8788/lineworks/callback`
   へ転送します。自己署名証明書は使えません。文章だけの通知では Callback URL は不要です。
   Callback を reverse proxy の後ろに置く場合は、proxy で要求本文をバッファし、同時接続数を制限してください。

Bot 登録は Console と管理者画面の二段階です。外部 LINE/LINE WORKS
ユーザーを含むトークルームでは Bot を使用できず、500 名以上では
プッシュ通知が動作しません。[公式 Bot 導入](https://developers.worksmobile.com/jp/docs/bot/)

公開 HTTPS・DNS・証明書・reverse proxy の配置は実環境の配備作業です。
ローカルアダプターの導入だけでは公開 URL は作成されません。

## 3. MCS の配送先と操作範囲を設定する

```bash
"$PY" mcs/ops/mcs_setup.py init
```

ウィザードで `notify.interactive=lineworks` を選択し、通知先を
`lineworks:<トークルームID>` にします。文章だけの通知（`off`）でも同じ接続設定が必要です。
`notify_target` と、LINE WORKSを使う `notify_system_target` には、下の
`notify.lineworks.channel_id` と同じトークルームIDを指定します。このため、LINE WORKSだけの構成では
運用通知だけを別のトークルームへ分けられません。患者の通知と運用通知を分ける場合は、運用通知に
Slack・Discordなど別サービスの通知先を設定してください。接続項目は次の通りです。

| MCS 設定 | 入れる値 |
|---|---|
| `notify.lineworks.profile` | `default`（独自アダプターの配送識別名） |
| `notify.lineworks.application_id` | Bot ID（正の十進文字列） |
| `notify.lineworks.team_id` | LINE WORKS ドメイン ID（正の十進文字列） |
| `notify.lineworks.channel_id` | 配信先トークルーム ID |
| `notify.lineworks.allowed_user_ids` | 操作を許可するユーザー ID の配列。1 件以上必須 |
| `notify.lineworks.project_ids` | ボタン・1:1トークでの操作を許可する MCS プロジェクト ID の配列。正整数 |
| `notify.lineworks.project_ids_auto` | 初回は `false`。`true` は公開済み scope snapshot から解決する場合のみ |

このプロジェクト範囲はSlack/Discordと共通の操作権限です。自動通知の対象は
本体の収集・通知設定に従うため、配信先トークルームにはその通知対象の閲覧権限が必要です。

対象を捏造したり、許可ユーザーを空にして全員に公開したりしません。
`team_id` は配送基盤の共通キー名で、Slack の workspace ID を入れる
項目ではありません。Bot ID・ドメイン・部屋・ユーザー・プロジェクトの
範囲を変えた場合は、配送先変更として `notify.route_epoch` を増やします。
複数のトークルームを同じBotで使う場合は `notify.routes` に経路を追加し、追加経路の世代は `notify.route_epochs.<route_id>` で管理します。既定経路は `notify.route_epoch` のままです。反映には独立アダプターの再起動が必要です。旧版へ戻す前に追加経路向けの未配送分を処理または破棄し、`notify.routes` を外してください。

## 4. 秘密値を入力してローカル診断する

Developer Console で取得した Private Key を所有者のみ読める場所へ置き、
権限を `0600` にします。端末で `openssl version` が動くことを確認します。
OpenSSL は JWT の RS256 署名に使用します。
[公式Service Account認証](https://developers.worksmobile.com/jp/docs/auth-jwt)

```bash
"$PY" -m lineworks_adapter init
"$PY" -m lineworks_adapter check
```

`init` は Client ID・Client Secret・Service Account・Bot Secret・
Private Key のパスを端末で受け取ります。秘密値は非表示入力です。
非表示入力を使えない端末では、秘密値を入力する前に停止します。
既定の秘密ファイルは `~/.mcs/data/lineworks-credentials.json`、権限は `0600`。
秘密ファイルと Private Key を git に追加しません。`init` は既存ファイルを
上書きしません。診断に失敗した場合は、ファイルの配置・所有者・`0600`権限と
秘密鍵のパスを端末で確認します。

`"$PY" -m lineworks_adapter credentials` では、初回の認証情報登録を選べます。
既存の認証情報の変更は、旧送信プロセスが情報を保持していないことを確認できないため、
この対話では行いません。送信や接続を停止し、担当者に変更方法を相談してください。
既存の認証ファイルは保持し、秘密値をチャットやログへ表示しません。
新規登録では、入力中に設定や保存先が変わった場合と、認証ファイルが16KiBを超える場合は保存を止めます。保存した内容と本人専用の権限を読み直して確認し、確認できない場合は結果未確認として案内します。

`check` はローカルの設定・権限・署名環境を確認する診断であり、LINE WORKS
への送信成功を証明しません。MCS の `init` が秘密ファイル未作成で失敗した
場合は、この手順の後に本体の `check` を再実行します。

## 5. 起動し、接続を確認する

文章だけの通知（`notify.interactive=off`）では、送信は本体から必要時に行うため
`run` と常駐サービスは不要です。前節の `check` と本体の設定確認で終えます。
カード・操作を使う場合に、アダプターを起動します。Hermesなしの形態（Path B）では
独立hostが`notify.interactive=lineworks`のときにアダプターを起動するため、
次の`run`と下の常駐サービスは使わず、`check`と本体の設定確認で終えます。
Hermesアドオン形態（Path A）では次のコマンドで起動します。

```bash
"$PY" -m lineworks_adapter run
```

プロセスを動かした状態で、公開 Callback URL の転送設定を確認します。
サービスとして常駐させる場合も、この独自プロセスを起動します。
Hermes gateway の再起動では LINE WORKS adapter は起動しません。

```bash
"$PY" mcs/ops/mcs_setup.py check
```

実際の送信・Callback 確認は、承認されたテナント・部屋に完全合成の内容を
使って行います。導入確認のために実患者情報を試験送信しません。

### 常駐サービスの候補を作る

Hermesアドオン形態（Path A）でアダプターを常駐させる場合の手順です。
Path Bでは独立hostが起動するため、候補を作らず配置もしません。
設定と `check` が完了した同じ checkout で、次を実行します。

```bash
"$PY" -m lineworks_adapter service
```

macOS は `~/.mcs/data/lineworks-service/ai.mcs.lineworks.plist`、Linux は
`~/.mcs/data/lineworks-service/hermes-mcs-lineworks.service` を `0600` で生成します。
このコマンドは候補ファイルだけを作り、サービスの登録・起動は行いません。
起動パスは絶対パスで記録されるため、checkout と Python の場所を維持します。
移動した場合は候補を再生成して配置を更新します。秘密値は候補に含めません。

macOS ではまず候補を検証し、サービス導入を行う範囲で配置・起動します。
既存サービスがある場合は現在の配置を確認してから更新します。

```bash
plutil -lint "$HOME/.mcs/data/lineworks-service/ai.mcs.lineworks.plist"
mkdir -p "$HOME/Library/LaunchAgents"
install -m 600 "$HOME/.mcs/data/lineworks-service/ai.mcs.lineworks.plist" "$HOME/Library/LaunchAgents/ai.mcs.lineworks.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/ai.mcs.lineworks.plist"
launchctl print "gui/$(id -u)/ai.mcs.lineworks"
```

Linux の systemd user service では次を使います。収集本体の Linux 動作は
この候補生成とは別の検証範囲です。

```bash
systemd-analyze --user verify "$HOME/.mcs/data/lineworks-service/hermes-mcs-lineworks.service"
mkdir -p "$HOME/.config/systemd/user"
install -m 600 "$HOME/.mcs/data/lineworks-service/hermes-mcs-lineworks.service" "$HOME/.config/systemd/user/hermes-mcs-lineworks.service"
systemctl --user daemon-reload
systemctl --user enable --now hermes-mcs-lineworks.service
systemctl --user status hermes-mcs-lineworks.service
```

ユーザーのログインセッションを超える稼働は OS のサービス運用設定に
従います。`run` の手動プロセスとサービスを同時に起動しません。
生成したサービスの診断ログは、共通ログhelper経由で既定の
`~/.mcs/data/mcs.log` に記録します。旧`lineworks_state/service.stdout.log`・
`service.stderr.log`は移行元のログとして扱い、現在の保存先と区別します。公開 HTTPS Callback の reverse proxy は
別途維持します。Hermes gateway の導入・再起動で代用しません。

LINE WORKSアダプターを更新した場合は `check` の後に独立プロセスを再起動します。
macOSの導入済みサービスは `launchctl kickstart -k "gui/$(id -u)/ai.mcs.lineworks"`、
Linuxは `systemctl --user restart hermes-mcs-lineworks.service` を使います。
手動起動の場合は既存プロセスを停止してから `run` します。配置先を移動した場合は
サービス候補を再生成・配置してから起動します。

## 配信・操作・障害時の違い

`notify.interactive=off`はカード・ボタン・Callbackの操作を停止し、
設定した宛先への従来テキスト通知は維持します。LINE WORKSの接続設定と
認証ファイルはテキスト配送にも必要です。接続のローカル診断はoffでも行えます。

Slack の同じ情報を LINE WORKS の本文・ボタン・添付へ変換します。
テキストは公式の 2,000 文字上限に合わせて分割します。送信内容は
トークルームの連続投稿となり、Slack のスレッドやモーダルとは異なります。
本文・ボタン本文中のLINE WORKSネイティブメンション（`<m ...>`）は
読み取れる文字へ変換し、記録内容から意図しないメンション通知を発生させません。
[公式テキスト仕様](https://developers.worksmobile.com/jp/docs/bot-send-text)

送信済みの投稿を編集・削除する機能は、このアダプターでは使いません。
内容の変更は追加投稿で届けます。過去の要約・原文・スタンプ表示は残り、
後から要約が訂正・取り下げになっても、送信済みの投稿は取り消せません。

### カードの表示と更新

新規カードは表示形式3で作成します。カードに続き、各MCS投稿の
**見出し・要約・スタンプ**を一つの区画として投稿し、その次に**原文**を
別の投稿として届けます。長文はさらに分割するため、短い原文でも
ヘッダと原文で最低2投稿になります。添付は別投稿です。

新着投稿・返信の要約がまだない場合は、収集した時点から最大120秒待ちます。
再起動や後続返信の到着で期限を延ばしません。期限を過ぎた投稿や完成済みの要約は先に届け、まだ待機中の返信はその投稿自身の期限まで待ちます。緊急表示のカードは待たずに届け、
作成失敗・要確認が判明した場合も待機を終えます。期限後に要約が完成した場合は、
追加更新の上限内で反映します。公開条件を満たさない抽出結果は要約として送りません。

要約やスタンプの変更はヘッダだけを追加投稿し、原文が同じなら再投稿しません。
更新ヘッダは「↳ 更新 …」で始まり、原文が同じと確認できた場合は
「（本文は変更なし）」を添えます。スタンプは「投稿時点」の情報です。
同じ内容を再観測しただけの場合や、時計の経過だけで情報が古くなった場合は、
新しい表示形式で追加投稿を増やしません。

1件のMCS投稿につき、初回の分割投稿数に加えて**最大3投稿**まで更新します。
最後の枠は更新上限の案内に使うため、それ以後はMCSで最新内容を確認してください。
この上限に達しても、別の新着投稿を同じ上限にまとめて止めません。
カード全体の配送部品数が上限を超えた場合は、末尾を削って成功扱いにせず、
更新を保留して配送記録に残します。

### ボタンと既存カード

カードのボタンは、Slack・Discordと同じ並びで「操作を選ぶ…」、スタンプ送信を設定している
場合のスタンプ5個（横1列、自分のスタンプに✓）と「別の投稿」、「MCSで開く」です。
ボタンを押すと、LINE WORKS のメッセージアクション仕様によりボタン名が押した人の
発言としてトークルームに投稿されます。「操作を選ぶ…」は確認・担当・タスク作成・本文表示・
タスク一覧などの操作を押した人との1:1トークに表示し、そこから実行できます。

表示対象と操作の意味が変わらない本文区画の更新では、カードと既存ボタンを再利用します。
再利用してもボタンの期限は延長しません。原文の世代が変わった場合は、古い世代の
書込み操作を拒否します。カード自体の置換が必要な場合は「🔄 更新版」を追加投稿し、
配送成功後に古いボタンと確認を退役させます。置換の結果が不明なだけでは旧ボタンを
一括失効しませんが、原文世代・期限・権限の検証は常に行います。
取り下げ操作では、配送結果を待たずに旧ボタンと確認を無効化します。

既存の表示形式1・2は作成時の形式と指紋を保持します。更新時に
全カードを新形式へ変換・再送することはありません。旧形式は要約・スタンプ・原文が
同じ区画に入るため、実際の内容変更時には原文を含む区画の再投稿が残ります。
1,000文字を超えるカードは「↓ 続き」で区切り、残りを「↳ 続き」として投稿します。

共有トークルームに届ける要約・原文・添付・更新ヘッダは、部屋の参加者が読めます。
操作の入力・確認を1:1へ分けても、共有済みの内容が非公開になるわけではありません。
カードの通知プレビューにも患者名・発信者・所属・時刻・要約を含むことがあります。
端末のプッシュ通知やロック画面の表示は、施設の方針に従って設定してください。
「操作を選ぶ…」からの詳細表示・入力・確認は、許可された本人との1:1トークへ送ります。
1:1トークでも端末側の通知表示には注意してください。

送信結果が不明な場合は永続記録に残し、自動再送による二重配信を避けます。
HTTP 201 は API の受理であり、ユーザーの閲覧を示すものではありません。
[公式 Bot API](https://developers.worksmobile.com/jp/docs/bot-api)
・[送信仕様](https://developers.worksmobile.com/jp/docs/bot-channel-message-send)

操作は署名を検証した Callback と許可ユーザー・ドメイン・対象範囲を
照合して受け付けます。本人の確認・理由・receipt を必要とする操作は
その条件を維持します。Callback は失敗しても再送されないため、公開経路と
常駐プロセスの監視が必要です。
[公式署名検証](https://developers.worksmobile.com/jp/docs/bot-callback)
・[イベント応答](https://developers.worksmobile.com/jp/docs/bot-callback-message)

`python -m lineworks_adapter status` は未処理・不明のCallback件数だけを
表示し、入力内容やユーザーIDは出しません。処理中のクラッシュは自動で
再実行せず、不明として保持します。古い未処理・処理中の本文は20分経過後の
稼働tickで削除し、内容を含まない不明記録を残します。不明件数がある場合は
MCS側のreceipt・操作結果を確認してから、必要な操作だけ最新カードから
本人がやり直します。人承認操作の一括再実行はしません。

添付は Bot upload API で取得した URL にアップロード後、file ID で配信します。
URL と file ID の有効期限は 24 時間で、同じ URL への再アップロードは不可。
容量はテナント設定に従い、受信者側の共有ストレージを消費します。
独自アダプターは1ファイル24 MiBまでを受け付けます。管理者設定の上限が
それより小さい場合はそちらが優先されます。上限超過・拒否された添付は
配送未完了として残るため、添付も届いたと見なさず原本と配送結果を確認します。
公式 multipart HTTP 例の `Filedata` と curl 例の `FileData` には表記差が
あります。実環境での受理・容量・管理者制限は接続確認時に検証します。
[添付仕様](https://developers.worksmobile.com/jp/docs/bot-attachment-create)
・[アップロード](https://developers.worksmobile.com/jp/docs/file-upload)

429 の際は同じリクエストをその場で再送せず、次のAPI呼出しを抑止します。
公式の大小文字を区別しない `RateLimit-Reset` を読み、独立CLIと常駐プロセスの
間でも60秒の待機を共有します。同一リソースへの同時書込みを避け、
ドメイン全体の同時接続上限 5 に注意します。
[公式 API 使用上限](https://developers.worksmobile.com/jp/docs/rate-limits)

## 本人トークで全機能を操作する

許可された操作者がBotとの1:1トークで `mcs <JSON>` を送ると、公開snapshotの
閲覧・QC・統計・シグナル・依頼管理・運用承認を利用できます。
共有トークの自由入力はこの入口では処理しません。入力フォームの会話中はフォームを先に完了してください。

```text
mcs {"op":"read","kind":"qc","project_id":1}
mcs {"op":"request","phase":"preview","action":"create","project_id":1,"source_message_id":10,"title":"合成の確認依頼","reason":"本人が原文を確認"}
```

確定には応答のpayload・origin・payload_hashをそのまま含むconfirmを本人が送ります。
[共通の操作形式](../../hermes_plugin/README.md)の `/mcs` を `mcs` に置き換えてください。
同じ本人・通知scopeでの確定、最新snapshotでの参照照合、runnerでの再検証とreceiptを維持します。
Hermesあり・なしで機能は共通です。LINE WORKSの接続はどちらも独立アダプターが所有し、
更新コードの反映にはそのアダプターの再起動が必要です。

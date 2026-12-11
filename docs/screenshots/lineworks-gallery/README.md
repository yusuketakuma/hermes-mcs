# LINE WORKSの画面例ギャラリー

READMEのLINE WORKS折りたたみで使う、架空の名前・投稿を使った説明図3枚。
実画面のキャプチャではなく、実患者・実投稿・匿名化データは使用しない。
PNGはREADME表示用、SVGは編集用のソース。配置・書体・絵文字は版や設定で異なる。
画像内のボタンは操作できない。

## ソースとの対応

| 画面 | 根拠 |
|---|---|
| `01-delivery` | `adapters/lineworks/cards.py`（共通`card_controls.py`の分類を使い、接続先の順序で`確認する`・`担当する`・`操作を選ぶ…`・横1列のスタンプ5個（自分のスタンプに✓）・`別の投稿`・`MCSで開く`を並べるFlexメッセージ）、`mcs/notify/notify_render.py`の`display_text`（区画を`────────────`で区切ったカード本文）・`_message_post`（見出し・要約・スタンプ・原文の本文を作成）、`mcs/notify/notify_parts.py`の`build_manifest`（表示形式3ではヘッダと原文を別投稿に分離）、`adapters/lineworks/delivery.py`（同じトークルームへカード・ヘッダ・原文・添付を連続投稿し、変更したヘッダだけを追加） |
| `02-task-confirm` | `adapters/lineworks/actions.py`（`_more`による「操作を選ぶ…」の1:1メニュー。項目はカードのボタン行の順で`タスク作成`が先頭（`確認する`・`担当する`はカードのボタン）、未完了タスクがあれば`タスク一覧`が続き、本人の1:1トークへの項目別入力・確認・確定）、`adapters/common/forms.py`（入力ラベル・検証）、`adapters/common/text.py`（確認本文・結果の文言） |
| `03-morning-brief` | `adapters/lineworks/cards.py`の`summary_flex`（`summary_markup`のtitle・entry・noteをFlexへ描く）、`mcs/notify/notify_periodic_summary.py`の`render_text`、`mcs/notify/notify_morning_brief.py`（朝ブリーフの要対応・本日訪問・静かな朝の抑制） |

ボタンの種類とCallbackは[公式Flex仕様](https://developers.worksmobile.com/jp/docs/bot-send-flex)・[Flexボタン](https://developers.worksmobile.com/jp/docs/bot-send-flex-button)とも照合。
Flexの`altText`には患者・発信者・所属・時間・要約を送る。本文は図の表示を保持し、
実際のプッシュ表示は端末・アプリの通知設定に依存する。
架空の元投稿と抽出参照があるカードを例にしている。ボタンは状態・設定で変わり、
本文の長さや操作数によって追加投稿に分割される。
`01-delivery`はスタンプ送信の操作者・MCSアカウントを設定した例で、共有カードに1回押しのスタンプ列（自分のスタンプ🙆に✓）と`別の投稿`を示す。設定していない場合はスタンプ列と`別の投稿`が出ず、スタンプフォームも表示されない。Slack・Discordも同じ並び（[Slackの`03-actions`](../slack-gallery/README.md)）。
添付は保存・通知のみで、画像内容の解析は示していない。
表示形式3以降のカードでは、要約・スタンプをヘッダ投稿へまとめ、原文と分ける。
右側の要約は配置説明用の抜粋で、実際は公開可能な要約の複数行を保持する。
要約の行は表示形式9の並び（概要の1文、`📌`の依頼。`mcs/views/post_summary_tiers.py`）で、行頭の「・」は付かない。
表示形式7では、見出しを太字、投稿日時・送信者を小さな灰色で表示し、区画を区切り線で分ける。緊急度が高いカードは見出しを赤い帯で表示する（図には描いていない）。
カード下部のスタンプ集計は出さず、スタンプだけの変化では再投稿しない。要約・返信などの更新で投稿を出し直すときに最新のスタンプを反映し、スタンプの取得失敗は再投稿して表示する。
表示形式3〜6の既存カードは、スタンプの変化でヘッダだけを追加する。
カードと操作の意味が変わらない場合は、カード・ボタンを再利用する。
送信済みの内容は編集・削除されず、過去の要約やスタンプ表示も残る。
既存の表示形式1・2は更新だけで変換せず、実際の内容変更時には原文を含む再投稿が残る。
要約の初回待機は最大120秒（緊急表示は待たない）。1件の投稿の更新には
初回分割数に加えて最大3投稿の枠があり、最後は上限の案内に使う。

1:1図の左側は「操作を選ぶ…」で届くメニューと、「タスク作成」の入力の抜粋。
担当者はスタッフ一覧を使わず手入力する例で、理由の入力後の確認画面を右側に示す。
「受け付けました。」と、処理結果取得後の「反映しました。」を区別する。
確認済みの表示はタスク完了を意味しない。カード置換に成功した場合は
古いボタンと開いている確認を無効にする。区画だけの更新ではボタンの期限を
延ばさず再利用し、原文世代・期限・権限の検証を維持する。
共有トークの参加者には原文・要約・添付・更新内容が見え、
1:1へ操作を分けても共有済みの内容は非公開にならない。詳細は[導入・接続手順](../../guides/LINEWORKS.md)。

## 生成と確認

```bash
python3 scripts/development/generate_lineworks_gallery.py --png
python3 scripts/development/generate_lineworks_gallery.py --check
```

PNGの生成には日本語フォントとInkscape、またはmacOS標準Quick Lookを使用する。
新しいPython依存やLINE WORKS接続は不要。macOSの正方形サムネイルに合わせた
1100×1100のSVGを1650×1650で出力する。
SVGとPNGを一緒に更新し、PNGを開いて文字切れ・重なり・表示の意味を確認する。
`assets.json`は両形式のSHA256を記録し、`--check`でソースとの同期、PNGの
サイズ・CRC・画像データ・組のhashを検証する。CIのrelease-notes workflowも確認する。

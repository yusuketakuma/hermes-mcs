## [1.4.3] — 2026-12-12

**在宅ケアと保存・復旧、朝の配信を強化**

在宅ケアの記録と画面、対応待ちの追跡、暗号化外部バックアップの世代復元とクラウド保存を強化します。朝の配信を1通のブリーフへ統合し、Mac停止の外部死活監視とbackupのSHA控え通知を追加します。診断では端末のFileVault・停電後の自動起動・スリープを読み取り要確認として案内し、復旧ツールで適用した更新は翌朝の事後検証で確認します。あわせて、要約・抽出処理、患者コンテキストの走査と再利用、ローカルLLMの混雑時の扱い、通知の受領とまとめ配信、更新中止、常駐処理の読み込み直し、更新通知の送信に関する不具合を修正し、抽出の判定を索引で速くします。

| 以前 | v1.4.3 | 利用者のメリット |
| --- | --- | --- |
| 暗号化外部バックアップはDB中心で、添付・世代・保存先の確認を個別に追う必要があった | 検証済み添付を含むformat v3、世代復元、外付けSSD間引き、施設所有のS3互換保存へ対応 | 災害時に何を復元できるかを世代と証跡で確認できます |
| 対応待ちは通知や画面の各所で個別に確認し、MCSの外で済んだ対応と未対応を区別しにくかった | 受信箱で種類ごとに追跡し、電話・FAX・対面などの対応を理由つきで記録 | 残っている対応と人が済ませた対応を混ぜずに確認できます |
| 日次サマリーと定期まとめが分かれ、静かな朝にも日次サマリーが届いた | まとめ配信が有効な環境では要対応と本日訪問の注意を朝の1通に合流し、完全に静かな朝は送信を省略 | 朝に見る場所を1つに絞り、必要な朝だけ通知を確認できます |

![v1.4.3の朝ブリーフ：日次サマリーと定期まとめに分かれていた朝の情報を1通へ合流し、静かな朝は送信しない流れ](https://github.com/yusuketakuma/hermes-mcs/releases/download/v1.4.3/morning-brief-v143.png)

図は合成の説明図で、実画面や測定結果ではありません。

> 更新前の確認：利用する場合は、施設が決めた監視サービスで ping 用 URL と警報の受取人・手段を設定し、config.json の health.heartbeat_url を権限を保ったまま直接編集してください。URL には患者名・施設名・件数・hostname を入れず、秘密として扱います。mcs settings では値を設定できません。未設定または null の環境では追加操作と外部送信はありません。この変更では mcs/core/bounded_http.py と mcs/core/mcs_config.py も変わるため、意味解析の候補指紋が変わります。fact_source=shadow/canonical の環境では、承認を更新するまで意味解析が止まり、再承認・再確認が要ります。

### 新機能

- **暗号化backupのSHA控えを運用通知へ送る**
  offsite backupの成功記録から、運用の通知先へbundle名・SHA-256・作成日時・policy_idだけを通知します。患者情報・件数・ローカルパスは含みません。同じSHAの重複だけを日次まとめに乗せ、SHAが違う保存は同日でも個別に送ります。

- **暗号化バックアップをクラウド保存と添付本体つき世代復元に対応**
  policyで明示した施設所有のS3互換保存先へ、Mac上で暗号化したバックアップだけを送れるようになりました。新規バックアップは検証済みの添付本体を含むformat v3で作成し、方式別の世代状態、クラウド復元訓練、承認前プレビューつき旧世代復元、検証付きの外付けSSD間引きに対応します。

- **対応待ち受信箱とMCS外対応の記録を追加する**
  今日の対応の受信箱は、種類ごとの件数を表示し、採用を確認するLoop候補も期限切れ・宛先・シグナルなどと同じ追跡対象に含めるようになりました。患者一覧は対応待ち・自分の担当・台帳未連携・まとめの有無や古さ・ステーションで絞り込めます。シグナル・Loop候補・期限のある作業について、電話・FAX・対面などMCSの外で済んだ対応を、却下ではなく人の対応記録として残せます。対象の状態が操作前に変わった場合は記録せず、操作には理由と受領記録が必要です。

- **homecare台帳を暗号化外部バックアップに含める**
  homecare台帳を使っている環境では、同じ日付のローカル日次backup同士を1つの暗号化bundleに入れ、verify・drill・restoreでledgerとhomecareの両方を検証できるようになりました。同じ世代のhomecare backupがない、または日付が合わない場合は、ledgerだけの新しい外部backupを作らず失敗します。

- **暗号化外部バックアップのpolicyをsetupで対話作成**
  外付けSSDなどのローカル媒体を使う暗号化外部バックアップについて、mcs setup backupからpolicy JSONとconfig.json.backupを対話で作成できます。保存先の権限・symlink・device/inode pinは従来の検査で確認し、保持数・削除方針・時刻・鮮度は所有者が明示入力します。

- **端末のFileVaultと電源設定を診断で要確認にする**
  mcs setup checkとmcs doctorが、macOSのFileVault状態とpmset -gのスリープ防止・停電後自動再起動を読み取り、オフまたは不明なら注意として表示します。FileVaultと自動ログインが両立しないことも案内します。

- **復旧ツールの「適用済み」へ翌朝の事後検証を足す（#844 項目21）**
  独立の復旧ツールが適用済みを記録した更新は、日次の保守の次回実行で更新と同じ事後検証を1回だけ受けるようになりました。検証に失敗すると health の理由 recovery_postcheck_failed として警報に出ます。

### 改善

- **エージェント向け文書の整理と検査の追加（実行時の挙動は変わりません）**
  MCS の動作は変わりません。開発時の変化として、稼働中の checkout（data/ledger.db がある場所）では scripts/run_tests.sh が止まるようになりました。CI の静的検査が3つ増え、エージェント向けの文書を整理しました。

- **使われていないクラウド契約の内部関数を削除**
  クラウド推論の設定から用途別契約を一覧する、呼出元のない内部関数を削除しました。実行時の送信先・モデル・予算・停止条件の判定は変わりません。

- **在宅台帳の画面の語を「ユニット」「服用開始日」に統一する**
  在宅台帳の施設まわりの画面で使う語を「単位」から「ユニット」に統一し、処方の薬剤行では「配薬開始」「配薬終了」を「服用開始日」「服用終了日」と表示します。表と列の名前、保存済みの値、API の名前は変わりません。見込み日を数える設計は服用開始日を基準にします。

- **ローカル画面の対応待ち・範囲・世代確認を使いやすくする**
  ローカル画面の「今日」の対応待ちは共通の行と右側の詳細で確認でき、根拠の投稿・依頼・不足している記録を示します。範囲バーで全体・担当・施設・単位・個人宅に絞り込めます。スナップショットは世代だけを確認し、入力を消さずに新しい内容へ追従します。MCS未参加の患者一覧と、対応付け済みの場所表示も追加します。

- **投稿集中を患者ごとの平常と比べ、いつもの投稿の途絶えを知らせる**
  投稿集中のシグナルは、固定件数だけでなく、その患者の直前28日間の投稿頻度との比でも判定するようになりました。普段投稿が多い患者では固定件数を超えただけでは通知せず、平常の3倍を超える場合に絞ります。また、取得が完了している患者で、いつもの投稿間隔の2倍以上、投稿の記録がない場合に「沈黙」のシグナルを出します。未取得・一部未取得・取得失敗・閲覧権限なしの患者は沈黙として扱いません。

- **意味解析の事実候補の抽出に、構造化抽出の結果を候補として渡すように**
  意味解析の事実候補（semantic facts）の抽出で、同じ投稿の構造化抽出（extract_llm）の結果を未検証の候補として指示文に添えるようにしました。あわせて指示文に合成の例を4件追加しました。小さいモデルはゼロからの生成より、候補の検証・変換のほうが確実にできるため、12/3のクラウド停止後に増えた『事実候補が0件』『要約が空』の改善を期待するものです。候補がない場合は従来の指示文のままです。

- **意味解析の患者単位の判定を1つの共有ロジックに統合**
  意味解析の実行・再処理・送信ゲートが患者ごとに行う判定（一時停止・範囲・権限・不正なID）を、固定コードを返す1つの共有ロジックにまとめました。動作の順序や結果は従来と同じです。

- **朝の配信を1通のブリーフへ統合**
  日次サマリーを2段構成の朝ブリーフへ刷新し、まとめ配信が有効な環境では朝の1通に要対応と本日訪問の注意を同梱します。重複整理・単独日次サマリーの抑止・静かな朝の省略は既定で有効です。設定画面と診断で配信形態と無効化方法を示します。

### 不具合修正

- **SDCテレメトリで停止中の状態が不明になり、異常な時刻の行で報告全体が欠ける問題を修正**
  中央へ送る稼働状況で、SDCの停止中・取消済み・登録待ちを、不明にまとめずにその状態のまま送ります。実行ログに極端に大きな時刻の行が混ざっていても、その行だけを読み飛ばし、ほかの行とほかの項目は通常どおり送ります。

- **観測が30秒を超えると全部が未取得になる問題を、節ごとの分解で修正**
  台帳が大きくなると、観測（semantic_observe）の重い集計が30秒の上限を超え、軽い節（件数・進捗・キュー）まで全部まとめて未取得になっていました。重い節ごとに時間の上限を設け、時間切れになった節だけを未取得と明示し、残りはそのまま返すようにしました。

- **抽出待ちの患者が続いても、同じ周回で次の処理対象を探せるように修正**
  患者コンテキストの作成時に、抽出待ちや処理時刻前の患者が続くと、処理できる患者まで先送りされていました。1回の探索を再訪を含めて最大8候補から64候補に広げ、処理できる患者が見つかればそこで探索を終えます。

- **混雑時のLLM呼出しが短すぎる待ち時間で切れて処理回数を消費する問題を修正**
  ローカルLLMが込み合っているとき、生成に時間がかかるだけの呼出しがタイムアウトで失敗し、書き出しの再試行回数を消費したり、形式の確認が走って余計に混んだりしていました。待ち時間を仕事量に合わせて確保し、混雑が原因のタイムアウトは回数を消費せず、形式の確認は空くまで待つようにしました。

- **抽出の待ち判定を索引に載せ、probe と観測の extract_recent・版の確認を速くした**
  台帳が大きくなると、観測の extract_recent 節は全件の並べ替えに6秒以上、残り件数の判定はメッセージごとに抽出行を読む構造で12秒以上かかり、時間切れで未取得になっていました。抽出行だけを対象にした部分索引を追加し、判定に使う式をすべて索引に載せる広いカバリング索引と述語の形合わせで、残り判定の missing arm は実測10.1秒から0.22秒になりました。ただし件数の全件集計は thin/品質判定が本文を読む構造のため速くならず、観測では引き続き未取得と明示されます。

- **更新の適用中に台帳の索引を先に作り、常駐処理の再開後に書き込みが止まらないようにした**
  版の更新で additive な索引が増えるとき、これまでは常駐処理（drain・gateway）を再開したあとの検査段で初めて台帳が write-mode で開かれ、索引の構築（本番台帳で約39秒見込み）がそのまま書き込みのロックを持つため、再開直後の書き込みが待たされる構造でした。更新の適用では、常駐処理を再開する前に台帳を一度 write-mode で開き、構築をサービス停止中に済ませるようにしました。

- **Discordで角括弧を含むURLが壊れる問題を修正**
  Discord向けの表示で、IPv6ホストや配列クエリを含むURLの角括弧を URL の一部として保持します。利用者が書いたマークアップは従来どおり表示専用の文字へ置き換え、リンクへ化けることを防ぎます。

- **常駐画面の行と絞り込みの背景色を正しく表示する**
  常駐画面で未定義の色変数を使っていたため、対応待ちの行と患者絞り込みの背景色指定が効いていませんでした。画面に定義済みの背景色を使うように修正し、行と入力欄が意図した配色で表示されます。

- **セキュリティ：Mac停止を外部死活監視で検知できるようにする**
  health.heartbeat_url を設定した場合だけ、未読収集の snapshot を取れた tick から監視サービスへ本文なし GET を1回送り、合図が途絶えた停止を外部で検知できるようになります。MCS は患者情報・患者件数・hostname を足さず、URL にもそれらを入れない運用です。既定では送信しません。

- **患者集計の読取り確認で元の障害理由が隠れる問題を修正**
  患者集計の現行確認で、SQLiteが処理を自動で巻き戻した場合でも、後始末のsavepointエラーが元の障害理由を上書きしません。読取り専用の確認は共通のsavepoint処理を使います。

- **Hermes送信に失敗した通知へ原因コードを残すように修正**
  Hermes送信のJSON応答を読み、配送へ進む前に失敗したことが確かな場合だけ安全に再試行します。途中まで配送された可能性がある失敗は従来どおり自動再送せず、保持した通知の進捗へ経路・宛先・自由文を含まない固定の原因コードを残します。今回の観測では、配送前にHermes内部の非同期実行橋渡しが見つからない失敗（hermes_async_runner_missing）へ到達することを、実送信を行わない合成probeで確認しました。

- **Hermes再起動の直前に通知送信が始まることがある問題を修正**
  テキスト通知の各送信を始める直前にもHermes再起動の保留記録を確認し、再起動予定があれば送信子プロセスと送信中マーカーを作らず次回へ延期します。定期処理の開始時だけでは間に合わない競合を狭め、再起動と送信が重なったときに配送結果不明へ進むことを防ぎます。

- **薬剤別名の復旧要エラーと実行排他の喪失を正しく記録するように修正**
  薬剤別名の切替で復旧が必要な失敗が、定期処理全体を止める未処理の例外にならず、復旧が必要なエラーとして記録されるようになりました。実行排他が更新以外の理由で失われた実行は、次の実行で「原因不明の異常終了」ではなく run_lock_lost として記録されます。添付OCRの段ごとの失敗に例外の種類を残し、状態ファイルの形は変わりません。

- **クラウド方式の切替だけで患者コンテキストを作り直さないように修正**
  クラウド利用の off・shadow・on を切り替えただけで、既存の患者コンテキストが全患者分作り直される問題を修正しました。切替後も入力が同じ既存の概況は再利用し、その概況を作った経路の品質条件で確認します。

- **患者コンテキストの新しい原文優先と繰り返し失敗の保留**
  患者コンテキストの走査で、同じ優先順位の原文は新しい投稿から処理するようにしました。また lane B で同じ理由の失敗が5回続いた原文は、無期限の再試行をやめて保留状態にします。

- **lane2の抽出がsemanticに埋もれる停滞を修正**
  日中に抽出の残件が減りやすくなります。患者コンテキストの作成は変わりません。lane2だけ、移動1時間窓で抽出がlane時間の半分に届くまではsemantic passの開始を遅らせます。実行中の処理は中断しません。

- **深掘り実行で派生処理の省略が効かない問題を修正**
  ジョブ専用の深掘り実行で、背景の抽出ワーカーが書いた入力だけでは派生処理を起こさなくなりました。深掘り実行自身が投稿・抽出結果・依頼・患者状態などの入力を書いたときは、従来どおり派生処理を実行します。背景ワーカーが書いた入力は、通常の10分間隔の定期処理で派生処理へ反映されます。

- **処理版だけが変わった意味解析の合格済み結果を患者コンテキストで維持**
  投稿本文・返信・添付などの入力が同じまま、意味解析の処理版だけが古い合格済み要約は、新版の合格結果に置き換わるまで患者コンテキストの資料として使えるように修正しました。入力そのものが変わった結果、監査が未完了・不合格の結果、証拠の連鎖を確認できない結果は従来どおり採用しません。評価方針や命題レジストリが現行と異なる結果は採用しません。対象はfact_source=legacyの環境だけで、shadow・canonicalでは意味解析のコードが変わる版ごとに、現行の評価で確認できるまで要約が出ません。

- **まとめ配信の保留が100件を超えると対象を見落とす問題を修正**
  まとめ配信の保留が100件を超えても、既存のまとめへ正しく合流し、保留中の投稿が通常カードへ早く漏れず、緊急化やまとめ配信の停止による即時解除も遅れないようにしました。

- **通知の受領と配送ジャーナルの証拠を強化**
  配送ジャーナルの追記がmacOSでもドライブへ確実に届くようになり、Slack編集の事前検証で止まった理由がジャーナルに記録され、パート受領でカードの後続描画がすぐ起きるようになりました。ジャーナルの読めない状態はヘルスレポートに出ます。

- **入力上限で止まったOCR警報を受付できるように修正**
  入力上限に達して自動再試行を止めたOCRについて、利用者は運用警報だけを既存の人承認手順で受け付けられるようになります。本文や原本の確認済みを意味せず、OCR結果や失敗記録は変わりません。

- **品質確認の失敗記録を対象ごとに扱うように修正**
  患者コンテキストで、別の入力や別候補の品質確認結果が混ざり、公開が止まったり未解決の失敗がある候補が公開されたりする問題を修正しました。空の意味解析では、方針が違う監査や無効化された監査を確認済みとして扱わないようにしました。

- **患者コンテキストの活動順走査で保管済み患者が現行患者を待たせる問題を修正**
  患者コンテキストの活動順の走査は現行患者だけを対象にし、保管済み患者は公平な巡回で進めるように修正しました。保管済み患者の多い環境で、現行患者の作業が長時間後回しになる問題を防ぎます。

- **患者コンテキストのレーンBの失敗の内訳を走査の行に記録する**
  患者コンテキストの走査（レーンB）が失敗したとき、走査の行に失敗の内訳（項目の形が不正・原文で裏付けられない・長さ上限の3区分の件数）を試行回数の隣に記録するようになりました。どの失敗が主なのかを件数で追えます。失敗が解消されると試行回数と同じく内訳も消えます。

- **優先再処理が再処理不要の行で止まる問題を修正**
  意味解析の優先再処理で、再処理しても変わらない古い完了行が毎回先に選ばれ続けなくなりました。その行には現在の解釈世代と終了状態だけに有効な確認印を残し、後ろにある本当に再処理が必要な行へ進みます。優先スキャンが時間切れやデータベース競合で省略された場合は、再処理の進行記録に理由が残ります。

- **常駐処理の読込み直し判定がシンボリックリンクをたどらないように修正**
  他の端末から使う常駐処理では、ソースの変更を調べるときにシンボリックリンクの先を読まなくなりました。リンク先のファイルが変わっても読込み直しの理由にせず、通常ファイルだけを上限付きで確認します。

- **意味解析の再処理で現行患者の修復を全体走査より先に進めるように修正**
  意味解析の再処理は、現行患者の古い意味解析ジョブを各回の先頭で上限付きに確認し、作り直しが必要なものを全体走査の位置に関係なく再投入するように修正しました。優先確認は1回の枠の半分までに抑え、残りでは全体走査を進めます。全体走査は完全性の裏付けとして残り、保管済み患者も従来どおりそちらで処理されます。

- **十分な長さの入力で意味解析の事実候補が0件の結果を確定せず1回だけ作り直す**
  意味解析の事実候補（semantic facts）について、50字以上の入力で0件の結果は、正しく抽出できた場合にはほぼ起こらないため、そのまま確定せず1回だけ作り直すように修正しました。作り直しの間は対象の要約生成と修復を行わず、その対象を次の処理まで保留します。保留は対象ごとの空の成果物が1回の作り直しを管理し、意味解析ジョブ全体の試行回数は消費しません。作り直しでも0件なら empty_final の印を付けて確定し、以後はその結果を使います。50字未満の短い入力の0件は従来どおり正常な結果です。

- **意味要約の出力過長と形式修復の浪費を抑えるように修正**
  ローカル意味要約の出力上限を2048 tokenに絞り、上限に達した要約は8192 tokenへ増やして再実行せず、原文確認が必要な output_overlong として終了します。あわせて要約JSONの骨格をllama-serverのJSON schemaで強制し、形式修復には失敗理由ごとの固定指示だけを追加します。

- **更新中止の後処理が二重に走らないように修正**
  更新を中止するときの後処理で、状態保存などに失敗しても常駐処理の再起動を1回だけに抑えます。二重の再起動で常駐処理が長く止まることを防ぎます。

- **壊れた時刻を持つ配送記録で依存partの再開が止まる問題を修正**
  本文・添付・threadの依存partを再開するとき、時刻が数値でない、またはNaN・Infinityの記録があっても例外で毎回止まらず、順序を誤って古い結果を最新と見なしません。順序を確かめられないpartは再送せず、結果不明のまま保留します。

- **大きな台帳の日次バックアップが時間不足で残らない問題を修正**
  台帳の写しとPRAGMA quick_check・schemaの検査を分け、1回の保守時間に収まらない場合は完成した写しを一時保持して後の時間に検証します。時間内に終えられない写しは始めません。そのため、大きな台帳で毎回写し直して破棄する状態を避け、検証済みの日次バックアップを残しやすくなります。バックアップが1件もない状態も、既存の健全性表示で確認できます。

### 更新時の注意

- 追加操作は不要です。中央の契約（sdc.telemetry.operations.v1）はこれらの状態名をもともと受け付けるため、中央側の変更もありません。

- 追加操作は不要です。時間切れの節は値を出さず未取得と明示されます（部分だけの合計を完全な値に見せることはありません）。抽出の残り件数が未取得のときは、残りがあるかどうかの確認（存在するかの真偽）を代わりに示します。

- fact_source=legacy では追加操作は不要です。患者選択と集計処理の変更により意味解析の候補指紋が変わります。fact_source=canonical では承認を更新するまで意味解析が止まります。fact_source=shadow では保存済みの結果と品質確認の合格記録が現行として再利用されないため、新しい候補で再確認してください。

- 追加操作は不要です。混雑由来のタイムアウトは再試行回数に数えず、本文ごと5回までに制限したうえで、再試行の間隔も最長1時間ではなく5分に短くなります。

- 追加操作は不要です。索引は additive な DDL として常時の初期化経路で作られ、schema 版は変わりません（古いコードに戻しても同じ台帳を開けます）。初回の構築は台帳の大きさに応じた一度きりの時間がかかります。

- 追加操作は不要です。更新の適用手順そのものの変更で、所要時間は従来の更新と変わりません（構築は再開後ではなく停止中に移るだけです）。

- 追加操作は不要です。開発者は、稼働中の checkout でテストを流す必要がある場合だけ MCS_ALLOW_LIVE_CHECKOUT_TESTS=1 を付けて実行します（通常は git worktree で実行します）。

- 追加操作は不要です。通知は控えの写しで、正式な独立保管先と認めるかは従来どおりオーナーが決めます。認めない運用では別の承認済み保管先にもreceiptを退避してください。

- クラウド保存を使う場合は、施設の契約で決めたendpoint、bucket、国内region、Object LockのCOMPLIANCE保持期限、write専用とread専用に分けた認証情報変数名をbackup policyへ明示し、各値を0600の.envへ登録してください。世代数とSSD間引きはpolicyへ明示した場合だけ有効です。既存v1バックアップは検証・復元できますが、このPR内の中間v2は読みません。

- fact_source=legacyでは追加の操作は不要です。fact_source=shadowまたはcanonicalの環境では候補指紋が変わります。canonicalでは承認を更新するまで意味解析が止まります。shadowでは保存済みの結果と品質確認の合格記録が現行として再利用されないため、新しい候補で再確認してください。

- 追加操作は不要です。

- 既存の受信箱と通知は自動で移行されます。MCSの外で対応済みの記録を使うには、この版を適用した常駐画面または通知カードから操作してください。

- homecareを使っていない環境では追加操作は不要です。homecare台帳がある環境では、次回のoffsiteから同じ日付のhomecare-YYYYMMDD.dbも必要になります。日付名を持たない固定snapshotでは世代を証明できないため、homecare利用中はsnapshot_dirの日次backup形へ移行してください。ledgerとhomecareの平文サイズ合計が既存のmax_snapshot_bytesを超える場合は、所有者が上限を再承認して増やす必要があります。既存のv1 bundleはそのまま検証・復元できますが、homecareは含まれません。添付本体の扱いとクラウド保存は、同じ版の「暗号化バックアップをクラウド保存と添付本体つき世代復元に対応」の記録に従います。

- 画面を開き直せば新しい語で表示されます。既存データの自動移行は要りませんが、「配薬開始」「配薬終了」の意味で入力済みの日付は、そのまま「服用開始日」「服用終了日」として表示されます。意味が違う値は画面で見直してください。

- 利用する場合は、保存方針を決めた本人が非共有の対話端末で ~/.local/bin/mcs setup backup を実行し、その後 mcs setup services で定期実行へ反映してください。既存ディレクトリの権限は自動変更されません。対話setupが作るのはローカル媒体のpolicyです。クラウド保存を使う場合は、施設の契約と承認を確認した本人がendpoint・bucket・認証情報変数名などのcloud項目をpolicy JSONへ明示してください。

- 追加操作は不要です。常駐画面を再読み込みすると反映されます。

- 画面を開き直せばそのまま使えます。既存の対応待ちや確認操作の記録は変わりません。

- 利用する場合は、施設が決めた監視サービスで ping 用 URL と警報の受取人・手段を設定し、config.json の health.heartbeat_url を権限を保ったまま直接編集してください。URL には患者名・施設名・件数・hostname を入れず、秘密として扱います。mcs settings では値を設定できません。未設定または null の環境では追加操作と外部送信はありません。この変更では mcs/core/bounded_http.py と mcs/core/mcs_config.py も変わるため、意味解析の候補指紋が変わります。fact_source=shadow/canonical の環境では、承認を更新するまで意味解析が止まり、再承認・再確認が要ります。

- 追加操作は不要です。診断は読み取り専用で、端末設定は変更しません。注意が表示された場合はシステム設定と運用担当者の方針を確認してください。Linuxでは対象外と表示します。

- シグナル評価の次回実行から自動で適用されます。既存のシグナルは通常の再評価で開閉が見直されます。運用中の閾値承認に新しいキーがなくても既定値で動きます。

- 追加操作は不要です。すでに配送結果不明として保持されている通知の内容は、この変更では遡って分類されません。

- 追加操作は不要です。延期された通知は次回以降の定期処理で送信されます。

- 追加操作は不要です。実行排他を失った実行の中断理由が、従来の「原因不明」から run_lock_lost（実行排他の喪失による中断）へ変わります。これは意図した要件の変更で、tests/ingest/test_run_check_lifecycle.py の期待値も同じ理由へ更新しています。触ったファイルは意味解析の候補指紋の対象モジュールに含まれないため、fact_source=shadow/canonical の環境でも再承認・再確認は不要です。

- 既定の fact_source=legacy では追加操作は不要です。意味解析の候補指紋が変わります。承認済み（fact_source=canonical）の環境では、承認を更新するまで意味解析が止まります。shadow では保存済みの結果と品質確認の合格記録が現行として再利用されなくなります。切替前に保存された患者コンテキストは、初回の再利用判定で入力一致を確認して引き続き使われます。

- 既定の fact_source=legacy では追加操作は不要です。意味解析の候補指紋が変わります。承認済み（fact_source=canonical）の環境では、承認を更新するまで意味解析が止まります。shadow では保存済みの結果と品質確認の合格記録が現行として再利用されなくなります。

- fact_source=legacyでは追加の操作は不要です。fact_source=shadowまたはcanonicalの環境では候補指紋が変わります。canonicalでは承認を更新するまで意味解析が止まります。shadowでは保存済みの結果と品質確認の合格記録が現行として再利用されないため、新しい候補で再確認してください。lane2のログでは extraction_share、extraction_floor、semantic_extraction_floor を確認できます。

- 追加操作は不要です。候補指紋（semantic_candidate._MODULES）の対象コードが変わるため、承認済み（fact_source=canonical）の環境では承認を更新するまでcanonicalの意味解析は止まります。shadow・canonicalでは候補指紋が評価方針に含まれるので、旧処理版の合格済み要約は採用されず、現行の評価で確認できるまで要約が出ません。旧処理版の合格証拠を維持する本変更の対象はfact_source=legacyの環境だけです。

- 追加操作は不要です。通知の設定や保存形式の移行もありません。flush結果には、まとめ配信の走査に要したページ数を示す batch_scan_pages が含まれることがあります。

- 追加操作は不要です。ジャーナル追記ごとの同期が強化され、1回の追記が数ミリ秒長くなります。更新前バックアップが大きくなると健康観測に警告（preupdate_backups_large）が出ます。adapters/ の変更は gateway と LINE WORKS アダプターの再起動で反映されます。

- 追加操作は不要です。受付は既存どおり計画の確認と人の承認が必要です。

- 追加操作は不要です。走査順だけが変わり、保管済み患者の処理は公平な巡回で継続します。

- 追加操作は不要です。意味解析の候補指紋が変わるため、承認済み（fact_source=canonical）の環境では承認を更新するまで意味解析が止まります。shadow では保存済みの結果と品質確認の合格記録が現行として再利用されなくなります。

- gateway の再起動で反映されます。追加の操作は不要です。

- 追加操作は不要です。1日全体・患者ごとの再処理上限と実行期限は従来の枠を共有し、上限値は変わりません。

- 追加操作は不要です。今後の意味解析から適用されます。すでに保存済みの0件の成果物も、次に参照されるときに同じ経路で1回だけ作り直しへ回ります。

- 追加操作は不要です。更新後に実行する意味解析から適用されます。指示文は成果物の処理指紋に入りますが、job の再投入を決める source_generation と execution_generation には入りません。そのためこの変更だけでは完了済み job は自動再投入されず、既存結果の一斉作り直しや追加推論も起きません。保留中・未処理の job、本文やスレッド入力の変更、明示的な再実行、別の解釈世代変更で再び走る場合は、保存済み結果を再利用せず新しい指示文で作り直します。候補の内容は処理指紋・入力世代・候補指紋に入らないため、構造化抽出の作り直しで意味解析は連鎖しません。semantic_scaffold.py は候補指紋の対象です。承認済み（fact_source=canonical）の環境では承認更新まで意味解析が止まり、shadow では保存済み結果と品質確認の合格記録を現行として再利用しません。

- 追加操作は不要です。意味解析の候補指紋が変わります。fact_source=canonical（承認済み）の環境では承認を更新するまで意味解析が止まります。fact_source=shadow では保存済みの結果と品質確認の合格記録が現行として再利用されなくなります。

- 既定のfact_source=legacyでは追加操作は不要です。既存の要約は再生成されません。fact_source=shadowまたはcanonicalの環境では候補指紋が変わります。canonicalでは承認を更新するまで意味解析が止まります。shadowでは保存済みの結果と品質確認の合格記録が現行として再利用されないため、新しい候補で再確認してください。出力過長になった対象は従来どおり監査で要確認になり、自動公開されません。

- 追加操作は不要です。壊れた時刻を持つpartは自動では再送されず、記録を修復するまで保留されます。

- 追加操作は不要です。検証待ちの写しは同時1本だけ残り、台帳1本分までの空きを使い、作成から1日を過ぎると破棄されます。大きな台帳では実測用のdata/ledger-backup-performance.jsonが1つ増えます。検証待ちの写しは公開済みバックアップとして扱われません。公開する前は日次・更新前・操作前・homecare記録の各経路で、一時ファイルにSQLiteの作業ファイルが残っていないことを確認します。従来の保持件数、検証強度、保存権限は変わりません。

- Hermes gatewayとworker、standaloneの常駐処理の再起動で適用され、朝の合流・単独の日次サマリーの抑止・静かな朝の省略は更新直後から既定で有効です。日次サマリー内の重複項目を省略しない場合はdaily_digest.compact_with_periodic=false、静かな朝も送る場合はdaily_digest.skip_when_quiet=false、朝スロットへ要対応を載せない場合はperiodic_summary.morning_brief=false、日次サマリーと朝ブリーフの両方を送る場合はperiodic_summary.morning_brief_suppress_digest=falseを設定してください。

### 技術詳細

<details>
<summary>技術詳細・根拠を表示</summary>

#### SDCテレメトリで停止中の状態が不明になり、異常な時刻の行で報告全体が欠ける問題を修正

- 以前は、SDCの状態がsuspended・revoked・pendingのとき、services[].stateが常にunknownになっていました。
- 以前は、ログの時刻が1e308のような巨大な有限値だとミリ秒への換算で例外になり、その回のテレメトリが丸ごと送られませんでした。
- Pythonの版によって深い入れ子のJSONで起きるRecursionErrorも、壊れた入力として扱い、その項目だけを欠けさせます。
- 合成テストはtests/adapters/sdc/test_sdc_telemetry.pyに残しています。
- 根拠: #887、adapters/sdc/telemetry.py、tests/adapters/sdc/test_sdc_telemetry.py

#### 観測が30秒を超えると全部が未取得になる問題を、節ごとの分解で修正

- 重い節（抽出の残り件数・監査の履歴・Jev効果・直近の実行集計）はそれぞれ独自の時間上限を持ち、軽い節（件数・進捗・キュー・中断の記録）は先に確定させます。上限を超えた節は値を出さず、observation.unavailable_components に列挙されます。observation.status は一部が欠けたとき partial です。
- 残り時間が節の上限に満たない場合はその節を試しません。燃やしてから失敗すると後ろの節の時間を食うだけだからです。組み立て用に3秒を予約し、全体の締切が途中で来ても、読み終わった節を保ったまま組み立てを完了します。
- 節は実測の価値順（queue→監査→extract_recent→直近集計→Jev→残り件数）に並べ、本番で完了できる節（実測: queue約1〜2秒・監査約6秒・extract_recent約6.4秒）が先に時間を使います。残り件数の全件走査は本番で約17秒かかり30秒の予算に収まらないため最後に回し、多くの場合は試されず未取得になります。
- 残り件数の代わりの軽い証拠について: drainや実行の記録に残っている件数の永続的な記録は存在しないことを確認しました（left_estimateはプロセス内の一時的なメモで、実行結果のleft値は台帳に保存されず標準出力に流れるだけです）。新しい計算や記録を足すことはしないという制約の内側では、存在の確認（真偽、部分件数ではない）が示せる唯一の形です。残り件数そのものを返すには式索引または列の保存が必要で、その下書きは別途用意してあります。
- 本番台帳での計測（新しい接続で3回）: 25.7秒・27.6秒・26.1秒で、いずれも30秒以内に部分観測が返りました。キューと進捗と件数は毎回そろい、extract_recentは3回中2回取得でき、残り件数の節は未取得ながら backlog_present=true の証拠が乗りました。監査の履歴（実測約6秒と上限が近い）と直近集計（約14秒）・Jev効果（約16秒）は現状の本番では未取得になります。これらを返すには台帳の読み方そのものの改善（式索引・列化）が必要です。
- 根拠: #894

#### 抽出待ちの患者が続いても、同じ周回で次の処理対象を探せるように修正

- 活動順と公平巡回の比率（3対1）、時間制限、保留・品質条件、推論予算は維持します。
- 同じ周回で再訪した患者の走査位置をまとめて保存し、拡大した探索範囲に合わせて走査数と待機理由の記録上限を更新します。
- 根拠: mcs/patients/patient_context_refresh_selection.py、mcs/patients/patient_context_schedule.py、mcs/llm/cloud_backlog_codes.py、tests/patients/test_context_scan_integration.py

#### 混雑時のLLM呼出しが短すぎる待ち時間で切れて処理回数を消費する問題を修正

- 待ち時間の下限は、プロンプトの処理（50 tok/秒）と生成（7 tok/秒）の所要時間から計算します。係数は本番記録の実測（生成は混雑時8〜13 tok/秒・中央値12.8・10パーセンタイル7.0、プロンプト処理は10パーセンタイル55.1 tok/秒）から、もっとも遅い観測に合わせて選んでいます。上限900秒で、止まった生成の検出とターン解放を遅らせすぎないようにしています。呼出し側の締切はこれとは別にそのまま効きます。
- 経路ごとのmax_tokens: 形式probe 20、書き出し既定1400（mcs/llm/transport/local_llm.py MAX_TOKENS）、semantic facts 4096・semantic summary 2048・長文上界8192（mcs/semantic/semantic_transport.py）。これらの値は変更していません。
- 混雑の判定は推測ではなく観測です。失敗した呼出しの間に/slotsでほかのスロットが処理中だった場合だけ混雑由来と記録し、静かなときのタイムアウトはこれまでどおり回数に数えます。許可台帳の記録もtransportとtransport_congestedに分かれます。
- 混雑由来のタイムアウトは、本文ごとに5回までは再試行回数（上限5の永久停止へ進む計数）を増やしません。6回目以降は通常どおり数え、課金された行にも消化済みの回数を引き継ぐため、ずっと混雑している系でも通常と同じ永久停止へたどり着きます。途中に混雑でない失敗が挟まっても回数はリセットされません。
- 形式probeは、すべてのスロットが処理中なら新たな負荷を足さずに先送りします（probeは呼出し回数を消費しない既存の経路）。空いているスロットがあれば小さなprobeは混雑を悪化させないためそのまま実行します。ただし5分先送りが続いたら飢餓を防ぐため混雑を待たずに実行し、実行のたびに先送り時計はリセットされます。許可（admission）で制御される経路では、許可自体が負荷を制限しているため先送りしません。
- 合成テストはtests/llm/test_llm_congestion.py（混雑あり/なし・飢餓上限・wire下限）とtests/extract/llm/test_extract_congestion_exemption.py（豁免・静かな課金・上限後の課金）に残しています。
- 意味解析（semantic_drain）の再試行も同じ扱いです。判定は書き出しと意味解析が同じ関数（mcs/llm/transport/llm_retry.py の congestion_exemption）を呼ぶ1つだけの仕組みで、回数の上限・再試行間隔も共通です。回数の保管場所は、fetch_jobs の payload は世代フェンスの照合対象で書き換えるとワーカートークンが無効化され、列の追加は schema 変更になるため、いずれも使えず artifacts の記録行になりました。入力が再シードされると世代が変わるため回数は自然にリセットされます。
- 意味解析側の記録行は artifacts の semantic_llm_congestion です。入力（job の世代）ごとに高々1行だけが生きる折りたたみ書き込みで、件数は本文ごと5回までの豁免と同じ上限に従うため無限には溜まりません。読み書きは extract の error row と同じ形の関数（mcs/llm/transport/llm_retry.py の exemption_count_select と record_exemption）を両側から呼びます。この行は指紋・reprocess の対象選び・公開・readiness のいずれからも読まれません（grep で確認しテストで固定）。
- 証拠の対応付けは、job の処理中に failure-write 世代が進み、かつ最後の失敗が混雑を観測した transport 失敗である場合に限ります。成功でリセットされる最新勝ちの記録なので、静かな失敗のあとに混雑の失敗が続いた job では豁免が効きすぎる方向には働きません（効かない方向には稀に働き得ますが、その場合はこれまでどおり回数を数えるだけです）。
- 添削OCR（mcs/extract/attachment_ocr.py の3600秒再試行）にはこの豁免を適用していません。あの再試行は yomitoku の本地処理の失敗に対するもので、LLM の transport を一切経由しないため、混雑の観測証拠は原理的に存在し得ないからです（実装しない判断の根拠として記録します）。
- 根拠: #896、mcs/llm/transport/local_llm.py、mcs/extract/llm/extract_llm_errors.py、mcs/extract/llm/extract_llm_runner.py、mcs/extract/llm/extract_llm_provider.py、tests/llm/test_llm_congestion.py、tests/extract/llm/test_extract_congestion_exemption.py、mcs/llm/transport/llm_retry.py、mcs/semantic/semantic_drain_accounting.py、mcs/semantic/semantic_drain.py、mcs/semantic/semantic_transport.py、tests/semantic/test_semantic_congestion_exemption.py

#### 抽出の待ち判定を索引に載せ、probe と観測の extract_recent・版の確認を速くした

- idx_artifacts_extract_recent は kind='extract_llm' に絞った部分索引で (kind, artifact_id) の順を持ちます。新しい順に200件を読む集計が、全件を並べ替える代わりに索引の末尾からそのまま読めます。本番台帳の複製での実測: 5.44秒→0.02秒。最初に試した (artifact_id) だけの形は rowid と重複するため planner に使われず、複合の形が必要だったことを EXPLAIN で確かめました。
- idx_artifacts_extract_probe は kind='extract_llm' に絞った部分索引で、message_id と判定に使う式（extract_version・hash・error・invalidated・inference版の型と値・meta/contentのjson_valid・contentの型・project_id・kind）を載せた広いカバリング索引です。述語側の leaf を json_or_null のwrapped 形に揃え（json_valid のガードの内側では透明で意味は不変）、SQLite が式を索引と一致させることで、メッセージごとの残り判定が行を読まず索引だけで答えられます。本番台帳の複製での実測: missing arm は10.1秒→0.22秒で件数は完全一致（n=7099）。EXPLAIN は SEARCH a USING COVERING INDEX を示し、計画と式の形はテストで固定しています。a.kind の参照が covering を破ることを二分探索で特定し、定数列として kind を索引の末尾に足しています。narrow な版だけの索引は planner がそちらを選んでしまうため置き換えました。
- 索引はいずれも additive で、schema 版は13のままです。downgrade（古いコードに戻す）の確認として、user_version が変わらず artifacts の列構成が不変で、追加物が index だけであることを固定するテストを入れました。構築時間の実測（2.3GBの本番複製・コールド）: extract_recent用が約35秒・probe索引が約39秒で、サービス停止中の更新時に一度だけかかります。容量は 0.7MB・2.9MB と小さく、8GBの空きに対して問題になりません。
- 残り件数の全件集計（extract_llm_left）について、正直な限界: wide 索引だけでは速くなりませんでした（実測13.6秒、索引なしの12.3秒と同じ）。腕ごとの計測で、支配的なのは thin アーム（単独で15.1秒）と qc 判定です。thin は本文の臨床項目数を数えるカスタム関数を行の content に適用する構造で、索引では行の読み出しを省けません。settled なメッセージは残り判定のたびにこの評価を通るため、missing arm が速くなっても全体は変わりませんでした。根本の直しは書込み時に品質判定を非正規化する設計（抽出の書き込み経路そのものの変更）で、#898 に設計の課題として記し所有者の判断に回します。直近集計・監査・Jev効果も行の内容そのものを読む構造で、引き続き未取得（timeout）と明示されます。
- 選択（extract の lane 選択）と readiness の probe も同じ述語を使うため、missing arm の covering はそちらにも効きます。probe が1メッセージ・候補少数に絞られる経路では行を読まずに答えられます。
- 検証: 本番台帳の複製で件数の一致（索引の有無で同じ件数）と計画を確認し、合成の fixture テスト4件（索引の存在・COVERING利用・並べ替えのtemp b-tree解消・downgrade時のadditive性）が pass しています。
- 根拠: #898

#### 更新の適用中に台帳の索引を先に作り、常駐処理の再開後に書き込みが止まらないようにした

- post-merge の段の順序は services → ledger_prepare → restart → postcheck になりました。ledger_prepare 段は、台帳が存在する場合だけ postcheck と同じ stat ゲート（zero-byte でないこと・live 互換）を通してから write-mode で開き、失敗時は postcheck の失敗と同じ既存の復旧経路で中断し、サービスを再開しません。台帳がまだ無い新規導入や合成環境では、作る索引がないため何もせずファイルも作りません。台帳が無いことを失敗とするかは postcheck の判定に委ねます。段は journal に記録され、所要時間（秒）も applying に残ります。本番の初回は約39秒の見込みです（2.3GB の複製での実測。idx_artifacts_extract_probe の構築）。
- 中断後の再開では post-merge 子が最初から再実行されますが、スキーマ初期化は CREATE INDEX IF NOT EXISTS のため二重に走っても無害です。合成テストで、段の順序（open が restart より前）・ゲート不一致や open 失敗で restart に進まないこと・再実行の冪等性を固定しています。
- write-mode の Ledger open は snapshot_readonly ゲートの関数単位 whitelist に、postcheck と同じ仕組みで登録しています。
- 根拠: #898

#### エージェント向け文書の整理と検査の追加（実行時の挙動は変わりません）

- scripts/run_tests.sh は、data/ledger.db のある稼働中の checkout では MCS_ALLOW_LIVE_CHECKOUT_TESTS=1 なしに止まります。worktree と CI には影響しません。
- ci/gates.py に repo_layout（追跡するフォルダの配置）、docstring_summary（mcs/**/*.py のモジュール docstring の先頭は終わった1文・120字以内）、no_eval_import（定期処理と実行時のコードから extract/eval・semantic/eval を import しない）を足しました。
- mcs の5モジュール（homecare_links・homecare_mcs_context・remote_access_setup・release_auto_services・semantic_facts_prompt_eval）の docstring の先頭を1文の要約にしました。README と開発者向けの生成表に出る要約が変わります。実行時の指紋に入るファイルは変えていません。
- 使われなくなった計画・作業記録とコードの言い換えの文書を削除し、AGENTS.md を全エージェント共通の規約に、CLAUDE.md を @AGENTS.md と Claude Code の補足だけにしました。
- 文書とコードの食い違いは、現在のコードを正として文書側で直しました。
- 根拠: #906、ci/gates.py、scripts/run_tests.sh、AGENTS.md、CLAUDE.md

#### 暗号化backupのSHA控えを運用通知へ送る

- backup CLIは通知先へ直接送信せず、保存ごとの控えだけをfsync済みのbackup_receipt_noticesへ残します。この控えを残せない場合はbackupを成功として記録しません。通知処理が既存のoutboxへ冪等に登録し、既存の再試行と復元後の配送制御に従います。
- verify --sha256には通知本文のSHA-256を写して使えますが、通知先を正式な独立保管先として承認したかどうかは別途確認します。
- 同じSHAのbackup receipt通知が同日に重複したときは確認だけでよい運用通知として日次まとめの対象です。重複分は送信を省略し、outboxにsuppressed行として残ります。SHAが違う保存は別の復旧証拠なので同日でも個別に送ります。
- backup receiptの同日判定は通知outboxへの登録日ではなくreceiptの作成日時で行い、復元後の配送保留が残る間は復元DBに残った控えを承認なしに再送しません。
- 壊れた控えファイルは送信せずその場に残しますが、1回の通知処理で読む有効な控えの上限を消費しません。
- 根拠: #811、mcs/notify/backup_receipt_notice.py、mcs/ops/mcs_backup.py、mcs/notify/notify_flush.py、mcs/notify/notify_ops_aggregation.py、mcs/notify/notify_system_text.py、tests/notify/test_backup_receipt_notice.py、docs/guides/BACKUP.md、mcs/notify/notify_sender.py、tests/ops/test_backup_evidence_ownership.py

#### 暗号化バックアップをクラウド保存と添付本体つき世代復元に対応

- 送信対象は暗号化済みの.mcsbだけで、平文DB、平文添付、患者情報を含む未暗号化メタデータ、復号鍵は送りません。format v3の平文outer headerには患者件数、最終時刻、添付識別子・hash・パス、member manifestを置かず、それらは暗号化されたinner manifestに入ります。
- アップロードはoffsiteで確定したreceipt SHAに束縛し、送信後にsize、SHA-256 checksum、Object Lock保持期限とCOMPLIANCE modeをHEADで確認します。GOVERNANCEやmode不明は書き換え不可世代として数えず、失敗はローカル保存成功とは独立に記録します。
- format v3はstateがdownloadedで現行のdata/attachments配下にあり、bytesとSHA-256が一致する添付本体を含めます。上限超過、形やhashの不一致、コピー中の変化ではバックアップを失敗させます。data/homecare_filesは現行コードに実装がないため未対応としてmanifestに記録します。
- statusと健康監視は同一Mac、外付けSSD、クラウドごとの最新日時、世代数、書き換え不可世代数を返します。generation_retentionを明示しない限り世代不足を判定しません。proofの無い外付けSSDファイルは世代に数えず、証拠不明やscan失敗は正常扱いしません。
- 定期復元訓練はsourceをcloudと明示した場合、read専用資格情報で取得したbundleが独立receiptと一致するときだけ復号・検査・隔離配置します。independent escrow drillの期限超過は鍵の値を含めず健康監視の理由に出ます。
- max_rpo_secondsを超えた世代の復元は、対象bundleと独立receiptを指定し、失われる範囲の構造化プレビューを確認して--confirm-humanと理由を付けた場合だけ許可されます。プレビューだけではdestinationを作らず、理由本文ではなくSHA-256を記録します。
- 復元採用のplan、approve、初回resumeはledgerだけでなく、grouped bundleのhomecareのhash・inventoryと添付全件のhash・sizeをbundle_members.jsonへ束縛します。認証memberに無いhomecareや添付、attachments中間symlink、配置後の改ざんや欠落はfail closedです。採用後の正当なlive DB書込みと添付のprune欠落は許し、存在する添付はhash・sizeを照合します。homecareはinode/deviceで束縛して削除・置換を拒否します。
- backup_state.jsonとdrillの運用記録は読取り上限内に保つため、添付を含むmember一覧やmemberごとのSHAを複写しません。世代・クラウドHEADの証拠は1件ずつ generation_receipts/ と cloud_objects/ の小さなJSONに分けて保存し、member証拠は暗号化bundleと復元・訓練先のbundle_members.jsonが持ちます。期限切れ世代の復元記録は厳密な境界形状だけを採用計画へ通し、member証拠導入前に承認されたv1復元先はmembers_sha256が無い旧形状としてだけ互換判定します。
- generation_receipts/ や cloud_objects/ の過去の証拠1件が壊れていても、新しい保存やクラウド送信の成功記録は停止しません。壊れた証拠は隠さず、generation_retention の有無にかかわらず健康監視で backup_generation_evidence_invalid を返し、世代数・間引きは証拠を読めない状態として fail closed になります。証拠件数だけを理由に世代集計を失敗させる固定件数上限は設けません。
- 外付けSSDの自動間引きは既定で無効です。有効化した場合も世代順は書き換え可能なmtimeではなく検証済みreceiptのcreated_atで決め、最新receiptを残し、全対象世代の検証記録と現在hashが揃わなければ削除しません。クラウド側はMCSから削除せず、Object Lockと事業者側ライフサイクルに任せます。
- 根拠: #809、#810、#812、#816、#805、mcs/ops/mcs_backup.py、mcs/ops/mcs_restore.py、mcs/ops/backup/cloud_s3.py、mcs/ops/backup/attachment_payloads.py、mcs/ops/backup/retention_prune.py、mcs/ingest/health_report.py、docs/guides/BACKUP.md、docs/guides/BCP.md、SECURITY.md

#### 使われていないクラウド契約の内部関数を削除

- 削除前にリポジトリ全体の参照を確認し、定義以外の呼出しがないことを確かめました。
- 実際の送信契約は、実行単位が固定する既存のroute_contractとresolve_contractを使い続けます。
- 利用者向けの設定や保存形式は変更していません。
- 根拠: mcs/llm/cloud_profile_contract.py、tests/semantic/test_semantic_cloud.py

#### Discordで角括弧を含むURLが壊れる問題を修正

- URLの検出では角括弧を終端として扱わず、IPv6のホストや配列クエリを含むURLを切りません。
- Discordカードの表示と操作結果の短文で同じ変換定義を使い、2か所の写しがずれないようにしました。
- 角括弧をURLの外で使うマスクリンクや装飾の扱いは変えていません。
- 根拠: adapters/common/text.py、mcs/notify/presentation/discord_escape.py、mcs/notify/presentation/present_discord.py、tests/adapters/common/test_card_buttons_render.py、tests/notify/test_present_transports.py

#### 対応待ち受信箱とMCS外対応の記録を追加する

- 受信箱の並びは、緊急、自分や事業所宛、期限切れ、本日期限、即時シグナル、通常シグナル、処方期間、Loop候補の順です。種類ごとの件数は絞り込みに関係なく、現在の範囲の未完了件数を返します。
- MCSの外で対応済みの記録は external_handling_v1 として保存し、シグナルを却下したことにはしません。シグナルは表示した版、タスクは表示した revision を確かめてから記録し、変わっていた場合は拒否します。
- 記録された対象だけが受信箱から外れ、シグナルの検出評価や不要だった件数の集計には混入しません。対象が新しい版へ変わった場合は、改めて対応待ちとして表示されます。
- 患者一覧の自分の担当は職員セッションがある利用者だけに表示し、URLに担当者IDを書いても本人のセッションなしでは使えません。絞り込みと並び順はページめくりのカーソルに結び付き、同じ条件の続きだけを読みます。
- 常駐画面の操作は、一覧に表示したシグナル版・依頼revision・Loop候補を操作対象として送ります。表示後に対象が更新・再開・無効化されていた場合はプレビューまたは確定を拒否し、再読み込みして確認を求めます。対応できない種類の行にはMCS外対応の操作を表示しません。
- 再オープンした対応待ち項目では、前の世代に付けた確認・担当・まとめの操作済み表示を引きずりません。職員は新しい内容を確かめて、同じ操作をもう一度記録できます。
- 日次サマリーに出る採用確認のLoop候補も同じ対応記録で外れます。受信箱と日次サマリーで件数がずれないよう、どちらも同じ外部対応の記録を読みます。
- 根拠: #524、#526、mcs/views/followup_items.py、mcs/views/local_chat_view.py、mcs/notify/notify_digest.py、mcs/notify/notify_action_tokens.py、mcs/notify/notify_card_renders.py、mcs/notify/notify_actions.py、mcs/ops/commands/operation_contract.py、mcs/ops/commands/mcs_operations.py、tests/views/test_local_chat.py、adapters/common/forms.py、adapters/common/envelopes.py、adapters/common/text.py、adapters/common/human_commands.py、mcs/core/ledger_table_ddl.py、mcs/core/ledger_migrations.py、mcs/ops/local_chat/local_chat_requests.py、mcs/ops/commands/request_loops.py、mcs/views/followup_queue.py、tests/ops/test_mcs_operations.py

#### homecare台帳を暗号化外部バックアップに含める

- 新しいformat v2は、ledger.dbとhomecare.dbを認証済みmanifestの順に連結したgroup payloadです。generationは同じ日付のローカル日次backupを組にしたことを示す運用上の情報で、2つのDBをまたぐ単一のSQLite取引ではありません。
- verify・drill・restoreでは、各memberのSHA-256とサイズに加え、ledgerの既存inventory、homecareのintegrity_check・foreign_key_check・適用済みmigrationの連番とhash・固定対象テーブル件数を照合します。
- 復元ではrestore.jsonと同意待ちマーカーをDB配置より先に残す従来の境界を保ち、v2ではhomecare.dbとmember証拠のbundle_members.jsonも新規ディレクトリに配置します。restore.json自体の既存形式は変えません。
- homecare利用の証拠があるのに同じ日付のpairがない場合や、明示したhomecare backupの日付がledgerと違う場合はbackup_homecare_pair_requiredまたはbackup_homecare_generation_mismatchで失敗します。定期実行のstate/dataディレクトリにlive homecare.dbがある場合も利用の証拠として扱い、日付名を持たない固定snapshotではledgerだけのbackupを作りません。
- 暗号化外部backupには認証情報、config、data/homecare_files/を含めません。添付本体はformat v3で検証できるものだけを含め、クラウド送信はpolicyで明示した場合だけ行います。
- 根拠: #454、mcs/ops/mcs_backup.py、mcs/ops/backup/backup_evidence.py、mcs/ops/backup/held_restore.py、docs/guides/BACKUP.md、tests/ops/test_mcs_backup_homecare.py

#### 在宅台帳の画面の語を「ユニット」「服用開始日」に統一する

- 施設・入居・巡回の画面文言と画面テストを「ユニット」に統一します。facility_units や unit_id などの物理名は変更しません。
- 処方入力の薬剤行の表示を「服用開始日」「服用終了日」に変え、処方の表の結合列も「服用期間」にそろえます。started_on・ended_on の列名は変更しません。
- 在宅台帳の設計文書と完全合成の fixture を、服用開始日から数える所有者決定に合わせます。実処方・実施設の例は使いません。
- 根拠: #558、#560、#621、mcs/views/local_chat/homecare.js、mcs/views/local_chat/pharmacy.js、tests/views/local_chat_dom_checks.js、tests/fixtures/v150_homecare/v150_homecare_generator.py、tests/homecare/test_v150_synthetic_fixtures.py

#### 暗号化外部バックアップのpolicyをsetupで対話作成

- policyは新しい0600の私有JSONとして保存し、scheduled:trueを明示します。
- config.json.backupには従来の契約どおりsnapshotまたはsnapshot_dir、schedule、verify_interval_s、drill_interval_sを保存します。homecare台帳がある環境で固定snapshotを選んだ場合は、同日ペアを証明できない定期実行がfail-closedになります。
- 鍵生成を選んだ場合だけ既存のkeygenが対話端末へ鍵を表示し、紙への控えとescrow訓練を案内します。
- 根拠: mcs/ops/setup/backup_setup.py、mcs/ops/mcs_setup.py、docs/guides/BACKUP.md

#### 常駐画面の行と絞り込みの背景色を正しく表示する

- 見た目の配色だけの修正で、操作・保存・通知の条件は変わりません。
- 根拠: #798、mcs/views/local_chat/style.css、tests/views/test_local_chat.py

#### ローカル画面の対応待ち・範囲・世代確認を使いやすくする

- 世代の確認 api/generation は generation_id と generated_at だけを返し、患者情報を含みません。ETag に対応し、世代が同じときは 304 を返します。
- 範囲の切り替えは画面の移動に合わせてアドレスのハッシュへ残し、ブラウザの保存領域には書きません。範囲外の項目は件数に含めない旨を画面に表示します。
- 対応待ちの行を押すと api/item?id=項目ID を読み、根拠の投稿・依頼の題名/担当/期限と、見つかっていない記録を右の詳細に出します。読めないときは行にある情報だけの詳細に戻ります。
- 対応待ちの行は api/hc/mcs-context から、確定したMCS対応付けに基づく施設・ユニット・居室をその場で読んで表示します。この読取りは表示用で、MCS側へ台帳情報を保存しません。場所がない患者は個人宅として扱い、施設側の場所が未登録ならその旨を表示します。
- MCS に参加していない患者は api/hc/patients?link=unlinked で読めます。患者台帳の開始画面には最大20件を表示し、行から患者を開けます。
- 世代の確認は画面が見えている間だけ行います。入力途中の項目がある間は自動で読み直さず、入力が終わったあとの確認で読み直します。
- 対応待ちの行と詳細は共通部品化し、操作は一覧と同じ許可された操作だけを出します。根拠本文や投稿が未取得・未特定のときは、その旨を表示します。
- 根拠: #586、#587、#598、mcs/ops/mcs_local_chat.py、mcs/views/local_chat/app.js、mcs/views/local_chat/homecare.js、mcs/views/local_chat/ui_kit.js、tests/views/test_local_chat.py、tests/views/local_chat_dom_checks.js、#529、mcs/homecare/core/homecare_api.py、tests/homecare/test_homecare.py、mcs/views/followup_items.py、tests/views/test_followup_items.py、mcs/homecare/core/homecare_mcs_context.py、tests/homecare/test_homecare_links.py

#### Mac停止を外部死活監視で検知できるようにする

- 送信は設定した1 URLへの本文なし GET で、no-proxy・no-redirect・短い timeout の既存 bounded HTTP 経路を使います。
- 送信失敗は収集を止めず、URL を含めない固定理由として health.json の heartbeat_failed に残ります。
- URL 検証では通常の外部送信を https に限定し、http は loopback のみ許可します。
- URL は秘密として扱い、設定変更 receipt に残る mcs settings では値を設定できないようにしました。
- 中央監視の正式受入後に寄せられるよう、送信先の解釈を health_heartbeat へ集約し、SDC 診断でも固定分類だけを使えるようにしました。
- 根拠: #813、mcs/core/runtime/health_heartbeat.py、mcs/ingest/run_check.py、docs/guides/BCP.md、docs/specs/lifecycle-spec.md

#### 端末のFileVaultと電源設定を診断で要確認にする

- 確認できないコマンド出力を正常扱いしません。
- 診断結果はFileVaultやpmsetの生出力・設定値を共有用診断へ転記しません。
- 根拠: mcs/ops/diagnostics/environment_diagnostics.py、mcs/ops/setup/setup_doctor.py、docs/guides/EASY_SETUP.md

#### 投稿集中を患者ごとの平常と比べ、いつもの投稿の途絶えを知らせる

- 投稿集中は固定の下限を残しつつ、直前28日間の同時間換算の頻度の3倍と比較します。平常の投稿が少ない患者では従来の固定下限が効き、多い患者では患者ごとの基準が効きます。
- 沈黙は直前28日間に一定以上の投稿がある患者だけを対象にし、少なくとも2日間かつ平常の平均間隔の2倍以上、投稿がない場合に出します。
- 沈黙の文脈には fetch_state=complete と observed_zero=true を持たせ、取得できていない状態と観測済みの0件を区別します。
- 根拠: #527、#528、mcs/signals/signal_detectors.py、mcs/signals/signal_policy.py、mcs/signals/mcs_signals.py、mcs/signals/signal_store.py、tests/signals/test_mcs_signals.py

#### 患者集計の読取り確認で元の障害理由が隠れる問題を修正

- 確認の途中でSQLiteがsavepointを消した場合は、後始末の失敗を抑えて元の例外を保ちます。
- 読取りの途中に書込みが起きた場合は、これまでどおり確認を現行の証拠として使いません。
- 患者集計の内容、生成条件、保存形式は変更していません。
- 根拠: mcs/patients/rollup_coverage.py、mcs/core/patient_read_scope.py、tests/patients/test_rollup_completion_witness.py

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

#### 薬剤別名の復旧要エラーと実行排他の喪失を正しく記録するように修正

- 薬剤別名の切替で設定の検証や復旧用の書き戻しができなかった失敗は、AliasRecoveryRequired として伝播し、定期処理のコマンド実行は drug_alias_recovery_required を記録して止めます。commit 結果が不明な場合と同じく、トランザクションが残るときは伝播を保ちます。
- 復旧用の書き戻し自体に失敗した場合は設定の状態が確定できないため、従来の個別エラー（alias_switch_failed）ではなく復旧が必要なエラーに変わります。復旧用の控え（journal）は残り、既存の rollback コマンドで復旧できます。
- 実行排他が失われた実行のうち、更新処理が絡まない場合は証拠ファイルにだけ run_lock_lost を記録し、データベースには書きません。次の実行が中断理由を分類するとき、更新による中断の直後・終了記録の確認の前に読みます。古い形式の証拠ファイル（キーが無いもの）はこれまでどおり読めます。
- 添付OCRの段（local/ocr）で例外が起きたとき、例外の種類名だけを result の stage_error_types に残します。状態ファイルの読み手が未知のキーを拒むため、状態ファイルにはこのキーを書きません。
- 合成テストは tests/medications/test_drug_alias.py、tests/medications/test_drug_alias_recovery_status.py、tests/ingest/test_run_interrupt.py、tests/ingest/test_run_check_lifecycle.py、tests/ops/test_mcs_ocr_entry.py、tests/ops/test_ocr_independent_drain.py に残しています。
- 根拠: mcs/medications/drug_alias.py、mcs/ops/commands/mcs_requests.py、mcs/ingest/command_drain.py、mcs/ingest/run_interrupt.py、mcs/ingest/run_check.py、mcs/core/runtime/health_policy.py、mcs/ingest/health_alert_text.py、mcs/ops/mcs_ocr.py、tests/medications/test_drug_alias.py、tests/medications/test_drug_alias_recovery_status.py、tests/ingest/test_run_interrupt.py、tests/ingest/test_run_check_lifecycle.py、tests/ops/test_mcs_ocr_entry.py、tests/ops/test_ocr_independent_drain.py

#### クラウド方式の切替だけで患者コンテキストを作り直さないように修正

- クラウド方式の切替自体は入力変更として扱いません。プロバイダー・モデル・effort・profile の変更は従来どおり作り直しです。
- ローカルで作られた概況をクラウド有効化後に再利用しても、クラウド品質確認を後付けで要求しません。
- クラウドで作られた概況に未解決の品質失敗がある場合、その失敗記録を残したまま、クラウド停止後はローカル経路で新しい概況を作り直して品質確認します。失敗したクラウド概況は公開しません。
- 患者ごとの見積りでは、再利用判定に使う現在のクラウド契約を資格情報を読まずに解決します。
- 処理中のスキャンは従来どおり生成元の経路に固定し、完了済みスキャンだけを入力証拠として再利用します。
- 根拠: mcs/llm/cloud_inference.py、mcs/patients/patient_context_refresh_sources.py、mcs/patients/patient_context_quality_controller.py、mcs/patients/patient_context_refresh_readiness.py、mcs/patients/patient_context_refresh_selection.py、mcs/patients/patient_context_refresh_work.py、mcs/patients/patient_context_refresh_save.py、mcs/patients/patient_context_refresh_unit.py、mcs/patients/patient_context_refresh.py、mcs/patients/patient_context_progress.py

#### 患者コンテキストの新しい原文優先と繰り返し失敗の保留

- 走査対象の並び全体や scan_source_sig は変えず、lane B が同じ順位から選ぶ候補だけを新しい投稿順にします。添付OCRは親投稿のid、カルテ要約は最後です。
- 失敗回数 attempts と backoff は従来どおりです。同じ固定理由コードが連続した回数だけを別に数え、5回目で保留します。理由が変われば連続回数は1に戻ります。
- RETRY_GENERATION は据え置きです。コードやモデルの更新で再開できる既存の仕組みは変わりません。
- 根拠: mcs/patients/patient_context_refresh_work.py、mcs/patients/patient_context_refresh_save.py、mcs/patients/patient_context_refresh_readiness.py

#### lane2の抽出がsemanticに埋もれる停滞を修正

- 抽出turnとcarry処理をlane2の抽出時間として計ります。lane時間に対する割合が半分に届かず、選択可能な抽出がある間は、次のsemantic passを開始しません。開幕のJev-only semantic passも同じ境界で遅らせます。
- 新着と対話の優先は変えません。recent windowに選択可能な抽出がある間は新着優先を保ち、窓が空のときだけ通常のbackfillへ進みます。
- lane3、RT枠、患者コンテキストscanの上限、admission、lease、品質検査は変更していません。患者コンテキストの作成経路と上限も同じです。
- LLM circuitが開いている間、またはdiskが不足している間は抽出を進められないため、その間はsemanticをこの床で止めません。
- 状態はプロセス内のmonotonicな移動窓だけに保持し、DBや共有ファイルへは書き込みません。観測用にlane2のpass logへ3項目を追加しました。
- 根拠: mcs/extract/llm/extract_llm_resident.py、tests/extract/llm/test_resident_lane_fairness.py、tests/extract/llm/test_lane_slot_and_lock.py

#### 深掘り実行で派生処理の省略が効かない問題を修正

- 入力指紋は台帳全体を見るため、背景ワーカーの書込みと深掘り実行の書込みを区別できませんでした。深掘り実行は、自分のSQLite接続にだけ効く一時的なトリガで入力表への実際の書込みを記録し、その書込みがあったときだけ派生処理を実行します。
- ロールバックされた書込みは入力が残らないため、派生処理の起動理由にしません。
- 根拠: mcs/ingest/derive_inputs.py、mcs/ingest/run_check.py、#878

#### 処理版だけが変わった意味解析の合格済み結果を患者コンテキストで維持

- 入力の世代と処理の世代を分け、既存のfingerprintの作り方は変えていません。成果物は削除せず、schema移行もありません。
- 同じ処理版の中では最新の監査結果が従来どおり勝ちます。別の処理版の否定監査・未完了は、その処理版を採用しないだけで旧い処理版の合格証拠を隠しません。同じ要約成果物への否定監査は処理版をまたいで旧い合格を失効させます。
- 新しい処理版の合格結果は引き続き再処理で作られ、確認できた時点で旧処理版に優先します。
- 証拠文書（facts）は処理版だけが変わった場合に作り直されないため、証拠連鎖の照合はfingerprintのみで行い、監査・投影は従来どおり処理版（fingerprint+policy）で照合します。
- readinessのcanonical判定は送信ゲートと同じ世代ごとの投影照合に統一し、患者ごとの監査行の走査は新しい100行に上限を設けました（本番の最大は1メッセージ49行）。
- 採用の境界は評価方針（policy）と命題レジストリです。fact_source=legacy以外では評価方針に候補指紋が含まれるため、意味解析のコードが変わると評価方針も変わります。入力が同じでもpolicy_fingerprintまたはregistryの異なる監査済み要約は採用せず、現行の評価で確認できるまで保留します。registryを記録していない旧い監査は、記録を始める前の固定のレジストリ（2026-09-20）で評価したものとして扱い、今後レジストリを上げると採用しません。
- 入力が同じ最新の合格・省略監査を検証できないときは、旧い処理版の合格へ戻らず保留します。
- 要約表示と通知の事前確認では、監査・要約のメタデータから検証済みの対になり得ないと分かる場合、スレッド束を再構成しません。メタデータの照合条件は送信ゲートの1つの関数に集約し、事前確認と本検証がずれないようにしました。本検証では明示された照合値をそのまま使い、値が欠けた場合に任意の値との一致を認めません。
- 再処理の進捗件数は、優先経路と通常走査で同じ投稿を重複して数えません。
- 根拠: mcs/semantic/semantic_store.py、mcs/semantic/semantic_send_gate.py、mcs/semantic/semantic_publication.py、mcs/semantic/semantic_reprocess.py、mcs/patients/patient_context_refresh_readiness.py

#### まとめ配信の保留が100件を超えると対象を見落とす問題を修正

- 既存のまとめ配信は、保存されたgroupとlegacyなpatient単位の保存形をSQLで候補絞り込みし、最終判定は従来のPython側契約で行います。不正なJSONや不正なgroupは安全側に扱います。
- 保留中の投稿IDの収集でも100件上限を外し、facility/unitのまとめに含まれる対象projectを取りこぼさないようにしました。
- 即時解除は100件ごとのkeysetページで全件を1回のflush内に走査します。走査ページ数はテストとflush結果で確認できます。
- 合成テストはtests/notify/test_notify_batch.pyに残しています。
- 根拠: mcs/notify/notify_batch.py、mcs/notify/notify_flush.py、tests/notify/test_notify_batch.py

#### 通知の受領と配送ジャーナルの証拠を強化

- 配送ジャーナルの追記は macOS では F_FULLFSYNC でドライブのフラッシュまで待ち、失敗・未対応では従来の fsync に退避します。
- Slack の編集対象を検証できなかった結果には固定語彙の preflight_reason がジャーナルの結果行に残り、復旧チェック（card_part_check）が読めます。語彙外の値は無効として null になります。
- パート受領が初回の状態遷移でカードの全パートが終着したとき、その場で後続のカード描画を発行します（従来は次の sweep 待ち）。冪等な再受領では描画しません。復元 reconcile 経路は従来どおり描画しません。
- ジャーナルの状態（clean/incomplete/unreadable/read_limited/absent）を共有ヘルパーで読み、health の notify 節に journal_state として出します。incomplete・unreadable では状態理由に notification_journal_incomplete が加わります。read_limited はその tick の観測が予算内に終わらなかった読み切れであり、notification_journal_unavailable として理由に載せます。単発の混雑では鳴らないよう警報は3回連続に限ります。送信停止ゲートの動作は変わりません。
- 更新前バックアップの合計が閾値（512MiB）を超えると固定警告コード preupdate_backups_large が出ます。削除や通知文の追加はありません。
- Slack の外部共有で保留になった送信は、再試行で届いたあとは毎回の読み直しが止まります。送信の判断は変わりません。gateway の再起動で反映されます。
- 根拠: adapters/common/journal.py、adapters/common/paths.py、adapters/slack/delivery.py、adapters/common/worker_parts.py、mcs/notify/notify_part_receipts.py、mcs/notify/notify_journal.py、mcs/notify/notify_recovery.py、mcs/ingest/health_report.py、mcs/notify/notify_auto_verify.py、mcs/ingest/health_alert_text.py、mcs/ingest/health_watch.py

#### 入力上限で止まったOCR警報を受付できるように修正

- 受付対象は、現在の入力上限契約で3回失敗した最新の`input_limits`と、従来の`output_schema_table_overlap`です。
- 入力上限の契約を証明できない失敗、途中の失敗、別理由の失敗は受け付けません。
- 受付は警報の追跡を終えるだけで、OCRの成功・本文回収・臨床職による原本確認を意味しません。
- 根拠: mcs/extract/attachment_ocr_ack.py、mcs/ops/ocr_failure_ack.py、mcs/ingest/ocr_health.py、tests/ops/test_ocr_failure_ack.py、docs/guides/ATTACHMENT_OCR.md、docs/guides/NOTIFICATION_RECOVERY.md

#### 品質確認の失敗記録を対象ごとに扱うように修正

- 概要の失敗記録は同じ入力でも別候補の合格では解消しません。
- Jev 割当による省略記録は別入力の古い失敗では止めません。
- 空の意味解析の監査は現行入力・現行方針に結び付き無効化されていない行だけを既読証拠に使います。
- 根拠: mcs/patients/patient_context_quality_receipts.py、mcs/patients/patient_context_quality_controller.py、mcs/semantic/semantic_job_audit.py

#### 患者コンテキストの活動順走査で保管済み患者が現行患者を待たせる問題を修正

- 患者間の6:3:1の作業配分と、活動順・公平巡回の3:1の組合せは変えません。
- 根拠: mcs/patients/patient_context_schedule.py、tests/patients/test_context_schedule.py

#### 患者コンテキストのレーンBの失敗の内訳を走査の行に記録する

- 失敗の再試行の記録に failure_breakdown キーを足しました。値は invalid_items・unsupported_items・length_stop の件数です。
- 走査が成功すると試行回数と同じく内訳も空に戻ります。
- patient_context_refresh_save.py は意味解析の候補指紋（semantic_candidate._MODULES）の対象です。この変更で候補指紋が変わります。
- 根拠: mcs/patients/patient_context_refresh_save.py

#### 優先再処理が再処理不要の行で止まる問題を修正

- 優先スキャンの対象を、現在と異なる正しい実行世代を持つ行と、実行世代を持たない終了済みの古い行に絞りました。
- 再処理不要と確認できた現行または再利用可能な終了済みの行には確認印を付け、同じ解釈世代と終了状態の間だけ優先スキャンから外します。修復が必要な行や失敗した行は、未解決の証拠として書き換えずに残します。
- 確認印は再投入されるjobへ引き継がず、入力や結果が変わった行は通常の全体走査でも再確認されます。
- 優先スキャンを省略した理由をschedulerの進行記録に残します。
- 根拠: mcs/semantic/semantic_reprocess.py、mcs/core/ledger/ledger_semantic_sources.py、#914

#### 復旧ツールの「適用済み」へ翌朝の事後検証を足す（#844 項目21）

- 復旧ツールは適用の記録に postcheck: pending を残すだけで、壊れた repo でも動く独立性は変わりません。
- 検証は本体側が update_execution._postcheck を呼び出して行い、結果を data/recovery_postcheck.json に記録します。1回だけで、成功すればそれ以上は行いません。
- 検証そのものを起動できないときは失敗と区別して次回へ持ち越します。
- 適用から4時間は検証を待つため、適用直後の再起動途中を失敗と読みません。
- 根拠: mcs/ops/recovery_postcheck.py、deployment/recovery/mcs_recover.py

#### 常駐処理の読込み直し判定がシンボリックリンクをたどらないように修正

- ソースの指紋を計算する読込みを、シンボリックリンクをたどらず通常ファイルだけを読む共通経路へ移しました。
- 読めないファイルや通常ファイルではないものは、読めない入力と同じ扱いにします。
- 合成テストはtests/ops/test_remote_access_setup.pyに残しています。
- 根拠: mcs/ops/services/service_management.py、tests/ops/test_remote_access_setup.py

#### 意味解析の再処理で現行患者の修復を全体走査より先に進めるように修正

- 優先確認は永続キューを作らず、再投入されたジョブは候補から自然に外れます。
- 優先確認の候補がない回は枠の全部を全体走査に使い、候補が多い回でも全体走査の位置を進めます。
- 優先確認で全件網羅は保証せず、保管済み患者や優先確認に乗らない入力は全体走査が拾います。
- 根拠: mcs/semantic/semantic_reprocess.py、tests/semantic/test_inference_reprocess.py

#### 十分な長さの入力で意味解析の事実候補が0件の結果を確定せず1回だけ作り直す

- 閾値50字の根拠（本番の件数）: semantic_facts 成果物のうち入力50字以上で事実候補が0件になる割合は、クラウド（anthropic）が50〜150字で1%、150字以上で0%でした。50字未満ではクラウドでも27%あり、短い入力の0件は正当な結果です。
- 背景: 12/3夕方のクラウド停止後、意味解析の全段階がローカルへ移行し、semantic facts の0件率は5%から27%へ上昇していました。0件のまま確定した事実候補は、要約生成が『報告すべき事実がない』として空の要約を返し、修復の1回を消費したうえで確認不能として要レビューになる連鎖の起点でした。
- 作り直しは1回までです。同じモデルに同じ入力を何度投げても同じ空が返りやすいためで、再抽出でも0件なら empty_final=true の印を成果物に付けて確定します。印の有無は成果物のmetaから件数を集計でき、2回目で事実候補が出た割合も観測できます。
- 既存の defer/reprocess の経路だけを使い、新しい永続状態は追加していません。初回の0件は対象単位の保留として defer し、job 全体の試行回数（6回）を消費しません。drain の記録には fact_empty_retry_pending として残ります。fingerprint の入力は変えていません。新着優先と日中の枠の配分も変えていません。
- 監査の基準は変えていません。事実候補が最終的に空の入力でも、要約は従来どおり生成され、空の要約は従来どおり確認不能として扱われます。変わるのは、作り直しが残っている間に要約生成と修復を消費しないことです。
- 根拠: mcs/semantic/semantic_fact_stages.py、mcs/semantic/semantic_job_assessment.py、mcs/llm/cloud_backlog_codes.py、tests/semantic/test_empty_facts_retry.py

#### 意味解析の事実候補の抽出に、構造化抽出の結果を候補として渡すように

- 背景: 抽出層の構造化抽出はローカルでもクラウド並みの件数（同一入力で平均7.2対7.8件）を出せていますが、意味解析の事実候補の段階は例の無い指示文と抽象的な分類のために、ローカルでは0件や半減が多発していました（0件率はクラウド4%に対しローカル13〜27%）。同じ長さ帯で比べてもこの差は残り、過負荷や出力の途中切れでは説明できません。
- 候補には証拠の引用を含めず、証拠は意味解析の側で本文から取り直します（従来どおり完全一致の検査があります）。候補は最大12件に制限します。主体（本人か家族か）と否定か肯定かは候補から写さず原文から判断するよう指示文に明記しています。本人以外が主体の候補の行は、候補の段階で落とします（家族の薬が本人の事実に紛れ込むのを防ぐためです）。
- 候補は抽出の実行時にだけ、その時点の最新を引きます。候補の内容は指紋にも入力世代にも入らず、実際に使った候補のハッシュは結果の由来記録（facts 成果物の provider_provenance.extract_scaffold）に残るだけです。そのため構造化抽出が作り直されても意味解析は連鎖して作り直しにならず、抽出を待つ意味解析が先に走った投稿が二度走ることもありません。
- 指示文の例は、対象本文と同じ3連の山かっこではなく「例の本文」と【例の本文】…【例の本文終わり】で区切ります。例の本文を実際の投稿本文と取り違える危険を下げ、テストの模擬が最初の3連の山かっこを本文として読んでも対象本文だけを読むようにしました。
- 候補の提示方法を変える変更が過去の承認へ紛れないよう、semantic_scaffold.py は semantic_candidate._MODULES に登録しています。一方、送信ゲート内部の目印（実行時 object）は解釈の契約ではないため候補指紋の入力から外し、候補の封印が内部実装の形で失敗しないようにしました。
- 再処理の確認: _FACT_PROMPT を変えると thread_bundle の source_fingerprint は変わりますが、ledger._semantic_source_generation と runtime.execution_generation は変わらず、完了済み job に対する _reprocess_reasons は空になります。そのため prompt 変更だけでは再投入されません。
- 指示文の例のひとつ（家族の薬）では、本人以外の服用を medication_event として drug_ref 付きで出さない形に直しました。v1 の事実の形には主体の欄がなく、この形だと薬の経過などで本人の薬として扱われるおそれがあったためです。本人以外の服用は observation として主体を文に明記します。
- 効果の測定: 完全合成の入力30件で新旧の指示文を比べる評価スクリプト（mcs/semantic/eval/semantic_facts_prompt_eval.py）を用意しました。ローカルの生成枠を使うため、実行は夜間に1回だけ行います。
- 根拠: mcs/semantic/semantic_scaffold.py、mcs/semantic/semantic_extraction.py、mcs/semantic/semantic_llm.py、mcs/semantic/eval/semantic_facts_prompt_eval.py、mcs/semantic/semantic_fact_stages.py、tests/semantic/test_scaffold_injection.py、tests/semantic/test_fact_prompt_examples.py、tests/semantic/test_empty_chunk_reuse_probe.py、mcs/semantic/semantic_candidate.py、tests/semantic/test_split_source_contract.py

#### 意味解析の患者単位の判定を1つの共有ロジックに統合

- 4か所（drain ループ・実行ガード・再処理の状態観察・送信ゲート）でばらばらだった患者単位の判定を、固定コード（paused/scope/permission/invalid_project）を返す純関数 semantic_patient_gate.patient_gate に統合しました。
- 各呼出元の評価の順序（一時停止が先か、権限が先か、不正なIDの先行拒否か）と、権限を見るかどうかは従来のままです。条件が重なったときの優先順は呼出元ごとに変わりません。
- 挙動を変えない統合であり、利用者向けの動作変更はありません。
- 根拠: mcs/semantic/semantic_patient_gate.py、mcs/semantic/semantic_drain.py、mcs/semantic/semantic_runtime.py、mcs/semantic/semantic_store.py、mcs/semantic/semantic_send_gate.py、mcs/semantic/semantic_reprocess.py、mcs/semantic/semantic_candidate.py、tests/semantic/test_semantic_patient_gate.py

#### 意味要約の出力過長と形式修復の浪費を抑えるように修正

- 成功した要約の本番の集計では predicted_n の中央値147.5・p95 1000で、2048を超えた成功例は2/56件（約3.6%）でした。この尾部を部分要約として採用せず、安全側の output_overlong に倒します。
- facts抽出の4096から8192への1回だけの長文retryは変更していません。summaryだけが専用の2048上限と終端判定を使います。
- schema非対応または拒否のserverでは既存のjson object/plainへの降格を使い、意味検証自体は従来どおり残します。schemaは品質保証ではなく形の強制です。
- 形式修復では、元の入力本文とスレッド文脈を再送信し、失敗理由に対応する固定指示を追加します。前回のモデル出力は再送信しません。合成テストはtests/semantic/test_summary_output_contract.pyと関連既存テストに残しています。
- 根拠: mcs/semantic/semantic_transport.py、mcs/semantic/semantic_llm.py、mcs/semantic/semantic_job_summary.py、mcs/semantic/semantic_job_processor.py、mcs/semantic/semantic_candidate.py、tests/semantic/test_summary_output_contract.py、tests/semantic/test_semantic_cloud_supersede.py

#### 更新中止の後処理が二重に走らないように修正

- 中止処理が例外で終わった場合はその例外を保持し、外側の例外処理が理由を変えて同じ中止処理を再実行しないようにしました。
- 最初の状態保存に失敗した場合でも従来どおり常駐処理の再起動を試行し、ディスク上の状態を壊さない契約は変更しません。
- 合成テストはtests/ops/test_mcs_update_restore.pyに残しています。
- 根拠: mcs/ops/update/update_apply.py、tests/ops/test_mcs_update_restore.py

#### 壊れた時刻を持つ配送記録で依存partの再開が止まる問題を修正

- 依存partのjournal順序付けを、配送journal本体と同じ時刻検査に揃えました。
- 時刻を順序付けできないresultは事実上の最新結果として使いません。
- thread partの時刻が壊れている場合は、依存partを送らずに止めます。
- 根拠: adapters/common/journal.py、adapters/common/worker_parts.py、#897

#### 大きな台帳の日次バックアップが時間不足で残らない問題を修正

- 写しと検査の見積りを分け、測定した写し・検査時間に安全率を掛けて開始可否を決める。検査が期限で打ち切られたときは経過時間を下限として記録し、同じ残り時間で打ち切りを繰り返さないように見積りへ反映する。測定値がない・古い・壊れている場合は従来の控えめな速度から検査分を含めて見積もる。
- 完成した写しはdata/backups内で0o600の一時ファイルとして1本だけ保持し、検証に合格したときは写しを作った日付のledger-YYYYMMDD.dbとして公開する。壊れた写し、不要になった写し、古くなった写しは破棄する。
- housekeepingで検査まで終えられないときは、finish snapshot後の残り時間または次回以降のtickで検証する。検査は途中再開できないため、見積りが残り時間に収まる場合だけ開始する。finish snapshot後の検査はrunの期限より10秒手前で止め、打ち切り自体をrunの遅延として扱わない。
- backup 0本を初回分の期限到来として扱い、失敗tick後の既存housekeeping経路でも初回バックアップを試す。healthではfresh install直後の警告を避けるため、missing状態が2日を超えて継続した場合だけ既存のbackup_local_overdue理由でdegradedにする。検証待ちの写しがある間は、見送りではなく進行中として区別する。
- 公開前の共通経路で、一時ファイルにSQLiteの作業ファイル（-wal・-shm・-journal）が残っていないことを確認する。残っている写しは公開しない。
- 根拠: mcs/core/local_backup.py、mcs/ingest/run_check.py、mcs/ingest/run_check_housekeeping.py、mcs/ingest/health_report.py、mcs/ingest/health_watch.py、tests/core/test_stab_db_maintenance.py、tests/ingest/test_stab_health_db.py、tests/ingest/test_health_watch_wait_reasons.py

#### 朝の配信を1通のブリーフへ統合

- 朝のまとめ配信と通知行がDBへ保存できた日だけ単独の日次サマリーを抑止し、まとめ配信の失敗・無効・専用宛先の未設定時は日次サマリーへ戻ります。
- 要対応も新着もない完全に静かな朝は送信せず、日次サマリー側の省略はnotify_outboxへsuppressedとして記録します。
- morning_briefのartifactには患者名や本文を保存せず、project ID・区分・件数・時刻だけを保存します。表示時のprivacyとアーカイブ除外は新着一覧と同じ基準です。
- settings list・setupの詳細コース・setup checkで、朝の配信形態と4つの既定オン設定を確認・変更できます。
- 通知集計の共通部分はnotify_morning_brief.pyへ切り出し、日次サマリーとまとめ配信で同じ臨床区分判定を使います。
- 在宅台帳homecare.dbは読取り専用で、無い・読めない環境でも朝の配信全体は止めません。
- 根拠: mcs/notify/notify_morning_brief.py、mcs/notify/notify_digest.py、mcs/notify/notify_periodic_summary.py、mcs/core/summary_schedule.py、mcs/ingest/run_check.py、mcs/ops/settings_cli.py、mcs/ops/setup/setup_wizard.py、mcs/ops/mcs_setup.py、docs/guides/SETTINGS.md、docs/guides/USER_GUIDE.md

</details>

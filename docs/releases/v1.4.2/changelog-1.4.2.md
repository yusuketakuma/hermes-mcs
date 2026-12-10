## [1.4.2] — 2026-12-10

**患者コンテキストの停滞を解消し、ローカル確認と通知・定期処理の安定性を強化**

患者コンテキストは、クラウドの鍵がない環境でも結果不明の有料要求だけを残してローカル処理へ置き換わり、ローカルだけの環境でも2回目の自動確認まで進みます。意味解析・抽出・定期処理の停滞や再試行の偏りを直し、通知は重複した運用通知を抑えながら安全に届けます。semantic.judge=local を選ぶと品質確認をローカルLLMで行えますが、実モデルでの同等性は未確認です。

| 以前 | v1.4.2 | 利用者のメリット |
| --- | --- | --- |
| クラウドの鍵を外した環境や利用期間が終わった環境では、保留になった抽出・意味解析・患者コンテキストが残り続けた | 結果不明の有料要求だけを残し、残りをローカル処理へ置き換える | クラウドへ戻らない環境でも、処理を止めたままにせず進められます |
| ローカルだけの環境では抽出QCの2回目の自動確認へ進めず、空の要約も何度も選ばれて保留になった | 2回目の自動確認をローカルで完了し、空の要約は要確認として確定する | 人が同じ候補を開き直す回数を減らし、処理待ちを消化できます |
| 再処理の滞留やJev待ちで患者コンテキストの走査が遅れ、tickの期限で配送や終了処理まで届かないことがあった | 未着手の再処理と患者走査を順繰りに進め、配送と終了処理へ進みやすくする | 新着と患者コンテキストの反映が滞留しにくくなります |

![v1.4.2で直した3つの停滞：クラウドの鍵がない環境での停止、確認が完了しない経路、処理の偏りと、それぞれの修正後の動き](https://github.com/yusuketakuma/hermes-mcs/releases/download/v1.4.2/fixes-overview-v142.png)

図は合成の説明図で、実画面や測定結果ではありません。

> 更新前の確認：Hermes gateway と worker、standalone の常駐処理、LINE WORKS アダプターを再起動してください。semantic.fact_source が shadow または canonical の環境では候補の再評価・再承認が必要で、canonical は再承認まで意味解析が止まります（legacy は不要）。鍵がない新規導入では意味解析はローカルAIの assist、クラウドの既定予算は各社1日20ドル・1か月180ドルです。

### 新機能

- **Jev形式の確認をローカルLLMで行う選択肢を追加**
  semantic.judgeをlocalに設定すると、品質確認・依頼追跡・抽出監査で使うJev形式の設問と回答検証をローカルLLMで行えます。TypeSafe Jevと同じ回答契約で検証し、判定はlocal-jev/モデル名として外部Jevと区別して記録します。実モデルでの同等性は未確認のため、既定はこれまでどおりjevです。

- **一部の項目を捨てて完了した原文走査を、試し直しの合図が変わったとき自動で作り直す**
  患者コンテキストの原文走査で、検査に落ちて捨てた項目がある完了済みの走査は、走査契約・再試行世代・ローカルモデルのいずれかが変わると、通常より低い優先度で自動的に作り直されます。作り直し中や失敗中は現在使える走査をそのまま使い、監査を通り捨てた項目数が現在より減った作り直しだけを新しい走査に入れ替えます。入れ替えなかった作り直しは、その作り直しの合図が変わるまで繰り返しません。

### 改善

- **日次バックアップとDB保守の開始条件を終了処理の所要時間ぶん厳しくする**
  定期処理の終わりに必要な健全性記録とスナップショット公開の時間を残すため、日次バックアップとDB保守は従来より早い内部期限を使って開始可否を判断します。これらの処理は、健全性の作成と公開の予備（35秒）に加えて、台帳の大きさに応じたスナップショット検証の時間と30秒を残せるときだけ始まります。残せない日は延期されます。

- **対応待ちの同期の所要時間を実行結果に記録**
  収集の派生段の最後に行う対応待ちの同期について、所要時間が実行結果に出るようになりました。同期の内容や失敗時の扱いは変わりません。

- **患者コンテキストの品質確認の保留を観測で見分けられるようにする**
  患者コンテキストの品質確認で、同じページの再試行が上限に達するなどして保留になったとき、観測の詳細が一時的な再試行待ちとは別の retry_held になります。保留の判定や再選択の動きは変わりません。

- **入力上限で3回失敗した添付OCRの自動再試行を止める**
  31ページ以上のPDFなど、入力上限で失敗することが確実な添付OCRは、3回失敗した後は同じ実行契約と入力上限の間、自動では再処理しません。手動の再処理と、エンジン更新後の再確認はこれまでどおり行えます。

- **通知保留の集計で配送計画表の全件読取りを避ける**
  通知の保留件数を調べる処理は、配送計画の本文・公開ファイル・編集確認用に残る計画を別々に数え、公開ファイルの計画には索引を使います。集計の項目と値の意味は変わりません。

- **通知の自動検証でコマンド記録の全件読取りを減らす**
  通知の部品の自動検証は、まず決定的なコマンドIDで試行済みかを確認し、当たらない場合だけ従来の記録の読取りを行います。1回の処理での読取りは種類ごとに1回までです。自動検証を同じ対象に1回だけ試す規則は変わりません。

- **患者コンテキストの資料の品質確認（監査）を1回の番でまとめて進める**
  患者コンテキストの処理は、概況（A）・走査（B）・監査（C）を10単位につき6・3・1の順番で回しています。監査はローカルのモデルを使わずに保存済みの引用を照合し直す処理ですが、1回の番で1単位しか進まないため、走査の済んだ資料の監査待ちがたまっていました。監査の番では、選んだ患者に監査の対象が残り、概況の対象がない間、最大8単位を続けて処理します。概況は監査を待たないので、概況の対象がある患者や、監査の対象がない患者を選んだときは番はそこで終わります。

- **通知カードと患者情報の日本語を簡潔化**
  新しく作る通知カード、患者の記録まとめ、訪問前確認、日次サマリーの定型文を短くしました。例: 「本文で確認が必要」は「要確認」、「依頼候補の返信状況」は「依頼候補・返信」に変わります。数値、薬剤名、日付、否定、予定、伝聞、対象者の区別は従来どおり表示します。

- **意味解析の要約文と定型文を簡潔化**
  意味解析が作る要約は、体言止めか短い常体で、1文1つの事柄を全角40字前後に収める指示になりました。通知に出る定型文も短くしました。例: 「要約対象外の情報があります。MCS原文を確認してください。」は「要約対象外あり。原文確認。」、「対象投稿・文脈に添付2件があります。添付内容は解析していません。」は「添付2件・内容未解析。」に変わります。数値、薬剤名、日付、否定、取消、予定、伝聞、本人以外の区別は従来どおり残します。

- **抽出の保留の世代を上げ、保留中の投稿を1回だけ再試行する**
  ローカル抽出の形式失敗を分割へ収束させる変更（a935bf078）で、保留中の投稿を再試行すると結果が変わり得るため、抽出の保留の世代（HOLD_EPOCH）を1から2へ上げました。更新後に起動すると、保留中の投稿は1回だけ再試行されます。保存済みの抽出結果とページの抽出結果はそのまま残り、全件の再抽出は行われません。

- **意味解析の待ち行列で患者の優先を常に有効にする**
  夜間の意味解析の待ち行列では、クラウドを使えるかどうかに関係なく、患者の活動の優先順が常に効きます。従来はクラウド経路が開いている回だけ患者の優先が効き、クラウドの有無で処理の順が変わっていました。ローカルを基本とする方針に合わせ、処理の順は利用する処理先に依存しなくなりました。あわせて、1回に処理する件数もクラウド経路の有無で変わらなくなりました。

- **繰り返し届く更新通知を日次で安全にまとめる**
  復旧完了など確認だけでよい更新通知が同じ日に繰り返し登録されたとき、2件目以降は1通の日次要約に変え、それ以降の重複は送信せずoutboxに記録として残します。失敗・復旧要・薬剤マスター変更など人手の判断が要る通知と、患者に関する通知は従来どおり個別に届きます。

- **クラウドを使わなくても、品質確認で不合格になった原文をローカルで修復するように変更**
  外部AIを使っていない、または止めている環境でも、品質確認（Jev）で不合格になった原文を、ローカルのLLMで1回だけ走査し直します。直した結果は、Jevの再確認に合格した場合だけ患者コンテキストに使います。この修復は外部AIへ送らないので、外部AIの費用は増えません。Jevの確認は、修復1件につき1〜数ページ増えます。外部AIの修復は、区間をすべて終えていれば、外部AIを止めていても追加の送信なしで再確認に進みます。mode が on で新しく不合格になった原文は、従来どおり外部AIで修復します。

### 不具合修正

- **汚れフラグだけのコマンド用スナップショットを15分で公開する**
  コマンド側スナップショットで、台帳内容の署名が変わらず汚れフラグだけが残る状態でも、前回公開から15分経てば更新版を公開します。従来は条件によって最大60分公開されないことがありました。

- **複数経路のLINE WORKSでボタン確定の結果通知が届かない問題を修正**
  LINE WORKSで複数の通知経路を使っているとき、既定以外の経路に届いたカードのボタンを確定すると、操作は適用されるのに成功・失敗の結果通知が届かないことがありました。確定時の控えに、そのカードが届いた経路の世代を記録するように修正しました。

- **健全性観測が抽出網羅率の集計で止まっても判定記録を残す**
  抽出網羅率の集計に時間がかかっても、受付状況・停滞確認・台帳guardなど健全性判定に使う観測は先に記録されます。網羅率や通知保留部品の集計が失敗したときは、直前の測定値が古い測定であることを明示して引き継がれ、無測定や0件と区別できます。

- **意味解析の保留・修復で同じ投稿が選ばれ続ける問題を修正**
  意味解析で、長い出力のために予約した実行回数が処理中の例外で戻らず、以後の実行を必要以上に制限することがありました。また、実行修復が停止中または対象外と判定した投稿が時刻付きの延期にならず、同じ投稿が繰り返し選ばれて残りの古い投稿の修復が進まないことがありました。例外時は予約を戻し、停止中・対象外の修復結果は通常の延期と同じく300秒後に再試行するようにしました。

- **LLM抽出の直後に実行ロックを取り直せずtickが途中終了することがある問題を修正**
  tickの中のLLM抽出が、抽出用の時間予算ぎりぎりに終わったとき、実行ロックの取り直しも同じ予算期限で打ち切られていました。別の処理がその瞬間ロックを持っていると、配送・終了処理・健全性記録まで進まずtickが終わることがありました。ロックの取り直しだけtickの作業期限まで待つようにし、配送と終了処理へ進みやすくしました。

- **更新中止時の状態保存に失敗しても常駐処理を再起動**
  更新の適用を中止するとき、状態ファイルの保存に失敗しても、停止した常駐処理の再起動を行うようになりました。保存の失敗は中止せず上位へ伝え、再起動が二重に走らないようにしました。

- **運用通知の送り先が無い構成を警告し表示を実態に合わせる**
  まとめ配信がSlack宛で運用通知の送り先が未設定のとき、診断に警告が出るようになり、設定確認と settings 表示は「患者通知と同じ」ではなく「なし」を示します。実際の送信規則は変わりません。

- **復旧ツールが桁あふれの数値を含むJSONを本体と同じく拒否**
  独立の復旧ツールが、1e999 のように桁あふれして無限大になる数値を含む JSON を受け入れないようになりました。本体の設定読取りと同じ規則になります。

- **返信の多いSlackスレッドでも通知カードを更新**
  Slackの返信履歴は、1ページ200件のままcursorで最大10ページ・20秒まで読み、全ページがそろった場合だけ更新の判断に使います。返信が200件を超えるスレッドでも、完全に読める範囲ではカードの更新が止まらなくなりました。

- **意味解析の検証失敗の記録が書込み競合で落ちる問題を修正**
  クラウドの意味解析の応答が検証に落ちた記録は、ほかの書き手と重なっても待って保存するようになりました。記録の失敗でジョブ全体が不要に再試行へ回ることを減らします。

- **ローカルLLMの出力形式の判定を接続先とモデルごとに保持**
  ローカルLLMの接続先やモデルを切り替えても、別の接続先で調べた出力形式の判定を使い回さなくなりました。一方で形式を落とした判定が、もう一方へ波及することもなくなります。

- **投稿集中の件数から削除済みの投稿を除外**
  投稿集中のシグナルは、直近72時間の件数に削除済みの投稿を数えないようになりました。削除の多いルームで集中が出続けたり、解消されずに残ったりすることが減ります。

- **人承認の操作の前に作る台帳の複製を7日で自動的に消し、ログの控えに上限を付けた**
  OCR 失敗の受付と通知の取消・運用警報の取り下げが実行ごとに作る台帳全体（患者情報を含む）の複製は、これまで消されずに残り続けていました。複製は data/backups/ に作られ、操作が記録された複製は作成から7日を過ぎると自動で消えます。通知の取消も空き容量を確かめ、足りなければ何も変えずに backup_disk_low で止まります。ログの控え（data/mcs-log-backups/）は新しい順に100本までにします。

- **旧い契約世代の途中結果を持つ長い投稿の再抽出が6時間ごとの保留を繰り返す問題を修正**
  複数片に分かれる長い投稿に旧い契約世代の途中結果（extract_llm_chunk）が残っていると、prepare_context_load_superseded で6時間保留され、抜け出せないままになっていました。こうした投稿も現行の契約のローカル処理として全片を新しく抽出し、採用まで進むようにしました。1回の周回で終わらなくても、次の周回で自分の途中結果から再開します。品質の修復（repair）も、金融ガードの照合を通ればローカルで進みます。旧い途中結果・予約・所有の記録はこれまでどおり変更しません。

- **期限切れの抽出準備が残り続ける問題を修正**
  抽出の古い結果を調べる保守処理が途中で止まっても、期限切れの抽出準備（リース）を少しずつ削除します。日次まとめの「処理待ち・失敗」には、抽出準備と患者要約の品質確認のリースを件数に含めません。実際に待っている取得・意味解析などの件数はこれまでどおり表示されます。

- **書込みロックを待つ間にローカルの患者コンテキストの結果を捨てない**
  患者コンテキストのローカルの結果（概況と走査）は、保存の書込みロックを60秒待っても取れないと捨てられ、次の周回で同じ推論をやり直していました。ローカルの結果も有料の回答と同じく保持し、次の周回で入力・設定・書込み側が変わっていないことを確かめてから、推論をやり直さずに保存します。また、資料の品質確認（監査）を保留にするとき走査の行に前の失敗を書き戻していたため、次の監査も同じ失敗として扱われ続けていました。保留では前の失敗を書き戻しません。

- **夜間レーン2が患者コンテキスト走査へ参加しない問題を修正**
  夜間のレーン2もレーン1と同じ方式で患者コンテキストを走査します。走査は直近1時間のレーン時間の70%までに制限し、新しい抽出や期限の来たユーザー向け意味解析には1ターン先を譲ります。これまでの「抽出と意味解析・品質確認が両方とも空のときだけ参加する」条件はやめます。

- **バッチ抽出で旧い契約世代の途中結果を持つ投稿に金融ガードがかからない問題を修正**
  明示的なバッチ抽出（--batch）を使うと、旧い契約世代の途中結果を持ちローカルで抽出し直す投稿が、文脈のない1片の本文では共有バッチに入ることがありました。共有バッチのプロンプトは照合済みの個別プロンプトと異なり、送信時と採用時の金融ガードを通りません。こうした投稿はバッチに入れず、金融ガードを通る通常の単独経路で処理するようにしました。

- **患者コンテキストの健康観測が時間切れになる問題を修正**
  患者コンテキストの健康観測で、大きな走査記録の集計と抽出進捗の読取りを効率化し、tickでも観測時間内に件数・状態・品質状態を数えやすくなりました。数え方と健康記録へ出る項目は変わりません。

- **セキュリティ：Discord 表示で URL の後の記法を文字として扱う**
  Discord に出す利用者由来の本文で、URL の直後に Markdown の区切り記号が続く場合も、その記号を装飾やリンクの記法として解釈しないようにしました。URL 自体はこれまでどおり使えます。

- **遠隔アクセス設定の読取りと抽出観測の未確認率を修正**
  遠隔アクセスの経路設定は、シンボリックリンクや特殊ファイルをたどらず通常ファイルだけを読むようになりました。抽出観測では、未確認率が検証品質の指標にならない分類では未確認率を出さなくなりました。

- **要約が空の投稿が意味解析の保留から抜けない問題を修正**
  意味解析で要約の内容が空になった投稿は、1回の修復を使っても空のままなら「要確認」（NEEDS_REVIEW）として確定します。これまでのように、同じ投稿を約1時間ごとに選び直して保留し続けることはなくなります。修復が結果を残さずに止まった投稿は、次の回に修復なしで要約を1回だけ作り直し、空なら同じく要確認で確定します。スレッドが変わって入力の指紋が変わった投稿は、以前の入力の監査で止まらず、修復を1回使えるようになります。要確認の要約は通知も公開もしません。

- **夜間の患者コンテキスト走査が Jev の予算待ちで止まらないようにする**
  夜間に抽出も意味解析もなく、残っている品質確認が Jev の背景予算や回路の回復を待つだけのとき、lane 2 は患者コンテキストの走査へ進みます。これまでは、その品質確認が実行できないままキューに残っていても走査を始められませんでした。予算が残っている間は、これまでどおり品質確認を先に処理します。

- **入力が変わった患者概要が過去の品質不合格で公開されない問題を修正**
  患者の概要で、過去に品質不合格の記録があると、資料や事実が変わった後の新しい概要まで公開を止め続けていました。これからは不合格を同じ入力のものだけに数え、後で同じ入力が合格したものは解消済みとします。同じ入力の不合格では、これまでどおり品質確認を待ちます。

- **クラウドのキー欠落や期限切れで保留が止まり続ける問題を修正**
  クラウドのキーを外した環境や利用期間が終了した環境で、それまで保留になっていた投稿の抽出・添付・意味解析・患者コンテキストは、結果不明の有料要求だけを残してローカル処理へ置き換わって進みます。置き換えは superseded_local に記録し、後から届いた回答を二重に採用しません。

- **抽出QCの2回目をローカルだけの環境でも完了できるように修正**
  ローカルだけの環境でも、抽出の確認候補が2回目の自動確認で完了に進みます。1回目の再抽出後も監査の指摘が残る投稿は、処理先に関係なく2回目の自動再抽出を行い、2回目まで終わっても指摘が残る場合だけ人の確認候補に出ます。クラウドを使える環境では、再開期間と費用条件を満たすときだけ2回目をクラウドでも行えます。

- **再処理の滞留で患者コンテキスト走査が進まない問題を修正**
  再処理専用で通知しない意味解析が滞留していても、患者コンテキストの走査は完了した単位を従来どおり最大3回まで続け、夜間の条件を満たすレーン2も加わります。利用者へ通知できる新着の意味解析や新着の抽出があるときは、従来どおり走査より先に処理します。

- **別の入力の修復消費で患者コンテキストの修復が止まる問題を修正**
  患者コンテキストの修復で、別の入力が修復を消費済みでも、同じ入力の支払い済み候補の再利用と無料のローカル修復を止めないようにしました。外部AIが on で候補がない場合は、二重課金を防ぐため従来どおり保留にします。

- **ローカルで走査した区間が途中位置より先に残っていても、原文を保留にせず走査し直すように修正**
  ローカルのLLMだけで走査する患者で、保存済みの区間が走査の途中位置より先に残っていると、その原文を保留にして、人が対応するまで止めていました。これからは残った区間を選択から外し、次の回にローカルで走査し直します（費用はかかりません）。外部AIの区間は、これまでどおり保留にします。原文の確認で、読み取り中に別の処理が書き込んだ場合も、失敗ではなく待機にして次の回に読み直します。

- **復旧ツールの通知で定期まとめのチャンネルも患者側として扱う**
  復旧ツールからの通知で、定期まとめの送信先も患者側のチャンネルとして確認するようにしました。定期まとめをSlackへ送る設定では、これまでシステム通知の振り分けが通常の通知と食い違い、復旧の通知が患者向けのチャンネルへ届く可能性がありました。

- **クラウドの mode を切り替えるだけで意味解析の承認が無効になる問題を修正**
  意味解析のクラウド経路を計画している設定で、cloud_llm の mode を切り替えても、意味解析の候補の指紋（candidate_fingerprint）は変わらなくなります。指紋の計算はキーの有無を読みません。これまでは mode を off から on に戻すだけで承認済みの評価証拠と一致しなくなり、設定検査の semantic_fact_source_evidence_mismatch で意味解析が legacy・off に戻っていました。モデル・プロファイル・provider の選び方を変えたときは、これまでどおり承認のやり直しが要ります。

- **セキュリティ：Slackチャンネル種別の診断警告**
  Slackの送り先が公開チャンネル、種別未確認、外部共有のとき、mcs setup check が警告を出します。送信や外部共有による保留の判定は変わりません。公開チャンネルでも従来どおり送信は続くため、警告を確認したら非公開チャンネルへ移してください。

- **更新中の gateway 再起動と重なる通知の送信を延期**
  更新の適用後に gateway の再起動が予定されている間は、再起動の確認が終わるまで定期処理が通知の送信を延期します。再起動と重なった送信を避けますが、別の原因では更新通知が保留になることがあります。その場合は従来どおり取り下げてください。

- **旧policyの監査で空要約の再処理が保留され続ける問題を修正**
  空の要約を監査するとき、同じ入力でも別のpolicy_fingerprintで書かれた監査行を、現在の処理の直前監査として扱わないようにしました。policyが読めない行はこれまでどおりfail-closedで保持します。policy変更後の新着がaudit_empty_unverifiedの入力保留へ繰り返し戻ることを防ぎます。

- **cloud.mode=offの再スキャンが有料履歴確認で止まる問題を修正**
  患者コンテキストの再スキャンで、cloud.mode=offなどローカル移行が確定している場合は、有料クラウド要求をローカル結果で置き換えられる権限を保持するようにしました。クラウドへ戻る可能性がある再スキャンでは、未昇格の結果が現行スキャンの有料レシートを置き換えない既存の厳格確認を維持します。

- **再処理backlogで未着手の意味解析が遅れる問題を修正**
  通知を伴わない再処理jobの中で、まだ1回も実行していないjobを、既に実行して持久化済みのjobより先に選びます。低いjob_idの要約だけ済む再処理が繰り返し選ばれ、factsが必要な未着手jobが残り続けることを防ぎます。再処理jobがpendingへ戻るときはreprocess_reasonsを必ずpayloadへ残します。

- **公開照合資料のソース一覧を実ファイルへ合わせる**
  公開前の照合資料（release-ownerのソース一覧）が実際のファイルと食い違い、公開の検査で止まる状態だったため、現在のソース一覧に合わせて作り直しました。実行時の動作は変わりません。

### 動作・設定の変更

- **クラウドLLMの既定予算を Anthropic・OpenAI それぞれ1日20ドル・1か月180ドルにする**
  クラウドLLMの費用上限の既定値を、Anthropic・OpenAI のそれぞれ1日20ドル・1か月180ドル（合計1日40ドル・1か月360ドル）に変えました。これまでは各社1日40ドル・1か月175ドル（合計1日80ドル・1か月350ドル）でした。新規導入では新しい既定値が設定ファイルに書き込まれます。日・月の合計上限を設定ファイルに書いていない環境でも、新しい既定値で判定します。

- **意味解析をキーなしでもローカルで既定実行**
  外部APIのキーがない新規導入でも、意味解析をローカルAIでassistとして実行します。Jevは確認だけの追加選択肢になり、キーがない環境では確認をSKIPPEDとして記録します。クラウドのキーや送信先設定を変えても、canonicalの承認を外しません。

### 更新時の注意

- Hermes gateway と抽出・意味解析の worker、standalone の常駐処理、LINE WORKS アダプターを再起動してください。deployment/ の復旧ツールの写しは、導入・更新手順で入れ替えるまで反映されません。
- semantic.fact_source が shadow または canonical の環境では、抽出・意味解析の候補指紋が変わるため、新しい候補で評価と承認をやり直してください。canonical では再承認まで意味解析が止まります。legacy ではこの再確認は不要です。
- 外部APIの鍵がない新規導入では、意味解析をローカルAIで assist として実行します。クラウドLLMの既定予算は Anthropic・OpenAI それぞれ1日20ドル・1か月180ドルです。明示した off・上限・対象設定は維持します。
- semantic.judge=local を使う場合は、実モデルでのJev同等性が未確認であることを確認してから明示設定してください。既定は従来どおり jev です。運用通知を分ける場合は notify_system_target を確認してください。
- 自動公開を運用する場合は、Actions variable または environment `mcs-release-publish` に `MCS_PUBLISH_API_BASE`・`MCS_RELEASE_POLICY_SHA256`・`MCS_VERIFIER_CLOSURE_SHA256`・`MCS_PUBLISH_TOOLCHAIN_SHA256` を設定してください。不足すると公開処理は開始前に止まります。
- そのほかの保存形式・既存の抽出結果・通知カードに後方互換のない移行はありません。保留中だった投稿や患者コンテキストは、再起動後の通常処理で順に再試行されます。

- 公開照合資料の更新に伴う、利用者の追加の操作はありません。

### 技術詳細

<details>
<summary>技術詳細・根拠を表示</summary>

#### 公開照合資料のソース一覧を実ファイルへ合わせる

- v1.4.1からv1.4.2までのソース変更と、医薬品マスターのmanifestをsource inventoryへ反映します。
- 公開前の照合に使う資料だけを更新し、アプリケーションのコード・設定・保存形式は変更していません。
- 根拠: deployment/sdc-release-owner.json、mcs/ops/release_owner_source.py

#### 汚れフラグだけのコマンド用スナップショットを15分で公開する

- コマンド公開の緊急判定に、dirtyで前回公開からSNAPSHOT_MIN_INTERVAL_S（900秒）を過ぎた条件を追加した。
- 人操作などの緊急変更は従来どおり間隔を待たずに公開する。
- 根拠: #819、mcs/core/maintenance.py

#### 複数経路のLINE WORKSでボタン確定の結果通知が届かない問題を修正

- 結果通知の配送前確認はこれまでどおり、通知を出す経路ごとの世代と控えの世代を比べます。
- 確定時の控えには、既定経路の世代ではなく、確定されたカードの originating channel に対応する経路の世代を記録します。
- 経路が1つだけの構成では記録される値は変わりません。許可チャンネル・所有者・患者範囲の確認は変えていません。
- 根拠: adapters/lineworks/actions.py、tests/adapters/lineworks/test_lineworks_actions_review.py

#### 健全性観測が抽出網羅率の集計で止まっても判定記録を残す

- 抽出網羅率の集計を、受付状況・要対応・停滞確認・実行状況・ledger guard の観測より後へ移動した。
- 網羅率の集計失敗時は、同じledgerと同じ抽出世代の直前値をstale_measurementとして引き継ぐ。
- 通知保留部品の集計失敗時も直前値をstale_measurementとして引き継ぎ、専用上限での停止か共有予算不足かをobservationに記録する。
- 根拠: #824、mcs/ingest/health_report.py

#### 日次バックアップとDB保守の開始条件を終了処理の所要時間ぶん厳しくする

- housekeeping が日次ledgerバックアップ・在宅ケア記録バックアップ・DB保守へ渡す期限を、watchdogの強制終了期限ではなく、健全性構築と公開予備時間に加えてスナップショット検証時間と固定の末尾予備を差し引いた期限へ変更した。
- バックアップやDB保守そのものの手順、バックアップ保持数、検証内容は変わらない。
- 根拠: #825、mcs/ingest/run_check.py

#### 意味解析の保留・修復で同じ投稿が選ばれ続ける問題を修正

- 長い出力向けの予約は、処理が例外で終わった場合でも元の回数へ戻します。実行ロックを失った場合の既存の保守的な扱いは変えていません。
- 実行修復が paused または excluded を返した投稿は、既存の保留理由と1回あたり1件の修復上限を保ったまま、300秒の延期を記録します。これにより後続のパスで残りの古い投稿へ修復が進みます。
- 修復で対象が最新化された場合、対象外でない場合、修復失敗時の扱いは変わりません。
- 根拠: mcs/semantic/semantic_drain.py、tests/semantic/test_stab_semantic_lanes.py、tests/semantic/test_inference_reprocess.py

#### LLM抽出の直後に実行ロックを取り直せずtickが途中終了することがある問題を修正

- 抽出の時間予算はこれまでどおり推論とクラウド候補の選択を制限します。実行ロックの取り直しだけ、tickのderive段に残っている作業期限まで待てるように分けました。
- 予算期限の後に戻った結果は、既存の _handle の条件どおり、ソースとリースが現行でロックを取り直せた場合に書き込まれます。ロックを失ったら書かない柵は変わりません。
- ロックの取り直しを待つ分だけ、後続の薬剤照合・集約などに使える時間が減ることがあります。ただしtick全体が配送前に終わる事態を避けます。
- 根拠: mcs/extract/llm/extract_llm_runner.py、mcs/ingest/run_derive.py、tests/extract/llm/test_extract_transport_lock.py

#### 対応待ちの同期の所要時間を実行結果に記録

- 実行結果の stage_elapsed_s に derive_followup_items が1つ増えます。
- 対応待ちの同期はこれまでどおり期限を超えていても行い、例外は errors に記録して収集を続けます。
- 根拠: mcs/ingest/run_derive.py、tests/ingest/test_derive_transaction_ownership.py

#### 患者コンテキストの品質確認の保留を観測で見分けられるようにする

- 再試行時刻を待っているだけの場合は、これまでどおり retry_wait です。
- 再試行6回または失敗分類で保留になった場合は retry_held です。
- 品質確認の戻り値は deferred のままで、概要や原文の公開条件は変わりません。
- 根拠: mcs/patients/patient_context_quality_controller.py、mcs/patients/patient_context_refresh_state.py、tests/patients/test_patient_summary_quality.py

#### 入力上限で3回失敗した添付OCRの自動再試行を止める

- 入力上限以外の失敗は、これまでどおり日次で再処理します。
- 手動で直ぐに確かめる場合は python3 mcs/ops/mcs_ocr.py --run --retry-errors を使います。
- 失敗の記録には入力上限の版を別キーで残します。既存の記録の検査や運用受付の規則は変わりません。
- 根拠: mcs/extract/attachment_ocr.py、tests/extract/test_attachment_ocr.py、docs/guides/ATTACHMENT_OCR.md

#### 更新中止時の状態保存に失敗しても常駐処理を再起動

- 状態ファイルは保存失敗前の適用中の記録を保ち、後の復旧判定を壊しません。
- 収集・抽出の処理内容や更新の承認条件は変わりません。
- 根拠: mcs/ops/update/update_apply.py、tests/ops/test_mcs_update_restore.py

#### 運用通知の送り先が無い構成を警告し表示を実態に合わせる

- この構成では run_failed を含む運用通知は、これまでどおり送信されません。
- 運用通知の送り先を明示した構成の表示と送信は変わりません。
- 根拠: mcs/ops/diagnostics/environment_diagnostics.py、mcs/ops/setup/setup_wizard.py、mcs/ops/settings_cli.py、tests/ops/test_setup_save_confirmation.py、tests/ops/test_settings_cli.py

#### 復旧ツールが桁あふれの数値を含むJSONを本体と同じく拒否

- 通常の整数・有限の小数の扱いは変わりません。
- NaN・Infinity の文字列や重複したキーを拒否する既存の動作も変わりません。
- 根拠: deployment/recovery/mcs_recover.py、tests/meta/test_mcs_recover.py

#### 通知保留の集計で配送計画表の全件読取りを避ける

- 既存の台帳でも表の形は変わらず、索引の追加だけです。
- 診断が読み取る件数や、保留の判定条件は変わりません。
- 根拠: mcs/notify/notify_recovery_guidance.py、mcs/core/ledger_schema.py、tests/notify/test_v129_recovery_outlook.py

#### 通知の自動検証でコマンド記録の全件読取りを減らす

- 試行済みで主キーが一致する場合は、コマンド記録の全件読取りを行いません。
- 対象の集合が増えた場合など主キーが一致しない場合は、従来と同じ重なり判定を使います。
- 根拠: mcs/notify/notify_auto_verify.py、tests/notify/test_auto_part_resolve.py、tests/notify/test_auto_identity_probe.py

#### 返信の多いSlackスレッドでも通知カードを更新

- 完全と確認できない履歴では、新しい投稿も未送信の判断もしません。
- 途中のページの取得に失敗した場合は、その履歴全体を失敗として扱います。
- 手引きの1回取得という記述を新しい上限つきのページ読取りに合わせました。
- 根拠: adapters/slack/delivery.py、tests/adapters/slack/test_mcs_slack_updates.py、hermes_plugin/README.md

#### 意味解析の検証失敗の記録が書込み競合で落ちる問題を修正

- 検証失敗の記録を始めるトランザクションを BEGIN IMMEDIATE にし、読取り後の書込み昇格で busy timeout を待たずに失敗する経路を避ける。
- 根拠: mcs/semantic/semantic_transport.py

#### ローカルLLMの出力形式の判定を接続先とモデルごとに保持

- response_format の判定（schema・object・plain）を (endpoint, model) ごとに保存し、判定の再利用・期限・格下げを対象ごとに解決する。
- schema は従来どおり期限なく再利用し、object・plain は対象ごとに600秒の待ちの後で上位の形式を確かめ直す。
- 実行中に変わる判定の保存先を、意味解析の候補指紋から外した。
- 根拠: mcs/extract/llm/extract_llm_provider.py、mcs/semantic/semantic_candidate.py

#### 投稿集中の件数から削除済みの投稿を除外

- 投稿集中の検出と解消の判定の両方で body_state が deleted の投稿を除く。
- 根拠: mcs/signals/signal_detectors.py、mcs/signals/mcs_signals.py

#### 人承認の操作の前に作る台帳の複製を7日で自動的に消し、ログの控えに上限を付けた

- 複製の名前は op-ocr_ack-*.db と op-notification_cancel-*.db です。日次の保守が、command_receipts に outcome=applied で記録された receipt の backup が指す複製だけを、作成から7日を過ぎたら消します。受付や取消が途中で止まって receipt が残らなかった複製は消しません。台帳を読めないときも何も消しません。
- 保持期限は7日で、設定には出していません。数えはじめは複製のファイルの更新時刻（作成した時刻）です。receipt の相対パス（OCR 受付）と絶対パス（通知の取消）は、どちらも台帳のフォルダを基準にした実パスへ直して照合します。
- 通知の取消で必要な空きは台帳2つ分と空き容量の下限を合わせた大きさです（OCR 受付と同じ）。
- 複製の検証は、これまでの quick_check だけでなく、日次のバックアップと同じ台帳の形の確認も行います。確認に通らないときは、2つの操作とも何も変えずに backup_verification_failed で止まります。
- 通知の取消は計画との照合のあとで失敗しても複製を残します（これまでと同じ）。その複製は receipt に名前が載らないので、自動では消えません。OCR 受付はコミットできなかった操作の複製をその場で消します（これまでと同じ）。
- 複製は --root で指定したフォルダの data/backups/ にだけ作ります。data/backups がシンボリックリンクのときは unsafe_data_path で止まります。
- 複製は mcs_local_backup.py list の一覧と health の backup_bytes_by_class に、分類 operation として出ます。この分類の複製は通知の配送記録を残す期間の起点にもなります（最長90日）。mcs_local_backup.py restore の対象にはまだしていません。
- ログの控えの上限は、5 MiB ごとの切り替えと本番で見られた1日約17 MB の増え方から、約4週間分（約500 MiB）として決めました。状態が参照している控え（保留中の書込みと、各取込み元の最新の控え）は数えず、消しません。参照が外れた古い取込みの控えは、切り替えの控えと名前で区別できないため、同じ上限で数えます。
- 根拠: #871、mcs/core/local_backup.py、mcs/core/records/backup_names.py、mcs/ingest/run_check.py、mcs/ops/ocr_failure_ack.py、mcs/ops/notification_cancel.py、mcs/extract/attachment_ocr_ack.py、mcs/core/run_log.py

#### 旧い契約世代の途中結果を持つ長い投稿の再抽出が6時間ごとの保留を繰り返す問題を修正

- 旧い契約世代の途中結果だけを持つ投稿は、これまで1片の本文だけを現行の契約のローカル処理へ移していました。複数片の本文は保留のままで、旧い途中結果は書込み時にも消えないため、条件が変わらず保留を繰り返していました。片の数にかかわらず移すようにしました。
- 移した処理が途中で止まると、旧い途中結果と自分の現行の途中結果が混在します。これまでは混在を照合できない状態として扱い、prepare_context_load_unverifiable で見送り続けていました。旧い途中結果が1件以上あり、残りがすべて自分の現行の途中結果（提供元の契約がなく、同じ投稿の版と文脈の記録に結び付くもの）なら、同じ移行の続きとして扱い、同じ文脈の記録と途中結果から再開します。通常の経路で混在を照合できない状態とする扱いは変えていません。
- 金融ガードは、根の分割の全片のプロンプトに、準備・送信・採用の各時点でかけます。1片の本文では、これまでと同じ1つのプロンプトです。品質の修復のプロンプトにも同じ照合をかけます。照合は、支払い済みの要求と同じ指紋か、指紋が欠けていないか、指紋が不正でないかの3点で、1つでも当たれば保留します。採用時には、その周回で送った修復のプロンプトも照合し直します。
- 移した投稿はクラウド専用の周回の選択から外れます。これまでは1片の本文だけが外れていました。
- 旧い途中結果・文脈の記録・予約・所有の記録は削除も変更もしません。採用時に消すのは、その処理自身の現行の途中結果だけです。
- 根拠: mcs/extract/llm/extract_llm_context.py、mcs/extract/llm/extract_llm_engine.py、mcs/extract/llm/extract_llm_prepare.py、mcs/extract/llm/extract_llm_runner.py、mcs/extract/llm/extract_llm_pass_guards.py、tests/extract/llm/test_pending_superseded_contract.py

#### 期限切れの抽出準備が残り続ける問題を修正

- 保守処理の走査は、不一致だけをSQLで絞ってから並べ替えるのではなく、artifact_idの範囲を区切って読み、読んだ行を確認します。一致する行がない範囲でも進行位置が進みます。
- 保守処理を実行した後は、完了・中断・失敗のいずれでも次回までの間隔が記録されます。書込みロックの取得を抽出のたびに繰り返しません。
- coverage_gaps と健康状態の未着手件数は、リース用の2種類（extract_claim・patient_context_summary_quality_claim）を仕事の件数から外します。
- 根拠: #873、mcs/extract/llm/extract_llm_selection.py、mcs/core/mcs_queries.py、mcs/ingest/health_report.py、mcs/core/fetch_job_kinds.py

#### 患者コンテキストの資料の品質確認（監査）を1回の番でまとめて進める

- lane_rotation は、概況の対象がない患者で監査の番を選んだとき次の位置を監査の位置のまま残し（cursor = 9 + 10 × 処理した単位数）、8単位に達したか、選んだ患者に監査の対象がないか概況の対象があるときに次の番へ進める。
- 順番の文字列（AAAAAABBBC）と、空の区分を飛ばす規則は変えない。概況の対象がある間の配分は従来どおり6・3・1。
- 監査が続く間、走査の番は最大8単位分あとになる。共有進捗の cursor を10で割った余りはこれまでどおり順番の位置なので、更新前のコードが読んでも位置は変わらない。
- 根拠: #874、mcs/patients/patient_context_schedule.py

#### 書込みロックを待つ間にローカルの患者コンテキストの結果を捨てない

- 保持の対象を完了した有料の単位に加えて、ローカルの概況（A）と走査（B）の結果に広げる。クラウドの受領記録の取得・照合は、クラウドが答えた単位だけで行う。
- 保持した単位は再開時に設定（運用上限の変更を除く）・書込み側の版・復元中の停止を確かめ、書込みロックの下でも書込み側をもう一度確かめてから、既存の照合（原文・走査・公開版・処理権）を通して保存する。
- 監査の保留を書くとき、走査の行の failure・held・attempts・failure_at を残さない。次回予定は保留の待ち時間で上書きする。
- 根拠: #874、mcs/patients/patient_context_refresh_save.py

#### 夜間レーン2が患者コンテキスト走査へ参加しない問題を修正

- レーン2は最初の抽出ターンで backlog を処理してから走査へ参加し、その後はレーン1と同じ 70% の走査割合上限を使います。
- 新しい抽出や期限の来たユーザー向け意味解析がある場合は1ターン譲りますが、その待ちが続いても走査へ参加できます。再処理専用の意味解析と品質確認の backlog は、患者コンテキスト走査を止めません。
- 抽出結果の持ち越しは走査の前に保存する既存の順序を維持します。
- 合成テストは tests/extract/llm/test_resident_lane_fairness.py に残しています。
- 根拠: mcs/extract/llm/extract_llm_resident.py、tests/extract/llm/test_resident_lane_fairness.py

#### クラウドLLMの既定予算を Anthropic・OpenAI それぞれ1日20ドル・1か月180ドルにする

- 既定値の根拠: 所有者の指定（Anthropic 日20ドル・月180ドル、OpenAI 日20ドル・月180ドル）。合計の既定値は各社の合計（日40ドル・月360ドル）とし、提供元別の既定値の合計が合計上限を超えない組にしています（設定検査は提供元別予算の合計が合計上限を超える設定を拒否します）。
- 更新時の自動移行は、provider_settings の単一ファイル形式になっている設定だけを対象にします。合計・提供元別・日・月の各値を個別に照合し、旧既定値と一致する値だけを換えます。移行後の設定全体が従来の検査（提供元別予算の合計が合計上限以下であること等）を通らない場合は、どの値も書き換えません。
- 旧形式（legacy/split）の環境では、更新ツールが先に単一ファイル形式へ移行し、その後で同じ条件を適用します。
- 新規導入の初期値（provider_settings._initial_budgets）と、合計上限を省略したときの既定値（cloud_policy の DEFAULT_DAILY_COST_LIMIT_USD / DEFAULT_MONTHLY_COST_LIMIT_USD）の両方を変えています。提供元別の予算を設定していない既存環境の判定は変わりません（合計上限だけが適用されます）。
- 1日の件数の上限（daily_request_budget）はこれまでどおり既定では設けません。
- 根拠: mcs/llm/cloud_policy.py、mcs/core/provider_settings.py、docs/guides/CLOUD_LLM.md、mcs/ops/update/update_migrations.py、mcs/ops/update/update_runtime_migration.py、mcs/ops/update/update_recovery.py、docs/guides/UPGRADE_AGENT.md

#### 通知カードと患者情報の日本語を簡潔化

- 通知カードは新しい CONCISE_LAYOUT=12 を追加し、返信カード形式12・通常カード形式13だけが簡潔な文言を使います。既存カードの形式は変えないため、表示指紋がこの変更だけで動くことはありません。
- カード本文では、確認が必要な範囲を「🔎 要確認」、家族・他者を「👪 家族・他者」、予定と記録を「📅 予定/記録」と示します。未確認の薬剤・依頼、緊急度の確認、閾値超過の見出しも短くしました。
- 患者の記録まとめでは「集約資料なし」「変更前の根拠」「依頼候補の返信」などの説明を短くし、訪問前確認では未解消シグナルの空状態と件数注記を短くしました。
- 患者画面と日次まとめでは「返信の記録なし」を「返信記録なし」に短くしました。記録が見つからないことと、返信がなかったことの区別は変えません。
- 日次サマリーでは絞込みエラー、本人ID不明、スタンプ記録不明、処方期限の注記を短くしました。返信の記録なしを未対応と断定しない表現は維持しています。
- 合成データの前後例: 「🔎 本文で確認が必要 1件: 受診/検査(対象:家族)」→「🔎 要確認 1件: 受診/検査(家族)」、「ほか: 介護・受診/検査・訪問の記載 3件」→「ほか: 介護・受診/検査・訪問 3件」、「判定済みの範囲に未解消のシグナルは見つかりませんでした。」→「判定済み範囲: 未解消シグナルなし。」
- Slack画面例ギャラリーを現在の簡潔な文言に合わせて再生成しました。
- 根拠: mcs/notify/notify_card_identity.py、mcs/notify/notify_cards.py、mcs/notify/notify_render.py、mcs/views/structured_view.py、mcs/views/post_summary_tiers.py、mcs/notify/notify_patient_summary.py、mcs/views/patient_context_view.py、mcs/views/patient_brief.py、mcs/notify/notify_digest.py、tests/views/test_post_summary_tiers.py、tests/notify/test_card_delivery_and_view_regressions.py、mcs/views/local_chat_vocabulary.py、mcs/views/local_chat/app.js

#### 意味解析の要約文と定型文を簡潔化

- 要約プロンプトには同じファイル内の _CONCISE_STYLE_RULES を入れ、体言止めか短い常体、1文1事柄、全角40字前後、数値・薬剤名・日付・否定・取消・予定・伝聞・本人以外の保持を指示します。抽出の summary フィールドと患者コンテキストの原文引用 LLM は変えていません。
- 意味解析の見出しは「薬剤・処方に関する情報」→「薬剤・処方」、「現在の状況（対象投稿時点）」→「状況（投稿時点）」、「未決事項／フォローアップ」→「未決・フォロー」に短くしました。
- 定型文は「要約対象外の情報があります。MCS原文を確認してください。」→「要約対象外あり。原文確認。」、「要約を作成できなかったため内容は未確認です（MCS原文確認）」→「要約未作成・内容未確認（原文確認）」、「対象投稿または文脈が大きすぎるため要約を生成できませんでした」→「入力過大のため要約なし」に短くしました。
- 添付の注記は「対象投稿・文脈に添付2件があります。添付内容は解析していません。」→「添付2件・内容未解析。」に短くしました。件数は従来どおり投稿と文脈の未解析添付数です。
- 保存済みの旧い code_limitations は新しい簡潔な表示へ対応づけて読みます。旧文言を free-text limitations だけに持つ合成・不正データは、従来どおりコード生成の注記とはみなしません。
- 合成の前後例を tests/semantic/test_semantic_concise_wording.py に追加しました。
- 根拠: mcs/semantic/semantic_llm.py、mcs/semantic/semantic_render.py、tests/semantic/test_semantic_concise_wording.py、tests/semantic/test_semantic_summary_security.py、tests/semantic/test_semantic_attachment_context.py、tests/semantic/test_semantic_mandatory_render.py、tests/semantic/test_semantic_notice_contract.py

#### バッチ抽出で旧い契約世代の途中結果を持つ投稿に金融ガードがかからない問題を修正

- 旧い契約世代の途中結果を持つ投稿は、支払い済みの要求と同じ内容を二重に送らないため、準備・送信・採用の各時点で正確なプロンプトを金融ガードに照合します。共有バッチは複数件を1つの別プロンプトにまとめるため、この照合の対象になりません。
- batch の対象を選ぶ既存の判定に、準備時の _superseded_local を加えました。文脈のない1片の本文でも、superseded の投稿は単独経路へ回ります。
- 単独経路ではこれまでどおり、準備・送信・採用で同じプロンプトを照合します。batch の既定値（無効）と、superseded ではない投稿の batch 動作は変わりません。
- 根拠: mcs/extract/llm/extract_llm_prepare.py、tests/extract/llm/test_pending_superseded_contract.py

#### 患者コンテキストの健康観測が大きな走査記録で時間切れになる問題を修正

- 走査レーンと品質状態の集計で、必要な固定項目だけを SQL の JSON 抽出へまとめ、同じ大きな JSON を項目ごとに読み直さないようにしました。
- JSON として不正な行はこれまでどおり invalid_rows にだけ数え、レーン・品質状態には入れません。
- 根拠: mcs/patients/patient_context_refresh_readiness.py、tests/patients/test_context_lane_metrics_observation.py

#### Discord 表示で URL の後の記法を文字として扱う

- URL をそのまま残す範囲を、空白・山括弧・角括弧・縦棒・バッククォート・バックスラッシュを含まない部分までに限定しました。
- 角括弧・縦棒・バッククォート・バックスラッシュをそのまま含む URL は、途中から全角表示になります。この場合、リンクとして認識されるのは記号の手前までです。
- 表示の文字数を変えない全角置換の仕組みは変えていません。
- 根拠: adapters/common/text.py、mcs/notify/presentation/present_discord.py、tests/adapters/common/test_card_buttons_render.py、tests/notify/test_present_transports.py

#### 遠隔アクセス設定の読取りと抽出観測の未確認率を修正

- 遠隔アクセスの再読込判定に使う経路設定の読取りを safe_io.read_regular_nofollow にそろえました。
- meds・symptoms・labs・requests・event_recordsを未確認率の対象に残し、allergiesは未確認数・割合をnullにしました。allergiesは常に未確認候補として保持する仕様のため、割合は検証品質の指標になりません。
- 根拠: mcs/ops/services/service_management.py、mcs/ops/semantic_observe.py、tests/semantic/test_semantic_observe.py、tests/ops/test_remote_access_setup.py

#### 要約が空の投稿が意味解析の保留から抜けない問題を修正

- 要確認で確定する条件は、修復を使った後の要約が空のときと、修復が結果を返さなかったときです。所見は summary_empty_unverified と repair_unavailable を記録します。
- 修復の記録（marker）に結び付いた候補が無い投稿は、保留せずに通常の経路へ戻します（empty_repair_result_missing）。修復は使用済みのまま記録に残るので、要約器は修復なしで1回だけ動きます。修復の結果が大きすぎて要約できなかった投稿は、その回は以前の要約と監査を残して保留し、次の回にこの経路へ戻し、残した要約を監査し直します。marker より後に書かれた候補の meta が読めないときは、これまでどおり保留します。
- 修復の候補の検証は marker に結び付いた候補を対象にします。後から書かれた監査前の候補（pre_audit）があっても、その候補を理由に保留しません。事実が書き直されたときの判定も、marker に結び付いた候補を基準にします。
- 空の要約で比べる以前の監査は同じ指紋で現在の推論版の監査行と、meta が読めない監査行に限ります。同じ入力の監査がこの回が読んだ監査と一致しないときや、meta が読めない監査行があるときは、従来どおり保留します（audit_empty_unverified）。
- 要確認の要約は enforce の通知にも投稿の要約欄にも出しません。通知計画の本文には要確認の理由として「要約を作成できなかったため内容は未確認です（MCS原文確認）」を表示します。対象ごとの通知計画は1件だけ記録し、後の回は保存済みの結果を再利用して、モデルを呼びません。
- 根拠: mcs/semantic/semantic_job_audit.py、mcs/semantic/semantic_summary_stages.py、mcs/semantic/semantic_render.py、docs/specs/semantic-facts-v2-rollout.md

#### 抽出の保留の世代を上げ、保留中の投稿を1回だけ再試行する

- 491da68da（応答形式の判定を対象別にする）、f2220dd8f（抽出QCの2回目）、cc810bff0（呼出しの計測）、79fc85935（呼出しの整理）は保存済みの成功した結果を変えないため、 tests/extract/test_attachment_contract_generation.py の REVIEWED/PINNED の記録だけを更新しました。
- a935bf078 は失敗の経路を変えるため、 extract_llm_source_contract.HOLD_EPOCH を上げています。GENERATION は上げていないので、保存済みのページの抽出が全件やり直しになることはありません。
- 根拠: mcs/extract/llm/extract_llm_source_contract.py、tests/extract/test_attachment_contract_generation.py

#### 夜間の患者コンテキスト走査が Jev の予算待ちで止まらないようにする

- Jev の回路・レビュー保留・利用設定・API キー・日次予算を見る開始前判定を、意味解析の drain と患者コンテキスト走査の lane 2 判定で共有します。
- lane 2 が対象から外すのは、backlog の品質確認が日次予算または回路の回復を待つ場合だけです。レビュー保留・無効・未設定の品質確認は drain がスキップ記録つきで完了できるため、これまでどおり走査より先に処理します。
- 抽出と、ローカルの意味解析で進められるジョブの優先順は変わりません。品質確認のキューと Jev の予算の制限も変わりません。
- 根拠: mcs/extract/llm/extract_llm_resident.py、mcs/semantic/semantic_drain.py、mcs/semantic/semantic_jev_window.py

#### 意味解析の待ち行列で患者の優先を常に有効にする

- 抽出QCの2回目の共通か（lp5-qc-second-local）に含まれる実装上の変更で、意図の記録を分けて残すものです。
- extract_llm_resident の夜間レーンの実行で prioritize_patients は常に True になり、最古優先の回でも到着順の回でも患者の活動順が効きます。
- クラウド経路が開いている回に1回の処理件数を広げる仕組みはなくなり、件数は経路の有無にかかわらず同じです。
- 根拠: mcs/extract/llm/extract_llm_resident.py、tests/semantic/test_semantic_cloud.py

#### ローカルLLMとクラウド判定の共通処理を集約

- ローカルLLMの構造化呼出しを local_llm.formatted_chat に集約し、応答形式の段階・endpoint と model ごとの記憶・受理判定・固定の結果コードを共通にしました。
- 抽出・意味解析・患者コンテキストの出力契約と再試行条件は変えていません。抽出世代番号は変わりません。
- 意味解析のプローブ記憶はプロセス内でも endpoint と model ごとになり、別モデル・別サーバーの判定が混ざりません。
- cloud_profile_contract.resolve_runtime_profile が ordered と plain の2段解決を担い、cloud mode の判定は mcs/llm/cloud_mode.py に置きます。
- 患者コンテキストのローカル呼出しは mcs.patient_context の BACKLOG 受付経路を使い、抽出・意味解析と同じ共有枠の判定を受けます。
- 根拠: #851、mcs/llm/transport/local_llm.py、mcs/llm/cloud_profile_contract.py、mcs/llm/cloud_mode.py、mcs/extract/llm/extract_llm_provider.py、mcs/semantic/semantic_transport.py、mcs/patients/patient_context_quality_controller.py

#### 入力が変わった患者概要が過去の品質不合格で公開されない問題を修正

- 概要の過去の不合格は、資料・事実・状態を結び付けた input_key が今回の入力と同じものだけに数えます。資料や事実が変わった後の概要は、品質確認を待たずに公開できます。
- 同じ input_key の不合格より後に、同じ input_key の合格が保存されていれば、その不合格は解消済みとします。合格より後に同じ入力の不合格があれば、再び公開を止めます。
- 品質不合格の記録が壊れている、または input_key を証明できない場合は、公開を止める側に倒します。
- 概要の表示と公開判定では、保存形式を増やさずに今の入力から input_key を作り直して照合します。同じ資料集合を患者全体の従来表現と source_scope 付き表現のどちらで記録した不合格も、同じ臨床入力のものとして照合し、表現の差だけで不合格を見落としません。原文の品質確認（purpose=source）の判定は変えません。
- 根拠: mcs/patients/patient_context_quality_receipts.py、mcs/patients/patient_context_refresh_save.py、mcs/patients/patient_context_refresh_sources.py、mcs/patients/patient_context_refresh_readiness.py、tests/patients/test_patient_summary_quality.py

#### クラウドのキー欠落や期限切れで保留が止まり続ける問題を修正

- 抽出・意味解析・添付・患者コンテキストが使うクラウド単位の終了判定を cloud_request_guard の共通判定へ集約し、未決・保持・解除を同じ規則で決めます。
- key_missing・env_file_missing・expired を確定的な停止として扱います。私有ファイルの権限・形式・読取りの問題は欠落の証明にならないため、従来どおり保留します。
- 結果が確定した要求と、応答のなかったことが確定した要求だけを置き換えます。結果の行がなく送信結果が不明な要求は保留を続け、二重送金や二重採用を避けます。
- 分割された抽出要求では、同じ入力へ結び付く済みの chunk をまとめて終えます。別の入力や別の単位の予約は終えません。
- 添付ページでは、独立OCRジョブが新しい送信を行わずに旧クラウド要求の終了だけを照合し、既存のローカル解析へ戻します。
- クラウドの QC 再抽出が置き換わったときは試行終了の記録を残し、ローカルの周回が同じ投稿を完了させます。クラウド専用の周回はローカルモデルを実行しません。
- 予約・結果・費用集計の行は変更せず、superseded_local の処分記録だけを追加します。2026-12-03 の停止理由の分類と手動再開の契約は変えません。
- 根拠: #851、mcs/llm/cloud_request_guard.py、mcs/llm/cloud_inference.py、mcs/llm/admission/cloud_send_admission.py、mcs/extract/llm/extract_llm_prepare.py、mcs/extract/llm/extract_llm_runner.py、mcs/extract/llm/extract_llm_qc.py、mcs/extract/llm/extract_llm_errors.py、mcs/semantic/semantic_transport.py、mcs/extract/attachment_extraction.py、mcs/extract/attachment_inference.py、mcs/ops/mcs_ocr.py、mcs/patients/patient_context_refresh_unit.py、mcs/extract/llm/extract_llm_selection.py、mcs/extract/llm/extract_llm_resident.py、mcs/extract/llm/extract_llm_pass_guards.py

#### 抽出QCの2回目をローカルだけの環境でも完了できるように修正

- QCの2回目は共通の抽出処理で選ばれます。クラウド専用レーンだけの処理ではなくなり、ローカルで採用・失敗の確定まで行います。2回目の記録は meta.qc_fix.attempt=2 です。出力形式・採用の証拠・抽出世代番号は変えていません。
- 再開できるクラウドの2回目が開いている間は、ローカル処理がその有料の試行を横取りしません。終わったクラウドの2回目や、現在の抽出・revisionに結び付かず再開できない記録は、2回目の終了の証拠として扱います。
- 本文1つにつき1回というクラウドの費用上限は、クラウドへ送るときだけ適用します。通常の再抽出としてクラウドへ送ったことがある本文でも、その送信がQCの2回目でなければ、2回目はローカルで行えます。QCの2回目を新たにクラウドへ送る場合は従来どおり同じ本文の送信済み枠を使い切った後は送りません。
- mcs view qc の followup_state は cloud_reextract_pending から second_reextract_pending に変わります。確認候補は2回の自動再抽出の後も指摘が残る抽出で、誤りと確定したものではありません。
- 患者の活動順の抽出処理はクラウドの鍵やmodeの有無に依存しなくなりました。
- 添付ページのクラウド処理は新規送信を再開しません。以前の予約が所有する単位だけを再訪し、支払済み結果の回収または保留を行います。
- 根拠: #851、mcs/extract/llm/extract_llm_qc.py、mcs/extract/llm/extract_llm_selection.py、mcs/extract/llm/extract_llm_runner.py、mcs/extract/llm/extract_llm_provider.py、mcs/extract/llm/extract_llm_pass_guards.py、mcs/extract/llm/extract_llm_resident.py、mcs/extract/attachment_inference.py、mcs/llm/cloud_backlog.py、mcs/views/view_qc.py

#### 意味解析をキーなしでもローカルで既定実行

- semantic.modeを省略した場合は、Jevキーの有無や施設確認の保留にかかわらずローカル意味解析をassistとして実行します。project_idsも省略した場合は従来どおり全対象です。
- semantic.judge=jevのままJevキーがない環境では、外部確認を行わずSKIPPEDとして記録します。semantic.judge=localは従来どおり任意のopt-inです。
- canonical候補指紋から、意味解析クラウド送信のprovider・モデル・プロファイル等の送信契約を外しました。送信に使うコード自体は引き続き指紋に含まれます。
- 意味解析クラウドlaneの送信可否をsemantic_transport.cloud_lane_admissionに集約し、選択時と実行前の再確認で同じ判定を使います。worker/summaryの送信可能状態はcloud_send_capabilitiesに集約しました。
- キーがない新規導入で意味解析が一度も動かない状態と、キーの追加・除去でcanonical承認が外れる状態を合成データのテストで再現し、両方が起きないことを確認しました。
- 根拠: #851、mcs/semantic/semantic_policy.py、mcs/semantic/semantic_candidate.py、mcs/semantic/semantic_transport.py、mcs/semantic/semantic_drain.py、mcs/semantic/semantic_due_selection.py、mcs/ops/diagnostics/environment_diagnostics.py、mcs/ops/setup/setup_wizard.py

#### Jev形式の確認をローカルLLMで行う選択肢を追加

- ローカル判定器はJSON以外・回答欠損・確率不正・切断出力を合格にせず、既存のJev回答検証で失敗として扱います。
- 外部Jevの日次要求上限・送信レビュー・回路はTypeSafeへの送信にだけ適用し、ローカル判定は既存のローカルLLM実行枠とジョブ期限で制御します。
- 患者コンテキスト品質確認では、ローカル判定でも未回答の再問を防ぐ論理予約を残しつつ、外部Jevの消費量とは分けて記録します。
- 患者コンテキストの消去では、ローカル判定の品質確認の論理使用記録を外部Jevの当日消費へ引き継がずに消去します。
- 完全合成の評価資産を使うoffline比較を追加しましたが、実Jev・実ローカルLLMにはアクセスしていないため、実モデルの精度同等性を示す証拠ではありません。
- 世代番号（GENERATION・PINNED・SCAN_GENERATION・SUMMARY_GENERATION・HOLD_EPOCH・RETRY_GENERATION・QA_VERSION）は変更していません。
- 根拠: #851、mcs/semantic/semantic_local_jev.py、mcs/semantic/eval/local_jev_eval.py、mcs/semantic/semantic_policy.py、mcs/patients/patient_context_quality_controller.py、mcs/semantic/semantic_drain.py、mcs/patients/patient_context_reset.py

#### 通知カードの表示処理を共通経路に集約

- 処理状態ヘッダーの prefix、表示対象の実行経路、状態ごとの短い記号、文字列への展開を1つの表示モデルにまとめ、Slack・Discord・LINE WORKS が同じ結果から描画します。
- 実行経路の公開ロゴURLの対応づけを接続の共通部にまとめ、Slack の image/context、Discord の thumbnail、LINE WORKS の Flex icon が同じ対応を使います。
- 状態ラベルの表と visible_providers・provider_sequence の検証を共通関数にまとめ、表示順の検査が接続先と配送部でずれないようにしました。
- 表示版1〜4の合成カードについて、Slack・Discord・LINE WORKS・文字列表現の出力を固定するテストを集約前に追加し、集約後も同じ出力であることを確認しています。
- 根拠: #851、mcs/notify/processing_route.py、mcs/notify/notify_part_order.py、adapters/common/provider_assets.py、adapters/common/spec.py、adapters/slack/presentation.py、adapters/discord/cards.py、adapters/lineworks/cards.py、tests/notify/test_display_consolidation_freeze.py

#### 再処理の滞留で患者コンテキスト走査が進まない問題を修正

- 患者コンテキストの走査が譲る意味解析は、health の user_facing_pending と同じく `semantic_due_selection._ARRIVAL_FIRST_SQL` で通知対象の新着と判定される job だけにしました。`reprocess_only` かつ `notification_free` の再処理だけの滞留では、走査の開始・継続・レーン2参加を止めません。
- 走査前と完了した単位の後の判定、レーン2の参加判定で同じ数え方を使います。走査時間の上限（直近1時間の lane 時間の70%）と1サイクル最大8回の制限、新着の抽出を優先する規則は変えません。
- 抽出QCの job は患者コンテキストの走査が譲る相手に含めません。通常の抽出・semantic/QCの処理順そのものは変えません。
- 根拠: mcs/extract/llm/extract_llm_resident.py、tests/extract/llm/test_resident_lane_fairness.py、docs/specs/patient-context.md、docs/guides/USER_GUIDE.md

#### 繰り返し届く更新通知を日次で安全にまとめる

- 日次要約の対象はupdate_noticeのavailable・applied・recovery_completedで、notice_code・本文・対象版が同じものだけです。失敗、復旧要、ロールバック、配送照合保留、薬剤マスター変更、不明な種類は近似の運用区分として即時のままです。
- まとめた通知にはJSTの同日にすでに登録されていた件数を含めます。後続の重複行は消さずsuppressedとして残るため、送信履歴と件数を後から追えます。
- health_watch系は既存のepisode dedupを使い続けるため、この集約では変更しません。
- 集約の判定は送信直前にoutboxを短くロックし、payload・状態・予定時刻が変わっていた場合は送らず次回へ任せます。
- 根拠: #530、mcs/notify/notify_ops_aggregation.py、mcs/notify/notify_flush.py、mcs/notify/notify_system_text.py、mcs/ops/diagnostics/environment_diagnostics.py、tests/notify/test_ops_aggregation.py

#### 別の入力で修復済みの患者でも、概況のローカル修復と支払い済みの候補の再利用を止めないように修正

- 概況の修復で、患者の別の入力の修復が使用済みかどうかの判定を、同じ入力の候補の再利用とローカル修復（外部AIが off のとき）の後ろへ移しました。有料の送信の前では、これまでどおり保留にします。
- 外部AIが off で、同じ入力の修復を使用済みなのに候補が残っていない場合は、保留ではなく cloud_off（外部AIの再開待ち）になります。
- 原文の修復が保留になった理由を、品質確認の記録（quality_detail）に分けて残します。別の入力の修復が使用済み（repair_other_spent）、監査の根拠が未確定（repair_evidence_unresolved）、修復の記録の見出しがないのに作業か予約が残っている（repair_headerless_work）の3つです。これまではどれも repair_evidence_held でした。この記録は処理の観測（各回の結果）に残り、原文の走査の行には保存しません。
- 原文の修復を1つの原文につき1回に限る判定（other_repair_spent）は変えません。ローカルの修復も使用済みとして数えます。
- 根拠: #874、mcs/patients/patient_context_quality_controller.py、mcs/patients/patient_context_refresh_state.py

#### クラウドを使わなくても、品質確認で不合格になった原文をローカルで修復するように変更

- 修復のヘッダと区画に担い手の印（repair_backend: "local"）を付け、予約と回答の証拠を持たない版として保存します。印と予約が混ざった行は、どちらの向きでも不正として読みません。
- 修復の担い手は最初に決めた側に固定します。外部AIを戻しても、ローカルで始めた修復は外部AIへ送りません。
- 外部AIが off の間の担い手は、走査と同じ停止理由の分類で決めます。一時的な理由で患者に外部AIが指定されている間は待ち、それ以外はローカルで修復します。
- 修復の識別値は、今の経路ではなく修復する走査の出所から作ります。
- 外部AIの修復が途中の原文は、従来どおり外部AIの再開を待ちます。区間をすべて終えた修復は、修復の識別値を走査の出所と照合するので、外部AIを止めた後も採用の候補になります（これまでは保留のまま止まっていました）。
- 不合格の候補は元の原文と同じく概況から外したままにします。
- 1つの原文の修復は1回までです。区間ごとの試行は3回までで、入力から決まる失敗はすぐ保留にします。
- ローカルで修復した行は会計の受領を持たないので、受領の保持の対象にしません。
- 修復の再開の規則の版（SOURCE_REPAIR_RULE）を3から4に上げます。修復の識別値の作り方と、区間を終えた外部AIの修復を外部AIなしで採用する規則が変わったためです。適用後、保留になっている原文はそれぞれ1回だけ品質確認の順番（lane C）を通り直し、保存済みの回答と修復の行で決着します。このとき、回答済みの確認をJevへ送り直すことも、ローカルのLLMを呼ぶこともありません。ただし、区間を終えた外部AIの修復はここで採用の候補になり、まだ確認していないその候補の確認（1〜数ページ）だけはJevへ送ります。
- 根拠: #851、#874、mcs/patients/patient_context_quality_controller.py、mcs/core/patient_context_artifacts.py、mcs/core/history_retention.py

#### ローカルで走査した区間が途中位置より先に残っていても、原文を保留にせず走査し直すように修正

- 走査の途中位置より先に残った区間を外すのは、処理先が指定されていないローカルの経路の区間だけです。外部AIの経路でローカルに切り替えて続けている区間（local_fallback）も、これまでどおり保留にします。
- 外す前に run lock を取り、同じトランザクションの中で、原文と走査の途中位置がまだその区間の手前にあることを確かめます。途中位置が先へ進んでいれば何も外しません。run lock を取れなければ、その回は待機（run_lock）にします。
- 外した区間の行は invalidated として残り、その区間を走査し直した保存で置き換わります。外した回はLLMを呼ばず、次の回に走査します。
- 原文の確認で読み取り中の変化（patient_context_artifact_changed）だけを待機（patient_context_source_changed）にします。引用の照合の不一致（patient_context_audit_mismatch）などは、これまでどおり失敗です。
- エラーコードの登録簿の検査は、ValueError を返す補助関数（return ValueError(...)）のコードも対象にします。
- 患者コンテキストの成果物が壊れているときの理由は、これまで記録に ValueError とだけ残っていました。これからは patient_context_artifact_invalid と記録します。
- 根拠: #874、mcs/patients/patient_context_refresh_work.py、mcs/patients/patient_context_refresh_state.py、mcs/core/error_codes.py

#### 復旧ツールの通知で定期まとめのチャンネルも患者側として扱う

- 通常の通知と同じく、患者側にSlackの送信先があるときはシステム通知の送信先が別の場所だと確かめられた場合だけ送ります。この確認に定期まとめの送信先を加えました。
- 復旧ツールの判定は通常の通知より慎重寄りで、定期まとめの設定値がそのまま使えない場合も患者側として扱います。
- 根拠: deployment/recovery/mcs_recovery_services.py

#### 自動公開の必須設定をidentifyへ渡し、不足を開始前に識別

- identifyは公開開始前に必須値の形式を検査し、値そのものをログへ出しません。
- 受入hintとacceptance artifactを取得するstepへ、検証closureと公開toolchainのSHA256もvariableまたはsecretから渡します。
- tag CIの成功確認、tagとSHAの照合、Releaseの下書き確認、中央の再照合は変更していません。
- 根拠: .github/workflows/release-publish.yml、scripts/development/check_release_publish_config.py、tests/meta/test_release_publish_config.py

#### 一部の項目を捨てて完了した原文走査を、試し直しの合図が変わったとき自動で作り直す

- 作り直しの途中の行は専用の artifact kind に置き、通常の走査選択・監査・概況生成からは見えません。完了して引用検査と必要な品質確認を通り、捨てた項目数が現在の走査より厳密に減った場合だけ、1つのトランザクションで新しい通常行へ昇格します。
- 昇格では古い active の走査とチャンクを物理削除せず invalidated の履歴として残し、隠し行のチャンク内容・unit_key・chunk_key を保ったまま通常行へ写します。品質確認の PASS レシートが同じ入力に対応付く形を維持します。
- 作り直しは失敗走査の再試行と未走査の原文より低い優先度です。患者をまたいだ選択では、通常作業のある患者を先に選び、通常作業がない場合だけ作り直し専用の患者へ戻ります。
- クラウド履歴のある入力では、作り直しにも通常走査と同じ unit_key を使います。昇格前のローカル実行は active が参照する有料レシートを supersede せず、同じ有料入力を再送しない既存の保護をそのまま通ります。
- 根拠: #866、mcs/patients/patient_context_refresh_state.py、mcs/patients/patient_context_refresh_sources.py、mcs/patients/patient_context_refresh_readiness.py、mcs/patients/patient_context_refresh_work.py、mcs/patients/patient_context_refresh_save.py

#### クラウドの mode を切り替えるだけで意味解析の承認が無効になる問題を修正

- 指紋から外した値: クラウドの mode、患者範囲（project_ids・exclude_project_ids）、費用上限、semantic_backlog_until の日時、キーの有無、施設確認の記録。指紋を作るときにキーと施設確認の記録を読まなくなります。
- 指紋に残す値: provider が auto なら provider_order の順に全 provider、provider を指定したときはその provider、モデルを明示したときはそのモデルの provider について、backlog・quality_repair ごとの provider・モデル・effort・プロファイル・出力上限です。
- 料金表の版（price_version）は契約から外れます。料金表はコードの指紋に入っているため、料金表を変える更新ではこれまでどおり指紋が変わります。
- 意味解析のクラウド経路を計画していない設定（routes に semantic_backlog がない、または semantic_backlog_until を書いていない）では、これまでどおりクラウドの値は指紋に入りません。
- provider の設定を分けて保存している環境（data/provider_settings）では、設定の読込みがキーと施設確認で選んだ provider のモデル・プロファイルだけを読み込みます。そのため、キーの登録・削除で選ばれる provider が変わると、指紋が変わることがあります（コードから読んだ推測で、実環境では確かめていません）。mode の切替えだけでは、施設確認で許可されていない provider がある場合を除き、選ばれる provider は変わりません。
- 抽出の世代番号、自動保留の contract、添付抽出の入力識別子は変わりません。
- 根拠: #875、mcs/semantic/semantic_candidate.py、mcs/llm/cloud_profile_contract.py、docs/specs/SEALED_CANDIDATE_EVALUATION.md

#### Slackチャンネル種別の診断警告

- 公開チャンネルでは非公開チャンネルへ移す警告、種別未確認では未確認である警告、外部共有では送信保留中である警告が出ます。非公開チャンネルとDMでは警告は出ません。
- 記録がない、現在の設定と一致しない、または読めない場合は問題なしとは表示しません。
- 新しい記録ファイル data/slack_state/channel_kinds.json が増えます。チャンネル名・患者名・本文・トークンは保存しません。
- 根拠: adapters/slack/channel_kind_store.py、adapters/slack/delivery.py、adapters/slack/standalone.py、mcs/ops/setup/setup_check_warnings.py、mcs/ops/mcs_setup.py、docs/guides/compliance/RISK_ASSESSMENT.md

#### 更新中の gateway 再起動と重なる通知の送信を延期

- 定期処理は起動時に加えて、run.lock を取得した直後にも gateway 再起動要求の有無を確認します。更新処理が run.lock を保持したまま再起動要求を出すため、ロック待ちの間に要求が記録された場合も送信開始前に確実に待機します。
- 再起動が supervisor_restart_verified と記録された後の定期処理では、保留中の更新通知をこれまでどおり1回だけ送信します。送信開始後に結果が不明になった通知の安全側の扱いは変えていません。
- 再起動と重ならない原因では、更新後の通知が保留になることがあります。その場合は取り下げてください。
- 根拠: mcs/ingest/run_check.py、tests/ingest/test_gateway_restart_pause.py

#### 旧policyの監査で空要約の再処理が保留され続ける問題を修正

- 別policyと証明できる監査行は、現在policyの空要約監査を止めません。
- policy_fingerprintを読めない監査行は、これまでどおり直前監査候補に含めてfail-closedを維持します。
- summary_not_sentの1時間backoffはJev再消費を防ぐ既存設計のため変更していません。
- 合成テストはtests/semantic/test_optional_empty_summary.pyに残しています。
- 根拠: mcs/semantic/semantic_job_audit.py、tests/semantic/test_optional_empty_summary.py

#### 別入力の修復消費でローカル原文修復が止まる問題を修正

- cloud.mode=offやスコープ外でローカル修復へ進む場合、別入力の修復消費はローカルmodel呼出しを止めません。
- 新しい有料クラウド修復の予約時には、これまでどおり別入力の消費を確認して二重消費を防ぎます。
- 合成テストはtests/patients/test_context_local_source_repair.pyに残しています。
- 根拠: mcs/patients/patient_context_quality_controller.py、tests/patients/test_context_local_source_repair.py

#### cloud.mode=offの再スキャンが有料履歴確認で止まる問題を修正

- mode=offでlocal判定になった再スキャンは、guard_local_inputへallow=Trueを渡してローカル処理へ進めます。
- クラウド利用中または一時的な停止では、未昇格の再スキャンは従来どおり厳格な有料履歴確認を使います。
- 合成単位テストはtests/patients/test_context_local_roles.pyに残しています。
- 根拠: mcs/patients/patient_context_refresh_unit.py、tests/patients/test_context_local_roles.py

#### 再処理backlogで未着手の意味解析が遅れる問題を修正

- 再処理job同士では、患者優先度を保ったままattempts=0のjobをattempts済みのjobより先に選びます。
- 通知を伴う通常jobと再処理jobの既存の優先順、患者優先度、active/archiveの交互選択は変えていません。
- reprocess_reasonsが空配列でもキーを残すため、再pendingの理由記録が暗黙に消えません。
- 合成テストはtests/semantic/test_reprocess_lowest_priority.pyとtests/semantic/test_inference_reprocess.pyに残しています。
- 根拠: mcs/semantic/semantic_due_selection.py、mcs/core/ledger/ledger_semantic_sources.py、tests/semantic/test_reprocess_lowest_priority.py、tests/semantic/test_inference_reprocess.py

#### 患者コンテキストの健康観測が tick では時間切れになる残りの問題を修正

- 抽出済みかどうかの判定で、厳密な版の一致が決まっている行には版の書式や JSON の形の確認を重ねて行わないようにしました。判定の意味は変わりません。
- 抽出不足のやり直しが要るかの判定で、事実の数が閾値に達した時点で数えるのをやめるようにしました。閾値未満の数え結果はこれまでと同じです。
- 大きな合成データで修正前後の件数が一致することと、観測の上限時間内に終わることを確かめる回帰テストを足しました。
- 根拠: mcs/core/extraction_predicates.py、mcs/extract/llm/extract_llm_qc.py、mcs/extract/llm/extract_quality.py、tests/ops/test_patient_context_observation.py

</details>

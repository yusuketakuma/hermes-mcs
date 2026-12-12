# 事業継続計画（BCP）

> この文書は、hermes-mcs を導入した Mac の停止・紛失・ランサムウェア感染に備える施設向けの事業継続計画（BCP）の素案と、暗号化バックアップの外部保存先を選ぶための確認記録です。
> この文書は法的助言ではありません。最終判断は施設の責任者・所有者が行い、必要に応じて顧問弁護士・個人情報保護の担当者・所管官庁へ確認してください。
> 公開資料の確認日は、個別に別記しない限り **2026-12-07** です。患者情報・実投稿・実名は記載しません。

## 1. 承認欄と責任者

企画管理編 11-① は、非常時の対応方針と通常時への復旧計画を含む BCP を策定し、経営層の承認を得ることを求めます。次の欄は施設が記入するまで未承認です。ここに既定値は置きません。

| 欄 | 記入 |
|---|---|
| BCP を承認する経営層の責任者（役職・氏名） | 【所有者が記入】 |
| 医療情報システム安全管理責任者（役職・氏名） | 【所有者が記入】 |
| BCP の運用責任者（役職・氏名） | 【所有者が記入】 |
| 代替 Mac の調達・初期設定の責任者 | 【所有者が記入】 |
| 鍵・バックアップ媒体・SHA receipt の保管責任者 | 【所有者が記入】 |
| 承認日・施行日・次回見直し日 | 【所有者が記入】 |
| 版・変更内容・承認記録の保管場所 | 【所有者が記入】 |

## 2. 前提と記録の位置づけ

- 連絡の正本は MCS 本体です。hermes-mcs は投稿の複写、整理、通知、検索の補助であり、hermes-mcs が止まっても MCS 本体での連絡を止めない運用にします。
- MCS 訪問薬剤管理の台帳（`data/homecare.db`）は現時点では薬剤服用歴の補助記録です。正本はレセコン・電子薬歴です。#439 で薬歴の正本として使う段階になったら、保存期間・真正性・見読性・保存性の要件を、台帳本体だけでなくバックアップ・復元・世代保持へも当てはめ直します。その要件や期間をこの文書では決めません。
- 暗号化バックアップの技術手順、policy、receipt、escrow-key drill、端末喪失後の held restore、配送再開の承認境界は [BACKUP.md](BACKUP.md) が正本です。本書は経営判断・連絡・体制・法令対応に絞り、コマンドの細部は複写しません。
- 復旧しても通知再開は自動ではありません。[BACKUP.md](BACKUP.md#consent) の `plan → approve → resume` と責任者の判断を経るまで、配送保留を解除しません。

## 3. Mac が止まったときの連絡継続手順

| 段階 | 手順 | 判断・記録 |
|---|---|---|
| 検知 | 外部死活監視の途絶警報（設定した場合）、健康監視の警報、通知停止、Mac の電源・ネットワーク・ログイン不能を確認する | 発見者・発見時刻・影響範囲を業務日誌へ残す |
| 初動 | 連絡業務は直ちに MCS 本体へ切り替える。施設が承認した端末とアカウントで MCS にサインインし、未読・依頼・患者スレッドを直接確認する | hermes-mcs の通知が届かないことを「投稿がない」意味にしない |
| 役割分担 | 当番職員が MCS 本体を監視し、責任者が停止原因の切り分けと復旧を指揮する | 確認間隔【所有者が決める】、当番【所有者が決める】 |
| 周知 | 施設内の連絡手段で「hermes-mcs 停止中は MCS 本体を直接確認する」ことを周知する | 患者情報を私用 SNS・個人メールへ転記しない |
| 代替記録 | 電話・FAX 等で受けた緊急連絡は、施設の既存の業務日誌・MCS 本体の手順で記録する | hermes-mcs 停止中の未収集分は復旧後に取得できるとは限らないと扱う |
| 復帰 | Mac の復旧後、収集の再開、配送保留の解除、通知の再開を分けて確認する | 復旧承認者【所有者が記入】、承認日時、確認した証拠を残す |

外部死活監視は任意のつなぎ策です。`health.heartbeat_url` を設定した場合だけ、未読収集の snapshot を取れた tick から監視サービスの URL へ本文なし GET を送り、途絶えたことをそのサービスが警報に変えます。MCS は合図に患者情報・患者件数・hostname を足さず、URL にもそれらを入れない運用が前提です。設定がなければ送信しません。監視サービスの契約、ping の許容欠測、警報を受ける人と手段（メール・電話・別チャット等）は所有者が決めるまで未決です。患者の通知と同じ手段だけに依存しないようにしてください。

MCS 本体そのものが使えない場合の医療・介護連絡は、このソフトウェアでは代替できません。施設全体の BCP で、電話・FAX・訪問・他拠点との連絡手順を別に定めてください。

## 4. 復旧目標（所有者が決める値）

次の値は施設の規模、代替機材、保存容量、MCS 利用状況で変わるため、所有者が決めるまで空欄のままにします。本書は既定値を提案しません。

| 目標 | 所有者が記入する値 | 測定の起点・終点 |
|---|---|---|
| MCS 本体による連絡継続へ切り替える時間 | 【例ではなく所有者決定】 | Mac 停止を確認してから当番が MCS 本体で確認を始めるまで |
| 代替 Mac で収集を再開する時間（RTO） | 【所有者決定】 | 停止確認から、復元 DB の承認後に収集が再開するまで |
| 許容する最大データ損失（RPO） | 【所有者決定。`max_rpo_seconds` と整合させる】 | bundle 作成時刻と最後の正常 run 時刻の差 |
| 配送保留を解除できるまでの時間 | 【所有者決定】 | 復元配置から `approve → resume` と通知経路の確認が終わるまで |
| ローカル AI を含む通常機能へ戻る時間 | 【所有者決定】 | 代替 Mac でモデル・サービス・監視が通常構成に戻るまで |
| 代替 Mac の調達時間 | 【所有者決定】 | 調達判断から施設管理下の Mac が使えるまで |
| 外部保存からの取出し時間 | 【所有者決定】 | 保存先への操作開始から bundle と独立 receipt が揃うまで |

RPO はバックアップ間隔だけでなく、端末交換・復元・検証の所要時間も含めて決めます。[BACKUP.md](BACKUP.md) の `max_rpo_seconds` は owner policy の必須値であり、期限を超えた復旧点は復元に使えません。

## 5. 新しい Mac への復元の流れ

詳細な実行条件は [BACKUP.md の端末喪失後の鍵回復と held restore](BACKUP.md#lost-terminal) に従います。BCP としての順序は次のとおりです。

1. **旧 Mac を保全する。** ランサムウェア・不正アクセスが疑われる場合はネットワークから切り離し、電源・証拠・ログの扱いを責任者が決めるまで再インストール・消去・上書きしません。調査中の旧 Mac を復元先に使いません。
2. **復旧世代を選ぶ。** 通常は検証済みの最新世代を使います。ランサムウェアでは、感染・侵害が始まる前の世代を使います。感染時刻が不明な場合は、侵害後に作られた可能性のある世代を無条件に信頼せず、独立 SHA receipt・bundle 作成時刻・DB 最終正常 run・監視記録を照合して責任者が世代を決めます。`max_rpo_seconds` を超えた世代は通常経路では開けませんが、[BACKUP.md](BACKUP.md) の `--allow-expired-generation --confirm-human --reason` の経路で、失われる範囲のプレビューを確認したうえで復元できます。BCP で選ぶ世代と実際に復元できる世代を復元訓練で一致させます。
3. **新しい Mac を用意する。** 施設管理下の macOS アカウント、FileVault、OS 更新、必要な Python・コード・OpenSSL を準備します。[BACKUP.md](BACKUP.md) のとおり、導入手順をそのまま最後まで実行して常駐サービスや配送まで自動再開させません。
4. **暗号化 bundle・独立 SHA receipt・外部 escrow 鍵・承認済み policy を揃える。** どれか欠けた場合はこの復元経路を進めません。
5. **新しい Mac の新しい空の領域へ復元する。** **現行の live Mac や live DB を復元で上書きしません。**復元 CLI も既存 `data/ledger.db` を置換しません。必ず新規ディレクトリで検証し、配置後も同意待ちで止めます。
6. **drill → restore → plan → approve → resume の順に進める。** `restore` の成功は通知再開や原本上書きの許可ではありません。損失範囲、配送 journal、収集再開後の二重通知リスクを責任者が確認します。
7. **縮退運転か通常運転かを記録する。** 6節の縮退運転を使う場合は、利用できない機能と通常機能へ戻す条件を承認記録に残します。
8. **事後検証する。** 失われた範囲、連絡継続の実績、RTO/RPO、鍵と receipt の保管、報告要否、再発防止を経営層へ報告し、BCP と規程へ反映します（企画管理編 11-⑨）。

## 6. 代替 Mac での縮退運転

代替 Mac の容量・メモリが不足する場合でも、連絡確認を止めないことを優先します。次のどちらを使うかは責任者が決めます。

- **小さいモデルで動かす**: installer の自動選択の下限は Qwen3.5-9B です。明示する場合の設定名と条件は [INSTALLATION.md](INSTALLATION.md) のモデル選択表を確認します。処理速度・RAM の正式な下限は未測定なので、代替 Mac での利用可否を実機で確認してから通常運用へ戻します。
- **`--no-llm` で導入する**: モデル取得と AI 常駐の設定を省略します。これは AI の処理が利用可能になる指定ではありません。収集・保存・通知などの基本経路は継続できますが、要約・抽出などローカル推論が必要な機能は縮退します。外部 AI を非常時の代替に使う場合も、事前の契約・同意・周知・送信確認を別途満たしている場合に限ります。

縮退運転中は「要約なし・抽出候補なし」を表示や引継ぎで明示し、通知が原文確認の代替にならないことを周知します。復元直後の配送保留は、縮退運転を選んだことだけでは解除しません。

## 7. 新しい Mac で入れ直す認証情報の一覧（値は書かない）

値そのものはこの文書にも運用記録にも書きません。保管場所、更新日、保管責任者だけを施設の台帳に記録します。

| 区分 | 新しい Mac で必要なもの | 保管・再発行の確認 |
|---|---|---|
| macOS | 管理者アカウント、FileVault 解除手段、必要なら Apple ID / MDM の復旧手段 | 施設の端末台帳と鍵保管場所【所有者が記入】 |
| MCS | ログイン ID・パスワード、二要素認証を使っている場合はその復旧手段、Chrome profile の再ログイン権限 | 値は Keychain・施設の認証情報管理に保管。MCS 運営会社の再発行手順【所有者が確認】 |
| バックアップ | 旧世代用の外部 escrow 鍵、独立 SHA receipt、承認済み policy、保存先へのアクセス手段 | escrow 鍵と receipt は暗号化媒体と分ける。アクセス権者【所有者が記入】 |
| 通知 | Slack app / Discord bot / LINE WORKS Bot の token、client secret、signing secret、workspace / channel / 権限 | 値は書かず、再発行できる管理者と手順を台帳へ記入 |
| 外部 AI | Anthropic / OpenAI / TypeSafe Jev の API key、組織・契約、予算設定 | 値は `.env` や公開文書へ書かない。停止・再発行の管理者を記録 |
| 死活監視 | ping 用 URL、監視サービスの管理権限、警報の受取人と手段 | URL は秘密として扱い、再発行できる管理者と警報経路を台帳へ記入。サービスと受取人は所有者が決める |
| ローカル連携 | Tailscale または同等のリモートアクセスを使う場合の再認証手段 | 患者画面の公開範囲と認証条件を再確認 |
| 外部保存先 | クラウドまたは外部媒体の管理者アカウント、MFA、write-only / upload 用の資格情報、read-only / restore・HEAD 用の資格情報、Object Lock / retention 設定の参照権限 | 保存先は施設の自前契約と最終契約に従う。write-only と read-only を分け、write-only 鍵で restore はできない |
| 証明・承認記録 | 外部送信確認、BCP 承認、backup policy、過去の復元訓練記録 | 端末と独立した場所に写しを保管 |

## 8. 侵害後の鍵の扱い

- 鍵の import・置換・rotation・既存鍵の再表示を行う CLI はありません。
- 侵害された Mac の Keychain にあったバックアップ鍵は、漏えいの有無を確定できなくても **漏れたものとして扱います**。
- 新しい Mac では、侵害後の今後のバックアップ用に `keygen` で新しい鍵と新しい外部 escrow を作ります。新しい鍵は過去の bundle を復号できません。
- 古い世代を開く必要がある場合は、古い鍵を新しい Mac の Keychain へ登録せず、外部 escrow から取り出した古い鍵を [BACKUP.md](BACKUP.md#escrow-drill) の `--key-fd` 経路で一時的に使います。古い鍵を shell 変数・平文ファイル・共有ログへ置きません。
- 侵害された Mac で使っていた通知・AI・MCS・保存先の認証情報も、バックアップ鍵とは別に失効・再発行の要否を確認します。失効や再発行の可否は各サービスの契約と管理画面に依存します。

## 9. 連絡体制図と連絡先

[サイバーセキュリティ対策チェックリスト][mhlw-checklist] 3① のため、組織内と外部関係機関の連絡体制を1枚で示します。電話番号・メールアドレスは最新の公式ページと施設の契約で確認し、未記入のまま運用しません。

```text
発見者（職員）
  └→ 医療情報システム安全管理責任者
       ├→ 経営層 / BCP承認責任者
       ├→ 施設内当番・MCS本体による連絡継続チーム
       ├→ 本システムの提供者 / 保守委託先
       ├→ 厚生労働省（医療情報連携担当参事官室）
       ├→ 都道府県警察（サイバー被害110番等）
       ├→ 個人情報保護委員会（漏えい等報告）
       └→ 顧問弁護士・損害保険・保存先事業者（契約がある場合）
```

| 相手 | 役割 | 主連絡先 | 副連絡先 | 連絡を承認する責任者 | 根拠・最新確認 |
|---|---|---|---|---|---|
| 施設内の当番 | MCS 本体での連絡継続、患者対応、業務記録 | 【】 | 【】 | 安全管理責任者【】 | 勤務表・当番表 |
| 経営層 / BCP 承認責任者 | BCP 発動、代替 Mac 調達、復旧目標、対外報告の承認 | 【】 | 【】 | 【】 | 本書1章 |
| 本システムの提供者・保守委託先 | 復元支援、ログ解析、更新・設定確認 | 【】 | 【】 | 安全管理責任者【】 | 責任分界表・保守契約 |
| 厚生労働省 | 医療機関等のサイバーインシデントの連絡 | 公式ページに示された医療情報連携担当参事官室 | 【】 | 経営層【】 | [厚労省 医療分野のサイバーセキュリティ対策][mhlw-cyber] |
| 警察 | 不正アクセス・ランサムウェア等の相談・通報 | 都道府県警察のサイバー被害110番、オンライン受付、または #9110 | 緊急時は110番 | 経営層【】 | [警察庁 サイバー事案に関する相談・通報窓口][npa-cyber] |
| 個人情報保護委員会 | 個人情報保護法第26条の漏えい等報告 | 公式の報告様式・窓口 | 【】 | 経営層【】 | [PPC 漏えい等の対応とお役立ち資料][ppc-leak] |
| 保存先事業者 | 外部保存の復旧、侵害調査、返却・削除 | 【】 | 【】 | 安全管理責任者【】 | 契約書・SLA【所有者が記入】 |

## 10. 漏えい等報告（個人情報保護法 第26条）の判断の流れ

次は判断を助ける整理であり、報告不要と決める根拠には使えません。要配慮個人情報を含むため、疑わしい場合は早期に責任者・顧問弁護士・個人情報保護委員会の案内で確認します。

1. **事態を固定する。** Mac の侵害、bundle だけの漏えい、媒体紛失、誤送信、ランサムウェアによる暗号化・毀損のどれかを切り分け、発覚日時・対象・証拠を保全します。
2. **暗号化 bundle だけが漏えいした場合を分ける。** Mac 本体・Keychain・escrow 鍵・平文 scratch が漏れておらず、暗号化が当時の技術水準で第三者に見読困難であり、復号鍵が暗号化情報から分離され適切に管理されている場合は、PPC Q&A 6-19 の「高度な暗号化等の秘匿化」に該当し得ます。現行の bundle 方式は `aes-256-cbc+pbkdf2-sha256-600000+hmac-sha256` で、hermes-mcs は bundle と鍵を分離する設計ですが、実装・鍵管理が Q&A の要件を満たすかの該当判断は施設が証拠をもって行います。
3. **Mac 本体の侵害を区別する。** Mac 本体には平文 DB、Keychain、設定、配送 journal、復元・訓練の平文 scratch が存在し得ます。この場合は「暗号化 bundle だけが漏えいし、鍵が別管理だった」扱いにはできません。漏えい・滅失・毀損のおそれ、不正目的、対象件数を調べます。
4. **報告対象か判断する。** 病歴・診療・調剤情報は要配慮個人情報であり得ます。要配慮個人情報の漏えい等、不正目的のおそれ、1,000件超等に該当するかを PPC の最新の案内で確認します。ランサムウェアで復元不能な毀損が生じた場合も、報告対象になり得ます。
5. **期限と通知を確認する。** 速報は事態を知ってから速やかに（個別事案によるものの概ね3〜5日以内）、確報は30日以内、不正の目的によるおそれがある場合は60日以内と [PPC の改正法解説][ppc-r2] は整理しています。本人通知または代替措置も確認します。最新の様式と期限は [PPC 漏えい等の対応とお役立ち資料][ppc-leak] で確認します。
6. **判断を記録する。** 報告した場合は報告日時・内容・受理証跡を、報告しないと判断した場合は Q&A 6-19 等へ当てはめた根拠・確認者・法務確認を記録します。

## 11. 保存期間と消去の緊張関係

immutable retention（Object Lock compliance mode 等）で保持している間は、患者1人分だけを外部保存から消せません。誤って長い期限を設定した場合でも、契約終了や本人からの求めがあっても、保存先が提供する通常の削除操作では消せない設計を選ぶことがあります。

- 所有者決定の世代数は日次30・週次12・月次12です。クラウド側の保持は Object Lock と事業者側ライフサイクルに任せ、推奨は日次35日・月次13か月です。
- 保存期間は必要最小限になるよう所有者が決め、患者向け掲示と運用管理規程に書きます。個人情報保護法第22条は、利用する必要がなくなった個人データを遅滞なく消去するよう努めることを求めます。本人からの利用停止・消去等の請求には第35条等も関係し得るため、法的整理は施設が確認します。
- 利用停止・消去の求めがあった場合は、受付日・本人確認・対象・判断を記録し、新規利用の停止や抽出可能な稼働データの扱いを個別に判断します。immutable 期間中の外部保存については「期間満了まで技術的に削除できず、期間満了後に削除する」ことを説明できるようにします。クラウド側は MCS から削除せず、満了後の削除は事業者側ライフサイクルまたは人が範囲を承認した操作で実施し、証跡を残します。外付けSSDの自動間引きは policy opt-in だけです。
- 台帳を薬歴の正本として使う段階（#439）では、法定保存期間・真正性・見読性・保存性を優先して再設計します。補助記録の保存期間をそのまま正本へ適用しません。

## 12. 3省2ガイドライン・個人情報保護法との対応表

確認日は **2026-12-07** です。正式な解釈は原文と最新の Q&A を確認してください。主な出典は [厚労省 安全管理ガイドライン第7.0版][mhlw-gl7]、[提供事業者向けガイドライン第2.0版][meti-gl2]、[個人情報保護法][appi]、[PPC Q&A][ppc-qa]、[PPC Q&A 6-19][ppc-q6-19]、[PPC Q&A 7-53][ppc-q7-53] です。

| 根拠 | 求められること | ソフトウェア側で満たすもの | 施設・所有者が満たすもの |
|---|---|---|---|
| 厚労省 GL7 システム運用編 7.1（外部持出し） | 外部へ持ち出す医療情報の管理 | `.mcsb` は Mac 上で暗号化し、鍵を保存先へ渡さない。添付本体を含む範囲と `data/homecare_files/` 未対応を [BACKUP.md](BACKUP.md) で明示 | 外部保存の承認、持出し先・媒体・利用者の管理、Q&A 7-53 / 委託の法務判断 |
| 同 11.1（通常時の運用対策） | 通常時のバックアップと復旧準備 | 日次 backup、暗号化 offsite、verify/drill/status の機能 | 頻度・実施者・証跡確認・訓練間隔・RPO の決定 |
| 同 11.2（非常時における対応） | 非常時の復旧・代替運用 | held restore、配送保留、復元検証 | 本書の MCS 本体継続手順、代替 Mac、縮退運転、連絡体制の承認 |
| 同 12.2（バックアップの管理） | 頻度・方法・世代・媒体劣化・外部保存の確認 | 静的 DB、SHA receipt、HMAC、完全性検査、方式別世代と immutable 世代の証拠。SSD間引きは検証付き opt-in、クラウド削除はしない | 世代・保存場所・可読性確認・削除承認。所有者決定は日次30・週次12・月次12 |
| 同 15（電子署名・タイムスタンプ） | 真正性と時刻証明が必要な場面での措置 | 現行の台帳は補助記録であり、電子署名・タイムスタンプで薬歴正本の要件を満たす機能ではない | #439 で正本化する時点で保存期間・真正性・見読性・保存性を再評価する |
| 同 18.1（サイバーセキュリティ対応） | 遮断・隔離・停止、複数方式・数世代バックアップ、代替手段 | 感染前世代を選ぶ復元、immutable 保存の設計、新規領域への復元、通知保留 | 端末隔離、証拠保全、連絡、報告、少なくとも3世代等の運用設計と訓練 |
| 厚労省 GL7 企画管理編 7-④〜⑨ | 委託契約の守秘・監督、提供GL遵守、外部保存の選定確認、情報利用制限、定期報告、終了時返却 | 下記「外部保存先の確認」の比較表と残確認項目 | SDS/SLA/契約書面、経営層承認、定期報告、終了時返却・削除証跡の保管 |
| 同 11-① | BCP を策定し経営層が承認 | 本書の手順・欄 | 経営層が RTO/RPO・責任者・発動条件を決めて承認 |
| 同 11-⑥ | 非常時対応の教育と定期的訓練 | backup drill の記録機能 | BCP 訓練、MCS 本体継続訓練、escrow-key drill、結果の BCP への反映 |
| 提供事業者向け GL2.0（3.2.3・4章・5章・6.2・6.5） | 危機管理、情報提供、役割分担、評価、第三者認証、リスク管理、電子保存・外部保存の要求 | 外部保存候補の ISMAP/SOC2/認証、Object Lock、返却・削除、国外法の確認表 | 適用関係の判断、SDS・SLA・認証範囲・リスクコミュニケーションの取得と継続確認 |
| 個人情報保護法 第23条 | 個人データの安全管理措置 | 権限0600/0700、Keychain、暗号化、アクセスログ連鎖、通知先限定など | 組織・人・物理・技術の安全管理措置を規程化し運用 |
| 同 第26条 | 漏えい等の PPC 報告・本人通知 | 漏えい判断に必要な記録（hash、世代、access log、backup receipt）を残す | 報告要否・期限・本人通知を判断し実施。本書10章 |
| 同 第27条 | 第三者提供の制限 | 通知先・外部 AI へ送信する設計と送信停止設定 | 同意・法令上の根拠・委託/第三者提供の区別を契約ごとに判断 |
| 同 第28条 | 外国にある第三者への提供の制限 | 送信先の所在を文書化し、外部 AI は確認記録の仕組みを提供 | 同意または相当措置体制の確認、情報提供、保存先の国外法リスク判断 |
| PPC Q&A 7-53 | クラウド事業者が保存された個人データを取り扱わない場合の整理 | 暗号化済みデータのみを送る設計 | 「取り扱わない」契約条項とアクセス制御の有無を確認。確認できなければ委託/第三者提供の管理として扱う |
| PPC Q&A 6-19 | 高度な暗号化等の秘匿化と報告要否 | encrypt-then-MAC、鍵分離、`--key-fd` の運用 | 暗号強度・鍵管理の証拠を評価し、Mac 侵害と bundle のみ漏えいを区別 |

## 外部保存先の確認（2026-12-07）

### 前提と判断の境界

- 送るのは Mac 上で暗号化した `.mcsb` だけで、復号鍵は保存先事業者へ渡しません。暗号化は不正アクセスに対する防衛になりますが、保存先へ外国法が及ぶ可能性や、個人情報保護法・安全管理ガイドライン上の契約確認をなくすものではありません。
- 個人情報保護委員会 Q&A 7-53 は、クラウド事業者が「サーバに保存された個人データを取り扱わない」ことが契約条項で定められ、適切にアクセス制御されている場合には、第三者提供・委託に当たらないと説明しています（[PPC Q&A 7-53][ppc-q7-53]）。
- ただし issue #806 の再レビューにあるとおり、厚生労働省の安全管理ガイドライン第7.0版（企画管理編7）では、外部保存は委託先として確認します。したがって Q&A 7-53 の「取り扱わない」に該当するかとは別に、提供事業者向けガイドライン第2.0版への対応、認証、所在地、国外法、返却・削除を確認します（[厚労省 第7.0版][mhlw-gl7]、[経産省 第2.0版][meti-gl2]）。
- 公開資料の確認日は、個別に別記しない限りすべて **2026-12-07** です。料金は税抜き・公開価格で、為替・契約割引・操作回数を含めた総額ではありません。
- 「公開資料で確認できない」は、非適合や未取得の断定ではありません。営業・契約で確認する項目です。

### 候補ごとの確認項目（1行）

| 候補 | 保存機器の所在・国外法（7-⑤・7-⑥ h/i） | 提供GL第2.0版・ISMS/ISMAP/SOC2（7-⑥ f/g ほか） | 契約上の個人データ扱いとアクセス制御（Q&A 7-53） | S3 API・不変保持・write-only/削除不可鍵 | 料金・最低保存期間・egress | 終了時の返却・削除 |
| --- | --- | --- | --- | --- | --- | --- |
| **Wasabi Hot Cloud Storage（東京）** | 東京 `ap-northeast-1`（NTT DOCOMO BUSINESS TK10）と大阪を選択可能。ただし Wasabi は米国拠点で、管理・支援は主に米国、米国法への服従を公式に説明（[地域][wasabi-region]、[米国からのアクセス][wasabi-us-access]）。国内設置でも国外法リスクは残る | 会社の ISO/IEC 27001:2022 は確認。データセンターは SOC 2・ISO 27001・PCI-DSS と説明。ISMAP登録と提供GL第2.0版向け SDS は公開確認できず（[ISO][wasabi-iso]、[Trust Center][wasabi-trust]、[METI 第2.0版][meti-gl2]） | コンテンツ自体にはサービス提供のためアクセスしないと説明する一方、利用・請求・支援データやオブジェクトサイズ等のメタデータにはアクセスし得る。公開DPAは処理者型で、Q&A 7-53 の文言どおり「個人データを取り扱わない」と確認できる公開条項は未確認（[アクセス説明][wasabi-us-access]、[DPA][wasabi-dpa]） | S3/IAM API 互換と明記。Object Lock の compliance mode は誰でも期限前に変更・削除不可。`WasabiWriteOnlyAccess` がある（[S3 API][wasabi-s3]、[Object Lock][wasabi-lock]、[IAM][wasabi-iam]） | APACは $7.99/TB-month（$0.0078/GB-month）。API・ingress は無料、egress は月間 egress が active storage 以下なら無料で、超過時は reasonable use policy により制限・停止され得る。pay-as-you-go は1TB月額最低、90日最低保存期間（[料金FAQ][wasabi-pricing]、[製品条件][wasabi-product-terms]） | 契約終了後の猶予や移行期間はなく、期限切れ後すぐ削除され得ると説明。返却は終了前の利用者側 export が前提。削除証明書の公開様式は未確認（[auto-renew][wasabi-autorenew]、[account deletion][wasabi-delete-account]） |
| **AWS S3（東京）** | 東京リージョンがあり、利用者が選択したリージョンに保存され、同意なく他リージョンへ移さない。ただし契約では法または政府機関の拘束力ある命令への対応が例外とされ、国外法リスクは残る（[東京リージョン][aws-tokyo]、[data privacy][aws-privacy]、[Customer Agreement][aws-agreement]） | S3 は ISMAP 範囲に掲載。ISO 27001等と SOC 等の第三者監査も公開。医療向け公開資料は2024年時点の解説で、第2.0版向け SDS は公開確認できず（[ISMAP/S3][aws-ismap]、[ISO][aws-iso]、[S3 compliance][aws-s3-compliance]、[医療解説][aws-medical]） | コンテンツにはサービス維持・提供または法令対応に必要な場合以外アクセスしない。DPA は処理者型で、Q&A 7-53 の「取り扱わない」に該当すると読める公開条項は未確認（[Customer Agreement][aws-agreement]、[Service Terms][aws-service-terms]） | S3 native。Object Lock compliance mode は期限前削除を防ぎ、削除には `s3:DeleteObject`/`s3:DeleteObjectVersion` が必要なので、`s3:PutObject` だけの鍵は作れる（[Object Lock][aws-lock]、[権限][aws-permissions]） | 東京 Standard 最初の50TBは $0.025/GB-month。Standard は取り出し料金・最低保存期間なし。request料金はPUT/COPY/POST/LISTが $0.0047/1,000件、GETほかが $0.0037/10,000件。internet egress は100GB/monthまで無料、超過分は課金（[料金][aws-price]、[公式price list][aws-price-json]、[storage classes][aws-classes]） | 終了後30日は、未払いがなければ取得可能。30日後の削除手順や削除証明書の公開様式は未確認（[Customer Agreement 5.3][aws-agreement]） |
| **Google Cloud Storage（東京）** | 東京 `asia-northeast1` があり、data residency 対象サービスでは選択リージョンまたは同一国内へ複製される。政府要求への対応方針があり、国外法リスクは残る（[東京][gcp-tokyo]、[data residency][gcp-data-residency]、[政府要求][gcp-gov]） | Google Cloud は ISMAP 登録。Cloud Storage単体が登録サービス範囲に入るかは契約時に登録一覧で再確認。ISO/SOC は Trust Centerで確認。医療向け資料は第6.0版・第1.1版に対応した公開内容で、第2.0版向け SDS は公開確認できず（[ISMAP][gcp-ismap]、[Trust Center][gcp-trust]、[3省2GL資料][gcp-medical]） | Cloud Data Processing Addendum は処理者型。Q&A 7-53 の「取り扱わない」に該当すると読める公開条項は未確認（[DPA][gcp-dpa]） | XML API は一部の S3 工具・ライブラリと相互運用可能だが完全な drop-in 互換とは公開資料から断定しない。Object Retention Lock は XML API で `GOVERNANCE`/`COMPLIANCE`、Bucket Lock もある。`roles/storage.objectCreator` は閲覧・削除・上書きなしで作成可能（[相互運用][gcp-s3]、[object retention][gcp-lock]、[Bucket Lock][gcp-bucket-lock]、[IAM role][gcp-creator]） | 東京 Standard は $0.023/GiB-month。Standard は最低保存期間なし・取り出し処理料金 $0。Class A操作は $0.005/1,000件、Class B操作は $0.0004/1,000件（flat namespace）。internet向け一般 egress はアジア向け（中国除く）最初の10TiB/monthが $0.12/GiB。入転送は無料（[料金][gcp-price]） | 契約終了時は残存データ削除が指示されたものとみなされ、最大30日の回復期間後、原則180日以内に削除（[DPA 6][gcp-dpa]、[削除手順][gcp-delete]） |
| **Microsoft Azure Blob Storage（Japan East）** | Japan East（埼玉）と Japan West（大阪）がある。選択 geography 内でのデータ residency を説明するが、Microsoft は政府要求への対応方針を公開しており国外法リスクは残る（[Japan East][azure-japan]、[data residency][azure-residency]、[政府要求][azure-gov]） | Azure は ISMAP で東日本・西日本を含む。SOC 2 Type 2 と ISO 等の監査範囲を公開。医療向けセキュリティリファレンスは2024年度版で、第2.0版向け SDS は公開確認できず（[ISMAP][azure-ismap]、[SOC2][azure-soc2]、[医療リファレンス][azure-medical]） | DPA は個人データを処理する処理者型。Q&A 7-53 の「取り扱わない」に該当すると読める公開条項は未確認（[privacy/DPA][azure-privacy]） | Azure Blob は native API で、S3 API を native にはサポートしない。immutable storage の time-based retention は1〜146000日でWORM。locked policyにすると縮小・削除はできない。SASでは delete 権限を外した write 権限を作れるが、write には update も含まれるため immutable policy と併用する。native API移行が必要（[S3非対応][azure-s3]、[immutable][azure-immutable]、[保持期間][azure-retention]、[SAS][azure-sas]） | Japan East Hot LRS は最初の段階で $0.02/GB-month。Hot では data retrieval メーターは cool/cold/archive だけ。Hot LRS Write操作は $0.05/10,000件、Read操作は $0.004/10,000件。最低保存期間は Hot では N/A と明示され、internet egress はアジア発で100GB/monthまで無料、次の10TBは Premium routingで $0.12/GB（[Retail Prices API][azure-price-api]、[価格表][azure-price-page]、[cost meters][azure-cost]、[access tiers][azure-tiers]、[帯域][azure-bandwidth]） | 契約終了・期限切れ後90日は limited-function accountで取出し可能、その後アカウントを無効化し、対象サービスでは retention period 終了後90日以内に削除（[data management][azure-data-management]） |
| **Backblaze B2** | 選択できるのは US East・US West・EU Central・Canada East で、日本リージョンはない。米国の valid legal processへの対応を公開し、国外法リスクが直接残る（[データセンター][b2-regions]、[法執行][b2-law]） | Backblaze 自体の SOC 2 Type 2 を確認。ISO 27001 は主として利用データセンターの認証と説明。ISMAP登録と提供GL第2.0版向け SDS は公開確認できず（[compliance][b2-compliance]） | EEA/EU向けDPAはファイル中の個人データを処理する処理者型。Q&A 7-53 の「取り扱わない」に該当すると読める公開条項は未確認（[DPA][b2-dpa]） | S3 compatible API。Object Lock は1〜3000日、governance/complianceをS3互換APIで利用可能。app key は capability・bucket・prefixで制限でき、delete capabilityを外せる。compliance modeでは誰でも削除不可（[Object Lock][b2-lock]、[S3 Object Lock][b2-s3-lock]、[app keys][b2-keys]） | $6.95/TB-month。最低ファイルサイズ・最低保存期間なし、Class A/B/C API呼出しはpay-as-you-goで無料、Class Dは $0.004/10,000件（2,500件/dayまで無料）、egressは月平均保存量の3倍まで無料、超過は $0.01/GB（[料金][b2-pricing]） | DPAでは終了後に返却または削除を選択できるとし、返却は終了前に要求する形。削除証明書の公開様式は未確認（[DPA][b2-dpa]） |
| **Cloudflare R2** | 既定は automatic、Location Hint は best effort で保証なし。Jurisdictional Restrictions の公開 endpoint は EU・FedRAMP・USで、日本を保証する選択肢は確認できない（[data location][r2-location]、[token endpoints][r2-tokens]） | Cloudflare は ISO 27001・SOC 2 Type II を公開。ISMAP は「Cloudflare for Government-Japan」としての登録で、通常のR2契約へそのまま適用されるとは確認できない。提供GL第2.0版向け SDS は公開確認できず（[compliance][cf-compliance]、[ISMAP][cf-ismap]） | DPA は処理者型。終了後に返却または削除を選択できる。Q&A 7-53 の「取り扱わない」に該当すると読める公開条項は未確認（[DPA][cf-dpa]） | S3 API互換だが、`GetObjectLockConfiguration`/`PutObjectLockConfiguration` は未実装。bucket lock は Cloudflare API専用で、rule自体は管理者が削除できるため compliance mode 相当ではない。token permissionは Object Read & Write / Object Read only で、write-onlyの公開区分はない（[S3 compatibility][r2-s3]、[bucket locks][r2-lock]、[tokens][r2-tokens]） | Standard は $0.015/GB-month、最低保存期間なし、取り出し処理料金なし、egress無料。Class A操作は $4.50/100万件、Class B操作は $0.36/100万件（[料金][r2-pricing]） | DPAでは終了後に返却または削除を選択できる。削除証明書の公開様式は未確認（[DPA][cf-dpa]） |

### 確認項目 a〜i で残るもの

公開資料だけでは、企画管理編7-⑥の全項目を完結できません。SDS はサービス仕様適合開示書です。少なくとも次は契約・調達時に証跡が必要です。

1. **a 基本方針・取扱規程、b 実施体制、c バックアップ管理**：各社の公開する security/compliance資料で一部は推測できるが、医療情報外部保存の受託者として第2.0版へ適合すると示す SDS または同等開示書は、今回確認した6社では公開確認できませんでした。
2. **d 信用度、e 経営の健全性、f プライバシーマーク認定またはISMS認証**：SOC2/ISMAP/ISOは技術・運用管理能力の一部の証拠になりますが、実績・苦情・財務諸表の審査を代替しません。プライバシーマーク認定またはISMS認証がない場合の代替認証・外部監査の扱いも含め、所有者が調達時に確認します。
3. **g 代替の認証等・監査、h 設置国、i 国外法**：上表のとおり公開資料でかなり確認できますが、通常契約のサービス名・リージョンが認証範囲に入るかは契約時に再確認します。
4. **Q&A 7-53**：確認した公開約款はいずれも処理者型またはクラウドサービス一般条項で、「保存された個人データを取り扱わない」旨の契約条項と読める公開文言は確認できませんでした。暗号化済みでも、7-53へ当てはめるかは所有者・法務確認が必要です。

### 世代保持と料金・復旧可能性の緊張関係

日次の暗号化フルバックアップを、すべて区別なく compliance mode で1年間保持すると、理屈の上では365日モデルで365個の日次オブジェクトが課金対象かつ復元可能なまま残ります。いわゆる 30 daily / 12 weekly / 12 monthly の世代構成を、重複しない保存対象として単純計算すると54個なので、同じサイズのフルバックアップならオブジェクト数は約6.8倍です。実際の容量はデータ増減・圧縮・multipart課金単位で変わるため、ここでは倍率を料金見積に使わず、設計上の上限として扱います。

この問題は保存先事業者の選択とは別に、**daily / weekly / monthly のどの世代を何日間 immutable にするか**を決める必要があります。所有者決定の世代数は日次30・週次12・月次12で、backup policy の `generation_retention` に明示します。クラウド側は MCS から消さず、Object Lock と事業者側ライフサイクルに任せ、推奨は日次35日・月次13か月です。MCS が書き換え不可の証拠として受け入れるのは HEAD で `x-amz-object-lock-mode: COMPLIANCE` と保持期限が確認できる世代だけで、`GOVERNANCE` や mode 不明は immutable 世代に数えません。compliance mode で保持した期間中は、患者単位の削除要求・契約終了・誤って長すぎる期限を設定した場合でも、事業者の一般的な削除約款どおりには消せない点を、世代設計へ必ず反映します。

### 保存先候補の推奨案

1. **第一候補は Wasabi（東京 `ap-northeast-1`）** とします。理由は、東京リージョンを選択でき、S3 API・Object Lock compliance mode・write-only IAM が公開資料で確認でき、長期保持の単価と egress 条件が AWS/GCP/Azure より小さいためです。ただし、**米国法が及ぶ可能性を所有者が受け入れること、90日最低保存期間と1TB月額最低を許容すること、提供GL第2.0版への対応とQ&A 7-53の扱いを契約書面で確認すること、終了前 export を運用義務にできること**が条件です。これらが満たせなければ採用できません。
2. **保証重視の代替は AWS S3（東京）** です。S3がISMAP範囲に明示され、S3 nativeのObject Lockと細かいIAMを利用できます。一方で、保存単価と egress 課金、request課金を含めた1年保持の総額が Wasabi より大きくなり得ます。提供GL第2.0版とQ&A 7-53の契約確認は同じく必要です。
3. Google Cloud Storage（東京）も、東京・ISMAP・Object Retention Lock・write-only roleを確認できますが、S3相互運用は一部の工具・ライブラリ向けで、標準S3 Object Lock APIそのままの実装可否を個別検証するまで第一候補にしません。
4. Azure BlobはISMAPとimmutable storageを確認できますが、S3 APIを native では使えないため、S3互換の実装方針には合いません。Backblaze B2は技術適合と料金は良好でも日本リージョンがありません。Cloudflare R2は料金面で魅力的でも、日本保存保証、S3 Object Lock API、write-only権限を確認できません。

### 所有者が決める項目

- 保存先候補の最終決定と、外国法リスクの受容または国内事業者を追加調査する判断。保存先は施設ごとの自前契約とする所有者決定があり、provider固有の値は実装の既定値にしません。
- アカウント名義、管理者、二要素認証、請求先、契約書面の保管場所。
- Q&A 7-53に当てはめるか、当てはめず外部保存の委託先管理として運用するかの法務判断。
- 提供GL第2.0版への適合を示す SDS・サービス仕様適合開示書または同等資料の版と確認日。
- Object Lock と事業者側ライフサイクルの具体値（推奨は日次35日・月次13か月）、患者から利用停止・消去の求めがあった場合の説明文。
- 契約終了時の export 実施者、削除証跡として何を保存するか。

## 出典

[ppc-q7-53]: https://www.ppc.go.jp/all_faq_index/faq1-q7-53/
[ppc-q6-19]: https://www.ppc.go.jp/all_faq_index/faq1-q6-19_/
[ppc-qa]: https://www.ppc.go.jp/personalinfo/faq/APPI_QA/
[ppc-leak]: https://www.ppc.go.jp/personalinfo/legal/leakAction/
[ppc-r2]: https://www.ppc.go.jp/files/pdf/r2kaiseihou.pdf
[appi]: https://laws.e-gov.go.jp/law/415AC0000000057
[mhlw-gl7]: https://www.mhlw.go.jp/stf/shingi/0000516275_00006.html
[mhlw-checklist]: https://www.mhlw.go.jp/content/10808000/001716185.pdf
[mhlw-cyber]: https://www.mhlw.go.jp/stf/seisakunitsuite/bunya/kenkou_iryou/iryou/johoka/cyber-security.html
[npa-cyber]: https://www.npa.go.jp/bureau/cyber/soudan.html
[meti-gl2]: https://www.meti.go.jp/policy/mono_info_service/healthcare/teikyoujigyousyagl.html
[wasabi-region]: https://docs.wasabi.com/docs/where-is-my-data-stored-and-how-are-wasabis-storage-regions-secured
[wasabi-us-access]: https://docs.wasabi.com/docs/data-access-restrictions-in-the-usa-for-wasabi-users
[wasabi-iso]: https://docs.wasabi.com/docs/iso-27001-compliance
[wasabi-trust]: https://wasabi.com/company/trust-center
[wasabi-dpa]: https://wasabi.com/legal/data-processing-agreement
[wasabi-s3]: https://docs.wasabi.com/apidocs/wasabi-api
[wasabi-lock]: https://docs.wasabi.com/docs/object-locking
[wasabi-iam]: https://docs.wasabi.com/apidocs/iam-and-sts-support
[wasabi-pricing]: https://wasabi.com/pricing/faq
[wasabi-product-terms]: https://wasabi.com/product-terms
[wasabi-autorenew]: https://docs.wasabi.com/docs/auto-renew
[wasabi-delete-account]: https://docs.wasabi.com/docs/deleting-an-account
[aws-tokyo]: https://aws.amazon.com/about-aws/whats-new/2011/03/02/announcing-asia-pacific-tokyo-region/
[aws-privacy]: https://aws.amazon.com/compliance/data-privacy-faq/
[aws-agreement]: https://aws.amazon.com/agreement/
[aws-ismap]: https://aws.amazon.com/compliance/services-in-scope/ISMAP/
[aws-iso]: https://aws.amazon.com/compliance/iso-certified/
[aws-s3-compliance]: https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-compliance.html
[aws-medical]: https://aws.amazon.com/jp/blogs/news/japan-security-guideline-for-medical-infromation-systems-2024-practice-02/
[aws-service-terms]: https://aws.amazon.com/service-terms/
[aws-lock]: https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock.html
[aws-permissions]: https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-with-s3-policy-actions.html
[aws-price]: https://aws.amazon.com/s3/pricing/
[aws-price-json]: https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonS3/current/ap-northeast-1/index.json
[aws-classes]: https://aws.amazon.com/s3/storage-classes/
[gcp-tokyo]: https://cloud.google.com/blog/topics/inside-google-cloud/google-cloud-platform-tokyo-region-now-open-for-business
[gcp-data-residency]: https://cloud.google.com/terms/service-terms
[gcp-gov]: https://docs.cloud.google.com/assured-workloads/access-transparency/docs/overview
[gcp-ismap]: https://cloud.google.com/security/compliance/ismap
[gcp-trust]: https://cloud.google.com/trust-center
[gcp-medical]: https://cloud.google.com/security/compliance/2g3m-japan?hl=ja
[gcp-dpa]: https://cloud.google.com/terms/data-processing-addendum
[gcp-s3]: https://docs.cloud.google.com/storage/docs/interoperability
[gcp-lock]: https://cloud.google.com/storage/docs/using-object-lock
[gcp-bucket-lock]: https://docs.cloud.google.com/storage/docs/bucket-lock
[gcp-creator]: https://docs.cloud.google.com/storage/docs/access-control/iam-roles
[gcp-price]: https://cloud.google.com/storage/pricing?hl=ja
[gcp-delete]: https://docs.cloud.google.com/docs/security/deletion
[azure-japan]: https://azure.microsoft.com/en-us/updates/new-azure-datacenters-available-in-japan
[azure-residency]: https://azure.microsoft.com/en-us/explore/global-infrastructure/data-residency
[azure-gov]: https://www.microsoft.com/en-us/corporate-responsibility/reports/government-requests/customer-data
[azure-ismap]: https://learn.microsoft.com/ja-jp/compliance/regulatory/offering-ismap
[azure-soc2]: https://learn.microsoft.com/en-us/azure/compliance/offerings/offering-soc-2
[azure-medical]: https://www.microsoft.com/ja-jp/microsoft-cloud/blog/health/2024/10/16/microsoft_cloud_healthcare2024/
[azure-privacy]: https://learn.microsoft.com/en-us/compliance/assurance/assurance-privacy
[azure-s3]: https://learn.microsoft.com/en-us/azure/storage/common/storage-migration-target-selection
[azure-immutable]: https://learn.microsoft.com/en-us/azure/storage/blobs/immutable-storage-overview
[azure-retention]: https://learn.microsoft.com/en-us/azure/storage/blobs/immutable-policy-configure-container-scope
[azure-sas]: https://learn.microsoft.com/en-us/rest/api/storageservices/create-account-sas
[azure-price-api]: https://prices.azure.com/api/retail/prices
[azure-price-page]: https://azure.microsoft.com/ja-jp/pricing/details/storage/blobs/
[azure-cost]: https://learn.microsoft.com/en-us/azure/storage/common/storage-plan-manage-costs
[azure-tiers]: https://learn.microsoft.com/en-us/azure/storage/blobs/access-tiers-overview
[azure-bandwidth]: https://azure.microsoft.com/ja-jp/pricing/details/bandwidth/
[azure-data-management]: https://www.microsoft.com/en-us/trust-center/privacy/data-management
[b2-regions]: https://www.backblaze.com/docs/cloud-storage-data-regions
[b2-law]: https://www.backblaze.com/company/policy/law-enforcement-requests
[b2-compliance]: https://www.backblaze.com/cloud-storage/compliance
[b2-dpa]: https://www.backblaze.com/company/policy/dpa-for-eea-eu-residents
[b2-lock]: https://www.backblaze.com/docs/cloud-storage-object-lock
[b2-s3-lock]: https://www.backblaze.com/docs/cloud-storage-enable-object-lock-with-the-s3-compatible-api
[b2-keys]: https://www.backblaze.com/docs/cloud-storage-application-key-capabilities
[b2-pricing]: https://www.backblaze.com/cloud-storage/pricing
[r2-location]: https://developers.cloudflare.com/r2/reference/data-location/
[r2-tokens]: https://developers.cloudflare.com/r2/api/tokens/
[cf-compliance]: https://www.cloudflare.com/trust-hub/compliance-resources/
[cf-ismap]: https://www.cloudflare.com/trust-hub/compliance-resources/ismap/
[cf-dpa]: https://www.cloudflare.com/cloudflare-customer-dpa/
[r2-s3]: https://developers.cloudflare.com/r2/api/s3/api/
[r2-lock]: https://developers.cloudflare.com/r2/buckets/bucket-locks/
[r2-pricing]: https://developers.cloudflare.com/r2/pricing/

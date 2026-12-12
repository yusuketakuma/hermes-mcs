# リリースノートの共通ルール

CHANGELOG.mdを正本とし、GitHub Releaseのタイトル・本文を同じ内容から生成する。
対象読者は通知を利用するスタッフと、導入・保守する担当者。
各版は公開当時の仕様を記載し、現在の仕様と混同しない。

## バージョン番号の方針（2026-10-23から）

製品版は `メジャー.機能アップデート.バグフィックス`（SemVerの `MAJOR.MINOR.PATCH`）で管理する。

| 桁 | 上げる条件 | 例（直前が1.1.0の場合） |
|---|---|---|
| メジャー | 公開契約の後方互換性を壊す変更 | 2.0.0 |
| 機能アップデート | 互換性を保つ機能追加・拡張、公開機能の非推奨化。大きな内部改善も根拠を示して選択可能 | 1.2.0 |
| バグフィックス | 互換性を保つ不具合・セキュリティ修正 | 1.1.1 |

公開契約には文書化したCLI・JSON・設定・通知操作と、導入・更新・保存データの対応条件を含める。
private helperの移動、変更行数、DB schema番号の変化だけでメジャーと決めない。
安全修正であっても既存の公開契約を壊すなら影響を評価し、必要なメジャー変更として案内する。
互換性のない削除は、可能なら先に機能アップデートで非推奨を案内する。
複数種類が混在する版は最大の区分を採用し、メジャー更新では下2桁、機能更新では末尾を0へ戻す。
各桁は非負整数・先頭ゼロなしとし、数値順で比較する（1.9.0より1.10.0が新しい）。

今後のリリース準備では `release-mcs` skillが、直近の公開済み版と固定候補の差分・変更記録・
実装とcaller・契約・移行手順を照合し、「比較元版/対象SHA・推奨番号・区分・根拠・互換性/更新時の注意・
未確認事項」を提案する。`feat`/`fix`/`BREAKING CHANGE`やcategoryは手掛かりであり、
`breaking` categoryは既定値の案内も含むため、名前だけでメジャーと判定しない。
文書・テスト・挙動不変の整理だけなら、新版が必要かも先に判断する。
明示された番号は勝手に置換せず、実際の非互換変更と矛盾する場合は根拠と代案を示して確認する。
番号の提案や了承は、タグ作成・公開・push・配備の許可を追加しない。

版番号の正本はCHANGELOG、READMEには対象版とCHANGELOG・GitHub Releaseへのリンクを生成する。
公開前の採番予定を示すためだけにCHANGELOGの生成やarchive移動を行わない。
既存の1.0.xの採番・CHANGELOG・archive・タグは歴史として保持し、遡って付け替えない。
製品版とschema・抽出世代・カードlayout・モデルの版は別に管理する。
`build`は番号の増加・先頭ゼロ・下位桁のリセットを検査するが、差分の意味を自動判定しない。

根拠: [SemVer 2.0.0](https://semver.org/spec/v2.0.0.html)の公開API・修正/機能/非互換変更・
下位桁リセット・公開版不変の規則と、[Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/)の
`fix`/`feat`/`BREAKING CHANGE`の対応。2026-10-23に公式本文を確認した。

## 段落と順番

| 見出し | 記載する内容 |
|---|---|
| 新機能 | これまでできなかった操作・表示・設定を追加した変更 |
| 改善 | 既存機能の使いやすさ、処理、説明、運用を改善した変更 |
| 不具合修正 | 発生条件と、修正後の動作。セキュリティ修正もここに含める |
| 動作・設定の変更 | 既定値、互換性、収集範囲、通知、既読化、承認条件の変更 |
| 更新時の注意 | 再起動・再設定・移行・有効化・適用条件。不要なら不要と明記 |
| 技術詳細 | 内部用語、ファイル、schema、根拠、計測条件を折りたたみに記載 |

変更がない分類は表示しない。「更新時の注意」と「技術詳細」は必須。
version見出しは `## [X.Y.Z] — YYYY-MM-DD`、新しい順に並べる。
冒頭は100文字以内の太字の見出しと、その版の要約。
更新前に必要な操作やセキュリティ上の注意は、冒頭にも示す。

要約では、利用者が何をできるようになるか、何を確認・操作しやすくなるかを主要な3点程度で説明する。
詳細な変更項目より前に置き、実装名や修正件数の羅列で代替しない。
新規生成では既存の `build --summary` に利用者への効果を書く。
既存ノートを改善するときも、対象版の機能と適用条件だけを要約し、詳細項目・図・更新時の注意を保持する。

## 文章と見せ方

- 各項目は太字の短いタイトルを置き、次の行で利用者への影響を説明する。
- 同じ利用目的の関連変更は1項目にまとめ、説明は原則1〜3文。変更ごとの有効化・安全・更新条件は省略しない。
- 見出しと本文、項目同士の間に空行を入れる。
- 有効化の操作、既定値、対象範囲、上限、例外条件は該当項目に明記する。
- 「実装した処理」だけでなく「何ができる／使いやすくなる／直るか」を書く。
- 本文は利用者の目的ごとに関連変更をまとめ、内部ID・ファイル名・SDK・テスト・検証経緯は末尾の技術詳細へ置く。機能の既定値・有効化の条件・安全上の制限・必要な更新操作は本文にも残す。
- 同じ再起動や設定確認を項目ごとに繰り返さず、「更新時の注意」でまとめて案内する。長い引数一覧はガイドへつなぐ。
- 性能や精度の数値は根拠と測定条件がある場合だけ書く。
- AIが投稿から抽出した「完了」と、人が確認したタスク完了を区別する。
- 患者情報・秘密情報・実投稿由来の例を入れない。例は完全合成のみ。
- 未実装の計画、別versionの機能、現在の既定値を過去版の変更に混ぜない。
- READMEの変更や内部整理は改善に記載できる。運用操作を変更しない場合も明記する。

## 変更の比較と視覚資料

主要変更は「以前 → 今回 → 利用者のメリット」を対応付け、要約直後に最大3件程度の比較表を置く。軽微な版は短い文章にする。表・本文をそのまま重複転載せず、必要な設定・更新操作・安全条件は本文に残す。

新規リリースでは画面変更の有無によらず毎回、当時の比較元tag・対象tagとコミット差分に一致するイラスト・説明図を最低1点準備し、CHANGELOGとそこからexportするGitHub Release本文の両方へ同じ画像をインライン掲載する。UIは同条件の実画面比較、手順はフロー、連携は情報の流れを優先する。旧画面を推測しない。説明図は実画面と区別し、未測定の効果や操作回数を載せない。図は1枚1メッセージ、本文で1〜3点、補足・開発者向けは折りたたむ。altと直下の短い説明を付け、色だけに頼らず、390px程度の幅でもラベルを確認する。

既存のSVG原稿・PNG生成方式を再利用し、Release用はPNGを基本とする。公開URLの到達とRelease実画面での表示を別々に確認する。画像公開が禁止・未承認ならファイルと配置・参照手順まで準備し、ローカルパスは本文へ埋め込まない。準備中の固定tag画像URLは同梱ファイルと対応させ、tag公開前は到達・表示未確認と記録し、公開後に確認する。画像なしでも本文で変更と必要操作が分かることを確認する。版ごとの準備・公開条件は[視覚資料の配置手順](../releases/VISUAL_PREPARATION.md)を参照する。

非公開リポジトリのRelease画像は、同じ公開範囲のリリース添付へPNGを配置し、`https://github.com/yusuketakuma/hermes-mcs/releases/download/vX.Y.Z/name.png`を使う。repo rawや`raw.githubusercontent.com`への直参照を避け、添付の形式・サイズ・SHA256とダウンロードしたbytesを原本へ照合する。CHANGELOGとReleaseの書出しで画像の参照先を検査する。READMEからは該当版のCHANGELOGとGitHub Releaseへ案内する。認証付きAPIで原本を取得できても、読者の画面で画像が表示された証拠にはならない。ブラウザーで確認できない場合は描画未確認と記録する。

## 開発時の記録

実行時の挙動を変更する作業では、同じcommitに`changes/<識別子>.json`を追加する。
形式は`changes/README.md`。実装エージェントが日本語の説明を作り、生成器が集約する。
categoryは`added/changed/fixed/breaking/security`。
securityは「不具合修正」に分類し、冒頭に更新前の注意を出す。
PRのCIは挙動が変わったかを見ず、`mcs/`・`hermes_plugin/`・`adapters/`・`lineworks_adapter/`・`mcs_standalone/`・`deployment/` の `.md` 以外のファイルか、`install.sh`・`scripts/mcs`・`scripts/install_local.py`・`scripts/mcs_upgrade.py`・`scripts/keychain_to_env.py` を変えるPRに変更記録を要求する（コメントだけの変更も含む）。
文書のみ・テストのみの作業には記録を強制しない。

## リリース準備

本リポジトリでは `release-mcs`（リリースMCS）skillを使用する。医薬品マスターは毎回、[公式download menu](https://shinryohoshu.mhlw.go.jp/shinryohoshu/downloadMenu/)と同梱版を比較する。更新があれば原本・出典/版/hash/利用条件のmanifestを同じリリース候補へ組み込み、同梱検証とoffline変換検証を行う。新版のlayout・変更区分・日付条件は正式仕様と照合し、未対応版を既存版として処理しない。確認不能は更新なしとせず阻害事項として記録する。同梱と本番辞書の有効化・人手承認を区別する。

患者コンテキストの品質確認の受入れ規則（`patient_context_quality_controller.py`・`patient_context_quality_receipts.py`・`semantic_usage_receipts.py` の PASS 判定、答えの解釈、Jev の振る舞い）を変えた候補では、`patient_context_quality_identity.QA_VERSION` を上げたかを確認する。hash される範囲は `docs/specs/patient-context.md`「品質確認の識別値（P0-2c）」を参照する。

クラウド料金表は毎回、現行4モデル全ての再確認期限までの残りがCHANGELOG最新版の日付を基準に21日を超えることを`tests/release/test_cloud_price_runway.py`で確認する。残り21日以下の場合は、公式料金を確認した新しい料金定義を先に適用してからリリースする。

リリースを依頼されたエージェントは、未リリースの記録を確認して見出しと要約を作る。
version・日本時間の日付は明示的に指定する。暗黙にversionを上げない。

```bash
python3 scripts/development/check_drug_master_bundle.py
python3 scripts/development/release_notes.py check
python3 scripts/development/release_notes.py build \
  --version X.Y.Z --date YYYY-MM-DD \
  --headline 'その版で何が変わるか' \
  --summary '利用者への影響と適用範囲を説明する一文。'
# README本文の5項目をソースと照合し、docs/development/readme-review.jsonを新versionへ更新する
python3 scripts/development/update_readme.py
python3 scripts/development/readme_release.py --check
scripts/run_tests.sh tests/release/
python3 scripts/development/release_notes.py export --version X.Y.Z \
  --output /tmp/release-notes.md --title-output /tmp/release-title.txt
```

`build`はCHANGELOGとREADMEの対象版とリンクを更新し、入力記録を`changes/archive/<version>/`へ移す。
`update_readme.py`が更新するのはREADMEだけで、`docs/development/DEVELOPMENT.md`の生成表はmainへの合流後に`main-sync`が更新する。tagは、その更新commitが入ったmainに付ける。
既存versionの上書き、空の変更記録、手書きUnreleased、形式不正では停止する。
生成後にソースと説明を照合する。CIは文章の事実性まで保証しない。
毎回、README本文の機能・画面例・導入・安全・導線を見直し、確認内容と根拠を
`docs/development/readme-review.json`の新しいversionに記録する。変更不要でも照合結果を残す。
見直し記録が旧版のままならCIが停止する。詳細は[README運用](README_MAINTENANCE.md)。
途中失敗した場合はCHANGELOG・README・changesのgit差分を確認し、すべてを復旧して再実行する。

### 失敗項目の再検証と受入

ユーザー指示（2026-10-31）により、テストで失敗した項目は原因を修正し、その項目を再実行します。再検証がすべて通れば、既存結果と合わせて全体を合格扱いとし、全体suiteや同一SHAでの全6ジョブの再実行は必須にしません。変更の影響がある関連項目は確認します。

「全6ジョブ」は必須チェックとリリース受入の6 lane（`lint-test`・`hygiene`・`standalone-sdk`・`incident-gates`・`macos`・`hermes-integration`）を指します。
`ci.yml`の job はテストの matrix と判定用 gate を含めて12個ですが、6 lane の名前は変わりません。`lint-test`と`macos`は
`pytest-linux`・`pytest-macos`の全 slice と shard 報告の照合を判定する gate で、受入ではその gate job と`ci-gate-<lane>` artifact を証拠にできます。
リリースのタグ run は常に full mode（`perf`テストを含む全テスト）です。draft・docs mode の pull request run の成功はテストを実行していない成功で、
受入の実測には使いません（[CIの構成と実行範囲](DEVELOPMENT.md#ciの構成と実行範囲)）。
slice の shard 報告 artifact の保存・取得に失敗して gate が止まった場合は、インフラ要因の失敗として下記の代替確認の対象です。

受入票には、対象SHA、元の実行範囲と成功・失敗・中断、失敗項目の再実行結果、再利用した結果、未実行の項目を記録します。合格扱いはユーザーが承認した受入判断として記載し、未実行を実測成功にしたり、ローカル検証をGitHub CIの成功と記載したりしません。CIが開始できない場合、またはartifact保存などインフラ要因のみが失敗理由の場合は、理由と同等のローカル確認（`scripts/development/ci_local.sh` 等の既存経路）の結果を記録し、製品・test失敗を未修正のまま免除しません。認証、予算、人承認、独立レビュー、実機受入の条件は維持します。

## GitHubとの自動同期

`.github/workflows/release-notes.yml`が次を行う。

1. PR・リリース時に、全versionの見出し・順番・空段落・必須段落・折りたたみを検査する。mainへの通常pushでは起動しない。
   READMEの対象版とリンク・見直し記録・参照リンクも検査し、tagではversionの一致も確認する。
2. `vX.Y.Z`タグのpushではタグ内のCHANGELOGから新しいRelease下書きを作る。公開はしない。
3. 既存Releaseの公開・編集イベントでは、そのイベントの版だけをmainのCHANGELOGから同期する。手動の`sync_existing`では従来どおり既存の安定版を一括確認する。
4. 対象を事前確認し、内容が同じReleaseは書き換えない。`sync_release_notes.py --tag vX.Y.Z` で手動同期を1版に絞れる。途中の競合編集を検出した場合は停止する。
5. 更新後に本文一致を読み直して検証する。tag・公開日時・draft・prerelease・添付資産を更新しない。

### Release本文の文字数上限

GitHub Release本文は125,000字が上限のため、`export`と同期は12万字（`release_notes.BODY_LIMIT`）を検査上限にする。CHANGELOGは全文を保持し、公開用本文だけを縮める。

- 上限内の版はCHANGELOGの節をそのまま出力する（過去版の結果は変わらない）。
- 超える版は「技術詳細」の折りたたみを、その版の節を写した版別詳細ファイル `docs/releases/vX.Y.Z/changelog-X.Y.Z.md` へのリンクへ置き換える。`build`がこのファイルを生成し、GitHubがMarkdownを描画する1MB（`DETAILS_FILE_LIMIT`）未満であることを `build`・`check` で検査する。1MBを超えるCHANGELOG.md本体へのリンクはアンカーが効かないため使わない。
- それでも超える場合は「不具合修正」を見出しだけに畳み、説明・根拠は同じリンク先へ送る（セキュリティ項目は説明を残して畳まない）。「更新時の注意」は省略しない。
- それでも12万字を超える版はexport・同期ともに失敗とし、公開しない。

同期はexportと同じ本文を正本にするため、下書きと既存Releaseの比較が一致する。

公開済み版の文章改善を依頼された場合は、CHANGELOGの対象版を正本として編集し、関連項目を利用者の目的でまとめられる。archiveの当時の変更記録は保持し、全件の仕様・設定条件・根拠は技術詳細の折りたたみに残す。過去版やtagを付け替えず、READMEの対象版とリンクを既存生成器で更新し、Releaseは同じCHANGELOGからexport・同期する。

本文更新のAPIには、競合確認済みの既存tag名も同じ値で明示し、下書きとtagの紐付けを保持する。
API応答と再取得の両方で識別・公開状態を検査し、同期エラーはworkflowを失敗させる。

標準のGitHub Actions用GITHUB_TOKENとcontents:writeを使う。追加のLLM API・API課金は不要。
GitHubの通常のActions利用条件は適用される。repo権限やbranch保護は変更しない。
旧tagのコードにはこの生成器がないため、過去版の変更はmainからの同期を使う。

### 自動公開のActions設定

`.github/workflows/release-publish.yml`による公開は、environment `mcs-release-publish`（Selected branchesはmainのみ）と、中央API・受入方針・検証closureのActions設定が揃っているときだけ開始する。次の値はrepositoryまたはenvironmentのvariableに設定する。secretへ設定した場合も同じ名前で読むが、これらは秘密値ではない。

| 名前 | 値 |
|---|---|
| `MCS_PUBLISH_API_BASE` | 中央APIの`https://`で始まるURL |
| `MCS_RELEASE_POLICY_SHA256` | 承認済みrollout policyのcanonical hash（64桁の小文字hex） |
| `MCS_VERIFIER_CLOSURE_SHA256` | 承認済みverify-register closureのhash |
| `MCS_PUBLISH_TOOLCHAIN_SHA256` | 承認済みpublisher toolchainのhash |

`MCS_PUBLISH_OIDC_AUDIENCE`を設定しない場合は既定の`csdc-publisher`を使う。identifyは公開開始前に必須値を検査し、不足時はartifact取得や中央登録へ進まずに停止する。タグCIの成功・tag/SHA照合・下書きReleaseの検査はこの設定確認で免除しない。

対応するCHANGELOGがない既存の安定版は、勝手に作文せずエラーとする。
プレリリースtagと自動version決定は対象外。
公開済みRelease本文を手動編集する場合も、先にCHANGELOGを修正する。
本文の手動編集だけでは、自動同期でCHANGELOGの内容へ戻る。

公開済みの記録を復元する場合は、[保存した変更履歴とRelease原文](../releases/archive/)を参照する。GitHub Releaseの更新APIは[GitHubの公式資料](https://docs.github.com/en/rest/releases/releases#update-a-release)で確認する。

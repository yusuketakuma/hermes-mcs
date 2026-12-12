# インストールガイド

Hermes経由の導入・更新にはuvが必要です。Hermesのディレクトリで依存を解決し、安全性のための依存設定を適用します。uvがない場合は変更前に停止し、pipへ切り替えません。`--no-brew`を使う場合はuvを事前に導入してください。

Hermes連携では、[Hermes v0.22.2](https://github.com/NousResearch/hermes-agent/releases/tag/v0.22.2)をベースにしたMCS companionのcommit `2c08ca7ade8f867d07e4bff6581be54405b0c9d0` を使います。既存のHermes環境を移行する場合は[更新手順](UPGRADE_AGENT.md)に従ってください。

**初めての方は[日本語の対話形式で進める手順](EASY_SETUP.md)を先にお読みください。** このページは設定の詳細と管理担当者向けの補足です。
新規導入で推奨するmacOS・Apple silicon・Slackのstandaloneは、[独立実行ガイド](STANDALONE.md)から進みます。下記Path Aの最短手順はHermes連携用です。

### 現在のローカル入口

[共通CLI](../../mcs/ops/mcs_cli.py)は実装済みです。初回は
`sh scripts/mcs install`、導入後は`mcs install / update / setup / doctor`を利用できます。
`install.sh`が`~/.local/bin/mcs`を配置するため、同ディレクトリをPATHへ追加します。
`mcs setup`は既存の`init`へ委譲し、推奨コース／全項目コースを選べます。既存設定・非表示の秘密入力を維持します。
新規導入では外部AIの設定も施設の `config.json` に保存します。既存環境の設定は[更新手順](UPGRADE_AGENT.md)で移行します。
`mcs update`は更新計画と実行確認、`mcs recover`は中断した更新の状態確認と復旧確認を日本語で案内します。既存の明示サブコマンドと自動監視の動作は維持します。
下記の`install.sh`、`mcs_setup.py init/check/doctor`、更新bootstrapは引き続き利用できます。

`mcs doctor --json`は既定で通信・秘密取得・患者DBの参照をせず、
未検査と正常を区別します。選択runtime・配備recoveryのPython/SQLiteとSDK配布metadataの
表示は[診断実装](../../mcs/ops/mcs_setup.py)に従い、SDKの実接続互換を証明しません。
`--probe llm`や`--probe services`は明示した対象だけを追加確認します。

手動更新を中断した場合は、更新後処理・再インストールの子プロセス群を停止・回収してから中断を返します。
回収の待機時間を制限し、元の中断・エラーを維持します。中断を更新完了とは扱わず、完了状態は既存の復旧手順で確認してください。

> **AI エージェントにセットアップさせる場合:** 対話実行用の手順書は
> [SETUP_AGENT.md](SETUP_AGENT.md) にあります — その文書を
> エージェントに読み込ませれば、前提確認→形態選択→設定投入→検証
> までを対話的に実行します。Codex・Claude Code・Devinなどには
> リポジトリURL（https://github.com/yusuketakuma/hermes-mcs）を読み込ませ、
> 正常動作の継続確認が終わるまで同じセッションを維持してください。

**LINE WORKS を使う場合:** 独自接続アダプターの
[導入・接続手順](LINEWORKS.md)へ進んでください。本体の依存導入後に
`mcs_setup.py init` と `python -m lineworks_adapter init/check` で設定し、
Hermesアドオン形態でカード・操作を使う場合は `run` で起動します。
スタンドアローンでは独立hostがアダプターを起動するため、`run` は使いません。
LINE WORKS 通知には Hermes の通知 plugin・gateway は不要です。

## 最短手順（Path A・初めての方向け）

**事前に用意するもの**（Python は不要 — `install.sh` が導入する）:

- macOS 13 以降の Mac（Apple silicon 推奨）に、普段使いのユーザーで
  ログインしていること（`sudo` や root では実行しない）
- Xcode Command Line Tools（`xcode-select --install`）と
  [Homebrew](https://brew.sh/)
- 空きディスク約 12 GB以上（自動選択されるLLMモデルの容量による。512GB級のUltraでは約250 GB）と、github.com・
  huggingface.co へ接続できるネットワーク
- MCS のログイン ID とパスワード
- 通知を使う場合: Slack app（推奨・作り方は付録B）、Discord bot（付録A）、または[LINE WORKS Bot](LINEWORKS.md)

**手順**:

```bash
git clone https://github.com/yusuketakuma/hermes-mcs.git
cd hermes-mcs

./install.sh --mode hermes --preflight   # 1. 読取り専用の事前チェック（何も書き込まない）
                                        #    要対処の行の下の "対処:" を実行し、
                                        #    "事前確認: 導入を妨げる問題 0件" になるまで繰り返す
./install.sh --mode hermes --dry-run     # 2. （任意）各ステージで何が作られるかを表示
./install.sh --mode hermes               # 3. 本導入。途中で止まっても直して再実行すれば続きから進む
```

LLM・復旧設定のファイル配置や一時ファイルの削除に失敗した場合も、`install.sh` は非0で停止する。
権限・空き容量を修復して再実行する。`--recovery-python` を明示した場合は、
`--no-recovery` と併用した事前チェックでも指定を検証する。

`install.sh` の最後に「ソフトの準備が完了しました」と、次に実行するコマンドが
**フルパスで**表示される。ターミナルでの実行時は初期設定へ続けて進む選択肢も表示する。それをそのままコピーして実行する。`mcs` コマンドでも同じ設定へ進める（`mcs setup` は導入済みの実行方式に合わせて正しいvenvを選び、macOS標準の`python3`は使わない）:

```bash
~/.local/bin/mcs setup init       # 4. 本体設定・最終チェック。Slack/Discordでは接続設定も同期
~/.local/bin/mcs doctor             #    （困ったとき）範囲別の件数だけの読取り診断（check の代わりではない）
```

`init` が `設定確認: 正常` で終われば初回設定は完了です。`--no-services` で
導入した場合や、更新後に配置 drift が出た場合だけ、`services` → `check`
を実行します。LINE WORKSでは[接続ガイド](LINEWORKS.md)で接続を確認し、カード・操作を使う場合はCallback・独立常駐も設定して再診断してください。
収集開始前に Chrome を MCS にログインしたプロファイルで
CDP ポート `:9333` 付きで起動してください（§A-5）。

**成功の目安**:

- `--preflight` の最終行が `事前確認: 導入を妨げる問題 0件、注意 N件`（exit 0）
- `install.sh` が `ソフトの準備が完了しました。まだ利用開始前の初期設定が必要です。` とソフト準備の6ステージ分の結果を表示して終わる。続く初期設定・接続・利用開始の確認は別に行う
  （途中で止まった場合は `エラー: 導入を中断しました。…` が出る — §7-1）
- `check` の最終行が `設定確認: 正常 （問題0件、注意N件）`（exit 0）。
  `注意:` 行は動作を止めないが、内容は一度確認する
- `check` が OK であれば `local.mcs-cmd`・`local.mcs-int`・
  `ai.mcs.extract-drainer`・`ai.mcs.extract-drainer-2`・`ai.mcs.extract-drainer-night`の抽出worker3本と`org.mcs.recovery`
  と、llama-server（`ai.hermes.llamacpp` か `ai.mcs.llamaserver` の
  どちらか）のロード状態も確認済み（未ロードは `check` の error になる）。
  `doctor`の既定では常駐処理は未検査。明示した`mcs doctor --probe services`で常駐処理を追加診断できるが、通知到着の証明とは分ける

メッセージ別の対処は §7 トラブルシューティング。詳細な仕組みは以下の各節。

## 概要

hermes-mcs の新規導入手順。導入形態は次の2つ:

- **Path A — hermes-agent アドオン**（Hermes連携を明示した場合）: 収集→SQLite→
  Discord/Slack 通知＋対話カード。`./install.sh` が依存一式を導入する
- **Path B — スタンドアローン**（Hermesなし）: 収集・保存・閲覧・
  抽出・Slack/Discord/LINE WORKS通知と操作・定期実行・監視・更新を独立して実行する。
  `./install.sh --mode standalone`で導入する。[専用手順](STANDALONE.md)を参照

## 0. 導入形態の選択

B は `install.sh --mode standalone`（[STANDALONE.md](STANDALONE.md)）の場合。
§3 の独立モードでも、接続先の設定と認証情報を登録すれば Slack/Discord の配送・カードを使える。

<a id="capabilities-acceptance"></a>

### 機能ごとの利用条件

外部利用は個別に書面契約した顧客が対象です。運用する端末で通知の到着と各機能の動作を確認してください。

| 機能 | 利用条件 |
|---|---|
| OS・CPU・メモリ | 新規導入の推奨はmacOS・Apple silicon。資源条件は次節 |
| 実行方式と定期実行 | 新規導入の推奨・既定はstandalone。既存設定の方式は保持し、Hermes連携は明示選択 |
| Slack・Discord・LINE WORKS | 通知先・許可範囲・資格情報が必要。新規導入の推奨はSlack |
| 収集・保存・全履歴・検索 | 定期収集は10分間隔。Chrome/CDPとMCSセッションが必要。既読化は取得完了とsnapshot timestampの条件を維持 |
| 通知・カード・タスク・シグナル | Slackは設定にかかわらず元投稿のスレッドに返信カードを配送。Discordは`card_thread=true`かつ`reply_cards`省略または`true`で有効（`card_thread`はinit既定ON、`reply_cards`は省略時ON、LINE WORKS対象外）。Discordの旧カードは形式を保持。シグナル通知は`signals.notify`既定OFF |
| MCSスタンプ | MCS本人ID・1人の操作者・対話通知が揃うと省略時ON。`stamps.enabled=false`で無効。押下者取得は既定OFF |
| ローカルAIの抽出・要約 | ローカルLLMを使う。`--no-llm`では別途準備が必要。未解析・処理待ち・失敗を表示。共有brokerは別の明示設定（`config.json` の `local_llm.admission`、`MCS_LLM_ADMISSION` も可）で既定OFF。受付を再開する処理がないため、有効にすると`mcs_setup.py check`がエラーになる。有効にしない |
| 患者コンテキスト・原記録の閲覧 | `patient_context`の生成・限定閲覧は省略時ON。不正設定は停止。新着抽出への`patient_state_context`は別設定で既定OFF。登録薬剤・検査GETの`clinical_metadata`も既定OFF |
| Jev形式の追加解析・canonical | mode未指定ならローカルでassist。外部Jevキーは品質確認を追加する任意設定で、外部Jevは1日10000要求、明示modeで予算省略時は0。`summary_mode`・`loop_mode`は既定assist・`extract_qc`は既定OFF。本文の外部送信には対象・予算等の条件が必要 |
| 医薬品照合・公開薬情報 | 辞書は出所・SHA・承認へ束縛。公開マスターの薬品名・一般疾患だけをTinyFish経由で照会。トークンなしの場合は停止 |
| ローカル診断・共有表示 | `mcs doctor`の既定では追加probeなし。`--share`は固定項目の表示と手動コピー |
| CSDCの接続監視 | 状態送信・pollの専用ジョブは `sdc.enabled` を省略すると有効。送信には接続先の登録と同意が必要。[導入方式ごとの配置と停止](SDC_SELF_MONITORING.md) |
| 診断の自動送信 | 診断イベントの自動送信には監視とは別の同意が必要です。ローカルの `doctor --share` は手動で共有するための表示です。 |
| 遠隔支援・限定再起動 | 定型診断や限定再起動には対象案件、顧客の同意、署名、期限付きの権限が必要です。顧客向けの接続条件は[状態監視の手順](SDC_SELF_MONITORING.md)を確認してください。 |
| バックアップ・端末復元 | ローカル静的DBは日次・3世代（MCS 訪問薬剤管理の台帳も同じ）。暗号化offsiteの`backup.enabled`は既定OFF、鍵・独立receipt・保持等を明示設定 |
| 更新・中断復旧・rollback | 既存の計画・確認・lock・互換判定を使用。DB復元等の権限を追加しない |

## 1. 共通の前提条件

| 項目 | 要件 |
|---|---|
| OS | macOS 13 以降（Keychain・launchd を使用。他 OS は収集本体のみ手動で動くが未検証） |
| CPU・メモリ | ローカルAIはApple siliconを推奨。installerはarm64以外では警告しますが、性能や正式対応を保証しません。RAMの最低値・推奨値は未測定で、installerにRAM容量の合否判定はありません |
| 実行ユーザー | 普段使いのユーザー。`install.sh` は root / `sudo` 実行を拒否する |
| Xcode Command Line Tools | `xcode-select --install`（git と Homebrew が必要とする） |
| Homebrew | `brew` が使えること（Path A で `--no-brew` を使わない場合） |
| Python | `install.sh` は両形態でPython 3.14系（`<3.15`）の実行環境を用意する。Hermesはhermes-agentのvenv、独立モードはMCS専用venvを使う。`--no-brew`では必要なPythonを別途準備する。通常の実行・診断はPython ≥3.14が必要。更新前のPython 3.10互換は移行用の限定経路であり、通常動作の対応下限ではない |
| SQLite | 定期ジョブ・復旧 watchdog を実際に動かす Python がリンクする SQLite が WAL-reset 修正済みであること: 3.51.3 以降、または 3.50 系は 3.50.7 以降・3.44 系は 3.44.6 以降。`sqlite3` コマンドの版ではなく、その Python の `sqlite3.sqlite_version` で判定する。macOS 標準 `/usr/bin/python3` の SQLite（3.51.0 など）は対象外のため、復旧 watchdog には `--recovery-python` で安全な独立 Python を指定するか `--no-recovery` を使う。影響版・版不明は `services`・`update`・installer stage 6 が変更前に停止する |
| Google Chrome | MCS にログインしたプロファイルで CDP ポート `:9333` を使う |
| ディスク | `--preflight`の導入前閾値は基本6 GBに、選択されたモデルの容量を加えた値（Qwen3.5-9Bでは約12 GB、Qwen4-35B-A3Bでは約38 GB）。`--no-llm`または必要なモデルファイルがすべて既存なら6 GB。閾値は長期運用の必要容量ではなく、DB・添付・ログ・バックアップは利用量に応じた余裕が必要 |
| MCS アカウント | ログイン ID とパスワード（自動再ログイン `auto_login` で使用） |
| TYPESAFE_API_KEY | 外部Jev用。MCSの `.env`（0600）に登録すると、`semantic.judge=jev` の品質確認で使用。未登録でも意味解析はローカルで動く |
| MCS_ANTHROPIC_API_KEY | Anthropic用。MCSの `.env`（0600）に登録し、利用先の設定に従って患者文脈更新・履歴解析に使用 |
| MCS_OPENAI_API_KEY | OpenAI用。MCSの `.env`（0600）に登録し、選択時は用途別モデルで患者文脈更新・履歴解析に使用 |
| 通知先アプリ | Slack app・Discord botは両形態で作成・権限設定（付録A/B）。Path Bでは[独立モード](STANDALONE.md#slackとdiscordの接続準備)へ認証情報を登録する。LINE WORKS Botは両形態で[独立接続](LINEWORKS.md)を設定 |

各施設の設定は、その施設の `~/.mcs/config.json`（0600）に保存します。初回導入時に自動で作成し、共通設定と Anthropic・OpenAI・Jev の設定を一緒に管理します。提供元を切り替えても、選んでいない提供元の値を保持します。設定の変更は設定画面またはCLIから行います。APIキーは引き続きMCS専用の `.env` で管理します。
提供元設定の全ファイルを保存した直後に中断し、保留記録が残った場合は、担当者が `mcs_setup.py provider-pending-finalize --operation <記録のoperation> --confirm-human --reason <理由>` を実行できます。保存済みファイルと記録のハッシュが一致すると、承認を記録して保留記録を退避します。
外部Jev・Anthropic・OpenAIには患者名を含み得る本文・文脈を匿名化せず送ります。`semantic.judge=local` の判定はTypeSafeへ送りません。キー登録前に[対象・予算・保持条件](CLOUD_LLM.md)を確認してください。明示したOFFと低い予算は維持します。

導入時の取得物と運用中の通信は別です。基本ツールはHomebrew、Python依存はPyPI、Hermes連携本体はGitHub、モデルはHugging Faceから必要に応じて取得します。モデル・Chrome・通知SDKはこのリポジトリへ同梱していません。`--no-llm`はモデル取得とAI常駐の設定を省略しますが、AIの処理が利用可能になったことを意味しません。

ローカルAIモデルの自動選択では、対応済みのQwen GGUFがすでに `models/` にあれば容量の大きいモデルへ置き換えずに再利用します。未導入のMacでは、どの低スペックMacでも下限をQwen3.5-9Bとし、次の容量・チップ条件で上位モデルを選びます。

| 条件 | 選択 | 取得量 |
|---|---|---:|
| 24 GB未満、またはメモリ量を検出できない場合 | Qwen3.5-9B Q4_K_M | 約5.7 GB |
| 24 GB以上32 GB未満 | Qwen4-35B-A3B UD-IQ3_XXS（2分割） | 約28.7 GB |
| 32 GB以上36 GB未満 | Qwen4-35B-A3B UD-IQ4_XS（2分割） | 約32.0 GB |
| 36 GB以上48 GB未満 | Qwen4-35B-A3B UD-Q4_K_XL（2分割） | 約36.2 GB |
| 48 GB以上64 GB未満 | Qwen4-35B-A3B UD-Q6_K（2分割） | 約50.9 GB |
| 64 GB以上128 GB未満 | Qwen4-35B-A3B UD-Q8_K_XL（2分割） | 約62.3 GB |
| 128 GB以上512 GB未満のMax/Ultraチップ | Qwen3.5-122B-A10B Q4_K_M（3分割） | 約76.5 GB |
| 512 GB以上のUltraチップ | Qwen3.5-397B-A17B Q4_K_M（6分割） | 約244.1 GB |
| 上記以外の128 GB以上のチップ | Qwen4-35B-A3B UD-Q8_K_XL（2分割） | 約62.3 GB |

近年のMacでは、16 GBのMac mini・MacBook Air・iMacはQwen3.5-9B、24 GB以上のMacはメモリに応じたQwen4-35B-A3B、128 GBのMacBook Pro・Mac StudioのMax構成と256 GBのMac Studio Ultra構成はQwen3.5-122B-A10B、512 GBのMac Studio Ultra構成はQwen3.5-397B-A17Bが対象です。Qwen4は24 GBではUD-IQ3_XXS、32 GBではUD-IQ4_XS、36 GBではUD-Q4_K_XL、48 GBではUD-Q6_K、64 GB以上ではUD-Q8_K_XLです。チップ名やメモリを検出できない場合は安全側のQwen3.5-9Bです。Qwen4-35B-A3Bにはllama.cpp 1.1.1以降が必要で、engramをSSDから読み、内蔵MTPと非thinking向けの設定を使います。自動判定を明示的に変える場合は、導入前に `MCS_LOCAL_MODEL` を `qwen3.5-9b`・`qwen3.8-27b`・`qwen3.6-35b-a3b`・`qwen4-35b-a3b-iq3xxs`・`qwen4-35b-a3b-iq4xs`・`qwen4-35b-a3b-q4kxl`・`qwen4-35b-a3b-q6k`・`qwen4-35b-a3b-q8kxl`・`qwen3.5-122b-a10b`・`qwen3.5-397b-a17b` のいずれかへ設定してください。`qwen4-35b-a3b` と `qwen4` はUD-IQ4_XSの別名です。

必要なメモリと処理速度は、使うモデルと同時に動かすサービスに合わせて導入先のMacで確認してください。

## 2. Path A — hermes-agent アドオン（全機能）

### A-1. リポジトリの取得と依存の自動導入

```bash
git clone https://github.com/yusuketakuma/hermes-mcs.git
cd hermes-mcs
./install.sh --mode hermes --preflight   # 読取り専用の事前チェック（正常 / 注意 / 要対処 と 対処: を表示）
./install.sh --mode hermes               # 冪等: 何度実行しても既存分は skip、中断分は再開
```

`./install.sh -h` が全オプションを表示する。主なもの:

| オプション | 動作 |
|---|---|
| `--preflight`（別名 `--check-only`） | 前提条件を読取り専用で確認し `正常`/`注意`/`要対処` を表示。要対処には `対処:` 行で直し方が付く。要対処が1つでもあれば exit 1。何も書き込まない |
| `--dry-run` | preflight に加えて、各ステージが何を作成・変更するか（`[新規]`/`[既存]`）を表示。何も書き込まない。要対処があれば exit 1 |
| `--mode hermes\|standalone` | 実行方式。省略時は既存 `config.json` の `runtime_mode` を引き継ぎ、それも無い初回の対話実行では尋ねる（Enter=standalone）。設定のない初回の非対話実行も standalone。既存データだけがある場合は安全側に hermes を保持。standalone では位置引数 `HERMES_HOME` は指定不可（[STANDALONE.md](STANDALONE.md)） |
| `--recovery-python PATH` | 復旧 watchdog（stage 6）を実行する既存の独立 Python の絶対パス。何かを書き込む前に Python ≥3.14 と SQLite の WAL-reset 修正を検証し、更新されるチェックアウト内の実行ファイルは拒否する。私有 `config.json` の `recovery_python` に保存される（後から `mcs_setup.py init --yes --recovery-python <絶対パス>` でも変更可）。未指定時は `/opt/homebrew/bin/python3.14`・`/usr/local/bin/python3.14`・`/usr/bin/python3.14` の順で最初に実行できるもの。代替 Python の自動選択・導入はしない |
| `--force-repo` | 別の checkout から導入済みの環境（plugin symlink・`~/.mcs-recovery/repo_path`・services）を、この checkout に切り替えることを許可する（§A-7） |
| `--no-brew` / `--no-llm` / `--no-plugin` / `--no-services` / `--no-recovery` | ステージ 1 / 4 / 3 / 5 / 6 をスキップ（下記） |
| `[HERMES_HOME]`（位置引数） | 既定 `~/.hermes`。既定以外は services ステージが非対応のため `--no-services` 併用が必須（無いと exit 2） |

- 未知のオプション（`-x` など `-` で始まる引数）や2つ目の位置引数は
  exit 2。root / `sudo` での実行は拒否する（exit 1）
- 環境変数 `HERMES_HOME` は使われない（引数と異なる値なら警告し、
  導入先は引数か既定 `~/.hermes`）
- 新しく作るファイル・ディレクトリは所有者のみ読み書き可（`umask 077`。
  既存ファイルの権限は変えない。brew の導入物は brew 既定の権限）
- git worktree から実行すると警告する — services と plugin がその
  worktree を指すため、削除すると壊れる。main checkout から実行する

一部導入済みの環境ではステージ単位でスキップできる:

```bash
./install.sh --no-llm        # 自前の LLM サーバを使う
                             #   （MCS は 127.0.0.1:8080 の
                             #     OpenAI 互換エンドポイントを期待）
./install.sh --no-plugin     # プラグイン導入を自分で管理する
                             #   （interactive=off のテキスト通知のみ
                             #     なら不要）
./install.sh --no-brew       # brew 管理外の依存を自前で用意済み
./install.sh --no-services   # launchd/cron 登録を後で行う
./install.sh --no-recovery   # 復旧 watchdog を導入しない
```

フラグ無しでも検出ベースで skip する: `:8080` で OpenAI 互換
エンドポイントが応答し、`ai.mcs.llamaserver` の plist も無ければ
llama-server の導入・モデル DL をスキップし、導入済みの
`plugins.enabled`・launchd agent・hermes cron・`~/.hermes/hermes-agent`
checkout はそのまま残る。`:8080` を占有する自前サーバがある場合、
そのサーバが MCS の LLM として使われる（`/slots` が `SLOT_COUNT` と
一致するか `check` が検証する）。`hermes` が既に PATH にあっても
ステージ 2 の venv（`~/.hermes/hermes-agent/venv`）は作る — services が
全ジョブをこのインタプリタで起動するため。

実導入の6ステージは、`install.sh`がhashを確認した`deployment/install/runtime.sh`の私有コピーから実行します。補助スクリプトを含む完全な配布版を使ってください。

`install.sh` が行うこと（6 ステージ）。**失敗したステージで install は
止まり**（非 0 終了・`エラー: 導入を中断しました。失敗した段階の原因を確認してください。<段階名>の段階で止まっていました。同じコマンドを再実行すると途中から再開します。`）、後続ステージは実行されない。原因を直して
再実行すると、既存の状態を確認して必要な段階を進める:

| # | 内容 | 再実行・失敗時 |
|---|---|---|
| 1 | brew パッケージ: `git` `python@3.14` `uv` `llama.cpp` `google-chrome`(cask)。導入済みは skip | `brew` が無い・`brew install` 失敗で停止 |
| 2 | hermes-agent を pin 済み commit で `~/.hermes/hermes-agent` に clone・venv 構築。固定依存を使う場合はその導入・照合を行う。それ以外では、Hermesのcheckout内で `uv pip install --python "$VENV_PY" -e ".[messaging]"` を実行する。`~/.local/bin/hermes` shim を作成。既存 checkout は保持し、pin 不一致は警告のみ。MCS のものでない shim ファイルは上書きしない | `uv` が必要。中断した clone/checkout・Python の無い venv・失敗した依存導入は再実行時にやり直す。clone・venv・依存導入の失敗で停止 |
| 3 | `~/.hermes/plugins/mcs-discord-commands` をこのリポジトリの `hermes_plugin/` に symlink + `hermes plugins enable`（discord/slack 両対応の1プラグイン。導入済みなら skip） | 同名の非 symlink がある・enable 失敗で停止 |
| 4 | llama-server を `ai.mcs.llamaserver` LaunchAgent で常駐化（`127.0.0.1:8080`・`-np 3`）。対応済みQwen GGUFが `~/.hermes/models/` にあればそれを維持し、なければMacのメモリとチップに応じたQwen GGUFを固定版でDLする。hermes 管理の `ai.hermes.llamacpp` の plist があれば導入せず、未ロードで `:8080` も無応答なら bootstrap コマンドを警告で案内。plist 内容が変わった場合、サーバが応答中なら再読込せず適用コマンドを警告で案内（処理中の要求を切らない）、無応答なら再読込 | モデルは固定した Hugging Face の revision から DL し、`.part` から続きを再開（`curl -C -`）。DL 後は `install.sh` に記録した sha256 と照合（`MCS_MODEL_SHA256` による上書きは `MCS_ALLOW_MODEL_SHA_OVERRIDE=1` を併せて指定したときだけ有効で、警告を出す）し、不一致なら `.part` を消して停止。分割GGUFは全ファイルを照合する。`llama-server` 不在・DL 失敗・bootstrap 失敗で停止 |
| 5 | `~/.mcs/data{,/cmd,/cmd_int}` を作成し、`mcs_setup.py services` — 常駐サービスとHermes cronの定期8件（`backup.enabled=true`ならoffsiteを加え9件）の配置・登録（§6 参照） | services が問題を報告したら停止 |
| 6 | 復旧 watchdog `org.mcs.recovery` を独立系統で導入（`~/.mcs-recovery/mcs_recover.py`と補助4ファイルを同じ世代で配置。旧入口の`.prev`と対応する`runtime-<世代hash>`を一体で保持。復旧対象の checkout を `~/.mcs-recovery/repo_path` に記録。15分間隔で中断した update を復旧）。内容・記録が変わった時か未ロード時だけ再読込 | macOS では配備前に復旧用 Python（既定は `/opt/homebrew/bin/python3.14`・`/usr/local/bin/python3.14`・`/usr/bin/python3.14` の順で最初に実行できるもの、または `--recovery-python`）の Python ≥3.14 と SQLite の WAL-reset 修正を検査し、影響版・版不明なら tool・plist を配備せず停止（自動で別 Python へ切り替えない）。bootstrap 失敗でも停止 |

初回導入の途中では `~/.mcs/.install-claim.json`（書込み中は `.install-claim.json.tmp`）が残ることがあります。これは初回導入と既存導入を区別するための確保記録で、install.sh が再実行時に検査し、導入内の記録へ移し終わると削除します。手で消したり書き換えたりせず、原因を直して再実行してください。両ファイルはソースツリーへ入れない運用のため `.gitignore` に登録しています。

ステージ2の最後に、接続方法にかかわらず `~/.mcs/config.json` がなければ本人だけが読み書きできる設定ファイルを作成します。既存の設定は保持し、`--preflight` と `--dry-run` では作成しません。ファイルの作成だけでは初期設定は完了しません。

最後に「ソフトの準備が完了しました」として各段階の結果と、次に実行する
初期設定のコマンド（`mcs setup` と venv インタプリタのフルパス付きの `init`）、
設定後の `check` が表示される。対話端末では、そのまま初期設定へ進むか
後で行うかを選べる。非対話で設定する場合は、
[SETUP_AGENT.md の「5-1. 設定ウィザード実行」](SETUP_AGENT.md#5-1-設定ウィザード実行)
にある `init --yes` の例を参照する。

### A-2. 通知先（Slack / Discord）側の準備

通知先は **Slack を推奨**します（カード操作がコンパクトで、導入も
`hermes slack` コマンド一発。Discord も同じカード形式で使えます）。

収集する値:

| 用途 | 値 | 入手先 |
|---|---|---|
| Slack | `SLACK_BOT_TOKEN`（`xoxb-`） | api.slack.com → Install App |
| Slack | `SLACK_APP_TOKEN`（`xapp-`） | 同上 → Socket Mode で `connections:write` 付き生成 |
| Slack | `team_id`（ワークスペースID） | Slack 管理画面や API |
| Slack | `application_id`（api_app_id） | api.slack.com → Basic Information |
| Slack | `channel_id` | チャンネル名 → チャンネル詳細 → 最下部の ID |
| Slack | member ID（許可ユーザー） | プロフィール → ⋮ → Copy member ID |
| Discord | `application_id` | Developer Portal → General Information |
| Discord | `guild_id`（サーバーID） | Discord 開発者モード → サーバー名右クリック |
| Discord | `channel_id`（カード投稿先） | 同上 → チャンネル右クリック |
| Discord | `DISCORD_BOT_TOKEN` | Developer Portal → Bot → Reset Token（**一度しか表示されない**） |
| Discord | 自分の user ID | 開発者モード → 自分の名前右クリック → Copy User ID |

アプリ・bot の作成手順は hermes-agent リポジトリのドキュメントを
**付録A（Discord）・付録B（Slack）に転記済み** — そちらをそのまま
使える。MCS 側で必要な権限は付録内の「MCS に必要な最小権限」を参照。

### A-3. `mcs_setup.py init` — 設定ウィザード

```bash
~/.local/bin/mcs setup init
```

（`mcs setup` は導入済みの実行方式に合わせて正しいvenvを選ぶ。直接実行する場合の
インタプリタは standalone が `~/.mcs/venv/bin/python3`、Hermes連携が
`~/.hermes/hermes-agent/venv/bin/python`。`mcs_setup` の実行は Python ≥3.14 が必要で、
macOS 標準の `/usr/bin/python3` は3.9系で古い）

対話ウィザードで推奨コースと詳細コースを選びます。推奨コースは必須情報・通知先・権限範囲を確認します。通知スレッドと通知のまとめ方も、必要な場合に質問します。質問しない設定は既存値を保持し、未設定ならその版の既定値を使います。詳細コースは全設定を順に案内します。各項目は説明と選択肢を表示し、Enterで表示された値を使います。関連機能がオフの項目は自動スキップします。オン・オフを選ぶ機能は、通知のまとめ方・朝のまとめ通知・通知カードからのMCS操作・取り込む投稿と履歴・添付資料と患者のまとめ・確認が必要な内容の通知・更新と保守のジャンルに分け、各質問の前に機能の説明を出します。値を設定済みの項目にも推奨の値を並べて表示します。推奨コースでも朝のまとめ通知・確認が必要な候補の表示・MCSへのスタンプ送信・返信ごとのカード（Discord）・新しい版の扱いを質問します。新しく質問に加えた機能（下の表の「版の既定に従う」）は、未設定のまま推奨を選ぶと設定に書き込まず、その版の既定に従います。保存前の確認では、機能のオン・オフをジャンル別に推奨の値と並べて表示します。`init` が行うこと:

- `~/.mcs/config.json` の既存値を保持し、必要な設定を保存（0600）。ファイルがなければ作成
- Keychain `mcs-adapter` へ MCS パスワードを登録
- `~/.mcs/.env` に `MCS_PASSWORD`（Keychain ロック中のフォールバック）
  と `TYPESAFE_API_KEY`・`MCS_ANTHROPIC_API_KEY`・`MCS_OPENAI_API_KEY`（環境変数で渡した場合）を保存
- `notify.interactive=slack`/`discord` を選んだ場合、実行方式に合わせて接続設定を保存する:
  - Hermes連携では、プラグイン settings を serving profile の config.yaml へ
    （`hermes -p <profile> config set` 経由 — snapshot/inbox/
    allowlists/scope 一式。Slack は `slack_*` settings キーにマップされる）と、
    `SLACK_BOT_TOKEN`+`SLACK_APP_TOKEN`（Discord は `DISCORD_BOT_TOKEN`）を同 profile の `.env` へ書き込む
    （stdin 経由、argv には載せない。既設定済みのトークンは残る）
  - standaloneでは、同じトークンを `~/.mcs/data/slack-credentials.json` または
    `~/.mcs/data/discord-credentials.json` の私有JSONへ保存し、許可ユーザー・プロジェクトなどの範囲は
    `config.json` の `notify.slack` / `notify.discord` に保持する

非対話でも実行できる（CI・再現用）。standaloneのSlackの例:

```bash
# MCS_SETUP_PASSWORD と通知先トークンは対話入力か安全な端末で環境変数に準備し、履歴に平文を残さない
~/.local/bin/mcs setup init --yes \
    --login-id <ID> --notify-target slack:<チャンネルID> \
    --set 'notify.interactive="slack"' \
    --set 'notify.slack={"profile":"P","application_id":"A","team_id":"T","channel_id":"C","allowed_user_ids":["U"],"project_ids":[1],"project_ids_auto":false}'
```

`--set` の値は JSON（文字列は内側の引用符が必要）。Hermes連携では、上記の接続設定に加えて
`--plugin-profile <serving profile>`・`--plugin-user-ids <uid>`・`--plugin-project-ids <pid>`
を指定する。standaloneのDiscordでは、例えば次のように接続と許可範囲を1つのJSONへ入れる:

```bash
~/.local/bin/mcs setup init --yes \
    --login-id <ID> --notify-target discord:<チャンネルID> \
    --set 'notify.interactive="discord"' \
    --set 'notify.discord={"profile":"P","application_id":"A","guild_id":"G","channel_id":"C","allowed_user_ids":["U"],"project_ids":[1],"project_ids_auto":false}'
```

トークンは `DISCORD_BOT_TOKEN`。Hermes連携のDiscordでは `--plugin-chat-ids` も指定する。
standaloneでは必要に応じて `allowed_chat_ids` も `notify.discord` へ入れる（省略時はカード投稿先）。
例は `init --help` の末尾にも表示される。

Slack・Discordとも、指定profileの所有者を確認できる接続だけが配送workerを起動します。Discordは設定したapplication_idと実bot IDも照合します。更新後は使用中の全profileのgatewayを再起動し、指定profileの`worker_started`を確認してください。所有者不明・不一致・起動失敗はdoctorで区別し、gatewayのPIDが生存していることだけを配送成功の根拠にしません。

複数の通知経路を使う場合は、従来の `notify.<transport>` を `default` 経路として残し、追加経路を `notify.routes` の配列へ `{route_id,transport,profile,application_id,guild_id|team_id,channel_id}` で設定します。経路ごとの世代は `notify.route_epochs.<route_id>` に入れ、`default` は従来どおり `notify.route_epoch` だけを使います。同じ宛先を2経路へ重複設定できません（`default` を含め、送信方式とチャンネルIDが同じなら `profile` などが違っても同じ宛先です。Discord の `02` と `2` も同じチャンネルとして扱います）。追加・変更後は Hermes gateway、standalone、または LINE WORKS adapter を再起動します。旧版へ戻す場合は、新しい経路向けの未配送分を処理または破棄し、`notify.routes` を外して単一経路へ戻してから再起動してください。旧workerは新しい経路の宛先を解釈しないため、そのまま戻すと追加経路向けの本文・添付が残ります。

- 既存の `~/.mcs/config.json` が壊れている（JSON として読めない・
  オブジェクトでない）場合、`init` は何も書かずに停止する（exit 1）。
  手で直すか、`init --yes` で退避して既定値から作り直す。本人所有で
  内容を確認できる1 MiB以下の通常ファイルまたはシンボリックリンクは、
  `config.json.corrupt-<日時>` へコピーする。通常ファイルの退避先は0600で、中身を保持する。
  シンボリックリンクはリンク自体をコピーし、リンク先は変更しない。
  開始時に1 MiB超、読取不能、FIFO、複数のハードリンクがある通常ファイルの場合は退避せず停止する。
  コピーや保存に失敗した場合は表示された案内に従って状態を確認する。親フォルダーのmodeで本人以外に書き込みが許可される場合も
  停止し、シンボリックリンクではmodeで本人以外のアクセスが許可される場合も停止する。
  これらは所有者とmodeの検査であり、ACLによるアクセスは別途確認する
- `init` は通知接続の設定後、Hermes連携で対話通知を使うときは gateway を同期し、
  standaloneでは独立connectorを初期化する。どちらでも `check` を自動実行する。
  設定書込み・同期・チェックの失敗は成功扱いにしない

設定キー全一覧は §4 を参照。個別キーは `--set KEY=JSON`（例: `--set self_posts=true`）、Jev 連携は `--semantic-mode`（`auto`/`off`/`shadow`/`assist`/`enforce`）で指定できる。

### A-4. サービスの再同期と再検証（更新・復旧時）

過去版からの更新（データ移行・install.sh再実行を含む）は、AIエージェントに
[更新実行手順書](UPGRADE_AGENT.md)を読ませて実行できます。

```bash
~/.hermes/hermes-agent/venv/bin/python mcs/ops/mcs_setup.py services   # launchd + hermes cron + gateway
~/.hermes/hermes-agent/venv/bin/python mcs/ops/mcs_setup.py check      # 必須条件の検証（exit 1 で失敗）
~/.hermes/hermes-agent/venv/bin/python mcs/ops/mcs_setup.py doctor     # 範囲別の件数だけの読取り診断（不具合報告用）
```

- `services` — 取込監視2本、抽出ワーカー3本、ヘルス監視と、`sdc.enabled` を省略または `true` にしたときの `local.mcs-sdc` をlaunchdへ登録（既定は7件、`sdc.enabled=false` なら6件）。hermes cronの定期8件も登録（冪等・
  `--dry-run` で確認可。内容差分は reconcile）。`backup.enabled=true`の場合は
  offsite backupを追加してcron 9件になる。`notify.interactive`
  が `discord`/`slack` のとき `hermes gateway install` + `start` で
  gateway 常駐化も行う。全 wrapper・plist は
  `~/.hermes/hermes-agent/venv/bin/python` で起動するよう描画される
  ため、このインタプリタが無い（または Python ≥3.14 でない）場合は
  何も描画せず exit 1 で止まる（install.sh の再実行でステージ 2 が
  venv を作り直す）
- `check` — 次の順に検証し、エラーを優先度順に並べる:
  1. 定期ジョブの実行基盤: services 用インタプリタ
     （`~/.hermes/hermes-agent/venv/bin/python`）、`hermes` が launchd の
     最小 PATH（`~/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin`）でも解決
     できるか、復旧 watchdog `org.mcs.recovery`（導入有無・repo 版との
     差分・`~/.mcs-recovery/repo_path` がこの checkout か・ロード状態）、
     llama-server agent（`ai.hermes.llamacpp`/`ai.mcs.llamaserver`）の
     ロード状態
  2. config: 読める JSON か、必須キーの型、任意キーの範囲
  3. マシン: Keychain 存在と読取可否、Chrome バイナリ、ローカルLLM
     到達性とスロット数、`hermes send` の解決、gateway の supervised
     状態、semantic 有効時の TYPESAFE_API_KEY、LaunchAgent の配置と
     ロード状態、admission broker の経路表
  4. 配置 drift: `~/.hermes/scripts/` の wrapper が repo から描画した
     内容と一致するか

  出力は `注意:` / `問題:` 行の後、エラーがあれば
  `動作を妨げる問題がN件あります。次の順で修正してください:` に番号付きで要約（各項目に
  `対処:` 行）、最後に `設定確認: 正常／要修正 （問題N件、注意N件）`。
  上から順に直して再実行する
- `doctor` — 既定ではローカルの読取りだけで、configuration・
  interpreter・runtime・recovery_runtime などの範囲ごとに状態と
  error/warning の件数だけを表示する（パス・値・メッセージは出さない）。
  `check` は実行しない。`llm`・`services`・`credentials`・`data` は既定で
  `not_checked` で、`not_checked` は正常を意味しない。`--probe llm` /
  `--probe services` で明示した範囲だけ追加確認する。終了コードは
  いずれかの範囲が `blocked` のときだけ 1。drift・`hermes` の解決・
  Keychain・launchd agent のロード状態を含む blocker 一覧は `check` で確認する

### A-5. 動作確認

#### 初回の専用Chromeとセッション確認（両モード共通）

初回は、専用プロファイルの準備・本人のログイン・CDPの稼働・MCSセッションへの到達・収集を別々に確認します。ソフトの導入やCDPの応答だけでは、MCSへ接続済みとは扱いません。CDPも保存済みトークンもない状態では初期認証が`bootstrap_error`で止まるため、自動再ログインがChromeを準備することを前提にしません。

CDPは同じMacの別ユーザーからも到達できるため、他にログイン可能なアカウントがある、または確認できない環境では、以下のCDP起動・セッション確認へ進まず管理者に相談します。`manual_required:multi_user_host`が出た場合は停止を保持します。専用OSユーザーを追加しただけで解消したとせず、アカウントの削除や安全ゲートの解除で回避しません。

1. 本人の端末で次を実行します。導入時のMCS保存先にある`chrome-profile`を専用プロファイルとして、MCSのログイン画面を専用Chromeで開きます（普段のChromeプロファイルはコピーしません）。同じプロファイルのChromeがすでに動いていればそれを使い、重ねて起動しません。

   ```bash
   ~/.local/bin/mcs setup browser
   ```

2. 開いた専用Chromeで、本人がMCSへログインします。ID・パスワード・Cookie・トークンを端末やチャットへ入力・貼付けしません。コマンドはログイン欄を自動入力しません。
3. ログインできたら端末でEnterを押します。コマンドは既存アダプターで1回だけ読取りのセッション確認を行い、「ログインした状態を確認しました」と表示したら完了です。確認できたトークンは定期収集と同じ本人専用のキャッシュへ保存し、トークン・患者情報は表示しません。まだ確認できなければ、ログインを済ませて再度Enterを押します（`q`で中止）。
   アカウントのプロフィールを読めない場合は警告だけを表示して進みます。この場合は登録の確認も表示されず、mcs_account_user_id は保存されません（収集は始まりますが、スタンプ送信はアカウントを証明できるまで動きません）。
   確認できると、ログイン中のアカウントの表示名と施設を示します。まだアカウントを束縛していない導入では「このアカウントは薬局共有のMCSアカウントですか？」と尋ね、`y`と答えた場合だけユーザーID（`mcs_account_user_id`）を設定へ保存します。個人アカウントや不明なときはEnterで進みます（保存しません）。設定済みのIDと異なるアカウントでログインしている場合は「停止:」と対処を示して進みません。薬局共有アカウントでログインし直してからもう一度実行してください。
4. `停止:`と表示された場合は、続く`対処:`に従います。他にログインできるOSアカウントがあると`manual_required:multi_user_host`と同じ理由でChromeを開かずに止まります。初期設定（`mcs setup`）が正常に終わると、続けてこの手順へ進むかを尋ねます。アカウントの分岐は、Slackなどの通知だけならMCSアカウントのみ、ローカル常駐画面を使うならMCSアカウント・最初の管理者・薬局スタッフの順です。職員側の案内と登録リンクは `mcs setup accounts --local-staff` で行います。

5. セッション確認が成功してから、承認した範囲の初回収集と通知到着を確認します。未実施・失敗なら、その段階を未確認として残します。standaloneは[独立モード](STANDALONE.md)のPythonを使います。

**初回の履歴と新着通知**　Hermes・standaloneともに、通常の導入では10分ごとに未読を確認します。複数のグループに未読があるときは、MCSの一覧で最後の投稿時刻が新しいグループから取得します。履歴を取り込んでいる間も、新着の通知は履歴の完了を待ちません。

各グループを初めて認識した時刻より前の投稿と、投稿時刻が分からないものは、履歴として保存します。過去の投稿にその時刻以降の返信が付いたときは、返信に通常の通知条件を適用します。収集後の配送状況や親スレッドの確認によって、到着までに時間がかかることがあります。[新しく認識した患者の履歴](USER_GUIDE.md#新しく認識した患者の履歴)

以下のPath Aの例は実データの取得・通知・既読化を伴うため、その範囲が承認済みの場合だけ進めます。

```bash
# 収集（手動で1回実行 — 以後は cron が定期実行）
PY=~/.hermes/hermes-agent/venv/bin/python   # install.sh が作った venv（標準の python3 3.9 系は不可）
"$PY" mcs/ingest/run_check.py --json --download-files --mark-read

# 状態確認
"$PY" mcs/views/mcs_view.py status
"$PY" mcs/views/mcs_view.py signals
cat ~/.mcs/data/health.json                # collection/extraction 状態
tail ~/.mcs/data/mcs.log                   # 実行ログ
```

Discord を使う場合は、対象チャンネルで新着投稿があるとカードが投稿
され、コンパニオンスレッド `💬 患者名 — MM-DD` に本文＋添付が届く。

### A-6. 運用上の注意

- **macOSの常駐処理はユーザーログイン中だけ動く** — 停電・macOS更新・不意の再起動のあとは、導入したユーザーがログインするまで収集・通知・ローカルAI・復旧監視は再開しない。常時稼働させるMacでは、再起動後のログイン担当、スリープ停止、停電後の自動起動を管理担当者と決める。自動ログインはFileVaultと併用できず、物理アクセスと画面ロックの管理が必要
- **`hermes_plugin/` のコードを変更・更新したら `hermes gateway
  restart` が必須** — gateway は plugin を起動時に読み込む長寿命
  プロセス。再起動しないと新形式 spec を旧 worker が処理し、カード
  だけ届いてスレッド本文・添付が欠落する。
  リンクボタン（`MCSで開く`）や人名表示（`parts.mentions`）を含む
  カードは、旧 worker では配送されず保留される（再起動後に配送）
- **カードを操作できる人を増やす（Discord）** — 薬局スタッフ全員に
  ロールを付け、そのロール ID を `allowed_role_ids` に入れる:
  `~/.local/bin/mcs setup --plugin-role-ids <role id>[,<role id>]`
  （または `hermes -p <profile> config set
  plugins.entries.mcs-discord-commands.settings.allowed_role_ids
  '["<role id>"]'`）。guild ID（@everyone ロール）は指定できない。
  ロールを取得できないメンバーは許可されない（fail closed）。ユーザー単位なら `allowed_user_ids` に列挙する。
  いずれも設定後に `hermes gateway restart`。Slack は
  `slack_allowed_user_ids` に複数の member ID を列挙する
- Slack カードを使う場合は `notify.interactive="slack"` +
  `notify.slack` ブロック（`profile`・`application_id`・`team_id`・
  `channel_id`、**guild_id は不可**）。wizard/init の対応で
  プラグイン settings（`slack_adapter_enabled: true` +
  `slack_team_id`/`slack_application_id`/`slack_channel_id`/
  `slack_allowed_user_ids`/`slack_profile`/`project_ids`/
  `data_root`）と `SLACK_BOT_TOKEN`/`SLACK_APP_TOKEN` を serving
  profile に自動で書き込む — 既設定の値は保持される
- **Slack カードを送るのは `slack_profile` で指定した profile だけ** —
  複数 profile を1つの gateway で動かす場合、他の profile が同じ plugin
  settings を引き継いでいても、その Slack 接続はカード配送を始めない。
  見送った接続はイベントログ `hermes.plugin.mcs_slack` に
  `worker_disabled`（`reason=profile_mismatch`）を1行残す。カードが
  届かないときは、`slack_profile` が配送させたい bot の profile 名と
  一致しているかを先に確認する。plugin のコードを更新した後は上記の
  とおり `hermes gateway restart` で反映する
- **配送の失敗を手作業で再送しない** — `channel_not_found` だけを根拠に
  再送しない（接続した bot の profile 違いでも起きる）。成否不明
  （`unknown`）や再送上限（`resend_exhausted`）の配送も、保存データの
  書換えや強制再送で解除しない。原因を直したうえで、既存の確認・解除の
  手順だけを使う。対応する解除手順がないものは保留を維持し、未解決として
  報告する

### A-7. checkout の場所と移動

導入物は install.sh を実行した checkout の**絶対パス**を指す:
`~/.hermes/plugins/mcs-discord-commands` の symlink、services が描画する
wrapper・plist（`__REPO__`）、復旧ツールが復旧する checkout を記録した
`~/.mcs-recovery/repo_path`（1行のパス。無い場合 `mcs_recover.py` は
`~/.mcs` を復旧対象とみなす）。

- **checkout を移動・再 clone したら、新しい場所で `./install.sh` を
  再実行する**（ステージ 3・5・6 が新しいパスへ張り替える）。移動だけ
  では plugin・定期ジョブ・watchdog が旧パスを指したまま壊れる
- 旧 checkout がまだ存在する場合、install.sh は
  `この Mac は別フォルダ（<旧パス>）から導入されています。` で始まる案内を表示して停止する
  （preflight では 「既存の導入先は別のフォルダです」 の 要対処）。
  切り替える意図なら `./install.sh --force-repo`、そうでなければ旧 checkout
  側の `install.sh` を使う。旧パスが既に存在しなければ競合扱いにならない
- 記録のずれは `check` が
  `復旧監視の対象は<パス>です。` で始まる案内で、現在の導入先との違いを警告する

## 3. Path B — スタンドアローン（Hermesなし・全MCS機能）

収集・保存・検索・抽出に加え、Slack / Discord / LINE WORKSの通知、
対話カード、人承認操作、定期実行、監視、更新・復旧を独立して動かせます。
Hermesが導入済みでも`runtime_mode=standalone`を明示すれば独立モードを使えます。
未指定の既存設定は従来のHermesモードを維持します。

### B-1. 導入・設定

同じcheckoutのルートで実行します。macOSの共通前提条件は§1を参照してください。

```bash
./install.sh --mode standalone --preflight
./install.sh --mode standalone
PY="$HOME/.mcs/venv/bin/python3"
"$PY" mcs/ops/mcs_setup.py init --runtime-mode standalone
"$PY" mcs/ops/mcs_setup.py check
"$PY" -m mcs_standalone status
```

installerは独立venvと公式接続SDK、ローカルLLM、常駐プロセスと復旧watchdogを
用意します。ウィザードがMCS設定・配信先・許可ユーザー・プロジェクト範囲と
認証情報を設定します。初回設定中は接続が起動できず再試行する場合があります。
設定後の`check`はHermes未導入をエラー扱いせず、実際の必須条件を検証します。
`設定確認: 要修正`を想定内として無視しないでください。

### B-2. 接続・常駐・更新

[独立モードの接続・設定・移行手順](STANDALONE.md)を使用します。
SlackはBot/App token、DiscordはBot tokenをowner-onlyの専用ファイルへ保存します。
LINE WORKSの秘密情報は[LINE WORKS手順](LINEWORKS.md)に従い、HTTPS Callbackはカード・操作を使う場合だけ設定します。

独立hostが既存と同じ8定期ジョブ、cmd/cmd_int取込、抽出worker3本を所有します。昼間（JST 08〜20時）は背景2枠、夜間（20〜08時）は背景3枠を使い、新着が来れば次に空く枠を優先して割り当てます。
Hermes cron、手動crontab、旧抽出LaunchAgentを同時に登録しないでください。
既存モードからの切替では`services`が旧manifest所有のMCSジョブだけを停止します。
手動登録のジョブや別プロセスのLINE WORKSアダプターは、対象を確認して別途停止します。
共有Hermes gatewayや他用途のジョブは停止しません。

独立モードの更新後はhost自身が処理終了・ロック解放後に新コードで再起動します。
独立モード非対応の旧タグへは戻せません。必要なら先にHermesモードへ移行します。

## 4. config.json 設定リファレンス

`~/.mcs/config.json`（0600）。`init` の詳細コースが全項目を案内する
（`--set KEY=JSON` で非対話設定も可）。必須は `mcs_login_id` と
`notify_target` の2つのみ。

| キー | 型 | 既定 | 説明 |
|---|---|---|---|
| `runtime_mode` | choice | `hermes` | `hermes` / `standalone`。未指定は既存Hermes連携を維持 |
| `mcs_login_id` | str | — （必須） | MCS のログインID |
| `notify_target` | str | — （必須） | 患者情報の送り先。`discord:<チャンネルID>`・`slack:#ch` 等 `hermes send --to` 形式、又は独自接続の `lineworks:<トークルームID>`。通知を送らない運用では便宜値 |
| `notify.interactive` | choice | `off` | `discord`/`slack`/`lineworks`=対話カード / `off`=テキストのみ |
| `notify.discord.profile` | str | — | 配送に使う hermes プロファイル（interactive=discord 時必須） |
| `notify.discord.application_id` | str | — | Discord アプリケーションID（同上） |
| `notify.discord.guild_id` | str | — | Discord サーバーID（同上） |
| `notify.discord.channel_id` | str | — | カードの投稿先チャンネルID（同上） |
| `notify.slack.profile/application_id/team_id/channel_id` | str | — | Slack 版の配送スコープ（interactive=slack 時必須。guild_id 不可） |
| `notify.lineworks` | object | — | 独自アダプターの Bot・ドメイン・部屋・許可ユーザー・プロジェクト範囲。[設定手順](LINEWORKS.md) |
| `notify.operator` | str | なし | 運用者の Discord ユーザーID |
| `notify.card_thread` | bool | `true`（ウィザード既定。キー未設定のconfigではオフ） | 患者スレッドごとにカードのコンパニオンスレッドを立て本文・添付を配送。Slackの投稿カードはこの設定にかかわらず元投稿のスレッドを使用 |
| `notify.reply_cards` | bool | `true`（版の既定に従う） | Discordで後から届いた返信を1件ずつ別のカードにする。`notify.card_thread=true` のときだけ働く。Slackは設定にかかわらず返信カード、LINE WORKSは対象外 |
| `notify.card_local_link` | bool | `false` | 1件だけを示すカードに、tailnet公開した常駐画面で開くリンクを付ける。リンクは対応待ちの識別子だけを持ち、患者名・患者ID・部屋ID・投稿IDを含まない |
| `notify.card_thread_archive_min` | int | `10080` | 設定キーのみ（自動アーカイブは未実装） |
| `notify.preview_privacy` | `full` / `initial` / `minimal` | `full` | ロック画面などの通知プレビューに出す患者情報。`initial` は氏名を伏せ字にして発信者を省き、`minimal` は「MCS: 新しい投稿」だけ。Discordのスレッド名・LINE WORKSの通知文も同じ扱い（`minimal` のスレッド名は見分けのため `💬 project <番号> — 月-日` を残す）。患者ごとのカード本文は変わらない。まとめ配信の文面はこの設定に従い、`initial` は氏名を1文字目だけにして居室番号を省き、`minimal` は氏名・施設の情報・要約を出さない |
| `notify.route_epoch` | int | `1` | 配送先を変えたとき +1 する番号 |
| `notify_bot_profile` | str | なし | 通知投稿に使う hermes プロファイル（`[a-z0-9_-]+`）。自動作成したMCSLOGだけは、現在の送り先・接続設定と一致する作成記録のprofileを使う。患者情報と既存の明示した運用先のprofileは変更しない |
| `notify_system_target` | str | なし | 稼働状況・エラー・復旧などの送り先。患者情報の本文・カード・まとめ配信にSlackを使う場合は、各送り先と分離を確認できる明示先が必要で、空欄だと運用通知は送信されません。それ以外は空欄で`notify_target`と同じ。患者の通知が埋もれにくくなるため別の送り先を推奨し、未設定・同一先は `check` が案内する。[分離の条件](STANDALONE.md#患者情報と運用通知の送り先) |
| `notify_max_age_h` | num | なし | この時間より古い投稿は通知しない。設定時は期間内の新規取込みを既読でも通知（既読投稿は投稿時刻が必要） |
| `notify_all_replies` | bool | false | 新しく取得した返信を既読でも通知。通知期間（`notify_max_age_h`）は返信にも適用する。初回認識前の投稿、初回認識したグループで投稿時刻が不明のもの、履歴の一括取込みは対象外 |
| `hermes_bin` | str | 自動検出 | `hermes` コマンドのパス |
| `daily_digest.enabled` | bool | `false`（版の既定に従う） | 朝の日次ダイジェスト（件数と ID のみ）を `notify_target` に送る |
| `daily_digest.hour_jst` | int(0-23) | `8` | 日次ダイジェストを送る時刻（JST。この時刻以降の最初の実行で1日1回） |
| `daily_digest.include_names` | bool | `false` | 一覧の project ID に患者名を添える（送信先は `notify_target`） |
| `daily_digest.homecare_notices` | bool | `false` | 在宅台帳の「台帳のお知らせ」の規則ごとの件数を日次ダイジェストに載せる（患者名・薬の名前は載せない）。範囲を絞った一覧（`施設:`・`患者:`・`個人宅` など・`職員:`）では出さない |
| `periodic_summary.enabled` | bool | `false`（版の既定に従う） | まとめ配信（前回のまとめ以降に届いた投稿の要約。患者名を含む）を使う |
| `periodic_summary.target` | str | なし | まとめ配信の専用の送り先（`slack:<チャンネルID>`・`discord:<チャンネルID>`・`lineworks:<トークルームID>`）。Slack は `slack:new` で非公開チャンネル `mcs-matome` を自動作成して、そのIDに置き換える。Discord・LINE WORKS はチャンネル「MCSまとめ配信」を作って指定する。未設定ならチャットへは送らず、記録だけ残す。患者ごとの通知先・運用通知先・カードのチャンネル（LINE WORKS のトークルームを含む）・`notify.routes` の経路と同じチャンネル（スレッド指定や書き方の違いを含む）は設定エラーになり、送信時も送らない |
| `periodic_summary.schedule` | list | 毎日 8:00〜20:00 に60分おき | まとめを出す時刻のルール。各ルールは `days`（`all`・`weekday`＝月〜金で `holidays` 以外・`holiday`＝土日と `holidays`、既定 `all`）と、`times`（例 `["07:30"]`）か `start`・`end`・`interval_min`（10〜720分）のどちらか。JST。書き方は [USER_GUIDE](USER_GUIDE.md) の「まとめ配信」 |
| `periodic_summary.holidays` | list | `[]` | 土日と同じ扱いにする日付（例 `["2027-01-01"]`）。祝日は自動では判定しない |
| `followup_items.retention_days` | int | 180 | 「今日」の対応待ちで、対象が解消して閉じた項目を残す日数（1以上の整数）。過ぎた項目は次の派生処理で削除する。開いている項目は消さない |
| `self_posts` | bool | `false` | 自分の投稿も取り込んで通知（latest probe 経由） |
| `metadata_shadow` | bool | `false` | 監視対象のスタンプを保存のみ再取得。未読保持の実証と監視集合・予算の運用合意後に限り有効化する。shadowの反応値はカード・digest・CLIの反応表示に出さず、CLIでは取得状態・日時・理由のみ参照できる |
| `metadata_refresh_publish` | bool | `false` | `metadata_shadow`の再取得が成功した値をカード・digest・CLIの反応表示へ反映する。失敗時と保存済みのshadow値は反映しない。未読保持の実証と`mcs/views/metadata_report.py`での照合後に限り有効化する |
| `metadata_actors` | bool | `false` | `metadata_shadow=true`も必要。直近7日に動きのあったスレッドの全投稿（先頭・返信）について、スタンプを押した人の氏名・所属・職種を取得し、Slack・DiscordのスレッドとLINE WORKSの原文投稿に氏名・職種を表示する（アイコンは保存しない）。最後の観測状態は無期限に保持し、取消観測時刻を残す（再押下時は解除、全操作履歴は復元しない）（#22-D2・D3、2026-10-03）。shadowと同じtickの予算内で最大4件。氏名の保存・通知先の閲覧範囲と未読保持を確認して有効化する |
| `deep_history` | bool | `true` | 初回に全履歴を遡って保存 |
| `discover_archived` | bool | `false` | アーカイブ済み患者も収集対象にする |
| `trickle_pages` | int(1-40) | `3` | 1回の実行で履歴を遡るページ数 |
| `job_budget_seconds` | num | 既定 | 内部処理の時間予算・秒 |
| `signals.notify` | bool | `false`（版の既定に従う） | アラートを通知に出す |
| `signals.digest` | bool | `true`（キー未設定時。ウィザード既定は `false`） | 複数候補をダイジェストにまとめる |
| `signals.digest_interval_h` | num | 既定 | ダイジェスト間隔・時間 |
| `signals.self_reaction_response` | bool | `false`（版の既定に従う） | 依頼投稿そのものに本人の承知・完了スタンプが観測されたら、薬剤師宛依頼の未応答候補から外す。見ました・他者のスタンプ・未取得は数えない。切替え時に既存候補のresolve・再openが起き得る（#22-D5） |
| `stamps.enabled` | bool | `true`（版の既定に従う） | 通知カードからMCSへスタンプを送る。カード通知・操作者（`stamps.operators`）・MCSアカウント（`mcs_account_user_id`）がそろったときだけ働く。ウィザードはカード通知と操作者があれば質問し、MCSアカウントが未設定の間はオンを明示できない（オフと既定のままは選べる）。[スタンプの仕様](../specs/stamp-management.md) |
| `attachment_ocr.enabled` | bool | `false`（版の既定に従う） | 添付の画像・PDFの文字をこのMacで読み取る。`attachment_ocr.executable`（絶対パス）が必要で、ウィザードはオンにしたときに質問する。[添付の文字起こし](ATTACHMENT_OCR.md) |
| `extract.patient_context.enabled` / `publication` | bool | `true` / `true`（版の既定に従う） | 患者コンテキストの作成 / 作成結果の限定閲覧。以前の名前 `extract.patient_context_nightly` だけがある設定では、ウィザードもその名前のまま読み書きする |
| `extract.patient_state_context` | bool | `false`（版の既定に従う） | 同じ患者の以前の報告を新着の抽出の参考に渡す（効果は確認中） |
| `drug_info_watch` | bool | `true`（版の既定に従う） | 公開されている薬情報の定期的な更新確認。`false` で止める。真偽値以外は設定の誤りになる |
| `auto_recovery.enabled` | bool | `true`（版の既定に従う） | 止まった常駐処理の再起動と通知の修復を、安全を確認できた場合に限り自動で行う |
| `signals.self_organizations` | list[str] | 自動検出 | 自施設名（MCS プロフィールから自動検出を上書き） |
| `signals.self_professions` | list[str] | 自動検出 | 自職種（同上） |
| `signals.request_targets` | list[str] | なし | 依頼先として数える宛名 |
| `signals.med_exclude_names` | list[str] | なし | 薬剤判定から除外する語 |
| `urgency_escalation.mode` | choice | `off`（版の既定に従う） | `off`/`shadow`/`on`。現在のLLM抽出で緊急度highの投稿の再確認候補（E1/E2）。`shadow`は送信せず監査のみ、`on`は`notify_target`へ通知。有効化は確認者・通知先の運用合意後 |
| `urgency_escalation.room_cooldown_min` | num(>0) | — （mode が off 以外では必須） | 同じ部屋への再確認通知の冷却時間・分。未指定・不正値では機能が無効のままとなり、`check` がエラーを出す |
| `urgency_escalation.after_min` / `repeat_min` / `request_after_min` | num(>0) | `30` / `60` / `240` | 緊急の初回表示から再確認までの分 / 再通知の間隔・分 / 自事業所宛ての依頼に確認の記録がないまま再通知するまでの分 |
| `urgency_escalation.max_repeats` / `max_per_day` | int(>=0) | `2` / `10` | 1投稿あたりの再通知回数 / 1日の上限 |
| `urgency_escalation.source` | choice | `llm` | 判定元。`llm`のみ対応 |
| `vital_urgency.mode` | choice | `off` | `off`/`flag`/`high`。バイタル数値の決定論的閾値判定。`flag` は閾値超過の測定値を確認用に記録・表示するのみ、`high` は緊急度を高にし閾値根拠を urgency_evidence にする。バイタル欄は測定対象・時制を保持しないため、本人以外の測定・条件節・過去報告・測定不能の文脈は近傍テキストのヒューリスティックで除外する（完全ではない）。有効化・閾値は臨床責任者の承認が前提 |
| `vital_urgency.thresholds` | object | SpO2≤90 / SBP≤90 / SBP≥180 / BS≤70 | 閾値の上書き（`spo2_lte` / `sbp_lte` / `sbp_gte` / `bs_lte`） |
| `local_llm.url` | str | `http://127.0.0.1:8080/v1/chat/completions` | ローカルLLMのエンドポイント（loopback http のみ — それ以外は `check` が拒否。別ポートの自前サーバを指せる） |
| `local_llm.model` | str | `Qwen3.5-9B`（install.sh の新規導入では選択値を保存） | モデル名（OpenAI 互換 API の `model` フィールド） |
| `semantic.mode` | choice | `assist` | `off`以外は意味解析をローカルで実行し、`semantic.judge` の判定器で確認する。明示OFFを維持。`shadow`=記録のみ、`assist`=既存の支援経路、`enforce`=評価・承認を満たした判定への使用 |
| `semantic.judge` | choice | `jev` | 判定器。`jev`=TypeSafeの外部Jev API（キーと送信承認が必要）、`local`=同じ質問形と回答検証をローカルLLMで行う opt-in（mode省略時は `assist` として有効）。`local` の判定は `local-jev/<モデル>` としてJevと区別して記録。実モデルでの同等性が確認されるまで既定は `jev` |
| `semantic.project_ids` | list[int] / null | mode省略で対象も省略なら全対象 | 対象プロジェクトID。手動でmodeを有効にする場合は明示必須。`null`=全対象、`[]`=対象なし |
| `semantic.extract_qc` | choice | `off` | `annotate`=抽出結果への Jev 形式の監査注記 |
| `semantic.daily_request_budget` | int | mode省略は10000、明示modeは0 | 外部Jev APIへの日本時間の1日あたりHTTP要求数。再試行も加算。0は停止、10000超でも実効上限10000。`semantic.judge=local` のローカル推論には適用しない |
| `semantic.job_budget_seconds` | num | 既定 | 意味解析の1ジョブの時間予算・秒（5〜1260）。バックログでは1220以上で、通信後に実行ロックを取り直す余裕540秒を全量確保 |
| `semantic.reprocess_daily_job_limit` | int | 200 | 過去投稿の再処理が日本時間の1日に再採用する投稿の上限（0〜10000）。再採用の理由がある投稿1件を1と数える。新着投稿と1件の明示的な再実行は対象外。上限後は翌日0時（日本時間）まで待ち、同じ位置から再開。0は上限なし |
| `semantic.reprocess_patient_daily_limit` | int | 20 | 同じ再処理が日本時間の1日に1患者で再採用する投稿の上限（0〜1000）。超えた投稿は飛ばしたことにせず、翌日にその投稿から再開。0は上限なし |
| `update.mode` | choice | `off`（版の既定に従う） | `off`/`notify`/`auto` — 自己更新ポリシー。更新の所有者状態があるMac（`mcs update` の自動更新で管理している場合）では自動の適用はその状態に従い、ウィザードでは `auto` を選べない（止めるときは `mcs update auto-disable`） |
| `update.auto_delay_h` | num | — | auto 時の適用遅延（0=検出次第即適用） |
| `update.include_prerelease` | bool | `false` | プレリリースを更新対象に含める |
| `health.max_missed_runs` | int | `2` | 欠測許容回数。10分間隔の予定実行と完了猶予から判定 |
| `health.attachment_ocr_retained_warn_days` | int | `30` | OCRの結果が無いまま残る添付の原本について、警告を出すまでの日数（1〜3650）。範囲外の値は設定の確認でエラーと表示し、実行時は既定値。警告に出すのは件数と最も古い原本の経過日数だけで、原本は自動で削除しない |
| `health.heartbeat_url` | str / null | `null` | 任意の外部死活監視URL。未指定または `null` では何も送らない。通常は `https`（loopback のみ `http`）。未読収集の snapshot を取れた tick で本文なし GET を1回送る。患者情報・件数・hostnameは送らない。URL は秘密として扱い、`mcs settings` では値を設定できない |

再通知（`urgency_escalation`）は確認の記録を書き換えないため、「今日を締める」の未確認件数と二重には数えません。自事業所宛ての依頼の再通知は、初回の配送から48時間以内の投稿に限り、新しい投稿から判定します。夜間だけ待たせる特別な時刻帯は設けていません。夜勤・当番のある運用では夜間の依頼も同じ待ち時間で確認の記録を促し、昼間だけの運用は機能自体を有効化しないか、待ち時間を事業所の運用に合わせて設定してください。

死活監視を使う場合は、施設が契約・運用を決めた監視サービスで ping 用 URL と警報の受取人を発行し、`config.json` の `health.heartbeat_url` を所有者だけが読める権限のまま直接編集します。URL には患者名・施設名・件数・hostname を入れず、サービスが発行した不透明な合図用 URL を使ってください。path/query が合図用の秘密を含むことがあるため、コマンド引数・チャット・Issue・ログへ貼らないでください。保存後に `mcs setup check` で設定を検査します。この設定は監視サービスへの合図だけで、警報を誰へどう送るかはサービス側の設定です。既定では送信しません。

## 5. 秘密情報の配置

| 場所 | 内容 | 備考 |
|---|---|---|
| Keychain `mcs-adapter` | MCS パスワード | `auto_login` がフォーム投入時に読む |
| `~/.mcs/config.json` | `health.heartbeat_url`（任意。監視URLの path/query が合図用の秘密を含み得る） | 権限を保って直接編集。ログ・チャット・Issueへ貼らない |
| `~/.mcs/.env` (0600) | `MCS_PASSWORD`（Keychain ロック中のフォールバック）・`TYPESAFE_API_KEY`・`MCS_ANTHROPIC_API_KEY`・`MCS_OPENAI_API_KEY`。`runtime_mode=standalone` の互換トークン入力。`init`は私有JSONへ取り込み、run/sendはJSONを優先する | 平文 — FileVault/物理セキュリティ前提 |
| `~/.mcs/data/{slack,discord}-credentials.json` (0600) | 独立Slack/DiscordのBot/App token。`mcs_standalone init`が非表示入力または既存の私有 `.env`から登録 | run/sendが優先して検証。秘密値の環境自動取得なし |
| hermes profile `.env`（Path A のみ） | `DISCORD_BOT_TOKEN` / `SLACK_BOT_TOKEN`+`SLACK_APP_TOKEN` | `init` または `hermes config set --stdin` で書込み（argv に載せない） |

## 6. スケジュール構成（Path A 導入後）

Hermes cronは定期8件を実行します。`backup.enabled=true` の場合は外部バックアップを加えた9件です。launchdでは `local.mcs-cmd`・`local.mcs-int` が取込み、`ai.mcs.extract-drainer`・`ai.mcs.extract-drainer-2`・`ai.mcs.extract-drainer-night` が抽出、`local.mcs-health` がヘルス監視を担当します。`sdc.enabled` は省略すると有効なので、`sdc.enabled=false` でなければ `local.mcs-sdc` も登録し、既定は7件です（`false` なら6件）。復旧監視 `org.mcs.recovery` とLLMサーバーは導入時の選択に応じて別に登録します。

ジョブ・スケジュール・実行スクリプトの一覧表は
[deployment/launchagents/README.md](../../deployment/launchagents/README.md)
に一本化している。正本は `mcs/core/scheduled_jobs.py` の `CRON_JOBS`
（hermes cron）と `mcs/ops/services/service_contract.py` の `desired_agent_labels`（launchd）で、`services` はこれを
登録する。MCSサーバーの負荷対策として、未読収集は24時間を通じて10分間隔で実行する。
`mcs_check.sh` に夜間の間引きはない。
既存環境では更新後に `mcs setup services` で取得ジョブを再設定する。
`health.tick_interval_s` を300秒と明示している場合は、
`mcs setup init --yes --set health.tick_interval_s=600` で600秒へ変更する。
未指定時の既定は600秒。ローカルのヘルス監視自体は5分間隔を維持する。

## 7. トラブルシューティング

まず `./install.sh --preflight`（導入前・導入途中）または
`~/.local/bin/mcs setup check`
（導入後）を実行し、出力されたメッセージを下の表で引く。どちらも
直し方を `対処:` 行に出すので、基本はそれを上から順に実行して再実行する。
1.0.12以前の導入で`mcs`が無い場合は、導入方式に対応するvenvのPythonで
`mcs/ops/mcs_setup.py check`を実行する（1.0.0・1.0.1では`mcs/mcs_setup.py`）。
更新後は`~/.local/bin/mcs`へ移行する。

### 7-1. `install.sh --preflight` / `install.sh` のメッセージ

| 表示内容の要旨（パス・版番号などは環境によって異なります） | 原因 | 対処 |
|---|---|---|
| 管理者 root で実行されています | `sudo` や root で実行した | 普段のユーザーで `sudo` なしに再実行 |
| `macOS <版> は古すぎます` | macOS 13 未満 | macOS をアップデート |
| `Xcode Command Line Tools が未導入です`／`git が未導入です` | 開発ツール未導入 | `xcode-select --install` |
| Homebrew が未導入です | Homebrew 未導入 | `対処:` 行の Homebrew 公式インストールコマンドを実行（brew を使わないなら `--no-brew`） |
| 実行できる Python 3.14 が見つかりません | `--no-brew` 等で brew が Python を入れられない | `brew install python@3.14`（brew があれば stage 1 が入れるので 要対処 にならない） |
| `ディスク: <パス> の空きは N GB です（必要容量は約 N GB、モデルは…）` | 空き容量不足（必要容量は選択されたモデルで変わる） | 空きを作って再実行 |
| `通信: <接続先> に接続できません` | clone・モデル DL に必要な通信ができない | ネットワーク・プロキシを確認し `curl -sSf -m 10 -r 0-0 -o /dev/null <URL>` で疎通確認 |
| `ポート8080が AI サーバー以外の処理に使用されています` | 別のプロセスが :8080 を使用 | `lsof -nP -iTCP:8080 -sTCP:LISTEN` で特定して停止、または自前 LLM なら `--no-llm` |
| 既存の導入先は別のフォルダです | 別の checkout から導入済み | 旧 checkout の `install.sh` を使うか、切り替えるなら `./install.sh --force-repo`（§A-7） |
| `常駐サービスは独自の HERMES_HOME（<パス>）に対応していません` | `~/.hermes` 以外を引数に指定 | 既定の `~/.hermes` を使うか `--no-services` を付ける |
| `<パス> は存在しますが Git で取得したフォルダではありません`／`<パス> の現在の版（HEAD）を読み取れません` | hermes-agent ディレクトリが壊れている | `対処:` 行の `mv ... .bak` で退避して再実行（stage 2 が clone し直す） |
| `Hermes は <現在の版> です。検証済み固定版 <指定版> と異なります（現状を保持します）` | 既存 checkout が検証済み commit と違う（保持される） | そのままでも続行可。揃えるなら `対処:` 行の `git ... checkout --detach <pin>` |
| `Git の作業用フォルダ（<パス>）から実行しています` | worktree から実行している | main checkout から実行する |
| Google Chrome が未導入です | Chrome 未導入（brew があれば stage 1 が入れる） | `brew install --cask google-chrome` |
| `未対応のオプションです: <指定値>` | 存在しないオプション | `./install.sh -h` で確認 |
| 導入を中断しました。失敗した段階の原因を確認してください。<段階名>の段階で止まっていました。同じコマンドを再実行すると途中から再開します | 表示された段階で停止した | 直前の `エラー:` 行の指示に従って直し、同じフラグで `./install.sh` を再実行（完了分は skip） |
| `モデル取得に失敗しました` | モデル DL が途中で失敗 | そのまま `./install.sh` を再実行（`.part` から再開） |
| `モデルの整合性が確認できません（SHA256: <検証値>）` | DL 結果が `install.sh` 記録の sha256（`MCS_ALLOW_MODEL_SHA_OVERRIDE=1` 指定時は `MCS_MODEL_SHA256`）と不一致 | 通信経路を確認し、上書きしている場合は値を確認して再実行（`.part` は削除済みで最初から DL） |
| Hermes 導入に失敗しました | Hermesのcheckout内での `uv pip install` の失敗（通信・コンパイラ等） | 上に出たエラーを直して同じフラグで `install.sh` を再実行する（依存導入をやり直す）。Hermes経路では `pip` への自動切替えは行わない |
| llama-server が見つかりません | llama.cpp 未導入 | `brew install llama.cpp`、または `--no-llm` |
| プラグインの有効化に失敗しました | hermes CLI・profile 設定の問題 | hermes の設定を直すか profile の `config.yaml` の `plugins.enabled` に `mcs-discord-commands` を追加して再実行 |
| `常駐サービスの登録に問題があります` | stage 5 の `mcs_setup.py services` が失敗 | 直前の services の出力を確認、`~/.local/bin/mcs setup check` の blocker を直して再実行 |
| `復旧サービスのテンプレートに問題があります: Python の安全条件を満たさないか、確認できません`／`指定した復旧用 Python の安全性が確認できないか、稼働設定と一致しません` | 復旧 watchdog 用 Python（既定は上記の `python3.14` 候補）が Python <3.14、または SQLite の WAL-reset 修正が無い・版不明。導入済みジョブと選択が異なる場合も停止 | 修正済み SQLite をリンクした既存の独立 Python を `--recovery-python <絶対パス>` で指定して再実行するか、`--no-recovery` で stage 6 を省く。既存ジョブとの不一致は `mcs_setup.py init --yes --recovery-python <絶対パス>` で希望を保存し、復旧ジョブが実行中でない時に `mcs_setup.py services` で修復 |
| `<パス> が PATH にありません` | shell から `hermes` が見えない | シェルの profile で `~/.local/bin` を PATH に追加（定期ジョブは独自の PATH を使うので影響しない） |
| `AI サーバーの起動設定を更新しましたが、稼働中の処理は保持しました` | plist 更新時にサーバが応答中だった | 処理が空いた時に表示された `launchctl bootout ...; launchctl bootstrap ...` を実行 |
| `Hermes 管理の <パス> は未起動で、ポート8080の応答もありません` | hermes 管理の LLM agent が止まっている | 表示された `launchctl bootstrap ...` を実行 |


### 7-2. `mcs_setup.py check` / `doctor` のメッセージ

| 表示内容の要旨（詳しい説明と対処は診断結果に表示されます） | 原因・対処 |
|---|---|
| 設定ツールに必要な Python の版を満たしていません | 素の `python3`（3.9 系）や旧 venv で実行した — 導入方式に対応する Python 3.14 の venvで実行する。1.0.17 以前の venv は更新ツールで移行する（[更新手順](UPGRADE_AGENT.md)） |
| 実行用または復旧用 Python の SQLite が安全条件を満たしていません | 定期ジョブ（または復旧 watchdog）を実際に動かす Python のリンクする SQLite が影響版。`services`・`update` は変更前に停止し、`doctor` は `checks.runtime` / `checks.recovery_runtime` を blocked にする（`runtimes.*` は事実の表示だけ） — 修正済み SQLite（§1 の要件）をリンクした Python で venv を作り直す。復旧側は `--recovery-python` / `init --recovery-python` で安全な独立 Python を指定する |
| 実行用 Python が見つからないか、実行できません | 定期ジョブが起動できない — `./install.sh` を再実行（stage 2 が venv を作り直す）→ `~/.local/bin/mcs setup services`。`services` もこの状態では何も描画せず止まる（独立モードでは専用venvを診断する） |
| 定期実行から Hermes を呼び出せません | 手元の shell では見えるが定期ジョブから見えない — 表示の `ln -s <hermes> ~/.local/bin/hermes`、または `init --set hermes_bin='"<パス>"'` |
| 設定ファイルを読み取れないか、形式が不正です | `~/.mcs/config.json` を確認して直す。本人所有で内容を確認できる1 MiB以下の通常ファイルまたはシンボリックリンクは、対応環境で `~/.local/bin/mcs setup init --yes` により `config.json.corrupt-<日時>` へ退避できる。通常ファイルに複数のハードリンクがある場合や、親フォルダーの権限が退避に適さない場合は停止する。退避を完了できない場合は停止し、表示に従って現在の設定と退避先を確認する |
| 必須設定（mcs_login_id、notify_target）が不足しています | `init` で再登録（両方とも必須） |
| Keychain に MCS のパスワードが登録されていません | パスワード未登録 — `init` で登録（`.env` `MCS_PASSWORD` があれば警告に格下げ） |
| Keychain の登録内容を読み取れません | login keychain がロック中 — `security unlock-keychain` か GUI ログイン。再起動後も収集が必要な場合は `init` の `.env` フォールバック設定を確認 |
| Google Chrome が見つかりません | Chrome が `/Applications` に無い — `brew install --cask google-chrome` |
| ローカル AI に接続できません | llama-server 未起動 — Path A-1 または [スタンドアローン導入](STANDALONE.md)。収集自体は動く（警告） |
| AI の同時処理枠が不足しています | `-np` が選択スロット数（3）未満 — plist の `-np 3` を確認 |
| ローカル AI の起動設定はありますが、起動していません | LLM サーバが止まっている — 表示の `launchctl bootstrap gui/<uid> <plist>` |
| ローカル AI の起動設定がありません（注意） | 自前サーバを `local_llm.url` で使うなら問題なし。そうでなければ `./install.sh`（stage 4） |
| 更新の復旧監視が未導入です（注意） | `./install.sh`（stage 6。`--no-recovery` で導入しなかった場合は想定内） |
| 配置済みの復旧ツールが配布版と異なります（注意） | 復旧ツールが古い — `./install.sh` を再実行（旧版は `.prev` に残る） |
| 復旧監視が別の保存先を参照しています（注意） | checkout を移動した・別 checkout から実行している — 正しい checkout で `./install.sh`（§A-7） |
| 復旧監視の設定はありますが、起動していません | 表示の `launchctl bootstrap gui/<uid> ~/Library/LaunchAgents/org.mcs.recovery.plist` |
| 常駐処理の設定はありますが、起動していません | MCS の agent が止まっている — `~/.local/bin/mcs setup services` |
| 常駐処理の設定がありません（注意） | `services` 未実行 — `~/.local/bin/mcs setup services` |
| 配置済みのスクリプトが配布版と異なります | 更新後に services を再実行していない — `~/.local/bin/mcs setup services` |
| 定期実行スクリプトが未配置です（注意） | `services` 未実行 — `~/.local/bin/mcs setup services` |
| このセッションから macOS の常駐処理を確認できません（注意） | ssh 等 GUI セッション外で実行している — ログイン中の端末で再実行して確認 |
| Hermes コマンドが見つかりません | hermes 未導入（Hermesモードのエラー。独立モードならSTANDALONE.mdを確認。Path Aなら `install.sh` 再実行か `hermes_bin` 設定） |
| Hermes の通知接続が常駐管理されていません | `services` を実行（`hermes gateway install`+`start` で常駐化） |
| 通知接続が更新前のプログラムで動いています（注意） | `hermes gateway restart`（§A-6） |
| 意味解析は有効ですが、TYPESAFE_API_KEYを取得できません（no_api_key） | `semantic.judge=jev` で `semantic.mode` を `off` 以外に明示した環境で必須 — `~/.mcs/.env` に登録。`semantic.judge=local`、`mode=off`、mode を省略しキーがない環境は Jev を使わず、この警告は出ません（最後の環境は「情報: Jev: 未導入」を1行表示） |
| 抽出の監査注記（semantic.extract_qc=annotate）は作成されません（extract_qc_inactive） | 警告文が理由に合う対処を示す。semantic の設定に問題があるときは、まず同じチェックの問題・注意に従って設定を直す。`semantic.mode=off` を明示している場合は mode を `off` 以外に変え、`semantic.project_ids` を設定する。`semantic.judge=jev` でキーがない場合は TYPESAFE_API_KEY を登録する。上限が0の場合は 0 より大きい `semantic.daily_request_budget` を設定する（mode を明示すると上限の既定は0）。施設の確認で保留されている場合は、キーの再登録ではなく施設の確認で Jev を含めて記録する。`semantic.judge=local` では Jev のキーと上限は不要。注記が不要なら `extract_qc` を外す |


### 7-3. その他の症状

| 症状 | 原因・対処 |
|---|---|
| `session_expired` 通知が来る | セッション失効 — tick 内で `auto_login` が `_recover_session`→フォーム投入をその場で試行。失敗時のみこの通知が来る（detail の `auto_login=<state>` の意味と対処は次節）。成功時は代わりに `session_recovered` 通知が来て run は継続する |
| カードだけ届きスレッド本文が無い | gateway が旧 plugin を保持 — `hermes gateway restart`（§A-6） |

### セッション失効・Keychain 状態の読み方

README「導入方法」から移設（文言は同じ。段落を項目に分けた）。

- セッション切れは tick 内の失敗点で `auto_login` が1回試行され、成功すれば
  その run のまま再開する。結果は通知に出る — 成功なら `session_recovered`
  (`run N: <stage>: ...`)、失敗なら従来どおり `session_expired` で detail に
  `auto_login=<state>` が付く。run log の `relogin_attempts` に試行記録が残る。
- `keychain_locked` は「エントリはあるが login
  keychain がロック中で読めない」状態 — `security unlock-keychain` または
  GUI ログインで解除してから次回 run を待てばよい(エントリ再登録は不要)。
- `~/.mcs/.env` の `MCS_PASSWORD` はリブート直後のロック中にも効く
  フォールバック(`mcs_setup init` が Keychain と併記する; 平文のため
  FileVault/物理セキュリティ前提)。頻発する場合はログイン状態と Keychain の
  読み取り可否を確認し、自動ロックを収集失敗の回避策として無条件に解除しない。
- `manual_required:no_form` は、ログイン画面にパスワード欄が見つからず、既存のセッションも確認できなかったときに表示される。[専用Chromeとセッション確認の手順](#初回の専用chromeとセッション確認両モード共通)に沿って本人がログインし、端末でEnterを押す。
- `manual_required` は、自動ログインでパスワードを取得できなかったときや、フォームの送信後にログインを確認できなかったときに表示される。パスワードが未登録と確認できた場合だけ、A-3の設定ウィザード（`mcs setup`）で登録する。

## 付録A: Discord 接続設定（hermes-agent リポジトリより転記）

> 以下は `hermes-agent` リポジトリの
> `website/docs/user-guide/messaging/discord.md` から、MCS の通知・
> カード配送に必要な部分を転記したもの。最新の全文は
> hermes-agent checkout の同ファイルを参照。

### Discord の bot 作成（Step 1–8）

**Step 1: Create a Discord Application** — Go to the Discord Developer
Portal and sign in. Click **New Application**, enter a name, click
**Create**. On the **General Information** page, note the
**Application ID**.

**Step 2: Create the Bot** — In the left sidebar, click **Bot**.
Under **Authorization Flow**, set **Public Bot** ON (recommended) and
leave **Require OAuth2 Code Grant** OFF.

**Step 3: Enable Privileged Gateway Intents** — On the **Bot** page,
scroll to **Privileged Gateway Intents** and enable **Server Members
Intent** and **Message Content Intent** (both required — without Message
Content Intent the bot cannot see message text). Click **Save Changes**.
If your bot is in 100+ servers, Discord requires a verification
application for privileged intents.

**Step 4: Get the Bot Token** — Still on the **Bot** page, under
**Token** click **Reset Token** (2FA code if enabled). **Copy it
immediately — the token is shown only once.** Never share or commit it.

**Step 5: Generate the Invite URL** — Option A (recommended): sidebar →
**Installation** → enable **Guild Install** → **Discord Provided Link**;
under Default Install Settings select scopes `bot` and
`applications.commands` plus the permissions below. Option B (manual):

```text
https://discord.com/oauth2/authorize?client_id=YOUR_APP_ID&scope=bot+applications.commands&permissions=274878286912
```

Required permissions: View Channels, Send Messages, Embed Links,
Attach Files, Read Message History. Recommended additions: Send
Messages in Threads, Add Reactions. Permission integers: minimal
`117760`, recommended `274878286912`.

**Step 6: Invite to Your Server** — open the invite URL, select your
server, **Authorize** (requires Manage Server permission).

**Step 7: Find Your Discord User ID** — Discord Settings → Advanced →
Developer Mode ON → right-click your username → **Copy User ID**.
Channel/Server IDs are copied the same way.

**Step 8: Configure** — `hermes gateway setup`（対話）または
`~/.hermes/.env` に `DISCORD_BOT_TOKEN` と `DISCORD_ALLOWED_USERS`
を書き、`hermes gateway` で起動。MCS では `mcs_setup.py init` が
token を serving profile の `.env` に自動登録する（§A-3）。

### MCS に必要な最小権限（Discord）

カード配送・コンパニオンスレッドには上記に加えて:

- **Create Public Threads** — `💬 患者名 — MM-DD` スレッドを立てる
- **Send Messages in Threads** — スレッド内に本文・添付を投稿
- **Attach Files** — PDF・画像の添付配送

`Message Content Intent` は thread 内本文の remote-match（重複配送
防止）と `/mcs` コマンドのメッセージ照合に必要。

## 付録B: Slack 接続設定（hermes-agent リポジトリより転記）

standaloneではStep 1の`From scratch`とStep 2〜7・9を使います。Step 8のHermes用設定は行わず、[独立モードの認証情報登録](STANDALONE.md#slackとdiscordの接続準備)へ進みます。以下のHermes用manifest・profile・gateway設定はPath A向けです。

> 以下は `hermes-agent` リポジトリの
> `website/docs/user-guide/messaging/slack.md` から転記。Hermes は
> Socket Mode（WebSocket・公開URL不要）で Slack と接続する。

### Slack のアプリ作成（Step 1–9）

**Step 1: Create a Slack App** — Option A（推奨）: `hermes slack
manifest --agent-view --write` で `~/.hermes/slack-manifest.json` を
生成し、[api.slack.com/apps](https://api.slack.com/apps) →
**Create New App** → **From an app manifest** に貼り付け（スコープ・
イベント・Socket Mode が自動設定される）。Option B: **From scratch**
で手動作成し Steps 2–6 を実施。

**Step 2: Bot Token Scopes** — **Features → OAuth & Permissions** の
Bot Token Scopes に追加: `chat:write`, `app_mentions:read`,
`channels:history`, `channels:read`, `groups:history`, `im:history`,
`im:read`, `im:write`, `mpim:history`, `mpim:read`, `users:read`,
`files:read`, `files:write`, `groups:read`, `groups:write`
（channels:history/groups:history が無いとチャンネルメッセージを受け取れません。
既定のSlackカード導入では非公開の`mcs`と`mcslog`を自動作成するため、
`groups:read`と`groups:write`も必要です）。

自動作成では、非公開チャンネルの作成・操作者の招待に`groups:write`、チャンネルと所属の確認に`groups:read`を使います。権限を追加した既存アプリは、ワークスペースへ再インストールして反映します。新規作成する`mcs`と`mcslog`は非公開とし、既存の患者情報先は移動しません。作成結果が不明な場合は、別名の作成や公開チャンネルへの変更をせず保留します。分離済みの既存チャンネルIDをすべて明示し、自動作成しない設定では`groups:write`は不要です。外部共有の検査を非公開チャンネルへ効かせるには`groups:read`が必要です。`groups:read`がない場合はチャンネル種別を未確認として記録し、送信は止まりません。

Slackカードを使う導入・更新（`notify.interactive=slack`）では、この準備を自動で行います。
新規導入で患者情報先がなければ`mcs`と`mcslog`を作り、操作を許可したユーザーだけを招待します。
既存の患者情報先と、別に明示された運用先は保持します。`interactive=off`のテキスト専用設定でも、
`notify_target=slack:new`の明示指定では不足している患者情報用・運用情報用のチャンネルを作成し、確定した分離済みIDを保存します。
まとめ配信（`periodic_summary.enabled=true`）の送り先を`periodic_summary.target=slack:new`にすると、患者情報用・運用情報用の準備のあとに非公開チャンネル`mcs-matome`を作り、操作を許可したユーザーを招待して、確定したIDを`periodic_summary.target`に保存します。Slack の API ではチャンネル名に英小文字・数字・`-`・`_`しか使えないため、表示名を「MCSまとめ配信」にしたいときは作成後に Slack で名前を変えてください（IDは変わらないので送り先はそのままです）。この準備の記録は`data/slack-summary-channel.json`に別に残り、止まっても患者情報用・運用情報用の通知には影響しません。同名のチャンネルがすでにあって止まったときは、そのチャンネルのIDを`periodic_summary.target`に指定してください。作成や招待の結果が分からずに止まったときは、作り直しません。Slack でチャンネルと招待を確かめてから、そのIDを`periodic_summary.target`に指定してください。チャンネルを作成できたあと、チャンネルやメンバーの確認の読み取りだけが失敗して止まったときは、`periodic_summary.target=slack:new`のまま setup をやり直すと、同じチャンネルを作り直さずに確認し直します（接続と操作を許可したユーザーが作成時と同じ場合だけ）。作成の応答が届いてIDが記録済み（`data/slack-summary-channel.json`の`record.id`）なら、作成したBotから送ります。作成の応答が届かずIDが記録されていないときは、通常の送信用プロファイル（`notify_bot_profile`、未設定ならHermesの既定）のBotで送るので、そのBotが非公開チャンネルに参加していることも確かめてください。運用情報の送り先が Slack 以外でも、Slack の接続（`notify.slack`）があれば作成できます。カード操作を許可するユーザーの一覧は変えません。
権限不足・名前の競合・作成結果の不明などで止まった場合は、案内された条件を確認してから
`mcs setup slack-channels`で準備を再開してください。結果が不明な作成・招待は自動で繰り返しません。
担当者がSlackで同名のチャンネルの有無を確かめた後は、`mcs setup slack-channels --discard-hold --request-id <記録のrequest_id> --confirm-human --reason <理由>`で記録を退避できます。記録は`data/slack-channel-setup.discarded-<request_id>.json`として残り、承認記録も作られます。作られていたチャンネルを使う場合は、そのIDを通知先に設定してから準備を再開してください。

Slack公式仕様: [チャンネル作成](https://docs.slack.dev/reference/methods/conversations.create/)・[非公開チャンネルの管理権限](https://docs.slack.dev/reference/scopes/groups.write/)・[操作者の招待](https://docs.slack.dev/reference/methods/conversations.invite/)。

**Step 3: Enable Socket Mode** — **Settings → Socket Mode** を ON、
`connections:write` スコープで **App-Level Token** を生成 →
`xapp-` トークンをコピー（`SLACK_APP_TOKEN`）。

**Step 4: Subscribe to Events** — **Features → Event Subscriptions**
を ON → Subscribe to bot events: `message.im`, `message.mpim`,
`message.channels`, `message.groups`（推奨）, `app_mention` → Save。

**Step 5: Enable the Messages Tab** — **Features → App Home** →
Show Tabs → **Messages Tab** ON → 「Allow users to send Slash commands
and messages from the messages tab」をチェック（これが無いと DM が
完全にブロックされる）。

**Step 6: Install App to Workspace** — **Settings → Install App** →
Install → Allow → `xoxb-` の **Bot User OAuth Token** をコピー
（`SLACK_BOT_TOKEN`）。スコープやイベントを変えたら再インストール
が必要。

**Step 7: Find User IDs** — ユーザー名 → View full profile → ⋮ →
**Copy member ID**（`U01...` 形式）。

**Step 8: Configure** — `~/.hermes/.env` に:

```bash
SLACK_BOT_TOKEN=xoxb-…
SLACK_APP_TOKEN=xapp-…
SLACK_ALLOWED_USERS=U01ABC2DEF3        # カンマ区切り Member ID
SLACK_HOME_CHANNEL=C01234567890        # 任意: cron/通知の既定ch
```

**Step 9: Invite the Bot** — 各チャンネルで `/invite @<app名>` を
実行（bot は自動参加しない）。

### MCS に必要な設定（Slack）

- runner 側 config: `notify.interactive="slack"` +
  `notify.slack={"profile","application_id","team_id","channel_id"}`
  （`guild_id` は不可 — team_id を使う）
- plugin settings（`hermes config set
  plugins.entries.mcs-discord-commands.settings.<key>` で手動）:
  `slack_adapter_enabled: true`, `slack_team_id`,
  `slack_application_id`, `slack_channel_id`,
  `slack_allowed_user_ids`, `slack_profile`, `project_ids`,
  `data_root`, `snapshot`

### 任意: `/mcs-summary`（本人専用の要約サマリー）

カードの「全体の新着集計」に加え、Slackのslash commandからも呼び出せます。
使う場合だけ、Slackアプリ設定で次を追加して**アプリを再インストール**します。

- **Slash Commands** → Create New Command: Command `/mcs-summary`、
  Short Description「MCS 要約サマリー（本人専用）」、Usage Hint `all / mine / station:施設名 / project:ID / days:1-7`
  （Socket Modeでは Request URL は不要）
- **OAuth & Permissions** の Bot Token Scopes に `commands`（manifest生成済みなら含まれているか確認）

Hermes連携では plugin settings の `snapshot` が必要です（未設定だと「元データが設定されていません」と返します）。
返答は押した本人だけに見え（ephemeral）、`slack_allowed_user_ids` 以外のユーザーは拒否されます。
同名のコマンドを他アプリ・Hermes側で登録していないことを確認してください。

### 任意: `/mcs <JSON>`（全機能の閲覧・依頼管理・運用承認）

Slackアプリの **Slash Commands** に `/mcs`、Usage Hint `<JSON>` を登録し、
Bot Token Scopesの `commands` を確認してアプリを再インストールします。
Socket ModeではRequest URLは不要です。`/mcs-summary` は引き続き使えます。
許可ユーザー・固定チャンネル・公開snapshot・cmd inboxとinteractive設定が必要です。
Hermesでは既存Slack接続を使い、独立モードでは同じコマンドを独立SDK接続に登録します。

```text
/mcs {"op":"read","kind":"qc","project_id":1}
/mcs {"op":"read","kind":"signals","project_id":1}
```

全コマンドと人承認のpreview/confirm形式は[plugin手順](../../hermes_plugin/README.md)を参照してください。
変更コードの反映にはHermes gatewayまたは独立Slackアダプターの再起動が必要です。

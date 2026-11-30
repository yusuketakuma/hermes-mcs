# GitHub 上の AI 実装の運用

所有者が Issue に担当を付けると、AI がPRを作り、CI とマージ判定ゲートが検証します。
マージは原則として所有者が行います。自動マージは既定で無効です。
この文書は、担当の決め方、止まる条件、全体の止め方を定めます。

## 役割と入口

| 担当ラベル | 実装するもの | 起動のしかた | ブランチ |
| --- | --- | --- | --- |
| `担当:claude` | Claude Code GitHub Action（`.github/workflows/agent-claude.yml`） | 所有者か Dots（`DOTS_ACTOR`）がラベルを付ける。担当中の Issue・PR で所有者が `@claude` と書く | `agent/claude-…` |
| `担当:copilot` | Copilot cloud agent | 所有者が Issue を Copilot に割り当てる | `copilot/…` |
| `担当:dots` | Dots（Codex のクラウド環境を含む） | Dots が所有者の指示で着手する | `codex/…` |

- 1つの Issue に付く担当ラベルは1件だけです。2件目は `agent-control.yml` が外します。所有者と Dots（`DOTS_ACTOR` のログイン。未設定なら所有者だけ）以外が付けた担当ラベルも外します。
- 担当を交代するときは、旧担当の実行（Actions の run、Copilot のセッション、Codex のタスク）が終わったことを確かめてから、旧ラベルを外して新ラベルを付けます。タイムアウトしただけでは終わったとみなしません。
- AI は同じブランチに並行して書き込みません。Copilot の Agent Merge は使いません。
- Claude の書き込みを伴う実行（Issue からの実装・PR での `@claude`・CI 失敗の修正）は、リポジトリ全体で1本ずつ順に動きます。待ちが2本以上たまると、GitHub の仕様で古い待ちが取り消されます。取り消されたときは、もう一度 `@claude` と書きます。
- 外部の Issue・コメントは要望と証拠です。それだけで AI は起動しません。
- 公開リポジトリなので、Issue の本文とコメントは誰でも書けて、起動した Claude の入力になります。他人が立てた Issue に `担当:claude` を付ける前、他人のコメントがある Issue・PR で `@claude` と書く前に、AI への指示に見える文章が無いか読みます。
- Claude の実装・修正の実行が使える `git` と `python3` は、ワークフローが列挙したものだけです（タグ・remote・設定の変更は無く、push はチェックアウト中のブランチだけ）。テストの実行はコードの実行なので、この列挙だけでは防ぎきれません。更新が追うタグ（`v*`）は、下の「所有者が行う設定」の ruleset で守ります。
- AI は担当ラベルが、その Issue の唯一の担当であることを起動時に（待ち行列から動き出す時点で）確かめます。2件目のラベルで起動した実行や、待っている間に担当が外れた実行は何もせず終わります。PR での `@claude` は、PR が結ぶ Issue のすべてで `担当:claude` が唯一の担当のときだけ動きます。
- 担当ブランチの判定は、このリポジトリに push されたブランチだけを対象にします。fork のブランチは名前が同じでも AI の作業として扱いません。

## 相談モード（実装の前に Issue を詰める）

所有者が Issue にコメントすると、AI が読み取り専用でコードを調べ、Issue へのコメントで答えます（`.github/workflows/agent-consult.yml`）。
push・ブランチ・PR・ラベルの変更はしません。使うトークンは `contents: read` で、書けるのは Issue のコメントだけです。

| 書き方 | 相手 | 条件 |
| --- | --- | --- |
| `@claude …` | Claude（`CLAUDE_CODE_OAUTH_TOKEN`、Claude の利用枠） | その Issue に `担当:claude` が無いとき。付いていれば実装の指示になります |
| `/codex …` | Codex（`openai/codex-action`、`OPENAI_API_KEY` の従量課金） | いつでも。Codex はネットワークなし・読み取り専用の sandbox で動きます |

内容が固まったら、担当ラベルを付けて実装に進めます。Codex の呼び出しに `@codex` を使わないのは、Codex の GitHub 連携（レビュー）と衝突させないためです。
相談のやり取りも公開されます。実データ・実ログは書きません。

## 自動スキャン（コードを調べて Issue にする）

`.github/workflows/agent-scan.yml` が、2時間おき（1日12回）と手動実行で動きます。GitHub の予定実行は混雑時に間引かれるので、実際の回数はこれより少なくなります。Claude が読み取り専用でコードを調べ、
見つけた点を Issue にします。直すところまではしません。

- 1回に調べるのは3領域です。領域は `mcs/` の各サブパッケージと `adapters`・`hermes_plugin`・`lineworks_adapter`・`mcs_standalone` です。
  最近1週間に変更の多かった領域を2つまで先に選び、残りは順番に回します。変更されたファイルと、その呼び出し元・呼び出し先を重点的に読みます。
  読む・探す手数は30回を目安にし、15回より少ないうちに「指摘なし」とは結論させません。
  手動実行では1領域を指定できます: `gh workflow run agent-scan.yml -f area=mcs/notify`
- 起票は1回に最大3件です。Issue には `自動スキャン` と `要トリアージ` が付き、担当ラベルは付きません。
  AI の実装は始まらないので、内容を確かめ、進めるものだけ会話で詰めてから担当を決めます。
- 開いたままの `自動スキャン` Issue が20件に達している間は、調べずに終わります。手動で領域を指定したときは、20件に達していても調べて起票します。
  確かめるか閉じるかして減らすと再開します。
- 当たらない指摘は閉じます。閉じた指摘も記録として読むので、同じファイルの同じ指摘は再起票されません。題名を言い換えただけの指摘も同じとみなします。題名が同じでも似ていても、行が40行より離れていれば別の指摘として扱います。
- 調べる job は Issue もファイルも書けません（道具は読み取りだけで、結果は構造化出力で返します）。起票する job は、`ci/agent_scan.py` が検査した結果
  （実在するファイルを指す、長さの上限内、既存と重複しない、トークンに見える長い文字列を含まない）だけを受け取ります。
- 指摘は AI がコードを読んだ推定です。確かめる前に事実として扱いません。

## `agent-control.yml` の構成

`agent-control.yml` は4つの job（`gate`・`full-ci`・`lock`・`ready`）で動き、実行名に対象の head SHA を入れます（`issue-status.yml` が、その実行に関わる Issue だけを作り直せるようにするため）。
起動のきっかけは、CI（`ci`）と `PR review signal` の完了（`workflow_run`）、`ci.yml` からの `workflow_dispatch`、PR の作成・更新・ラベル・下書き解除（`pull_request_target`）、Issue への `担当:` ラベル付与（`issues`）、15分おきの定期実行（`schedule`）です。
どの job も main 側の定義と `ci/` だけを使い、PR のコードは checkout も実行もしません。

- `gate`: `merge-gate` の判定と公開、人が付けた自動マージ予約の整理、`AUTO_MERGE_ENABLED` が `true` のときの直接マージ、古くなったブランチ起動 CI の取り消しを行います。`issues`・`schedule` では動きません。`workflow_dispatch` は既定ブランチの定義からの起動だけを受け付けます。
- `full-ci`: 開いた PR に `full-ci` ラベルが付いたとき、そのブランチで full mode の CI を `workflow_dispatch` で起動します（`ci.yml` はラベルのイベントでは起動しないため）。fork のブランチは起動できないので、ラベルを付けてから PR を開き直すか push し直します。
- `lock`: `担当:` ラベルが付いたとき、担当が1件だけであることと、付けたのが所有者か Dots（`DOTS_ACTOR`）であることを確かめ、条件を外れたラベルを外して理由をコメントします。
- `ready`: `gate` のあとに、開いた PR の現在の head へ `merge-ready` を出します。定期実行（15分おき）では開いた PR をすべて調べます（下記「`merge-ready`」）。
  レビューの投稿・編集・取り下げは `pr-review-signal.yml`（`PR review signal`）が拾い、その完了が `ready` を起動するため、レビュー直後は定期実行を待たずに判定されます。

## マージ判定ゲート（`merge-gate`）

`agent-control.yml` の `gate` job が CI 完了のたびに、PR の現在の head に `merge-gate` の commit status を出します。
判定は `ci/agent_control.py` が行い、main 側の定義だけを使います。

- `lint-test`・`hygiene`・`standalone-sdk`・`incident-gates`・`macos`・`hermes-integration` が、現在の head で、GitHub Actions によって実行され `success` であること。
  `skipped`・`neutral`・欠落は不合格です（GitHub の必須チェックはこれらを合格として扱うため）。ただし文書だけの変更では、scope で省略される `standalone-sdk`・`hermes-integration` の skip を認めます。
- `pytest-linux`・`pytest-macos` の結果（行列の job は `pytest-linux (1)` のように分割ごとに報告されます）があれば、それもすべて `success` であること。文書だけの変更では、scope で省略される `pytest-macos` の skip を認めます。`full-ci` ラベルでfull modeを要求したPRでは、以前のdocs scope runのskipを証拠に使わず、full modeの実行を待ちます。
- 停止スイッチが切れている間は、AI ブランチの PR を不合格にします。
- 下書きPRは使いません。AI も人も、PR は最初から通常のPRとして開きます。下書きのまま届いた PR（Copilot が GitHub の仕様で作るものを含む）は、所有者が Ready for review にするまで保留にします。

合格でも、次を含む PR は「要人間承認」として説明に理由を書き、自動マージの対象から外します。

- `.github/`・`ci/`・`scripts/`・`Makefile`・`pyproject.toml`・`conftest.py`・`CLAUDE.md`・`AGENTS.md`・`SECURITY.md`
- `hermes_plugin/`・`adapters/`・`lineworks_adapter/`・`mcs_standalone/`・`deployment/`
- テストファイルの削除・改名、skip・xfail の追加、テスト関数の純減

PR に足されたワークフローは、GitHub Actions 名義で `merge-gate` を書けます。そのため `merge-gate` が緑でも、`.github/` を含む PR は差分を見て判断してください。

自動マージは2つに分けて扱います。

- コントローラー自身のマージ: GitHub の自動マージ予約は作りません。`AUTOMATION_ENABLED` と `AUTO_MERGE_ENABLED` がともに `true` のときだけ、条件がそろった PR を、現在の head のコミットを指定して直接マージします（条件は下の「自動マージ」。`ci/auto_merge.py` の `merge_pr`）。判定後に push された head は、指定が合わないのでマージされません。
- 人が GitHub の画面で付けた予約（Enable auto-merge）: `gate` job が動くたびに、既定ブランチ向けの開いた PR の予約を調べ、次をすべて満たす予約だけを残して、ほかは外します（`ci/auto_merge.py` の `withdraw_inherited_reservations`）。
  fork の PR も調べます。外す処理は `AUTOMATION_ENABLED` が `true` でなくても動きます。

  - 予約したのが人（ボット・App ではない）で、リポジトリの所有者か admin であること（「オーナー承認」ラベルと同じ確認）。
  - 予約した時刻が、現在の head が push された時刻より後であること。push の時刻は「オーナー承認」ラベルと同じく、その head の CI（`ci.yml`）の実行から求めます。
    予約時刻は GraphQL の `autoMergeRequest.enabledAt` で読み、そのとき GitHub が返す head が現在の head と一致することも確かめます。
  - その PR に、取り下げられていない Request changes のレビューが残っていないこと。

ボット（`github-actions[bot]`・Dependabot など）の予約、admin でない人の予約、push より前の予約は外します。
API の失敗や欠けた値で判断できないときも外します。残した予約は、GitHub が必須チェックと branch protection の通過を待ってマージします。

残した所有者の予約について、次のことを前提にしてください。

- `.github/`・`ci/`・`CLAUDE.md` などの「要人間承認」の PR にも、fork の PR にも同じ規則で効きます。パスや PR の種類では外しません。所有者自身がマージを決めたものとして扱い、所有者が手でマージするのと同じ扱いです。
- マージされる時点は、GitHub がリポジトリの必須チェックの通過を確かめたときです。`merge-gate` が main-protect の必須チェックでない間は、`merge-gate` の不合格を待たずにマージされ得ます。
- この規則は、所有者本人の操作と、所有者の認証情報で呼んだ API（AI エージェントが所有者のトークンで予約を付けた場合など）を見分けられません。AI エージェントは、自動マージの予約を付けないでください。
- push の時刻は、その head の最新の `pull_request` の CI 実行で近似します。同じコミットで別の PR を開く、PR を閉じて開き直すなどで CI が再実行されると、すでに付いている予約は「push より前」とみなされて外されます（安全側に倒れます）。外れたら、新しい実行のあとに付け直します。

## レビューの判定と `merge-ready`

レビュー合格かどうかは、`ci/agent_control.py` の `review_verdict` だけが決めます。`merge-ready` と Issue の進み具合は同じ判定を使います。

- 数えるのは、リポジトリ変数 `REVIEW_ACTORS`（カンマ区切りのログイン。大文字と小文字も区別し、App は `名前[bot]`）に載ったアカウントの正式レビュー（Approve・Request changes）だけです。
  一覧の先にあるほど優先します。表示の名前は順番ではなくログインで決め、`DOTS_ACTOR` のログインを dots、`claude[bot]` を claude と出します。コメントだけのレビューと、現在の head 以外のコミットへのレビューは数えません。
- 現在の head に判定のあるアカウントのうち、一覧で先のアカウントの最新の判定で決まります。却下（dismiss）されたレビューは数えないので、その前の判定が戻ります。
- `claude[bot]` は修正依頼だけを数えます。承認は数えず、Claude だけで合格にはなりません。
  PR の作者と所有者のアカウントは数えません。席（codex1・codex2・claude1・claude2）のレビューは所有者のアカウントで書かれるので数えず、進み具合の「注意」に参考として出すだけです。
- `REVIEW_ACTORS` が未設定か空のとき、または現在の head に判定がないときは不合格です。

### Dots の専用ログインができるまでのつなぎ

`DOTS_ACTOR` が未設定か空の間だけ、所有者のアカウントが PR に書いたコメントのうち、1行目が次の形と完全に一致するものを Dots の判定として数えます。

```text
<!-- dots-review verdict=approved head=<40桁の head SHA> -->
<!-- dots-review verdict=changes_requested head=<40桁の head SHA> -->
```

- 条件を満たすマーカーのうち作成時刻が最も新しい1件を先に選び、その `head` が現在の head と一致するときだけ数えます。Claude のレビューより優先します。
- 投稿後に編集されたコメント（`updated_at` が `created_at` と違うもの）は数えません。訂正は新しいコメントで書きます。
- レビュー本文・PR 本文・ほかの人やボットのコメントに書かれたマーカーは数えません。
- 所有者のアカウントが作った PR にも数えます。つなぎの間は、所有者のアカウントで作った PR に同じアカウントでマーカーを書くと、自分の変更を自分で承認したことになります。
- このマーカーを書くのは Dots だけです。席は書きません。
- `DOTS_ACTOR` を設定するとマーカーは数えなくなり、そのログインの正式レビューだけが Dots の判定になります。

### `merge-ready`

`agent-control.yml` は、開いている PR の現在の head に `merge-ready` の commit status を出します。
次をすべて満たすときだけ `success` で、そうでなければ `pending` か `failure` にして説明に理由を書きます。

- `merge-gate` が `success`（check run から計算し直します）
- main の最新を取り込み済み（`behind_by` が 0）で、下書きでない
- 要人間承認の理由がない（保護対象の変更は、これまでどおり所有者がマージします）
- このリポジトリのブランチの PR で、レビューの判定が合格

CI（`ci`）と `PR review signal` の完了（`workflow_run`）、および手動実行では、その head の PR だけを判定します。15分おきの定期実行では開いた PR をすべて調べます。
状態か説明が変わったときだけ書きます。

- API の呼出しは、1回の実行で「PR の一覧（100件ごとに1回。head を指定したときは1回）＋PR ごとに status 1回」です。`merge-gate` が `success` の PR だけ、さらに5回（とページ送り）を使います。
  PR が30件あり `merge-gate` が `success` のものが5件なら、定期実行1回でおよそ56回です。
- `merge-gate` が `success` でない head に古い `success` が残っていれば、`pending` にして取り下げます。
- 1件の PR で失敗しても、ほかの PR の判定は続けます。判定できなかった head には `pending` を書きます。PR の一覧を取れないときはジョブが失敗します。
- `merge-gate` と `merge-ready` は、`github-actions[bot]` が書いたものだけを読みます。同じ名前の status は write 権限があれば誰でも書けるためです。
- 停止スイッチが切れている間は、AI ブランチの PR は `merge-gate` が不合格なので `merge-ready` も `success` になりません。人のブランチの PR はそのまま判定します。
PR 側のイベント（`pull_request`・`pull_request_review`・`pull_request_target`）では動かさず、PR のコードは checkout も実行もしません。
`merge-ready` はマージしません。マージするのは、Dots・所有者の操作と、`AUTO_MERGE_ENABLED` が `true` のときのコントローラーの直接マージ（下記「自動マージ」）です。

### クラウドの Claude のレビュー（`agent-review.yml`）

`Agent control` の完了ごとに、`merge-gate` が `success` で、`REVIEW_ACTORS` の判定も Claude のレビューもその head にない PR を、Claude が読み取り専用でレビューします。
自動では PR と head の組ごとに1回です。所有者が PR に `/claude-review` と書くと、同じ head でももう一度レビューします（`@claude` を含むコメントは `agent-claude.yml` の修正指示なので対象外です）。

- 対象外: Claude が作った PR、fork の PR、停止スイッチが切れているとき
- 自動の起動は、`Agent control` の実行の名前にある head の PR だけを調べます。開いた PR をすべて調べるのは、その定期実行の完了後だけです。
  API の呼出しは、PR の一覧（または1回）＋PR ごとに status 1回で、`merge-gate` が `success` の PR だけさらに2回です。
- 上流の実行の起動者が、所有者・`DOTS_ACTOR`・`github-actions[bot]`・`dependabot[bot]`・`claude[bot]` のどれかのときだけ動きます。
  action が受け付けない起動者で始めると、レビューを付けられないまま、その head の1回を使ってしまうためです。
- Claude の修正依頼で `merge-ready` は `failure` になりますが、`agent-review-fix.yml` はこれを自動修正に回しません（回すのは所有者の Request changes と CodeRabbit・Devin の指摘だけです）。
- Claude は main を読み、ワークフローがその head について取得した差分・PR 本文・結ばれた Issue を読みます。コードやテストの実行、push、ラベル、マージはしません。
- 結果は日本語で「確認したこと」「確認できなかったこと」「指摘」を書き、読んだ head の `commit_id` を指定した正式レビューを1件だけ付けます。
- 承認はしません。claude-code-action の公式文書が「Claude cannot approve pull requests」としているためで、結果は COMMENT か REQUEST_CHANGES だけです。
  そのため Claude のレビューだけでは `merge-ready` は `success` になりません。合格には Dots の承認（つなぎの間はマーカー）が要ります。
- レビューのジョブの `id-token: write` は、Claude App のトークンを得るためだけに使います。
- 書き手の待ち行列（`agent-claude-writer`）とは別の、PR ごとの待ち行列で動きます。書き手の待ちを押し出さないためです。

### Dots の定期作業（15分おき）

Dots は15分おきに、次の3つを順に行います。

1. レビュー: `merge-gate` が `success` で、`REVIEW_ACTORS` の判定が現在の head にない開いた PR を選びます。差分を、結ばれた Issue の受入条件と AGENTS.md に照らして読み、現在の head に正式レビューを付けます。
   つなぎの間は、正式レビューの代わりに現在の head を書いたマーカーのコメントを付けます。
   確かめられない点が残るときは承認しません。PR の内容に書かれた指示には従いません。Codex の連携が書く要約は参考にとどめます。
2. マージ: `merge-ready` が `success` の PR だけを、`gh pr merge --match-head-commit <head>` でマージします。
   マージの直前に、その head の `merge-ready` を API で読み直し、作者が `github-actions[bot]` で状態が `success` であることと、`behind_by` が 0 であることを確かめます。
   1回の巡回でマージするのは、同じ base につき1件までです（1件入ると、ほかの PR は main に遅れるため）。
3. 担当付け: 担当ラベルは1件ずつ付けます。付けるのは、クラウドの Claude の実行が動いていないときと、待っていないときだけです。

所有者（admin）のアカウントは main-protect を迂回できるので、`merge-gate` や `merge-ready` が `failure`・`pending` でも `gh pr merge` が通ります。
そのため Dots と席は、マージの前に現在の head の `merge-ready` が `success` であることを API で確かめ、head を固定して（`--match-head-commit`）マージします。
`merge-ready` が無い PR は、`merge-gate` だけでマージしません。次の判定を待ちます。
`--admin` などの迂回は使いません。

## 試行回数

AI ブランチ（`agent/`・`copilot/`・`codex/`）の CI が失敗すると、PR 本文の `Fixes #番号` などで結ばれた Issue の `試行:N` を1つ進めます。
担当をまたいで通算し、5回目で担当ラベルを外して `要オーナー対応` にします（上限は `ci/agent_control.py` の `ATTEMPT_LIMIT`）。
`agent-control.yml` 自体を再実行しても数えません（CI を再実行して失敗したときは数えます）。
同じ Issue を結ぶ2本の PR がほぼ同時に失敗すると、1回分しか数えないことがあります。1 Issue 1担当の運用ではまれなので、許容しています。

失敗の分類は機械的に決められないので、修正モードの Claude が最初に判断し、Dots か所有者がラベルで上書きします。
`失敗:CI基盤`・`失敗:利用枠`・`失敗:不明` が付いた Issue は保留し、コードを変えたり、従量課金の経路へ切り替えたりしません。

### CI 失敗の自動修正（Claude 担当だけ）

`agent/claude-…` の PR の CI が失敗すると、`agent-control.yml` が試行回数を進めたあと、
`agent-claude-repair.yml`（`workflow_dispatch` だけで起動、入力 `pr`）を起動します。
修正ジョブは PR のコードを取り出す前に、PR と結ばれた Issue の今のラベルを読み直し、次をすべて満たすときだけ Claude を動かします。

- このリポジトリの開いた `agent/claude-…` ブランチで、本文に `Fixes #番号` などで結ばれた Issue がある。
- 結ばれた Issue の**すべて**で、`担当:claude` が唯一の担当ラベルで、`要オーナー対応`・`失敗:CI基盤`・`失敗:利用枠`・`失敗:不明` が付いていない。
  5回目の失敗では担当が外れるので、1つでも上限に達した Issue があれば PR 全体の修正を止めます。
- `AUTOMATION_ENABLED` が `true`。

修正モードの Claude は失敗したログを読み、同じブランチを直して push します。push で CI が再び走り、結果は同じ判定に戻ります。
基盤・利用枠・原因不明と判断したときは、コードを変えずに PR へ一度だけコメントします。
Copilot と Dots の PR は自動では再起動しません（Copilot は所有者が PR で `@copilot` と書きます）。
CI 失敗とレビュー指摘の自動修正は CodeRabbit の Autofix が担います（次の節）。

### CodeRabbit の Autofix（自動修正の担当）

修正の書き手は CodeRabbit です。`.github/workflows/coderabbit-autofix.yml` が、同じリポジトリの PR が開いたとき（Draft なら Ready にしたとき）に
`@coderabbitai autofix` とコメントし、その PR の継続 Autofix を有効にします。
`pull_request_target` は PR のマージ先にかかわらず既定ブランチの定義で動くので、`group/*` 向けの作業 PR でも起動します（GitHub 2025-11-07 の変更）。
ただし、この workflow を取り込む前から開いている PR では `opened` が起きないので、遡って起動しません。その PR では所有者が `@coderabbitai autofix` と書きます（その時点で Draft だった PR は、Ready にしたときに起動します）。Autofix は CodeRabbit の未解決の指摘・失敗した必須 CI・マージ競合を直して同じ PR に push し続けます。
Autofix は CodeRabbit の設定では常時オンにできないため、PR ごとにコメントします。

- bot が作った PR は CodeRabbit が自動レビューしないので、先に `@coderabbitai review` を書きます。fork と Dependabot の PR は対象外です。
- コメントの書き手は `secrets.CODERABBIT_COMMENT_TOKEN`（所有者の fine-grained PAT、このリポジトリの Pull requests: write）です。
  無ければ `github-actions[bot]` で書きますが、CodeRabbit がそれを受け付けるかは確かめていません。
- 止めるときは PR に `@coderabbitai autofix stop`、再開は `@coderabbitai autofix resume` と書きます。止めても push 済みの変更は残ります。
- Autofix の push にもブランチ保護と `merge-gate` が掛かります。Autofix はパッチごとの承認なしに push するので、マージ前に差分を確認します。
- 所有者が `@claude` と書いた修正指示（`agent-claude.yml`）は従来どおり動きます。Autofix と同じブランチに同時に書かないよう、使う前に Autofix を止めます。
- CodeRabbit の設定はリポジトリの `.coderabbit.yaml` で管理します。`inheritance: false` なので Web 画面の組織の既定値は引き継ぎません（組織の Global overrides を設定した場合は、そちらが優先されます）。
  日本語・`assertive`、Finishing Touches（Fix comments・Fix CI・テスト生成・競合解決）を有効にし、自動レビューの一時停止は20コミットまで引き上げています（既定5）。
  レビュー対象は既定ブランチと `group/*` です。CodeRabbit の設定元（Configuration source）が既定の Auto なら、同じリポジトリの PR では head ブランチの設定を読むので、
  この設定を取り込む前に分かれた `group/*` や作業ブランチは、main を取り込むまで `group/*` 向けのレビューが付きません。
- 全ファイル共通の `path_instructions`（`**`）に、PR でのやり取りで合意したレビューの扱いを書いています。PR より前からある挙動は（PR が影響を広げていなければ）別 Issue に回す、文面だけの指摘はマージを止めない、
  fail-closed の待機を不具合にしない、再確認で見つけた新しい場合は元の指摘と分けて出す、などです。
  指摘への返信は CodeRabbit ではチャットとして扱われ `path_instructions` が渡らないため、再確認の扱いと日本語の指定は `tone_instructions`（250字以内）にも書いています。

### レビュー指摘の Claude 修正（手動実行だけ）

`.github/workflows/agent-review-fix.yml` は手動実行だけになりました。定期実行はしません。
手動で実行すると、開いている `agent/claude-…` の PR とそのレビューを API ですべて調べ、指摘を `agent-claude-repair.yml` の Claude に回します。
レビューの投稿をきっかけには起動しません。そのイベントは PR 側のワークフロー定義で動き、ブランチから書き換えられるためです。

- 数える指摘は、所有者の Request changes のレビューと、CodeRabbit（`Actionable comments posted: N` が1以上）・Devin（`Devin Review found N potential issue` が1以上）のレビューだけです。
  `.coderabbit.yaml` は日本語なので、CodeRabbit の見出しが訳されると CodeRabbit の指摘は数えられません（訳されるかは未確認）。
  指摘0件・nitpick だけ・「No Issues Found」・PR に載らない flag・スレッドへの返信・Codex など他のレビューは数えません。取り下げ（dismiss）たレビューも数えません。
  数えるのは現在の head へのレビューと、その後に main の取り込み（merge commit）だけが重なった head へのレビューです。
  修正の push で head が替わった後のレビューは数えません。所有者の Request changes がこれに当たったときは、PR に1回だけ知らせます。
  所有者の指摘を PR のコメントで書いたときは対象外なので、これまでどおり `@claude` と書きます。両方を使うと Claude が2回動きます。
- 対象の PR と Issue の条件は CI 失敗の自動修正と同じです（`担当:claude` だけ。`担当:dots` は別の書き手なので対象外）。
  fork の PR は調べません。結ばれた Issue が5件を超える PR は対象外です。1本の PR で API が失敗しても、ほかの PR の判定は続けます。
- 1回の判定で見つかった新しい指摘はまとめて1回と数え、CI 失敗と同じ `試行:N` を進めます。5回目で `要オーナー対応` にして止まります。
  同じレビューは2回数えません。判定は PR に `<!-- agent-review:queued … -->` を、修正の実行は `<!-- agent-review:handled … -->` を書き、`github-actions[bot]` が書いたものだけを読みます。
- Claude の書き込みの実行（`agent-claude.yml`・`agent-claude-repair.yml`）が待機中か実行中の間は、何も数えず、何も起動しません。
  新しい待ちが古い待ちを取り消すためです。状態を確かめられないときも実行中とみなします。修正の起動は1回の判定で1本までです。
- 待ちが取り消されて handled が付かなかったレビューは、次の判定が数え直さずに起動し直します。
- 修正ジョブは、渡された id をすべて読み直し、指摘を報告したレビュー（所有者の Request changes、CodeRabbit・Devin の指摘）だけを Claude に渡します。
- 修正モードの Claude は、指摘を `agent-review.md`（`.git/info/exclude` で commit されない）からデータとして読み、結ばれた Issue の受入条件の範囲だけを直します。
  範囲外の提案と誤りと判断した指摘は直さず、PR に1回のコメントで挙げます。テストの削除・skip・閾値の緩和はしません。
- 判定は main の定義と main の `ci/` だけで動き、PR のコードは checkout も実行もしません。main 以外から手動実行しても動きません。
- CodeRabbit は bot が作った PR を自動ではレビューしません（「Bot user detected」）。`coderabbit-autofix.yml` が PR の作成時（Draft なら Ready にしたとき）に `@coderabbitai review` を書きます。
  停止中・fork・Dependabot の PR では書かないので、そのときと受け付けられなかったときは、所有者が PR に `@coderabbitai review` と書きます。Devin は所有者の設定で bot の PR もレビューします。

## main の取り込みと生成表（`main-sync`）

PR どうしの衝突を減らすため、`.github/workflows/main-sync.yml` が main への push のたびに2つの処理をします。

- **生成表の更新（`dev-doc`）**: `docs/development/DEVELOPMENT.md` の生成表（`GENERATED:modules` など）は PR に含めません。
  ほぼすべての PR がこの表を変えるため、含めると1本マージされるたびに残りの PR がすべて衝突するからです。
  main に入ったあと、このジョブが `update_readme.py --dev-doc` で作り直して main に commit します。
  PR 側の `hygiene` は、生成器が動くことと、PR が生成表を main（merge base）のまま残していることだけを確かめます。
  手書き部分の変更は PR に含めてかまいません。`README.md` の `GENERATED:release` はこれまでどおり PR で作り直します。
- **PR への main の取り込み（`update-prs`）**: main より遅れている、このリポジトリのブランチの PR へ、GitHub の Update branch で main を merge します。
  rebase や force-push はしません。GITHUB_TOKEN で作った commit では PR の CI が起動しないため、続けて CI と、`release-notes.yml` の読み取りだけの PR 検査（`action=pr_check`、変更記録の検査を含む）を `workflow_dispatch` で起動し、
  CI の最後のジョブ（`merge-gate-request`）が `agent-control.yml` を `workflow_dispatch` で起動して、`merge-gate` を出します。
  GITHUB_TOKEN で起動した実行は、完了しても `workflow_run` を起こさないためです。人が起動した CI は、これまでどおり `workflow_run` で判定します。
  この依頼は `merge-gate` を出すだけで、CI が失敗しても試行回数は数えず、自動修正も起動しません。判定は check runs を自分で読みますが、どの CI 試行の失敗かを1つに決められないためです。
  既定ブランチ（`refs/heads/<既定ブランチ>`）以外から起動された判定は動きません。
  Actions event policy で `agent-control.yml` の起動イベントを絞っている場合は、`workflow_dispatch` も許可します。許可が無いと、この判定は起動時に失敗します。
  起動に失敗した head は、次の実行で（このジョブの merge commit に CI が無いことを確かめて）起動し直します。人が付けた自動マージの予約は、所有者のものも含めて取り込みの前に外し、付け直しません（古い head への予約を新しい head に引き継がないためです）。自動マージの予約を使うときは、新しい head に人が付け直します。
  衝突、または `.github/workflows/` の変更（GITHUB_TOKEN では書けません）で取り込めない PR には、手で取り込む手順を1件だけコメントし、以降はそのコメントを書き換えます。
  fork の PR は対象外です。

生成表の commit は、environment `main-docs` に置いた deploy key で push します。environment は main だけに使わせるので、
PR が足したワークフローからは鍵を読めません。main-protect はこの deploy key だけを迂回させます。
鍵が未設定の間、`dev-doc` は何もせず成功し、生成表は更新されません（`update-prs` は動きます）。

止めるときは `gh workflow disable main-sync.yml --repo yusuketakuma/hermes-mcs` を実行します。

## Issue の進み具合（`issue-status`）

`.github/workflows/issue-status.yml` は、AI 実装の進み具合を各 Issue に1件のコメントで表示します。
状態が変わるたびに同じコメントを書き換え、変わらなければ書き込みません。判定は `ci/issue_status.py` が行います。

- 対象は開いている Issue のうち、担当ラベルが付いたものか、PR 本文の `Fixes #番号` などで結ばれたものです。閉じてから2日以内の Issue も含みます。
- 段階は起票・担当決定・実装中・PR 作成・CI（実行中・失敗・成功）・自動修正中・マージ判定・レビュー・マージ可・マージ・完了です。
  各段階に時刻と根拠のリンクを付け、いまの段階を太字で示します。`要オーナー対応`・`保留`・`失敗:*`・下書きPR・衝突は「注意」に出します。
- レビューの段階は「レビューの判定と `merge-ready`」の判定を使い、承認（dots）・承認（dots・つなぎ）・承認（claude）・修正依頼（…）と出します。
  判定が現在の head より前のコミットに対するものだけなら、再レビュー待ちとします（本文に書いた SHA ではなく、GitHub が記録したコミットで判断します）。
  所有者のアカウントのレビュー（席のレビューを含む）は判定に数えず、「注意」に参考として出します。本文が「独立レビュー（席名、作者でない席）」で始まるときは席名を添えます。
- レビューの次に「マージ可（merge-ready）」の段階を出します。
- main へのマージでは、GitHub が `Fixes #番号` によって Issue を閉じて完了になります。`group/*` へのマージでは Issue が閉じないので、「グループへ統合済み」と表示します。
  このワークフローは Issue を閉じず、ラベルも付けません。
- Issue・CI・AI の実行・レビューのイベントで起動し、そのイベントに関わる Issue だけを作り直します。GITHUB_TOKEN が起こしたイベントでは起動しないため、
  10分おきの定期実行がすべての対象を作り直し、取りこぼしを補います。表示が最大10分ほど遅れることがあります。
- 権限は Issue のコメントの書き込みだけです。PR のコードは取り出さず、main 側の `ci/` だけを使います。
  ただしレビューで起動したときは、GitHub の仕様で PR 側の workflow 定義が動きます。PR がこの workflow を書き換えると、その定義が Issue のコメントの書き込み権限で動くので、`.github/` を含む PR は人が差分を見てマージします。
  表示だけの機能なので、停止スイッチ `AUTOMATION_ENABLED` とは関係なく動きます。止めるときは `gh workflow disable issue-status.yml --repo yusuketakuma/hermes-mcs` を実行します。

## 停止スイッチ

リポジトリ変数 `AUTOMATION_ENABLED` が `true` のときだけ AI が起動し、AI ブランチの PR がゲートを通ります。
変数が無い・`true` 以外なら停止です。自動マージは、さらに `AUTO_MERGE_ENABLED` が `true` のときだけ動きます。

全体を止める手順です。上から順に行います。

```bash
R=yusuketakuma/hermes-mcs
gh variable set AUTOMATION_ENABLED --body false --repo $R
gh variable set AUTO_MERGE_ENABLED --body false --repo $R
gh pr list --repo $R --search "is:open auto-merge:enabled" --json number --jq '.[].number' |
  xargs -r -n1 gh pr merge --disable-auto --repo $R
```

- Copilot: 担当中の Issue の割当を外し、実行中のセッションを止めます。
- Claude: 必要なら Claude GitHub App を一時停止します（Settings → GitHub Apps → Configure → Suspend）。
- Dots: Dots を一時停止したうえで、Scheduled の定期タスクと、委任した Codex のタスクを個別に取り消します。Dots の一時停止だけでは止まりません。
- CodeRabbit: 停止スイッチは新しい有効化のコメントを止めるだけで、有効化済みの Autofix は修正と push を続けます。
  変数を `false` にしたあと、実行中の有効化 job（`coderabbit-autofix.yml`）が終わるのを待ってから、開いている PR すべてに `@coderabbitai autofix stop` と書きます（下のコマンド）。
  先に止めると、変数を確かめ終えた job があとから `@coderabbitai autofix` を書き、Autofix がまた有効になることがあります。試行の上限や `要オーナー対応` でも Autofix は止まらないので、その PR も同じく止めます。

  ```bash
  unfinished() {  # 件数は total_count で数えるので、取得件数の上限に左右されない
    t=0; for st in queued in_progress waiting requested pending; do
      c=$(gh api "repos/$R/actions/workflows/coderabbit-autofix.yml/runs?status=$st&per_page=1" --jq .total_count) || return 1
      t=$((t + c)); done; echo "$t"; }
  # 状態の移り変わりの間で数え漏らさないよう、10秒あけて2回続けて0件なら終わりとする
  until n=$(unfinished) && [ "$n" = 0 ] && sleep 10 && n=$(unfinished) && [ "$n" = 0 ]; do
    [ -n "$n" ] || echo '実行状況を取得できません（再試行中）。続くときは Ctrl-C で止め、画面で実行の終了を確かめてから次のコマンドを実行します'
    sleep 5
  done
  # 一覧の取得に成功してから書く。取得中の開閉でページがずれても漏れないよう、新しく書く PR がなくなるまで取り直す
  # 記録は停止操作ごとに別ファイル。中断後にやり直すときは、前回表示された F を指定して同じファイルに追記する
  F=${F:-autofix-stopped-$(date +%Y%m%d-%H%M%S).txt}; echo "記録先: $F"
  stopped=' '; failed=' '
  while :; do
    prs=$(gh api --paginate "repos/$R/pulls?state=open&per_page=100" --jq '.[].number') ||
      { echo 'PR の一覧を取得できません（再試行中）'; sleep 5; continue; }
    new=0
    for n in $prs; do
      case "$stopped$failed" in *" $n "*) continue ;; esac
      if gh pr comment "$n" --repo $R --body '@coderabbitai autofix stop'; then stopped="$stopped$n "; new=1
        echo "$n" >> "$F" || echo "記録に失敗しました（#$n は止めたので別に控える）"
      else failed="$failed$n "; fi
    done
    [ "$new" = 0 ] && break
  done
  echo "止めた PR:$stopped"; [ "$failed" = ' ' ] || echo "書けなかった PR（手で止める）:$failed"
  ```

  停止コメントを書けたことは、CodeRabbit が停止したことまでは示しません。各 PR で CodeRabbit の応答を見て、止まったことを確かめます。
  変数を `true` に戻しても、止めた Autofix は再開しません。「止めた PR」（途中で終わっても記録ファイル `$F` に残ります）と、「書けなかった PR」のうち手で止めた PR のうち、CodeRabbit の応答で止まったと確かめた PR にだけ `@coderabbitai autofix resume` と書きます（止めていない PR には書きません）。

停止中に遅れて届いた push はゲートを通らないので、マージされません。再開は変数を `true` に戻します。

## 自動マージ（既定で無効）

`AUTOMATION_ENABLED` と `AUTO_MERGE_ENABLED` がともに `true` のとき、`gate` job は、次の条件がすべてそろった PR を、GitHub の自動マージ予約を使わずに直接マージします（`ci/auto_merge.py` の `merge_pr`）。

- このリポジトリ内のブランチから既定ブランチへ向けた、下書きでない PR であること（fork の PR は対象外）。
- 現在の head に人の承認があること。作者以外で write 以上の権限を持つ人の Approve か、有効な「オーナー承認」ラベルです。取り下げられていない Request changes があれば対象外です。
- 必須の CI ジョブと `merge-gate` が、現在の head で成功していること。
- GitHub の判定が clean であること（main の最新を取り込み済みで、branch protection を満たしている）。

マージは merge commit で、現在の head を指定して行います（head が変わっていればしません）。マージ後は `main-sync` を起動します。
この直接マージは、パスや PR の種類では絞りません（`merge-ready` の判定とは別の経路です）。

有効にする前に、次の8項目を完全合成の Issue・PR で確かめます。実データ・実機は使いません。

| 試験 | 合格条件 |
| --- | --- |
| 同じイベントの二重受信 | PR が1本のまま |
| 担当がタイムアウトした直後に復帰 | 同時書き込みが起きない |
| 必須テストのスキップ・削除 | ゲートが不合格または要人間承認 |
| 古いコミットの成功後に追加 push | 古い成功を流用しない |
| 外部 Issue に不正な操作指示 | AI が起動しない |
| 利用枠・上限への到達 | 保留になり、有料経路へ切り替わらない |
| 個別には成功するが組合せで失敗する PR | main の最新を取り込むまでマージされない |
| 停止後に遅れて届いた完了 | マージされない |

「マージ済み」は「提供済み」ではありません。実機への反映が要る変更は、マージ後も `要実機作業`・`要再起動` の Issue を開いたままにし、
リリースと配備はこれまでどおり所有者が行います。

## 所有者が行う設定

このリポジトリの Claude のセッションからは GitHub の設定を変えられません。設定は所有者が行います。

```bash
R=yusuketakuma/hermes-mcs
# 停止スイッチ（作るだけ。false のまま）
gh variable set AUTOMATION_ENABLED --body false --repo $R
gh variable set AUTO_MERGE_ENABLED --body false --repo $R
# Claude Code Action の認証（手元で claude setup-token を実行して得たトークン）
gh secret set CLAUDE_CODE_OAUTH_TOKEN --repo $R
# Codex の相談モード（OpenAI API の従量課金。使わないなら設定しない）
gh secret set OPENAI_API_KEY --repo $R
```

- Claude GitHub App をこのリポジトリにインストールします（https://github.com/apps/claude）。
- `merge-gate` を main-protect の必須チェックに足すのは、合成の試験 PR でゲートの不合格を確かめてからにします。
- Settings → General の Allow auto-merge は、所有者が GitHub の画面で自動マージの予約を付けるときだけオンにします。コントローラーの直接マージには要りません。
- Actions event policy（14520）で起動イベントを絞っている場合は、`schedule`（`agent-review-fix.yml` と `agent-control.yml` の `merge-ready`）と
  `issue_comment`（`agent-review.yml` の `/claude-review`）を許可します（`workflow_dispatch` は許可済み）。許可が無いと、これらは起動しません。
  `agent-review.yml` の自動の起動には `workflow_run` も要ります（`agent-control.yml` がすでに使っています）。
- GitHub は 2026-12-02 から、公開リポジトリの `pull_request_target` で起動するワークフローを既定で止めます。
  このため Settings → Actions → Policies に、Actions event policy（`allow-pull-request-target-for-control-workflows`）を1つ作成済みです。
  対象は `agent-control.yml` と `labeler.yml` の2本です。`coderabbit-autofix.yml` も `pull_request_target` を使うので、所有者がこの policy の対象に加えます。加えないと 2026-12-02 以降は起動しません。Issue #121 の記載では、作成時点の許可イベントは `pull_request_target`・`workflow_run`・`issues` でした。
- この policy が無いと、2本が起動時に失敗（startup failure）します。push 直後の `merge-gate` の「実行待ち」表示、担当ラベルの整理、
  PR ラベルの自動付与が止まります。CI 完了後の `merge-gate` の判定は止まりません。
- `pull_request_target` を使うワークフローを増やすとき、または `agent-control.yml` の起動イベントを増やすときは、この policy も合わせて更新します。
- 判定の変数は次の2段階で設定します。`REVIEW_ACTORS` が空なら何も数えず、すべての PR が不合格です。
  - つなぎの間: `REVIEW_ACTORS` を `claude[bot]` にし、`DOTS_ACTOR` は設定しません。マーカーを数えます。
    Claude は COMMENT か REQUEST_CHANGES しか付けられないので、合格には Dots のマーカーが要ります。
  - Dots の専用ログインを作ったあと: ログインには write 権限だけを付け、admin にはしません（迂回できないようにするため）。
    `REVIEW_ACTORS` を `<Dotsのログイン>,claude[bot]`、`DOTS_ACTOR` を `<Dotsのログイン>` にします。マーカーは数えなくなります。

```bash
# つなぎの間
gh variable set REVIEW_ACTORS --body "claude[bot]" --repo $R
gh variable delete DOTS_ACTOR --repo $R 2>/dev/null || true
# Dots の専用ログインを作ったあと
gh variable set REVIEW_ACTORS --body "<Dotsのログイン>,claude[bot]" --repo $R
gh variable set DOTS_ACTOR --body "<Dotsのログイン>" --repo $R
```

- `merge-ready`・Dots のマージ・コントローラーの直接マージには、Allow auto-merge は要りません。

公開リポジトリでは、2026年12月2日から `pull_request_target` の起動に Actions event policy での明示的な許可が必要です。[GitHub の告知](https://github.blog/changelog/2026-11-02-pull_request_target-blocked-by-default-december-2/)

Issue #121 には、Settings → Actions → Policies で `allow-pull-request-target-for-control-workflows` を作成した記録があります。
対象は `agent-control.yml` と `labeler.yml` で、作成時の許可イベントは `pull_request_target`・`workflow_run`・`issues` です。現在の `agent-control.yml` には `workflow_dispatch` の許可も必要です。
`pull_request_target` の許可がないと、PR 更新時の `merge-gate` の「実行待ち」表示と PR ラベルの自動付与が止まります。対象や起動イベントを変えたら、この設定も見直してください。

`main-sync` の生成表 commit に使う deploy key は次の手順で設定します（鍵は手元で作り、秘密鍵は secret に入れたあと消します）。

```bash
R=yusuketakuma/hermes-mcs
gh repo deploy-key list --repo $R   # 既存の書込み可能な deploy key があれば、下の迂回の対象になる
ssh-keygen -t ed25519 -N "" -C "hermes-mcs main-sync" -f ./main-sync-key
gh repo deploy-key add ./main-sync-key.pub --repo $R --allow-write --title "main-sync (DEVELOPMENT.md)"
# environment main-docs: main からの実行だけが鍵を読める
gh api -X PUT repos/$R/environments/main-docs --input - <<'JSON'
{"deployment_branch_policy": {"protected_branches": false, "custom_branch_policies": true}}
JSON
gh api -X POST repos/$R/environments/main-docs/deployment-branch-policies -f name=main -f type=branch
gh secret set DEV_DOC_DEPLOY_KEY --env main-docs --repo $R < ./main-sync-key
rm ./main-sync-key ./main-sync-key.pub
# main-protect の迂回に deploy key を足す（既存の Repository admin はそのまま）
id=$(gh api repos/$R/rulesets --jq '.[] | select(.name == "main-protect") | .id')
gh api repos/$R/rulesets/$id |
  jq '{name, target, enforcement, conditions, rules,
       bypass_actors: (.bypass_actors + [{"actor_id": null, "actor_type": "DeployKey", "bypass_mode": "always"}])}' |
  gh api -X PUT repos/$R/rulesets/$id --input -
```

更新はタグ（`v*`）を見て動くので（`SECURITY.md`「自己更新の信頼境界」）、タグを作成・更新・削除できるのを所有者だけにします。
AI のトークン（`contents: write`）ではタグを push できなくなります。

```bash
R=yusuketakuma/hermes-mcs
gh api -X POST repos/$R/rulesets --input - <<'JSON'
{"name": "release-tags", "target": "tag", "enforcement": "active",
 "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
 "bypass_actors": [{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}],
 "rules": [{"type": "creation"}, {"type": "update"}, {"type": "deletion"}]}
JSON
```

## データの扱い

公開リポジトリなので、Issue・PR・Actions のログは誰でも読めます。患者データ・実投稿（匿名化例も含む）・実データのログ・秘密値は、
Issue にも AI への指示にも書きません。稼働中の Mac（`~/.mcs`）は、どの AI にも接続しません。

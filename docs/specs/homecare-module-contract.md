# 在宅台帳の職種モジュール契約

この文書は、在宅台帳の共通コアが職種モジュールから受け取る宣言の正本である。対象は #620・#692 の基板で、個別機能の画面や読取りは各 issue がこの契約の上に実装する。

## 有効なモジュール

- 使えるモジュールの一覧は `mcs/homecare/homecare_catalog.py` の `AVAILABLE` だけが持つ。
- 有効にするモジュールは `config.json` の `homecare.modules` に文字列の並びで書く。未設定では `("pharmacy",)` で、従来の既定と同じである。
- この一覧は台帳を開く前に必要なので、台帳内の設定には置かない。
- `homecare_catalog.configured(cfg)` が正本であり、常駐画面の起動引数と職員登録コマンドは同じ一覧を読む。手動起動の `--homecare-module` は上書きとして残る。
- モジュールを外しても表とデータは消えない。再度有効にすると続きから使える。

## モジュールが宣言するもの

`homecare_modules.Module` は次の宣言を持つ。符号はすべて `<module>.` で始める。core が職種名や職種固有の意味を持たないようにするため、名前空間の外の符号は登録時に拒む。

| 宣言 | 用途 |
| --- | --- |
| `migrations` | モジュールの forward-only 移行 |
| `qualifications` | 職員の資格 |
| `roles` | 患者ごとの担当の役割 |
| `visit_kinds` / `done_requires` | 訪問の種類と、実績を記録できる資格 |
| `notices` | お知らせの規則の符号 |
| `schedule_checks` | 予定チェックの規則の符号 |
| `importers` | 外のシステムのファイルを読む取込の符号 |
| `suggesters` / `drafters` | 候補と下書きを作る読取りの符号 |
| `outputs` | 印刷用表示・CSVへ出す帳票の符号 |
| `event_kinds` | 訪問以外の予定の種類。`unavailable_events` に挙げた種類は、その時間は訪問に出られない予定として警告に使う |
| `system_actors` | 定期ジョブや取込など、人でない実行者の符号と表示名 |

`api` はモジュール自身の経路 `api/hc/<module>/` を持つ object で、`read`・`write`・`sheet` に加え、見込み日を返す `outlook(db, patient_ids, today)` を実装できる。core は `outlook` の種類の意味を知らず、並べる・絞る・知らせる共通処理だけを持つ。

## 人でない実行者

- `system_actors` にない符号を名乗る監査は作れない。職員の行を仕組みのために作ってはいけない。
- 仕組みの監査は `homecare_store.system_audit` を通す。`audit_events.actor_staff_id` は空、`system_code` に宣言済みの符号、`source_json` に元になった取込や候補の識別子を残す。
- 仕組みの入口は画面の `homecare_api.write` から直接呼べない場所に置く。要求の値で仕組みを名乗らせない。
- 候補の確定・却下、患者とMCSの部屋を結ぶ操作、職員・権限・設定の変更、訪問の実績は、人の操作として扱う。

## 台帳書込みとトランザクション

#691 の基板として、束ねて使う書込みは「外側」と「内側」に分ける。

- 外側は従来どおり `with homecare_store.transaction(db)` を開き、内側を呼ぶ。画面からの呼び方と戻り値は変えない。
- 内側は名前の末尾を `_tx` とし、`db.in_transaction` を確認してから、入力検査・実行者確認・`expected_version`・書込み・監査までを行う。
- 束ねる側は通信・ファイル解析・長い計算をトランザクションの外で済ませ、中では書込みだけを行う。入れ子の SAVEPOINT は使わず、1件ごとに分けるべき処理は束ねる側がトランザクションを分ける。

## 検証

合成の台帳だけを使い、`scripts/run_tests.sh tests/homecare/` で確かめる。core の語彙に職種名を持ち込まないことは、表・列・経路と画面文言のテストで確認する。

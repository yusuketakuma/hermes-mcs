# 在宅台帳の職種モジュール契約

この文書は、在宅台帳の共通コアが職種モジュールから受け取る宣言の正本である。対象は #620・#692 の基板で、個別機能の画面や読取りは各 issue がこの契約の上に実装する。

## 有効なモジュール

- 使えるモジュールの一覧は `mcs/homecare/homecare_catalog.py` の `AVAILABLE` だけが持つ。
- 有効にするモジュールは `config.json` の `homecare.modules` に文字列の並びで書く。未設定では `("pharmacy",)` で、従来の既定と同じである。
- 空・重複・文字列以外・`AVAILABLE` にない名前は、`homecare_catalog.problem` が設定の検査（`mcs_config`）でも起動時（`configured`）でも同じ規則で拒む。起動と職員登録コマンドは誤った名前を示して止まり、薬局だけへ黙って戻さない。読めない `config.json` も止める。
- この一覧は台帳を開く前に必要なので、台帳内の設定には置かない。
- `homecare_catalog.configured(cfg)` が正本であり、常駐画面の起動引数・職員登録コマンド・`--homecare-module` を付けない手動起動は同じ一覧を読む。手動起動の `--homecare-module` はその起動だけの上書きである。
- モジュールを外しても表とデータは消えない。再度有効にすると続きから使える。

## モジュールが宣言するもの

`homecare_modules.Module` は次の宣言を持つ。符号はすべて `<module>.` で始める。core が職種名や職種固有の意味を持たないようにするため、名前空間の外の符号は登録時に拒む。

| 宣言 | 用途 |
| --- | --- |
| `migrations` | モジュールの forward-only 移行 |
| `qualifications` | 職員の資格 |
| `roles` | 患者ごとの担当の役割 |
| `visit_kinds` / `done_requires` | 訪問の種類と、実績を記録できる資格 |
| `outlook_kinds` | 見込み日の種類の符号と表示名。実際の日付は `api.outlook` が返す |
| `notices` | お知らせの規則の符号 |
| `schedule_checks` | 予定チェックの規則の符号 |
| `importers` | 外のシステムのファイルを読む取込の符号 |
| `suggesters` / `drafters` | 候補と下書きを作る読取りの符号 |
| `outputs` | 印刷用表示・CSVへ出す帳票の符号 |
| `event_kinds` | 訪問以外の予定の種類 |
| `unavailable_events` | `event_kinds` のうち、その時間は訪問に出られない予定として警告に使う種類 |
| `system_actors` | 定期ジョブや取込など、人でない実行者の符号と `SystemActor`（表示名と、書いてよい監査の種類。`.` で終わる符号はその下の種類すべて） |

`api` はモジュール自身の経路 `api/hc/<module>/` を持つ object で、`read`・`write` を実装する。`sheet`・`outlook`・`tasks` は省略でき、core は `getattr(module.api, 名前, None)` で無いものを飛ばす。見込み日を返す `outlook(db, patient_ids, today)` は `{patient_id, kind, date, basis, source, adjusted}` の並びを返す将来の読取りで、`kind` は `outlook_kinds` に宣言した符号だけを使う。core は種類の意味を持たず、並べる・絞る・知らせる共通処理だけを引き受ける。

`outlook_kinds`・`notices`・`schedule_checks`・`importers`・`suggesters`・`drafters`・`outputs`・`event_kinds`・`system_actors` の9つは宣言の枠で、core は名前空間の検査と画面への一覧（`describe`）だけを行う。見込み日・お知らせ・予定チェック・取込・候補・下書き・帳票を実際に動かす読取りはまだなく、各 issue が実装する（`event_kinds` と `unavailable_events` は職員の予定で使う）。

## 人でない実行者

- `system_actors` にない符号を名乗る監査や、宣言にない種類の監査は作れない（`unknown_system_actor`、何も書かない）。職員の行を仕組みのために作ってはいけない。
- 監査の行は職員か仕組みのどちらか一方だけを持つ。`homecare_store.audit` は整数の職員IDだけを受け、`system_audit` は職員IDを空にする。
- 仕組みの監査は `homecare_store.system_audit` を通す。`audit_events.actor_staff_id` は空、`system_code` に宣言済みの符号、`source_json` に元になった取込や候補の識別子を残す。
- 仕組みの入口は画面の `homecare_api.write` から直接呼べない場所に置く。要求の値で仕組みを名乗らせない（`{"actor": "core.import"}` は職員IDでないので拒まれる）。
- 現時点で `system_audit` を呼ぶ本番の処理はなく、取込や候補作成の入口もまだない。これは後続の機能が使う土台である。
- 候補の確定・却下、患者とMCSの部屋を結ぶ操作、職員・権限・設定の変更、訪問の実績は、人の操作として扱う。

## 台帳書込みとトランザクション

#691 の基板として、束ねて使う書込みは「外側」と「内側」に分ける。

- 外側は従来どおり `with homecare_store.transaction(db)` を開き、内側を呼ぶ。画面からの呼び方と戻り値は変えない。
- 内側は名前の末尾を `_tx` とし、`db.in_transaction` を確認してから、入力検査・実行者確認・`expected_version`・書込み・監査までを行う。外側は内側を呼ぶだけで、入力検査を外側にだけ置かない。
- 現時点でこの形を満たすのは職員・患者（`homecare_records`）、ケアチーム（`homecare_team`）、処方（`pharmacy_prescriptions`）、対応付け（`homecare_links`）、一括の訪問（`homecare_visit_batches`）の内側である。訪問（`homecare_visits`）・職員の予定（`homecare_schedule`）・施設（`homecare_facilities`）の内側は、値がJSONオブジェクトかなど入力検査の一部をまだ外側に残している。
- 束ねる側は通信・ファイル解析・長い計算をトランザクションの外で済ませ、中では書込みだけを行う。入れ子の SAVEPOINT は使わず、1件ごとに分けるべき処理は束ねる側がトランザクションを分ける。

## 検証

合成の台帳だけを使い、`scripts/run_tests.sh tests/homecare/` で確かめる。core の語彙に職種名を持ち込まないことは、表・列・経路と画面文言のテストで確認する。

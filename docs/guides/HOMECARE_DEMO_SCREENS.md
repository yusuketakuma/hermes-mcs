# 在宅ケア画面の完全合成デモ

このページは、患者が多い事業所と施設在宅の見え方を確認するための完全合成デモです。ここに並べる SVG は **アプリの実画面を撮影したものではありません**。`evaluation/v150_homecare/demo_ui_data.json` の合成データから、`tests/fixtures/v150_homecare/v150_homecare_generator.py` が機械生成する説明図です。

## データと画面の対応

- 規模: 患者120人（個人宅90人・施設入居者30人）、施設2件、ユニット数は3と2、職員3人。
- 合成宇宙: 施設・ユニット・入居者名は `facility_synthetic.json`、入居者照合例は `resident_matching_cases.json`、個人宅患者名は `visit_schedule_synthetic.json` と同じ記号体系を使います。
- 画面の対応: 5つの場所は `mcs/views/local_chat/homecare.js` の `hcScreens`（今日・患者・施設・訪問・事業所）に対応します。
- 行の対応: 「今日」と「訪問」の行は `mcs/views/local_chat/ui_kit.js` の `itemRow` の構成（患者、場所、理由、状態、1つの開く操作）を写した図です。SVG 内の `data-component="item-row"` は実DOMではなく、この対応を示す印です。
- 詳細の対応: 「今日」の右側は `itemDetail` に出る根拠・分かっていること・見つかっていないこと・操作の構成を写した図です。

## 必須の状態組み合わせ

`demo_ui_data.json` は次の状態を必ず含みます。画面例では、0件・未取得・取得失敗・記録なしを同じ見え方にしないことを確認します。

| 状態 | 合成データ上の識別子 | 主に出る画面 |
| --- | --- | --- |
| 未取得の患者 | `HC011` | 患者ボード |
| 取得失敗 | `HC012` | 今日・患者ボード |
| 入院中の入居者 | `HCF005`（入居者 `R005`） | 患者ボード・施設ボード・訪問 |
| 入居者不明の投稿 | `DEMO-P-UNK-001` | 今日・施設ボード |
| 確認の記録が無い依頼 | `DEMO-REQ-001` | 今日 |
| 締めの記録が無い日 | `2028-01-08` | 訪問・事業所 |

## 画面例

### 今日

![今日の完全合成画面例](../screenshots/v150-homecare/01-today.svg)

`01-today.svg` は `hcScreens` の `today` に対応します。確認の記録が無い依頼、入居者不明の投稿、取得失敗の患者を同じ行の形で並べ、右側に根拠と見つかっていないことを出す構成です。

### 患者ボード

![患者ボードの完全合成画面例](../screenshots/v150-homecare/02-patient-board.svg)

`02-patient-board.svg` は `hcScreens` の `patients` に対応します。120人のうち、未取得の `HC011`、取得失敗の `HC012`、入院中の `HCF005` を状態付きで示します。

### 施設ボード

![施設ボードの完全合成画面例](../screenshots/v150-homecare/03-facility-board.svg)

`03-facility-board.svg` は `hcScreens` の `facilities` に対応します。施設記号A-01（ユニット3）と施設記号G-02（ユニット2）の規模、入院中の入居者、入居者不明の投稿を示します。

### 訪問

![訪問の完全合成画面例](../screenshots/v150-homecare/04-visits.svg)

`04-visits.svg` は `hcScreens` の `visits` に対応します。予定・実施済み・入院中の保留を並べ、締めの記録が無い日を示します。

### 事業所

![事業所の完全合成画面例](../screenshots/v150-homecare/05-office.svg)

`05-office.svg` は `hcScreens` の `office` に対応します。職員3人と、日の締めの有無を示します。

### スマホ幅

![スマホ幅の今日の完全合成画面例](../screenshots/v150-homecare/06-smartphone-today.svg)

`06-smartphone-today.svg` はスマホ幅の `today` に対応します。行が狭い幅で2段に折れる想定を示します。

![スマホ幅の訪問の完全合成画面例](../screenshots/v150-homecare/07-smartphone-visits.svg)

`07-smartphone-visits.svg` はスマホ幅の `visits` に対応します。下のタブで5つの場所を移動する構成を示します。

## 再生成と検査

```bash
python tests/fixtures/v150_homecare/v150_homecare_generator.py
python tests/fixtures/v150_homecare/v150_homecare_generator.py --check
```

生成器は固定seedと固定日付だけを使い、外部サービス・実MCS・原本DBに接続しません。`--check` は JSON・SVG・`assets.json` の決定性、このページからの参照、合成命名規則、必須状態の有無を検査します。

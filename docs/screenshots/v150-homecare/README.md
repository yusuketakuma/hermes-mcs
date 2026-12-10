# v1.5.0 在宅ケア画面の完全合成例

このディレクトリの SVG は、実アプリを撮影した画面ではありません。`evaluation/v150_homecare/demo_ui_data.json` から生成する、完全合成の説明図です。患者120人、施設2件（ユニット3と2）、職員3人の規模を確認するためのもので、実在の氏名・施設名・投稿・処方を含みません。

## 画面例

| ファイル | 対応する場所 |
| --- | --- |
| `01-today.svg` | 今日 |
| `02-patient-board.svg` | 患者ボード |
| `03-facility-board.svg` | 施設ボード |
| `04-visits.svg` | 訪問 |
| `05-office.svg` | 事業所 |
| `06-smartphone-today.svg` | スマホ幅の今日 |
| `07-smartphone-visits.svg` | スマホ幅の訪問 |

案内と画面への対応づけは [HOMECARE_DEMO_SCREENS.md](../../guides/HOMECARE_DEMO_SCREENS.md) を参照してください。

## 再生成と検査

```bash
python tests/fixtures/v150_homecare/v150_homecare_generator.py
python tests/fixtures/v150_homecare/v150_homecare_generator.py --check
```

`--check` は、同じ入力から同じ JSON・SVG・`assets.json` が生成されること、必須の状態組み合わせがあること、合成識別子の命名規則から外れないこと、画面例が文書から参照されていることを確かめます。`README.md` は手入れする説明文で、生成物ではありません。

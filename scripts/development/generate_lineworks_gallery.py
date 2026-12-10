#!/usr/bin/env python3
"""Generate source-based, fully synthetic LINE WORKS illustrations for README."""

import argparse
from html import escape
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zlib

from generate_slack_gallery import (BODY, FONT, GREEN, HEADING, INK, MUTED, POSTS, RULE,
                                    SENDER, Screen, asset_hashes, verify_png)


ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "docs/screenshots/lineworks-gallery"
BLUE = "#176cc2"
# This one-file example is independent of Slack's multi-file example.
META = "10-01〜 · {n}投稿 · 📎 1 · @自分宛て"


class TalkScreen(Screen):
    def __init__(self, number, title, subtitle):
        self.height = 1100
        self.parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="1100" height="1100" '
            f'viewBox="0 0 1100 1100" font-family="{FONT}">',
            f"<title>{escape(title)} — 架空のLINE WORKS表示例</title>",
            "<desc>独自アダプターの連続投稿と本人との1:1入力・確認に基づく説明図。"
            "実画面のキャプチャではなく、実患者・実投稿・匿名化データは使用していません。</desc>",
        ]
        self.rect(0, 0, 1100, 1100, "#f6f4ef")
        self.text(28, 34, f"HERMES-MCS  /  LINE WORKS  /  {number:02}", 14, GREEN, True)
        self.text(28, 78, title, 31, INK, True)
        self.text(28, 112, subtitle, 17, MUTED)
        self.text(28, 1000, "抽出は候補。原文を確認し、人が判断・確定します。", 19, GREEN, True)
        self.text(28, 1038, "架空の名前・投稿を使った説明図 / 実画面のキャプチャではありません", 16, MUTED)
        self.text(28, 1070, "実データ不使用 / 画像内のボタンは操作できません", 15, MUTED)

    def panel(self, x, title, subtitle):
        self.rect(x, 146, 508, 804, "#edf3f5", 12, "#d1dce1")
        self.rect(x, 146, 508, 78, "#fff", 12)
        self.text(x + 20, 177, title, 21, INK, True)
        self.text(x + 20, 206, subtitle, 15, MUTED)
        self.line(x, 225, x + 508, 225, "#d1dce1")

    def bot(self, x, y):
        self.rect(x, y, 30, 30, GREEN, 8)
        self.text(x + 7, y + 22, "M", 18, "#fff", True)
        self.text(x + 42, y + 21, "MCS Bot", 16, MUTED, True)

    def bubble(self, x, y, value, user=False, height=64):
        self.rect(x, y, 422, height, "#dbf3e3" if user else "#fff", 9, "#d5e1e5")
        self.paragraph(x + 15, y + 28, value, width=390, size=17)

    def block(self, x, y, lines, size=15):
        """A bot text post sized to its (value, color, bold[, size]) lines; returns
        its bottom. RULE draws the Flex separator (cards.SEPARATOR) as a line."""
        mark, end = len(self.parts), y + 30
        for value, color, bold, *own in lines:
            if value == RULE:
                self.line(x + 16, end - 10, x + 406, end - 10, "#d5e1e5")
                end += 8
                continue
            end = self.paragraph(x + 16, end, value, 390, own[0] if own else size, color, bold)
        self.rect(x, y, 422, end - y - 10, "#fff", 9, "#d5e1e5")
        self.parts.insert(mark, self.parts.pop())
        return end - 10

    def template(self, x, y, labels):
        for label in labels:
            self.rect(x + 10, y + 2, 402, 29, "#f3f5f7", 5, "#d5e1e5")
            self.parts.append(f'<text x="{x + 211}" y="{y + 23}" font-size="16" '
                              f'fill="{BLUE}" text-anchor="middle">{escape(label)}</text>')
            y += 33
        return y

    def row(self, x, y, labels):
        """cards.buttons' one horizontal stamp box: small buttons side by side."""
        width = (402 - 4 * (len(labels) - 1)) / len(labels)
        for i, label in enumerate(labels):
            left = x + 10 + i * (width + 4)
            self.rect(round(left), y + 2, round(width), 29, "#f3f5f7", 5, "#d5e1e5")
            self.parts.append(f'<text x="{round(left + width / 2)}" y="{y + 23}" font-size="16" '
                              f'fill="{BLUE}" text-anchor="middle">{escape(label)}</text>')
        return y + 33


def delivery():
    s = TalkScreen(1, "同じトークルームで、要約・原文・添付を確認。",
                   "新規カードは要約・スタンプと原文を分けて投稿。更新は変わった区画だけ。")
    s.panel(24, "① 共有トークルーム", "MCS Botからの新着通知カード")
    s.panel(568, "② 同じトークルームの続き", "新しい表示形式 / 要約は抜粋")
    s.bot(44, 245)
    sender, bullets = POSTS[0]
    summary = [("📋 要約", GREEN, True), *((b, INK, False) for b in bullets)]
    # Layout 9 (cards.HEADING_STYLE / META_STYLE): a bold heading, small grey
    # post time and sender, summary lines without bullets, and no footer stamp aggregate.
    y = s.block(66, 286, [(HEADING.format(icon="💬"), INK, True, 19), (META.format(n=1), MUTED, False),
                          (RULE, MUTED, False), (sender, MUTED, False, 13), *summary[1:],
                          (RULE, MUTED, False), ("👤 担当: 田中 · ✅ 確認: 田中", INK, False),
                          ("📝 タスク 1件", INK, False)])
    # cards._on_card order: 確認する・担当する, menu, stamp row, 別の投稿, MCSで開く
    y = s.template(66, y, ["確認する", "担当する", "操作を選ぶ…"])
    y = s.row(66, y, ["👀", "🙆 ✓", "🙏", "👍", "✅"])
    s.template(66, y, ["別の投稿", "MCSで開く"])
    s.bot(588, 245)
    # Layout 3 separates the header and original; later header updates reuse the original.
    y = s.block(610, 286, [(f"↳ 山田 花子 · 10-01 09:40 {SENDER}", INK, True),
                          ("📌 次回訪問時に残薬を確認(期限:次回訪問時)", INK, False),
                          ("スタンプ 👀2 🙆1 · 投稿時点", MUTED, False),
                          (RULE, MUTED, False)])
    y = s.block(610, y + 14, [(BODY, INK, False)])
    s.rect(610, y + 14, 422, 74, "#fff", 9, "#d5e1e5")
    s.text(626, y + 43, "添付ファイル", 17, INK, True)
    s.text(626, y + 70, "服薬カレンダー.jpg", 16, MUTED)
    s.text(588, y + 125, "③ 後からスタンプだけが変わったとき", 16, GREEN, True)
    # Owner decision 2026-11-16: a stamp-only change never reposts (L5).
    y = s.paragraph(588, y + 160, "スタンプだけの変化では再投稿しません。要約・返信などの更新で"
                    "その投稿を出し直すときに、最新のスタンプを反映します。", 468, 15, INK)
    s.paragraph(588, y + 10, "スタンプの取得に失敗したときは再投稿して表示します。", 468, 15, GREEN)
    return s.finish()


def task_confirm():
    s = TalkScreen(2, "操作とタスクは、本人との1:1トークで。",
                   "共有カードのボタンから開始。メニュー選択・項目入力・確認は本人だけに届きます。")
    s.panel(24, "① Botとの1:1トーク", "許可ユーザー本人だけのトーク / 抜粋")
    s.panel(568, "② タスクの確認と確定", "「確定する」を選ぶまで登録されません")
    s.text(44, 252, "「操作を選ぶ…」を押したとき", 16, GREEN, True)
    s.bot(44, 266)
    # cards.secondary keeps notify_cards._action_rows order (open tasks shown);
    # 確認する・担当する are card buttons, so タスク作成 leads the menu
    s.template(66, s.block(66, 304, [(HEADING.format(icon="💬"), INK, True)]),
               ["タスク作成", "タスク一覧", "患者の記録まとめ",
                "この患者を検索", "誤りを報告"])
    s.text(44, 640, "「タスク作成」を押したとき", 16, GREEN, True)
    s.bot(44, 654)
    s.bubble(66, 692, "タスク内容\n中止する場合は「取消」。", height=83)
    s.bubble(88, 790, "次回訪問時に残薬を確認", user=True)
    s.paragraph(44, 890, "続いて担当者・期限・理由を同様に入力します。", 468, 16, MUTED)
    s.bot(588, 245)
    s.rect(610, 286, 422, 279, "#fff", 9, "#d5e1e5")
    s.text(626, 321, "確認 — タスク作成", 21, INK, True)
    s.paragraph(626, 366, "内容: 次回訪問時に残薬を確認\n担当: 田中さん\n期限: 2026-10-02\n理由: 次回訪問で確認するため", 390, 18)
    s.template(610, 565, ["確定する", "取消"])
    s.text(588, 685, "本人が「確定する」を選んだ後", 17, GREEN, True)
    s.bubble(610, 710, "受け付けました。")
    s.text(588, 814, "処理結果を取得した後", 17, MUTED)
    s.bubble(610, 839, "反映しました。")
    return s.finish()



def morning_brief():
    s = TalkScreen(3, "朝の1通に、要対応と新着をまとめる。",
                   "日次サマリーと定期まとめを朝ブリーフへ集約。静かな朝は送りません。")
    s.panel(24, "① まとめ配信トークルーム", "8時の朝ブリーフ / 架空の例")
    s.panel(568, "② 読み方", "要対応と臨床区分を分けて確認")
    s.bot(44, 245)
    y = s.block(66, 286, [
        ("🗒 MCS 朝のまとめ　12/10（木）08:00", INK, True, 19),
        ("要対応 5件　｜　新着 5件", MUTED, False, 14),
        ("🧑‍⚕️ 看護 2　💊 薬局 2", MUTED, False, 14),
        ("📅 山田 花子 10:00訪問", INK, True),
        ("本日期限タスク・直近新着", INK, False),
        ("⚠ サンプル 太郎 要対応", INK, True),
        ("期限切れタスク・自分宛返信記録なし", INK, False),
        ("🧑‍⚕️ 山田 花子 07:52", INK, True),
        ("残薬確認の依頼", INK, False),
        ("💊 テスト さくら 07:41", INK, True),
        ("服薬カレンダー確認", INK, False),
        ("※ 添付のみ 1件（中身は未読） ／ 08:00以降は次回（12:15）", MUTED, False, 13)])
    s.text(44, y + 34, "朝ブリーフがない日", 16, GREEN, True)
    s.paragraph(44, y + 68, "要対応も新着もない静かな朝は送信しません。送った1通の中で、"
                "訪問・期限切れ・自分宛と、看護・薬局などの新着を分けて示します。", 468, 16, INK)
    rows = [("⚠", "要対応を先に", "訪問・期限切れ・緊急・自分宛"),
            ("🗒", "新着は区分ごと", "看護・薬局・受診など"),
            ("※", "読めないものは残す", "添付のみ・本文未取得を件数で表示")]
    yy = 292
    for icon, head, body in rows:
        s.rect(588, yy, 444, 112, "#fff", 9, "#d5e1e5")
        s.text(606, yy + 36, icon + " " + head, 18, INK, True)
        s.paragraph(640, yy + 68, body, 370, 15, MUTED)
        yy += 130
    s.paragraph(588, yy + 16, "患者名・投稿・時刻はすべて架空です。実際の行はまとめ配信の保存文を"
                "LINE WORKSのFlexメッセージへ描き分けます。", 444, 15, MUTED)
    return s.finish()


SCREENS = {"01-delivery": delivery, "02-task-confirm": task_confirm,
           "03-morning-brief": morning_brief}


def export_png(path, svg):
    temporary = path.with_name(f".{path.stem}.tmp.png")
    try:
        if shutil.which("inkscape"):
            subprocess.run(["inkscape", str(path), "--export-type=png", "--export-width=1650",
                            f"--export-filename={temporary}"], check=True, stdout=subprocess.DEVNULL)
        elif sys.platform == "darwin" and shutil.which("qlmanage"):
            # These square canvases avoid Quick Look's thumbnail aspect-ratio change.
            with tempfile.TemporaryDirectory(prefix="mcs-lineworks-gallery-") as tmp:
                subprocess.run(["qlmanage", "-t", "-s", "1650", "-o", tmp, str(path)],
                               check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                shutil.copyfile(Path(tmp) / (path.name + ".png"), temporary)
        else:
            raise ValueError("PNG export requires Inkscape, or macOS Quick Look with local CJK fonts")
        verify_png(temporary, svg)
        temporary.replace(path.with_suffix(".png"))
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--png", action="store_true", help="also export PNGs with local CJK fonts")
    args = parser.parse_args()
    if not args.check:
        OUT.mkdir(parents=True, exist_ok=True)
    for name, build in SCREENS.items():
        path, svg = OUT / f"{name}.svg", build()
        if args.check:
            if not path.is_file() or path.read_text(encoding="utf-8") != svg:
                raise ValueError(f"stale LINE WORKS illustration: {path.name}")
        else:
            path.write_text(svg, encoding="utf-8")
            if args.png:
                export_png(path, svg)
    if args.check or args.png:
        for name, build in SCREENS.items():
            verify_png(OUT / f"{name}.png", build())
        hashes = asset_hashes(OUT, SCREENS)
        manifest = OUT / "assets.json"
        if args.check:
            if json.loads(manifest.read_text(encoding="utf-8")) != hashes:
                raise ValueError("LINE WORKS SVG/PNG pairs changed; regenerate with --png")
        else:
            manifest.write_text(json.dumps(hashes, indent=2) + "\n", encoding="utf-8")
    print(f"{len(SCREENS)} synthetic LINE WORKS illustrations {'verified' if args.check else 'generated'}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, zlib.error, subprocess.CalledProcessError) as exc:
        print(f"LINE WORKS gallery: {exc}", file=sys.stderr)
        raise SystemExit(1)

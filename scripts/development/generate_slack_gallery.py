#!/usr/bin/env python3
"""Generate source-based, fictional Slack illustrations for README."""

import argparse
import base64
import hashlib
from html import escape
import json
import re
from pathlib import Path
import struct
import subprocess
import sys
import unicodedata
import xml.etree.ElementTree as ET
import zlib


ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "docs/screenshots/slack-gallery"
INK = "#202124"
MUTED = "#66716f"
GREEN = "#087f5b"
FONT = "Noto Sans CJK JP,Hiragino Sans,Yu Gothic,Droid Sans Fallback,sans-serif"
# Fully fictional example shared by every screen (no real or anonymised posts).
# layout 6: the heading icon follows the card state (💬 / 👤 担当中 / ✅ 確認済み)
HEADING = "{icon} 山田 花子（あおぞら）"
# layout 2: the line under the title — start date, then counts
META = "10-01〜 · {n}投稿 · 📎 2 · @自分宛て"
SENDER = "佐藤さん（訪問看護・あおぞら）"
# layouts 12 and 13: each post's summary reads its summary sentence, then the 📌 request
# (mcs/views/post_summary_tiers.py); the lines carry their own marks, so they take no bullet
POSTS = (
    (f"10-01 09:40 {SENDER}",
     ("残薬の確認を依頼。服薬カレンダーの写真を共有",
      "📌 次回訪問時に残薬を確認(期限:次回訪問時)",
      "🔎 要確認 1件: 受診/検査")),
    ("10-01 10:05 鈴木さん（ケアマネ・ひなた）",
     ("残薬の確認結果を担当者会議で共有してほしいとの連絡",
      "📌 確認結果を担当者会議で共有")),
)


STAMPS = ("スタンプ 👀2 田中・佐藤 / 🙆1 鈴木 · 10-01 10:00時点",
          "スタンプ 👀3 田中・佐藤・鈴木 / 🙆1 高橋 · 10-01 10:30時点")
STATE = ("👤 担当: 田中 · ✅ 確認: 田中",
         "📝 タスク 1件")
RULE = "─" * 12
BODY = "次回訪問時に残薬を確認してください。服薬カレンダーの写真を共有します。受診の話もありました。"


class Screen:
    def __init__(self, number, title, subtitle, height=800):
        self.height = height
        self.processing = {1: ("complete", "preparing"), 2: ("processing", "unknown"),
                           3: ("attention", "unknown")}.get(number, ("unknown", "unknown"))
        self.parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="1100" height="{height}" '
            f'viewBox="0 0 1100 {height}" font-family="{FONT}">',
            f"<title>{escape(title)} — 架空のSlack表示例</title>",
            "<desc>架空の名前・投稿・数値を使った説明図。"
            "実データ・実投稿の匿名化例は使用していません。実画面のキャプチャではありません。</desc>",
        ]
        self.rect(0, 0, 1100, height, "#f6f4ef")
        self.text(28, 34, f"HERMES-MCS  /  SLACK  /  {number:02}", 14, GREEN, True)
        self.text(28, 76, title, 32, INK, True)
        self.text(28, 107, subtitle, 18, MUTED)
        self.rect(24, 134, 1052, height - 215, "#fff", 12, "#dce2dd")
        self.rect(24, 134, 142, height - 215, "#351638", 12)
        self.rect(148, 134, 18, height - 215, "#351638")
        self.text(44, 176, "MCSデモ", 22, "#fff", True)
        self.text(44, 218, "チャンネル", 14, "#cbbfcf")
        self.rect(34, 232, 122, 36, "#64406a", 6)
        self.text(44, 256, "# mcs-demo", 15, "#fff")
        self.text(44, 300, "説明用データ", 14, "#cbbfcf")
        self.line(166, 194, 1076, 194, "#e1e5e2")
        self.text(192, 172, "# mcs-demo", 22, INK, True)
        self.text(1050, 172, "架空の表示例", 15, MUTED, end=True)
        self.text(28, height - 45, "説明用の画面イメージ。実際の配置はSlackのバージョン・設定で異なります。", 16, MUTED)
        self.text(28, height - 20, "実データ不使用 / 画像内の操作はできません", 15, GREEN)

    def rect(self, x, y, w, h, fill, radius=0, stroke=None):
        self.parts.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" '
                          f'rx="{radius}" fill="{fill}"'
                          + (f' stroke="{stroke}"' if stroke else "") + "/>")

    def line(self, x1, y1, x2, y2, color="#e3e7e4"):
        self.parts.append(f'<path d="M{x1} {y1} L{x2} {y2}" stroke="{color}" fill="none"/>')

    def text(self, x, y, value, size=19, color=INK, bold=False, end=False, middle=False):
        anchor = "middle" if middle else "end" if end else None
        self.parts.append(f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}"'
                          + (' font-weight="bold"' if bold else "")
                          + (f' text-anchor="{anchor}"' if anchor else "")
                          + f'>{escape(value)}</text>')

    def paragraph(self, x, y, value, width=770, size=19, color=INK, bold=False):
        used, line = 0, ""
        for c in value:
            advance = size * (1 if unicodedata.east_asian_width(c) in "WFA" else .62)
            if c == "\n" or used + advance > width and c not in "。、）」":
                # keep dates, times and words whole: carry a trailing ASCII run
                word = re.search(r"[0-9A-Za-z.:()-]+$", line) if c.isascii() and c.strip() else None
                carry = line[word.start():] if word and word.start() else ""
                self.text(x, y, line[:len(line) - len(carry)], size, color, bold)
                y += size * 1.6
                line, used = carry, size * .62 * len(carry)
            if c != "\n":
                line += c
                used += advance
        if line:
            self.text(x, y, line, size, color, bold)
            y += size * 1.6
        return y

    def app(self, x=192, y=228, private=False):
        self.rect(x, y, 36, 36, GREEN, 8)
        self.text(x + 9, y + 26, "M", 22, "#fff", True)
        self.text(x + 48, y + 16, "MCS", 19, INK, True)
        self.rect(x + 100, y, 38, 20, "#edf0ee", 4)
        self.text(x + 106, y + 15, "APP", 11, MUTED)
        self.text(x + 151, y + 16, "10:02", 14, MUTED)
        if private:
            self.text(x + 48, y + 42, "操作した本人にだけ表示", 15, MUTED)
        return x + 48, y + (76 if private else 55)

    def button(self, x, y, label, width, primary=False):
        self.rect(x, y, width, 40, GREEN if primary else "#fff", 6,
                  None if primary else "#a9b5ae")
        self.text(x + 14, y + 27, label, 18, "#fff" if primary else INK, primary)

    def rule(self, x, y, width):
        self.line(x, y - 12, x + width, y - 12, "#d5dcd7")
        return y + 16

    def actions(self, x, y, width=770):
        """確認する・担当する as buttons, then the other operations' select,
        wrapping like a narrow Slack pane; the stamp area's select is separate."""
        cx = x
        for label, w in (("確認する", 112), ("担当する", 112), ("操作を選ぶ… ▾", 173)):
            if cx > x and cx + w > x + width:
                cx, y = x, y + 52
            self.button(cx, y, label, w)
            cx += w + 10
        self.text(x, y + 76, "MCSで開く", 18, "#1264a3")
        return y + 100

    def card(self, x, y, width=770, full=False, stamp_controls=False, post=0, replies=0,
             acked=False):
        """Card zones top to bottom: patient title, meta line, per post a
        small time/sender line over its summary and folded source text,
        then one area for observed stamps and their sending menu.
        Reply cards (layout 4) show one post each: the root card adds
        "↳ 返信 N件保存", a reply card (post>0) sits in the thread."""
        heading = HEADING.format(icon="✅" if acked else "💬")
        y = self.paragraph(x, y, heading if post == 0 else "↳ " + heading, width, 21, INK, True)
        y = self.paragraph(x, y - 4, META.format(n=2 if full else 1), width, 17, MUTED)
        y = self.provider_row(x, y - 5, post, width)
        if full:
            y = self.paragraph(x, y - 4, "🆕 返信+1", width, 17, GREEN)
        if replies:
            y = self.paragraph(x, y - 4, f"↳ 返信 {replies}件保存", width, 17, GREEN)
        shown = POSTS[:2] if full else POSTS[post:post + 1]
        status = self.processing[post]
        for (sender, bullets), stamps in zip(shown, STAMPS[0 if full else post:]):
            y = self.rule(x, y, width)
            y = self.paragraph(x, y, sender, width, 15, MUTED)
            summary = (bullets if status == "complete" else
                       ("要約 要確認",) if status == "attention" else ("要約 処理待ち",))
            for text in summary:
                y = self.paragraph(x, y - 2, text, width, 18)
            y = self.fold(x, y, width, 16)
        y = self.rule(x, y, width)
        for line in STATE if full or acked else ("📝 タスク 1件",):
            y = self.paragraph(x, y - 2, line, width, 17, MUTED)
        for (sender, _), stamps in zip(shown, STAMPS[0 if full else post:]):
            if full:
                y = self.paragraph(x, y - 2, sender, width, 15, MUTED)
            y = self.paragraph(x, y - 2, stamps, width, 15, GREEN)
        if stamp_controls:
            self.button(x, y, "スタンプを押す… ▾", 250)
            y += 70
        return self.rule(x, y, width)

    def fold(self, x, y, width, size=17):
        """The collapsed 原文（N字） container block under a post."""
        self.rect(x - 8, y - size - 2, width + 16, size + 22, "#f3f6f4", 8, "#dce2dd")
        return self.paragraph(x, y + 4, f"▸ 原文（{len(BODY)}字）", width, size, MUTED) + 8

    def file_group(self, x, y, width, files):
        """One fictional native file group on its own post, not separate uploads."""
        self.rect(x - 8, y - 8, width + 16, 182, "#f8faf9", 9, "#dce2dd")
        tile_width = (width - 12) / len(files)
        for index, name in enumerate(files):
            left = x + index * (tile_width + 12)
            self.rect(left, y, tile_width, 94, "#edf1ee", 6, "#dce2dd")
            if name.endswith(".jpg"):
                self.rect(left + 15, y + 15, tile_width - 30, 64, "#dbe9e1", 5)
                self.text(left + 24, y + 55, "画像", 18, GREEN)
            else:
                self.rect(left + 20, y + 15, 47, 64, "#fff", 4, "#d6dfd9")
                self.text(left + 25, y + 54, "PDF", 16, GREEN, True)
            self.paragraph(left + 5, y + 120, name, tile_width - 10, 14, INK)
        return y + 194

    def provider_row(self, x, y, post, width):
        """Keep per-post processing separate from the frozen, fictional context percent.

        Owner decision 2026-11-16 (processing_route.compact_header_parts):
        without a problem the row is omitted, or shows ◐ alone while processing."""
        labels = {"processing": "◐ 未完了", "preparing": "◐ 未完了", "complete": "✓ 完了",
                  "attention": "⚠ 要確認", "unknown": "? 状況未取得"}
        status = self.processing[post]
        if status == "complete":
            return y + 5
        self.text(x, y + 18, labels[status], 15, MUTED)
        if status in ("processing", "preparing"):
            return y + 48
        self.text(x + 110, y + 18, "👤 " + ("73%" if post == 0 else "5%"), 15, MUTED)
        providers = ("jev", "local") if status == "attention" else ()
        for index, provider in enumerate(providers):
            left = x + 210 + index * 75
            if provider == "local":
                self.text(left, y + 18, "💻", 20)
            else:
                data = base64.b64encode((ROOT / "resources/provider-icons" / f"{provider}.png").read_bytes()).decode("ascii")
                self.parts.append(f'<image x="{left}" y="{y}" width="22" height="22" '
                                  f'href="data:image/png;base64,{data}"><title>{provider} 実行済み</title></image>')
            self.text(left + 28, y + 18, "✓", 18, MUTED)
        return y + 48

    def finish(self):
        return "\n".join(self.parts + ["</svg>"]) + "\n"


def overview():
    s = Screen(1, "原文も添付も、その投稿のカードに。", "元投稿はチャンネル、返信はスレッド内へ。各カードに画像・PDFをまとめて表示。", 1280)
    s.line(662, 194, 662, 1199)
    x, y = s.app(188, 227)
    y = s.actions(x, s.card(x, y, 397, replies=1), 397)
    s.file_group(x, y, 397, ("服薬カレンダー.jpg", "訪問メモ.pdf"))
    s.text(689, 227, "スレッド", 23, INK, True)
    s.text(689, 257, "# mcs-demo", 16, MUTED)
    s.line(682, 275, 1059, 275)
    tx, ty = s.app(689, 297)
    y = s.actions(tx, s.card(tx, ty, 322, post=1), 322)
    s.file_group(tx, y, 322, ("連絡図.jpg", "共有メモ.pdf"))
    s.text(192, 1157, "添付は各投稿の原文より下にまとめます。プレビュー・操作欄との並びはSlackに従います。", 16, MUTED)
    return s.finish()


def notification():
    s = Screen(2, "返信ごとのカードで、確認と担当を共有。", "投稿の処理状態と、再描画時点の文脈の進捗を区別します。", 1300)
    x, y = s.app()
    y = s.actions(x, s.card(x, y, replies=1, acked=True))
    s.text(x, y + 40, "スレッド内の返信カード", 17, MUTED, True)
    s.card(x, y + 76, post=1)
    return s.finish()


def menu():
    s = Screen(3, "スタンプの確認も送信も、同じエリアで。", "① メニューを開く → ② スタンプを選ぶ。✓（取消）を選ぶと自分の分を取り消します。", 1250)
    x, y = s.app()
    y = s.card(x, y, stamp_controls=True)
    s.actions(x, y)
    labels = ("👀 見ました", "🙆 承知 ✓（取消）", "🙏 感謝", "👍 いいね", "✅ 完了")
    mx, my = x + 435, y - 65
    s.text(mx, my - 15, "開いたスタンプメニュー（説明図）", 15, MUTED)
    s.rect(mx, my, 330, 18 + 42 * len(labels), "#fff", 8, "#aebbb2")
    for i, label in enumerate(labels):
        s.text(mx + 18, my + 36 + i * 42, label, 19, GREEN if i == 1 else INK)
    s.text(x, 1130, "このカードの投稿へ送ります。ほかの返信は、その返信カードから操作します。", 17, MUTED)
    return s.finish()


def task_form():
    s = Screen(4, "依頼を、内容・担当・期限のあるタスクへ。", "入力後は「確認へ」。この画面だけでは登録されません。", 1050)
    s.rect(166, 194, 910, 775, "#e5e6e6")
    s.rect(293, 211, 616, 734, "#fff", 12, "#c2cdc5")
    s.text(321, 255, "タスク作成", 25, INK, True)
    s.text(876, 255, "×", 24, MUTED, end=True)
    s.line(293, 278, 909, 278)
    fields = [
        ("タスク内容", "次回訪問で残薬を確認", 83),
        ("担当者（一覧から）", "田中さん（みどり薬局）  ▾", 45),
        ("担当者（その他・手入力）", "", 45),
        ("期限 YYYY-MM-DD（任意）", "2026-10-03", 45),
        ("理由（任意）", "訪問看護からの依頼を確認するため", 78),
    ]
    y = 311
    for label, value, height in fields:
        s.text(321, y, label, 17, INK, True)
        s.rect(321, y + 13, 560, height, "#fff", 5, "#a9b5ae")
        if value:
            s.text(335, y + 43, value, 18)
        y += height + 59
    s.line(293, 866, 909, 866)
    s.button(610, 888, "取消", 96)
    s.button(724, 888, "確認へ", 156, True)
    return s.finish()


def task_preview():
    s = Screen(5, "登録前に、内容と理由を確認。", "本人だけに表示される確認画面で「確定する」を選びます。", 800)
    x, y = s.app(private=True)
    s.text(x, y, "確認 — タスク作成", 24, INK, True)
    y += 46
    y = s.paragraph(x, y, "内容: 次回訪問で残薬を確認\n担当: 田中さん（みどり薬局）\n期限: 2026-10-03\n理由: 訪問看護からの依頼を確認するため", 767, 21)
    s.button(x, y + 20, "確定する", 144)
    s.button(x + 162, y + 20, "取消", 96)
    s.text(x, y + 118, "内容・担当・期限・理由を照合してから確定します。", 18, GREEN)
    s.text(x, y + 151, "タスクの作成とMCSへの投稿は別です。", 17, MUTED)
    return s.finish()


def task_list():
    s = Screen(6, "未完了タスクを、次の状態へ。", "このスレッドの一覧を本人に表示。対応中・完了を人が記録します。", 720)
    x, y = s.app(private=True)
    s.text(x, y, "📋 タスク（このスレッド）", 23, INK, True)
    y += 44
    for number, title, due in ((101, "次回訪問で残薬を確認", "2026-10-03"),
                               (102, "添付された記録を確認", "2026-10-04")):
        s.text(x, y, f"⬜ #{number} {title}", 21)
        s.text(x, y + 34, f"担当: 田中さん ・ 期限: {due}", 19, MUTED)
        s.button(x, y + 54, f"対応中 #{number}", 166)
        s.button(x + 184, y + 54, f"完了 #{number}", 153, True)
        y += 140
    return s.finish()


def patient_summary():
    s = Screen(7, "患者情報から、別スレッドの原資料へ。", "本人向けの情報確認と、同じ患者に絞った検索。すべて架空の表示例です。", 1450)
    x, y = s.app(private=True)
    s.text(x, y, "山田 花子 — 患者の記録まとめ", 23, INK, True)
    y += 42
    rows = [
        "履歴取得: 未完了（指定日より前は未取得）",
        "■ 未完了タスク",
        "・#101 次回訪問で残薬を確認 — 担当 田中さん",
        "■ 背景・療養情報",
        "・服薬管理（投稿#701）: ご家族が服薬を管理しています。",
    ]
    for row in rows:
        y = s.paragraph(x, y, row, 758, 19)
        y += 10
    for labels in (("患者さんの全体像", "前回から変わったこと"),
                   ("訪問前の確認ノート", "連絡・返答の確認", "記録の食い違い")):
        left = x
        for label in labels:
            width = 28 + sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in label) * 9
            s.button(left, y, label, width)
            left += width + 10
        y += 52
    s.line(x, y + 12, 1032, y + 12)
    y += 51
    y = s.paragraph(x, y, "別画面の例：操作メニューの「この患者を検索」で「残薬」を入力", 758, 18, MUTED)
    y += 18
    s.text(x, y, "山田 花子 — 「残薬」の検索結果", 23, INK, True)
    y += 38
    y = s.paragraph(x, y, "表示2件（続きあり）（取得済み原資料・新しい投稿順）", 758, 18)
    s.text(x, y + 8, "MCSで患者ルームを開く", 18, "#1264a3")
    y += 54
    rows = [
        "・10-01 09:40 投稿#701 看護師: 次回訪問時に残薬を確認してください。",
        "・添付元 09-28 14:20 投稿#697の添付OCR 1ページ 薬剤師: 残薬の確認結果を共有します。",
    ]
    for number, row in enumerate(rows, 1):
        y = s.paragraph(x, y, row, 758, 19)
        s.button(x, y + 8, f"{number} 原資料を開く", 205)
        y += 75
    y = s.paragraph(x, y, "まだ調べていない範囲があります。「続きを検索」で進めます。", 758, 18, MUTED)
    y = s.paragraph(x, y + 10, "この範囲にOCR未完了・確認不能の添付が1件あります。", 758, 18, MUTED)
    y += 18
    s.button(x, y, "続きを検索", 162)
    s.button(x + 176, y, "条件を変える", 177)
    s.button(x + 367, y, "患者情報", 140)
    y += 80
    s.text(x, y, "解析完了前でも検索できます。原資料は開くたびに再確認します。", 18, GREEN)
    return s.finish()


def urgent_notice():
    # Invoke the real formatter over a completely synthetic, in-memory source.
    import tempfile
    sys.path.insert(0, str(ROOT / "mcs"))
    import _mcs_path  # noqa: F401
    import alert_view
    from ledger import Ledger
    from mcs_contract import Message
    with tempfile.TemporaryDirectory(prefix="mcs-fictional-gallery-") as temporary:
        ledger = Ledger(str(Path(temporary) / "ledger.db"))
        try:
            ledger.ensure_patient(1)
            ledger.db.execute("UPDATE patients SET patient_name='山田 花子',station_name='あおぞら' WHERE project_id=1")
            ledger.db.commit()
            ledger.save_messages([Message(701, 1, None, 1, "佐藤さん", "user", "訪問看護", "あおぞら",
                "2026-10-01T09:40:00+09:00", "本人は息苦しいと話しています。担当者へ連絡します。",
                "full", False, 0)])
            parts = alert_view.render_parts({"project_id": 1, "message_id": 701,
                "subject": "patient", "reasons": ["本人は息苦しいと話しています。"],
                "observed_at": 1790816400}, ledger.db)
        finally:
            ledger.close()
    s = Screen(8, "再確認の理由を、該当スレッドで。",
               "AIの確認候補。原文・対象人物・時点を見て、人が確認します。", 1040)
    x, y = s.app()
    s.text(x, y, "↳ 元の通知スレッドへの追加投稿", 17, MUTED)
    y += 43
    for part in parts["containers"]:
        if part.get("rule"):
            y = s.rule(x, y, 760)
        heading = part["type"] == "heading"
        text = ("引用: " if part["type"] == "quote" else "") + part["text"]
        y = s.paragraph(x, y, text, 760, 23 if heading else 20,
                        INK, heading)
        y += 17
    for part in parts["footer"]:
        y = s.paragraph(x, y, part["text"], 760, 17, MUTED)
        y += 12
    return s.finish()


def initial_history():
    # Only the adopted count formatter runs: no source histories or private DB.
    from contextlib import closing
    import sqlite3
    sys.path.insert(0, str(ROOT / "mcs"))
    import _mcs_path  # noqa: F401
    import notify_history
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE patients(project_id INTEGER PRIMARY KEY,patient_name TEXT,"
                   "project_type TEXT,group_id INTEGER,group_name TEXT,is_archived INTEGER DEFAULT 0)")
        db.execute("INSERT INTO patients(project_id,patient_name) VALUES(1,'山田 花子')")
        card = {"project_id": 1,
                "anchor_key": json.dumps({"source": "initial_history", "cohort_id": "0" * 32}),
                "ui_state": json.dumps({"history_snapshot": {
                    "phase": "analyzing", "capture_phase": "complete", "saved": 120,
                    "analyzed": 84, "processing": 28, "held": 6, "unknown": 2,
                    "high": 3, "attachments": 7}})}
        parts = notify_history.content(db, card)
        link = notify_history.actions(card)[0][0]
    s = Screen(9, "初回の履歴は、患者ごとのまとめで。",
               "保存と解析の状態を区別。同じ患者の進捗を1枚のカードで更新します。", 1100)
    x, y = s.app()
    for part in parts["containers"]:
        if part.get("rule"):
            y = s.rule(x, y, 760)
        heading = part["type"] == "heading"
        y = s.paragraph(x, y, part["text"], 760, 23 if heading else 21, INK, heading)
        y += 24
    s.text(x, y + 12, link["label"], 20, "#1264a3")
    return s.finish()



def _panel_lines(s, x, y, width, title, rows, fill="#fff", stroke="#dce2dd", step=42):
    s.rect(x, y, width, 54 + step * len(rows), fill, 12, stroke)
    s.text(x + 18, y + 34, title, 19, INK, True)
    yy = y + 68
    for icon, head, body in rows:
        s.text(x + 18, yy, icon + " " + head, 17, INK, True)
        s.text(x + 46, yy + 23, body, 15, MUTED)
        yy += step
    return y + 54 + step * len(rows)


def morning_brief():
    s = Screen(10, "朝の1通で、要対応と新着を一緒に確認。", "日次サマリーと定期まとめを朝ブリーフへ集約。静かな朝は送りません。", 800)
    s.text(192, 235, "これまで", 17, MUTED, True)
    _panel_lines(s, 192, 265, 250, "日次サマリー", [("📊", "件数中心", "新着や未確認の数")], "#fff")
    _panel_lines(s, 192, 395, 250, "定期まとめ", [("🗒", "臨床区分", "服薬状況・薬局などのまとめ")], "#fff")
    s.parts.append('<polygon points="455,415 482,430 455,445" fill="#66716f"/>')
    s.text(588, 235, "v1.4.3の朝ブリーフ", 17, GREEN, True)
    rows = [("⚠", "要対応 3件", "期限切れ1・本日期限1・自分宛1"),
            ("📅", "山田 花子 10:00訪問", "本日期限タスク・直近新着"),
            ("⚠", "サンプル 太郎 要対応", "期限切れタスク・自分宛返信記録なし"),
            ("🗒", "新着 5件", "📋 服薬状況2　💊 薬局2　その他1"),
            ("・", "静かな朝", "要対応も新着もない朝は送信しません")]
    _panel_lines(s, 500, 265, 510, "🗒 MCS 朝のまとめ　12/10（木）08:00", rows, "#f8fcfb", "#9fd7c7", 54)
    s.text(192, 620, "朝に見る場所を1つに絞り、確認が必要な日だけ通知します。", 18, INK, True)
    s.paragraph(192, 656, "件数だけを保存し、患者名や本文は通知を描く時点で既存の表示権限に従います。", 760, 16, MUTED)
    return s.finish()


def periodic_summary():
    s = Screen(11, "昼と夕のまとめで、未読の山を残さない。", "臨床区分ごとの新着、添付のみ・本文未取得を分けて表示します。", 900)
    rows = [("🔄", "処方変更 1", "残薬確認の依頼"),
            ("📋", "服薬状況 2", "服薬カレンダー確認 / 残薬の連絡"),
            ("🏥", "入院 1", "入院予定の共有"),
            ("・", "添付のみ 1件", "中身は未読。ないとは断定しません")]
    _panel_lines(s, 192, 225, 620, "🗒 MCS まとめ配信　12/10（木）12:15", rows)
    for i, label in enumerate(("前回までの新着だけ", "24時間より前は対象外", "次回 18:15")):
        s.rect(192 + i * 250, 525, 230, 52, "#f3f6f4", 8, "#dce2dd")
        s.text(207 + i * 250, 557, label, 15, GREEN if i == 0 else MUTED)
    s.paragraph(192, 625, "未確認OCR失敗・添付のみ・本文未取得は件数で残し、内容のないものを『なし』と断定しません。", 780, 16, MUTED)
    return s.finish()


def patient_context_detail():
    s = Screen(12, "患者の背景と進捗を、原資料へ戻りながら確認。", "本人向け表示で、取得範囲と変更の根拠を追えます。", 760)
    _panel_lines(s, 192, 225, 420, "患者の記録まとめ", [
        ("👤", "背景", "病名・ADL・生活環境"),
        ("📈", "前回からの変化", "新しい記録と変更箇所"),
        ("🔎", "原資料を検索", "投稿・添付OCRへ戻る")], step=52)
    _panel_lines(s, 650, 225, 360, "進捗と範囲", [
        ("👤", "73%", "処理は未完成でも確認済みの範囲を表示"),
        ("・", "未取得あり", "読めない範囲は残して表示"),
        ("🧾", "既存の要約", "🧾から詳細へ進む")], step=52)
    labels = ("患者さんの全体像", "前回から変わったこと", "訪問前の確認ノート", "連絡・返答の確認", "記録の食い違い")
    for i, label in enumerate(labels):
        row, col = divmod(i, 3)
        x = 192 + col * 250
        y = 470 + row * 58
        s.rect(x, y, 230, 42, "#fff", 8, "#9fd7c7" if i == 0 else "#dce2dd")
        s.text(x + 115, y + 27, label, 15, GREEN if i == 0 else INK, middle=True)
    s.paragraph(192, 615, "表示は本人向けです。進捗は処理の完了ではなく、未取得・未確認は行を残します。", 780, 16, MUTED)
    return s.finish()



def search_results():
    s = Screen(13, "探したい言葉から、原資料へ戻る。",
               "患者と語句を絞った本人向け検索。未取得の範囲は残して示します。", 1000)
    x, y = s.app(private=True)
    s.text(x, y, "山田 花子 — 「残薬」の検索結果", 23, INK, True)
    y += 40
    s.rect(x, y, 500, 42, "#f8faf9", 7, "#a9b5ae")
    s.text(x + 14, y + 28, "残薬", 18, INK)
    s.text(x + 455, y + 28, "×", 18, MUTED)
    s.button(x + 516, y, "検索", 104, True)
    y += 64
    y = s.paragraph(x, y, "表示2件（続きあり）（取得済み原資料・新しい投稿順）", 770, 18)
    s.text(x, y + 2, "MCSで患者ルームを開く", 17, "#1264a3")
    y += 46
    rows = [
        ("1", "10-01 09:40 投稿#701", "看護師",
         "次回訪問時に残薬を確認してください。服薬カレンダーの写真を共有します。"),
        ("2", "09-28 14:20 投稿#697の添付OCR 1ページ", "薬剤師",
         "残薬の確認結果を共有します。アムロジピンは残り3日分です。"),
    ]
    for number, when, who, text in rows:
        s.rect(x - 8, y - 8, 786, 150, "#f8faf9", 8, "#dce2dd")
        s.text(x, y + 18, number, 18, GREEN, True)
        s.text(x + 34, y + 18, when, 16, MUTED)
        s.text(x + 600, y + 18, who, 16, MUTED)
        s.paragraph(x + 34, y + 48, text, 700, 18)
        s.button(x + 34, y + 96, "原資料を開く", 176)
        s.button(x + 224, y + 96, "スレッドへ", 150)
        y += 168
    y = s.paragraph(x, y + 4, "まだ調べていない範囲があります。「続きを検索」で進めます。", 770, 17, MUTED)
    y = s.paragraph(x, y - 2, "この範囲にOCR未完了・確認不能の添付が1件あります。", 770, 17, GREEN)
    y += 8
    s.button(x, y, "続きを検索", 162)
    s.button(x + 176, y, "条件を変える", 177)
    s.button(x + 367, y, "患者情報", 140)
    return s.finish()


def stamp_actions():
    s = Screen(14, "読んだ確認を、対象の投稿へ1回で。",
               "観測済みスタンプと送信操作を分け、取消しも同じ場所から行います。", 980)
    x, y = s.app()
    s.text(x, y, "💬 山田 花子（あおぞら）", 21, INK, True)
    y += 34
    y = s.paragraph(x, y, "10-01〜 · 1投稿 · 📎 2 · @自分宛て", 770, 16, MUTED)
    y = s.rule(x, y, 770)
    y = s.paragraph(x, y, "10-01 09:40 佐藤さん（訪問看護・あおぞら）", 770, 15, MUTED)
    y = s.paragraph(x, y - 2, "残薬の確認を依頼。服薬カレンダーの写真を共有", 770, 18)
    y = s.fold(x, y, 770, 16)
    y = s.rule(x, y, 770)
    s.text(x, y, "観測済み", 15, MUTED, True)
    s.text(x + 92, y, "👀2 田中・佐藤　🙆1 鈴木", 17, GREEN)
    s.text(x + 500, y, "10-01 10:00時点", 15, MUTED)
    y += 34
    s.button(x, y, "スタンプを押す… ▾", 220)
    s.text(x + 238, y + 27, "対象はこのカードの投稿だけ", 15, MUTED)
    y += 64
    labels = ("👀 見ました", "🙆 承知 ✓（取消）", "🙏 感謝", "👍 いいね", "✅ 完了")
    s.rect(x, y, 330, 18 + 39 * len(labels), "#fff", 8, "#aebbb2")
    for i, label in enumerate(labels):
        s.text(x + 18, y + 34 + i * 39, label, 18, GREEN if i == 1 else INK)
    s.parts.append(f'<polygon points="{x + 342},{y + 72} {x + 374},{y + 84} {x + 342},{y + 96}" fill="{GREEN}"/>')
    x2 = x + 392
    s.rect(x2, y, 378, 18 + 39 * len(labels), "#f8fcfb", 8, "#9fd7c7")
    s.text(x2 + 18, y + 34, "送信後の表示（説明図）", 15, MUTED, True)
    s.text(x2 + 18, y + 73, "👀2 田中・佐藤", 17, INK)
    s.text(x2 + 18, y + 112, "🙆2 鈴木・自分 ✓", 17, GREEN, True)
    s.text(x2 + 18, y + 151, "もう一度選ぶと取消", 16, MUTED)
    s.text(x2 + 18, y + 190, "ボタン期限・権限は送信前に再検証", 14, MUTED)
    y += 18 + 39 * len(labels) + 34
    y = s.paragraph(x, y, "スタンプ送信は操作者1人とMCSアカウントを設定したときだけ有効です。"
                    "読取りのスタンプ表示は、送信を設定しない画面にも残ります。", 770, 17, MUTED)
    return s.finish()


SCREENS = {"01-overview": overview, "02-notification": notification,
           "03-actions": menu, "04-task-form": task_form,
           "05-task-preview": task_preview, "06-task-list": task_list,
           "07-patient-summary": patient_summary, "08-urgent-notice": urgent_notice,
           "09-initial-history": initial_history,
           "10-morning-brief": morning_brief, "11-periodic-summary": periodic_summary,
           "12-patient-context-detail": patient_context_detail,
           "13-search-results": search_results, "14-stamp-actions": stamp_actions}


def verify_png(path, svg):
    """Check complete PNG chunks, CRCs and decoded image data before publishing."""
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"invalid PNG: {path.name}")
    offset, compressed, header, ended = 8, [], None, False
    while offset + 12 <= len(data):
        length = struct.unpack(">I", data[offset:offset + 4])[0]
        end = offset + 12 + length
        if end > len(data):
            raise ValueError(f"truncated PNG: {path.name}")
        kind = data[offset + 4:offset + 8]
        chunk = data[offset + 8:end - 4]
        crc = struct.unpack(">I", data[end - 4:end])[0]
        if zlib.crc32(kind + chunk) & 0xffffffff != crc:
            raise ValueError(f"PNG CRC mismatch: {path.name}")
        if kind == b"IHDR":
            if offset != 8 or length != 13:
                raise ValueError(f"invalid PNG header: {path.name}")
            header = struct.unpack(">IIBBBBB", chunk)
        elif kind == b"IDAT":
            compressed.append(chunk)
        elif kind == b"IEND":
            if length or end != len(data):
                raise ValueError(f"invalid PNG end: {path.name}")
            ended = True
            break
        offset = end
    if not ended or header is None or not compressed:
        raise ValueError(f"incomplete PNG: {path.name}")
    width, height, depth, color, compression, filtering, interlace = header
    expected_height = int(int(ET.fromstring(svg).attrib["height"]) * 1.5)
    if (width, height) != (1650, expected_height) or depth != 8 \
            or color not in (2, 6) or (compression, filtering, interlace) != (0, 0, 0):
        raise ValueError(f"unexpected generated PNG format: {path.name}")
    raw_size = height * (1 + width * (3 if color == 2 else 4))
    decoder = zlib.decompressobj()
    raw = decoder.decompress(b"".join(compressed), raw_size + 1)
    if len(raw) != raw_size or not decoder.eof or decoder.unused_data:
        raise ValueError(f"invalid PNG image data: {path.name}")
    stride = 1 + width * (3 if color == 2 else 4)
    if any(raw[offset] > 4 for offset in range(0, raw_size, stride)):
        raise ValueError(f"invalid PNG image data: {path.name}")


def asset_hashes(out=OUT, screens=SCREENS):
    return {name: {ext: hashlib.sha256((out / f"{name}.{ext}").read_bytes()).hexdigest()
                   for ext in ("svg", "png")} for name in screens}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--png", action="store_true", help="also export PNGs with local CJK fonts")
    parser.add_argument("--renderer", choices=("inkscape", "sips"), default="inkscape",
                        help="PNG renderer (sips is available on macOS)")
    args = parser.parse_args()
    if args.check and args.png:
        parser.error("--check and --png cannot be combined")
    if not args.check:
        OUT.mkdir(parents=True, exist_ok=True)
    stale = []
    for name, build in SCREENS.items():
        path = OUT / f"{name}.svg"
        data = build()
        if args.check:
            if not path.is_file() or path.read_text(encoding="utf-8") != data:
                stale.append(path.name)
            continue
        path.write_text(data, encoding="utf-8")
        if args.png:
            temporary = path.with_name(f".{name}.tmp.png")
            try:
                command = (["sips", "-s", "format", "png", "--resampleWidth", "1650",
                            str(path), "--out", str(temporary)] if args.renderer == "sips" else
                           ["inkscape", str(path), "--export-type=png", "--export-width=1650",
                            f"--export-filename={temporary}"])
                subprocess.run(command, check=True, timeout=60, stdout=subprocess.DEVNULL)
                verify_png(temporary, data)
                temporary.replace(path.with_suffix(".png"))
            finally:
                temporary.unlink(missing_ok=True)
    if stale:
        print("stale Slack gallery SVGs: " + ", ".join(stale), file=sys.stderr)
        return 1
    manifest = OUT / "assets.json"
    if args.check or args.png:
        for name, build in SCREENS.items():
            verify_png(OUT / f"{name}.png", build())
        hashes = asset_hashes()
        if args.check:
            if json.loads(manifest.read_text(encoding="utf-8")) != hashes:
                print("Slack SVG/PNG pairs changed; regenerate with --png", file=sys.stderr)
                return 1
        else:
            manifest.write_text(json.dumps(hashes, indent=2) + "\n", encoding="utf-8")
    print(f"{len(SCREENS)} fictional Slack illustrations {'verified' if args.check else 'generated'}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, zlib.error, subprocess.SubprocessError) as exc:
        print(f"Slack gallery: {exc}", file=sys.stderr)
        raise SystemExit(1)

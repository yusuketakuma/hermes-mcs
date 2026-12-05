"""まとめ配信のチャット本文の行の書式（見出し・件数・投稿・注記）を1か所で決め、送り先ごとの表示へ読み分ける。

The summary is frozen as one text in a small line grammar, a subset of
standard Markdown, so the same text reads well everywhere it can land:

- ``## 見出し``                         the title (first line)
- ``💊 **患者名** 時刻　要約``            one post, led by the icon of the place it is reported under
- ``※ 注記`` / ``-# ※ 注記``            the notes (``-# `` is Discord's small text)
- any other line                        a plain line (the counts, which name every icon)

There are no section titles and no blank lines: the icon is the section.
Discord renders the text natively and `hermes send` turns it into Slack
mrkdwn. The direct senders read it back with ``parse`` to draw Slack
Block Kit and LINE WORKS Flex, and use ``plain`` where no markup is drawn.
"""
from __future__ import annotations

import re

from present_discord import literal as literal   # staff text: markup characters become look-alikes

SUBTEXT = "-# "
CONTINUED = "（続き）"
_ENTRY = re.compile(r"(\S+) \*\*(.+?)\*\* ([^　]*)(?:　(.*))?")


def title(text: str) -> str:
    return "## " + text


def entry(icon: str, who: str, when: str, summary: str | None) -> str:
    # the spaces keep the bold recognised where Slack wants a word boundary around it
    return f"{icon} **{who}** {when}" + (f"　{summary}" if summary else "")


def note(text: str, *, subtext: bool = False) -> str:
    return (SUBTEXT if subtext else "") + "※ " + text


def parse(text: str) -> list[tuple]:
    """The lines as ``(kind, ...)``: title, entry (icon, who, when, summary), note, line."""
    rows = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        if line.startswith("## "):
            rows.append(("title", line[3:]))
        elif line.startswith((SUBTEXT, "※")):
            rows.append(("note", line.removeprefix(SUBTEXT)))
        elif found := _ENTRY.fullmatch(line):
            rows.append(("entry", found[1], found[2], found[3], found[4] or ""))
        else:
            rows.append(("line", line))
    return rows


def plain(text: str) -> str:
    """The same lines with no markup, for a notification preview or a plain-text fallback."""
    return "\n".join(f"{row[1]} {row[2]} {row[3]}" + (f"　{row[4]}" if row[4] else "") if row[0] == "entry" else row[1]
                     for row in parse(text))


def chunks(text: str, width: int) -> list[str]:
    """Messages of at most ``width`` characters, cut between lines (inside one only when it alone is
    longer). A later message opens with the title again, marked as continued, so it says which
    summary it belongs to."""
    out, current = [], []
    lines = text.split("\n")
    again = lines[0] + CONTINUED if lines[0].startswith("## ") else None
    for line in lines:
        for piece in [line[i:i + width] for i in range(0, len(line), width)]:
            if current and sum(len(row) + 1 for row in current) + len(piece) > width:
                out.append("\n".join(current))
                current = [again] if again and len(again) + 1 + len(piece) <= width else []
            current.append(piece)
    if current:
        out.append("\n".join(current))
    return out or [text[:width]]

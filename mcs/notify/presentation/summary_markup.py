"""まとめ配信のチャット本文の行の書式（見出し・件数・区分・投稿・注記）を1か所で決め、送り先ごとの表示へ読み分ける。

The summary is frozen as one text in a small line grammar, a subset of
standard Markdown, so the same text reads well everywhere it can land:

- ``## 見出し``                         the title (first line)
- ``**区分（N件）**``                    a section title
- ``• **患者名** （時刻）　要約``          one post
- ``※ 注記`` / ``-# ※ 注記``            a note (``-# `` is Discord's small text)
- any other line                        a plain line (the counts)

Discord renders it natively and `hermes send` turns it into Slack mrkdwn.
The direct senders read it back with ``parse`` to draw Slack Block Kit
and LINE WORKS Flex, and use ``plain`` where no markup is drawn.
"""
from __future__ import annotations

import re

from present_discord import literal as literal   # staff text: markup characters become look-alikes

SUBTEXT = "-# "
_SECTION = re.compile(r"\*\*(.+)\*\*")
_ENTRY = re.compile(r"• \*\*(.+?)\*\* ?(（[^（）]*）)?(?:　(.*))?")
CONTINUED = "（続き）"


def title(text: str) -> str:
    return "## " + text


def section(text: str) -> str:
    return f"**{text}**"


def entry(who: str, when: str, summary: str | None) -> str:
    # the space keeps the bold recognised where Slack wants a word boundary after it
    return f"• **{who}** （{when}）" + (f"　{summary}" if summary else "")


def note(text: str, *, subtext: bool = False) -> str:
    return (SUBTEXT if subtext else "") + "※ " + text


def parse(text: str) -> list[tuple]:
    """The lines as ``(kind, ...)``: title, section, entry (who, when, summary), note, line, gap."""
    rows = []
    for line in text.split("\n"):
        if not line.strip():
            rows.append(("gap",))
        elif line.startswith("## "):
            rows.append(("title", line[3:]))
        elif line.startswith((SUBTEXT, "※")):
            rows.append(("note", line.removeprefix(SUBTEXT)))
        elif found := _SECTION.fullmatch(line):
            rows.append(("section", found[1]))
        elif found := _ENTRY.fullmatch(line):
            rows.append(("entry", found[1], found[2] or "", found[3] or ""))
        else:
            rows.append(("line", line))
    return rows


def plain(text: str) -> str:
    """The same lines with no markup, for a notification preview or a plain-text fallback."""
    out = []
    for row in parse(text):
        kind = row[0]
        out.append("" if kind == "gap" else "■ " + row[1] if kind == "section" else
                   f"・{row[1]}{row[2]}" + (f"　{row[3]}" if row[3] else "") if kind == "entry" else row[1])
    return "\n".join(out)


def chunks(text: str, width: int) -> list[str]:
    """Messages of at most ``width`` characters, cut between lines. No message ends with a bare
    section title, and a section that continues in the next message repeats its title there."""
    out, current, heading = [], [], None

    def trim():
        while current and not current[-1].strip():
            current.pop()

    def close():
        trim()
        carried = current.pop() if len(current) > 1 and _SECTION.fullmatch(current[-1]) else None
        trim()
        if current:
            out.append("\n".join(current))
        current.clear()
        return carried

    for line in text.split("\n"):
        for piece in [line[i:i + width] for i in range(0, len(line), width)] or [""]:
            if current and sum(len(row) + 1 for row in current) + len(piece) > width:
                carried = close()
                if carried:
                    current.append(carried)
                elif heading and _ENTRY.fullmatch(piece):
                    repeat = section(_SECTION.fullmatch(heading)[1] + CONTINUED)
                    if len(repeat) + 1 + len(piece) <= width:
                        current.append(repeat)
            if current or piece.strip():
                current.append(piece)
        if _SECTION.fullmatch(line):
            heading = line
        elif line.strip() and not _ENTRY.fullmatch(line):
            heading = None
    close()
    return out or [text[:width]]

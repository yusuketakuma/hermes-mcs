"""AGENTS.md と CLAUDE.md の共有本体は1行もずれない。

両ファイルは Model contract 節（ハーネス別の最適化）だけが異なり、それより前の
普遍ルールは同一でなければならない。並編集での drift は実害（どちらが正か分からない
指示の併存）なので機械的に検査する。ずれたら片方を正本に直すか、両方を同じ文にそろえる。
"""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _shared_body(name: str) -> str:
    text = (REPO / name).read_text()
    body = text.split("## Model contract")[0]
    return re.sub(r"^# (AGENTS|CLAUDE)\.md", "# ROOT", body, flags=re.M)


def test_agents_claude_shared_body_identical():
    assert _shared_body("AGENTS.md") == _shared_body("CLAUDE.md"), (
        "AGENTS.md と CLAUDE.md の Model contract より前が食い違っている。"
        "普遍ルールは両ファイルで同一に保つこと。"
    )

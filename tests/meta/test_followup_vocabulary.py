"""The shared follow-up vocabulary stays out of forbidden wording in screen and notification source."""
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FORBIDDEN = ("未対応", "見ていない", "放置")


def test_screen_and_notification_sources_avoid_forbidden_followup_terms():
    roots = (REPO / "mcs/views/local_chat", REPO / "mcs/notify")
    files = [path for root in roots for path in root.rglob("*") if path.suffix in {".html", ".js", ".py"}]
    assert files
    for path in files:
        text = path.read_text()
        for word in FORBIDDEN:
            assert word not in text, f"{path.relative_to(REPO)} still uses {word}"


def test_local_screen_acquisition_terms_have_no_parallel_literals():
    for path in (REPO / "mcs/views/local_chat").glob("*.js"):
        for line in path.read_text().splitlines():
            if "acquisitionFallback" in line:
                continue
            for word in ('"未取得"', '"取得失敗"', '"判定中"'):
                assert word not in line, f"{path.name} still carries parallel acquisition label {word}"


def test_python_acquisition_terms_have_no_parallel_literals():
    for path in (REPO / "mcs").rglob("*.py"):
        if path.name == "local_chat_vocabulary.py":
            continue
        text = path.read_text()
        for word in ('"未取得"', '"取得失敗"', '"判定中"'):
            assert word not in text, f"{path} still carries parallel acquisition label {word}"


def _spec_pairs(heading: str) -> dict[str, str]:
    """Parse one vocabulary table of docs/specs/local-chat-vocabulary.md into {key: label}."""
    text = (REPO / "docs/specs/local-chat-vocabulary.md").read_text()
    section = text.split(f"## {heading}", 1)[1].split("\n## ", 1)[0]
    pairs = {}
    for line in section.splitlines():
        cells = [cell.strip() for cell in line.split("|")]
        if len(cells) >= 4 and cells[1].startswith("`") and cells[1].endswith("`"):
            pairs[cells[1].strip("`")] = cells[2]
    return pairs


def test_spec_vocabulary_tables_match_python_constants():
    """docs/specs/local-chat-vocabulary.md と mcs/views/local_chat_vocabulary.py は同じ語を持つ。

    文言を変えるときは文書と Python 定数を同じ PR で変える規則の機械検査。
    """
    from local_chat_vocabulary import ACQUISITION_STATES, FOLLOWUP_KINDS, FOLLOWUP_STATES

    assert _spec_pairs("対応待ちの種類") == FOLLOWUP_KINDS
    assert _spec_pairs("人の確認状態") == FOLLOWUP_STATES
    assert _spec_pairs("取得・判定の状態") == ACQUISITION_STATES

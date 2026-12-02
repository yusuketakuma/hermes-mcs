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

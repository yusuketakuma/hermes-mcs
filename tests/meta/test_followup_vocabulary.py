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


def test_notification_acquisition_terms_have_no_parallel_literals():
    for path in (REPO / "mcs/notify").glob("*.py"):
        text = path.read_text()
        for word in ('"未取得"', '"取得失敗"', '"判定中"'):
            assert word not in text, f"{path.name} still carries parallel acquisition label {word}"


def test_view_layer_acquisition_terms_have_no_parallel_literals():
    for path in (REPO / "mcs/views").glob("*.py"):
        if path.name == "local_chat_vocabulary.py":
            continue
        text = path.read_text()
        for word in ('"未取得"', '"取得失敗"', '"判定中"'):
            assert word not in text, f"{path.name} still carries parallel acquisition label {word}"


def test_python_acquisition_terms_have_no_parallel_literals():
    for path in (REPO / "mcs").rglob("*.py"):
        if path.name == "local_chat_vocabulary.py":
            continue
        text = path.read_text()
        for word in ('"未取得"', '"取得失敗"', '"判定中"'):
            assert word not in text, f"{path} still carries parallel acquisition label {word}"

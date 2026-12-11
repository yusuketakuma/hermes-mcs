"""A journal file compacted away between listdir and open is skipped, not unreadable."""
import json
import os

import notify_journal


def _dirs(tmp_path):
    state = tmp_path / "slack_state"
    state.mkdir()
    return {t + "_state": str(state) for t in notify_journal.SUPPORTED_TRANSPORTS}, state


def test_compacted_journal_file_between_listdir_and_open_is_skipped(tmp_path, monkeypatch):
    dirs, state = _dirs(tmp_path)
    real = state / "journal-live.jsonl"
    real.write_text(json.dumps({"phase": "result", "attempt_id": "a1", "result": "delivered"}) + "\n")
    listed = os.listdir

    def phantom(path):
        names = listed(path)
        if os.path.basename(path) == state.name or str(path) == str(state):
            return names + ["journal-gone.jsonl"]
        return names

    monkeypatch.setattr(os, "listdir", phantom)
    rows, tainted = notify_journal.scan_journals(dirs)
    assert not tainted
    assert rows.get("a1"), rows

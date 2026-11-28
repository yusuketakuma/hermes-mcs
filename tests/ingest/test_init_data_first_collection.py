"""Posts that init_data imports before the first collection are never announced one by one."""
import json
import sys
from contextlib import closing
from datetime import datetime, timezone

import pytest

import init_data
import initial_import_state
import mcs_contract
from ledger import Ledger

NOW = 1_790_000_000
DAY = 86400


def _message(mid, posted, *, unread=True):
    return mcs_contract.Message(
        message_id=mid, project_id=7, parent_id=None, sender_id=1,
        sender_name="synthetic", sender_type="staff", profession="", organization="",
        posted_at=datetime.fromtimestamp(posted, timezone.utc).isoformat(),
        body_html=f"SYNTHETIC-{mid}", body_state="full", is_unread=unread, reply_count=0)


def _patient(messages=()):
    patient = mcs_contract.UnreadPatient(
        project_id=7, project_type="medical", patient_name="synthetic patient",
        disease="d", station_name="s", url="u", messages=list(messages))
    patient.last_activity = NOW - 600
    return patient


class _Adapter:
    """MCS boundary: two unread posts already on the server before the import."""

    def set_deadline(self, _deadline):
        pass

    def list_projects(self):
        return [_patient()]

    def fetch_history(self, pid, since, max_pages=1, start_page=1):
        return mcs_contract.MessageBatch(
            [_message(1, NOW - 3600), _message(2, NOW - 7200)], pages=1, reached=True)


@pytest.fixture
def imported(tmp_path, monkeypatch):
    """Run the real init_data at NOW against a temporary ledger."""
    db = tmp_path / "data" / "ledger.db"
    db.parent.mkdir(mode=0o700)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"notify_max_age_h": 24}))
    monkeypatch.setattr(init_data, "CONF_PATH", str(config))
    monkeypatch.setattr(init_data, "DB", str(db))
    monkeypatch.setattr(init_data, "LOCKFILE", str(tmp_path / "run.lock"))
    monkeypatch.setattr(init_data, "MCSAdapter", lambda **kw: _Adapter())
    monkeypatch.setattr(sys, "argv", ["init_data.py", "--since", "1", "--delay", "0", "--pages", "1"])
    monkeypatch.setattr(init_data.time, "time", lambda: NOW)    # the time module itself
    return db, monkeypatch


def test_first_collection_after_init_data_announces_only_posts_after_the_import(imported, capsys):
    db, monkeypatch = imported
    assert init_data.main() == 0
    capsys.readouterr()
    with closing(Ledger(str(db))) as ledger:
        # The import registered the patient like discovery and queued nothing to send.
        cohort = initial_import_state.load(ledger.db, 7)
        assert cohort is not None and cohort["boundary_ts"] == NOW
        assert ledger.db.execute("SELECT COUNT(*) FROM notify_outbox").fetchone()[0] == 0
        # The first unread collection still reports the imported posts as unread.
        monkeypatch.setattr(init_data.time, "time", lambda: NOW + 600)
        ledger.save_patient(
            _patient([_message(1, NOW - 3600), _message(2, NOW - 7200), _message(3, NOW + 300)]),
            notify={"source": "unread"}, notify_max_age_s=DAY, observation_ts=NOW + 600)
        events = [(row[0], json.loads(row[1]).get("message_ids")) for row in ledger.db.execute(
            "SELECT kind,payload FROM notify_outbox ORDER BY event_id")]
    # Without the registration both imported posts were announced with the new one.
    assert events == [("new_messages", [3])]


def test_init_data_keeps_an_existing_row_without_a_cohort_unchanged(imported, capsys):
    db, _ = imported
    with closing(Ledger(str(db))) as ledger:
        ledger.ensure_patient(7)            # a row stored before initial-history cohorts existed
    assert init_data.main() == 0
    capsys.readouterr()
    with closing(Ledger(str(db))) as ledger:
        assert initial_import_state.load(ledger.db, 7) is None
        assert ledger.job_pending("history", 7) is None

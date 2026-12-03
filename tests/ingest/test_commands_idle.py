"""An idle commands-only run exits before the run lock only when it provably has
nothing to do; anything queued or held keeps the locked pass (synthetic temp ledger)."""
import json
import os
import sys
import time

import pytest

import command_drain
import notify_spool
import run_check
import run_command_modes
from ledger import Ledger

CFG = {}


@pytest.fixture
def idle_state(tmp_path, monkeypatch):
    """A data dir that is idle right after a recovery pass."""
    data = tmp_path / "data"
    data.mkdir()
    (data / "cmd").mkdir()
    notify_spool.ensure_dirs(str(data))
    database = data / "ledger.db"
    monkeypatch.setattr(run_command_modes, "HOME", str(tmp_path))
    monkeypatch.setattr(run_command_modes, "DB", str(database))
    monkeypatch.setattr(run_command_modes, "load_config", lambda path=None: CFG)
    monkeypatch.setattr(command_drain, "CMD_DIR", str(data / "cmd"))
    led = Ledger(str(database))
    with led.db:
        led.db.execute("INSERT INTO notify_recovery_state(singleton,last_run_at) VALUES(1,?)",
                       (time.time(),))
    notify_spool.publish_flags(CFG, str(data))
    # a resident process keeps the ledger open, so its WAL sidecar exists
    assert run_command_modes.commands_idle()
    yield data, database
    led.close()


def test_an_update_window_runs_the_full_pass(idle_state):
    data, _ = idle_state
    (data / run_command_modes.UPDATE_MARKER_NAME).write_text("", encoding="utf-8")
    assert not run_command_modes.commands_idle()


def test_a_ledger_nobody_holds_open_is_not_read(tmp_path, monkeypatch):
    """With no live WAL sidecar the read-only probe would create one, so the locked pass runs."""
    data = tmp_path / "data"
    data.mkdir()
    (data / "cmd").mkdir()
    notify_spool.ensure_dirs(str(data))
    database = data / "ledger.db"
    monkeypatch.setattr(run_command_modes, "HOME", str(tmp_path))
    monkeypatch.setattr(run_command_modes, "DB", str(database))
    monkeypatch.setattr(run_command_modes, "load_config", lambda path=None: CFG)
    monkeypatch.setattr(command_drain, "CMD_DIR", str(data / "cmd"))
    led = Ledger(str(database))
    with led.db:
        led.db.execute("INSERT INTO notify_recovery_state(singleton,last_run_at) VALUES(1,?)",
                       (time.time(),))
    led.close()
    notify_spool.publish_flags(CFG, str(data))
    assert not os.path.exists(str(database) + "-wal")
    assert not run_command_modes.commands_idle()
    assert not os.path.exists(str(database) + "-wal")


@pytest.mark.parametrize("queue", ["cmd", "cmd_int"])
def test_a_queued_command_is_never_skipped(idle_state, queue):
    data, _ = idle_state
    (data / queue / "synthetic-request.json").write_text("{}", encoding="utf-8")
    assert not run_command_modes.commands_idle()


def test_files_that_are_not_commands_do_not_count(idle_state):
    data, _ = idle_state
    (data / "cmd" / "synthetic-request.json.invalid").write_text("{}", encoding="utf-8")
    assert run_command_modes.commands_idle()


def test_recovery_due_runs_the_full_pass(idle_state):
    _, database = idle_state
    led = Ledger(str(database))
    with led.db:
        led.db.execute("UPDATE notify_recovery_state SET last_run_at=last_run_at-? WHERE singleton=1",
                       (notify_spool.RECOVER_INTERVAL_S + 1,))
    led.close()
    assert not run_command_modes.commands_idle()


def test_never_recovered_or_unreadable_ledger_runs_the_full_pass(idle_state):
    _, database = idle_state
    led = Ledger(str(database))
    with led.db:
        led.db.execute("DELETE FROM notify_recovery_state")
    led.close()
    assert not run_command_modes.commands_idle()
    os.unlink(database)
    assert not run_command_modes.commands_idle()


def test_changed_notification_flags_run_the_full_pass(idle_state, monkeypatch):
    """A kill-switch edit is published by the locked pass within seconds, as before."""
    edited = {"notify": {"interactive": "slack"}}
    assert notify_spool._notify_flags(edited, str(idle_state[0])) != notify_spool._notify_flags(
        CFG, str(idle_state[0]))
    monkeypatch.setattr(run_command_modes, "load_config", lambda path=None: edited)
    assert not run_command_modes.commands_idle()


def test_restore_marker_runs_the_full_pass(idle_state):
    data, _ = idle_state
    notify_spool.mark_restored(str(data), backup_path=None, by="manual")
    assert not run_command_modes.commands_idle()


def test_idle_commands_run_takes_no_lock(idle_state, monkeypatch, capsys):
    monkeypatch.setattr(run_check, "_acquire_or_refuse",
                        lambda *a: pytest.fail("an idle commands run must not wait for run.lock"))
    monkeypatch.setattr(sys, "argv", ["run_check", "--commands-only"])
    assert run_check.main() == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "commands": 0, "idle": True}


def test_queued_commands_run_takes_the_lock(idle_state, monkeypatch, capsys):
    data, _ = idle_state
    (data / "cmd_int" / "synthetic-receipt.json").write_text("{}", encoding="utf-8")
    taken = []
    monkeypatch.setattr(run_check, "_acquire_or_refuse", lambda *a: taken.append(a) or None)
    monkeypatch.setattr(sys, "argv", ["run_check", "--commands-only"])
    assert run_check.main() == 3
    assert taken

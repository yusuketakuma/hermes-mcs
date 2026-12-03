"""The run deadline stops work inside a stage, not only at its start. Synthetic temp DB and stubs only."""
from types import SimpleNamespace
import time

import notify_card_maintenance
import notify_cards
import run_check
from run_stage_budget import _run_stage
from notify_testkit import CFG, NOW, _dispatch, _intent, _seed_thread, led

__all__ = ["led"]

_SLOW_SQL = ("WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n) "
             "SELECT sum(x) FROM n")


def _three_cards(led):
    for pid, root in ((1, 100), (2, 300), (3, 500)):
        _seed_thread(led, pid=pid, root=root, mids=(root, root + 1))
        _dispatch(led, _intent(led, pid=pid, payload={"message_ids": [root, root + 1]}))
    led.db.execute("UPDATE notification_cards SET updated_at=? WHERE card_id=?", (NOW - 300, 1))
    led.db.execute("UPDATE notification_cards SET updated_at=? WHERE card_id=?", (NOW - 200, 2))
    led.db.execute("UPDATE notification_cards SET updated_at=? WHERE card_id=?", (NOW - 100, 3))
    led.db.commit()


def test_card_sweep_stops_at_the_deadline_and_resumes_next_run(led, monkeypatch):
    _three_cards(led)
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    real = notify_cards.issue_render
    seen = []

    def slow_render(db, card_id, *args, **kwargs):
        seen.append(card_id)
        clock[0] += 6                       # each card render takes 6 s of the run
        return real(db, card_id, *args, **kwargs)

    for module in (notify_cards, notify_card_maintenance):
        monkeypatch.setattr(module, "issue_render", slow_render)
    result = {"errors": []}
    run_check._deliver(led, SimpleNamespace(no_notify=True), CFG, result, deadline=1010.0)

    assert seen == [1, 2]                   # the third card is never started past the deadline
    assert result["card_sweep"]["deferred"] == 1
    assert "card_sweep" in result["deferred_stages"]
    assert any(e.startswith("deadline_deferred:") and "card_sweep" in e for e in result["errors"])
    assert not led.db.in_transaction
    left = led.db.execute("SELECT updated_at FROM notification_cards WHERE card_id=3").fetchone()[0]
    assert left == NOW - 100                # its place in the rotation is kept

    seen.clear()
    clock[0] = 2000.0
    later = {"errors": []}
    run_check._deliver(led, SimpleNamespace(no_notify=True), CFG, later, deadline=3000.0)
    assert seen[0] == 3                     # the next run starts with the card left over
    assert "deferred" not in later["card_sweep"]
    assert "deferred_stages" not in later


def test_stage_sql_past_the_deadline_is_interrupted_and_deferred(led):
    def slow_reminders(ledger, cfg):
        with ledger.db:
            ledger.db.execute("BEGIN IMMEDIATE")
            ledger.db.execute("INSERT INTO runs(started_at,status,kind) VALUES(1,'running','tick')")
            ledger.db.execute(_SLOW_SQL).fetchone()

    result = {"errors": []}
    before = led.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    started = time.monotonic()
    assert _run_stage(result, "task_reminders", time.monotonic() + 0.05, slow_reminders,
                      led, CFG, stop_sql=led.db) is None
    assert time.monotonic() - started < 5
    assert result["deferred_stages"] == ["task_reminders"]
    assert result["errors"] == ["deadline_deferred:task_reminders"]
    assert not led.db.in_transaction
    assert led.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == before   # rolled back
    # the expired deadline no longer stops later statements on the connection
    assert led.db.execute("WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL "
                          "SELECT x+1 FROM n WHERE x<100000) SELECT max(x) FROM n").fetchone()[0] == 100000


def test_deliver_defers_slow_task_reminders_sql(led, monkeypatch):
    def slow_reminders(ledger, cfg):
        ledger.db.execute(_SLOW_SQL).fetchone()

    monkeypatch.setattr(notify_card_maintenance, "task_reminders", slow_reminders)
    monkeypatch.setattr(run_check, "_flush_notifications", lambda *a, **k: {})
    result = {"errors": []}
    started = time.monotonic()
    run_check._deliver(led, SimpleNamespace(no_notify=False), CFG, result,
                       deadline=time.monotonic() + 0.2)
    assert time.monotonic() - started < 5
    assert result["deferred_stages"][0] == "task_reminders"
    assert not any(e.startswith("task_reminders:") for e in result["errors"])
    assert not led.db.in_transaction

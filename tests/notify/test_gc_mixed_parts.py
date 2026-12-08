"""A mixed incomplete plan still needs its worker spec while any part remains pending or unknown."""
from pathlib import Path

import notify_card_maintenance
import notify_spool
from notify_testkit import CFG, NOW, _begin, _dispatch, _intent, _latest_render, _receipt, _seed_thread
from notify_testkit import _part_receipt, led as led

import pytest

pytestmark = pytest.mark.usefixtures("v1_thread_bodies")



def test_incomplete_render_keeps_spec_until_all_uncertain_parts_settle(led):
    _seed_thread(led)
    _dispatch(led, _intent(led))
    render = _latest_render(led)
    assert _begin(led, render)["granted"]
    _receipt(led, render, f"{1:016x}")
    body = led.db.execute("SELECT part_id FROM notification_render_parts WHERE delivery_id=? "
                          "AND kind='body_part' ORDER BY idx LIMIT 1", (render["delivery_id"],)).fetchone()[0]
    _part_receipt(led, render, body, result="unknown", remote_id=None)
    assert led.db.execute("SELECT parts_state FROM notification_renders WHERE delivery_id=?",
                          (render["delivery_id"],)).fetchone()[0] == "incomplete"
    spec = Path(notify_spool.notify_dirs(notify_spool.data_root(led))["discord_render"]) / (
        render["delivery_id"] + ".json")
    assert spec.is_file()
    assert notify_card_maintenance.gc(led, CFG, now=NOW + 1)["spec_files"] == 0
    assert spec.is_file()
    assert notify_spool.recover(led, CFG, {})["republished"] == 0
    sealed = spec.read_bytes()
    spec.unlink()  # simulate a spec removed by an older GC
    with led.db:   # the cadence interval passing between the two recoveries
        led.db.execute("UPDATE notify_recovery_state SET last_run_at=last_run_at-? "
                       "WHERE singleton=1", (notify_spool.RECOVER_INTERVAL_S + 1,))
    assert notify_spool.recover(led, CFG, {})["republished"] == 1
    assert spec.read_bytes() == sealed
    pending = led.db.execute("SELECT part_id FROM notification_render_parts WHERE delivery_id=? "
                             "AND state='pending' ORDER BY idx", (render["delivery_id"],)).fetchall()
    assert pending
    for row in pending:
        assert _part_receipt(led, render, row[0])["applied"]
    assert notify_card_maintenance.gc(led, CFG, now=NOW + 2)["spec_files"] == 0
    assert spec.read_bytes() == sealed
    current = _latest_render(led)
    assert current["spec_json"] == render["spec_json"]
    assert current["payload_hash"] == render["payload_hash"]
    assert _part_receipt(led, render, body)["applied"]
    assert notify_card_maintenance.gc(led, CFG, now=NOW + 3)["spec_files"] == 1
    assert not spec.exists()


def test_held_part_keeps_spec_for_resume(led):
    _seed_thread(led)
    _dispatch(led, _intent(led))
    render = _latest_render(led)
    assert _begin(led, render)["granted"]
    _receipt(led, render, f"{1:016x}")
    body = led.db.execute("SELECT part_id FROM notification_render_parts WHERE delivery_id=? "
                          "AND kind='body_part' ORDER BY idx LIMIT 1", (render["delivery_id"],)).fetchone()[0]
    with led.db:
        led.db.execute("UPDATE notification_renders SET state='delivered' WHERE delivery_id=?",
                       (render["delivery_id"],))
        led.db.execute("UPDATE notification_render_parts SET state='held',error_code='channel_external_shared' "
                       "WHERE delivery_id=? AND part_id=?", (render["delivery_id"], body))
    spec = Path(notify_spool.notify_dirs(notify_spool.data_root(led))["discord_render"]) / (
        render["delivery_id"] + ".json")
    assert spec.is_file()
    assert notify_card_maintenance.gc(led, CFG, now=NOW + 1)["spec_files"] == 0
    assert spec.is_file()

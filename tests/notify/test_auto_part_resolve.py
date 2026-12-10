"""Writer-side settlement of Slack caption pre-send refusals, with synthetic journals."""
import json
from pathlib import Path

import pytest

import notify_auto_verify
import notify_recovery
import notify_spool
from notify_testkit import NOW, _latest_render, led as led
from test_card_part_resolve import preflight_recovery, recovery_state

pytestmark = pytest.mark.usefixtures("v1_thread_bodies")

__all__ = ["led"]


def _idle(counts, *, held_back=0):
    """No hold was settled or rejected; held_back says a journal stopped a pass with candidates."""
    return counts == {"part_resolved": 0, "part_rejected": 0, "probe_sealed": 0,
                      "probe_rejected": 0, "held_back": held_back}


def _auto_receipts(led):
    return [json.loads(raw) for (raw,) in led.db.execute(
        "SELECT receipt_json FROM command_receipts WHERE json_extract(receipt_json,'$.kind')=?",
        (notify_auto_verify.PART_KIND,))]


def test_tried_targets_use_the_deterministic_key_before_the_receipt_scan(led, monkeypatch):
    card_id, targets = 991177, [["part", "remote"]]
    notify_auto_verify._record(led.db, notify_auto_verify.PART_KIND, card_id, targets, NOW,
                               {"outcome": "applied"})
    calls = []
    scan = notify_auto_verify._tried_targets_by_kind

    def counted(*args):
        calls.append(1)
        return scan(*args)
    monkeypatch.setattr(notify_auto_verify, "_tried_targets_by_kind", counted)
    cache = {}
    assert notify_auto_verify._tried_covers(led.db, notify_auto_verify.PART_KIND, card_id, targets, cache)
    assert calls == []
    widened = sorted([*targets, ["related", "remote2"]])
    assert notify_auto_verify._tried_covers(led.db, notify_auto_verify.PART_KIND, card_id, widened, cache)
    assert notify_auto_verify._tried_covers(led.db, notify_auto_verify.PART_KIND, card_id, widened, cache)
    assert calls == [1]
    assert not notify_auto_verify._tried_covers(
        led.db, notify_auto_verify.PART_KIND, card_id + 1, widened, cache)
    assert calls == [1]


@pytest.mark.parametrize("error", ["edit_target_unverified", "edit_history_unverified"])
def test_proven_refusal_is_settled_once_and_replanned_from_current_content(led, monkeypatch, error):
    from slack_testkit import SLACK
    req, _original, target, _path, _ = preflight_recovery(led, monkeypatch, error=error, sibling=True)
    counts = notify_auto_verify.run(led, SLACK, NOW + 2)
    assert counts == {"part_resolved": 1, "part_rejected": 0, "probe_sealed": 0, "probe_rejected": 0, "held_back": 0}
    settled = led.db.execute("SELECT state FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
                             (req["delivery_id"], req["part_id"])).fetchone()
    assert settled["state"] == "not_sent"
    latest = _latest_render(led)
    spec = json.loads(latest["spec_json"])
    part = next(p for p in spec["parts"]["manifest"] if p["part_id"] == target["part_id"])
    assert part["edit_only"] is True and part["prior_remote_id"] == target["prior_remote_id"]
    assert part["caption"] == "synthetic current description"
    published = Path(notify_spool.notify_dirs(notify_spool.data_root(led))["slack_render"])
    assert (published / (latest["delivery_id"] + ".json")).exists()
    receipt, = _auto_receipts(led)
    assert receipt["outcome"] == "applied" and receipt["actor"] == notify_auto_verify.ACTOR
    assert receipt["replacement_delivery_id"] == latest["delivery_id"]
    assert receipt["targets"] == [[target["part_id"], target["prior_remote_id"]]]
    before = recovery_state(led)
    assert not any(notify_auto_verify.run(led, SLACK, NOW + 3).values())
    assert recovery_state(led) == before


def test_unproven_refusal_is_tried_once_then_left_to_the_human_command(led, monkeypatch):
    from slack_testkit import SLACK
    req, _original, _target, path, rows = preflight_recovery(led, monkeypatch)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows[:2]))  # receipt line missing
    before = recovery_state(led)
    counts = notify_auto_verify.run(led, SLACK, NOW + 2)
    assert counts["part_rejected"] == 1 and counts["part_resolved"] == 0
    assert recovery_state(led) == before
    receipt, = _auto_receipts(led)
    assert receipt["outcome"] == "rejected" and receipt["error"] == "local_preflight_unproven"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert _idle(notify_auto_verify.run(led, SLACK, NOW + 3))
    assert recovery_state(led) == before
    # the human path is unchanged and still settles the part
    assert notify_recovery.apply_card_part_resolve(led, req, SLACK, NOW + 4)["outcome"] == "applied"


def test_restore_hold_or_unreadable_journal_leaves_everything_untouched(led, monkeypatch):
    from slack_testkit import SLACK
    preflight_recovery(led, monkeypatch)
    before = recovery_state(led)
    with monkeypatch.context() as patch:
        patch.setattr(notify_spool, "restore_pending", lambda root: {"synthetic": True})
        assert _idle(notify_auto_verify.run(led, SLACK, NOW + 2))
    with monkeypatch.context() as patch:
        def unreadable(dirs, **_):
            raise OSError("synthetic")
        patch.setattr(notify_auto_verify.notify_journal, "scan_journals", unreadable)
        assert _idle(notify_auto_verify.run(led, SLACK, NOW + 2), held_back=1)
    assert recovery_state(led) == before and not _auto_receipts(led)
    assert notify_auto_verify.run(led, SLACK, NOW + 3)["part_resolved"] == 1


def test_other_transports_and_reasons_are_never_auto_settled(led, monkeypatch):
    from slack_testkit import SLACK
    req, *_ = preflight_recovery(led, monkeypatch)
    with led.db:
        led.db.execute("UPDATE notification_render_parts SET error_code='worker_crash' "
                       "WHERE delivery_id=? AND part_id=?", (req["delivery_id"], req["part_id"]))
    before = recovery_state(led)
    assert not any(notify_auto_verify.run(led, SLACK, NOW + 2).values())
    assert recovery_state(led) == before and not _auto_receipts(led)


def test_shared_auto_recovery_switch_disables_the_writer_pass(led, monkeypatch):
    from slack_testkit import SLACK
    preflight_recovery(led, monkeypatch)
    before = recovery_state(led)
    off = {**SLACK, "auto_recovery": {"enabled": False}}
    assert not any(notify_auto_verify.run(led, off, NOW + 2).values())
    assert recovery_state(led) == before and not _auto_receipts(led)


def test_auto_settled_part_is_a_valid_negative_resolution_for_tracking_ack(led, monkeypatch):
    import notify_tracking_ack
    from notify_scope import render_row
    from slack_testkit import SLACK
    req, *_ = preflight_recovery(led, monkeypatch)
    assert notify_auto_verify.run(led, SLACK, NOW + 2)["part_resolved"] == 1
    render = render_row(led.db, req["delivery_id"])
    part = led.db.execute("SELECT * FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
                          (req["delivery_id"], req["part_id"])).fetchone()
    witness = notify_tracking_ack._negative_resolution(led.db, render, part, None)
    assert witness is not None and witness[2]["kind"] == notify_auto_verify.PART_KIND
    # a tampered stored receipt is never a witness
    with led.db:
        led.db.execute("UPDATE command_receipts SET receipt_json=replace(receipt_json,'not_sent','delivered') "
                       "WHERE command_id=?", (witness[0],))
    assert notify_tracking_ack._negative_resolution(led.db, render, part, None) is None


def test_torn_journal_anywhere_spends_no_attempt(led, monkeypatch):
    from slack_testkit import SLACK
    _req, _original, _target, path, rows = preflight_recovery(led, monkeypatch)
    torn = path.with_name("journal-torn.jsonl")
    torn.write_text('{"v": 1, "truncat')
    before = recovery_state(led)
    assert _idle(notify_auto_verify.run(led, SLACK, NOW + 2), held_back=1)
    assert recovery_state(led) == before and not _auto_receipts(led)
    torn.unlink()
    assert notify_auto_verify.run(led, SLACK, NOW + 3)["part_resolved"] == 1


def test_cards_of_a_previous_destination_never_take_a_slot_or_a_receipt(led, monkeypatch):
    from slack_testkit import SLACK
    preflight_recovery(led, monkeypatch)
    with led.db:
        led.db.execute("UPDATE notification_cards SET channel_id='C_PREVIOUS'")
    before = recovery_state(led)
    assert not any(notify_auto_verify.run(led, SLACK, NOW + 2).values())
    assert recovery_state(led) == before and not _auto_receipts(led)


def test_malformed_plans_element_cannot_abort_the_receipt_lookup(led, monkeypatch):
    import notify_tracking_ack
    from notify_scope import render_row
    from slack_testkit import SLACK
    req, *_ = preflight_recovery(led, monkeypatch)
    assert notify_auto_verify.run(led, SLACK, NOW + 2)["part_resolved"] == 1
    render = render_row(led.db, req["delivery_id"])
    part = led.db.execute("SELECT * FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
                          (req["delivery_id"], req["part_id"])).fetchone()
    with led.db:
        led.db.execute("INSERT INTO command_receipts(command_id,payload_hash,outcome,receipt_json,processed_at) "
                       "VALUES('x','h','applied',?,1)",
                       ('{"kind":"ops.card_part_resolve","plans":[1,"a",null]}',))
    assert notify_tracking_ack._negative_resolution(led.db, render, part, None) is not None

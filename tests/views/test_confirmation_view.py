"""Synthetic per-message confirmation read: every source, withdrawal timing and unknown acquisition."""
import json

import confirmation_view
import notify_render
from self_identity import record_station_staff
from notify_testkit import NOW, _msg, _patient, led

__all__ = ["led"]


def _card(store, mid=100, shown=(100,), at=NOW):
    store.db.execute(
        """INSERT INTO notification_cards(card_key,kind,project_id,root_message_id,anchor_key,
                                          profile,application_id,guild_id,channel_id,created_at,updated_at)
           VALUES('card-test','thread',1,?, 'anchor','profile','app','guild','channel',?,?)""",
        (mid, at, at))
    card_id = store.db.execute("SELECT card_id FROM notification_cards WHERE card_key='card-test'").fetchone()[0]
    store.db.execute(
        """INSERT INTO notification_view_manifests(card_id,render_rev,source_generation,presentation_generation,
                                                    digest,shown,invalidated,created_at)
           VALUES(?,1,1,1,0,?,0,?)""", (card_id, json.dumps(list(shown)), at))
    manifest_id = store.db.execute("SELECT manifest_id FROM notification_view_manifests WHERE card_id=?",
                                   (card_id,)).fetchone()[0]
    card = dict(store.db.execute("SELECT * FROM notification_cards WHERE card_id=?", (card_id,)).fetchone())
    store.db.execute("UPDATE notification_cards SET source_fp=? WHERE card_id=?",
                     (notify_render.source_fingerprint(store.db, card), card_id))
    store.db.commit()
    return card_id, manifest_id


def test_confirmation_read_collects_all_sources_and_applies_withdrawal_times(led):
    _patient(led)
    _msg(led, 100, ts=NOW - 100)
    _msg(led, 101, parent=100, ts=NOW - 10)
    led.db.execute("UPDATE messages SET sender_id=8 WHERE message_id IN (100,101)")
    record_station_staff(led.db, [{"staff_id": 7, "is_self": False}, {"staff_id": 8, "is_self": True}])
    card_id, manifest_id = _card(led)

    led.db.execute(
        """INSERT INTO notification_acknowledgements(card_id,manifest_id,actor,command_id,receipt_ref,created_at,withdrawn_at)
           VALUES(?,?,?,?,?,?,?)""",
        (card_id, manifest_id, "slack:team:user", "cmd-ack", "cmd-ack", NOW - 20, NOW + 20))
    led.db.execute(
        """INSERT INTO notification_triage(card_id,owner,state,revision,last_actor,updated_at)
           VALUES(?,'slack:team:owner','assigned',1,'slack:team:owner',?)""",
        (card_id, NOW - 30))
    led.db.execute(
        """INSERT INTO message_reaction_actors(message_id,actor_id,reaction_type,profession,observed_at,actor_name,organization,removed_at)
           VALUES(100,7,'done','薬剤師',?, '合成 薬剤師','自事業所',?)""",
        (NOW - 15, NOW + 30))
    led.db.execute(
        """INSERT INTO message_reaction_actors(message_id,actor_id,reaction_type,profession,observed_at,actor_name,organization,removed_at)
           VALUES(100,9,'done','医師',?, '他機関 医師','他事業所',NULL)""", (NOW - 14,))
    led.db.execute(
        """INSERT INTO message_reaction_actor_fetch(message_id,complete_at,checked_at,last_error)
           VALUES(100,?,?,NULL)""", (NOW, NOW))
    led.db.execute(
        """INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at)
           VALUES('signal_v1',1,100,?, 'human',?,?)""",
        (json.dumps({"state": "dismissed", "dismissed_by": "slack:team:user", "dismissed_at": NOW - 5}),
         json.dumps({"key": "signal-key", "type": "med_followup"}), NOW - 5))
    led.db.commit()

    found = confirmation_view.confirmations(led.db, [100], as_of=NOW)[100]
    sources = {row["source"] for row in found}
    assert {"card_ack", "card_assign", "mcs_stamp", "mcs_reply", "outside"} <= sources
    assert sum(row["source"] == "mcs_stamp" for row in found) == 1

    later = confirmation_view.confirmations(led.db, [100], as_of=NOW + 40)[100]
    assert "card_ack" not in {row["source"] for row in later}
    assert "mcs_stamp" not in {row["source"] for row in later}
    assert "mcs_reply" in {row["source"] for row in later}


def test_confirmation_states_separate_unfetched_from_absent_records(led):
    _patient(led)
    _msg(led, 200, ts=NOW - 100)
    _msg(led, 201, ts=NOW - 100)
    led.db.execute(
        "INSERT INTO message_reaction_actor_fetch(message_id,complete_at,checked_at,last_error) VALUES(200,?,?,NULL)",
        (NOW, NOW))
    led.db.commit()
    states = confirmation_view.confirmation_states(led.db, [200, 201], as_of=NOW)
    assert states[200]["confirmations"] == [] and states[200]["indeterminate"] is False
    assert states[201]["confirmations"] == [] and states[201]["indeterminate"] is True
    assert states[201]["stamp_observation"] == "not_fetched"

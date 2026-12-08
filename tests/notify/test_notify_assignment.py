"""Assignment routing fans patient posts out to the care-team assignee's route (#546)."""
import json

import pytest

import mcs_config
import notify_actions
import notify_cards
import notify_homecare
from notify_testkit import CFG, NOW, ORIGIN, _dispatch, _intent, _seed_thread, led

__all__ = ["led"]


def assign_cfg(shared="keep"):
    return {"notify": {**CFG["notify"],
            "routes": [{"route_id": "assignee1", "transport": "discord", "profile": "mcs",
                        "application_id": "app1", "guild_id": "g1", "channel_id": "ch-assignee"}],
            "assignment": {"enabled": True, "shared": shared,
                           "routes": {"discord:U100": "assignee1"}}},
            "signals": dict(CFG["signals"]),
            "notify_target": "discord:ch1"}


def homecare(tmp_path, monkeypatch, *, assigned=True):
    import homecare_catalog
    import homecare_records
    import homecare_store
    registry = homecare_catalog.registry(["pharmacy"])
    hc = homecare_store.connect(tmp_path / "homecare.db", registry.modules)
    me = homecare_records.create(hc, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                                 actor=None, registry=registry)
    patient = homecare_records.create(hc, "patient", {"name": "合成 患者", "phone": "000-0000-0000"},
                                      actor=me["staff_id"], registry=registry)
    with hc:
        hc.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,actor_staff_id,at) VALUES(?,?,?,?,?)",
                   (patient["patient_id"], 1, "link", me["staff_id"], NOW))
        if assigned:
            hc.execute("INSERT INTO care_team(patient_id,staff_id,role,started_at,started_by) VALUES(?,?,?,?,?)",
                       (patient["patient_id"], me["staff_id"], "pharmacy.pharmacist", NOW, me["staff_id"]))
            hc.execute("INSERT INTO staff_identities(staff_id,kind,external_id,verified_by,verified_at) VALUES(?,?,?,?,?)",
                       (me["staff_id"], "discord_user", "U100", me["staff_id"], NOW))
    monkeypatch.setattr(notify_homecare, "open_readonly",
                        lambda: (homecare_store.connect_readonly(tmp_path / "homecare.db"), "ok"))
    return hc


def cards(led):
    return [dict(row) for row in led.db.execute(
        "SELECT * FROM notification_cards ORDER BY card_id")]


def test_validation_rejects_bad_assignment_settings():
    assert any("assignment.enabled" in e for e in mcs_config.validate_notify({"assignment": {"enabled": "yes"}}))
    assert any("assignment.shared" in e for e in mcs_config.validate_notify({"assignment": {"shared": "drop"}}))
    assert any("使えない項目" in e for e in mcs_config.validate_notify({"assignment": {"bogus": 1}}))
    bad = {"routes": [], "assignment": {"routes": {"U100": "assignee1"}}}
    assert any("利用者ID" in e for e in mcs_config.validate_notify(bad))
    bad = {"routes": [], "assignment": {"routes": {"discord:U100": "missing"}}}
    assert any("経路名" in e for e in mcs_config.validate_notify(bad))
    good = {"routes": [{"route_id": "assignee1", "transport": "discord", "profile": "mcs",
                        "application_id": "app1", "guild_id": "g1", "channel_id": "c"}],
            "assignment": {"enabled": True, "shared": "replace", "routes": {"discord:U100": "assignee1"}}}
    assert not mcs_config.validate_notify(good)


def test_assigned_patient_reaches_assignee_and_shared_routes(led, tmp_path, monkeypatch):
    _seed_thread(led)
    hc = homecare(tmp_path, monkeypatch)
    ev = _intent(led, payload={"message_ids": [100]})
    outcome = _dispatch(led, ev, cfg=assign_cfg(), now=NOW)
    assert outcome["dispatched"] is True and outcome["cards"] == 2
    assert sorted(card["channel_id"] for card in cards(led)) == ["ch-assignee", "ch1"]
    hc.close()


def test_never_assigned_patient_is_every_pharmacists_by_default(led, tmp_path, monkeypatch):
    """The office default: a patient with no care-team rows at all is every pharmacist's patient."""
    _seed_thread(led)
    hc = homecare(tmp_path, monkeypatch, assigned=False)
    with hc:
        hc.execute("INSERT INTO staff_identities(staff_id,kind,external_id,verified_by,verified_at) VALUES(?,?,?,?,?)",
                   (1, "discord_user", "U100", 1, NOW))
    ev = _intent(led, payload={"message_ids": [100]})
    outcome = _dispatch(led, ev, cfg=assign_cfg(), now=NOW)
    assert outcome["dispatched"] is True and outcome["cards"] == 2
    assert sorted(card["channel_id"] for card in cards(led)) == ["ch-assignee", "ch1"]
    hc.close()


def test_deliberately_unassigned_patient_uses_the_default_route_only(led, tmp_path, monkeypatch):
    _seed_thread(led)
    hc = homecare(tmp_path, monkeypatch, assigned=False)
    with hc:
        hc.execute("INSERT INTO care_team(patient_id,staff_id,role,started_at,started_by,ended_at,ended_by) VALUES(?,?,?,?,?,?,?)",
                   (1, 1, "pharmacy.pharmacist", NOW - 100, 1, NOW - 50, 1))
    ev = _intent(led, payload={"message_ids": [100]})
    outcome = _dispatch(led, ev, cfg=assign_cfg(), now=NOW)
    assert outcome["dispatched"] is True and outcome["cards"] == 1
    assert [card["channel_id"] for card in cards(led)] == ["ch1"]
    hc.close()


def test_replace_mode_sends_routine_posts_only_to_the_assignee(led, tmp_path, monkeypatch):
    from test_notify_batch import routine
    _seed_thread(led)
    routine(led, 100, 101)
    hc = homecare(tmp_path, monkeypatch)
    ev = _intent(led, payload={"message_ids": [100]})
    outcome = _dispatch(led, ev, cfg=assign_cfg(shared="replace"), now=NOW)
    assert outcome["dispatched"] is True and outcome["cards"] == 1
    assert [card["channel_id"] for card in cards(led)] == ["ch-assignee"]
    hc.close()


def test_always_pass_posts_keep_the_shared_copy_even_in_replace_mode(led, tmp_path, monkeypatch):
    _seed_thread(led)  # no urgency artifact: fail-open counts as always-pass
    hc = homecare(tmp_path, monkeypatch)
    ev = _intent(led, payload={"message_ids": [100]})
    outcome = _dispatch(led, ev, cfg=assign_cfg(shared="replace"), now=NOW)
    assert outcome["dispatched"] is True and outcome["cards"] == 2
    assert sorted(card["channel_id"] for card in cards(led)) == ["ch-assignee", "ch1"]
    hc.close()


def test_assignment_disabled_keeps_single_default_delivery(led, tmp_path, monkeypatch):
    _seed_thread(led)
    hc = homecare(tmp_path, monkeypatch)
    cfg = assign_cfg()
    del cfg["notify"]["assignment"]
    ev = _intent(led, payload={"message_ids": [100]})
    outcome = _dispatch(led, ev, cfg=cfg, now=NOW)
    assert outcome["dispatched"] is True and outcome["cards"] == 1
    hc.close()


def test_cards_record_their_route_and_default_copy_keeps_legacy_key(led, tmp_path, monkeypatch):
    _seed_thread(led)
    hc = homecare(tmp_path, monkeypatch)
    ev = _intent(led, payload={"message_ids": [100]})
    assert _dispatch(led, ev, cfg=assign_cfg(), now=NOW)["dispatched"] is True
    by_channel = {card["channel_id"]: card for card in cards(led)}
    assert by_channel["ch-assignee"]["route_id"] == "assignee1"
    assert by_channel["ch1"]["route_id"] == "default"
    # discord legacy keys carry no scope hash, so pre-assignment threads survive
    assert "|discord|" not in by_channel["ch1"]["card_key"]
    assert "|discord|" in by_channel["ch-assignee"]["card_key"]
    hc.close()


def test_enabling_assignment_does_not_split_the_existing_shared_thread(led, tmp_path, monkeypatch):
    _seed_thread(led)
    first = _intent(led, payload={"message_ids": [100]})
    assert _dispatch(led, first, cfg=CFG, now=NOW)["dispatched"] is True
    shared_before = cards(led)[0]["card_id"]
    hc = homecare(tmp_path, monkeypatch)
    from notify_testkit import _msg
    _msg(led, 102, pid=1, parent=100)
    second = _intent(led, payload={"message_ids": [102]})
    assert _dispatch(led, second, cfg=assign_cfg(), now=NOW + 1)["dispatched"] is True
    shared_after = [card for card in cards(led) if card["channel_id"] == "ch1"]
    assert len(shared_after) == 1 and shared_after[0]["card_id"] == shared_before
    hc.close()


def test_validation_tolerates_non_string_route_entries():
    bad = {"routes": [{"route_id": ["x"], "transport": "discord"}],
           "assignment": {"routes": {"discord:U100": "assignee1"}}}
    errors = mcs_config.validate_notify(bad)
    assert isinstance(errors, list)


def test_route_rename_with_same_destination_rebinds_the_existing_card(led, tmp_path, monkeypatch):
    _seed_thread(led)
    hc = homecare(tmp_path, monkeypatch)
    first = _intent(led, payload={"message_ids": [100]})
    assert _dispatch(led, first, cfg=assign_cfg(), now=NOW)["dispatched"] is True
    assignee_card = [card for card in cards(led) if card["channel_id"] == "ch-assignee"][0]
    assert assignee_card["route_id"] == "assignee1"
    renamed = assign_cfg()
    renamed["notify"]["routes"] = [{"route_id": "assignee2", "transport": "discord", "profile": "mcs",
                                    "application_id": "app1", "guild_id": "g1", "channel_id": "ch-assignee"}]
    renamed["notify"]["assignment"]["routes"] = {"discord:U100": "assignee2"}
    from notify_testkit import _msg
    _msg(led, 102, pid=1, parent=100)
    second = _intent(led, payload={"message_ids": [102]})
    assert _dispatch(led, second, cfg=renamed, now=NOW + 1)["dispatched"] is True
    after = [card for card in cards(led) if card["channel_id"] == "ch-assignee"]
    assert len(after) == 1 and after[0]["card_id"] == assignee_card["card_id"]
    assert after[0]["route_id"] == "assignee2"
    hc.close()


def test_text_fallback_guard_blocks_replace_mode_assignee_leak(led, tmp_path, monkeypatch):
    import json as jsonlib
    import notify_flush
    _seed_thread(led)
    hc = homecare(tmp_path, monkeypatch)
    payload = jsonlib.dumps({"message_id": 100})
    ev = {"kind": "attachment_followup", "project_id": 1, "payload": payload}
    assert notify_flush._text_fallback_in_audience(assign_cfg(shared="keep"), ev, led.db) is True
    # 未判定はfail-openでalways-pass扱いとなり、共有はaudience内なので代替送信を許す
    assert notify_flush._text_fallback_in_audience(assign_cfg(shared="replace"), ev, led.db) is True
    assert notify_flush._text_fallback_in_audience(assign_cfg(shared="replace"),
                                                   {**ev, "project_id": 999}, led.db) is True
    hc.close()


def test_text_fallback_guard_holds_routine_posts_in_replace_mode(led, tmp_path, monkeypatch):
    import json as jsonlib
    import notify_flush
    from test_notify_batch import routine
    _seed_thread(led)
    routine(led, 100)
    hc = homecare(tmp_path, monkeypatch)
    ev = {"kind": "attachment_followup", "project_id": 1, "payload": jsonlib.dumps({"message_id": 100})}
    assert notify_flush._text_fallback_in_audience(assign_cfg(shared="replace"), ev, led.db) is False
    hc.close()

def duty_homecare(tmp_path, monkeypatch, *, start_min, end_min):
    """An unassigned patient, with one staff member on duty for the given window."""
    import homecare_catalog
    import homecare_records
    import homecare_store
    registry = homecare_catalog.registry(["pharmacy"])
    hc = homecare_store.connect(tmp_path / "homecare.db", registry.modules)
    me = homecare_records.create(hc, "staff", {"name": "合成 当番", "qualifications": ["pharmacy.pharmacist"]},
                                 actor=None, registry=registry)
    patient = homecare_records.create(hc, "patient", {"name": "合成 患者", "phone": "000-0000-0000"},
                                      actor=me["staff_id"], registry=registry)
    with hc:
        hc.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,actor_staff_id,at) VALUES(?,?,?,?,?)",
                   (patient["patient_id"], 1, "link", me["staff_id"], NOW))
        hc.execute("INSERT INTO staff_identities(staff_id,kind,external_id,verified_by,verified_at) VALUES(?,?,?,?,?)",
                   (me["staff_id"], "discord_user", "U100", me["staff_id"], NOW))
        # an ended assignment row: the patient is deliberately unassigned, not the office default
        hc.execute("INSERT INTO care_team(patient_id,staff_id,role,started_at,started_by,ended_at,ended_by) VALUES(?,?,?,?,?,?,?)",
                   (patient["patient_id"], me["staff_id"], "pharmacy.pharmacist", NOW - 100, me["staff_id"], NOW - 50, me["staff_id"]))
        hc.execute("INSERT INTO staff_duties(staff_id,start_min,end_min,created_by,created_at) VALUES(?,?,?,?,?)",
                   (me["staff_id"], start_min, end_min, me["staff_id"], NOW))
    monkeypatch.setattr(notify_homecare, "open_readonly",
                        lambda: (homecare_store.connect_readonly(tmp_path / "homecare.db"), "ok"))
    return hc


def test_duty_window_adds_the_duty_route_for_unassigned_patients(led, tmp_path, monkeypatch):
    _seed_thread(led)
    hc = duty_homecare(tmp_path, monkeypatch, start_min=0, end_min=1439)
    ev = _intent(led, payload={"message_ids": [100]})
    outcome = _dispatch(led, ev, cfg=assign_cfg(), now=NOW)
    assert outcome["dispatched"] is True and outcome["cards"] == 2
    assert sorted(card["channel_id"] for card in cards(led)) == ["ch-assignee", "ch1"]
    hc.close()


def test_outside_the_duty_window_unassigned_stays_on_the_shared_route(led, tmp_path, monkeypatch):
    _seed_thread(led)
    hc = duty_homecare(tmp_path, monkeypatch, start_min=1, end_min=2)
    ev = _intent(led, payload={"message_ids": [100]})
    outcome = _dispatch(led, ev, cfg=assign_cfg(), now=NOW)
    assert outcome["dispatched"] is True and outcome["cards"] == 1
    assert [card["channel_id"] for card in cards(led)] == ["ch1"]
    hc.close()


def test_ended_duty_window_stops_the_duty_copy(led, tmp_path, monkeypatch):
    _seed_thread(led)
    hc = duty_homecare(tmp_path, monkeypatch, start_min=0, end_min=1439)
    hc.execute("UPDATE staff_duties SET ended_at=?, ended_by=1", (NOW,))
    hc.commit()
    ev = _intent(led, payload={"message_ids": [100]})
    outcome = _dispatch(led, ev, cfg=assign_cfg(), now=NOW)
    assert outcome["dispatched"] is True and outcome["cards"] == 1
    hc.close()

def test_facility_batch_reaches_the_duty_route_during_the_window(led, tmp_path, monkeypatch):
    """A facility/unit batch is shared-route delivery, but the duty copy still applies."""
    import notify_cards
    hc = duty_homecare(tmp_path, monkeypatch, start_min=0, end_min=1439)
    cfg = assign_cfg()
    row = {"kind": "new_messages", "project_id": 1}
    frozen = {"message_ids": [100], "group": ["facility", 1]}
    routes = notify_cards._event_routes(led.db, cfg, row, frozen)
    channels = sorted(r.get("channel_id") for r in routes)
    assert channels == ["ch-assignee", "ch1"]
    hc.close()


def test_facility_batch_outside_the_window_stays_on_the_shared_route(led, tmp_path, monkeypatch):
    import notify_cards
    hc = duty_homecare(tmp_path, monkeypatch, start_min=1, end_min=2)
    cfg = assign_cfg()
    row = {"kind": "new_messages", "project_id": 1}
    frozen = {"message_ids": [100], "group": ["unit", 1]}
    routes = notify_cards._event_routes(led.db, cfg, row, frozen)
    assert [r.get("channel_id") for r in routes] == ["ch1"]
    hc.close()

def _card_row(led, channel):
    row = led.db.execute("SELECT * FROM notification_cards WHERE channel_id=?", (channel,)).fetchone()
    assert row is not None
    return row




def facility_assignment_homecare(tmp_path, monkeypatch, *, assigned_project):
    """Two linked residents; the duty staff is the active assignee of one of them."""
    import homecare_catalog
    import homecare_records
    import homecare_store
    registry = homecare_catalog.registry(["pharmacy"])
    hc = homecare_store.connect(tmp_path / "homecare.db", registry.modules)
    me = homecare_records.create(hc, "staff", {"name": "合成 当番", "qualifications": ["pharmacy.pharmacist"]},
                                 actor=None, registry=registry)
    patients = {}
    for number in (1, 2):
        patients[number] = homecare_records.create(
            hc, "patient", {"name": f"合成 入居者{number}", "phone": "000-0000-0000"},
            actor=me["staff_id"], registry=registry)
    with hc:
        for number, patient in patients.items():
            hc.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,actor_staff_id,at) VALUES(?,?,?,?,?)",
                       (patient["patient_id"], number, "link", me["staff_id"], NOW))
            if number == assigned_project:
                hc.execute("INSERT INTO care_team(patient_id,staff_id,role,started_at,started_by) VALUES(?,?,?,?,?)",
                           (patient["patient_id"], me["staff_id"], "pharmacy.pharmacist", NOW, me["staff_id"]))
            else:
                hc.execute("INSERT INTO care_team(patient_id,staff_id,role,started_at,started_by,ended_at,ended_by) VALUES(?,?,?,?,?,?,?)",
                           (patient["patient_id"], me["staff_id"], "pharmacy.pharmacist", NOW - 100,
                            me["staff_id"], NOW - 50, me["staff_id"]))
        hc.execute("INSERT INTO staff_identities(staff_id,kind,external_id,verified_by,verified_at) VALUES(?,?,?,?,?)",
                   (me["staff_id"], "discord_user", "U100", me["staff_id"], NOW))
        hc.execute("INSERT INTO staff_duties(staff_id,start_min,end_min,created_by,created_at) VALUES(?,?,?,?,?)",
                   (me["staff_id"], 0, 1439, me["staff_id"], NOW))
    monkeypatch.setattr(notify_homecare, "open_readonly",
                        lambda: (homecare_store.connect_readonly(tmp_path / "homecare.db"), "ok"))
    monkeypatch.setattr("time.time", lambda: NOW)
    return hc


@pytest.mark.parametrize("assigned_project", [1, 2])
def test_facility_batch_update_follows_shared_and_duty_routes_not_the_first_resident(
        led, tmp_path, monkeypatch, assigned_project):
    """#817: a multi-resident batch's duty copy closes when duty ends even when
    that staff member is one resident's assignee."""
    import notify_assignment
    from notify_testkit import _llm_extract, _msg, _patient
    _seed_thread(led)
    _patient(led, 2, name="患者B")
    _msg(led, 200, pid=2, body="別の入居者")
    _llm_extract(led, 100, {"urgency": "routine", "requests": []})
    _llm_extract(led, 200, {"urgency": "routine", "requests": []}, pid=2)
    hc = facility_assignment_homecare(tmp_path, monkeypatch, assigned_project=assigned_project)
    cfg = assign_cfg()
    ev = _intent(led, payload={"message_ids": [100, 200], "_patient_batch": True,
                               "group": ["facility", 1], "groups": {"1": [100], "2": [200]}})
    outcome = _dispatch(led, ev, cfg=cfg, now=NOW)
    assert outcome["dispatched"] is True and outcome["cards"] == 2
    duty_card = dict(_card_row(led, "ch-assignee"))
    shared_card = dict(_card_row(led, "ch1"))
    assert notify_assignment.card_may_update(cfg, duty_card) is True
    hc.execute("UPDATE staff_duties SET ended_at=?, ended_by=1", (NOW,))
    hc.commit()
    assert notify_assignment.card_may_update(cfg, duty_card) is False
    assert notify_assignment.card_may_update(cfg, shared_card) is True
    monkeypatch.setattr(notify_homecare, "open_readonly", lambda: (None, "missing"))
    assert notify_assignment.card_may_update(cfg, duty_card) is True
    hc.close()


def test_single_project_batch_keeps_the_patient_audience(led, tmp_path, monkeypatch):
    """A one-resident batch is not a facility/unit shared batch: its assignee audience stays unchanged."""
    import notify_assignment
    _seed_thread(led)
    hc = homecare(tmp_path, monkeypatch)
    card = {"kind": "thread", "project_id": 1, "route_id": "assignee1",
            "anchor_key": json.dumps({"batch_message_ids": [100], "batch_groups": {"1": [100]}})}
    cfg = assign_cfg()
    assert notify_assignment.card_may_update(cfg, card) is True
    hc.execute("UPDATE care_team SET ended_at=?, ended_by=1", (NOW,))
    hc.commit()
    assert notify_assignment.card_may_update(cfg, card) is False
    hc.close()


def test_duty_card_freezes_after_the_window_and_resumes_inside(led, tmp_path, monkeypatch):
    _seed_thread(led)
    hc = duty_homecare(tmp_path, monkeypatch, start_min=0, end_min=1439)
    cfg = assign_cfg()
    ev = _intent(led, payload={"message_ids": [100]})
    assert _dispatch(led, ev, cfg=cfg, now=NOW)["dispatched"] is True
    import notify_render
    card = _card_row(led, "ch-assignee")
    normal = notify_render.card_content(led.db, card, cfg=cfg)
    assert "更新を止めています" not in normal["containers"][0]["text"]
    # end the duty window: the same card re-renders to the terminal display
    hc.execute("UPDATE staff_duties SET ended_at=?, ended_by=1", (NOW,))
    hc.commit()
    frozen = notify_render.card_content(led.db, card, cfg=cfg)
    assert frozen["containers"][0]["text"] == "💬 更新を止めています"
    assert frozen["shown"] == [] and frozen["pages"] == 1
    assert "合成" not in frozen["containers"][1]["text"] and "患者" not in frozen["containers"][1]["text"]
    # the shared-route card is unaffected
    shared = _card_row(led, "ch1")
    normal_shared = notify_render.card_content(led.db, shared, cfg=cfg)
    assert "更新を止めています" not in normal_shared["containers"][0]["text"]
    hc.close()


def test_assignee_card_freezes_when_the_assignment_ends(led, tmp_path, monkeypatch):
    _seed_thread(led)
    hc = homecare(tmp_path, monkeypatch)
    cfg = assign_cfg()
    ev = _intent(led, payload={"message_ids": [100]})
    assert _dispatch(led, ev, cfg=cfg, now=NOW)["dispatched"] is True
    import notify_render
    card = _card_row(led, "ch-assignee")
    assert "更新を止めています" not in notify_render.card_content(led.db, card, cfg=cfg)["containers"][0]["text"]
    hc.execute("UPDATE care_team SET ended_at=?, ended_by=1", (NOW,))
    hc.commit()
    frozen = notify_render.card_content(led.db, card, cfg=cfg)
    assert frozen["containers"][0]["text"] == "💬 更新を止めています"
    hc.close()


def test_assignment_disabled_never_freezes(led, tmp_path, monkeypatch):
    _seed_thread(led)
    hc = homecare(tmp_path, monkeypatch)
    cfg = assign_cfg()
    ev = _intent(led, payload={"message_ids": [100]})
    assert _dispatch(led, ev, cfg=cfg, now=NOW)["dispatched"] is True
    hc.execute("UPDATE care_team SET ended_at=?, ended_by=1", (NOW,))
    hc.commit()
    plain = {"notify": dict(CFG["notify"]), "signals": dict(CFG["signals"]), "notify_target": "discord:ch1"}
    import notify_render
    card = _card_row(led, "ch-assignee")
    assert "更新を止めています" not in notify_render.card_content(led.db, card, cfg=plain)["containers"][0]["text"]
    hc.close()

def assign_cfg_multi(shared="keep"):
    """Two pharmacist routes plus the shared default."""
    cfg = assign_cfg(shared)
    cfg["notify"]["routes"] = list(cfg["notify"]["routes"]) + [
        {"route_id": "assignee2", "transport": "discord", "profile": "mcs",
         "application_id": "app1", "guild_id": "g1", "channel_id": "ch-assignee2"}]
    cfg["notify"]["assignment"]["routes"]["discord:U200"] = "assignee2"
    return cfg


def test_never_assigned_patient_reaches_every_pharmacists_own_route(led, tmp_path, monkeypatch):
    """Two pharmacists with distinct routes both receive a never-assigned patient's post."""
    _seed_thread(led)
    hc = homecare(tmp_path, monkeypatch, assigned=False)
    with hc:
        hc.execute("INSERT INTO staff(name,admin,active,version,created_at,updated_at) VALUES('合成 薬剤師2',0,1,1,?,?)", (NOW, NOW))
        staff2 = hc.execute("SELECT staff_id FROM staff WHERE name='合成 薬剤師2'").fetchone()[0]
        hc.execute("INSERT INTO staff_qualifications(staff_id,code) VALUES(?,?)", (staff2, "pharmacy.pharmacist"))
        hc.execute("INSERT INTO staff_identities(staff_id,kind,external_id,verified_by,verified_at) VALUES(?,?,?,?,?)",
                   (staff2, "discord_user", "U200", staff2, NOW))
        hc.execute("INSERT INTO staff_identities(staff_id,kind,external_id,verified_by,verified_at) VALUES(?,?,?,?,?)",
                   (1, "discord_user", "U100", 1, NOW))
    ev = _intent(led, payload={"message_ids": [100]})
    outcome = _dispatch(led, ev, cfg=assign_cfg_multi(), now=NOW)
    assert outcome["dispatched"] is True
    assert sorted(card["channel_id"] for card in cards(led)) == ["ch-assignee", "ch-assignee2", "ch1"]
    hc.close()


def test_ended_assignment_on_one_patient_does_not_strip_a_roommates_default(led, tmp_path, monkeypatch):
    """Per-patient default: a roommate's ended care-team row never cancels the never-assigned patient's fallback."""
    _seed_thread(led)
    hc = homecare(tmp_path, monkeypatch, assigned=False)
    with hc:
        import homecare_catalog
        import homecare_records
        registry = homecare_catalog.registry(["pharmacy"])
        row = homecare_records.create(hc, "patient", {"name": "同居 患者", "phone": "000-0000-0000"},
                                      actor=1, registry=registry)
        other = row["patient_id"]
        hc.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,actor_staff_id,at) VALUES(?,?,?,?,?)",
                   (other, 1, "link", 1, NOW))
        hc.execute("INSERT INTO care_team(patient_id,staff_id,role,started_at,started_by,ended_at,ended_by) VALUES(?,?,?,?,?,?,?)",
                   (other, 1, "pharmacy.pharmacist", NOW - 100, 1, NOW - 50, 1))
        hc.execute("INSERT INTO staff_identities(staff_id,kind,external_id,verified_by,verified_at) VALUES(?,?,?,?,?)",
                   (1, "discord_user", "U100", 1, NOW))
    import notify_assignment
    rows = notify_assignment.assignee_staff_ids(hc, 1)
    assert rows, "the never-assigned patient keeps the all-pharmacist default"
    hc.close()



def test_office_default_does_not_count_as_an_explicit_assignee(tmp_path, monkeypatch):
    """Facility batching keeps office-default patients grouped: only an explicit care
    team takes a resident out of the facility batch to reach their own assignee."""
    import notify_assignment
    hc = homecare(tmp_path, monkeypatch, assigned=False)
    with hc:
        hc.execute("INSERT INTO staff_identities(staff_id,kind,external_id,verified_by,verified_at) VALUES(?,?,?,?,?)",
                   (1, "discord_user", "U100", 1, NOW))
    cfg = assign_cfg()
    assert notify_assignment.assigned_route_id(cfg, 1) == "assignee1"
    assert notify_assignment.assigned_route_id(cfg, 1, office_default=False) is None
    with hc:
        hc.execute("INSERT INTO care_team(patient_id,staff_id,role,started_at,started_by) VALUES(?,?,?,?,?)",
                   (1, 1, "pharmacy.pharmacist", NOW, 1))
    assert notify_assignment.assigned_route_id(cfg, 1, office_default=False) == "assignee1"
    hc.close()


def _assignee_card_spec(led, tmp_path, monkeypatch):
    _seed_thread(led)
    hc = homecare(tmp_path, monkeypatch)
    cfg = assign_cfg()
    assert _dispatch(led, _intent(led, payload={"message_ids": [100]}), cfg=cfg, now=NOW)["dispatched"] is True
    card = dict(_card_row(led, "ch-assignee"))
    spec = json.loads(led.db.execute(
        "SELECT spec_json FROM notification_renders WHERE card_id=? ORDER BY render_rev DESC LIMIT 1",
        (card["card_id"],)).fetchone()[0])
    return hc, cfg, card, spec


def _click_on(led, cfg, card, token):
    origin = {**ORIGIN, "channel_id": card["channel_id"], "message_id": card["message_id"]}
    req = {"version": 1, "op": "notification", "command_id": f"{token}:{'cd' * 8}",
           "actor": "U100", "token": token, "origin": origin}
    return notify_actions.apply_notification(led, req, cfg, now=NOW)


def test_frozen_card_carries_no_buttons_and_refuses_earlier_ones(led, tmp_path, monkeypatch):
    hc, cfg, card, spec = _assignee_card_spec(led, tmp_path, monkeypatch)
    tokens = {b["id"]: b.get("token") for row in spec["parts"]["action_rows"] for b in row}
    assert tokens.get("summary") and tokens.get("search")
    hc.execute("UPDATE care_team SET ended_at=?, ended_by=1", (NOW,))
    hc.commit()
    minted = led.db.execute("SELECT COUNT(*) FROM notification_action_tokens").fetchone()[0]
    emitted = []
    with led.db:
        notify_cards.issue_render(led.db, card["card_id"], cfg, NOW + 1, emitted, force=True)
    frozen, = emitted
    assert frozen["parts"]["action_rows"] == []
    assert led.db.execute("SELECT COUNT(*) FROM notification_action_tokens").fetchone()[0] == minted
    # a button minted while the route was in the audience no longer opens the patient
    for action in ("summary", "search", "body", "ack"):
        out = _click_on(led, cfg, card, tokens[action])
        assert out["outcome"] == "rejected" and out["error"] == "card_stopped", action
    from adapters.common.text import ERR_JA
    assert "患者" not in ERR_JA["card_stopped"]
    hc.close()


def test_in_audience_card_buttons_still_answer(led, tmp_path, monkeypatch):
    hc, cfg, card, spec = _assignee_card_spec(led, tmp_path, monkeypatch)
    token = next(b["token"] for row in spec["parts"]["action_rows"] for b in row if b["id"] == "body")
    assert _click_on(led, cfg, card, token).get("error") != "card_stopped"
    hc.close()


def test_one_render_reads_the_route_audience_once(led, tmp_path, monkeypatch):
    hc, cfg, card, _spec = _assignee_card_spec(led, tmp_path, monkeypatch)
    import notify_assignment
    calls = []
    real = notify_assignment.audience_route_ids
    monkeypatch.setattr(notify_assignment, "audience_route_ids",
                        lambda *a, **k: calls.append(1) or real(*a, **k))
    hc.execute("UPDATE care_team SET ended_at=?, ended_by=1", (NOW,))
    hc.commit()
    with led.db:
        notify_cards.issue_render(led.db, card["card_id"], cfg, NOW + 1, [], force=True)
    assert len(calls) == 1
    hc.close()


_LAND_SEQ = iter(range(900, 10_000))


def _land(led, cfg, card_id):
    """The card's latest render and its parts land on the card's own route."""
    import notify_transport
    from notify_testkit import _uuid
    render = led.db.execute("SELECT * FROM notification_renders WHERE card_id=? "
                            "ORDER BY render_rev DESC LIMIT 1", (card_id,)).fetchone()
    spec = json.loads(render["spec_json"])
    n = next(_LAND_SEQ)
    identity = {"version": 1, "delivery_id": render["delivery_id"], "render_rev": render["render_rev"],
                "payload_hash": render["payload_hash"], "route_epoch": spec["delivery"]["route_epoch"],
                **{k: spec["delivery"][k] for k in ("profile", "application_id", "guild_id", "channel_id")}}
    assert notify_transport.apply_transport_begin(led, {
        **identity, "op": "transport_begin", "command_id": _uuid(n), "attempt_id": f"{n:016x}",
        "worker_id": "bb" * 8}, cfg, now=NOW)["granted"]
    assert notify_transport.apply_transport_receipt(led, {
        **identity, "op": "transport_receipt", "command_id": _uuid(n + 50_000), "attempt_id": f"{n:016x}",
        "correlation": render["correlation"], "result": "delivered",
        "message_id": f"m-{card_id}"}, cfg, now=NOW)["applied"]
    led.db.execute("UPDATE notification_render_parts SET state='delivered',remote_id=COALESCE(remote_id,'r-'||part_id) "
                   "WHERE delivery_id=? AND state='pending'", (render["delivery_id"],))
    led.db.commit()
    return spec


def _intent_state(led, event_id, card_id):
    return led.db.execute("SELECT state FROM notification_intent_cards WHERE event_id=? AND card_id=?",
                          (event_id, card_id)).fetchone()[0]


def _outbox_state(led, event_id):
    return led.db.execute("SELECT state FROM notify_outbox WHERE event_id=?", (event_id,)).fetchone()[0]


def _reply_waiting_at_the_freeze(led, tmp_path, monkeypatch, shared):
    """A delivered assignee card whose new reply is still unsent when the assignment ends."""
    from notify_testkit import _msg
    from test_notify_batch import routine
    _seed_thread(led, mids=(100,))
    routine(led, 100)
    hc = homecare(tmp_path, monkeypatch)
    cfg = assign_cfg(shared)
    assert _dispatch(led, _intent(led, payload={"message_ids": [100]}), cfg=cfg, now=NOW)["dispatched"] is True
    for card in cards(led):
        _land(led, cfg, card["card_id"])
    _msg(led, 102, parent=100, body="合成の新しい返信")
    routine(led, 102)
    event = _intent(led, payload={"message_ids": [102]})
    assert _dispatch(led, event, cfg=cfg, now=NOW + 1)["dispatched"] is True
    hc.execute("UPDATE care_team SET ended_at=?, ended_by=1", (NOW,))
    hc.commit()
    return hc, cfg, event["event_id"], _card_row(led, "ch-assignee")["card_id"]


def _render_now(led, cfg, card_id, now):
    emitted = []
    with led.db:
        notify_cards.issue_render(led.db, card_id, cfg, now, emitted)
    return emitted


def _announces(spec, text="新しい返信をカードに追加しました"):
    return any(text in part for part in spec["parts"].get("thread_body_parts", []))


def test_frozen_display_hands_a_waiting_reply_to_the_shared_card(led, tmp_path, monkeypatch):
    import notify_urgent
    hc, cfg, event_id, card_id = _reply_waiting_at_the_freeze(led, tmp_path, monkeypatch, "keep")
    frozen, = _render_now(led, cfg, card_id, NOW + 2)
    assert frozen["parts"]["preview_text"] == "MCS: スレッドの更新を止めています"
    assert frozen["delivery"]["intent_event_ids"] == [] and "合成の新しい返信" not in json.dumps(frozen, ensure_ascii=False)
    # the shared-route card carries the reply, so the stopped route no longer owes it
    assert _intent_state(led, event_id, card_id) == "suppressed"
    _land(led, cfg, card_id)
    # nor does the terminal display call for another frozen render on a later sweep
    assert _render_now(led, cfg, card_id, NOW + 3) == []
    assert led.db.execute("SELECT COUNT(*) FROM notification_renders WHERE card_id=? AND render_rev>?",
                          (card_id, frozen["render_rev"])).fetchone()[0] == 0
    assert _outbox_state(led, event_id) == "pending"
    shared = _card_row(led, "ch1")["card_id"]
    assert _announces(_land(led, cfg, shared))
    assert _intent_state(led, event_id, shared) == "delivered"
    # accepted on the shared delivery alone: the urgent re-notice can count from it
    assert _outbox_state(led, event_id) == "accepted"
    base, _initial = notify_urgent._base(led.db, {"project_id": 1, "message_id": 102, "content_hash": None},
                                         NOW + 10)
    assert base is not None and base["event_id"] == event_id
    hc.close()


def test_replace_mode_reply_waiting_at_the_freeze_is_not_accepted_unseen(led, tmp_path, monkeypatch):
    """Replace mode sends a routine reply to the assignee only: a frozen display must not
    accept it, or the reply would reach no card at all."""
    hc, cfg, event_id, card_id = _reply_waiting_at_the_freeze(led, tmp_path, monkeypatch, "replace")
    assert [card["channel_id"] for card in cards(led)] == ["ch-assignee"]
    _render_now(led, cfg, card_id, NOW + 2)
    _land(led, cfg, card_id)
    assert _intent_state(led, event_id, card_id) == "pending"
    assert _outbox_state(led, event_id) == "pending"
    hc.execute("UPDATE care_team SET ended_at=NULL, ended_by=NULL")
    hc.commit()
    resumed, = _render_now(led, cfg, card_id, NOW + 3)
    assert _announces(resumed)
    _land(led, cfg, card_id)
    assert _outbox_state(led, event_id) == "accepted"
    hc.close()


def test_a_reply_after_the_freeze_is_not_held_for_the_stopped_card(led, tmp_path, monkeypatch):
    from notify_testkit import _msg
    from test_notify_batch import routine
    hc, cfg, first, card_id = _reply_waiting_at_the_freeze(led, tmp_path, monkeypatch, "keep")
    _render_now(led, cfg, card_id, NOW + 2)
    _land(led, cfg, card_id)
    _msg(led, 103, parent=100, body="合成の次の返信")
    routine(led, 103)
    event = _intent(led, payload={"message_ids": [103]})
    assert _dispatch(led, event, cfg=cfg, now=NOW + 3)["dispatched"] is True
    # the stopped route is no longer a destination: nothing is held for it
    assert led.db.execute("SELECT 1 FROM notification_intent_cards WHERE event_id=? AND card_id=?",
                          (event["event_id"], card_id)).fetchone() is None
    shared = _card_row(led, "ch1")["card_id"]
    _land(led, cfg, shared)
    assert _outbox_state(led, event["event_id"]) == "accepted"
    hc.close()


def test_shared_delivery_before_the_freeze_keeps_its_own_acceptance_time(led, tmp_path, monkeypatch):
    """The urgent escalation and re-notice count from the shared card's delivery, not the freeze."""
    import notify_urgent
    hc, cfg, event_id, card_id = _reply_waiting_at_the_freeze(led, tmp_path, monkeypatch, "keep")
    shared = _card_row(led, "ch1")["card_id"]
    _render_now(led, cfg, shared, NOW + 2)
    _land(led, cfg, shared)           # receipts land at NOW
    assert _outbox_state(led, event_id) == "pending"
    _render_now(led, cfg, card_id, NOW + 50)
    assert _intent_state(led, event_id, card_id) == "suppressed"
    accepted_at = led.db.execute("SELECT updated_at FROM notify_outbox WHERE event_id=?", (event_id,)).fetchone()[0]
    assert _outbox_state(led, event_id) == "accepted" and accepted_at == NOW
    base, _initial = notify_urgent._base(led.db, {"project_id": 1, "message_id": 102, "content_hash": None},
                                         NOW + 60)
    assert base["event_id"] == event_id and base["updated_at"] == NOW
    hc.close()

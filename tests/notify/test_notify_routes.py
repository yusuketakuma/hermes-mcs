"""Canonical notification routes keep the legacy default exact while carrying extra destinations."""
import json

import mcs_config
import notify_scope
import notify_spool
from notify_testkit import CFG, NOW, _dispatch, _intent, _latest_render, _seed_thread, led

__all__ = ["led"]


def cfg():
    return {"notify": {
        "interactive": "discord",
        "discord": {"profile": "bot", "application_id": "app", "guild_id": "guild", "channel_id": "cards"},
        "routes": [
            {"route_id": "team", "transport": "slack", "profile": "bot", "application_id": "app",
             "team_id": "team", "channel_id": "shared"},
            {"route_id": "broken", "transport": "slack", "profile": "bot", "application_id": "app",
             "team_id": "team"},
        ],
    }}


def test_legacy_default_scope_is_unchanged_and_extra_routes_are_canonical():
    found = notify_scope.routes(cfg())
    assert notify_scope.delivery_scope(cfg()) == {
        "profile": "bot", "application_id": "app", "guild_id": "guild", "channel_id": "cards"}
    assert found[0] == {
        "route_id": "default", "transport": "discord", "profile": "bot", "application_id": "app",
        "guild_id": "guild", "channel_id": "cards"}
    assert found[1] == {
        "route_id": "team", "transport": "slack", "profile": "bot", "application_id": "app",
        "team_id": "team", "channel_id": "shared"}
    assert [route["route_id"] for route in found] == ["default", "team"]


def test_duplicate_or_default_extra_route_ids_do_not_shadow_the_legacy_default():
    value = cfg()
    extra = dict(value["notify"]["routes"][0])
    extra["route_id"] = "default"
    value["notify"]["routes"] = [extra]
    assert [route["route_id"] for route in notify_scope.routes(value)] == ["default"]
    assert notify_scope.route_scope(notify_scope.routes(value)[0]) == notify_scope.delivery_scope(value)


def test_validate_notify_routes_rejects_bad_shapes_without_rejecting_valid_routes():
    valid = cfg()["notify"]
    valid["routes"] = valid["routes"][:1]
    assert not mcs_config.validate_notify(valid)
    bad = {"routes": [{"route_id": "default", "transport": "slack", "profile": "p",
                       "application_id": "a", "team_id": "t", "channel_id": "c", "unexpected": True}]}
    errors = mcs_config.validate_notify(bad)
    assert any("routes[0].route_id" in error for error in errors)
    assert any("unexpected" in error for error in errors)
    assert any("routes" in error for error in mcs_config.validate_notify({"routes": {}}))




def test_validate_notify_routes_rejects_duplicate_destinations():
    value = cfg()["notify"]
    duplicate_default = {"route_id": "copy", "transport": "discord", "profile": "bot",
                         "application_id": "app", "guild_id": "guild", "channel_id": "cards"}
    value["routes"] = [duplicate_default]
    assert any("同じ宛先" in error for error in mcs_config.validate_notify(value))

    value = cfg()["notify"]
    first = dict(value["routes"][0])
    second = {**first, "route_id": "copy"}
    value["routes"] = [first, second]
    assert any("同じ宛先" in error for error in mcs_config.validate_notify(value))

    distinct = {**first, "route_id": "copy", "channel_id": "other"}
    value["routes"] = [first, distinct]
    assert not mcs_config.validate_notify(value)




def test_validate_notify_routes_ignores_the_legacy_discord_fallback_while_cards_are_off():
    scope = {"profile": "bot", "application_id": "app", "guild_id": "guild", "channel_id": "cards"}
    value = {"interactive": "off", "discord": scope,
             "routes": [{"route_id": "text-copy", "transport": "discord", **scope}]}
    assert not mcs_config.validate_notify(value)
    value["interactive"] = "discord"
    assert any("同じ宛先" in error for error in mcs_config.validate_notify(value))




def test_validate_notify_routes_reports_non_string_interactive_without_crashing():
    for interactive in (["discord"], {"transport": "discord"}):
        errors = mcs_config.validate_notify({"interactive": interactive, "routes": []})
        assert any("interactive" in error for error in errors)


def test_validate_notify_routes_reports_non_string_transport_without_crashing():
    for transport in (["slack"], {"transport": "slack"}):
        errors = mcs_config.validate_notify({"routes": [{"route_id": "x", "transport": transport}]})
        assert any("routes[0].transport" in error for error in errors)


def test_new_card_and_render_carry_default_route_id_without_wire_change(led):
    _seed_thread(led)
    outcome = _dispatch(led, _intent(led), cfg=CFG, now=NOW)
    assert outcome["dispatched"] is True
    card = led.db.execute("SELECT * FROM notification_cards WHERE card_id=1").fetchone()
    render = _latest_render(led)
    assert card["route_id"] == "default"
    assert render["route_id"] == "default"
    assert "route_id" not in json.loads(render["spec_json"])["delivery"]


def test_a_route_tagged_row_renders_to_its_own_channel_and_generation(led):
    value = cfg()
    value["notify"]["routes"] = [
        {"route_id": "team", "transport": "discord", "profile": "bot", "application_id": "app",
         "guild_id": "guild", "channel_id": "cards-team"}]
    value["notify"]["route_epochs"] = {"team": 3}
    _seed_thread(led)
    led.db.execute(
        """INSERT INTO notification_cards(
             card_key,kind,project_id,root_message_id,anchor_key,
             profile,application_id,guild_id,channel_id,transport,team_id,
             ui_state,created_at,updated_at,layout,route_id)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("v1|thread|1|100", "thread", 1, 100, json.dumps({"root": 100}),
         "bot", "app", "guild", "cards-team", "discord", None,
         "{}", NOW, NOW, 6, "team"))
    led.db.commit()
    outcome = _dispatch(led, _intent(led), cfg=value, now=NOW)
    assert outcome["dispatched"] is True
    render = _latest_render(led)
    spec = json.loads(render["spec_json"])
    assert render["route_id"] == "team"
    assert spec["delivery"]["channel_id"] == "cards-team"
    assert spec["delivery"]["route_epoch"] == 3

    from adapters.common import routes
    settings = {"transport": "discord", "profile": "bot", "application_id": "app",
                "guild_id": "guild", "channel_id": "cards"}
    entries = [dict(route) for route in notify_scope.routes(value)]
    assert routes.attach(settings, "discord", entries, default_epoch=1,
                         route_epochs={"team": 3})
    assert routes.owns(settings, "discord", spec["delivery"])
    foreign = dict(settings, application_id="other")
    assert not routes.owns(foreign, "discord", spec["delivery"])


def test_route_epochs_are_per_route_and_do_not_inherit_the_legacy_default_epoch():
    value = cfg()
    value["notify"]["route_epoch"] = 7
    value["notify"]["route_epochs"] = {"default": 2, "team": 3}
    assert notify_scope.route_epoch(value) == 7
    assert notify_scope.route_epoch(value, "default") == 7
    assert notify_scope.route_epoch(value, "team") == 3
    assert notify_scope.route_epoch(value, "other") == 1


def test_validate_notify_route_epochs_rejects_bad_shapes():
    assert any("route_epochs" in error for error in mcs_config.validate_notify({"route_epochs": []}))
    errors = mcs_config.validate_notify({"route_epochs": {"team": 0, "bad\nname": 1, "unknown": 1},
                                         "routes": [{"route_id": "team", "transport": "slack", "profile": "p",
                                                     "application_id": "a", "team_id": "t", "channel_id": "c"}]})
    assert any("route_epochs.team" in error for error in errors)
    assert any("経路名" in error for error in errors)
    assert any("route_epochs.unknown" in error for error in errors)
    assert any("route_epochs.default" in error for error in mcs_config.validate_notify({"route_epochs": {"default": 2}}))
    assert any("route_epochs" in error for error in mcs_config.validate_notify({"route_epochs": {" team": 2}}))
    assert any("routes[0].route_id" in error for error in mcs_config.validate_notify(
        {"routes": [{"route_id": " team", "transport": "slack", "profile": "p",
                     "application_id": "a", "team_id": "t", "channel_id": "c"}]}))


def test_notify_flags_publish_canonical_routes_and_per_route_epochs(tmp_path):
    value = cfg()
    value["notify"]["routes"] = value["notify"]["routes"][:1]
    value["notify"]["route_epoch"] = 7
    value["notify"]["route_epochs"] = {"team": 3}
    root = str(tmp_path / "data")
    notify_spool.ensure_dirs(root)
    assert notify_spool.publish_flags(value, root)
    import json as _json
    flags = _json.loads((tmp_path / "data" / "flags" / "notify.json").read_text())
    assert flags["route_epoch"] == 7
    assert [route["route_id"] for route in flags["routes"]] == ["default", "team"]
    assert flags["routes"][1]["channel_id"] == "shared"
    assert flags["route_epochs"] == {"team": 3}

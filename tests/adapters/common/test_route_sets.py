"""Route-set membership and per-channel generations for one bound app."""

from adapters.common import routes
from adapters.discord.delivery import DeliveryWorker as DiscordWorker
from adapters.slack.delivery import DeliveryWorker as SlackWorker


def _entries(transport):
    tenant = "guild_id" if transport == "discord" else "team_id"
    base = {"transport": transport, "profile": "mcs", "application_id": "app", tenant: "tenant"}
    return [
        {"route_id": "default", **base, "channel_id": "C1"},
        {"route_id": "team", **base, "channel_id": "C2"},
        {"route_id": "other-app", **base, "application_id": "other", "channel_id": "C3"},
    ]


def _settings(transport):
    tenant = "guild_id" if transport == "discord" else "team_id"
    return {"transport": transport, "profile": "mcs", "application_id": "app",
            tenant: "tenant", "channel_id": "C1", "route_epoch": 7}


def test_attach_filters_the_same_binding_and_maps_channel_epochs():
    for transport in ("slack", "discord", "lineworks"):
        settings = _settings(transport)
        entries = _entries(transport)
        assert routes.attach(settings, transport, entries,
                             default_epoch=7, route_epochs={"team": 3})
        assert routes.channel_ids(settings, transport) == frozenset({"C1", "C2"})
        assert routes.epoch_for_channel(settings, "C1") == 7
        assert routes.epoch_for_channel(settings, "C2") == 3
        assert routes.epoch_for_channel(settings, "C3") is None


def test_delivery_ownership_accepts_each_bound_channel_and_rejects_foreign_scope():
    for transport, cls in (("slack", SlackWorker), ("discord", DiscordWorker)):
        settings = _settings(transport)
        routes.attach(settings, transport, _entries(transport),
                      default_epoch=7, route_epochs={"team": 3})
        base = {"profile": "mcs", "application_id": "app", "channel_id": "C2"}
        if transport == "slack":
            base["team_id"] = "tenant"
        else:
            base["guild_id"] = "tenant"
        worker = object.__new__(cls)
        worker._settings = settings
        assert worker._ours(base)
        assert worker._ours({**base, "channel_id": "C1"})
        assert not worker._ours({**base, "channel_id": "C3"})
        assert not worker._ours({**base, "application_id": "other"})


def test_no_route_list_keeps_the_legacy_single_channel_fallback():
    settings = _settings("slack")
    assert routes.channel_ids(settings, "slack") == frozenset({"C1"})
    assert routes.owns(settings, "slack", {"profile": "mcs", "application_id": "app",
                                            "team_id": "tenant", "channel_id": "C1"})
    assert not routes.owns(settings, "slack", {"profile": "mcs", "application_id": "app",
                                                "team_id": "tenant", "channel_id": "C2"})


def test_lineworks_send_uses_the_spec_channel_and_generation(monkeypatch, tmp_path):
    from adapters.lineworks.delivery import Sender

    class Client:
        def __init__(self):
            self.sent = []

        def send_message(self, content, **targets):
            self.sent.append((content, targets))
            return {"status": 201}

    settings = _settings("lineworks")
    routes.attach(settings, "lineworks", _entries("lineworks"),
                  default_epoch=7, route_epochs={"team": 3})
    client = Client()
    sender = Sender(client, settings, str(tmp_path))
    seen = []
    monkeypatch.setattr(Sender, "route_current",
                        lambda self, spec, **kwargs: seen.append((spec["delivery"]["route_epoch"], kwargs)) or True)
    sender.send({"type": "text", "text": "合成"}, channel_id="C2", route_epoch=3)
    assert client.sent == [({"type": "text", "text": "合成"}, {"user_id": None, "channel_id": "C2"})]
    assert seen == [(3, {"channel_id": "C2"})]

"""Slack channel-kind diagnostic records."""
import asyncio
import json
from types import SimpleNamespace

from slack_testkit import FakeClient, SCOPE
from adapters.slack.delivery import SlackCardAdapter


def _bind(tmp_path, payload):
    client = FakeClient()
    async def info(**_kwargs):
        return payload
    client.conversations_info = info
    settings = dict(SCOPE)
    adapter = SlackCardAdapter(SimpleNamespace(client=client), team_id=SCOPE["team_id"],
                               application_id=SCOPE["application_id"], channel_id=SCOPE["channel_id"],
                               profile=SCOPE["profile"], root=str(tmp_path), settings=settings)
    assert asyncio.run(adapter.bind())
    return client


def test_bind_records_channel_kind_without_channel_content(tmp_path):
    secret = "SYNTHETIC-SECRET-CHANNEL-NAME"
    _bind(tmp_path, {"ok": True, "channel": {"is_private": False, "name": secret}})
    raw = (tmp_path / "slack_state" / "channel_kinds.json").read_bytes()
    assert secret.encode() not in raw
    record = json.loads(raw)
    entry = record["channels"][SCOPE["channel_id"]]
    assert entry["kind"] == "public"
    assert isinstance(entry["observed_at"], float)
    assert set(record) == {"version", "updated_at", "channels"}


def test_bind_lookup_failure_records_unverified(tmp_path):
    class ExplodingClient(FakeClient):
        async def conversations_info(self, **_kwargs):
            raise TimeoutError("synthetic")
    client = ExplodingClient()
    adapter = SlackCardAdapter(SimpleNamespace(client=client), team_id=SCOPE["team_id"],
                               application_id=SCOPE["application_id"], channel_id=SCOPE["channel_id"],
                               profile=SCOPE["profile"], root=str(tmp_path), settings=dict(SCOPE))
    assert asyncio.run(adapter.bind())
    record = json.loads((tmp_path / "slack_state" / "channel_kinds.json").read_bytes())
    assert record["channels"][SCOPE["channel_id"]]["kind"] == "unverified"

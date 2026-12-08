"""Hermes plugin discovery -> native Slack card, synthetic transport only.

Run with the Hermes test runner; no Slack connection or MCS data is used.
"""

import asyncio
import json
import socket
from contextlib import suppress
import pytest
import sys
from pathlib import Path
from types import SimpleNamespace

MCS_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MCS_ROOT))
sys.path.insert(0, str(MCS_ROOT / "tests" / "adapters" / "slack"))

from hermes_cli.plugins import PluginManager  # noqa: E402
from gateway.platforms.base import BasePlatformAdapter  # noqa: E402
from adapters.common.spec import token_map  # noqa: E402
from slack_card_testkit import _spec  # noqa: E402


def test_real_hermes_discovery_keeps_slack_inert_until_opt_in(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(socket.socket, "connect",
                        lambda *_: (_ for _ in ()).throw(
                            AssertionError("no network in integration test")))
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path))
    plugin_name = "mcs-discord-commands"
    plugin_dir = home / "plugins" / plugin_name
    plugin_dir.parent.mkdir()
    plugin_dir.symlink_to(MCS_ROOT / "hermes_plugin", target_is_directory=True)
    base_settings = {
        "snapshot": str(tmp_path / "unused-snapshot.db"),
        "inbox": str(tmp_path / "unused-inbox"),
        "allowed_user_ids": ["discord-user"],
        "allowed_chat_ids": ["discord-channel"],
        "project_ids": [1],
    }

    def configure(settings):
        (home / "config.yaml").write_text(json.dumps({
            "plugins": {"enabled": [plugin_name], "entries": {
                plugin_name: {"settings": {**base_settings, **settings}},
            }},
        }))

    configure({})
    manager = PluginManager()
    manager.discover_and_load()
    factories = manager.get_platform_handler_factories("slack")
    assert any(name == plugin_name for _, name in factories)
    factory = next(fn for fn, name in factories if name == plugin_name)
    supervisors = []

    def observed_factory(native, adapter):
        supervisor = factory(native, adapter)
        if supervisor is not None:
            supervisors.append(supervisor)
        return supervisor

    manager._platform_handler_factories["slack"] = [
        (observed_factory if fn is factory else fn, name)
        for fn, name in factories
    ]
    monkeypatch.setattr("hermes_cli.plugins.get_plugin_manager",
                        lambda: manager)
    host = SimpleNamespace(name="Slack", platform="slack", _owner_profile="cco",
                           _plugin_handler_native=None,
                           _plugin_handlers_wired=None)
    host._get_client = lambda channel_id, team_id=None: host._plugin_handler_native.client

    class NativeClient:
        retry_handlers = []

        def __init__(self):
            self.calls = []
            self.ready = asyncio.Event()

        async def auth_test(self):
            self.calls.append("auth_test")
            self.ready.set()
            return {"ok": True, "team_id": "T_SYNTHETIC"}

        async def chat_postMessage(self, **kwargs):
            self.calls.append(kwargs)
            return {"ok": True, "channel": kwargs["channel"],
                    "ts": "1790000000.000001"}

    def native_app():
        client = NativeClient()
        app = SimpleNamespace(client=client)
        registered = asyncio.Event()
        handlers = []

        def action(matcher):
            def attach(handler):
                handlers.append((matcher, handler))
                registered.set()
                return handler
            return attach

        app.action = action
        app.view = lambda matcher: lambda handler: handler
        app.native_commands = {}
        def attach_command(name):
            def attach(handler):
                app.native_commands[name] = handler
                return handler
            return attach
        app.command = attach_command
        return app, client, registered, handlers

    app, client, _, handlers = native_app()
    BasePlatformAdapter._wire_plugin_handlers(host, app)
    assert not supervisors
    assert not handlers
    assert not client.calls

    settings = {
        "slack_adapter_enabled": True,
        "slack_team_id": "T_SYNTHETIC",
        "slack_application_id": "A_SYNTHETIC",
        "slack_channel_id": "C_SYNTHETIC",
        "slack_profile": "cco",
        "slack_allowed_user_ids": ["U_OPERATOR"],
    }
    import mcs_util
    import run_log

    mcs_root = tmp_path / "mcs"
    mcs_root.mkdir(mode=0o700)
    data_root = mcs_root / "data"
    data_root.mkdir(mode=0o700)
    monkeypatch.setattr(mcs_util, "HOME", str(mcs_root))
    run_log.initialize(str(data_root))
    for name in ("slack_render", "flags", "cmd_int", "cmd_results"):
        (data_root / name).mkdir(parents=True)
    (data_root / "flags" / "notify.json").write_text(json.dumps({
        "interactive": True, "transport": "slack", "route_epoch": 1,
    }))
    settings["data_root"] = str(data_root)
    configure(settings)
    # A same-app rewire cannot revive a factory that ran while disabled.
    BasePlatformAdapter._wire_plugin_handlers(host, app)
    assert not supervisors
    assert not handlers

    # Gateway restart creates a new native app, re-registers the factory
    # and leaves no stale Bolt listeners to consume its callbacks.
    fresh_app, fresh_client, registered, fresh_handlers = native_app()

    async def one_synthetic_card():
        BasePlatformAdapter._wire_plugin_handlers(host, fresh_app)
        assert len(supervisors) == 1
        supervisor = supervisors[0]
        try:
            await asyncio.wait_for(registered.wait(), timeout=2)
            assert set(fresh_app.native_commands) == {"/mcs", "/mcs-summary"}
            spec = _spec()
            spec["parts"]["context"]["project_id"] = 1
            outcome = await supervisor._sender.perform(spec)
            supervisor._reg.put_tokens({
                token: {**context, "team_id": "T_SYNTHETIC",
                        "message_id": outcome["message_id"]}
                for token, context in token_map(spec).items()
            })
            token = spec["parts"]["action_rows"][0][0]["token"]
            body = {
                "team": {"id": "T_SYNTHETIC"},
                "api_app_id": "A_SYNTHETIC",
                "channel": {"id": "C_SYNTHETIC"},
                "user": {"id": "U_OPERATOR"},
                "message": {"ts": outcome["message_id"]},
            }

            async def ack():
                pass

            listener = next(callback for matcher, callback in fresh_handlers
                            if matcher.match("mcs:a:" + token))
            await listener(ack, body, {
                "action_id": "mcs:a:" + token, "value": token,
            })
            commands = list((data_root / "cmd_int").glob("*.json"))
            assert len(commands) == 1
            command = json.loads(commands[0].read_text())
            assert command["op"] == "notification"
            assert command["actor"] == "slack:T_SYNTHETIC:U_OPERATOR"
            return outcome
        finally:
            supervisor.unload()
            supervisor._task.cancel()
            with suppress(asyncio.CancelledError):
                await supervisor._task

    assert asyncio.run(one_synthetic_card()) == {
        "result": "delivered", "message_id": "1790000000.000001",
    }
    assert len(fresh_client.calls) == 2
    events = [json.loads(line) for line in (data_root / "mcs.log").read_text().splitlines()]
    assert {"worker_owner", "worker_started"} <= {event["event"] for event in events}
    assert data_root.stat().st_mode & 0o777 == 0o700
    assert (data_root / "mcs.log").stat().st_mode & 0o777 == 0o600
    assert "mcs_log_write_failed" not in capsys.readouterr().err
    # The native app exposes all four protocol actions, exactly once.
    # Keeping the earlier disabled-app assertions protects opt-in semantics.
    from adapters.slack.cards import LINK_ACTION, MENU_ACTION

    assert len(fresh_handlers) == 4
    for action_id, expected_callback in (
        ("mcs:a:" + "0" * 32, "_action"),
        (LINK_ACTION, "_link"),
        (MENU_ACTION, "_action"),
        ("mcs:c:" + "0" * 16, "_confirm"),
        ("mcs:c:" + "0" * 16 + ":cancel", "_confirm"),
    ):
        matches = [callback for matcher, callback in fresh_handlers
                   if matcher.fullmatch(action_id)]
        assert len(matches) == 1
        assert matches[0].__name__ == expected_callback
    for invalid_id in ("unrelated", "mcs:a:invalid", "mcs:c:invalid"):
        assert not any(matcher.fullmatch(invalid_id)
                       for matcher, _ in fresh_handlers)


def test_connected_secondary_sdk_client_posts_card_without_retrying(tmp_path, monkeypatch):
    """Hermes's workspace lookup selects the secondary SDK client without retrying."""
    from adapters.slack.delivery import SlackCardAdapter
    from plugins.platforms.slack.adapter import SlackAdapter
    from slack_sdk.web import async_base_client
    from slack_sdk.web.async_client import AsyncWebClient

    monkeypatch.setattr(socket.socket, "connect",
                        lambda *_: (_ for _ in ()).throw(
                            AssertionError("no network in integration test")))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    seen = []

    async def fake_http(**request):
        method = request["api_url"].rsplit("/", 1)[-1]
        seen.append((method, request["retry_handlers"], request["req_args"]))
        if method == "auth.test":
            data = {"ok": True, "team_id": "T_SYNTHETIC"}
        elif method == "conversations.info":
            data = {"ok": True, "channel": {"id": "C_SYNTHETIC", "is_private": True}}
        else:
            data = {"ok": True, "channel": "C_SYNTHETIC",
                    "ts": "1790000000.000001"}
        return {"data": data, "headers": {}, "status_code": 200}

    monkeypatch.setattr(async_base_client, "_request_with_session", fake_http)
    client = AsyncWebClient(token="bot-synthetic")
    original_handlers = client.retry_handlers
    assert original_handlers
    native_adapter = object.__new__(SlackAdapter)
    native_adapter._team_clients = {"T_SYNTHETIC": client}
    native_adapter._channel_team = {}
    native_adapter._app = SimpleNamespace(client=object())
    adapter = SlackCardAdapter(
        native_adapter._app, native_adapter=native_adapter,
        team_id="T_SYNTHETIC", application_id="A_SYNTHETIC",
        channel_id="C_SYNTHETIC", profile="cco",

    )

    async def send():
        assert await adapter.bind()
        return await adapter.perform(_spec())

    assert asyncio.run(send()) == {
        "result": "delivered", "message_id": "1790000000.000001",
    }
    assert [method for method, _, _ in seen] == [
        "auth.test", "conversations.info", "chat.postMessage"]
    assert seen[1][1] == [] and seen[2][1] == []
    assert seen[2][2]["json"]["blocks"][0]["type"] == "header"
    assert client.retry_handlers is original_handlers


@pytest.mark.parametrize("grouped", [False, True], ids=["legacy-thread", "private-file-group"])
def test_real_sdk_drives_thread_parts_and_upload(tmp_path, monkeypatch, grouped):
    """Drive legacy and grouped parts through the pinned SDK with synthetic HTTP."""
    import hashlib

    from adapters.common import envelopes, journal, registry
    from adapters.slack import paths as slack_paths
    from adapters.slack.delivery import (
        DeliveryWorker, SlackCardAdapter)
    from plugins.platforms.slack.adapter import SlackAdapter
    from slack_sdk.web import async_base_client
    from slack_sdk.web.async_client import AsyncWebClient

    monkeypatch.setattr(socket.socket, "connect",
                        lambda *_: (_ for _ in ()).throw(
                            AssertionError("no network in integration test")))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    blob = b"synthetic-upload-bytes"
    root = tmp_path / "mcs-data"
    f = root / "attachments" / "syn.bin"
    f.parent.mkdir(parents=True)
    f.write_bytes(blob)
    replies = []
    seen = []
    ts_n = [1]
    uploaded = []

    async def fake_http(**request):
        url = request["api_url"]
        method = ("upload" if "files.slack.com" in url
                  else url.rsplit("/", 1)[-1])
        seen.append((method, request["retry_handlers"], request["req_args"]))
        ts_n[0] += 1
        if method == "auth.test":
            data = {"ok": True, "team_id": "T_SYNTHETIC",
                    "bot_id": "B_INT", "user_id": "U_BOT"}
        elif method == "upload":
            return {"status_code": 200, "body": b"", "headers": {}}
        elif method == "files.getUploadURLExternal":
            uploaded.append(f"F_INT_{len(uploaded) + 1:04d}")
            data = {"ok": True,
                    "upload_url": "https://files.slack.com/upload/v1/SYN",
                    "file_id": uploaded[-1]}
        elif method == "files.completeUploadExternal":
            data = {"ok": True, "files": [{"id": uploaded[-1]}]}
        elif method == "chat.update":
            js = request["req_args"].get("json", {})
            data = {"ok": True, "channel": js.get("channel"), "ts": js.get("ts")}
        elif method == "chat.postMessage":
            js = request["req_args"].get("json", {})
            ts = f"1790000000.{ts_n[0]:06d}"
            if js.get("thread_ts"):
                replies.append({"ts": ts, "text": js.get("text"),
                                "bot_id": "B_INT"})
            data = {"ok": True, "channel": js.get("channel"), "ts": ts}
        elif method == "conversations.history":
            root_ts = request["req_args"].get("params", {}).get("oldest")
            data = {"ok": True, "messages": [{"ts": root_ts, "text": "<card>", "bot_id": "B_INT"}]}
        elif method == "conversations.replies":
            root = request["req_args"].get("params", {}).get("ts")
            data = {"ok": True, "messages": [
                {"ts": root, "text": "<card>", "bot_id": "B_INT"},
                *replies]}
        else:
            data = {"ok": True}
        return {"data": data, "headers": {}, "status_code": 200}

    monkeypatch.setattr(async_base_client, "_request_with_session", fake_http)
    client = AsyncWebClient(token="bot-synthetic")
    native_adapter = object.__new__(SlackAdapter)
    native_adapter._team_clients = {"T_SYNTHETIC": client}
    native_adapter._channel_team = {}
    native_adapter._app = SimpleNamespace(client=object())
    adapter = SlackCardAdapter(
        native_adapter._app, native_adapter=native_adapter,
        team_id="T_SYNTHETIC", application_id="A_SYNTHETIC",
        channel_id="C_SYNTHETIC", profile="cco")

    scope = {"transport": "slack", "profile": "cco",
             "application_id": "A_SYNTHETIC", "team_id": "T_SYNTHETIC",
             "channel_id": "C_SYNTHETIC"}
    for name in ("slack_render", "flags", "cmd_int", "cmd_results"):
        (root / name).mkdir(parents=True)
    dirs = slack_paths.ensure_dirs(str(root))
    (root / "flags" / "notify.json").write_text(json.dumps({
        "interactive": True, "transport": "slack", "route_epoch": 1,
    }))
    reg = registry.Registry(dirs["state"], scope=scope)
    worker = DeliveryWorker(
        sender=adapter, settings=scope, root=str(root), reg=reg,
        worker_id=registry.new_worker_id(), log=lambda *_a, **_k: None)

    spec = _spec()
    spec["delivery"].update(scope)
    parts = spec["parts"]
    parts["thread_body_parts"] = ["chunk-1 of the synthetic body",
                                  "chunk-2 of the synthetic body"]

    def _sha(t):
        return hashlib.sha256(t.encode("utf-8")).hexdigest()
    card_sha = hashlib.sha256(json.dumps(
        {"containers": parts["containers"], "footer": parts["footer"],
         "action_rows": parts["action_rows"]},
        sort_keys=True, separators=(",", ":"),
        ensure_ascii=False).encode("utf-8")).hexdigest()
    parts["manifest"] = [
        {"part_id": "card", "kind": "card", "index": 0,
         "sha256": card_sha},
        {"part_id": "thread", "kind": "thread", "index": 1,
         "name": "synthetic-thread",
         "sha256": _sha("synthetic-thread")},
        {"part_id": "body:0001", "kind": "body_part", "index": 2,
         "sha256": _sha(parts["thread_body_parts"][0]),
         "bytes": len(parts["thread_body_parts"][0].encode())},
        {"part_id": "body:0002", "kind": "body_part", "index": 3,
         "sha256": _sha(parts["thread_body_parts"][1]),
         "bytes": len(parts["thread_body_parts"][1].encode())},
        {"part_id": "attach:0001", "kind": "attachment_part", "index": 4,
         "attachment_id": 1, "name": "syn.bin", "path": str(f),
         "sha256": hashlib.sha256(blob).hexdigest(),
         "bytes": len(blob)},
    ]
    if grouped:
        from adapters.common.spec import file_group_sha256
        other = root / "attachments" / "second.bin"
        other.write_bytes(b"synthetic-second-upload")
        parts["manifest"].append({"part_id": "attach:0002", "kind": "attachment_part", "index": 5,
            "attachment_id": 2, "name": "second.bin", "path": str(other),
            "sha256": hashlib.sha256(other.read_bytes()).hexdigest(), "bytes": other.stat().st_size})
        parts["slack"] = {"file_group": True}
        parts["manifest"].append({"part_id": "file_group", "kind": "file_group", "index": 6,
                                   "sha256": file_group_sha256(spec)})
    claim = {"spec": spec, "attempt_id": "a" * 16,
             "worker_id": worker._worker_id,
             "payload_hash": envelopes.payload_hash(spec),
             "spec_path": None, "phase": "settled"}
    # the runner sends parts only while the spec is published (revocation
    # withdraws the file), so stand in for that publication
    (Path(worker._dirs["render"]) / (spec["delivery_id"] + ".json")).write_text(
        json.dumps(spec))

    async def drive():
        assert await adapter.bind()
        out = await adapter.perform(spec)
        await worker._deliver_parts(claim, out["message_id"])
        return out

    card_ts = asyncio.run(drive())
    assert card_ts["result"] == "delivered"
    root_ts = card_ts["message_id"]
    methods = [m for m, _, _ in seen]
    # Card/body posts, each upload trio and the optional group update are explicit.
    assert methods.count("chat.postMessage") == 3
    assert methods.count("files.getUploadURLExternal") == (2 if grouped else 1)
    assert methods.count("upload") == (2 if grouped else 1)
    assert methods.count("files.completeUploadExternal") == (2 if grouped else 1)
    assert methods.count("chat.update") == (1 if grouped else 0)
    # every send-side call ran with retries stripped — the shared
    # client's own list is untouched and still the SDK default
    assert all(handlers == [] for _, handlers, _ in seen[1:])
    assert client.retry_handlers
    posts = [r for m, _, r in seen if m == "chat.postMessage"]
    assert posts[0]["json"].get("thread_ts") is None   # the card itself
    assert all(p["json"]["thread_ts"] == root_ts for p in posts[1:])
    assert [p["json"]["text"] for p in posts[1:]] \
        == spec["parts"]["thread_body_parts"]
    completed = [r for m, _, r in seen if m == "files.completeUploadExternal"]
    for complete in completed:
        if grouped:
            assert "channel_id" not in complete["params"] and "thread_ts" not in complete["params"]
        else:
            assert complete["params"]["channel_id"] == "C_SYNTHETIC"
            assert complete["params"]["thread_ts"] == root_ts
    assert "F_INT_0001" in completed[0]["params"]["files"]
    if grouped:
        update = next(r for m, _, r in seen if m == "chat.update")["json"]
        assert update["channel"] == "C_SYNTHETIC" and update["ts"] == root_ts
        assert update["file_ids"] == "F_INT_0001,F_INT_0002"
        assert [r["data"] for m, _, r in seen if m == "upload"] == [blob, b"synthetic-second-upload"]
    # the exact verified bytes hit the external upload URL
    raw = next(r for m, _, r in seen if m == "upload")
    assert raw["data"] == blob
    # every part journaled its own delivered receipt with a remote id
    rows = [r for rs in journal.scan(dirs["state"]).values() for r in rs
            if r.get("phase") == "receipt" and r.get("part_id")]
    assert {r["part_id"] for r in rows} == ({"thread", "body:0001", "body:0002", "attach:0001"}
                                             | ({"attach:0002", "file_group"} if grouped else set()))
    assert all(row["result"] == "delivered" for row in rows)
    results = [r for rs in journal.scan(dirs["state"]).values() for r in rs
               if r.get("phase") == "result" and r.get("part_id")]
    assert all(row["result"] == "delivered" and isinstance(row.get("remote_id"), str)
               and row["remote_id"] for row in results)
    if grouped:
        assert next(row["remote_id"] for row in results if row["part_id"] == "file_group") == root_ts


def test_real_sdk_keeps_a_late_post_in_its_existing_thread_once(tmp_path, monkeypatch):
    """Keep a late post in its thread and rebind a retry without broadcasting."""
    from adapters.common import registry
    from adapters.slack import paths as slack_paths
    from adapters.slack.delivery import (
        DeliveryWorker, SlackCardAdapter)
    from plugins.platforms.slack.adapter import SlackAdapter
    from slack_sdk.web import async_base_client
    from slack_sdk.web.async_client import AsyncWebClient

    monkeypatch.setattr(socket.socket, "connect",
                        lambda *_: (_ for _ in ()).throw(
                            AssertionError("no network in integration test")))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    root_ts = "1790000000.000001"           # the card posted days earlier
    replies, seen = [], []

    async def fake_http(**request):
        method = request["api_url"].rsplit("/", 1)[-1]
        seen.append((method, request["retry_handlers"], request["req_args"]))
        if method == "auth.test":
            data = {"ok": True, "team_id": "T_SYNTHETIC",
                    "bot_id": "B_INT", "user_id": "U_BOT"}
        elif method == "chat.postMessage":
            js = request["req_args"]["json"]
            ts = f"1790000000.{len(seen):06d}"
            replies.append({"ts": ts, "text": js["text"], "bot_id": "B_INT",
                            "thread_ts": js["thread_ts"]})
            data = {"ok": True, "channel": js["channel"], "ts": ts}
        elif method == "conversations.replies":
            data = {"ok": True, "messages": [
                {"ts": root_ts, "text": "<card>", "bot_id": "B_INT"},
                *replies]}
        else:
            data = {"ok": True}
        return {"data": data, "headers": {}, "status_code": 200}

    monkeypatch.setattr(async_base_client, "_request_with_session", fake_http)
    client = AsyncWebClient(token="bot-synthetic")
    native_adapter = object.__new__(SlackAdapter)
    native_adapter._team_clients = {"T_SYNTHETIC": client}
    native_adapter._channel_team = {}
    native_adapter._app = SimpleNamespace(client=object())
    adapter = SlackCardAdapter(
        native_adapter._app, native_adapter=native_adapter,
        team_id="T_SYNTHETIC", application_id="A_SYNTHETIC",
        channel_id="C_SYNTHETIC", profile="cco")
    scope = {"transport": "slack", "profile": "cco",
             "application_id": "A_SYNTHETIC", "team_id": "T_SYNTHETIC",
             "channel_id": "C_SYNTHETIC"}
    root = tmp_path / "mcs-data"
    for name in ("slack_render", "flags", "cmd_int", "cmd_results"):
        (root / name).mkdir(parents=True)
    dirs = slack_paths.ensure_dirs(str(root))
    worker = DeliveryWorker(
        sender=adapter, settings=scope, root=str(root),
        reg=registry.Registry(dirs["state"], scope=scope),
        worker_id=registry.new_worker_id(), log=lambda *_a, **_k: None)
    spec = _spec()
    spec["op"] = "update"
    spec["delivery"].update(scope)
    part = {"part_id": "body:0002", "kind": "body_part", "name": "m:202#1"}
    text = "synthetic late reply body"

    async def send_twice():
        assert await adapter.bind()
        first = await worker._body_part(
            spec, text, {"thread_id": root_ts, "history": None,
                         "consumed": set()}, part)
        again = await worker._body_part(
            spec, text, {"thread_id": root_ts, "history": None,
                         "consumed": set()}, part)
        return first, again

    first, again = asyncio.run(send_twice())
    posts = [r for m, _, r in seen if m == "chat.postMessage"]
    assert len(posts) == 1
    assert posts[0]["json"]["thread_ts"] == root_ts
    assert posts[0]["json"].get("reply_broadcast", False) is False
    assert first == {"result": "delivered", "remote_id": replies[0]["ts"]}
    assert again == first                    # re-bound, never re-posted
    assert all(handlers == [] for m, handlers, _ in seen if m != "auth.test")

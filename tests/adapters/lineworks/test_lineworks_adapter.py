"""Synthetic LINE WORKS callback, human approval and durable delivery regressions."""
import notify_part_chunks
import asyncio
import copy
import fcntl
import hashlib
import io
import json
import os
import threading
import time
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import ledger
import notify_cards
import notify_cmds
import pytest
from adapters.lineworks import __main__ as cli
from adapters.lineworks import cards, config, delivery, server
from adapters.lineworks.client import ClientError, valid_filename
from adapters.common import envelopes, paths, registry
from notify_render import display_text
from present_lineworks import card_split
from notify_testkit import NOW, _dispatch, _intent, _latest_render, _seed_thread
from slack_card_testkit import _spec
from lineworks_testkit import (CONFIG, SCOPE, SECONDARY, SECRET, TOKEN, FakeClient,
                               _seal, _worker, command_files, event, inbox,
                               overflow_spec, raw, signature, world)


def test_callback_verified_before_durable_ack_deduplicates_and_removes_input(tmp_path):
    box = inbox(tmp_path)
    body = raw(event())
    assert box.accept(body, signature(body), SCOPE["application_id"]) == 200
    pending = box.pending()
    assert len(pending) == 1 and pending[0].read_bytes() == body
    assert pending[0].stat().st_mode & 0o777 == 0o600
    working, accepted = box.take(pending[0])
    assert accepted == event()
    assert box.accept(body, signature(body), SCOPE["application_id"]) == 200
    assert box.pending() == []
    box.finish(working, "processed")
    assert not working.exists()
    assert json.loads(working.with_suffix(".done").read_text()) == {"result": "processed"}
    assert "合成入力" not in working.with_suffix(".done").read_text()
    assert box.accept(body, signature(body), SCOPE["application_id"]) == 200
    assert box.pending() == []


@pytest.mark.parametrize("replacement", ["bad-signature", "bad-bot"])
def test_callback_wrong_signature_or_bot_never_queues(tmp_path, replacement):
    box, body = inbox(tmp_path), raw(event())
    sig, bot = signature(body), SCOPE["application_id"]
    if replacement == "bad-signature":
        sig = "a" * 44
    else:
        bot = "9999"
    assert box.accept(body, sig, bot) == 403
    assert box.pending() == []


@pytest.mark.parametrize("changes", [{"user": "foreign"}, {"channel": "foreign-room"},
                                      {"domain": 999}, {"domain": True},
                                      {"timestamp": NOW - 601}, {"timestamp": NOW + 61}])
def test_callback_scope_and_freshness_fail_closed(tmp_path, changes):
    box, body = inbox(tmp_path), raw(event(**changes))
    assert box.accept(body, signature(body), SCOPE["application_id"]) == 403
    assert box.pending() == []


@pytest.mark.parametrize("body", [b'{"source":{},"source":{}}', b"[]", b"{", b"\xff",
                                  b"[" * 2000 + b"]" * 2000])
def test_callback_malformed_duplicate_key_and_deep_json_never_queues(tmp_path, body):
    box = inbox(tmp_path)
    assert box.accept(body, signature(body), SCOPE["application_id"]) == 400
    assert box.pending() == []


def test_callback_full_queue_does_not_ack_undurable_new_event(tmp_path):
    box = inbox(tmp_path)
    for index in range(250):
        (box.directory / f"synthetic-{index}.json").write_text("{}")
    body = raw(event())
    assert box.accept(body, signature(body), SCOPE["application_id"]) == 503
    assert not (box.directory / (hashlib.sha256(body).hexdigest() + ".json")).exists()


def test_callback_http_checks_headers_lengths_path_and_bounds_without_socket(monkeypatch, tmp_path):
    box = inbox(tmp_path)
    monkeypatch.setattr(server, "HTTPServer", lambda bind, handler: SimpleNamespace(handler=handler, bind=bind))
    http = server.callback_server(box)
    assert http.bind == ("127.0.0.1", 8788)
    body = raw(event())

    def request(*, path="/lineworks/callback", extra=None, payload=body):
        handler = object.__new__(http.handler)
        handler.path, handler.rfile = path, io.BytesIO(payload)
        handler.headers = Message()
        for key, value in (("Content-Length", str(len(body))), ("Content-Type", "application/json"),
                           ("X-WORKS-Signature", signature(body)), ("X-WORKS-BotId", "2000001")):
            handler.headers[key] = value
        for key, value in extra or []:
            handler.headers[key] = value
        statuses = []
        handler.send_response = statuses.append
        handler.send_header = lambda *args: None
        handler.end_headers = lambda: None
        handler.do_POST()
        return statuses[0]

    assert request() == 200
    assert request(path="/wrong") == 404
    assert request(extra=[("Content-Length", "1")]) == 400
    assert request(extra=[("X-WORKS-Signature", signature(body))]) == 400
    assert request(extra=[("Transfer-Encoding", "chunked")]) == 400
    assert request(payload=body[:-1]) == 400
    with pytest.raises(ValueError, match="loopback"):
        server.callback_server(box, host="0.0.0.0")


def test_request_uses_private_dm_form_and_explicit_owner_confirmation(tmp_path):
    w = world(tmp_path)

    async def scenario():
        click = event(postback="mcs:a:" + TOKEN)
        await w.actions.handle(click)
        await w.actions.handle(click)
        commands = command_files(w)
        assert len(commands) == 1 and commands[0]["op"] == "notification"
        env = commands[0]
        result = {"request_id": env["request_id"], "outcome": "applied", "modal": True,
                  "action": "request", "params": {"project_id": 1}, "form": {}}
        paths.atomic_write(str(Path(w.dirs["cmd_results"]) / (paths.safe_name(env["request_id"]) + ".json")), raw(result))
        await w.actions.sweep_followups()
        assert w.client.calls and all(call[2] == {"user_id": "operator", "channel_id": None}
                                     for call in w.client.calls)
        # A room message can never provide private-form input.
        await w.actions.handle(event(text="ignored-shared-room-input"))
        session = w.reg.modal("lw-form-" + envelopes.actor_hash("lineworks:40029600:operator"))
        assert session["index"] == 0
        for value in ("完全合成タスク", "なし", "なし", "合成の確認理由"):
            await w.actions.handle(event(text=value, channel=None))
        assert len(command_files(w)) == 1
        confirms = w.reg._data["pending_confirms"]
        assert len(confirms) == 1
        cid, pending = next(iter(confirms.items()))
        assert pending["payload"]["human_confirmed"] is True
        await w.actions.handle(event(postback="mcs:c:" + cid, user="other", channel=None))
        assert len(command_files(w)) == 1
        await w.actions.handle(event(postback="mcs:c:" + cid, channel=None))
        await w.actions.handle(event(postback="mcs:c:" + cid, channel=None))
        human = [c for c in command_files(w) if c.get("cmd") == "request.create"]
        assert len(human) == 1 and human[0]["reason"] == "合成の確認理由"
        assert human[0]["project_id"] == 1 and human[0]["source_message_id"] == 100
        assert human[0]["source_hash"] == "a" * 64

    asyncio.run(scenario())


@pytest.mark.parametrize("gate", ["off", "restore", "foreign-project", "foreign-user"])
def test_interaction_late_safety_gates_prevent_enqueue(tmp_path, gate):
    w = world(tmp_path)
    if gate == "off":
        (w.data / "flags" / "notify.json").write_text('{"interactive":false,"transport":"lineworks"}')
    elif gate == "restore":
        (w.data / "restore_pending.json").write_text("{}")
    elif gate == "foreign-project":
        w.settings["project_ids"] = {2}
    user = "intruder" if gate == "foreign-user" else "operator"
    asyncio.run(w.actions.handle(event(postback="mcs:a:" + TOKEN, user=user)))
    assert command_files(w) == []
    if gate in ("off", "restore", "foreign-user"):
        assert w.client.calls == []


@pytest.mark.parametrize("state", ["expired", "cancelled", "scope-changed"])
def test_confirmation_expiry_cancel_and_scope_change_prevent_human_command(tmp_path, state):
    w = world(tmp_path)
    cid = "d" * 16
    payload = envelopes.request_create("lineworks:40029600:operator",
        {"project_id": 1, "source_message_id": 100, "source_hash": "a" * 64},
        {"title": "完全合成", "reason": "合成理由"})
    w.reg.put_confirm(cid, {"token": TOKEN, "actor": "lineworks:40029600:operator",
                           "origin": {**SCOPE, "message_id": "lw:" + "c" * 32}, "payload": payload})
    if state == "expired":
        w.reg._data["pending_confirms"][cid]["expires"] = 0
    elif state == "scope-changed":
        w.settings["project_ids"] = {2}
    asyncio.run(w.actions.handle(event(postback="mcs:c:" + cid + (":cancel" if state == "cancelled" else ""),
                                      channel=None)))
    assert command_files(w) == []


def test_mytasks_collects_display_name_privately_and_preserves_project_scope(tmp_path):
    w = world(tmp_path, action="mytasks")

    async def scenario():
        await w.actions.handle(event(postback="mcs:a:" + TOKEN))
        assert command_files(w) == []
        assert w.client.calls[0][2]["user_id"] == "operator"
        await w.actions.handle(event(text="合成職員名", channel=None))
        commands = command_files(w)
        assert len(commands) == 1
        assert commands[0]["input"] == {"name": "合成職員名", "projects": [1]}
        assert commands[0]["actor"] == "lineworks:40029600:operator"
        assert commands[0]["origin"]["message_id"].startswith("lw:")

    asyncio.run(scenario())


def test_local_check_validates_protected_credentials_without_network(monkeypatch, tmp_path):
    (tmp_path / "config.json").write_text(json.dumps(CONFIG))
    data = tmp_path / "data"
    data.mkdir()
    key = tmp_path / "private-synthetic.pem"
    key.write_text("synthetic-not-real-key")
    key.chmod(0o600)
    saved = {"bot_id": "2000001", "bot_secret": SECRET, "client_id": "synthetic",
             "client_secret": "synthetic-secret", "service_account": "synthetic@example.invalid",
             "private_key_path": str(key)}
    path = config.credentials_path(tmp_path)
    path.write_text(json.dumps(saved))
    path.chmod(0o600)
    signed = []
    monkeypatch.setattr(cli, "_sign", lambda body, path, timeout: signed.append((body, path)) or b"x")
    assert cli.check(tmp_path) == 0
    assert signed == [(b"mcs-local-key-check", str(key))]
    path.chmod(0o644)
    with pytest.raises(ClientError, match="lineworks_credentials_invalid"):
        cli.check(tmp_path)
    path.chmod(0o600)
    for secret in ("synthetic\x7fsecret", "synthetic\ud800secret"):
        path.write_text(json.dumps({**saved, "bot_secret": secret}))
        with pytest.raises(ClientError, match="lineworks_credentials_invalid"):
            cli.check(tmp_path)
    assert signed == [(b"mcs-local-key-check", str(key))]


@pytest.mark.parametrize("interactive", ["off", "slack", "discord"])
def test_text_send_and_check_keep_lineworks_scope_when_interactive_is_inactive(
        monkeypatch, tmp_path, interactive):
    cfg = copy.deepcopy(CONFIG)
    cfg["notify"]["interactive"] = interactive
    if interactive != "off":
        cfg["notify"][interactive] = {
            "profile": "synthetic", "application_id": "synthetic-app",
            "team_id" if interactive == "slack" else "guild_id": "synthetic-tenant",
            "channel_id": "synthetic-room",
        }
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    client = FakeClient()
    client.credentials = SimpleNamespace(private_key_path="synthetic-key-path")
    monkeypatch.setattr(cli, "load_credentials", lambda *_: (client, SECRET))
    signed = []
    monkeypatch.setattr(cli, "_sign", lambda *args: signed.append(args) or b"synthetic")
    assert config.settings(tmp_path, require_interactive=False)["channel_id"] == SCOPE["channel_id"]
    with pytest.raises(ClientError, match="lineworks_configuration_invalid"):
        asyncio.run(cli.serve(tmp_path, 8788))
    assert signed == [] and client.calls == []
    assert cli.check(tmp_path) == 0
    assert len(signed) == 1 and client.calls == []
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw({"text": "合成通知"}))))
    with pytest.raises(ClientError, match="destination_not_configured"):
        cli.send(tmp_path, "lineworks:foreign")
    assert client.calls == []
    assert cli.send(tmp_path, "lineworks:" + SCOPE["channel_id"]) == 0
    assert client.calls == [("message", {"type": "text", "text": "合成通知"},
                             {"channel_id": SCOPE["channel_id"]})]


@pytest.mark.parametrize("problem", ["missing", "users", "projects", "unknown_mode"])
def test_text_mode_still_requires_a_complete_valid_lineworks_connection(tmp_path, problem):
    cfg = copy.deepcopy(CONFIG)
    cfg["notify"]["interactive"] = "off"
    if problem == "missing":
        del cfg["notify"]["lineworks"]
    elif problem == "unknown_mode":
        cfg["notify"]["interactive"] = "synthetic-unknown-mode"
    else:
        cfg["notify"]["lineworks"]["allowed_user_ids" if problem == "users" else "project_ids"] = []
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    with pytest.raises(ClientError, match="lineworks_configuration_invalid"):
        config.settings(tmp_path, require_interactive=False)


def test_initialize_preserves_credentials_created_during_interactive_entry(monkeypatch, tmp_path, capsys):
    w = world(tmp_path)
    (tmp_path / "config.json").write_text(json.dumps(CONFIG))
    key = tmp_path / "private-synthetic.pem"
    key.write_text("synthetic-not-real-key")
    key.chmod(0o600)
    path = config.credentials_path(tmp_path)
    concurrent = raw({"bot_id": "2000001", "bot_secret": "concurrent-synthetic",
                      "client_id": "concurrent-synthetic", "client_secret": "concurrent-synthetic",
                      "service_account": "concurrent@example.invalid", "private_key_path": str(key)})
    entries = iter(("entry-synthetic", "entry-secret", "entry@example.invalid", SECRET))
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: next(entries))
    monkeypatch.setattr("builtins.input", lambda _: str(key))
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))

    def concurrent_creation(*args):
        path.write_bytes(concurrent)
        path.chmod(0o600)
        return b"synthetic-signature"

    monkeypatch.setattr(cli, "_sign", concurrent_creation)
    assert cli.main(["init", "--root", str(tmp_path)]) == 1
    assert path.read_bytes() == concurrent
    assert capsys.readouterr().err.strip() == "local_configuration_error"
    assert w.client.calls == []


@pytest.mark.parametrize("error, expected", [(ClientError("transport_unknown"), "unknown"),
                                            (ClientError("http_error", 500), "unknown"),
                                            (ClientError("http_error", 403), "not_sent"),
                                            (ClientError("rate_limited", 429), "not_sent")])
def test_sender_unknown_and_explicit_rejection_are_single_attempt(tmp_path, error, expected):
    w = world(tmp_path)
    spec = copy.deepcopy(_spec())
    spec["schema"] = "mcs-card-render/v3"
    spec["delivery"].pop("guild_id")
    spec["delivery"].update(SCOPE)
    w.client.error = error
    outcome = asyncio.run(w.sender.perform(spec))
    assert outcome["result"] == expected and len(w.client.calls) == 1


def test_verified_attachment_mapping_and_corruption_never_sends(tmp_path):
    w = world(tmp_path)
    worker = delivery.DeliveryWorker(sender=w.sender, settings=w.settings, root=str(w.data),
                                     reg=w.reg, worker_id="synthetic", log=lambda *a, **kw: None)
    (w.data / "attachments").mkdir(exist_ok=True)
    attachment = w.data / "attachments" / "sealed.txt"
    attachment.write_bytes(b"synthetic-sealed")
    part = {"kind": "attachment_part", "part_id": "attachment:1", "path": str(attachment),
            "name": "sealed.txt", "bytes": 16, "sha256": hashlib.sha256(b"synthetic-sealed").hexdigest()}
    claim = {"spec": {"delivery_id": "synthetic", "delivery": {**SCOPE, "route_epoch": 1}}}
    outcome = asyncio.run(worker._perform_part(claim, part, {}))
    assert outcome == {"result": "delivered", "remote_id": "uploaded-synthetic"}
    assert [c[0] for c in w.client.calls] == ["upload", "message"]
    assert w.client.calls[1][1] == {"type": "file", "fileId": "uploaded-synthetic"}
    w.client.calls.clear()
    attachment.write_bytes(b"tampered")
    assert asyncio.run(worker._perform_part(claim, part, {}))["error_code"] == "attachment_mismatch"
    assert w.client.calls == []


def test_card_shows_quick_buttons_the_menu_and_link_in_fixed_order():
    """As on Slack: 確認する・担当する are card buttons; タスク作成 and the other
    operations sit behind 操作を選ぶ…."""
    spec = overflow_spec()
    cards.validate(spec)  # no actions#N parts are planned any more
    content = cards.render(spec)
    actions = [button["action"] for button in content["contents"]["footer"]["contents"]]
    assert [a["label"] for a in actions] == ["確認する", "担当する", "操作を選ぶ…", "MCSで開く"]
    assert actions[3] == {"type": "uri", "label": "MCSで開く",
                          "uri": "https://example.invalid/mcs"}
    assert [b["id"] for b in cards.secondary(spec)] == [*SECONDARY, "request"]


def test_a_card_without_the_menu_button_keeps_its_operations_on_the_card():
    spec = overflow_spec()
    for row in spec["parts"]["action_rows"]:
        row[:] = [b for b in row if b["id"] != "more"]
    assert [a["label"] for a in cards.action_buttons(spec)] == ["確認する", "担当する", "タスク作成", "MCSで開く"]


_THREAD_PART = {"part_id": "thread", "kind": "thread", "index": 99, "name": "合成",
                "sha256": hashlib.sha256("合成".encode()).hexdigest()}


def _display_overflow_spec():
    spec = overflow_spec()
    parts = spec["parts"]
    parts["containers"][1]["text"] = "\n".join(["合成行" + "x" * 95] * 16)
    head, rest = card_split(display_text(parts))
    tails = notify_part_chunks.split_body_chunks(rest)
    _seal(spec, tails, [f"display#{i}" for i in range(1, len(tails) + 1)])
    parts["manifest"].append(_THREAD_PART)
    return spec, head, tails


def test_display_overflow_uses_line_boundary_split_and_exact_tail():
    spec, head, tails = _display_overflow_spec()
    cards.validate(spec)
    assert cards.render(spec)["contents"]["body"]["contents"][0]["text"] == head and head.endswith("\n↓ 続き")
    assert len(head) <= 1000
    parts = spec["parts"]
    parts["thread_body_parts"][0] = tails[0][:-1]
    parts["manifest"][1].update(bytes=len(tails[0][:-1].encode()),
                                sha256=hashlib.sha256(tails[0][:-1].encode()).hexdigest())
    with pytest.raises(ValueError, match="lineworks_display_overflow_mismatch"):
        cards.validate(spec)
    del parts["manifest"][1:]
    del parts["thread_body_parts"][:]
    parts["manifest"].append(_THREAD_PART)
    with pytest.raises(ValueError, match="lineworks_display_overflow_missing"):
        cards.validate(spec)


def test_legacy_hold_display_overflow_revalidates_the_stored_tail():
    spec = overflow_spec()
    parts = spec["parts"]
    states = dict.fromkeys(("anthropic", "openai", "jev", "local"), "unknown")
    progress = {"proof_version": 1, "percent": 45, "stage": "sources", "held": True,
                "source_sig": "a" * 64, "observed_at": 1.0}
    header = {"type": "text", "provider_scope": "header", "provider_states": states,
              "visible_providers": ["jev", "local"], "provider_sequence": None,
              "processing_status": "processing", "context_progress": progress,
              "text": "解析中 · 👤 45% 保留 · Jev 不明 · 💻 不明"}
    parts["provider_states_version"] = 4
    parts["processing_display_version"] = 3
    parts["containers"][1:2] = [header, {"type": "text", "text": "\n".join(["合成行" + "x" * 95] * 16)}]
    legacy = display_text(parts)
    assert "👤 45% 保留" in legacy
    head, rest = card_split(legacy)
    tails = notify_part_chunks.split_body_chunks(rest)
    assert rest and tails
    _seal(spec, tails, [f"display#{i}" for i in range(1, len(tails) + 1)])
    from adapters.common.spec import card_part_payload
    payload = envelopes.canonical(card_part_payload(parts))
    parts["manifest"][0].update(bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest())
    parts["manifest"].append(_THREAD_PART)
    assert cards.validate(spec) is spec
    assert card_split(display_text(parts)) == (head, rest)


def test_scope_api_lock_prevents_parallel_cli_wire(tmp_path):
    w = world(tmp_path)
    with delivery.api_lock(str(w.data)):
        with pytest.raises(ClientError, match="sender_busy"):
            w.sender.send({"type": "text", "text": "合成"})
    assert w.client.calls == []


def test_rate_limit_cooldown_is_shared_by_a_new_sender_process(tmp_path, monkeypatch):
    w = world(tmp_path)
    now = [100.0]
    monkeypatch.setattr(delivery.time, "time", lambda: now[0])
    w.client.error = ClientError("rate_limited", 429)
    with pytest.raises(ClientError, match="rate_limited"):
        w.sender.send({"type": "text", "text": "合成"})
    w.client.error = None
    resumed = delivery.Sender(w.client, w.settings, str(w.data))
    now[0] = 159
    with pytest.raises(ClientError, match="rate_limited"):
        resumed.send({"type": "text", "text": "合成"})
    assert len(w.client.calls) == 1
    now[0] = 160
    resumed.send({"type": "text", "text": "合成"})
    assert len(w.client.calls) == 2


def test_changed_route_epoch_blocks_card_parts_and_private_answers(tmp_path):
    w = world(tmp_path)
    spec = overflow_spec()
    flags = json.loads((w.data / "flags" / "notify.json").read_text())
    flags["route_epoch"] = 2
    (w.data / "flags" / "notify.json").write_text(json.dumps(flags))
    worker = delivery.DeliveryWorker(sender=w.sender, settings=w.settings, root=str(w.data),
                                     reg=w.reg, worker_id="synthetic", log=lambda *a, **kw: None)
    assert asyncio.run(w.sender.perform(spec))["error_code"] == "scope_mismatch"
    assert asyncio.run(worker._perform_part({"spec": spec}, spec["parts"]["manifest"][1],
                                          {"card_message_id": "lw:" + "c" * 32}))["error_code"] == "scope_mismatch"
    asyncio.run(w.actions._say("operator", "合成の個別回答"))
    assert w.client.calls == []
    assert w.actions._pinned(TOKEN, "lineworks:40029600:operator") is None


@pytest.mark.parametrize("op", ["update", "revoke"])
def test_unknown_update_keeps_old_buttons_while_revoke_retires_them(tmp_path, op):
    w = world(tmp_path)
    spec = overflow_spec()
    spec["op"] = op
    spec["delivery"]["message_id"] = "lw:" + "c" * 32
    w.reg.put_tokens({TOKEN: {**w.reg.token(TOKEN), "card_key": spec["card_key"]}})
    actor, cid = "lineworks:40029600:operator", "a" * 16
    w.reg.put_confirm(cid, {"actor": actor, "token": TOKEN, "origin": SCOPE,
                           "payload": {"project_id": 1}})
    worker = delivery.DeliveryWorker(sender=w.sender, settings=w.settings, root=str(w.data),
                                     reg=w.reg, worker_id="synthetic", log=lambda *a, **kw: None)
    w.client.error = ClientError("transport_unknown")
    assert asyncio.run(worker._perform({"spec": spec}))["result"] == "unknown"
    assert (w.reg.token(TOKEN) is None) is (op == "revoke")
    resumed = registry.Registry(w.dirs["state"], scope=w.settings)
    resumed.reload()
    assert (resumed.token(TOKEN) is None) is (op == "revoke")
    w.client.error = None
    if op == "revoke":
        asyncio.run(w.actions._confirm(cid, False, "operator", actor))
        assert command_files(w) == []
    else:
        assert resumed.confirm(cid)["token"] == TOKEN


def test_followup_round_robin_does_not_starve_ready_answer_after_32_pending(tmp_path, monkeypatch):
    w = world(tmp_path, action="body")
    actor = "lineworks:40029600:operator"
    for i in range(33):
        w.reg.put_followup(f"synthetic-{i}", {"user": "operator", "actor": actor,
                          "token": TOKEN, "kind": "action"})
    examined = []

    def read_result(directory, cid):
        examined.append(cid)
        return {"outcome": "applied"} if cid == "synthetic-32" else None

    monkeypatch.setattr(paths, "read_result", read_result)
    asyncio.run(w.actions.sweep_followups())
    asyncio.run(w.actions.sweep_followups())
    assert "synthetic-32" in examined
    assert w.reg.followup("synthetic-32") is None
    assert len(w.client.calls) == 1


def test_callback_crash_fence_never_requeues_and_status_exposes_only_counts(tmp_path, capsys):
    w = world(tmp_path)
    (tmp_path / "config.json").write_text(json.dumps(CONFIG))
    box = server.CallbackInbox(Path(w.dirs["state"]) / "callbacks", w.settings, SECRET,
                                clock=lambda: NOW)
    body = raw(event(text="SYNTHETIC-PRIVATE-INPUT"))
    assert box.accept(body, signature(body), SCOPE["application_id"]) == 200
    box.take(box.pending()[0])
    resumed = server.CallbackInbox(box.directory, w.settings, SECRET, clock=lambda: NOW)
    assert resumed.pending() == []
    assert cli.main(["status", "--root", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert json.loads(output) == {"unknown_callbacks": 1, "pending_callbacks": 0}
    assert "SYNTHETIC-PRIVATE-INPUT" not in output and SECRET not in output


@pytest.mark.parametrize("receipt", [b"{", b"[]", b"\xff", b'{"result":"unexpected"}',
                                     b'{"result":"processed","padding":"' + b"x" * 256 + b'"}'])
def test_damaged_callback_receipt_does_not_block_later_input_or_allow_replay(
        tmp_path, capsys, receipt):
    import os

    w = world(tmp_path)
    (tmp_path / "config.json").write_text(json.dumps(CONFIG))
    box = server.CallbackInbox(Path(w.dirs["state"]) / "callbacks", w.settings, SECRET,
                                clock=lambda: NOW)
    old_body = raw(event(text="SYNTHETIC-OLD-INPUT"))
    marker = box.directory / (hashlib.sha256(old_body).hexdigest() + ".done")
    marker.write_bytes(receipt)
    os.utime(marker, (NOW - 1201, NOW - 1201))
    new_body = raw(event(text="SYNTHETIC-NEW-INPUT"))
    assert box.accept(new_body, signature(new_body), SCOPE["application_id"]) == 200

    box.expire()
    assert marker.read_bytes() == receipt
    assert box.accept(old_body, signature(old_body), SCOPE["application_id"]) == 200
    assert len(box.pending()) == 1
    working, accepted = box.take(box.pending()[0])
    assert accepted == event(text="SYNTHETIC-NEW-INPUT")
    box.finish(working, "processed")
    assert cli.main(["status", "--root", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert json.loads(output) == {"unknown_callbacks": 1, "pending_callbacks": 0}
    assert "SYNTHETIC" not in output and SECRET not in output


@pytest.mark.parametrize("bad", [None, "destination", "outside", "filename", "files_shape"])
def test_raw_text_cli_prevalidates_and_sends_sealed_files_once(monkeypatch, tmp_path, bad):
    w = world(tmp_path)
    (tmp_path / "config.json").write_text(json.dumps(CONFIG))
    attachment_dir = w.data / "attachments"
    attachment_dir.mkdir()
    path = attachment_dir / "fixture.txt"
    path.write_bytes(b"synthetic-sealed")
    if bad == "outside":
        path = tmp_path / "outside.txt"
        path.write_bytes(b"synthetic-sealed")
    payload = {"text": "合成通知", "files": [{"path": str(path), "name": "bad\nname" if bad == "filename" else "fixture.txt",
              "bytes": 16, "sha256": hashlib.sha256(b"synthetic-sealed").hexdigest()}]}
    if bad == "files_shape":
        payload["files"] = 0
    monkeypatch.setattr(cli, "load_credentials", lambda *args: (w.client, SECRET))
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw(payload))))
    target = "lineworks:foreign" if bad == "destination" else "lineworks:" + SCOPE["channel_id"]
    if bad:
        with pytest.raises(ClientError):
            cli.send(tmp_path, target)
        assert w.client.calls == []
    else:
        assert cli.send(tmp_path, target) == 0
        assert [c[0] for c in w.client.calls] == ["message", "upload", "message"]
        assert w.client.calls[2][1] == {"type": "file", "fileId": "uploaded-synthetic"}


def test_runner_grant_delivers_complete_card_body_with_logical_binding(tmp_path, monkeypatch):
    monkeypatch.setattr(notify_cards.time, "time", lambda: NOW)
    data = tmp_path / "data"
    data.mkdir()
    led = ledger.Ledger(str(data / "ledger.db"))
    try:
        _seed_thread(led)
        body = "PRIVATE-FULL-SYNTHETIC-MESSAGE-" * 120
        led.db.execute("UPDATE messages SET body_text=? WHERE message_id=100", (body,))
        led.db.commit()
        assert _dispatch(led, _intent(led), CONFIG)["dispatched"]
        w = world(tmp_path)
        worker = delivery.DeliveryWorker(sender=w.sender, settings=w.settings, root=str(data),
                                         reg=w.reg, worker_id=registry.new_worker_id(), log=lambda *a, **kw: None)
        spec = json.loads(_latest_render(led)["spec_json"])
        cards.validate(spec)

        async def scenario():
            assert worker.acquire_scope_lock()
            try:
                await worker.tick()
                assert w.client.calls == []
                result = {"errors": []}
                notify_cmds.drain_int_commands(led, result, CONFIG, str(data))
                assert result["errors"] == []
                await worker.tick()
                result = {"errors": []}
                notify_cmds.drain_int_commands(led, result, CONFIG, str(data))
                assert result["errors"] == []
                calls = len(w.client.calls)
                await worker.tick()
                assert len(w.client.calls) == calls
            finally:
                worker.release_scope_lock()

        asyncio.run(scenario())
        assert w.client.calls[0][1]["type"] == "flex"
        assert body not in json.dumps(w.client.calls[0], ensure_ascii=False)
        sent_chunks = [c[1]["text"] for c in w.client.calls if c[1]["type"] == "text"]
        names = [p["name"] for p in spec["parts"]["manifest"] if p["kind"] == "body_part"]
        assert sent_chunks == [delivery.chunk_text(spec, name, chunk) for name, chunk
                               in zip(names, spec["parts"]["thread_body_parts"], strict=True)]
        assert sent_chunks[0].startswith("↳ ")
        assert body in "".join(spec["parts"]["thread_body_parts"])
        row = led.db.execute("SELECT delivery_state,thread_state FROM notification_cards").fetchone()
        assert row[:] == ("delivered", "created")
        assert _latest_render(led)["parts_state"] == "complete"
        assert all(ctx["message_id"].startswith("lw:") for ctx in w.reg._data["tokens"].values())
    finally:
        led.close()


def test_card_lost_ack_is_journaled_unknown_and_never_reposted(tmp_path, monkeypatch):
    monkeypatch.setattr(notify_cards.time, "time", lambda: NOW)
    data = tmp_path / "data"
    data.mkdir()
    led = ledger.Ledger(str(data / "ledger.db"))
    try:
        _seed_thread(led)
        assert _dispatch(led, _intent(led), CONFIG)["dispatched"]
        w = world(tmp_path)
        w.client.error = ClientError("transport_unknown")
        worker = delivery.DeliveryWorker(sender=w.sender, settings=w.settings, root=str(data),
                                         reg=w.reg, worker_id=registry.new_worker_id(), log=lambda *a, **kw: None)

        async def scenario():
            assert worker.acquire_scope_lock()
            try:
                await worker.tick()
                notify_cmds.drain_int_commands(led, {"errors": []}, CONFIG, str(data))
                await worker.tick()
                result = {"errors": []}
                notify_cmds.drain_int_commands(led, result, CONFIG, str(data))
                assert result["errors"] == []
                assert len(w.client.calls) == 1
                assert led.db.execute("SELECT delivery_state FROM notification_cards").fetchone()[0] == "delivery_unknown"
                assert all(w.actions._pinned(token, "lineworks:40029600:operator") is None
                           for token in w.reg._data["tokens"] if token != TOKEN)
                await worker.tick()
                await worker.reconcile()
                await worker.tick()
                assert len(w.client.calls) == 1
            finally:
                worker.release_scope_lock()

        asyncio.run(scenario())
    finally:
        led.close()


def test_body_chunks_mark_only_multi_chunk_posts_and_card_continuations():
    spec = overflow_spec()
    spec["parts"]["manifest"] += [{"name": "m:7#1"}, {"name": "m:7#2"}]
    assert delivery.chunk_text(spec, "m:100#1", "↳ 合成\n本文") == "↳ 合成\n本文"
    assert delivery.chunk_text(spec, "m:7#1", "↳ 合成\n本文") == "↳ 合成（1/2）\n本文"
    assert delivery.chunk_text(spec, "m:7#2", "続き本文") == "↳ 続き（2/2）\n続き本文"
    assert delivery.chunk_text(spec, "display#1", "残り") == "↳ 続き\n残り"
    assert delivery.chunk_text(spec, "truncated#1", "省略") == "省略"


def test_identical_body_post_and_unavailable_attachment_caption(tmp_path):
    w = world(tmp_path)
    spec = overflow_spec()
    part = {**spec["parts"]["manifest"][1], "prior_remote_id": "lw:" + "e" * 32}
    ctx = {"card_message_id": "lw:" + "c" * 32}
    assert asyncio.run(_worker(w)._perform_part({"spec": spec}, part, ctx)) == {
        "result": "delivered", "remote_id": "lw:" + "e" * 32}
    assert w.client.calls == []
    gone = {"part_id": "attachment:1", "kind": "attachment_part", "name": "合成.jpg",
            "unavailable": True, "caption": "📎 合成.jpg — 取得失敗"}
    assert asyncio.run(_worker(w)._perform_part({"spec": spec}, gone, ctx))["result"] == "delivered"
    assert w.client.calls == [("message", {"type": "text", "text": "📎 合成.jpg — 取得失敗"},
                               {"user_id": None, "channel_id": SCOPE["channel_id"]})]


def test_revoke_notice_names_the_card(tmp_path):
    w = world(tmp_path)
    spec = {**overflow_spec(), "op": "revoke"}
    assert asyncio.run(w.sender.perform(spec))["result"] == "delivered"
    assert w.client.calls[0][1] == {"type": "text", "text": "⛔ 取り下げ済み\n💬 合成 患者 様（合成）"}


def test_more_opens_secondary_actions_in_dm_and_only_they_run_from_dm(tmp_path):
    w = world(tmp_path)
    spec = overflow_spec()
    assert asyncio.run(_worker(w)._perform({"spec": spec}))["result"] == "delivered"
    by_action = {ctx["action"]: t for t, ctx in w.reg._data["tokens"].items() if "card_key" in ctx}
    w.client.calls.clear()

    async def scenario():
        await w.actions.handle(event(postback="mcs:a:" + by_action["more"]))
        assert command_files(w) == []
        menus = [c[1] for c in w.client.calls]
        assert all(c[2] == {"user_id": "operator", "channel_id": None} for c in w.client.calls)
        assert [m["contents"]["body"]["contents"][0]["text"] for m in menus] == ["💬 合成 患者 様（合成）"] * 2
        offered = [a["action"]["postback"] for m in menus for a in m["contents"]["footer"]["contents"]]
        assert [len(m["contents"]["footer"]["contents"]) for m in menus] == [10, 2]
        assert offered == ["mcs:a:" + by_action[a] for a in (*SECONDARY, "request")]
        # A card-only token pressed from the 1:1 talk stays room-only.
        await w.actions.handle(event(postback="mcs:a:" + by_action["more"], channel=None))
        assert command_files(w) == []
        # 確認する is a card button: room-only, like the other card-only tokens.
        await w.actions.handle(event(postback="mcs:a:" + by_action["ack"], channel=None))
        assert command_files(w) == []
        await w.actions.handle(event(postback="mcs:a:" + by_action["ack"]))
        await w.actions.handle(event(postback="mcs:a:" + by_action["tasks"], channel=None))
        commands = command_files(w)
        assert sorted(c["token"] for c in commands) == sorted([by_action["ack"], by_action["tasks"]])

    asyncio.run(scenario())


# ---------- overflowing card revoke / card-only update ----------------------

def test_revoke_of_overflowing_card_passes_validation():
    spec, _head, _tails = _display_overflow_spec()
    spec["op"] = "revoke"
    spec["delivery"]["message_id"] = cards.logical_message_id(spec)
    parts = spec["parts"]
    del parts["manifest"][1:]  # the runner plans only the card part for revoke
    del parts["thread_body_parts"][:]
    assert cards.validate(spec) is spec


def test_card_only_update_of_overflowing_card_renders_truncated_head():
    spec, head, _tails = _display_overflow_spec()
    spec["op"] = "update"
    spec["delivery"]["message_id"] = cards.logical_message_id(spec)
    parts = spec["parts"]
    del parts["manifest"][1:]  # not in thread body: the runner plans the card only
    del parts["thread_body_parts"][:]
    assert cards.validate(spec) is spec
    text = cards.render(spec)["contents"]["body"]["contents"][0]["text"]
    assert text == head and len(text) <= 1000 and text.endswith("↓ 続き")


# ---------- thread parts: api.lock hold, captions, shared 429 cooldown ------

CTX = {"card_message_id": "lw:" + "c" * 32}


def test_body_part_waits_out_a_briefly_held_api_lock(tmp_path, monkeypatch):
    w = world(tmp_path)
    spec = overflow_spec()
    # A real worker retries only while the runner's sealed spec remains published.
    Path(w.dirs["render"], spec["delivery_id"] + ".json").write_bytes(envelopes.canonical(spec))
    part = spec["parts"]["manifest"][1]
    held, release = threading.Event(), threading.Event()

    def hold():
        with delivery.api_lock(str(w.data)):
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(5)

    async def first_retry_releases(_seconds):
        release.set()
        await asyncio.to_thread(holder.join, 5)

    monkeypatch.setattr(delivery.asyncio, "sleep", first_retry_releases)
    out = asyncio.run(_worker(w)._perform_part({"spec": spec}, part, CTX))
    assert out["result"] == "delivered"
    assert len(w.client.calls) == 1


def test_unavailable_caption_with_prior_id_is_not_reposted(tmp_path):
    w = world(tmp_path)
    gone = {"part_id": "attachment:1", "kind": "attachment_part", "name": "合成.jpg",
            "unavailable": True, "caption": "📎 合成.jpg — 取得失敗",
            "prior_remote_id": "lw:" + "f" * 32}
    assert asyncio.run(_worker(w)._perform_part({"spec": overflow_spec()}, gone, CTX)) == {
        "result": "delivered", "remote_id": "lw:" + "f" * 32}
    assert w.client.calls == []


def test_body_part_waits_out_the_shared_cooldown(tmp_path):
    w = world(tmp_path)
    spec = overflow_spec()
    # A real worker retries only while the runner's sealed spec remains published.
    Path(w.dirs["render"], spec["delivery_id"] + ".json").write_bytes(envelopes.canonical(spec))
    with open(os.path.join(w.dirs["state"], "rate-limit.json"), "w") as stream:
        json.dump({"until": time.time() + 0.2}, stream)
    out = asyncio.run(_worker(w)._perform_part({"spec": spec}, spec["parts"]["manifest"][1], CTX))
    assert out["result"] == "delivered"
    assert len(w.client.calls) == 1


def test_body_part_retries_a_wire_429_after_the_cooldown(tmp_path, monkeypatch):
    w = world(tmp_path)
    spec = overflow_spec()
    # A real worker retries only while the runner's sealed spec remains published.
    Path(w.dirs["render"], spec["delivery_id"] + ".json").write_bytes(envelopes.canonical(spec))
    now = [100.0]
    monkeypatch.setattr(delivery.time, "time", lambda: now[0])

    async def skip(seconds):
        now[0] += seconds
        w.client.error = None

    monkeypatch.setattr(delivery.asyncio, "sleep", skip)
    w.client.error = ClientError("rate_limited", 429)
    out = asyncio.run(_worker(w)._perform_part({"spec": spec}, spec["parts"]["manifest"][1], CTX))
    assert out["result"] == "delivered"
    assert len(w.client.calls) == 2


def test_card_keeps_local_cooldown_as_not_sent(tmp_path):
    w = world(tmp_path)
    with open(os.path.join(w.dirs["state"], "rate-limit.json"), "w") as stream:
        json.dump({"until": time.time() + 30}, stream)
    out = asyncio.run(w.sender.perform(overflow_spec()))
    assert out == {"result": "not_sent", "error_code": "rate_limited"} and w.client.calls == []


# ---------- card attachment upload name -------------------------------------

def test_attachment_name_is_cleaned_for_upload(tmp_path):
    w = world(tmp_path)
    w.sender.attachment(b"synthetic", 'dir/a"b\\c\x01.pdf')
    name = w.client.calls[0][2]
    assert name == "a_b_c_.pdf" and valid_filename(name)
    w.sender.attachment(b"synthetic", "dir/")
    assert w.client.calls[-2][2] == "file"


# ---------- text CLI exits 75 only when provably nothing was accepted -------

def _setup(monkeypatch, tmp_path, error=None):
    w = world(tmp_path)
    w.client.error = error
    (tmp_path / "config.json").write_text(json.dumps(CONFIG))
    monkeypatch.setattr(cli, "load_credentials", lambda *args: (w.client, SECRET))
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw({"text": "合成通知"}))))
    monkeypatch.setattr(cli, "SENDER_BUSY_WAIT", 0)
    return w


def _send(tmp_path):
    return cli.main(["send", "--root", str(tmp_path), "--to", "lineworks:" + SCOPE["channel_id"]])


def _hold_lock(w):
    fd = os.open(os.path.join(w.dirs["state"], "api.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def test_held_api_lock_exits_tempfail_without_sending(monkeypatch, tmp_path, capsys):
    w = _setup(monkeypatch, tmp_path)
    fd = _hold_lock(w)
    try:
        assert _send(tmp_path) == 75
    finally:
        os.close(fd)
    assert w.client.calls == [] and capsys.readouterr().err.strip() == "sender_busy"


def test_brief_api_lock_hold_is_waited_out(monkeypatch, tmp_path):
    w = _setup(monkeypatch, tmp_path)
    fd = _hold_lock(w)
    closed = False

    def release(_s):
        nonlocal closed
        if not closed:
            os.close(fd)
            closed = True

    monkeypatch.setattr(cli.time, "sleep", release)
    try:
        assert _send(tmp_path) == 0 and len(w.client.calls) == 1
    finally:
        release(0)


def test_cooldown_exits_tempfail_without_sending(monkeypatch, tmp_path):
    w = _setup(monkeypatch, tmp_path)
    with open(os.path.join(w.dirs["state"], "rate-limit.json"), "w") as stream:
        json.dump({"until": time.time() + 60}, stream)
    assert _send(tmp_path) == 75 and w.client.calls == []


@pytest.mark.parametrize("error, code", [(ClientError("http_error", 403), 75),
                                         (ClientError("rate_limited", 429), 75),
                                         (ClientError("http_error", 500), 1),
                                         (ClientError("transport_unknown"), 1)])
def test_first_post_reject_is_tempfail_but_unknown_stays_one(monkeypatch, tmp_path, error, code):
    w = _setup(monkeypatch, tmp_path, error)
    assert _send(tmp_path) == code and len(w.client.calls) == 1


def test_failure_after_text_accepted_stays_one(monkeypatch, tmp_path):
    w = _setup(monkeypatch, tmp_path)
    attachments = w.data / "attachments"
    attachments.mkdir()
    path = attachments / "fixture.txt"
    path.write_bytes(b"synthetic-sealed")
    import hashlib
    payload = {"text": "合成通知", "files": [{"path": str(path), "name": "fixture.txt", "bytes": 16,
                                          "sha256": hashlib.sha256(b"synthetic-sealed").hexdigest()}]}
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw(payload))))

    def reject(blob, name):
        raise ClientError("http_error", 403)

    w.client.upload_file = reject
    assert _send(tmp_path) == 1 and len(w.client.calls) == 1


@pytest.mark.parametrize("until", [10 ** 400, -(10 ** 400)], ids=["huge", "negative_huge"])
@pytest.mark.parametrize("part", [False, True], ids=["card", "part"])
def test_unrepresentable_cooldown_is_rejected_before_any_send(tmp_path, until, part):
    w = world(tmp_path)
    spec = overflow_spec()
    with open(os.path.join(w.dirs["state"], "rate-limit.json"), "w") as stream:
        json.dump({"until": until}, stream)
    if part:
        out = asyncio.run(_worker(w)._perform_part(
            {"spec": spec}, spec["parts"]["manifest"][1], CTX))
    else:
        out = asyncio.run(w.sender.perform(spec))
    assert out == {"result": "not_sent", "error_code": "rate_state_invalid"}
    assert w.client.calls == []


def test_update_header_accepts_valid_manifest_with_null_card_name():
    spec = overflow_spec()
    spec["op"] = "update"
    spec["delivery"]["message_id"] = cards.logical_message_id(spec)
    spec["parts"]["manifest"][0]["name"] = None
    for part in spec["parts"]["manifest"]:
        if part["kind"] == "body_part":
            part["prior_remote_id"] = "lw:" + "e" * 32
    assert cards.validate(spec) is spec
    assert delivery.chunk_text(spec, "m:100:header#1", "↳ 合成見出し") == "↳ 更新 合成見出し\n（本文は変更なし）"


def test_long_confirmation_preview_keeps_full_private_payload_and_final_buttons(tmp_path):
    w = world(tmp_path)
    values = ("合" * 996 + "内容末尾", "担" * 116 + "担当末尾", "2026-10-18", "🩺" * 1996 + "理由末尾")
    async def scenario():
        await w.actions.handle(event(postback="mcs:a:" + TOKEN))
        env = command_files(w)[0]
        result = {"request_id": env["request_id"], "outcome": "applied", "modal": True,
                  "action": "request", "params": {"project_id": 1}, "form": {}}
        paths.atomic_write(str(Path(w.dirs["cmd_results"]) / (paths.safe_name(env["request_id"]) + ".json")), raw(result))
        await w.actions.sweep_followups()
        for value in values[:-1]:
            await w.actions.handle(event(text=value, channel=None))
        before = len(w.client.calls)
        await w.actions.handle(event(text=values[-1], channel=None))
        calls = w.client.calls[before:]
        assert len(calls) > 1
        assert all(target == {"user_id": "operator", "channel_id": None} for _, _, target in calls)
        contents = [content for _, content, _ in calls]
        assert all(content["type"] == "text" and len(content["text"]) <= 1000 for content in contents[:-1])
        final = contents[-1]
        assert final["type"] == "flex"
        final_text = final["contents"]["body"]["contents"][0]["text"]
        assert len(final_text) <= 1000 and len(final["altText"]) <= 400
        shown = "".join(content["text"] for content in contents[:-1]) + final_text
        cid, pending = next(iter(w.reg._data["pending_confirms"].items()))
        for key, value in zip(("title", "assignee", "due_date", "reason"), values):
            assert value in shown and pending["payload"][key] == value
        await w.actions.handle(event(postback="mcs:c:" + cid, channel=None))
        human = [c for c in command_files(w) if c.get("cmd") == "request.create"]
        assert human == [pending["payload"]]
    asyncio.run(scenario())


@pytest.mark.parametrize("fail_at", [1, 2])
def test_confirmation_preview_send_failure_prevents_later_buttons(tmp_path, fail_at):
    from adapters.common import text
    w = world(tmp_path)
    sent = w.client.send_message
    attempts = 0
    def fail(content, **targets):
        nonlocal attempts
        attempts += 1
        if attempts == fail_at:
            raise ClientError("synthetic_preview_failure")
        return sent(content, **targets)
    w.client.send_message = fail
    preview = text.preview_text("request", {"title": "合" * 1000, "reason": "🩺" * 2000}, False)
    with pytest.raises(ClientError, match="synthetic_preview_failure"):
        asyncio.run(w.actions._say("operator", preview,
                    [{"type": "message", "label": "確定する", "postback": "mcs:c:synthetic"}]))
    assert attempts == fail_at
    assert all(content["type"] == "text" for _, content, _ in w.client.calls)


def test_initialize_publishes_a_private_file_and_leaves_no_staging(monkeypatch, tmp_path):
    world(tmp_path)
    (tmp_path / "config.json").write_text(json.dumps(CONFIG))
    key = tmp_path / "private-synthetic.pem"
    key.write_text("synthetic-not-real-key")
    key.chmod(0o600)
    path = config.credentials_path(tmp_path)
    entries = iter(("entry-synthetic", "entry-secret", "entry@example.invalid", SECRET))
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: next(entries))
    monkeypatch.setattr("builtins.input", lambda _: str(key))
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(cli, "_sign", lambda *a: b"synthetic-signature")
    if path.exists():
        path.unlink()
    assert cli.main(["init", "--root", str(tmp_path)]) == 0
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text())["bot_secret"] == SECRET
    assert not [p for p in path.parent.iterdir()                               # no staging left
                if p.name.startswith((".lineworks-init-", ".alias-")) or p.name.endswith(".tmp")]


def test_initialize_never_reports_success_when_staging_cleanup_fails(monkeypatch, tmp_path):
    world(tmp_path)
    (tmp_path / "config.json").write_text(json.dumps(CONFIG))
    key = tmp_path / "private-synthetic.pem"
    key.write_text("synthetic-not-real-key")
    key.chmod(0o600)
    path = config.credentials_path(tmp_path)
    entries = iter(("entry-synthetic", "entry-secret", "entry@example.invalid", SECRET))
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: next(entries))
    monkeypatch.setattr("builtins.input", lambda _: str(key))
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(cli, "_sign", lambda *a: b"synthetic-signature")
    if path.exists():
        path.unlink()
    real_unlink, injected = os.unlink, []

    def failing_unlink(target, *a, **kw):
        # either staging name (inline init or the shared publisher) in the private dir
        if Path(target).parent == path.parent and Path(target).name.startswith(
                (".lineworks-init-", ".alias-")):
            injected.append(target)
            raise PermissionError("synthetic cleanup failure")
        return real_unlink(target, *a, **kw)
    monkeypatch.setattr(os, "unlink", failing_unlink)
    try:
        rc = cli.main(["init", "--root", str(tmp_path)])
    except PermissionError:
        rc = "raised"
    assert len(injected) == 1                        # the cleanup really failed once
    assert rc != 0                                   # a left-behind staging file is not a success


def test_text_send_reaches_the_configured_summary_room_only(monkeypatch, tmp_path):
    cfg = copy.deepcopy(CONFIG)
    cfg["periodic_summary"] = {"enabled": True, "target": "lineworks:synthetic-summary-room"}
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    client = FakeClient()
    monkeypatch.setattr(cli, "load_credentials", lambda *_: (client, SECRET))
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw({"text": "合成まとめ"}))))
    assert cli.send(tmp_path, "lineworks:synthetic-summary-room") == 0
    assert client.calls == [("message", {"type": "text", "text": "合成まとめ"},
                             {"channel_id": "synthetic-summary-room"})]
    with pytest.raises(ClientError, match="destination_not_configured"):
        config.destination("lineworks:synthetic-other-room", config.settings(tmp_path, require_interactive=False))
    other_service = {**config.settings(tmp_path, require_interactive=False), "summary_target": "discord:2"}
    with pytest.raises(ClientError, match="destination_not_configured"):
        config.destination("discord:2", other_service)


SUMMARY = "\n".join([
    "## 🗒 MCS まとめ配信　10/1（木）12:00",
    "新着 3件　｜　💊 薬局 2　その他 1",
    "",
    "**💊 薬局に関係する内容（2件）**",
    "• **合成 太郎** （11:13）　残薬の確認をお願いしたい",
    "• **合成 花子** （11:20）",
    "",
    "※ 薬局に関係しない投稿は1件でした。"])


def _send_summary(monkeypatch, tmp_path, text):
    cfg = copy.deepcopy(CONFIG)
    cfg["periodic_summary"] = {"enabled": True, "target": "lineworks:synthetic-summary-room"}
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    client = FakeClient()
    monkeypatch.setattr(cli, "load_credentials", lambda *_: (client, SECRET))
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw({"text": text, "layout": "summary"}))))
    assert cli.send(tmp_path, "lineworks:synthetic-summary-room") == 0
    [(kind, content, where)] = client.calls
    assert kind == "message" and where == {"channel_id": "synthetic-summary-room"}
    return content


def test_a_summary_is_drawn_as_flex_within_the_validated_vocabulary(monkeypatch, tmp_path):
    from adapters.lineworks.client import _validate_content
    content = _send_summary(monkeypatch, tmp_path, SUMMARY)
    _validate_content(content)
    assert content["type"] == "flex" and content["altText"].startswith("🗒 MCS まとめ配信")
    assert "*" not in content["altText"]
    assert content["contents"]["body"]["contents"] == [
        {"type": "text", "text": "🗒 MCS まとめ配信　10/1（木）12:00", "wrap": True, "weight": "bold", "size": "lg"},
        {"type": "text", "text": "新着 3件　｜　💊 薬局 2　その他 1", "wrap": True},
        {"type": "separator"},
        {"type": "text", "text": "💊 薬局に関係する内容（2件）", "wrap": True, "weight": "bold"},
        {"type": "text", "text": "合成 太郎（11:13）", "wrap": True, "weight": "bold"},
        {"type": "text", "text": "残薬の確認をお願いしたい", "wrap": True},
        {"type": "text", "text": "合成 花子（11:20）", "wrap": True, "weight": "bold"},
        {"type": "text", "text": "※ 薬局に関係しない投稿は1件でした。", "wrap": True, "size": "xs", "color": "#888888"}]


def test_a_summary_too_long_for_flex_is_sent_as_its_plain_lines(monkeypatch, tmp_path):
    long = SUMMARY + "\n" + "\n".join(f"• **合成 太郎** （11:{n:02d}）　" + "あ" * 40 for n in range(30))
    content = _send_summary(monkeypatch, tmp_path, long)
    assert content["type"] == "text" and "**" not in content["text"]
    assert content["text"].startswith("🗒 MCS まとめ配信") and "・合成 太郎（11:29）" in content["text"]

"""Synthetic Slack wire, remote size and thread identity boundaries."""
import asyncio
from html import escape
import json
from types import SimpleNamespace

import pytest

from adapters.slack import delivery
from slack_testkit import FakeClient, ROOT_TS, SCOPE


@pytest.fixture
def world():
    client = FakeClient()
    sender = delivery.SlackCardAdapter(SimpleNamespace(client=client),
        team_id=SCOPE["team_id"], application_id=SCOPE["application_id"],
        channel_id=SCOPE["channel_id"], profile=SCOPE["profile"])
    assert asyncio.run(sender.bind())
    worker = object.__new__(delivery.DeliveryWorker)
    worker._sender, worker._settings = sender, SCOPE
    worker._log = lambda *args, **kwargs: None
    return SimpleNamespace(client=client, worker=worker)


def _spec(part, *, update=False):
    return {"op": "update" if update else "create", "card_key": "synthetic|reply:202",
            "delivery": {**SCOPE, "thread_id": ROOT_TS},
            "parts": {"post_source_id": 202, "manifest": [part]}}


@pytest.mark.parametrize("mode", ["create", "edit", "legacy"])
@pytest.mark.parametrize(("text", "wire_bytes"), [
    ("あ" * 1166 + "a", 3499), ("あ" * 1166 + "ab", 3500), ("あ" * 1166 + "abc", 3501),
    ("&" * 699 + "aaaa", 3499), ("&" * 700, 3500), ("&" * 700 + "a", 3501),
    ("😀" * 874 + "abc", 3499), ("😀" * 875, 3500), ("😀" * 875 + "a", 3501),
])
def test_body_wire_limit_for_post_and_updates(world, mode, text, wire_bytes):
    assert delivery.BODY_WIRE_MAX == 3500
    assert len(escape(text, quote=False).encode("utf-8")) == wire_bytes
    prior = "1790000000.000020"
    part = {"kind": "body_part", "name": "m:202#1"}
    spec = _spec(part, update=mode != "create")
    if mode != "create":
        part["prior_remote_id"] = prior
        if mode == "edit":
            part["edit_only"] = True
        else:
            spec["card_key"] = "synthetic-legacy"
            spec["parts"].pop("post_source_id")
    context = {"thread_id": ROOT_TS, "consumed": set(), "history": [
        {"ts": prior, "thread_ts": ROOT_TS, "bot_id": world.client.bot_id, "text": "old"}]}
    out = asyncio.run(world.worker._body_part(spec, text, context, part))
    writes = [(op, kw) for op, kw in world.client.calls if op in ("create", "update")]
    if wire_bytes > delivery.BODY_WIRE_MAX:
        assert out == {"result": "not_sent", "error_code": "body_part_wire_too_long"}
        assert writes == [] and context["consumed"] == set()
        return
    assert out["result"] == "delivered"
    assert len(writes) == 1
    op, payload = writes[0]
    assert op == ("create" if mode == "create" else "update")
    assert "blocks" not in payload
    assert payload["text"] == escape(text, quote=False)
    assert len(payload["text"].encode("utf-8")) == wire_bytes
    assert json.loads(json.dumps(payload))["text"] == payload["text"]


@pytest.mark.parametrize("failure", ["msg_too_long", "timeout"])
def test_under_budget_failure_is_never_split_or_resent(world, failure):
    attempts = []

    async def rejected(**kwargs):
        attempts.append(kwargs)
        if failure == "timeout":
            raise TimeoutError("synthetic uncertain response")
        exc = RuntimeError("synthetic rejection")
        exc.response = SimpleNamespace(status_code=200, data={"ok": False, "error": failure})
        raise exc

    world.client.chat_postMessage = rejected
    part = {"kind": "body_part", "name": "m:202#1"}
    text = "あ" * 1165 + "abc"
    out = asyncio.run(world.worker._body_part(_spec(part), text,
        {"thread_id": ROOT_TS, "history": None, "consumed": set()}, part))
    assert out == {"result": "not_sent" if failure == "msg_too_long" else "unknown",
                   "error_code": "msg_too_long" if failure == "msg_too_long" else "timeouterror"}
    assert len(attempts) == 1
    assert attempts[0]["text"] == escape(text, quote=False)
    assert len(attempts[0]["text"].encode("utf-8")) == delivery.BODY_WIRE_MAX - 2 == 3498
    assert not [op for op, _ in world.client.calls if op in ("create", "update")]


def _file_part(size=10):
    return {"kind": "attachment_part", "name": "synthetic.pdf", "bytes": size,
            "sha256": "a" * 64, "prior_remote_id": "F_SYN", "edit_only": True,
            "caption": "synthetic caption"}


def _file_message(client, *, size=10, thread=ROOT_TS):
    return {"ts": "1790000000.000020", "thread_ts": thread, "bot_id": client.bot_id,
            "files": [{"id": "F_SYN", "name": "synthetic.pdf", "size": size,
                       "mode": "hosted", "is_external": False, "editable": False}]}


@pytest.mark.parametrize("remote_size,sealed_size", [(10.0, 10), (True, 1), ("10", 10), (None, 10)])
def test_non_integer_remote_size_cannot_bind_or_authorize_caption_edit(world, remote_size, sealed_size):
    part = _file_part(sealed_size)
    message = _file_message(world.client, size=remote_size)
    world.client._files["F_SYN"] = dict(message["files"][0])
    context = {"thread_id": ROOT_TS, "history": [message], "consumed": set()}
    assert asyncio.run(world.worker._file_remote_match(ROOT_TS, part, context, prior_only=True)) is None
    out = asyncio.run(world.worker._attachment_part(_spec(part, update=True), part, context))
    assert out == {"result": "unknown", "error_code": "edit_target_unverified",
                    "preflight_reason": "edit_file_size_mismatch"}
    assert context["consumed"] == set()
    assert [op for op, _ in world.client.calls] == ["auth_test", "files_info"]


def test_cached_other_thread_cannot_bind_body_file_or_rewrite_prior(world):
    message = _file_message(world.client, thread="1790000000.000999")
    message["text"] = "synthetic body"
    context = {"thread_id": ROOT_TS, "history": [message], "consumed": set()}
    assert asyncio.run(world.worker._remote_match(ROOT_TS, message["text"], context)) is None
    assert asyncio.run(world.worker._file_remote_match(ROOT_TS, _file_part(), context, prior_only=True)) is None
    with pytest.raises(RuntimeError, match="reply_history_unverified"):
        asyncio.run(world.worker._rewrite_prior(ROOT_TS, message["ts"], "changed", context))
    assert context["consumed"] == set()
    assert [op for op, _ in world.client.calls] == ["auth_test"]


@pytest.mark.parametrize("size", [10, 4267])
def test_exact_remote_size_guard_is_preserved(world, size):
    part = _file_part()
    message = _file_message(world.client, size=size)
    world.client._files["F_SYN"] = dict(message["files"][0])
    context = {"thread_id": ROOT_TS, "history": [message], "consumed": set()}
    out = asyncio.run(world.worker._attachment_part(_spec(part, update=True), part, context))
    assert out["result"] == ("delivered" if size == 10 else "unknown")
    assert [op for op, _ in world.client.calls] == (
        ["auth_test", "update"] if size == 10 else ["auth_test", "files_info"])


@pytest.mark.parametrize(("original", "remote"), [
    ("Synthetic 🎉 done", "Synthetic :tada: done"),
    ("👋🏻", ":wave::skin-tone-2:"),
    ("👩‍⚕️", ":female-doctor:"),
    ("❤️", ":heart:"),
    ("before :literal: 🎉", "before :literal: :tada:"),
])
def test_slack_emoji_history_spelling_binds_without_another_post(world, original, remote):
    prior = "1790000000.000020"
    part = {"kind": "body_part", "name": "synthetic"}
    spec = _spec(part, update=True)
    spec["card_key"] = "synthetic-legacy"
    spec["parts"].pop("post_source_id")
    ctx = {"thread_id": ROOT_TS, "consumed": set(), "history": [
        {"ts": prior, "thread_ts": ROOT_TS, "bot_id": world.client.bot_id, "text": remote}]}
    assert asyncio.run(world.worker._body_part(spec, original, ctx, part)) == {
        "result": "delivered", "remote_id": prior}
    assert [op for op, _ in world.client.calls] == ["auth_test"]
    assert ctx["consumed"] == {prior}


def test_emoji_match_prefers_exact_history_before_equivalent_and_consumes_once(world):
    earlier, exact = "1790000000.000020", "1790000000.000021"
    ctx = {"consumed": set(), "history": [
        {"ts": earlier, "thread_ts": ROOT_TS, "bot_id": world.client.bot_id, "text": ":tada:"},
        {"ts": exact, "thread_ts": ROOT_TS, "bot_id": world.client.bot_id, "text": "🎉"},
    ]}
    assert asyncio.run(world.worker._remote_match(ROOT_TS, "🎉", ctx)) == exact
    assert asyncio.run(world.worker._remote_match(ROOT_TS, "🎉", ctx)) == earlier
    assert asyncio.run(world.worker._remote_match(ROOT_TS, "🎉", ctx)) is None
    assert ctx["consumed"] == {earlier, exact}


@pytest.mark.parametrize(("original", "remote"), [
    ("🎉", ":rocket:"),
    ("🎉", ":unknown_custom:"),
    (":unknown_custom:", ":tada:"),
    (":tada:", "🎉"),
    ("👋🏻", ":wave::skin-tone-3:"),
    ("👨🏻‍❤️‍👨🏼", ":man-heart-man::skin-tone-2::skin-tone-3:"),
    ("🎉‍🚀", ":tada:‍:rocket:"),
    ("🎉🏻", "🎉:skin-tone-2:"),
    ("🏴\U000e0061\U000e007f", ":waving_black_flag:\U000e0061\U000e007f"),
    ("🎉🏻 hi 🎉", "🎉:skin-tone-2: hi :tada:"),
])
def test_slack_emoji_does_not_guess_other_or_unknown_sequences(world, original, remote):
    ctx = {"consumed": set(), "history": [
        {"ts": "1790000000.000020", "thread_ts": ROOT_TS,
         "bot_id": world.client.bot_id, "text": remote}]}
    assert asyncio.run(world.worker._remote_match(ROOT_TS, original, ctx)) is None
    assert ctx["consumed"] == set()


def test_emoji_normalization_keeps_author_thread_root_and_prior_guards(world):
    valid = "1790000000.000024"
    ctx = {"consumed": set(), "history": [
        {"ts": ROOT_TS, "thread_ts": ROOT_TS, "bot_id": world.client.bot_id, "text": ":tada:"},
        {"ts": "1790000000.000021", "thread_ts": ROOT_TS, "bot_id": "foreign", "text": ":tada:"},
        {"ts": "1790000000.000022", "thread_ts": "1790000000.000999",
         "bot_id": world.client.bot_id, "text": ":tada:"},
        {"ts": valid, "thread_ts": ROOT_TS, "bot_id": world.client.bot_id, "text": ":tada:"},
    ]}
    assert asyncio.run(world.worker._remote_match(ROOT_TS, "🎉", ctx, prior="1790000000.000021")) is None
    assert asyncio.run(world.worker._remote_match(ROOT_TS, "🎉", ctx, prior=valid)) == valid
    assert ctx["consumed"] == {valid}

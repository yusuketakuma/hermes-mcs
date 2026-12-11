"""Slack exact reply and file-caption edits hold unverified targets without POSTs."""
import asyncio
import copy
from types import SimpleNamespace
import pytest
from adapters.common.spec import post_scoped
from adapters.slack.delivery import SlackCardAdapter
from slack_testkit import (isolated_slack_ledger as led, _attach, _granted_card, _mkworld,
                           _rewrite_world, _updates, FakeClient, ROOT_TS, SCOPE, SLACK)

__all__ = ["led"]
pytestmark = pytest.mark.thread_bodies


def test_renamed_attachment_edits_existing_upload_across_two_updates(led, tmp_path, monkeypatch):
    import json
    import notify_cards
    import notify_card_maintenance
    import notify_spool
    from notify_testkit import NOW, _dispatch, _intent, _latest_render, _seed_thread
    from slack_testkit import legacy_attachment_parts

    legacy_attachment_parts(monkeypatch)
    monkeypatch.setattr(notify_cards.time, "time", lambda: NOW)
    _seed_thread(led, mids=(100,))
    attachment_id, path, blob = _attach(led, tmp_path, name="synthetic-original.bin")
    assert _dispatch(led, _intent(led, payload={"message_ids": [100]}), SLACK)["dispatched"]
    from adapters.slack.cards import validate
    validate(json.loads(_latest_render(led)["spec_json"]))
    world = _mkworld(led)
    asyncio.run(_granted_card(world.worker, led, world.root))
    first = json.loads(_latest_render(led)["spec_json"])
    first_part = next(p for p in first["parts"]["manifest"] if p["kind"] == "attachment_part")
    old_name = first_part["name"]
    assert old_name == "synthetic-original.bin" and len(world.client.upload_calls) == 1, [
        dict(row) for row in led.db.execute(
            "SELECT kind,state,error_code FROM notification_render_parts WHERE delivery_id=?",
            (first["delivery_id"],))]
    file_message = next(m for m in world.client.replies[ROOT_TS] if m.get("files"))
    remote_id = file_message["files"][0]["id"]
    target_ts = file_message["ts"]
    posts = len(world.client.thread_posts)
    uploads = len(world.client.upload_calls)
    initial_edits = len([u for u in _updates(world) if u["ts"] == target_ts])

    for revision, new_name in enumerate(("synthetic-renamed.bin", "synthetic-again.bin"), 1):
        new_path = path.with_name(new_name)
        new_path.write_bytes(blob)
        specs = []
        with led.db:
            led.db.execute("UPDATE attachments SET name=?,local_path=? WHERE attachment_id=?",
                           (new_name, str(new_path), attachment_id))
            notify_cards.issue_render(led.db, 1, SLACK, NOW + revision, specs, force=True)
        assert len(specs) == 1
        part = next(p for p in specs[0]["parts"]["manifest"] if p["kind"] == "attachment_part")
        assert part["name"] == old_name and part["path"] == str(new_path)
        assert new_name in part["caption"]
        assert part["prior_remote_id"] == remote_id and part["edit_only"] is True
        notify_spool.publish_specs(led.db, notify_spool.notify_dirs(str(world.root)), specs, NOW + revision)
        asyncio.run(_granted_card(world.worker, led, world.root))
        assert len(world.client.upload_calls) == uploads
        assert len(world.client.thread_posts) == posts
        edits = [u for u in _updates(world) if u["ts"] == target_ts]
        assert len(edits) == initial_edits + revision and new_name in edits[-1]["text"]
        row = led.db.execute(
            "SELECT state,remote_id,name FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
            (specs[0]["delivery_id"], part["part_id"])).fetchone()
        assert tuple(row) == ("delivered", remote_id, old_name)
        if revision == 1:
            # Collect only the original upload; the delivered edit remains sealed.
            with led.db:
                led.db.execute("UPDATE notification_renders SET updated_at=? WHERE delivery_id=?",
                               (NOW - 100, first["delivery_id"]))
                led.db.execute("UPDATE notification_renders SET updated_at=? WHERE delivery_id=?",
                               (NOW - 10, specs[0]["delivery_id"]))
            result = notify_card_maintenance.gc(led, SLACK, now=NOW + 3, limit=1)
            assert result["spec_json_cleared"] == 1
            old = led.db.execute("SELECT spec_json FROM notification_renders WHERE delivery_id=?",
                                 (first["delivery_id"],)).fetchone()
            newer = led.db.execute("SELECT spec_json FROM notification_renders WHERE delivery_id=?",
                                   (specs[0]["delivery_id"],)).fetchone()
            witness = json.loads(old[0])
            assert set(witness) == {"attachment_identity"}
            assert witness["attachment_identity"]["proofs"]
            assert newer[0] is not None


def setup(led):
    w, spec, replies = _rewrite_world(led)
    spec["delivery"]["thread_id"] = ROOT_TS
    target = replies[0]
    part = {"part_id": "body:0001", "kind": "body_part", "prior_remote_id": target["ts"], "edit_only": True}
    return w, spec, replies, target, part


def run(w, spec, part, history=None):
    ctx = {"thread_id": ROOT_TS, "history": history, "consumed": set()}
    return asyncio.run(w.worker._body_part(spec, "placeholder", ctx, part))


def test_exact_slack_edit_never_binds_identical_other_reply(led):
    w, spec, replies, target, part = setup(led)
    other = {**target, "ts": "1790000000.000099", "text": "placeholder"}
    replies.append(other)
    posted = len(w.client.thread_posts)
    out = run(w, spec, part)
    assert out == {"result": "delivered", "remote_id": target["ts"]}
    assert _updates(w)[-1]["ts"] == target["ts"]
    assert len(w.client.thread_posts) == posted and other["text"] == "placeholder"


@pytest.mark.parametrize("fault", ["missing", "foreign", "wrong_thread", "scope", "timeout"])
def test_slack_unverified_target_is_held_without_post(led, fault):
    w, spec, replies, target, part = setup(led)
    if fault == "missing":
        replies.clear()
    elif fault == "foreign":
        target.pop("bot_id", None)
        target.pop("app_id", None)
        target["user"] = "U_FOREIGN"
    elif fault == "wrong_thread":
        target["thread_ts"] = "1790000000.000999"
    elif fault == "scope":
        spec["delivery"]["channel_id"] = "C_OTHER"
    else:
        async def timeout(**kwargs):
            raise TimeoutError()
        w.client.chat_update = timeout
    posted = len(w.client.thread_posts)
    assert run(w, spec, part)["result"] == "unknown"
    assert len(w.client.thread_posts) == posted


def test_slack_same_owned_file_edits_message_caption_and_returns_file_id(led):
    w, spec, replies, target, _ = setup(led)
    target["files"] = [{"id": "F_SYN", "name": "synthetic.pdf", "size": 10,
                        "mode": "hosted", "is_external": False, "editable": False}]
    part = {"kind": "attachment_part", "part_id": "attach:0001", "prior_remote_id": "F_SYN",
            "edit_only": True, "name": "synthetic.pdf", "bytes": 10, "sha256": "a" * 64, "caption": "metadata only"}
    posted = len(w.client.thread_posts)
    out = asyncio.run(w.worker._attachment_part(spec, part, {"thread_id": ROOT_TS, "history": copy.deepcopy(replies), "consumed": set()}))
    assert out == {"result": "delivered", "remote_id": "F_SYN", "attachment_origin": "edit"}
    assert _updates(w)[-1]["ts"] == target["ts"] and _updates(w)[-1]["text"] == "metadata only"
    assert len(w.client.thread_posts) == posted
    target["files"][0]["editable"] = True
    out = asyncio.run(w.worker._attachment_part(spec, part, {"thread_id": ROOT_TS, "history": copy.deepcopy(replies), "consumed": set()}))
    assert out["result"] == "unknown"


def test_slack_file_id_in_two_owned_replies_is_unverified_without_writes(led):
    w, spec, replies, target, _ = setup(led)
    file = {"id": "F_SYN", "name": "synthetic.pdf", "size": 10,
            "mode": "hosted", "is_external": False, "editable": False}
    target["files"] = [file]
    replies.append({**target, "ts": "1790000000.000099", "files": [dict(file)]})
    part = {"kind": "attachment_part", "part_id": "attach:0001", "prior_remote_id": "F_SYN", "edit_only": True,
            "name": "synthetic.pdf", "bytes": 10, "sha256": "a" * 64, "caption": "metadata"}
    before = len(_updates(w))
    out = asyncio.run(w.worker._attachment_part(spec, part, {"thread_id": ROOT_TS, "history": replies, "consumed": set()}))
    assert out["result"] == "unknown" and len(_updates(w)) == before


@pytest.mark.parametrize("reply", ["gone", "echo", "channel", "403", "429"])
@pytest.mark.parametrize("scoped", [False, True])
def test_slack_edit_response_preserves_gone_rejection_and_unknown_outcomes(led, reply, scoped, monkeypatch):
    w, spec, _, target, part = setup(led)
    if not scoped:
        spec["parts"].pop("post_source_id", None)
    assert post_scoped(spec) is scoped
    class Response(dict):
        status_code = int(reply) if reply.isdigit() else 200
    class Rejected(Exception):
        response = Response(ok=False, error="ratelimited" if reply == "429" else "cant_update_message")
    async def update(**kwargs):
        if reply.isdigit():
            raise Rejected()
        if reply == "gone":
            return {"ok": False, "error": "message_not_found"}
        return {"ok": True, "ts": "1790000000.000999" if reply == "echo" else target["ts"],
                "channel": "C_FOREIGN" if reply == "channel" else spec["delivery"]["channel_id"]}
    w.client.chat_update = update
    from adapters.slack import wire
    monkeypatch.setattr(wire, "_rate_wait", lambda exc: None)
    posted = len(w.client.thread_posts)
    out = run(w, spec, part)
    assert out["result"] == ("delivered" if reply == "gone" and not scoped
                             else "not_sent" if reply.isdigit() else "unknown")
    assert len(w.client.thread_posts) == posted


def user_shared_file(led):
    # Synthetic identity contract; this does not assert a live Slack response shape.
    w, spec, replies, target, _ = setup(led)
    target.pop("bot_id", None)
    target.update(user="U_BOT", subtype="file_share", thread_ts=ROOT_TS,
                  files=[{"id": "F_SYN", "name": "synthetic.pdf", "size": 10,
                          "user": "U_BOT", "mode": "hosted", "is_external": False, "editable": False}])
    part = {"kind": "attachment_part", "part_id": "attach:0001", "prior_remote_id": "F_SYN",
            "edit_only": True, "name": "synthetic.pdf", "bytes": 10, "sha256": "a" * 64,
            "caption": "synthetic metadata"}
    return w, spec, replies, target, part


def writes(w):
    return [(kind, kwargs) for kind, kwargs in w.client.calls
            if kind in ("create", "update", "delete", "files_upload_v2")]


def test_slack_user_authorship_requires_initial_bot_bind():
    client = FakeClient()
    sender = SlackCardAdapter(SimpleNamespace(client=client), team_id=SCOPE["team_id"],
                              application_id=SCOPE["application_id"],
                              channel_id=SCOPE["channel_id"], profile=SCOPE["profile"])
    identities = [{"bot_id": client.bot_id}, {"app_id": SCOPE["application_id"]}, {"user": "U_BOT"}]
    assert not any(sender.authored(message) for message in identities)
    assert asyncio.run(sender.bind())
    assert all(sender.authored(message) for message in identities)
    assert not sender.authored({})
    assert not sender.authored({"user": "U_FOREIGN"})
    assert not sender.authored({"bot_id": client.bot_id, "user": ""})
    assert [kind for kind, _ in client.calls] == ["auth_test"]


def test_slack_user_only_file_caption_edits_exact_shared_message(led):
    w, spec, _, target, part = user_shared_file(led)
    before = writes(w)
    ctx = {"thread_id": ROOT_TS, "history": None, "consumed": set()}
    out = asyncio.run(w.worker._attachment_part(spec, part, ctx))
    assert out == {"result": "delivered", "remote_id": "F_SYN", "attachment_origin": "edit"}
    assert writes(w)[len(before):] == [("update", _updates(w)[-1])]
    assert _updates(w)[-1]["ts"] == target["ts"]
    assert _updates(w)[-1]["text"] == part["caption"]
    assert ctx["consumed"] == {"F_SYN"}


def test_slack_user_only_shared_file_is_reused_without_upload(led):
    w, spec, _, _, part = user_shared_file(led)
    part.pop("edit_only")
    before = writes(w)
    ctx = {"thread_id": ROOT_TS, "history": None, "consumed": set()}
    out = asyncio.run(w.worker._attachment_part(spec, part, ctx))
    assert out == {"result": "delivered", "remote_id": "F_SYN", "attachment_origin": "remote_match"}
    assert writes(w) == before
    assert ctx["consumed"] == {"F_SYN"}


def test_slack_unverified_prior_upload_is_held_without_upload_fallback(led):
    w, spec, _, target, part = user_shared_file(led)
    part.pop("edit_only")
    target["user"] = "U_FOREIGN"
    before = writes(w)
    out = asyncio.run(w.worker._attachment_part(
        spec, part, {"thread_id": ROOT_TS, "history": None, "consumed": set()}))
    assert out == {"result": "unknown", "error_code": "file_target_unverified"}
    assert writes(w) == before


@pytest.mark.parametrize("identity", [
    {}, {"user": "U_FOREIGN"},
    {"user": "U_FOREIGN", "bot_id": "B_SYNTHETIC"},
    {"user": "U_FOREIGN", "app_id": "A_SYNTHETIC"},
    {"user": "U_BOT", "bot_id": "B_FOREIGN"},
    {"user": "U_BOT", "app_id": "A_FOREIGN"},
    {"bot_id": "B_SYNTHETIC", "app_id": "A_FOREIGN"},
    {"bot_id": "B_FOREIGN", "app_id": "A_SYNTHETIC"},
])
def test_slack_owned_upload_cannot_authorize_foreign_or_conflicting_share(led, identity):
    w, spec, _, target, part = user_shared_file(led)
    target.pop("user")
    target.update(identity)
    before = writes(w)
    assert not w.sender.authored(target)
    out = asyncio.run(w.worker._attachment_part(
        spec, part, {"thread_id": ROOT_TS, "history": None, "consumed": set()}))
    assert out["result"] == "unknown" and out["error_code"] == "edit_target_unverified"
    assert out["preflight_reason"] == "edit_author_unverified"
    assert writes(w) == before


@pytest.mark.parametrize("failure", ["timeout", "foreign_team", "rejected", "cancel"])
def test_slack_failed_rebind_cannot_reuse_any_previous_author_identity(led, failure):
    w, spec, _, _, part = user_shared_file(led)

    async def auth_test():
        if failure == "cancel":
            raise asyncio.CancelledError()
        if failure == "timeout":
            raise TimeoutError("synthetic auth failure")
        return {"ok": failure != "rejected", "bot_id": w.client.bot_id, "user_id": "U_BOT",
                "team_id": "T_FOREIGN" if failure == "foreign_team" else SCOPE["team_id"]}

    w.client.auth_test = auth_test
    before = writes(w)
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(w.sender.bind())
    else:
        assert not asyncio.run(w.sender.bind())
    assert not any(w.sender.authored(message) for message in (
        {"bot_id": w.client.bot_id}, {"app_id": SCOPE["application_id"]}, {"user": "U_BOT"}))
    out = asyncio.run(w.worker._attachment_part(
        spec, part, {"thread_id": ROOT_TS, "history": None, "consumed": set()}))
    assert out["result"] == "unknown" and out["error_code"] == "edit_target_unverified"
    assert out["preflight_reason"] == "edit_author_unverified"
    assert writes(w) == before


@pytest.mark.parametrize("field", ["bot_id", "user_id"])
@pytest.mark.parametrize("invalid", ["missing", None, "", 17])
def test_slack_incomplete_bot_identity_cannot_authorize_user_only_share(led, field, invalid):
    w, spec, _, target, part = user_shared_file(led)
    identity = {"ok": True, "team_id": SCOPE["team_id"], "bot_id": w.client.bot_id, "user_id": "U_BOT"}
    if invalid == "missing":
        identity.pop(field)
    else:
        identity[field] = invalid

    async def auth_test():
        return identity

    w.client.auth_test = auth_test
    before = writes(w)
    asyncio.run(w.sender.bind())
    assert not w.sender.authored(target)
    out = asyncio.run(w.worker._attachment_part(
        spec, part, {"thread_id": ROOT_TS, "history": None, "consumed": set()}))
    assert out["result"] == "unknown" and out["error_code"] == "edit_target_unverified"
    assert out["preflight_reason"] == "edit_author_unverified"
    assert writes(w) == before


@pytest.mark.parametrize("fault", ["id", "name", "size", "editable", "is_external", "mode", "sha256", "thread", "duplicate"])
def test_slack_user_identity_preserves_file_and_thread_preflight_checks(led, fault):
    w, spec, replies, target, part = user_shared_file(led)
    logs = []
    w.worker._log = lambda event, **fields: logs.append((event, fields))
    if fault == "thread":
        target["thread_ts"] = "1790000000.000999"
    elif fault == "duplicate":
        replies.append({**target, "ts": "1790000000.000099"})
    else:
        target["files"][0][fault] = {"id": "F_OTHER", "name": "other.pdf", "size": 11,
                                      "editable": True, "is_external": True, "mode": "external",
                                      "sha256": "b" * 64}[fault]
    w.client._files["F_SYN"] = dict(target["files"][0])
    reason = {"id": "edit_reference_missing", "thread": "edit_thread_mismatch",
              "duplicate": "edit_target_ambiguous", "name": "edit_file_name_mismatch",
              "size": "edit_file_size_mismatch", "sha256": "edit_file_hash_mismatch",
              "mode": "edit_file_mode_unverified", "is_external": "edit_file_external_unverified",
              "editable": "edit_file_editability_unverified"}[fault]
    before = writes(w)
    out = asyncio.run(w.worker._attachment_part(
        spec, part, {"thread_id": ROOT_TS, "history": None, "consumed": set()}))
    assert out["result"] == "unknown" and out["error_code"] == "edit_target_unverified"
    assert out["preflight_reason"] == reason
    assert writes(w) == before
    assert logs == [("edit_preflight_held", {"reason": reason, "rows": 2 if fault == "duplicate" else 0})]


@pytest.mark.parametrize("stale", ["missing_size", "old_size", "missing_mode"])
def test_slack_caption_refreshes_exact_file_metadata_once(led, stale):
    w, spec, replies, target, part = user_shared_file(led)
    current = dict(target["files"][0])
    if stale == "old_size":
        target["files"][0]["size"] = 0
    else:
        target["files"][0].pop("size" if stale == "missing_size" else "mode")
    reads, logs = [], []
    async def info(**kwargs):
        reads.append(kwargs)
        return {"ok": True, "file": current}
    w.client.files_info = info
    w.worker._log = lambda event, **fields: logs.append((event, fields))
    before = writes(w)
    out = asyncio.run(w.worker._attachment_part(
        spec, part, {"thread_id": ROOT_TS, "history": replies, "consumed": set()}))
    assert out == {"result": "delivered", "remote_id": "F_SYN", "attachment_origin": "edit"}
    assert reads == [{"file": "F_SYN", "limit": 1}]
    assert len(writes(w)) == len(before) + 1
    assert _updates(w)[-1]["ts"] == target["ts"]
    assert logs == [("edit_file_metadata_refreshed", {"reason":
                    "edit_file_mode_unverified" if stale == "missing_mode" else "edit_file_size_mismatch"})]


@pytest.mark.parametrize("fault", ["size", "name", "sha256", "editable", "is_external", "mode",
                                  "id", "missing_scope", "malformed", "exception", "duplicate"])
def test_slack_current_file_metadata_must_still_pass_all_checks(led, fault):
    w, spec, replies, target, part = user_shared_file(led)
    current = dict(target["files"][0])
    target["files"][0]["size"] = 0
    if fault in ("size", "name", "sha256", "editable", "is_external", "mode", "id"):
        current[fault] = {"size": 11, "name": "other.pdf", "sha256": "b" * 64,
                          "editable": True, "is_external": True, "mode": "external", "id": "F_OTHER"}[fault]
    if fault == "duplicate":
        replies.append({**target, "ts": "1790000000.000099"})
    reads, logs = [], []
    async def info(**kwargs):
        reads.append(kwargs)
        if fault == "exception":
            raise RuntimeError("synthetic private error detail")
        if fault == "missing_scope":
            return {"ok": False, "error": "missing_scope", "file": current}
        return {"ok": True, "file": [] if fault == "malformed" else current}
    w.client.files_info = info
    w.worker._log = lambda event, **fields: logs.append((event, fields))
    before = writes(w)
    out = asyncio.run(w.worker._attachment_part(
        spec, part, {"thread_id": ROOT_TS, "history": replies, "consumed": set()}))
    assert out["result"] == "unknown" and out["error_code"] == "edit_target_unverified"
    assert out["preflight_reason"] == {
        "size": "edit_file_size_mismatch", "name": "edit_file_name_mismatch",
        "sha256": "edit_file_hash_mismatch", "editable": "edit_file_editability_unverified",
        "is_external": "edit_file_external_unverified", "mode": "edit_file_mode_unverified",
        "id": "edit_file_info_unverified", "missing_scope": "edit_file_info_permission",
        "malformed": "edit_file_info_unverified", "exception": "edit_file_info_unverified",
        "duplicate": "edit_target_ambiguous"}[fault]
    assert writes(w) == before
    assert reads == [{"file": "F_SYN", "limit": 1}]
    assert "synthetic private" not in str(logs)
    assert logs[-1][0] == "edit_preflight_held"
    if fault == "missing_scope":
        assert logs[-1][1]["reason"] == "edit_file_info_permission"


@pytest.mark.parametrize("fault", ["valid", "foreign", "thread", "id", "hash"])
def test_slack_file_info_never_replaces_authorship_or_explicit_hash(led, fault):
    w, spec, replies, target, part = user_shared_file(led)
    if fault == "foreign":
        target["user"] = "U_OTHER"
    elif fault == "thread":
        target["thread_ts"] = "1790000000.000999"
    elif fault == "id":
        target["files"][0]["id"] = "F_OTHER"
    elif fault == "hash":
        target["files"][0].update(size=0, sha256="b" * 64)
    async def info(**kwargs):
        pytest.fail("native file read is not permitted or needed here")
    w.client.files_info = info
    out = asyncio.run(w.worker._attachment_part(
        spec, part, {"thread_id": ROOT_TS, "history": replies, "consumed": set()}))
    assert out["result"] == ("delivered" if fault == "valid" else "unknown")


def test_slack_file_metadata_lookup_cancel_propagates_without_write(led):
    w, spec, replies, target, part = user_shared_file(led)
    target["files"][0]["size"] = 0
    async def info(**kwargs):
        raise asyncio.CancelledError()
    w.client.files_info = info
    before = writes(w)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(w.worker._attachment_part(
            spec, part, {"thread_id": ROOT_TS, "history": replies, "consumed": set()}))
    assert writes(w) == before


def _unavailable_file_prior_part(prior_kind=None):
    part = {"kind": "attachment_part", "part_id": "attach:0001",
            "unavailable": True, "caption": "📎 synthetic.bin — 取得失敗",
            "prior_remote_id": "F_SYNTHETIC_0001"}
    if prior_kind is not None:
        part["prior_kind"] = prior_kind
    return part


def test_slack_unavailable_caption_with_file_prior_is_delivered_without_remote_calls(led):
    """prior_kind='file': the bound prior is an uploaded file id — already
    remote, and the unavailable caption has no editable message target."""
    w, spec, _replies, _target, _part = setup(led)
    part = _unavailable_file_prior_part("file")
    before = list(w.client.calls)
    out = asyncio.run(w.worker._attachment_part(
        spec, part, {"thread_id": ROOT_TS, "history": None, "consumed": set()}))
    assert out == {"result": "delivered", "remote_id": "F_SYNTHETIC_0001"}
    assert w.client.calls == before


@pytest.mark.parametrize("prior_kind", [None, "message"])
def test_slack_unavailable_caption_with_message_prior_still_verifies_edit_target(led, prior_kind):
    """Only a file-kind prior short-circuits: any other prior keeps the
    scoped edit verification, which holds an unverifiable file id."""
    w, spec, _replies, _target, _part = setup(led)
    part = _unavailable_file_prior_part(prior_kind)
    before = writes(w)
    out = asyncio.run(w.worker._attachment_part(
        spec, part, {"thread_id": ROOT_TS, "history": None, "consumed": set()}))
    assert out["result"] == "unknown" and out["error_code"] == "edit_target_unverified"
    assert out["preflight_reason"] == "edit_reference_missing"
    assert writes(w) == before


def test_slack_file_group_unavailable_caption_edits_its_message_not_a_file(led):
    """Under file_group a failed attachment's prior is its caption message:
    the caption is edited in place and never verified as a private file id."""
    w, spec, replies, target, _ = setup(led)
    spec["parts"].setdefault("slack", {})["file_group"] = True
    part = {**_unavailable_file_prior_part(), "edit_only": True, "prior_remote_id": target["ts"]}
    out = asyncio.run(w.worker._attachment_part(
        spec, part, {"thread_id": ROOT_TS, "history": copy.deepcopy(replies), "consumed": set()}))
    assert out["result"] == "delivered" and out["remote_id"] == target["ts"]
    assert _updates(w)[-1]["ts"] == target["ts"]
    assert _updates(w)[-1]["text"] == "📎 synthetic.bin — 取得失敗"
    assert not [kind for kind, _ in w.client.calls if kind == "files_info"]

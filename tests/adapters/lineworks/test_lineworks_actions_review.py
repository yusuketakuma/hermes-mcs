"""Synthetic regressions for fresh LINE WORKS views and authorized human receipts."""
import asyncio
import json
from pathlib import Path

import pytest

from adapters.common import envelopes, forms, paths
from lineworks_testkit import SCOPE, TOKEN, command_files, event, world


def _result(w, result_id, result):
    result = {"projects": [], **result}  # runner view results carry their counted scope
    path = Path(w.dirs["cmd_results"]) / (paths.safe_name(result_id) + ".json")
    paths.atomic_write(str(path), json.dumps(result, ensure_ascii=False).encode())


def test_notification_publish_failure_can_retry_same_click(tmp_path, monkeypatch):
    w = world(tmp_path, action="summary")
    publish = w.actions._publish
    calls = []

    async def transient_publish(payload):
        calls.append(dict(payload))
        if len(calls) == 1:
            raise OSError("synthetic pre-publication failure")
        await publish(payload)

    monkeypatch.setattr(w.actions, "_publish", transient_publish)
    click = event(postback="mcs:a:" + TOKEN)
    with pytest.raises(OSError):
        asyncio.run(w.actions.handle(click))
    assert command_files(w) == []
    asyncio.run(w.actions.handle(click))
    assert len(command_files(w)) == 1
    assert calls[0] == calls[1]


def test_completed_view_click_waits_for_a_fresh_runner_result(tmp_path):
    w = world(tmp_path, action="summary")
    click = event(postback="mcs:a:" + TOKEN)
    asyncio.run(w.actions.handle(click))
    first = command_files(w)[0]
    _result(w, first["request_id"], {
        "request_id": first["request_id"], "outcome": "applied",
        "action": "summary", "body": "合成の古い要約"})
    asyncio.run(w.actions.sweep_followups())
    assert len(w.client.calls) == 1

    asyncio.run(w.actions.handle(click))
    second = command_files(w)[0]
    assert second["command_id"] == first["command_id"]
    assert second["request_id"] != first["request_id"]
    asyncio.run(w.actions.sweep_followups())
    assert len(w.client.calls) == 1
    _result(w, second["request_id"], {
        "request_id": second["request_id"], "outcome": "applied",
        "action": "summary", "body": "合成の新しい要約"})
    asyncio.run(w.actions.sweep_followups())
    assert len(w.client.calls) == 2
    assert "合成の新しい要約" in w.client.calls[-1][1]["text"]


@pytest.mark.parametrize("action,field", [("search", "query"), ("drugsearch", "query"),
                                          ("mytasks", "name")])
def test_repeated_private_view_input_uses_a_fresh_result_id(tmp_path, action, field):
    w = world(tmp_path, action=action)
    actor = "lineworks:40029600:operator"
    session = {"actor": actor, "user": "operator", "action": action,
               "token": TOKEN, "origin": {**SCOPE, "message_id": "lw:" + "c" * 32},
               "fields": {}, "index": 0,
               "definitions": [{"id": field, "required": True, "max": 120}]}
    modal_id = "lw-form-" + envelopes.actor_hash(actor)
    w.reg.put_modal(modal_id, session)
    asyncio.run(w.actions._input("operator", actor, "合成条件"))
    first = command_files(w)[0]
    _result(w, first["request_id"], {
        "request_id": first["request_id"], "outcome": "applied", "action": "list", "projects": [1]})
    asyncio.run(w.actions.sweep_followups())
    w.reg.put_modal(modal_id, {**session, "fields": {}, "index": 0})
    asyncio.run(w.actions._input("operator", actor, "合成条件"))
    second = command_files(w)[0]
    assert second["command_id"] == first["command_id"]
    assert second["request_id"] != first["request_id"]


@pytest.mark.parametrize("action,length", [("search", 101), ("search", 500),
                                          ("drugsearch", 100)])
def test_search_dm_preserves_the_last_filter_at_the_input_limit(tmp_path, action, length):
    w = world(tmp_path, action=action)
    actor = "lineworks:40029600:operator"
    query = "合" * (length - len(" 資料:添付")) + " 資料:添付"
    w.reg.put_modal("lw-form-" + envelopes.actor_hash(actor), {
        "actor": actor, "user": "operator", "action": action, "token": TOKEN,
        "origin": {**SCOPE, "message_id": "lw:" + "c" * 32}, "fields": {}, "index": 0,
        "definitions": forms.modal_fields(action)})
    asyncio.run(w.actions._input("operator", actor, query))
    assert command_files(w)[0]["input"] == {"query": query}



@pytest.mark.parametrize("action", ["search", "drugsearch"])
def test_blank_search_input_is_answered_not_dropped(tmp_path, action):
    w = world(tmp_path, action=action)
    actor = "lineworks:40029600:operator"
    w.reg.put_modal("lw-form-" + envelopes.actor_hash(actor), {
        "actor": actor, "user": "operator", "action": action, "token": TOKEN,
        "origin": {**SCOPE, "message_id": "lw:" + "c" * 32}, "fields": {}, "index": 0,
        "definitions": [{"id": "query", "required": False, "max": 100}]})
    asyncio.run(w.actions._input("operator", actor, "なし"))
    assert command_files(w) == []
    assert "検索する語を入力してください" in w.client.calls[-1][1]["text"]


def test_drug_search_menu_result_starts_the_dm_input(tmp_path):
    w = world(tmp_path, action="drugsearch")
    actor = "lineworks:40029600:operator"
    rec = {"kind": "form", "action": "drugsearch", "actor": actor, "user": "operator",
           "token": TOKEN, "request_id": "synthetic-request",
           "origin": {**SCOPE, "message_id": "lw:" + "c" * 32}}
    w.reg.put_modal("lw-pending-form-" + envelopes.actor_hash(actor),
                    {"actor": actor, "token": TOKEN, "request_id": rec["request_id"]})
    asyncio.run(w.actions._deliver_followup(
        "operator", rec, {"outcome": "applied", "action": "drugsearch", "modal": True}))
    session = w.reg.modal("lw-form-" + envelopes.actor_hash(actor))
    assert [d["id"] for d in session["definitions"]] == ["query"]
    assert "薬名" in w.client.calls[-1][1]["text"]


def test_another_patient_form_cannot_replace_active_or_pending_input(tmp_path):
    w = world(tmp_path, action='search')
    actor = 'lineworks:40029600:operator'
    other = 'f' * 32
    w.settings['project_ids'].add(2)
    w.reg.put_tokens({other: {**w.reg.token(TOKEN), 'project_id': 2}})
    asyncio.run(w.actions.handle(event(postback='mcs:a:' + TOKEN)))
    first = command_files(w)[0]
    asyncio.run(w.actions.handle(event(postback='mcs:a:' + other)))
    assert len(command_files(w)) == 1 and '入力中' in w.client.calls[-1][1]['text']
    _result(w, first['request_id'], {'request_id': first['request_id'], 'outcome': 'applied',
            'action': 'search', 'modal': True, 'form': {'patient_label': '合成患者A'}})
    asyncio.run(w.actions.sweep_followups())
    assert '合成患者A' in w.client.calls[-1][1]['text']
    before = w.reg.modal('lw-form-' + envelopes.actor_hash(actor))
    asyncio.run(w.actions.handle(event(postback='mcs:a:' + other)))
    assert w.reg.modal('lw-form-' + envelopes.actor_hash(actor)) == before
    assert len(command_files(w)) == 1


def test_cancelled_late_form_cannot_overwrite_new_patient_request(tmp_path):
    w = world(tmp_path, action='search')
    actor = 'lineworks:40029600:operator'
    other = 'f' * 32
    w.settings['project_ids'].add(2)
    w.reg.put_tokens({other: {**w.reg.token(TOKEN), 'project_id': 2}})
    asyncio.run(w.actions.handle(event(postback='mcs:a:' + TOKEN)))
    first = command_files(w)[0]
    asyncio.run(w.actions._input('operator', actor, '取消'))
    asyncio.run(w.actions.handle(event(postback='mcs:a:' + other)))
    second = next(c for c in command_files(w) if c['request_id'] != first['request_id'])
    _result(w, first['request_id'], {'request_id': first['request_id'], 'outcome': 'applied',
            'action': 'search', 'modal': True, 'form': {'patient_label': '旧患者'}})
    asyncio.run(w.actions.sweep_followups())
    assert w.reg.modal('lw-form-' + envelopes.actor_hash(actor)) is None
    assert not any('旧患者' in call[1].get('text', '') for call in w.client.calls)
    _result(w, second['request_id'], {'request_id': second['request_id'], 'outcome': 'applied',
            'action': 'search', 'modal': True, 'form': {'patient_label': '新患者'}})
    asyncio.run(w.actions.sweep_followups())
    assert w.reg.modal('lw-form-' + envelopes.actor_hash(actor))['token'] == other
    assert '新患者' in w.client.calls[-1][1]['text']


def test_cancelled_form_can_be_explicitly_reopened_on_the_same_patient(tmp_path):
    w = world(tmp_path, action='search')
    actor = 'lineworks:40029600:operator'
    click = event(postback='mcs:a:' + TOKEN)
    asyncio.run(w.actions.handle(click))
    first = command_files(w)[0]
    asyncio.run(w.actions._input('operator', actor, '取消'))
    asyncio.run(w.actions.handle(click))
    assert len(command_files(w)) == 1
    _result(w, first['request_id'], {'request_id': first['request_id'], 'outcome': 'applied',
            'action': 'search', 'modal': True, 'form': {'patient_label': '再確認する合成患者'}})
    asyncio.run(w.actions.sweep_followups())
    assert w.reg.modal('lw-form-' + envelopes.actor_hash(actor))['token'] == TOKEN
    assert '再確認する合成患者' in w.client.calls[-1][1]['text']


@pytest.mark.parametrize("change", [None, "epoch", "user", "project", "origin"])
def test_human_receipt_rechecks_scope_after_its_card_token_is_retired(tmp_path, change):
    w = world(tmp_path)
    actor = "lineworks:40029600:operator"
    w.reg.put_tokens({TOKEN: {**w.reg.token(TOKEN), "card_key": "synthetic-card"}})
    payload = envelopes.request_create(actor, w.reg.token(TOKEN)["context"], {
        "title": "完全合成タスク", "reason": "合成の確認理由"})
    confirm_id = "a" * 16
    w.reg.put_confirm(confirm_id, {
        "actor": actor, "token": TOKEN, "origin": SCOPE, "payload": payload})
    asyncio.run(w.actions._confirm(confirm_id, False, "operator", actor))
    assert command_files(w) == [payload]
    assert len(w.client.calls) == 1
    w.client.calls.clear()
    _result(w, payload["command_id"], {"outcome": "applied"})
    w.reg.retire_card_tokens("synthetic-card")

    if change == "epoch":
        flag_path = w.data / "flags" / "notify.json"
        flags = json.loads(flag_path.read_text())
        flags["route_epoch"] = 2
        flag_path.write_text(json.dumps(flags))
    elif change == "user":
        w.settings["allowed_user_ids"] = {"other"}
    elif change == "project":
        w.settings["project_ids"] = {2}
    elif change == "origin":
        rec = w.reg.followup(payload["command_id"])
        w.reg.put_followup(payload["command_id"], {
            **rec, "origin": {**rec["origin"], "channel_id": "foreign-room"}})

    asyncio.run(w.actions.sweep_followups())
    assert w.reg.followup(payload["command_id"]) is None
    if change is None:
        assert w.client.calls == [("message", {"type": "text", "text": "反映しました。"},
                                   {"user_id": "operator", "channel_id": None})]
    else:
        assert w.client.calls == []


def test_human_receipt_uses_the_epoch_of_the_origin_channel(tmp_path):
    w = world(tmp_path)
    actor = "lineworks:40029600:operator"
    default_route = {"route_id": "default", **SCOPE}
    extra_route = {**default_route, "route_id": "team", "channel_id": "room-b"}
    w.settings["route_epoch"] = 3
    w.settings["routes"] = [default_route, extra_route]
    w.settings["route_epochs_by_channel"] = {SCOPE["channel_id"]: 3, "room-b": 1}
    (w.data / "flags" / "notify.json").write_text(json.dumps({
        "interactive": True, "transport": "lineworks", "route_epoch": 3,
        "routes": [default_route, extra_route], "route_epochs": {"team": 1}}))
    token_context = {**w.reg.token(TOKEN), "channel_id": "room-b", "route_epoch": 1}
    w.reg.put_tokens({TOKEN: token_context})
    origin = {**SCOPE, "channel_id": "room-b"}
    payload = envelopes.request_create(actor, token_context["context"], {
        "title": "完全合成タスク", "reason": "合成の確認理由"})
    confirm_id = "a" * 16
    w.reg.put_confirm(confirm_id, {
        "actor": actor, "token": TOKEN, "origin": origin, "payload": payload})

    asyncio.run(w.actions._confirm(confirm_id, False, "operator", actor))
    assert w.reg.followup(payload["command_id"])["route_epoch"] == 1
    w.client.calls.clear()
    _result(w, payload["command_id"], {"outcome": "applied"})
    asyncio.run(w.actions.sweep_followups())
    assert w.client.calls == [("message", {"type": "text", "text": "反映しました。"},
                               {"user_id": "operator", "channel_id": None})]


def test_human_receipt_is_tracked_before_publication_can_lose_its_ack(tmp_path, monkeypatch):
    w = world(tmp_path)
    actor = "lineworks:40029600:operator"
    payload = envelopes.request_create(actor, w.reg.token(TOKEN)["context"], {
        "title": "完全合成タスク", "reason": "合成の確認理由"})
    confirm_id = "a" * 16
    w.reg.put_confirm(confirm_id, {
        "actor": actor, "token": TOKEN, "origin": SCOPE, "payload": payload})
    publish = w.actions._publish

    async def interrupted(payload):
        await publish(payload)
        raise OSError("synthetic lost publication acknowledgement")

    monkeypatch.setattr(w.actions, "_publish", interrupted)
    with pytest.raises(OSError):
        asyncio.run(w.actions._confirm(confirm_id, False, "operator", actor))
    assert w.client.calls[-1][1]["text"] == "受付結果を確認できませんでした。結果の通知をお待ちください。"
    assert command_files(w) == [payload]
    assert w.reg.followup(payload["command_id"]) is not None
    asyncio.run(w.actions._confirm(confirm_id, False, "operator", actor))
    assert command_files(w) == [payload]
    w.client.calls.clear()
    _result(w, payload["command_id"], {"outcome": "applied"})
    asyncio.run(w.actions.sweep_followups())
    assert w.client.calls[-1][1]["text"] == "反映しました。"


def test_dm_summary_word_answers_privately_from_the_snapshot(tmp_path, monkeypatch):
    import access_log
    from adapters.common import summary
    w = world(tmp_path, action="summary")
    seen = []

    def answer(snapshot, rest, **kw):
        seen.append((snapshot, rest, kw))
        return {"text": "【📊 MCS サマリー】\n対象: 全患者"}
    monkeypatch.setattr(summary, "answer", answer)

    async def scenario():
        await w.actions.handle(event(text="サマリー mine name:山田", channel=None))
        assert w.client.calls[-1][2] == {"user_id": "operator", "channel_id": None}
        w.settings["snapshot"] = "/synthetic/ledger-snapshot.db"
        await w.actions.handle(event(text="サマリー mine name:山田", channel=None))
        # a shared room never answers, a non-allowlisted user is ignored
        await w.actions.handle(event(text="サマリー", channel=SCOPE["channel_id"]))
        await w.actions.handle(event(text="サマリー", user="stranger", channel=None))
    asyncio.run(scenario())
    assert [(s, r) for s, r, _ in seen] == [
        ("/synthetic/ledger-snapshot.db", "mine name:山田")]
    assert seen[0][2]["allowed"] == [1] and seen[0][2]["dialect"] == "plain"
    entry, = access_log.read(w.data)
    assert (entry["actor"], entry["op"]) == ("lineworks:40029600:operator", "summary")


@pytest.mark.parametrize("text", ["", "   ", "　　"])
def test_dm_without_words_is_ignored(tmp_path, text):
    """Regression: an empty or blank DM (image, sticker, spaces) raised
    in the summary-word check and was recorded as an unknown callback."""
    w = world(tmp_path, action="summary")
    asyncio.run(w.actions.handle(event(text=text, channel=None)))
    assert w.client.calls == []


def _hold_api_lock(w):
    import threading

    from adapters.lineworks import delivery
    held, release = threading.Event(), threading.Event()

    def hold():
        with delivery.api_lock(str(w.data)):
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(5)
    return holder, release


def _summary_followup(w):
    asyncio.run(w.actions.handle(event(postback="mcs:a:" + TOKEN)))
    request_id = command_files(w)[0]["request_id"]
    _result(w, request_id, {"request_id": request_id, "outcome": "applied",
                            "action": "summary", "body": "合成の要約"})


def test_followup_dm_waits_out_a_briefly_held_api_lock(tmp_path, monkeypatch):
    from adapters.lineworks import actions
    w = world(tmp_path, action="summary")
    _summary_followup(w)
    holder, release = _hold_api_lock(w)

    async def first_retry_releases(_seconds):
        release.set()
        await asyncio.to_thread(holder.join, 5)

    monkeypatch.setattr(actions.asyncio, "sleep", first_retry_releases)
    asyncio.run(w.actions.sweep_followups())
    assert len(w.client.calls) == 1
    assert "合成の要約" in w.client.calls[0][1]["text"]


def test_followup_survives_a_lock_held_past_the_retry_budget(tmp_path, monkeypatch):
    from adapters.lineworks import actions
    from adapters.lineworks.client import ClientError
    w = world(tmp_path, action="summary")
    _summary_followup(w)
    holder, release = _hold_api_lock(w)

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(actions.asyncio, "sleep", no_wait)
    with pytest.raises(ClientError):
        asyncio.run(w.actions.sweep_followups())
    release.set()
    holder.join(5)
    assert w.client.calls == []
    assert len(w.reg.followups()) == 1
    asyncio.run(w.actions.sweep_followups())
    assert len(w.client.calls) == 1
    assert w.reg.followups() == {}


def test_other_send_errors_stay_at_most_once(tmp_path):
    from adapters.lineworks.client import ClientError
    w = world(tmp_path)
    w.client.error = ClientError("server_error", 500)
    with pytest.raises(ClientError):
        asyncio.run(w.actions._say("operator", "合成の個別回答"))
    assert len(w.client.calls) == 1


@pytest.mark.parametrize("error", [OSError("synthetic disk full"), ValueError("command_too_large")])
def test_unpublished_confirm_failure_replies_and_allows_retry(tmp_path, monkeypatch, error):
    w = world(tmp_path)
    actor = "lineworks:40029600:operator"
    payload = envelopes.request_create(actor, w.reg.token(TOKEN)["context"], {
        "title": "完全合成タスク", "reason": "合成の確認理由"})
    confirm_id = "b" * 16
    w.reg.put_confirm(confirm_id, {
        "actor": actor, "token": TOKEN, "origin": SCOPE, "payload": payload})
    publish = w.actions._publish

    async def failing(payload):
        raise error

    monkeypatch.setattr(w.actions, "_publish", failing)
    asyncio.run(w.actions._confirm(confirm_id, False, "operator", actor))
    assert w.client.calls[-1][1]["text"] == "送信に失敗しました。もう一度「確定する」を押してください。"
    assert command_files(w) == []
    assert w.reg.take_confirm(confirm_id, False) == "taken"
    w.reg.end_confirm(confirm_id)
    monkeypatch.setattr(w.actions, "_publish", publish)
    asyncio.run(w.actions._confirm(confirm_id, False, "operator", actor))
    assert w.client.calls[-1][1]["text"] == "受け付けました。結果は反映後に表示されます。"
    assert command_files(w) == [payload]
    assert w.reg.followup(payload["command_id"]) is not None


def test_rate_limited_followup_is_restored_for_the_next_sweep(tmp_path):
    """Regression: a 429 (nothing sent) lost the operation-result DM because
    the followup was dropped before send and only restored on sender_busy."""
    from adapters.lineworks.client import ClientError
    w = world(tmp_path, action="summary")
    asyncio.run(w.actions.handle(event(postback="mcs:a:" + TOKEN)))
    first = command_files(w)[0]
    _result(w, first["request_id"], {
        "request_id": first["request_id"], "outcome": "applied",
        "action": "summary", "body": "合成の要約"})
    w.client.error = ClientError("rate_limited", 429)
    with pytest.raises(ClientError, match="rate_limited"):
        asyncio.run(w.actions.sweep_followups())
    assert w.reg.followup(first["command_id"]) is not None
    w.client.error = None
    (Path(w.dirs["state"]) / "rate-limit.json").unlink()
    asyncio.run(w.actions.sweep_followups())
    assert w.reg.followup(first["command_id"]) is None
    assert "合成の要約" in w.client.calls[-1][1]["text"]


@pytest.mark.parametrize("project_id,signals", [
    (None, {"synthetic-key": "not-a-dict"}),     # crashed the click
    (True, None),                                # bool passed as project 1
])
def test_malformed_token_scope_is_denied(tmp_path, project_id, signals):
    """A token context naming no valid positive int project is refused,
    as on Discord, instead of raising or passing a bool as project 1."""
    w = world(tmp_path, action="body")
    context = {**w.reg.token(TOKEN), "project_id": project_id,
               "context": {"source_message_id": 100, "source_hash": "a" * 64}}
    if signals is not None:
        context["context"]["signals"] = signals
    w.reg.put_tokens({TOKEN: context})
    asyncio.run(w.actions.handle(event(postback="mcs:a:" + TOKEN)))
    assert command_files(w) == []


def test_bad_due_date_reprompts_with_the_reason_and_keeps_the_dialogue(tmp_path):
    w = world(tmp_path, action="request")
    actor = "lineworks:40029600:operator"
    modal_id = "lw-form-" + envelopes.actor_hash(actor)
    w.reg.put_modal(modal_id, {
        "actor": actor, "user": "operator", "action": "request", "token": TOKEN,
        "origin": {**SCOPE, "message_id": "lw:" + "c" * 32}, "fields": {}, "index": 0,
        "definitions": [{"id": "due_date", "label": "期限 YYYY-MM-DD（任意）",
                         "required": False, "max": 10}]})
    asyncio.run(w.actions._input("operator", actor, "2026/10/20"))
    said = w.client.calls[-1][1]["text"]
    assert said.startswith("入力を確認できませんでした（YYYY-MM-DD 形式）。\n期限")
    assert w.reg.modal(modal_id)["index"] == 0 and command_files(w) == []


def test_a_retry_keeps_the_first_click_time_and_an_old_record_sends_none(tmp_path, monkeypatch):
    """The click time is the human confirm time of a stamp press, so a retry
    of the same click must not freshen it; a followup stored before the
    field existed sends no click time (a stamp press then expires)."""
    w = world(tmp_path, action="summary")
    click = event(postback="mcs:a:" + TOKEN)
    published = []

    async def capture(payload):
        published.append(dict(payload))

    monkeypatch.setattr(w.actions, "_publish", capture)
    asyncio.run(w.actions.handle(click))
    first = published[0]
    record = w.actions.reg.followup(first["command_id"])
    assert record["clicked_at"] == first["clicked_at"]
    monkeypatch.setattr(envelopes.time, "time", lambda: first["clicked_at"] + 600)
    asyncio.run(w.actions.handle(click))
    assert published[1]["clicked_at"] == first["clicked_at"]
    del record["clicked_at"]
    w.actions.reg.put_followup(first["command_id"], record)
    asyncio.run(w.actions.handle(click))
    assert "clicked_at" not in published[2]
    assert published[2]["request_id"] == first["request_id"]

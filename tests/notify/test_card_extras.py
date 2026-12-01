"""📋 自分のタスク / 🗂 未確認一覧 / 🔎 患者内検索 — runner side, plus the
optional button row's component budget. Synthetic temp ledger only."""
from __future__ import annotations

import notify_scope
import json

import pytest

import notify_cards
import notify_card_maintenance
import notify_cmds
import notify_render
import notify_task_views
from notify_testkit import (
    CFG, NOW, ORIGIN, _add_request, _click, _deliver, _delivered_card, _delivered_digest, _msg,
    _spec, led, pinned_clock)

__all__ = ["led", "pinned_clock"]
pytestmark = pytest.mark.usefixtures("pinned_clock")

A = "discord:1001"


def _texts(view):
    return [i["text"] for i in view["items"]]


def test_card_limits_mirror_the_worker_spec():
    """The runner budgets cards with copies of the worker's ceilings."""
    from adapters.common import spec as worker_spec
    assert notify_cards.MAX_COMPONENTS == worker_spec.MAX_COMPONENTS
    assert notify_cards.MAX_BUTTONS == worker_spec.MAX_BUTTONS
    assert notify_cards.MAX_POST_ACTIONS == worker_spec.MAX_POST_ACTIONS


def test_extra_row_is_budgeted(led):
    spec = _delivered_digest(led)
    assert [b["id"] for b in spec["parts"]["action_rows"][-1]] == [
        "digest", "mytasks", "unacked"]
    card = notify_scope.card_row(led.db, 1)
    content = notify_render.card_content(led.db, card)
    content["manifest_id"] = 1
    base = sum(c["type"] != "meta" for c in content["containers"]) \
        + sum(f["type"] == "text" for f in content["footer"])
    # fill the card to 2 slots short of the 40-component ceiling
    rows = notify_cards._action_rows(led.db, card, content, NOW)
    fixed = sum(len(r) + 1 for r in rows[:-1])
    content["containers"] += [{"type": "text", "text": "x"}] * (
        notify_cards.MAX_COMPONENTS - base - fixed - 2)
    rows = notify_cards._action_rows(led.db, card, content, NOW)
    # one slot for the row itself leaves room for one button only
    assert [b["id"] for b in rows[-1]] == ["digest"]
    content["containers"].append({"type": "text", "text": "x"})
    rows = notify_cards._action_rows(led.db, card, content, NOW)
    assert "digest" not in [b["id"] for r in rows for b in r]


def test_patient_search_survives_an_exhausted_optional_button_budget(led):
    _delivered_card(led)
    card = notify_scope.card_row(led.db, 1)
    content = notify_render.card_content(led.db, card)
    content["manifest_id"] = 1
    rows = notify_cards._action_rows(
        led.db, card, content, NOW, reserve=notify_cards.MAX_COMPONENTS)
    ids = {b["id"] for row in rows for b in row}
    assert {"summary", "search"} <= ids
    assert not ids & {"digest", "mytasks", "unacked"}


def test_my_tasks_matches_display_name_overdue_first(led):
    spec = _delivered_digest(led)
    later = _add_request(led, "来週の確認", "山田 太郎（みどり訪看）", "2026-12-01")
    late = _add_request(led, "昨日の確認", "山田太郎", "2026-01-01")
    undated = _add_request(led, "期限なし", "山田 太郎", status="in_progress")
    _add_request(led, "他人", "山田 太郎子")
    _add_request(led, "完了済み", "山田 太郎", "2026-01-01", status="done")
    r = _click(led, spec, "mytasks", {"name": "山田　太郎"})
    assert (r["outcome"], r["action"]) == ("applied", "list")
    view = r["list"]
    assert view["head"] == ["未完了 3件（うち期限切れ 1件）"]
    assert _texts(view) == [
        f"・患者A: 昨日の確認 — 期限 2026-01-01 ⚠期限切れ #{late}",
        f"・患者A: 来週の確認 — 期限 2026-12-01 #{later}",
        f"・患者A: 期限なし — ⏳対応中 #{undated}"]
    assert all(i["project_id"] == 1 for i in view["items"])
    assert view["notes"][0].startswith("※ 担当者欄が表示名")
    assert not any("対応がなかったことを意味しません" in n for n in view["notes"])
    # a different name is a different command — never a conflict
    other = _click(led, spec, "mytasks", {"name": "佐藤"})
    assert other["list"]["items"] == []
    stored = [json.loads(x[0]) for x in led.db.execute(
        "SELECT receipt_json FROM command_receipts")]
    assert all("list" not in s for s in stored)


def test_list_counts_respect_the_plugin_project_scope(led):
    """Head counts cover only the projects the plugin may show — the
    plugin's static project list rides in input.projects."""
    spec = _delivered_digest(led)
    led.db.execute("INSERT INTO patients(project_id,patient_name,"
                   "is_archived) VALUES(2,'患者B',0)")
    _add_request(led, "範囲内", "山田", "2026-01-01")
    _add_request(led, "範囲外", "山田", "2026-01-01", pid=2)
    view = _click(led, spec, "mytasks",
                  {"name": "山田", "projects": [1]})["list"]
    assert view["head"] == ["未完了 1件（うち期限切れ 1件）"]
    assert [i["project_id"] for i in view["items"]] == [1]
    assert _click(led, spec, "mytasks", {"name": "山田"})["list"]["head"] \
        == ["未完了 2件（うち期限切れ 2件）"]
    view = _click(led, spec, "unacked", {"projects": [2]})["list"]
    assert view["head"][0] == "未確認 0件（うち担当者あり 0件）"
    for bad in ({"projects": []}, {"projects": ["1"]}, {"projects": [0]},
                {"projects": 1}, {"projects": [1] * 1001}):
        req = {"version": 1, "op": "notification", "command_id": "x:y",
               "actor": A, "token": "a" * 32, "input": bad,
               "origin": dict(ORIGIN, message_id="m-9")}
        assert notify_cmds.validate_int(req) is not None


def test_my_tasks_without_name_says_why(led):
    spec = _delivered_digest(led)
    _add_request(led, "件", "山田")
    view = _click(led, spec, "mytasks")["list"]
    assert view["items"] == [] and "表示名を取得できない" in view["empty"]


def test_unacked_lists_until_acknowledged(led):
    spec = _delivered_card(led)
    digest = _delivered_digest(led)
    view = _click(led, digest, "unacked")["list"]
    assert view["head"][0] == "未確認 1件（うち担当者あり 0件）"
    item = view["items"][0]
    assert (item["project_id"], item["group"]) == (1, "患者A")
    assert "https://www.medical-care.net/projects/medical/1" in item["text"]
    assert "https://discord.com/channels/g1/ch1/m-9" in item["text"]
    assert not any("作業が済んだかどうかは表しません" in n for n in view["notes"])

    _click(led, spec, "assign")
    _deliver(led)
    view = _click(led, digest, "unacked")["list"]
    assert view["head"][0] == "未確認 1件（うち担当者あり 1件）"
    assert "担当中: <@1001>" in view["items"][0]["text"]

    _click(led, _spec(led), "ack")
    _deliver(led)
    view = _click(led, digest, "unacked")["list"]
    assert view["items"] == [] and view["head"][0].startswith("未確認 0件")

    # new content since the ack -> unconfirmed again
    _msg(led, 102, parent=100)
    notify_card_maintenance.sweep(led, CFG, now=NOW)
    assert _click(led, digest, "unacked")["list"]["items"]


def test_unacked_leaves_out_old_cards(led):
    _delivered_card(led)
    spec = _delivered_digest(led)
    old = NOW - notify_task_views.UNACKED_WINDOW_S - 1
    led.db.execute("UPDATE notification_cards SET created_at=?,updated_at=?", (old, old))
    led.db.execute("UPDATE notification_view_manifests SET created_at=?", (old,))
    led.db.commit()
    assert _click(led, spec, "unacked")["list"]["items"] == []


def _ack_slack_root(led):
    from notify_testkit import _dispatch, _intent, _seed_thread, _latest_render
    from slack_testkit import SLACK, SCOPE
    from test_notify_slack import _command, _drain, _settle_parts
    _seed_thread(led, mids=(100,))
    _dispatch(led, _intent(led, payload={"message_ids": [100]}), SLACK)
    render = _latest_render(led)
    spec = json.loads(render["spec_json"])
    assert _drain(led, _command(render))["granted"]
    receipt = _command(render, "transport_receipt")
    assert _drain(led, receipt)["applied"]
    _settle_parts(led, render)
    token = next(b["token"] for row in spec["parts"]["action_rows"] for b in row if b["id"] == "ack")
    assert _drain(led, {"version": 2, "transport": "slack", "op": "notification",
        "command_id": token + ":" + "f" * 16, "actor": "slack:T_SYNTHETIC:U_SYNTHETIC",
        "token": token, "origin": {**SCOPE, "message_id": receipt["message_id"]}})["outcome"] == "applied"
    return dict(led.db.execute("SELECT * FROM notification_cards WHERE card_id=1").fetchone())


@pytest.mark.parametrize("transport", ["discord", "slack", "lineworks"])
def test_unacked_observes_new_content_before_a_card_refresh(led, transport):
    if transport == "slack":
        _ack_slack_root(led)
    else:
        spec = _delivered_card(led)
        _click(led, spec, "ack")
        _deliver(led)
        led.db.execute("UPDATE notification_cards SET transport=?", (transport,))
        led.db.commit()
    assert notify_task_views.unacked_view(led.db, transport, NOW, [1])["items"] == []
    _msg(led, 102, parent=100, body="合成の未確認返信")
    # No sweep or click on this card has persisted a new source generation.
    view = notify_task_views.unacked_view(led.db, transport, NOW, [1])
    assert view["head"][0] == "未確認 1件（うち担当者あり 0件）"
    assert [item["project_id"] for item in view["items"]] == [1]
    assert notify_task_views.unacked_view(led.db, transport, NOW, [2])["items"] == []


@pytest.mark.parametrize("case", ["missing", "pending", "same-scope", "team", "channel", "route", "render-team", "deleted", "project"])
def test_unacked_pending_reply_keeps_scope_and_parent_ack(led, case):
    root = _ack_slack_root(led)
    before = [tuple(row) for row in led.db.execute("SELECT * FROM notification_acknowledgements")]
    _msg(led, 102, parent=100, body="合成の未配信返信")
    with led.db:
        if case in ("deleted", "project"):
            led.db.execute("UPDATE messages SET " + ("body_state='deleted'" if case == "deleted" else "project_id=2")
                           + " WHERE message_id=102")
        elif case != "missing":
            reply = {key: value for key, value in root.items() if key != "card_id"}
            reply.update(card_key=root["card_key"] + "|reply:102", anchor_key=json.dumps({"source": 102}),
                         message_id=None if case == "pending" else "1790000000.000222")
            if case == "team":
                reply["team_id"] = "T_OTHER"
            elif case == "channel":
                reply["channel_id"] = "C_OTHER"
            led.db.execute("INSERT INTO notification_cards (" + ",".join(reply) + ") VALUES ("
                           + ",".join("?" for _ in reply) + ")", tuple(reply.values()))
            reply_id = led.db.execute("SELECT last_insert_rowid()").fetchone()[0]
            # The view consumes retained delivery metadata, not the network.
            sent = dict(led.db.execute("SELECT * FROM notification_renders WHERE card_id=1 AND state='delivered'").fetchone())
            sent.update(card_id=reply_id, delivery_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", correlation="synthetic-reply")
            if case == "route":
                sent["route_epoch"] += 1
            elif case == "render-team":
                sent["team_id"] = "T_OTHER"
            led.db.execute("INSERT INTO notification_renders (" + ",".join(sent) + ") VALUES ("
                           + ",".join("?" for _ in sent) + ")", tuple(sent.values()))
    view = notify_task_views.unacked_view(led.db, "slack", NOW, [1])
    waiting = [item for item in view["items"] if "返信（カード準備中）" in item["text"]]
    assert bool(waiting) is (case not in ("same-scope", "deleted", "project"))
    assert [tuple(row) for row in led.db.execute("SELECT * FROM notification_acknowledgements")] == before
    assert notify_task_views.unacked_view(led.db, "slack", NOW, [2])["items"] == []


def test_search_opens_modal_then_answers_hits(led):
    spec = _delivered_card(led)
    for mid, body in ((102, "昨日から 発熱 あり。解熱剤を使用"),
                      (103, "発熱なし、食欲あり")):
        _msg(led, mid, parent=100, body=body, prof="看護師")
    first = _click(led, spec, "search")
    assert first["modal"] is True and first["action"] == "search"
    r = _click(led, spec, "search", {"query": "発熱 解熱"})
    view = r["list"]
    assert view["head"][0].startswith("1件（取得済み原資料・新しい投稿順）")
    assert view["items"] == [{"project_id": 1, "text":
                              "・09-24 08:42 投稿#102 看護師: 昨日から 発熱 あり。解熱剤を使用"}]
    assert any(n.startswith("履歴取得:") for n in view["notes"])
    # the hits reach the clicker once — never the durable receipt
    stored = led.db.execute("SELECT receipt_json FROM command_receipts "
                            "ORDER BY rowid DESC LIMIT 1").fetchone()[0]
    assert "解熱剤" not in stored
    none = _click(led, spec, "search", {"query": "該当しない語"})["list"]
    assert none["items"] == [] and none["head"][0].startswith("0件")


def test_search_caps_hits_and_offers_bounded_continuation(led):
    spec = _delivered_card(led)
    for mid in range(110, 110 + notify_task_views.SEARCH_HITS + 3):
        _msg(led, mid, parent=100, body="定期訪問")
    view = _click(led, spec, "search", {"query": "訪問"})["list"]
    assert len(view["items"]) == 5
    assert view["next_cursor"] is not None and not view["range_complete"]


@pytest.mark.parametrize("inputs", [
    {}, {"query": ""}, {"query": "x" * 501}, {"other": "x"}, "x",
    {"query": 1}])
def test_bad_input_is_rejected(inputs):
    req = {"version": 1, "op": "notification",
           "command_id": f"{'a' * 32}:{'b' * 16}", "actor": A,
           "token": "a" * 32, "origin": ORIGIN, "input": inputs}
    assert notify_cmds.validate_int(req) == "bad_input"

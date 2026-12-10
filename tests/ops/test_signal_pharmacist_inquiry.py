"""Synthetic pharmacy-to-physician inquiries awaiting a reply on the record."""
import json

import pytest

from common_testkit import ledger_fixture
import mcs_signals
import signal_detectors
from ops_testkit import DAY, NOW, _msg
import signal_policy
from inference_version import CURRENT_VERSION, VERSION_KEY

CFG = {"self_professions": ["薬剤師"], "self_organizations": ["合成薬局"]}

store = ledger_fixture(name="store")


def _inquiry(db, mid, *, pid=1, to="主治医", action="処方変更の提案", org="合成薬局", age=5, parent=None,
             meds=(), quote=None):
    _msg(db, mid, pid=pid, ts=NOW - age * DAY, chash=f"h{mid}", body="合成の照会です。",
         prof="薬剤師", org=org, parent=parent)
    db.execute("INSERT INTO artifacts(kind,message_id,content,meta) VALUES('extract_llm',?,?,?)",
               (mid, json.dumps({"requests": [{"to": to, "action": action, "evidence": quote}],
                                 "meds": [{"name": name} for name in meds]}),
                json.dumps({VERSION_KEY: CURRENT_VERSION, "hash": f"h{mid}"})))
    db.commit()


def _run(db, cfg=CFG):
    return list(signal_detectors._pharmacist_inquiry(db, NOW, signal_policy.resolved_thresholds(db), cfg))


def test_own_inquiry_without_reply_is_a_candidate(store):
    _inquiry(store.db, 1)
    [(key, sig)] = _run(store.db)
    assert sig["type"] == "pharmacist_inquiry_unanswered"
    assert sig["evidence"] == {"message_ids": [1], "request_actions": ["処方変更の提案"]}
    assert "記録上の返答を確認できませんでした" in sig["note"] and "記録外" in sig["note"]
    assert "MCSの外で対応済みなら記録できます" in sig["note"]


@pytest.mark.parametrize("reply", [
    {"prof": "看護師", "org": "合成訪看", "parent": 1},       # someone else answered in the thread
    {"prof": "医師", "org": "合成医院", "parent": None},       # a physician posted in the room
    {"prof": "医師", "org": "合成薬局", "parent": 1},          # a physician sharing our organization
])
def test_later_reply_suppresses(store, reply):
    _inquiry(store.db, 1)
    _msg(store.db, 2, pid=1, ts=NOW - 4 * DAY, chash="h2", **reply)
    _sender(store.db, 2, 2)
    assert _run(store.db) == []


@pytest.mark.parametrize("reply", [
    {"prof": "看護師", "org": "合成訪看", "parent": 1, "sender": 1},   # the inquirer's own post under another org
    {"prof": "看護師", "org": "", "parent": 1, "sender": 2},          # organization unknown
])
def test_own_or_unattributed_thread_post_is_not_a_reply(store, reply):
    _inquiry(store.db, 1)
    sender = reply.pop("sender")
    _msg(store.db, 2, pid=1, ts=NOW - 4 * DAY, chash="h2", **reply)
    _sender(store.db, 2, sender)
    assert len(_run(store.db)) == 1


@pytest.mark.parametrize("kwargs", [
    {"action": "キラナの減量", "meds": ["キラナ"]},
    {"action": "減量のご検討", "quote": "キラナを減量していただけますか", "meds": ["キラナ"]},
    {"action": "ラコールNF200mLを中止", "meds": ["ラコールNF"]},       # dose written right after the name
    {"action": "ラコールNF200㎖を中止", "meds": ["ラコールNF"]},        # the same unit in another form
    {"action": "ラコールNF200ｍＬを中止", "meds": ["ラコールNF"]},
    {"action": "降圧薬の中止", "quote": "薬剤師から降圧薬の中止をご相談します"},
    {"action": "薬局製剤の継続可否を確認"},
    {"action": "ビタミンB1 10mgへ減量", "meds": ["ビタミンB1"]},
    {"action": "ロキソニンテープの中止", "meds": ["ロキソニン"]},        # a dosage form right after the name
])
def test_inquiry_naming_an_extracted_medicine_is_a_candidate(store, kwargs):
    _inquiry(store.db, 1, **kwargs)
    assert len(_run(store.db)) == 1


@pytest.mark.parametrize("kwargs", [
    {"action": "アセスメント日程の調整", "meds": ["アセス"]},          # name inside a longer word
    {"action": "ABCDE評価の共有", "meds": ["ABC"]},                     # Latin name inside a longer word
    {"action": "候補日の選択", "quote": "薬剤師と調整した候補日から選んでください"},  # 薬 only in a job title
    {"action": "薬局との訪問日の調整"},                                  # 薬 only in a place
    {"action": "ビタミンB12の再検査", "meds": ["ビタミンB1"]},           # a digit continuing the name
    {"action": "ロキソニンセンターへの連絡", "meds": ["ロキソニン"]},    # katakana that is not a dosage form
])
def test_non_medication_requests_are_not_inquiries(store, kwargs):
    _inquiry(store.db, 1, **kwargs)
    assert _run(store.db) == []


@pytest.mark.parametrize("text, name, named", [
    ("ABCOD錠を減量", "ABC", True),           # a dosage form after a Latin-ending name
    ("ABCODEを減量", "ABC", False),
    ("ロキソニンパップを中止", "ロキソニン", True),
    ("ロキソニンセンターへ連絡", "ロキソニン", False),
    ("ロキソニンテープカットしてもよいですか", "ロキソニン", True),  # what follows the form is not judged
    ("ロキソニンテープケースの持参", "ロキソニン", True),
    ("ロキソプロフェンNaﾃｰﾌﾟの中止", "ロキソプロフェンNa", True),     # half-width form after a Latin end
    ("ロキソニンテープ100mgを中止", "ロキソニン", True),
    ("ゴウセイカプセルセットを中止", "ゴウセイカプセルセット", True),  # the full product name itself
    ("ゴウセイカプセルセットを中止", "ゴウセイ", True),            # its head name with the form
])
def test_names_medicine_accepts_known_dosage_forms(text, name, named):
    assert signal_detectors._names_medicine(text, name) is named


def _sender(db, mid, sender_id):
    db.execute("UPDATE messages SET sender_id=? WHERE message_id=?", (sender_id, mid))
    db.commit()


@pytest.mark.parametrize("reply", [
    {"prof": "薬剤師", "org": "合成薬局", "parent": 1},        # only our own follow-up
    {"prof": "歯科医師", "org": "合成薬局", "parent": None},   # a dentist is not a physician
    {"prof": "看護師", "org": "合成訪看", "parent": None},     # an unrelated post in the room
])
def test_own_follow_up_or_unrelated_post_is_not_a_reply(store, reply):
    _inquiry(store.db, 1)
    _msg(store.db, 2, pid=1, ts=NOW - 4 * DAY, chash="h2", **reply)
    store.db.commit()
    assert len(_run(store.db)) == 1


@pytest.mark.parametrize("to", ["医師", "主治医", "主治医師", "担当医", "担当医師", "往診医", "往診医師",
                                "訪問医師", "在宅医師", "Dr."])
def test_physician_spellings_are_inquiry_targets(store, to):
    _inquiry(store.db, 1, to=to)
    assert len(_run(store.db)) == 1


@pytest.mark.parametrize("kwargs", [
    {"org": "他の薬局"}, {"to": "薬剤師"}, {"to": "ケアマネ"}, {"to": "医療事務"}, {"to": "先生"},
    {"action": "訪問日の調整"}, {"action": "訪問日の変更"}, {"action": "次回訪問の提案"},
    {"age": 1}, {"age": 200},
])
def test_out_of_scope_inquiries_do_not_fire(store, kwargs):
    _inquiry(store.db, 1, **kwargs)
    assert _run(store.db) == []


def test_needs_own_organization_config(store):
    _inquiry(store.db, 1)
    assert _run(store.db, {"self_professions": ["薬剤師"]}) == []


def test_own_inquiry_is_not_also_a_visibility_signal(store):
    _inquiry(store.db, 1)
    _inquiry(store.db, 2, pid=2, org="合成訪看")
    found = signal_detectors._rx_request_visibility(store.db, NOW, signal_policy.resolved_thresholds(store.db), CFG)
    assert [sig["evidence"]["message_ids"] for _, sig in found] == [[2]]


def test_resolution_records_the_reply(store):
    _inquiry(store.db, 1)
    [(_, sig)] = _run(store.db)
    _msg(store.db, 2, pid=1, ts=NOW - 1 * DAY, chash="h2", prof="医師", org="合成医院")
    store.db.commit()
    resolved = mcs_signals._resolution(store.db, {**sig, "state": "open"}, NOW, signal_policy.resolved_thresholds(store.db), CFG)
    assert resolved["cause"] == "reply_observed"

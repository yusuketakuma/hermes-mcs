"""Shared cards show only the five allowed pharmacy details, on wholly synthetic posts."""
import json

import pytest

import read_model
import structured_view
from inference_version import CURRENT_VERSION, VERSION_KEY
from extraction_predicates import current_projection_id
from semantic_projection import PROJECTION_VERSION
from notify_lineworks_testkit import LINEWORKS
from notify_testkit import CFG, NOW, _dispatch, _intent, _latest_render, _msg, _patient, led as led
from slack_testkit import SLACK

BODY = "本人の薬は冷蔵保管です。キーパーソンは合成長女です。一包化で配薬しています。"
STORAGE = "本人の薬は冷蔵保管です。"


def _extract(led, mid, context, *, events=None, kind="extract_llm"):
    content_hash = led.db.execute(
        "SELECT content_hash FROM messages WHERE message_id=?", (mid,)).fetchone()[0]
    document = {"summary": "合成の要約", "patient_context": context, **({"events": events} if events else {})}
    led.db.execute(
        "INSERT INTO artifacts(kind,project_id,message_id,content,meta,created_at) VALUES(?,1,?,?,?,?)",
        (kind, mid, json.dumps(document, ensure_ascii=False),
         json.dumps({VERSION_KEY: CURRENT_VERSION, "hash": content_hash, "extract_version": 7}), NOW))
    led.db.commit()


def _item(category, evidence, details=(), subject="patient"):
    return {"category": category, "text": evidence, "evidence": evidence, "subject": subject,
            "details": list(details)}


def _storage():
    return _item("medication_management", STORAGE,
                 [{"key": "storage_status", "value": "冷蔵保管", "evidence": STORAGE}])


def _seed(led, context, body=BODY, **kw):
    _patient(led)
    _msg(led, 100, body=body)
    _msg(led, 101, parent=100, body="合成の返信です。")
    _extract(led, 100, context, **kw)


def _card_text(led, cfg):
    assert _dispatch(led, _intent(led), cfg)["dispatched"]
    spec = json.loads(_latest_render(led)["spec_json"])
    return "\n".join(c.get("text", "") for c in spec["parts"]["containers"])


def _shows_fridge(led, body, evidence=None):
    item = _item("medication_management", body, [{"key": "storage_place", "value": "冷蔵庫", "evidence": evidence or body}])
    _seed(led, [item], body=body)
    return "服薬管理（保管場所）: 「冷蔵庫」" in _card_text(led, SLACK)


@pytest.mark.parametrize("cfg", [CFG, SLACK, LINEWORKS], ids=["discord", "slack", "lineworks"])
def test_a_storage_detail_shows_one_line_on_every_platform(led, cfg):
    _seed(led, [_storage()])
    text = _card_text(led, cfg)
    assert text.count("服薬管理（保管状況）: 「冷蔵保管」") == 1


def test_other_details_and_identity_categories_in_the_same_parent_never_leak(led):
    mixed = _item("medication_management", BODY, [
        {"key": "storage_status", "value": "冷蔵保管", "evidence": STORAGE},
        {"key": "support_method", "value": "一包化", "evidence": "一包化で配薬しています。"},
        {"key": "supporter", "value": "合成長女", "evidence": "キーパーソンは合成長女です。"}])
    _seed(led, [mixed, _item("contacts", "キーパーソンは合成長女です。"),
                _item("demographics", "本人の薬は冷蔵保管です。")])
    lines = structured_view.structured_lines(led.db, 100, plain=True)
    pharmacy = [line for line in lines if line.startswith("服薬管理（")]
    assert pharmacy == ["服薬管理（保管状況）: 「冷蔵保管」"]
    assert not any("合成長女" in line or "一包化" in line for line in pharmacy)


def test_a_post_without_the_allowed_details_renders_as_before(led, monkeypatch):
    _seed(led, [_item("living", "本人の薬は冷蔵保管です。")])
    after = structured_view.structured_lines(led.db, 100, plain=True)
    monkeypatch.setattr(structured_view, "_pharmacy_detail_lines", lambda db, mid, context: [])
    assert structured_view.structured_lines(led.db, 100, plain=True) == after


@pytest.mark.parametrize("subject,suffix", [("family", "(対象:家族)"), ("other", "(対象:本人以外)")])
def test_a_non_patient_detail_keeps_its_subject(led, subject, suffix):
    item = _storage()
    _seed(led, [{**item, "subject": subject}])
    assert f"服薬管理（保管状況）: 「冷蔵保管」{suffix}" in structured_view.structured_lines(led.db, 100)


def test_the_inquiry_event_label_does_not_claim_completion(led):
    body = "合成薬Aの用量を処方医に疑義照会しました。"
    _seed(led, [], body=body, events=["prescription_inquiry"])
    lines = structured_view.structured_lines(led.db, 100, plain=True)
    assert "区分: 処方の照会・提案の記載" in lines


def test_a_canonical_projection_still_shows_the_extraction_detail(led):
    _seed(led, [_storage()])
    content_hash = led.db.execute("SELECT content_hash FROM messages WHERE message_id=100").fetchone()[0]
    inserted = led.db.execute(
        "INSERT INTO artifacts(kind,project_id,message_id,content,meta,created_at) VALUES(?,1,100,?,?,?)",
        ("canonical_projection", json.dumps({"summary": "合成の投影", "facts": []}),
         json.dumps({VERSION_KEY: CURRENT_VERSION, "hash": content_hash,
                     "projection_version": PROJECTION_VERSION}), NOW)).lastrowid
    led.db.commit()
    selected = led.db.execute(f"SELECT {current_projection_id()} FROM messages m WHERE m.message_id=100").fetchone()[0]
    assert selected == inserted
    assert "服薬管理（保管状況）: 「冷蔵保管」" in structured_view.structured_lines(led.db, 100)


@pytest.mark.parametrize("change", ["edited", "deleted"])
def test_an_edited_or_deleted_source_shows_no_detail(led, change):
    _seed(led, [_storage()])
    if change == "edited":
        led.db.execute("UPDATE messages SET body_text=?, content_hash=? WHERE message_id=100",
                       ("合成の別本文です。", f"{999:064x}"))
    else:
        led.db.execute("UPDATE messages SET body_state='deleted' WHERE message_id=100")
    led.db.commit()
    assert not any(line.startswith("服薬管理（")
                   for line in structured_view.structured_lines(led.db, 100))


@pytest.mark.parametrize("body,key,value", [
    ("本人の薬は冷蔵保管していません。", "storage_status", "冷蔵保管"),
    ("以前は冷蔵庫、現在は常温で保管しています。", "storage_place", "冷蔵庫"),
    ("母が自分の薬を冷蔵庫に保管しています。", "storage_place", "冷蔵庫"),
    ("本人の薬は冷蔵庫で保管しているかは未確認です。", "storage_place", "冷蔵庫"),
])
def test_negated_past_or_another_persons_storage_value_is_not_a_patient_current_fact(led, body, key, value):
    item = _item("medication_management", body, [{"key": key, "value": value, "evidence": body}])
    _seed(led, [item], body=body)
    assert not any(line.startswith("服薬管理（") for line in structured_view.structured_lines(led.db, 100))


@pytest.mark.parametrize("body,evidence,shown", [
    pytest.param("先月の訪問時に本人が薬を冷蔵庫で保管していることを確認しました。", "冷蔵庫", False, id="confirmed-at-past-visit"),
    pytest.param("昨日から薬を冷蔵庫で保管しているとのことです。", "冷蔵庫", True, id="reported-ongoing-storage"),
    ("本日の訪問時に本人が薬を冷蔵庫で保管していることを確認しました。", "冷蔵庫", True),
    ("先月の訪問時に本人に確認したところ、薬は冷蔵庫で保管しているとのことです。", "冷蔵庫", False),
    ("昨日から薬を冷蔵庫で保管していないとのことです。", "冷蔵庫", False),
    ("昨日から薬を冷蔵庫で保管しているとのことですが、実際には保管していません。", "冷蔵庫", False),
    ("薬の保管場所は冷蔵庫です。", "冷蔵庫", True),
    ("薬の保管場所は冷蔵庫かもしれません。", "冷蔵庫", False),
    ("来月の薬の保管場所は冷蔵庫です。", "冷蔵庫", False),
    ("薬の保管場所は冷蔵庫です？", "冷蔵庫", False),
    ("薬を冷蔵庫で保管しています。現在、薬の冷蔵庫での保管は中止しました。", "薬を冷蔵庫で保管しています。", False),
    ("薬を冷蔵庫で保管しています。現在、薬の冷蔵庫での保管は中止しました。", None, False),
    ("冷蔵庫の写真を送ります。薬は冷蔵庫で保管しています。", "冷蔵庫", False),
    ("冷蔵庫の写真を送ります。薬は冷蔵庫で保管しています。", "冷蔵庫の写真を送ります。", False),
    ("本人の薬は冷蔵庫で保管しています。冷蔵庫には飲み物もあります。", "本人の薬は冷蔵庫で保管しています。", True),
    ("本人の薬は冷蔵庫で保管しています。母の薬は冷蔵庫で保管していました。", None, True),
    ("本人の薬は冷蔵庫で保管しています。母の薬の冷蔵庫での保管は中止しました。", None, True),
    ("本人の薬は冷蔵庫で保管しています。来月は冷蔵庫での保管を中止する予定です。", None, True),
    ("本人の薬は冷蔵庫で保管していません。母の薬は冷蔵庫で保管しています。", None, False),
    ("冷蔵庫についての連絡です。薬は別室の棚で保管しています。", None, False),
    ("本人の薬は冷蔵庫で保管、副作用なし。", None, True),
    ("本人の薬は冷蔵庫で保管しており副作用はありません。", None, True),
    ("本人の薬は冷蔵庫で保管しており副作用はありませんとのことです。", "冷蔵庫", True),
    ("本人の薬は冷蔵庫で保管していて残薬はありません。", "冷蔵庫", True),
    ("薬の冷蔵庫での保管は中止し再開はしていません。", "冷蔵庫", False),
    ("薬の冷蔵庫での保管は中止し常温に変更しました。", "冷蔵庫", False),
    ("薬の冷蔵庫での保管を中止した後に再開しました。", "冷蔵庫", True),
    ("薬の冷蔵庫での保管を中止した後に再開しましたが、副作用はありません。", "冷蔵庫", True),
    ("薬の冷蔵庫での保管を中止した後に再開しましたが残薬については未確認です。", "冷蔵庫", True),
    ("薬の冷蔵庫での保管を中止した後に再開しました、頭痛の訴えはありませんとのことです、残薬は未確認です。", "冷蔵庫", True),
    ("薬の冷蔵庫での保管を中止した後に再開しましたが、実際には再開していません。", "冷蔵庫", False),
    ("薬の冷蔵庫での保管を中止した後に再開しましたが、再び中止しました。", "冷蔵庫", False),
    ("薬の冷蔵庫での保管を中止した後に再開しましたが、副作用はありませんが今は再び中止しました。", "冷蔵庫", False),
    ("薬の冷蔵庫での保管を中止した後に再開しましたが、今は常温に変更しました。", "冷蔵庫", False),
    ("薬の冷蔵庫での保管を中止した後に常温で再開しましたが、副作用はありません。", "冷蔵庫", False),
    ("薬の冷蔵庫での保管を中止した後に再開したいのですが、副作用はありません。", "冷蔵庫", False),
    ("薬の冷蔵庫での保管を中止し、その後保管を再開しました。", "冷蔵庫", True),
    ("薬の冷蔵庫での保管を中止し通院を再開しました。", "冷蔵庫", False),
    ("薬の冷蔵庫での保管を中止し再開を検討しています。", "冷蔵庫", False),
    ("薬の冷蔵庫での保管を中止する予定です。", "冷蔵庫", False),
    ("現在は冷蔵庫で保管しています。来月から中止する予定です。", "冷蔵庫", True),
    ("本人の薬は冷蔵庫で保管しており残薬については確認しておりません。", "冷蔵庫", True),
    ("本人の薬は冷蔵庫で保管しており保管場所については確認しておりません。", "冷蔵庫", False),
    ("本人の薬は以前から冷蔵庫で保管しています。", "冷蔵庫", True),
    ("以前から薬を冷蔵庫で保管しており、残薬は未確認です。", "冷蔵庫", True),
    ("先月の訪問時とは異なり、現在は薬を冷蔵庫で保管しており残薬は未確認です。", "冷蔵庫", True),
    ("前回の訪問時には、先週から薬を冷蔵庫で保管しており残薬は未確認でした。", "冷蔵庫", False),
    pytest.param("前回処方された薬は冷蔵庫で保管しています。", "冷蔵庫", True, id="storage_boundary-relative-clause"),
    pytest.param("前回は残薬がありましたが、本人の薬は冷蔵庫で保管しています。", "冷蔵庫", True,
                 id="storage_boundary-previous-report"),
    pytest.param("冷蔵庫で保管していましたが、現在は保管を再開しています。", "冷蔵庫", True,
                 id="storage_boundary-explicit-restart"),
    ("先月に処方された薬は冷蔵庫で保管しています。", "冷蔵庫", True),
    ("以前は残薬がありましたが、薬は冷蔵庫で保管しています。", "冷蔵庫", True),
    ("前回の訪問時には、本人の薬は冷蔵庫で保管しており残薬は未確認です。", "冷蔵庫", False),
    ("先月の訪問時には錠剤を冷蔵庫で保管しています。", "冷蔵庫", False),
    ("先月の訪問時には、本人によると、薬を冷蔵庫で保管しています。", "冷蔵庫", False),
    ("前回の訪問時に処方された錠剤を冷蔵庫で保管しています。", "冷蔵庫", True),
    ("先月の訪問時には、今は錠剤を冷蔵庫で保管しています。", "冷蔵庫", True),
    ("先月の訪問時には以前から本人の薬を冷蔵庫で保管しており残薬は未確認です。", "冷蔵庫", False),
    ("以前は冷蔵庫で保管していましたが、今は保管を再開しています。", "冷蔵庫", True),
    ("先月の訪問時には、冷蔵庫で保管していましたが、その後保管を再開しました。", "冷蔵庫", False),
    ("冷蔵庫で保管していましたが、現在は常温で保管を再開しています。", "冷蔵庫", False),
    ("冷蔵庫で保管していましたが、現在は保管の再開を検討しています。", "冷蔵庫", False),
    ("薬を冷蔵庫で保管していましたが、残薬は未確認です。", "冷蔵庫", False),
    ("以前から使っている冷蔵庫での保管は中止しました。残薬は未確認です。", "冷蔵庫", False),
    ("以前から薬を冷蔵庫で保管しているとの情報は誤りで、実際には保管していません。", "冷蔵庫", False),
    pytest.param("先月の訪問時には、以前から薬を冷蔵庫で保管しており副作用はありませんでした。", "冷蔵庫", False,
                 id="storage_tense-past-visit"),
    pytest.param("先月の訪問時には、以前から薬を冷蔵庫で保管しており副作用はありません。", "冷蔵庫", False,
                 id="storage_tense-past-visit-current-report"),
    pytest.param("先月の訪問時には、以前から薬を冷蔵庫で保管していて残薬は未確認でした。", "冷蔵庫", False,
                 id="storage_tense-past-unconfirmed-count"),
    pytest.param("以前から薬を冷蔵庫で保管しています。先月の訪問時に副作用はありませんでした。", "冷蔵庫", True,
                 id="storage_tense-current-storage"),
    pytest.param("薬の冷蔵庫での保管を中止した後に再開しましたが、副作用はありませんでした。", "冷蔵庫", True,
                 id="storage_tense-restarted-storage"),
    ("本人の薬は冷蔵庫で保管していました。", "冷蔵庫", False),
    ("本人の薬は冷蔵庫での保管を中止しました。", "冷蔵庫", False),
    ("本人の薬は以前から冷蔵庫で保管していました。", "冷蔵庫", False),
    ("本人の薬は以前から冷蔵庫で保管していましたが今は中止しました。", "冷蔵庫", False),
    ("本人の薬は冷蔵庫で保管しており頭痛の訴えはありません。", "冷蔵庫", True),
    ("本人の薬は冷蔵庫で保管しておりません。", "冷蔵庫", False),
    ("本人の薬は冷蔵庫で保管していません。副作用はありません。", "冷蔵庫", False),
    ("本人の薬は冷蔵庫で保管していると聞きましたが実際には保管していません。", "冷蔵庫", False),
    ("本人の薬は冷蔵庫に移しており本人は冷蔵庫では保管していません。", "冷蔵庫に移し", False),
    ("本人の薬は冷蔵庫で保管しており確認はしていません。", "冷蔵庫", False),
    ("本人の薬は冷蔵庫で保管しており副作用はありませんが実際には保管していません。", "冷蔵庫", False),
    ("本人の薬は以前は冷蔵庫で保管しており副作用はありません。", "冷蔵庫", False),
    ("本人の薬は冷蔵庫で保管する予定で副作用はありません。", "冷蔵庫", False),
    ("本人の薬は冷蔵庫で保管しているかは未確認です。", "冷蔵庫", False),
])
def test_storage_card_uses_the_storage_predicate_in_the_source(led, body, evidence, shown):
    assert _shows_fridge(led, body, evidence) is shown


@pytest.mark.parametrize("tail,shown", [
    ("本日から常温保管に変更しました。", False),
    ("本日から合成薬Bは常温保管に変更しました。", True),
    ("本日から常温保管に変更する予定はありません。", True),
    ("本日から母の薬は常温保管に変更しました。", True),
    # a stated change needs no date prefix; another medicine or a family member's still does not count
    ("合成薬Aは常温での保管に切り替えました。", False),
    ("常温保管に変更しました。", False),
    ("合成薬Bは常温での保管に切り替えました。", True),
    ("母の薬は常温での保管に切り替えました。", True),
    ("常温保管に変更する予定はありません。", True),
])
@pytest.mark.parametrize("cropped", [True, False], ids=["short-evidence", "whole-evidence"])
def test_storage_change_is_bound_to_the_same_patient_and_medicine(led, tail, shown, cropped):
    first = "合成薬Aは冷蔵庫で保管しています。"
    body = first + tail
    assert _shows_fridge(led, body, first if cropped else body) is shown


@pytest.mark.parametrize("tail", [
    "今日から常温保管に変更する場合は、家族に連絡してください。",
    "今日から常温保管に変更できるか尋ねました。",
    "本日から常温保管に変更したら家族に連絡してください。",
    "常温保管に変更しましたか？",
    "常温保管に変更したいとのことです。",
    "「常温保管に変更しました」と書かれたメモがあります。",
])
@pytest.mark.parametrize("cropped", [True, False], ids=["short-evidence", "whole-evidence"])
def test_storage_conditional_or_questioned_change_does_not_withdraw_current_place(led, tail, cropped):
    first = "合成薬Aは冷蔵庫で保管しています。"
    body = first + tail
    assert _shows_fridge(led, body, first if cropped else body) is True


@pytest.mark.parametrize("body,shown", [
    ("現在は家族が服薬を管理しており、訪問支援を終了しました。", True),
    ("現在は家族が服薬を管理しており、合成薬Bの内服を中止しました。", True),
    ("現在は家族が服薬を管理しており、血糖管理を終了しました。", True),
    ("現在は家族が服薬を管理しており、食事についての管理を終了しました。", True),
    ("現在は家族が服薬を管理しており、管理を終了しました。", False),
    ("現在は家族が服薬を管理しており、服薬管理を終了しました。", False),
    ("現在は家族が服薬を管理しており、薬の管理を中止しました。", False),
    ("家族が管理していました。", False),
    ("以前は本人が薬を管理していましたが、現在は家族が服薬を管理しています。", True),
])
def test_medication_manager_change_is_bound_to_medication_management(led, body, shown):
    detail = {"key": "medication_manager", "value": "家族", "evidence": body}
    _seed(led, [_item("medication_management", body, [detail])], body=body)
    assert ("服薬管理（管理者）: 「家族」" in _card_text(led, SLACK)) is shown


@pytest.mark.parametrize("tail,shown", [
    ("現在は本人が薬を管理しています。", False),
    ("服薬管理を終了しました。", False),
    ("服薬管理は家族から本人に交代しました。", False),
    ("現在も家族が服薬を管理しています。", True),
    ("本人が薬を管理しているかは未確認です。", True),
    ("本人が薬を管理するようになったら連絡します。", True),
    ("服薬管理を終了したら連絡します。", True),
    ("血糖管理を終了しました。", True),
    ("本人が血糖を管理しています。", True),
    ("服薬は本人が管理しています。", False),
    # a later sentence must name medication management itself
    ("管理を終了しました。", True),
    ("食事についての管理を終了しました。", True),
    ("金銭面での管理を終了しました。", True),
    ("体重は管理しています。", True),
])
@pytest.mark.parametrize("cropped", [True, False], ids=["short-evidence", "whole-evidence"])
def test_a_later_handover_or_end_of_medication_management_withdraws_the_manager(led, tail, shown, cropped):
    first = "家族が薬を管理しています。"
    body = first + tail
    detail = {"key": "medication_manager", "value": "家族", "evidence": first if cropped else body}
    _seed(led, [_item("medication_management", body, [detail])], body=body)
    assert ("服薬管理（管理者）: 「家族」" in _card_text(led, SLACK)) is shown


@pytest.mark.parametrize("observation,shown", [("", True), ("先月の訪問時には、", False)])
@pytest.mark.parametrize("onset", ["", "以前から"])
@pytest.mark.parametrize("ending", ["保管しています。", "保管しており残薬は未確認です。", "保管しており副作用はありません。"])
def test_storage_observation_time_is_independent_of_onset_and_other_reports(led, observation, onset, ending, shown):
    assert _shows_fridge(led, f"{observation}{onset}薬を冷蔵庫で{ending}", "冷蔵庫") is shown


def test_storage_scope_without_a_detail_key_requires_the_same_source_predicate():
    from patient_context import noncurrent_detail

    body = "本人の薬は冷蔵庫で保管しており残薬については確認しておりません。"
    assert not noncurrent_detail(body, "冷蔵庫", "冷蔵庫")
    assert noncurrent_detail(body, "冷蔵庫", "冷蔵庫", key="inquiry_result")


@pytest.mark.parametrize("key,value", [("storage_place", "冷蔵庫"), ("storage_status", "冷蔵保管")])
def test_unconfirmed_storage_is_private_with_its_original_evidence(led, key, value):
    body = f"薬についての伝言には「{value}」とだけ書かれていました。"
    detail = {"key": key, "value": value, "evidence": body}
    _seed(led, [_item("medication_management", body, [detail])], body=body)
    row = dict(led.db.execute("SELECT * FROM messages WHERE message_id=100").fetchone())
    assert detail in read_model.message_patient_context(led.db, row)[0]["details"]
    assert "服薬管理（" not in _card_text(led, SLACK)


@pytest.mark.parametrize("drug,shown", [("合成薬A", False), ("現在は合成薬A", False), ("合成薬B", True),
                                       ("薬", False), ("本人の処方薬", False), ("保管中のもの", False)])
def test_storage_withdrawal_is_bound_to_the_written_medicine(led, drug, shown):
    first = "合成薬Aは冷蔵庫で保管しています。"
    body = first + f"{drug}の冷蔵庫での保管は中止しました。"
    detail = {"key": "storage_place", "value": "冷蔵庫", "evidence": first}
    _seed(led, [_item("medication_management", body, [detail])], body=body)
    row = dict(led.db.execute("SELECT * FROM messages WHERE message_id=100").fetchone())
    item = read_model.message_patient_context(led.db, row)[0]
    assert item["evidence"] == body and item["details"] == [detail]
    assert ("服薬管理（保管場所）: 「冷蔵庫」" in _card_text(led, SLACK)) is shown


@pytest.mark.parametrize("body,shown", [
    ("薬の置き場所：台所の棚", True),
    ("薬の置き場所：台所の棚です。", True),
    ("薬の保管場所：\n冷蔵庫。", True),
    ("薬の保管場所：以前は冷蔵庫。", False),
    ("薬の置き場所：台所の棚を検討中。", False),
    ("薬の保管場所：\n未定。", False),
    ("薬の保管状況：冷蔵保管。", True),
    ("薬の保管状況：先月は冷蔵保管。", False),
    ("薬の保管状況：冷蔵保管は中止。", False),
])
def test_storage_heading_shares_only_the_current_written_value(led, body, shown):
    from patient_context import extract_context
    items = extract_context(body)
    _seed(led, items, body=body, kind="extract_v1")
    detail = items[0]["details"][0]
    row = dict(led.db.execute("SELECT * FROM messages WHERE message_id=100").fetchone())
    assert detail in read_model.message_patient_context(led.db, row)[0]["details"]
    label = "保管場所" if detail["key"] == "storage_place" else "保管状況"
    assert (f"服薬管理（{label}）: 「{detail['value']}」" in _card_text(led, SLACK)) is shown


@pytest.mark.parametrize("body,value,shown", [
    ("薬を冷蔵庫で保管しており、残薬は4錠です。", "冷蔵庫", True),
    ("薬を冷蔵庫で保管しており、残薬は4錠ですが、実際には保管していません。", "冷蔵庫", False),
    ("薬は保管棚で保管しています。", "保管棚", True),
    ("薬は保管棚で保管していません。", "保管棚", False),
    ("保管棚の写真です。", "保管棚", False),
])
def test_storage_place_attaches_to_its_own_predicate(led, body, value, shown):
    detail = {"key": "storage_place", "value": value, "evidence": body}
    _seed(led, [_item("medication_management", body, [detail])], body=body)
    assert (f"服薬管理（保管場所）: 「{value}」" in _card_text(led, SLACK)) is shown


def test_other_allowed_details_keep_their_existing_card_projection(led):
    body = "薬の管理者は合成家族、照会の結果は処方継続、相互作用の確認は薬局へ連絡。"
    values = [("medication_manager", "管理者", "合成家族"), ("inquiry_result", "照会・提案の結果", "処方継続"),
              ("interaction_check", "重複・相互作用の確認", "薬局へ連絡")]
    details = [{"key": key, "value": value, "evidence": body} for key, _, value in values]
    _seed(led, [_item("medication_management", body, details)], body=body)
    card = _card_text(led, SLACK)
    for _, label, value in values:
        assert f"服薬管理（{label}）: 「{value}」" in card


@pytest.mark.parametrize("body,value", [
    ("本人の薬は常温で保管しています。", "常温で保管"),
    ("本人の薬は冷蔵保管しており残薬については確認しておりません。", "冷蔵保管"),
])
def test_a_current_patient_storage_value_still_reaches_the_shared_card(led, body, value):
    item = _item("medication_management", body, [{"key": "storage_status", "value": value, "evidence": body}])
    _seed(led, [item], body=body)
    assert f"服薬管理（保管状況）: 「{value}」" in _card_text(led, SLACK)

"""#518 baseline probe: how request targets survive validation in fully synthetic posts."""
import pytest

import extract_validation


CASES = [
    ("A1", "薬剤師へ薬確認をお願いします。", "薬剤師", "薬確認", {}, ("薬剤師", False)),
    ("A2", "看護師に状態確認をお願いします。", "看護師", "状態確認", {}, ("看護師", True)),
    ("A3", "医師宛に連絡をお願いします。", "医師", "連絡", {}, ("医師", False)),
    ("A4", "ケアマネまで連絡をお願いします。", "ケアマネ", "連絡", {}, (None, True)),
    ("A5", "薬局へ残薬確認をお願いします。", "薬局", "残薬確認", {}, ("薬局", False)),
    ("A6", "薬剤師さんへ薬確認をお願いします。", "薬剤師", "薬確認", {}, ("薬剤師", False)),
    ("A7", "医師様に連絡をお願いします。", "医師", "連絡", {}, ("医師", False)),
    ("A8", "ステーションへ状態確認をお願いします。", "ステーション", "状態確認", {}, ("ステーション", False)),
    ("B1", "薬の確認をお願いします。", "薬剤師", "薬確認", {}, (None, True)),
    ("B2", "残薬を確認してください。", "薬剤師", "残薬確認", {}, (None, True)),
    ("B3", "確認をお願いします。", "不明", "確認", {}, ("不明", False)),
    ("C1", "家族から薬剤師へ薬確認をお願いします。", "薬剤師", "薬確認", {"from": "家族"}, ("薬剤師", False)),
    ("C2", "発熱が続く場合は薬剤師へ薬確認をお願いします。", "薬剤師", "薬確認", {"condition": "発熱が続く場合は"}, ("薬剤師", False)),
    ("C3", "薬剤師へ明日までに薬確認をお願いします。", "薬剤師", "薬確認", {"due_text": "明日までに"}, ("薬剤師", False)),
    ("C4", "薬剤師へ薬確認をお願いします。その依頼を取り消しました。", "薬剤師", "薬確認", {}, ("薬剤師", True)),
    ("D1", "明日こちらから薬を確認します。", "薬剤師", "薬確認", {"kind": "self_plan"}, (None, True)),
    ("D2", "薬剤師へ薬の残りを教えていただけますか。", "薬剤師", "残薬確認", {"kind": "question"}, (None, True)),
    ("D3", "薬剤師へ薬確認をお願いできますか。", "薬剤師", "薬確認", {"kind": "question"}, ("薬剤師", False)),
    ("E1", "家族に薬確認をお願いします。", "家族", "薬確認", {}, ("家族", True)),
    ("E2", "調剤薬局へ残薬確認をお願いします。", "調剤薬局", "残薬確認", {}, ("調剤薬局", False)),
]


@pytest.mark.parametrize("name,body,to,action,extra,expected", CASES)
def test_request_target_validation_baseline(name, body, to, action, extra, expected):
    evidence = body.split("。")[0]
    request = {"to": to, "action": action, "kind": extra.pop("kind", "request"), "evidence": evidence, **extra}
    out = extract_validation.validate({"requests": [request]}, body)
    assert len(out["requests"]) == 1
    row = out["requests"][0]
    assert (row.get("to"), row.get("unverified") is True) == expected

"""Synthetic transition questions must not open a confirmed discharge window."""
import pytest

import patient_context_view


@pytest.mark.parametrize("quote", [
    "本人は退院もしましたか？",
    "本人は退院もしませんか？",
    "もし本人が発熱したら、本人は退院します。",
])
def test_unconfirmed_transition_does_not_open_patient_window(quote):
    event = {"quote": quote, "category": "course", "source": "chat",
             "project_id": 1, "message_id": 1, "content_hash": "synthetic",
             "posted_at_ts": 1790000000}
    nearby = {"quote": "本人の合成経過です。", "category": "adl", "source": "chat",
              "project_id": 1, "message_id": 2, "posted_at_ts": 1790000001}
    [result] = patient_context_view.transition_course({"items": [event, nearby]})["items"]
    assert result["anchor_kind"] == "reported"
    assert result["nearby"] == [] and result["no_record"] == []
    assert result["anchor"]["quote"] == quote


def test_explicit_discharge_still_opens_patient_window():
    event = {"quote": "本人は退院もしました。", "category": "course", "source": "chat",
             "project_id": 1, "message_id": 1, "content_hash": "synthetic",
             "posted_at_ts": 1790000000}
    nearby = {"quote": "本人の合成経過です。", "category": "adl", "source": "chat",
              "project_id": 1, "message_id": 2, "posted_at_ts": 1790000001}
    [result] = patient_context_view.transition_course({"items": [event, nearby]})["items"]
    assert result["anchor_kind"] == "patient_current"
    assert result["nearby"] == [nearby]


def test_transition_axis_uses_the_stored_extract_generation(monkeypatch):
    import mcs_queries

    quote = '次回の訪問診療予定日：12/10\n本人は退院しました。'

    def anchor_kind(version):
        event = {"quote": quote, "category": "course", "source": "chat",
                 "project_id": 1, "message_id": 1, "content_hash": "synthetic",
                 "posted_at_ts": 1790000000}
        monkeypatch.setattr(mcs_queries, "current_message_extract_version",
                            lambda db, kind, mid: version)
        return patient_context_view.transition_course({"items": [event]}, db=object())["items"][0]["anchor_kind"]

    assert anchor_kind(None) == "reported"
    assert anchor_kind(11) == "reported"
    assert anchor_kind(12) == "patient_current"


def test_transition_axis_lookup_only_reads_versions_for_transition_items(monkeypatch):
    import mcs_queries

    calls = []
    def version(db, kind, mid):
        calls.append(mid)
        return 12
    monkeypatch.setattr(mcs_queries, "current_message_extract_version", version)
    transition = {"quote": '次回の訪問診療予定日：12/10\n本人は退院しました。', "category": "course",
                  "source": "chat", "project_id": 1, "message_id": 1, "content_hash": "synthetic",
                  "posted_at_ts": 1790000000}
    ordinary = {"quote": "体温は36.5℃です。", "category": "adl", "source": "chat",
                "project_id": 1, "message_id": 2, "content_hash": "synthetic2",
                "posted_at_ts": 1790000001}
    result = patient_context_view.transition_course({"items": [ordinary, transition]}, db=object())
    assert result["items"][0]["anchor_kind"] == "patient_current"
    assert calls == [1]

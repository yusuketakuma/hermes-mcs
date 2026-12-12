"""Synthetic-only reads of patients whose MCS participation is missing or narrow."""
from datetime import datetime, timedelta

import pytest

import homecare_api
import homecare_catalog
import homecare_links as links
import homecare_records as records
import homecare_store
import homecare_visits as visits

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def db(tmp_path):
    connection = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield connection
    connection.close()


def _staff(db):
    return records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                          actor=None, registry=REGISTRY)["staff_id"]


def _patient(db, actor, name, kana, status="active"):
    return records.create(db, "patient", {"name": name, "kana": kana, "phone": "000-0000-0000", "status": status},
                          actor=actor, registry=REGISTRY)["patient_id"]


def _activity(project_id, professions, *, posts=5, fetch_state="complete", history_floor=-1, project_type="patient"):
    return {"project_id": project_id, "patient_name": f"合成MCS{project_id}", "project_type": project_type,
            "fetch_state": fetch_state, "history_floor": history_floor, "posts": posts,
            "professions": professions, "window_days": 30}


def test_participation_lists_unlinked_and_single_profession_patients_without_guessing(db):
    actor = _staff(db)
    unlinked_later = _patient(db, actor, "合成 未参加B", "ゴウセイ ミサンカB")
    unlinked_soon = _patient(db, actor, "合成 未参加A", "ゴウセイ ミサンカA")
    narrow = _patient(db, actor, "合成 偏り", "ゴウセイ カタヨリ")
    mixed = _patient(db, actor, "合成 多職種", "ゴウセイ タショクシュ")
    incomplete = _patient(db, actor, "合成 未取得", "ゴウセイ ミシュトク")
    shared = _patient(db, actor, "合成 共用", "ゴウセイ キョウヨウ")
    ended = _patient(db, actor, "合成 終了", "ゴウセイ シュウリョウ", status="ended")
    tomorrow = (datetime.strptime(visits.site_today(), "%Y-%m-%d") + timedelta(days=1)).date().isoformat()
    visits.create(db, REGISTRY, {"patient_id": unlinked_soon, "staff_id": actor, "kind": "pharmacy.home_visit",
                                 "visit_date": tomorrow, "start_time": "09:00"}, actor=actor)
    links.link(db, narrow, 11, actor=actor)
    links.link(db, mixed, 12, actor=actor)
    links.link(db, incomplete, 13, actor=actor)
    links.link(db, shared, 14, actor=actor, kind="facility_group")
    rows = [
        _activity(11, ["医師"], posts=7),
        _activity(12, ["医師", "薬剤師"], posts=8),
        _activity(13, ["医師"], fetch_state="incomplete", history_floor=None),
        _activity(14, ["医師"], project_type="group"),
    ]

    answer = homecare_api.read(db, "participation", {}, registry=REGISTRY, mcs_patients=lambda: [],
                               mcs_activity=lambda project_ids=None: rows)

    assert [row["patient_id"] for row in answer["unlinked"]] == [unlinked_soon, unlinked_later]
    assert answer["unlinked"][0]["next_visit"]["visit_date"] == tomorrow
    assert ended not in [row["patient_id"] for row in answer["unlinked"]]
    assert answer["narrow"] == [{
        "patient_id": narrow, "name": "合成 偏り", "kana": "ゴウセイ カタヨリ",
        "project_id": 11, "profession": "医師", "posts": 7, "window_days": 30}]
    assert answer["unmeasured"] == {"out_of_scope": 0, "incomplete": 1, "no_posts": 0,
                                    "profession_unknown": 0, "shared_room": 1}
    assert answer["projects"] == [11, 12, 13]


def test_participation_does_not_call_zero_or_unknown_profession_posts_narrow(db):
    actor = _staff(db)
    silent = _patient(db, actor, "合成 記録なし", "ゴウセイ キロクナシ")
    unknown = _patient(db, actor, "合成 職種不明", "ゴウセイ ショクシュフメイ")
    missing = _patient(db, actor, "合成 範囲外", "ゴウセイ ハンイガイ")
    links.link(db, silent, 21, actor=actor)
    links.link(db, unknown, 22, actor=actor)
    links.link(db, missing, 23, actor=actor)
    rows = [_activity(21, [], posts=0), _activity(22, [], posts=4)]

    answer = homecare_api.read(db, "participation", {}, registry=REGISTRY, mcs_patients=lambda: [],
                               mcs_activity=lambda project_ids=None: rows)

    assert answer["narrow"] == []
    assert answer["unmeasured"] == {"out_of_scope": 1, "incomplete": 0, "no_posts": 1,
                                    "profession_unknown": 1, "shared_room": 0}

"""関係する事業所: 台帳・担当者・患者との関係、期間の重複、終了 — 完全合成。"""
import pytest

import homecare_catalog
import homecare_organizations as organizations
import homecare_records
import homecare_store

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    actor = homecare_records.create(db, "staff", {"name": "合成 職員", "qualifications": []}, actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    yield db, actor, pid
    db.close()


def test_create_link_end(world):
    db, actor, pid = world
    org = organizations.create(db, {"name": "合成 医院", "kind": "medical", "phone": "000"}, actor=actor)
    with homecare_store.transaction(db):
        contact = organizations.add_contact_tx(db, {"organization_id": org["organization_id"], "name": "合成 医師",
                                                    "role": "主治医"}, actor=actor)
    with homecare_store.transaction(db):
        link = organizations.link_tx(db, {"patient_id": pid, "organization_id": org["organization_id"],
                                          "contact_id": contact["contact_id"], "relation": "physician",
                                          "started_on": "2026-01-01"}, actor=actor)
    rows = organizations.of_patient(db, pid)
    assert rows[0]["organization_name"] == "合成 医院" and rows[0]["relation_label"] == "主治医"
    assert rows[0]["contact"]["name"] == "合成 医師"
    assert organizations.patients_of(db, org["organization_id"])[0]["patient_id"] == pid
    # 同じ関係の期間の重複は拒まれる
    with pytest.raises(homecare_store.Conflict):
        with homecare_store.transaction(db):
            organizations.link_tx(db, {"patient_id": pid, "organization_id": org["organization_id"],
                                       "relation": "physician", "started_on": "2026-06-01"}, actor=actor)
    with homecare_store.transaction(db):
        organizations.end_link_tx(db, link["link_id"], "2026-06-30", expected_version=link["version"], actor=actor)
    assert organizations.patients_of(db, org["organization_id"]) == []


def _link(db, actor, values):
    with homecare_store.transaction(db):
        return organizations.link_tx(db, values, actor=actor)


def test_links_check_their_references_dates_and_the_contact_of_the_organization(world):
    db, actor, pid = world
    org = organizations.create(db, {"name": "合成 医院", "kind": "medical"}, actor=actor)
    other = organizations.create(db, {"name": "合成 訪問看護", "kind": "nursing"}, actor=actor)
    with homecare_store.transaction(db):
        foreign = organizations.add_contact_tx(db, {"organization_id": other["organization_id"], "name": "合成 看護師"},
                                               actor=actor)
    base = {"patient_id": pid, "organization_id": org["organization_id"], "relation": "physician",
            "started_on": "2026-01-01"}
    with pytest.raises(homecare_records.InvalidFields) as error:
        _link(db, actor, {**base, "contact_id": foreign["contact_id"]})
    assert error.value.fields == ["contact_id"]
    for values, fields in (({"started_on": "2026-02-30"}, ["started_on"]), ({"ended_on": "2025-12-31"}, ["ended_on"]),
                           ({"contact_id": True}, ["contact_id"])):
        with pytest.raises(homecare_records.InvalidFields) as error:
            _link(db, actor, {**base, **values})
        assert error.value.fields == fields
    for values in ({"patient_id": pid + 100}, {"organization_id": 999}):
        with pytest.raises(ValueError, match="not_found"):
            _link(db, actor, {**base, **values})
    with pytest.raises(ValueError, match="not_found"):
        organizations.create(db, {"name": "合成 施設", "kind": "other", "facility_id": 999}, actor=actor)
    with pytest.raises(ValueError, match="not_found"):
        with homecare_store.transaction(db):
            organizations.add_contact_tx(db, {"organization_id": 999, "name": "合成"}, actor=actor)


def test_ending_a_link_needs_an_actor_and_a_real_day_not_before_the_start(world):
    db, actor, pid = world
    org = organizations.create(db, {"name": "合成 医院", "kind": "medical"}, actor=actor)
    link = _link(db, actor, {"patient_id": pid, "organization_id": org["organization_id"], "relation": "physician",
                             "started_on": "2026-03-01"})
    for ended_on in ("", "2026-02-28", "2026-04-31"):
        with pytest.raises(homecare_records.InvalidFields):
            with homecare_store.transaction(db):
                organizations.end_link_tx(db, link["link_id"], ended_on, expected_version=1, actor=actor)
    with pytest.raises(ValueError, match="actor_required"):
        with homecare_store.transaction(db):
            organizations.end_link_tx(db, link["link_id"], "2026-03-31", expected_version=1, actor=None)

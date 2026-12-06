"""Staff external-identity registration and resolution, fully synthetic."""
import pytest

import homecare_api
import homecare_catalog
import homecare_identities
import homecare_records as records
import homecare_store

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def db(tmp_path):
    conn = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield conn
    conn.close()


def _admin(db):
    return records.create(db, "staff", {"name": "合成 管理者", "qualifications": ["pharmacy.pharmacist"]}, actor=None, registry=REGISTRY)


def _staff(db, admin, name="合成 職員"):
    return records.create(db, "staff", {"name": name, "qualifications": ["pharmacy.pharmacist"]}, actor=admin["staff_id"], registry=REGISTRY)


def test_admin_registers_and_resolution_ignores_ended_identities(db):
    admin = _admin(db)
    person = _staff(db, admin)
    row = homecare_identities.create(db, person["staff_id"], "slack_user", "T123:U456", actor=admin["staff_id"])
    assert homecare_identities.staff_for(db, "slack_user", "T123:U456") == person["staff_id"]
    assert homecare_identities.staff_for_actor(db, "slack:T123:U456") == person["staff_id"]
    ended = homecare_identities.end(db, row["identity_id"], actor=admin["staff_id"])
    assert ended["ended_at"] is not None
    assert homecare_identities.staff_for(db, "slack_user", "T123:U456") is None
    kinds = [r["kind"] for r in db.execute("SELECT kind FROM audit_events WHERE kind LIKE 'staff_identity.%' ORDER BY event_id")]
    assert kinds == ["staff_identity.create", "staff_identity.end"]


def test_external_id_is_unique_only_while_active(db):
    admin = _admin(db)
    first, second = _staff(db, admin, "合成 一人目"), _staff(db, admin, "合成 二人目")
    row = homecare_identities.create(db, first["staff_id"], "discord_user", "12345", actor=admin["staff_id"])
    with pytest.raises(ValueError, match="identity_already_linked"):
        homecare_identities.create(db, second["staff_id"], "discord_user", "12345", actor=admin["staff_id"])
    homecare_identities.end(db, row["identity_id"], actor=admin["staff_id"])
    again = homecare_identities.create(db, second["staff_id"], "discord_user", "12345", actor=admin["staff_id"])
    assert again["staff_id"] == second["staff_id"]


def test_workspace_less_chat_ids_are_invalid(db):
    admin = _admin(db)
    person = _staff(db, admin)
    for kind in ("slack_user", "lineworks_user"):
        with pytest.raises(ValueError, match="invalid_fields"):
            homecare_identities.create(db, person["staff_id"], kind, "U456", actor=admin["staff_id"])


def test_only_admin_registers_or_ends_identities(db):
    admin = _admin(db)
    person = _staff(db, admin)
    with pytest.raises(ValueError, match="admin_required"):
        homecare_identities.create(db, person["staff_id"], "discord_user", "1", actor=person["staff_id"])
    row = homecare_identities.create(db, person["staff_id"], "discord_user", "1", actor=admin["staff_id"])
    with pytest.raises(ValueError, match="admin_required"):
        homecare_identities.end(db, row["identity_id"], actor=person["staff_id"])


def test_inactive_staff_and_inactive_owner_do_not_resolve(db):
    admin = _admin(db)
    person = _staff(db, admin)
    homecare_identities.create(db, person["staff_id"], "lineworks_user", "team:user", actor=admin["staff_id"])
    assert homecare_identities.staff_for_actor(db, "lineworks:team:user") == person["staff_id"]
    with pytest.raises(ValueError, match="not_found"):
        homecare_identities.create(db, 9999, "mcs_sender", "99", actor=admin["staff_id"])
    records.update(db, "staff", person["staff_id"], {"active": False}, expected_version=person["version"],
                   actor=admin["staff_id"], registry=REGISTRY)
    assert homecare_identities.staff_for_actor(db, "lineworks:team:user") is None


def test_staff_api_returns_identities_and_write_validates_admin(db):
    admin = _admin(db)
    person = _staff(db, admin)
    answer = homecare_api.write(db, "identity.create", {
        "actor": admin["staff_id"],
        "values": {"staff_id": person["staff_id"], "kind": "mcs_sender", "external_id": "77"}},
        registry=REGISTRY, allowed=None, mcs_patients=list)
    assert answer["record"]["kind"] == "mcs_sender"
    items = homecare_api.read(db, "staff", {}, registry=REGISTRY, mcs_patients=list)["items"]
    row = next(item for item in items if item["staff_id"] == person["staff_id"])
    assert [x["external_id"] for x in row["identities"]] == ["77"]
    with pytest.raises(ValueError, match="admin_required"):
        homecare_api.write(db, "identity.end", {"actor": person["staff_id"], "id": answer["record"]["identity_id"]},
                           registry=REGISTRY, allowed=None, mcs_patients=list)


def test_identity_candidates_come_from_mcs_roster_and_observed_chat_actions(tmp_path):
    import ledger
    import local_chat_homecare as local_hc
    from self_identity import record_station_staff

    source = tmp_path / "ledger.db"
    store = ledger.Ledger(str(source))
    try:
        with store.db:
            record_station_staff(store.db, [{"staff_id": 77, "name": "合成 薬剤師", "station": "合成薬局"}])
            store.db.execute(
                "INSERT INTO notification_cards(card_key,kind,anchor_key,created_at,updated_at) "
                "VALUES('synthetic-card','digest','anchor',0,0)")
            card_id = store.db.execute("SELECT card_id FROM notification_cards").fetchone()[0]
            store.db.execute(
                "INSERT INTO notification_triage(card_id,owner,state,last_actor,updated_at) VALUES(?,?,'assigned',?,0)",
                (card_id, "slack:T123:U456", "slack:T123:U456"))
        snapshot = ledger.publish_snapshot(str(source), str(tmp_path / "snapshots"))
    finally:
        store.close()

    rows = local_hc.identity_candidates(snapshot)
    roster = next(row for row in rows if row["kind"] == "mcs_sender")
    assert roster["external_id"] == "77" and roster["label"] == "合成 薬剤師（合成薬局）"
    slack = next(row for row in rows if row["kind"] == "slack_user")
    assert slack["external_id"] == "T123:U456" and slack["sources"] == ["chat_observed"]


def test_identity_candidate_api_hides_already_linked_ids(db):
    admin = _admin(db)
    person = _staff(db, admin)
    homecare_identities.create(db, person["staff_id"], "slack_user", "T123:U456", actor=admin["staff_id"])
    def candidates():
        return [
            {"kind": "slack_user", "external_id": "T123:U456", "label": None, "sources": ["chat_observed"]},
            {"kind": "slack_user", "external_id": "T123:U999", "label": None, "sources": ["chat_observed"]}]
    rows = homecare_api.read(db, "identity-candidates", {}, registry=REGISTRY, mcs_patients=list,
                             identity_candidates=candidates)["items"]
    assert [row["external_id"] for row in rows] == ["T123:U999"]


def test_resident_identity_candidates_require_an_active_admin(db, monkeypatch):
    import local_chat_homecare as local_hc

    admin = _admin(db)
    person = _staff(db, admin)
    monkeypatch.setattr(local_hc, "identity_candidates", lambda snapshot: ["candidate"])
    assert local_hc.identity_candidates_for(db, "snapshot", None) == ["candidate"]
    assert local_hc.identity_candidates_for(db, "snapshot", admin["staff_id"]) == ["candidate"]
    with pytest.raises(ValueError, match="admin_required"):
        local_hc.identity_candidates_for(db, "snapshot", person["staff_id"])
    other_admin = records.create(db, "staff", {"name": "合成 別管理者", "qualifications": ["pharmacy.pharmacist"], "admin": True},
                                 actor=admin["staff_id"], registry=REGISTRY)
    records.update(db, "staff", admin["staff_id"], {"active": False}, expected_version=admin["version"],
                   actor=other_admin["staff_id"], registry=REGISTRY)
    with pytest.raises(ValueError, match="admin_required"):
        local_hc.identity_candidates_for(db, "snapshot", admin["staff_id"])

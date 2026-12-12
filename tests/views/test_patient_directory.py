"""Synthetic union of MCS rooms and the home-care patient register."""
import ledger
import mcs_view
import patient_directory


def test_people_unions_linked_register_and_mcs_rows_once(tmp_path):
    import homecare_catalog
    import homecare_records
    import homecare_store
    store = ledger.Ledger(str(tmp_path / "ledger.db"))
    registry = homecare_catalog.registry(["pharmacy"])
    hc = homecare_store.connect(tmp_path / "homecare.db", registry.modules)
    admin = homecare_records.create(hc, "staff", {"name": "合成 管理者"}, actor=None, registry=registry)
    linked = homecare_records.create(hc, "patient", {"name": "合成 両方", "phone": "000"}, actor=admin["staff_id"], registry=registry)
    homecare_records.create(hc, "patient", {"name": "合成 台帳のみ", "phone": "000"}, actor=admin["staff_id"], registry=registry)
    try:
        with store.db:
            for pid, name in ((1, "合成 両方"), (2, "合成 MCSのみ")):
                store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state) VALUES(?,?,?)",
                                 (pid, name, "complete"))
        with hc:
            hc.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,kind,actor_staff_id,at) VALUES(?,?,?,?,?,?)",
                       (linked["patient_id"], 1, "link", "patient_room", admin["staff_id"], 1000.0))
        snap = ledger.publish_snapshot(str(tmp_path / "ledger.db"), str(tmp_path / "snapshots"))
        view = mcs_view.View(snap)
        try:
            found = patient_directory.people(view, None, hc)
        finally:
            view.close()
    finally:
        store.close()
        hc.close()
    rows = {row["name"]: row for row in found["items"]}
    assert len(rows) == 3
    assert rows["合成 両方"]["project_id"] == 1 and rows["合成 両方"]["mcs"] is True
    assert rows["合成 台帳のみ"]["mcs"] is False and rows["合成 台帳のみ"]["project_id"] is None
    assert rows["合成 MCSのみ"]["ledger"] is False
    assert found["counts"] == {"total": 3, "both": 1, "ledger_only": 1, "mcs_only": 1}


def test_people_hides_which_room_a_link_names_when_it_is_outside_the_scope(tmp_path):
    import homecare_catalog
    import homecare_records
    import homecare_store
    store = ledger.Ledger(str(tmp_path / "ledger.db"))
    registry = homecare_catalog.registry(["pharmacy"])
    hc = homecare_store.connect(tmp_path / "homecare.db", registry.modules)
    admin = homecare_records.create(hc, "staff", {"name": "合成 管理者"}, actor=None, registry=registry)
    inside = homecare_records.create(hc, "patient", {"name": "合成 範囲内", "phone": "000"},
                                     actor=admin["staff_id"], registry=registry)
    outside = homecare_records.create(hc, "patient", {"name": "合成 範囲外", "phone": "000"},
                                      actor=admin["staff_id"], registry=registry)
    try:
        with store.db:
            for pid, name in ((1, "合成 範囲内"), (2, "合成 範囲外")):
                store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state) VALUES(?,?,?)",
                                 (pid, name, "complete"))
        with hc:
            for patient, pid in ((inside, 1), (outside, 2)):
                hc.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,kind,actor_staff_id,at) "
                           "VALUES(?,?,?,?,?,?)",
                           (patient["patient_id"], pid, "link", "patient_room", admin["staff_id"], 1000.0))
        snap = ledger.publish_snapshot(str(tmp_path / "ledger.db"), str(tmp_path / "snapshots"))
        view = mcs_view.View(snap)
        try:
            found = patient_directory.people(view, {1}, hc)
        finally:
            view.close()
    finally:
        store.close()
        hc.close()
    rows = {row["name"]: row for row in found["items"]}
    assert rows["合成 範囲内"]["linked_project_id"] == 1 and rows["合成 範囲内"]["link_kind"] == "patient_room"
    hidden = rows["合成 範囲外"]
    assert hidden["mcs_state"] == "out_of_scope" and hidden["mcs"] is False
    assert hidden["project_id"] is None and hidden["linked_project_id"] is None and hidden["link_kind"] is None
    assert found["counts"]["mcs_only"] == 0

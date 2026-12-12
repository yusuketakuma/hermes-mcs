"""Synthetic metadata-only MCS activity reads for the home-care participation list."""
import time

import ledger
import local_chat_homecare as hc


def test_mcs_activity_counts_recent_professions_inside_the_launch_scope(tmp_path):
    path = tmp_path / "ledger.db"
    store = ledger.Ledger(str(path))
    now = time.time()
    try:
        with store.db:
            store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state,history_floor) "
                             "VALUES(1,'合成 花子','complete',-1),(2,'合成 太郎','incomplete',NULL)")
            rows = [
                (1, 1, "医師", now - 3600, "SECRET-ONE"),
                (2, 1, "医師", now - 3500, "SECRET-TWO"),
                (3, 1, "薬剤師", now - 3400, "SECRET-THREE"),
                (4, 1, "看護師", now - 31 * 86400, "SECRET-OLD"),
                (5, 2, "医師", now - 3600, "SECRET-OUTSIDE"),
            ]
            store.db.executemany(
                "INSERT INTO messages(message_id,project_id,sender_name,profession,posted_at_ts,body_text,body_state) "
                "VALUES(?,?,?,?,?,?,'full')",
                [(mid, pid, "合成職員", profession, ts, body) for mid, pid, profession, ts, body in rows])
        snapshot = ledger.publish_snapshot(str(path), str(tmp_path / "snapshots"))
    finally:
        store.close()

    activity = {row["project_id"]: row for row in hc.mcs_activity(snapshot, {1})}

    assert set(activity) == {1}
    assert activity[1]["posts"] == 3
    assert activity[1]["professions"] == ["医師", "薬剤師"]
    assert activity[1]["fetch_state"] == "complete" and activity[1]["history_floor"] == -1
    assert "body_text" not in activity[1] and "SECRET" not in str(activity)

    requested = {row["project_id"]: row for row in hc.mcs_activity(snapshot, {1, 2}, [2])}
    assert set(requested) == {2}
    assert requested[2]["posts"] == 1 and requested[2]["professions"] == ["医師"]
    assert "SECRET" not in str(requested)

    from types import SimpleNamespace
    import homecare_catalog
    import homecare_links
    import homecare_records
    import homecare_store
    registry = homecare_catalog.registry(["pharmacy"])
    homecare_path = tmp_path / "homecare.db"
    db = homecare_store.connect(homecare_path, registry.modules)
    try:
        actor = homecare_records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                                        actor=None, registry=registry)["staff_id"]
        patient = homecare_records.create(db, "patient", {"name": "合成 花子", "kana": "ゴウセイ ハナコ", "phone": "000-0000-0000"},
                                          actor=actor, registry=registry)["patient_id"]
        homecare_links.link(db, patient, 1, actor=actor)
    finally:
        db.close()
    server = SimpleNamespace(homecare=homecare_path, homecare_registry=registry, snapshot=snapshot,
                             allowed={1}, route_settings=None)

    answer = hc.answer(server, "GET", "participation", "")

    assert answer["projects"] == [1]
    assert answer["narrow"] == [] and answer["unmeasured"]["no_posts"] == 0

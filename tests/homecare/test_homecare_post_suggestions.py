"""MCS の部屋の投稿からの訪問の候補（#706） — 完全合成。MCS の側の読取りはスタブを注入する。"""
import pytest

import homecare_catalog
import homecare_post_suggestions as post_suggestions
import homecare_records
import homecare_store
import homecare_visits as visits

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    actor = homecare_records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    yield db, actor, pid
    db.close()


def _link(db, pid, actor, project_id=101):
    db.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,actor_staff_id,at) VALUES(?,?,'link',?,0)",
               (pid, project_id, actor))


def _visit(db, actor, pid, day):
    with homecare_store.transaction(db):
        return visits.create_tx(db, REGISTRY, {"patient_id": pid, "visit_date": day, "kind": "pharmacy.home_visit",
                                               "staff_id": actor}, actor=actor)


def test_done_candidate_with_evidence(world):
    db, actor, pid = world
    visit = _visit(db, actor, pid, "2026-01-08")
    _link(db, pid, actor)
    posts = {"state": "ok", "posts": [{"id": 55, "date": "2026-01-08", "text": "薬剤師が訪問し、実施しました"}]}
    result = post_suggestions.generate(db, REGISTRY, upto_day="2026-01-10",
                                       room_posts=lambda *a: posts, actor=actor)
    assert result["made"] == 1
    row = db.execute("SELECT * FROM suggestions WHERE kind='core.visit_done_from_post'").fetchone()
    assert row is not None and "55" in row["evidence_json"]
    # 同じ組は2回出ない
    again = post_suggestions.generate(db, REGISTRY, upto_day="2026-01-10", room_posts=lambda *a: posts, actor=actor)
    assert again["made"] == 0
    assert visit["visit_id"]


def test_other_occupation_and_wrong_date_produce_nothing(world):
    db, actor, pid = world
    _visit(db, actor, pid, "2026-01-08")
    _link(db, pid, actor)
    cases = [
        {"id": 1, "date": "2026-01-08", "text": "訪問看護に行きました。実施しました"},   # 他の職種の記載
        {"id": 2, "date": "2026-01-07", "text": "薬剤師が1月5日に実施しました"},          # 日付が合わない
        {"id": 3, "date": "2026-01-09", "text": "薬剤師が実施しました"},                  # 投稿日が訪問の日でない
    ]
    for post in cases:
        posts = {"state": "ok", "posts": [post]}
        result = post_suggestions.generate(db, REGISTRY, upto_day="2026-01-10", room_posts=lambda *a: posts, actor=actor)
        assert result["made"] == 0, post


def test_cancel_candidate_and_no_room_count(world):
    db, actor, pid = world
    _visit(db, actor, pid, "2026-01-08")
    # 部屋なしは別に数え、候補なしと混ぜない
    result = post_suggestions.generate(db, REGISTRY, upto_day="2026-01-10", room_posts=lambda *a: {"state": "ok", "posts": []}, actor=actor)
    assert result["no_room"] == 1 and result["examined"] == 0
    _link(db, pid, actor)
    posts = {"state": "ok", "posts": [{"id": 9, "date": "2026-01-08", "text": "薬の配達は中止しました"}]}
    result = post_suggestions.generate(db, REGISTRY, upto_day="2026-01-10", room_posts=lambda *a: posts, actor=actor)
    assert result["made"] == 1
    row = db.execute("SELECT * FROM suggestions WHERE kind='core.visit_cancelled_from_post'").fetchone()
    assert row is not None


def test_missing_posts_are_counted_not_guessed(world):
    db, actor, pid = world
    _visit(db, actor, pid, "2026-01-08")
    _link(db, pid, actor)
    result = post_suggestions.generate(db, REGISTRY, upto_day="2026-01-10",
                                       room_posts=lambda *a: {"state": "missing", "posts": []}, actor=actor)
    assert result["missing"] == 1 and result["made"] == 0


def test_visits_never_written_by_generation(world):
    db, actor, pid = world
    _visit(db, actor, pid, "2026-01-08")
    _link(db, pid, actor)
    posts = {"state": "ok", "posts": [{"id": 55, "date": "2026-01-08", "text": "薬剤師が実施しました"}]}
    post_suggestions.generate(db, REGISTRY, upto_day="2026-01-10",
                              room_posts=lambda *a: posts, actor=actor)
    status = db.execute("SELECT status FROM visits").fetchone()["status"]
    assert status == "planned", "生成は訪問を書き換えない"


def test_accept_marks_visit_done_through_the_write_path(world):
    db, actor, pid = world
    _visit(db, actor, pid, "2026-01-08")
    _link(db, pid, actor)
    posts = {"state": "ok", "posts": [{"id": 55, "date": "2026-01-08", "text": "薬剤師が実施しました"}]}
    post_suggestions.generate(db, REGISTRY, upto_day="2026-01-10", room_posts=lambda *a: posts, actor=actor)
    row = db.execute("SELECT * FROM suggestions").fetchone()
    import homecare_api
    result = homecare_api.write(db, "suggestion.accept",
                                {"id": row["suggestion_id"], "expected_version": row["version"], "actor": actor},
                                registry=REGISTRY, allowed=None, mcs_patients=lambda: [])
    status = db.execute("SELECT status FROM visits").fetchone()["status"]
    assert status == "done", "採用は訪問を実施済みにする"
    decided = db.execute("SELECT status, adopted_record_json FROM suggestions").fetchone()
    assert decided["status"] == "adopted" and "visit_id" in decided["adopted_record_json"]


def test_unqualified_staff_cannot_adopt(world):
    db, actor, pid = world
    helper = homecare_records.create(db, "staff", {"name": "合成 無資格"}, actor=actor, registry=REGISTRY)["staff_id"]
    _visit(db, actor, pid, "2026-01-08")
    _link(db, pid, actor)
    posts = {"state": "ok", "posts": [{"id": 55, "date": "2026-01-08", "text": "薬剤師が実施しました"}]}
    post_suggestions.generate(db, REGISTRY, upto_day="2026-01-10", room_posts=lambda *a: posts, actor=actor)
    row = db.execute("SELECT * FROM suggestions").fetchone()
    import homecare_api
    with pytest.raises(Exception):
        homecare_api.write(db, "suggestion.accept",
                           {"id": row["suggestion_id"], "expected_version": row["version"], "actor": helper},
                           registry=REGISTRY, allowed=None, mcs_patients=lambda: [])
    assert db.execute("SELECT status FROM visits").fetchone()["status"] == "planned"
    assert db.execute("SELECT status FROM suggestions").fetchone()["status"] == "pending", "失敗は何も書かない"

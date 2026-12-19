"""#931 B の受入試験: 交付日と服用開始日の区別、見込み日の規則と確定状態 — 完全合成。

実行時の観察をテストとして固定し、合格した振る舞いと差異のある振る舞いを分ける根拠にする。
規則の正しさの評価は issue の分類に記録し、このファイルは現在の実装の振る舞いを示す。"""
import datetime

import pytest

import homecare_catalog
import homecare_records
import homecare_store
import pharmacy_expected as expected
import pharmacy_previsit as previsit
import pharmacy_prescriptions as prescriptions
import pharmacy_visit_candidates as candidates

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    actor = homecare_records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    yield db, actor, pid
    db.close()


def _line(drug_name, days, started_on, ended_on="", line_kind="regular"):
    return {"drug_name": drug_name, "code_system": "", "drug_code": "", "dose": "", "usage": "",
            "days": days, "started_on": started_on, "ended_on": ended_on, "timings": [], "line_kind": line_kind}


def _rx(db, actor, pid, issued_on, lines):
    return prescriptions.create(db, {"patient_id": pid, "issued_on": issued_on, "institution": "合成医院",
                                     "department": "", "prescriber": "合成医", "note": "", "lines": lines},
                                actor=actor)


# --- 交付日と服用開始日の区別（#931 B の検証ケース） ---

def test_acceptance_issued_first_started_fifth_seven_days_ends_eleventh(world):
    """同月1日交付・5日開始・7日分は11日まで。見込みは翌12日。"""
    db, actor, pid = world
    _rx(db, actor, pid, "2026-01-01", [_line("合成薬", 7, "2026-01-05")])
    assert expected.expected_next(db, pid) == "2026-01-12"


def test_acceptance_start_unknown_is_substituted_by_issue_date(world):
    """開始日が空の行は交付日で計算される（代用）。開始不明の由来は見込み日には出ない。"""
    db, actor, pid = world
    _rx(db, actor, pid, "2026-01-01", [_line("合成薬", 7, "")])
    assert expected.expected_next(db, pid) == "2026-01-08"


def test_acceptance_start_unknown_cannot_be_confirmed(world):
    """開始不明なら未確認: 開始日のない処方は服用期間を確定できない。"""
    db, actor, pid = world
    rx = _rx(db, actor, pid, "2026-01-01", [_line("合成薬", 7, "")])
    assert rx["period_confirmed_at"] is None
    import homecare_records as records
    with pytest.raises(records.InvalidFields):
        prescriptions.confirm_periods(db, rx["prescription_id"], expected_version=rx["version"],
                                      actor=actor, registry=REGISTRY)


def test_acceptance_confirm_then_edit_invalidates_confirmation(world):
    """確定済みの期間を変更すると確定は取り消される（残日数の再入力を含む）。"""
    db, actor, pid = world
    rx = _rx(db, actor, pid, "2026-01-01", [_line("合成薬", 7, "2026-01-01")])
    confirmed = prescriptions.confirm_periods(db, rx["prescription_id"], expected_version=rx["version"],
                                              actor=actor, registry=REGISTRY)
    assert confirmed["period_confirmed_at"] is not None
    edited = prescriptions.update(db, rx["prescription_id"],
                                  {"lines": [_line("合成薬", 5, "2026-01-01")]},
                                  expected_version=confirmed["version"], actor=actor)
    assert edited["period_confirmed_at"] is None
    # 再入力した残日数に見込み日も従う
    assert expected.expected_next(db, pid) == "2026-01-06"


def test_acceptance_long_line_sets_expectation_and_short_line_end_is_not_returned(world):
    """28日分が同居すると見込み日は最長の行で計算される。短い行の終わりは見込み日に出ない。

    短い行の不足は別の読取り（#931 B の区分）で、次回処方の見込み日の責務ではないことを固定する。"""
    db, actor, pid = world
    _rx(db, actor, pid, "2026-01-01", [_line("合成薬7日", 7, "2026-01-01"),
                                       _line("合成薬28日", 28, "2026-01-01")])
    assert expected.expected_next(db, pid) == "2026-01-29"


def test_acceptance_voided_prescription_does_not_set_expectation(world):
    """取消しの処方は見込みの計算に入らない。"""
    db, actor, pid = world
    _rx(db, actor, pid, "2026-01-01", [_line("合成薬", 14, "2026-01-01")])
    second = _rx(db, actor, pid, "2026-01-10", [_line("合成薬", 14, "2026-01-10")])
    assert expected.expected_next(db, pid) == "2026-01-24"
    current = prescriptions.prescription(db, second["prescription_id"])
    prescriptions.void(db, second["prescription_id"], "duplicate", "",
                       expected_version=current["version"], actor=actor)
    assert expected.expected_next(db, pid) == "2026-01-15"


def test_acceptance_explicit_ended_on_is_the_period_end(world):
    """行に終了日があれば日数の計算より優先される（入院中の中断など）。"""
    db, actor, pid = world
    _rx(db, actor, pid, "2026-01-01", [_line("合成薬", 14, "2026-01-01", ended_on="2026-01-05")])
    assert expected.expected_next(db, pid) == "2026-01-06"


# --- 画面間の一貫性（一覧・訪問前・予定候補で同じ根拠を読むか） ---

def test_acceptance_previsit_expected_next_matches_the_same_calculation(world):
    """訪問前の1枚の見込み日は同じ計算の値そのままである。"""
    db, actor, pid = world
    _rx(db, actor, pid, "2026-01-01", [_line("合成薬", 7, "2026-01-05")])
    assert previsit.sheet(db, pid)["expected_next"] == expected.expected_next(db, pid) == "2026-01-12"


def test_acceptance_visit_candidates_without_start_open_the_day_after_issue(world):
    """開始日がどの行にもない処方では、候補の窓は交付の翌日に開く（規則どおり）。"""
    db, actor, pid = world
    issued = datetime.date.today().isoformat()
    rx = _rx(db, actor, pid, issued, [_line("合成薬", 7, "")])
    result = candidates.candidates(db, REGISTRY, rx["prescription_id"])
    day_after = (datetime.date.fromisoformat(issued) + datetime.timedelta(days=1)).isoformat()
    assert result["first_dosing_day"] == day_after
    for candidate in result["candidates"]:
        assert issued < candidate["date"]


def test_acceptance_visit_candidates_report_patient_absence(world):
    """入院・患者の都合（不在）があると候補にフラグが付く。候補の日そのものは人が確かめる。"""
    import homecare_absences as absences
    db, actor, pid = world
    future = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
    issued = datetime.date.today().isoformat()
    rx = _rx(db, actor, pid, issued, [_line("合成薬", 14, future)])
    absences.create(db, {"patient_id": pid, "kind": "hospital", "started_on": issued, "ended_on": future,
                         "note": "合成の入院"}, actor=actor)
    result = candidates.candidates(db, REGISTRY, rx["prescription_id"])
    assert result["patient_absent"] is True
    assert result["first_dosing_day"] == future

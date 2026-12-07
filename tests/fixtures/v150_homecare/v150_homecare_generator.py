"""Generate the fully synthetic v1.5.0 home-care evaluation fixtures."""
from __future__ import annotations

import argparse
import hashlib
import html
import json
from pathlib import Path
import re
import tempfile

SEED = 20261205
NOTICE = "完全合成 / fully synthetic / 実在人物・施設・投稿・処方・ファイルではありません"
BASE_DATE = "2028-01-03"
FAMILY_NAMES = ("架装", "合紙", "虚沢", "試村", "検崎", "標田", "仮ノ内", "験宮")
GIVEN_NAMES = (
    "一号", "二号", "三号", "四号", "五号", "六号", "七号", "八号",
    "九号", "十号", "十一号", "十二号", "十三号", "十四号", "十五号",
)
KANA_FAMILY = {
    "架装": "カソウ", "合紙": "ゴウシ", "虚沢": "キョザワ", "試村": "シムラ",
    "検崎": "ケンザキ", "標田": "ヒョウダ", "仮ノ内": "カノウチ", "験宮": "ケンミヤ",
}
HIRAGANA_FAMILY = {
    "架装": "かそう", "合紙": "ごうし", "虚沢": "きょざわ", "試村": "しむら",
    "検崎": "けんざき", "標田": "ひょうだ", "仮ノ内": "かのうち", "験宮": "けんみや",
}


def canonical(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def day(day_number: int) -> str:
    """A fixture-relative day as a real calendar date, with 2028-01-03 as day 1."""
    from datetime import date, timedelta

    return (date(2028, 1, 3) + timedelta(days=day_number - 1)).isoformat()


def make_residents() -> list[dict]:
    residents = []
    for index in range(30):
        if index < 18:
            facility = "FAC-SYN-A"
            unit = ("A-U1", "A-U2", "A-U3")[index % 3]
            room = f"A-{101 + index}"
        else:
            facility = "FAC-SYN-G"
            unit = ("G-U1", "G-U2")[(index - 18) % 2]
            room = f"G-{201 + index - 18}"
        family = FAMILY_NAMES[index % len(FAMILY_NAMES)]
        given = GIVEN_NAMES[index % len(GIVEN_NAMES)]
        resident_id = f"R{index + 1:03d}"
        residents.append({
            "resident_id": resident_id,
            "display_name": f"{family} {given}",
            "kana": f"{KANA_FAMILY[family]} {given}",
            "hiragana_family": HIRAGANA_FAMILY[family],
            "facility_id": facility,
            "unit_id": unit,
            "room": room,
            "aliases": {
                "full": f"{family} {given}",
                "family": family,
                "given": given,
                "kana": f"{KANA_FAMILY[family]} {given}",
                "hiragana_family": HIRAGANA_FAMILY[family],
                "room": room,
            },
            "room_history": [{"started_on": day(1), "ended_on": None, "room": room, "unit_id": unit}],
        })

    # The required confusing situations are explicit rather than statistical.
    def set_name(resident, family, given, kana_given=None):
        kana_given = kana_given or given
        resident["display_name"] = f"{family} {given}"
        resident["kana"] = f"{KANA_FAMILY[family]} {kana_given}"
        resident["hiragana_family"] = HIRAGANA_FAMILY[family]
        resident["aliases"].update({
            "full": f"{family} {given}",
            "family": family,
            "given": given,
            "kana": f"{KANA_FAMILY[family]} {kana_given}",
            "hiragana_family": HIRAGANA_FAMILY[family],
        })

    set_name(residents[0], "架装", "一号")
    set_name(residents[1], "架装", "二号")
    set_name(residents[8], "合紙", "九号")
    set_name(residents[9], "合紙", "十号")
    set_name(residents[2], "虚沢", "三子", "サンコ")
    set_name(residents[10], "虚沢", "参子", "サンコ")

    residents[2]["room_history"] = [
        {"started_on": day(1), "ended_on": day(7), "room": "A-103", "unit_id": "A-U1"},
        {"started_on": day(8), "ended_on": None, "room": "A-118", "unit_id": "A-U1"},
    ]
    residents[2]["room"] = "A-118"
    residents[3]["room_history"] = [
        {"started_on": day(1), "ended_on": day(9), "room": "A-104", "unit_id": "A-U2"},
        {"started_on": day(10), "ended_on": None, "room": "A-119", "unit_id": "A-U3"},
    ]
    residents[3]["unit_id"] = "A-U3"
    residents[3]["room"] = "A-119"
    residents[7]["shared_room_with"] = "R009"
    residents[8]["shared_room_with"] = "R008"
    return residents


def make_facility_dataset() -> dict:
    residents = make_residents()
    staff = [
        {"staff_id": "STF-SYN-PH1", "role": "pharmacist", "display_name": "職員記号P-01"},
        {"staff_id": "STF-SYN-PH2", "role": "pharmacist", "display_name": "職員記号P-02"},
        {"staff_id": "STF-SYN-PH3", "role": "pharmacist", "display_name": "職員記号P-03"},
        {"staff_id": "STF-SYN-PH4", "role": "office", "display_name": "職員記号P-04"},
        {"staff_id": "STF-SYN-N1", "role": "facility_nurse_day", "display_name": "職員記号N-01"},
        {"staff_id": "STF-SYN-N2", "role": "facility_nurse_night", "display_name": "職員記号N-02"},
        {"staff_id": "STF-SYN-C1", "role": "facility_care_day", "display_name": "職員記号C-01"},
        {"staff_id": "STF-SYN-C2", "role": "facility_care_day", "display_name": "職員記号C-02"},
        {"staff_id": "STF-SYN-C3", "role": "facility_care_night", "display_name": "職員記号C-03"},
        {"staff_id": "STF-SYN-C4", "role": "facility_care_night", "display_name": "職員記号C-04"},
        {"staff_id": "STF-SYN-SW", "role": "facility_social_worker", "display_name": "職員記号S-01"},
        {"staff_id": "STF-SYN-MD", "role": "physician", "display_name": "職員記号D-01"},
    ]
    by_unit = {}
    for resident in residents:
        if resident["facility_id"] == "FAC-SYN-A":
            by_unit.setdefault(resident["unit_id"], []).append(resident["resident_id"])
    posts = []

    def add(post_id, occurred_on, author_role, body, refs, scope, room_ref="facility_group:FAC-SYN-A", confirmation=None):
        posts.append({
            "post_id": f"P{post_id:03d}",
            "synthetic": True,
            "occurred_on": occurred_on,
            "room_ref": room_ref,
            "author_role": author_role,
            "body": f"【合成投稿{post_id:03d}】{body}",
            "expected_resident_refs": refs,
            "expected_scope": scope,
            "confirmation_pattern": confirmation,
        })

    add(1, day(1), "facility_care_day", "架装 一号さんの朝の様子を連絡します。", ["R001"], "resident")
    add(2, day(1), "facility_care_day", "架装 一号さんと架装 二号さん、午後の対応をまとめて連絡します。", ["R001", "R002"], "multiple_residents")
    add(3, day(1), "facility_social_worker", "ユニット全体の行事予定を連絡します。", [], "facility_wide")
    add(4, day(1), "facility_nurse_day", "引用転載: 『架装 一号さんの連絡』。転載元の扱いを確認する合成例です。", ["R001"], "quoted_repost")
    add(5, day(1), "facility_nurse_night", "架装さんの件、夜勤で確認します。同姓2人の識別が必要な合成例です。", [], "ambiguous_resident")
    add(6, day(1), "facility_care_night", "A-118の入居者さんについて夜間の様子を連絡します。", ["R003"], "resident")
    add(7, day(2), "facility_care_day", "かそう 一号さんの日中の様子です。", ["R001"], "resident")
    add(8, day(2), "facility_care_day", "職員の引き継ぎだけを行います。", [], "staff_only")

    cluster_units = ["A-U1", "A-U1", "A-U1", "A-U2", "A-U3", "A-U2"]
    cluster_refs = []
    for unit in cluster_units:
        cluster_refs.append(by_unit[unit][0])
    for idx, resident_id in enumerate(cluster_refs, start=9):
        resident = residents[int(resident_id[1:]) - 1]
        occurred = day(2 if idx <= 11 else 3)
        add(idx, occurred, "facility_nurse_day", f"{resident['display_name']}さんに同じ種類の体調変化の連絡があります。", [resident_id], "resident")

    confirmation_specs = [
        ("reply", "処方変更の連絡に、施設から内容への返信が付く合成例です。"),
        ("stamp", "処方変更の連絡に、確認スタンプだけが付く合成例です。"),
        ("none", "処方変更の連絡に、確認の記録が見つからない合成例です。"),
        ("other_topic", "処方変更の連絡のあとに別件の返信だけが付く合成例です。"),
    ]
    for offset, (kind, body) in enumerate(confirmation_specs, start=15):
        add(offset, day(4), "pharmacist", f"架装 一号さんの{body}", ["R001"], "resident", confirmation=kind)

    add(19, day(5), "facility_social_worker", "検崎 五号さんの入院の連絡です。", ["R005"], "resident")
    add(20, day(6), "facility_social_worker", "検崎 五号さんの退院の連絡です。", ["R005"], "resident")
    add(21, day(7), "facility_social_worker", "仮ノ内 七号さんの退去の連絡です。", ["R007"], "resident")
    add(22, day(7), "facility_social_worker", "験宮 八号さんの新規入居の連絡です。", ["R008"], "resident")
    add(23, day(8), "facility_care_day", "験宮 八号さんと合紙 九号さんは同じ部屋で過ごしています。", ["R008", "R009"], "multiple_residents")

    pattern = [
        ("resident", ["R010"], "虚沢 参子さんの様子を連絡します。"),
        ("multiple_residents", ["R011", "R012"], "試村 十一号さんと試村 十二号さんをまとめて連絡します。"),
        ("facility_wide", [], "面会の受付方法について施設全体へ連絡します。"),
        ("staff_only", [], "日勤から夜勤への申し送りです。"),
        ("ambiguous_resident", [], "試村さんの件を確認します。同姓候補がある合成例です。"),
    ]
    for post_id in range(24, 85):
        scope, refs, text = pattern[(post_id - 24) % len(pattern)]
        add(
            post_id,
            day(1 + ((post_id - 1) % 14)),
            ("facility_care_day", "facility_care_night", "facility_nurse_day", "pharmacist")[post_id % 4],
            text,
            refs,
            scope,
        )

    residencies = []
    for resident in residents:
        residencies.append({
            "resident_id": resident["resident_id"],
            "facility_id": resident["facility_id"],
            "unit_id": resident["unit_id"],
            "room": resident["room"],
            "started_on": day(1),
            "ended_on": None,
        })
    residencies[6]["ended_on"] = day(10)
    residencies[7]["started_on"] = day(6)

    expected = {
        "same_family_groups": [
            {"family": "架装", "resident_refs": ["R001", "R002"], "same_unit": True},
            {"family": "合紙", "resident_refs": ["R009", "R010"], "same_unit": False},
        ],
        "near_same_reading": ["R003", "R011"],
        "room_change": "R003",
        "unit_transfer": "R004",
        "hospitalized": "R005",
        "away": "R006",
        "discharged_during_period": "R007",
        "admitted_during_period": "R008",
        "shared_room_pair": ["R008", "R009"],
        "same_unit_symptom_cluster": {"unit_id": "A-U1", "days": [day(2), day(3)], "resident_refs": cluster_refs[:3]},
        "dispersed_symptom_cases": cluster_refs[3:],
        "confirmation_patterns": ["reply", "stamp", "none", "other_topic"],
    }

    return {
        "schema": "hermes-mcs.facility-synthetic.v1",
        "synthetic": True,
        "notice": NOTICE,
        "seed": SEED,
        "base_date": BASE_DATE,
        "period": {"started_on": day(1), "ended_on": day(14)},
        "facilities": [
            {
                "facility_id": "FAC-SYN-A",
                "name": "施設記号A-01",
                "kind": "synthetic_special_care_home",
                "building_count": 1,
                "units": [
                    {"unit_id": "A-U1", "name": "ユニット記号A-1", "display_order": 1},
                    {"unit_id": "A-U2", "name": "ユニット記号A-2", "display_order": 2},
                    {"unit_id": "A-U3", "name": "ユニット記号A-3", "display_order": 3},
                ],
                "mcs_rooms": ["facility_group:FAC-SYN-A"],
            },
            {
                "facility_id": "FAC-SYN-G",
                "name": "施設記号G-02",
                "kind": "synthetic_group_home",
                "building_count": 1,
                "units": [
                    {"unit_id": "G-U1", "name": "ユニット記号G-1", "display_order": 1},
                    {"unit_id": "G-U2", "name": "ユニット記号G-2", "display_order": 2},
                ],
                "mcs_rooms": ["facility_group:FAC-SYN-G"],
            },
        ],
        "residents": residents,
        "residencies": residencies,
        "resident_room_links": [
            {"resident_id": "R001", "room_ref": "resident_room:R001"},
            {"resident_id": "R004", "room_ref": "resident_room:R004"},
            {"resident_id": "R020", "room_ref": "resident_room:R020"},
        ],
        "staff": staff,
        "posts": posts,
        "resident_status_periods": [
            {"resident_id": "R005", "kind": "hospitalization", "started_on": day(3), "ended_on": day(7)},
            {"resident_id": "R006", "kind": "overnight_away", "started_on": day(5), "ended_on": day(6)},
        ],
        "prescriptions": [
            {"resident_id": "R001", "issued_on": day(1), "days": 14, "kind": "regular", "institution": "医療機関記号A"},
            {"resident_id": "R002", "issued_on": day(2), "days": 12, "kind": "off_cycle", "institution": "医療機関記号A"},
            {"resident_id": "R003", "issued_on": day(3), "days": 7, "kind": "off_cycle", "institution": "医療機関記号B"},
            {"resident_id": "R004", "issued_on": day(4), "days": 3, "kind": "temporary", "institution": "医療機関記号A"},
            {"resident_id": "R005", "issued_on": day(5), "days": 5, "kind": "temporary", "institution": "医療機関記号B"},
            {"resident_id": "R006", "issued_on": day(6), "days": 4, "kind": "temporary", "institution": "医療機関記号A"},
        ],
        "visits": [
            {"visit_id": "VIS-SYN-001", "kind": "facility_round", "facility_id": "FAC-SYN-A", "date": day(5), "round_order": "unit"},
            {"visit_id": "VIS-SYN-002", "kind": "facility_round", "facility_id": "FAC-SYN-A", "date": day(12), "round_order": "unit"},
            {"visit_id": "VIS-SYN-003", "kind": "physician_accompaniment", "facility_id": "FAC-SYN-G", "date": day(7), "round_order": "physician"},
            {"visit_id": "VIS-SYN-004", "kind": "delivery", "facility_id": "FAC-SYN-G", "date": day(9), "round_order": "room"},
        ],
        "expected": expected,
    }


def make_matching_cases() -> dict:
    residents = make_residents()[:8]
    cases = []

    def add(index, body, refs, note):
        cases.append({
            "case_id": f"RM{index:03d}",
            "synthetic": True,
            "body": f"【合成照合例{index:03d}】{body}",
            "expected_resident_refs": refs,
            "note": note,
        })

    scenarios = [
        ("架装 一号さんの連絡です。", ["R001"], "full name"),
        ("架装 一号さんと架装 二号さんの連絡です。", ["R001", "R002"], "two residents"),
        ("行事の連絡です。", [], "facility notice"),
        ("職員間の申し送りです。", [], "staff only"),
        ("架装さんの確認です。", [], "ambiguous same family"),
        ("かそう 一号さんの確認です。", ["R001"], "hiragana family"),
        ("A-101の方の確認です。", ["R001"], "room reference"),
        ("虚沢 三子さんの確認です。", ["R003"], "near same reading"),
        ("引用: 架装 一号さんの確認です。", ["R001"], "quoted mention"),
        ("確認すべき入居者の記述がありません。", [], "no resident"),
    ]
    for index in range(60):
        body, refs, note = scenarios[index % len(scenarios)]
        add(index + 1, body, refs, note)
    return {
        "schema": "hermes-mcs.resident-matching-cases.v1",
        "synthetic": True,
        "notice": NOTICE,
        "seed": SEED,
        "facility_id": "FAC-SYN-A",
        "resident_directory": residents,
        "cases": cases,
        "metrics_required": [
            "post_exact_match_rate",
            "per_resident_precision_recall",
            "unknown_rate",
            "wrong_resident_assignment_count",
        ],
        "llm_comparison": {
            "status": "harness_only_not_measured",
            "note": "規則＋LLM の比較は、許可された環境で実モデルの候補出力を candidate file として与えて実行する。fixture 自体に実測値を混ぜない。",
        },
    }


def make_boundary_cases() -> list[dict]:
    def case(case_id, today, prescriptions, expected):
        return {"case_id": case_id, "today": today, "prescriptions": prescriptions, "expected": expected}

    def rx(issued_on, days, institution, lines, **extra):
        row = {"issued_on": issued_on, "days": days, "institution": institution, "lines": lines}
        row.update(extra)
        return row

    def line(kind, days, **extra):
        row = {"kind": kind, "days": days, "include_in_outlook": kind == "daily"}
        row.update(extra)
        return row

    return [
        case("OUT-001", "2028-01-10", [rx("2028-01-01", 14, "医療機関記号A", [line("daily", 14, started_on="2028-01-04")])], {"supply_end_on": "2028-01-17", "next_prescription_on": "2028-01-18", "flags": []}),
        case("OUT-002", "2028-02-02", [rx("2028-01-29", 7, "医療機関記号A", [line("daily", 7, started_on="2028-01-31")])], {"supply_end_on": "2028-02-06", "next_prescription_on": "2028-02-07", "flags": ["month_end"]}),
        case("OUT-003", "2028-02-28", [rx("2028-02-27", 2, "医療機関記号A", [line("daily", 2, started_on="2028-02-28")])], {"supply_end_on": "2028-02-29", "next_prescription_on": "2028-03-01", "flags": ["leap_day"]}),
        case("OUT-004", "2028-01-10", [rx("2028-01-01", 14, "医療機関記号A", [line("daily", 14)])], {"supply_end_on": None, "next_prescription_on": None, "flags": ["medication_start_missing"]}),
        case("OUT-005", "2028-01-10", [rx("2028-01-01", 14, "医療機関記号A", [line("prn", 14, started_on="2028-01-04", include_in_outlook=False)])], {"supply_end_on": None, "next_prescription_on": None, "flags": ["excluded_line_kind"]}),
        case("OUT-006", "2028-01-10", [rx("2028-01-01", 30, "医療機関記号A", [line("external", 30, started_on="2028-01-04", include_in_outlook=False), line("injection", 30, started_on="2028-01-04", include_in_outlook=False)])], {"supply_end_on": None, "next_prescription_on": None, "flags": ["excluded_line_kind"]}),
        case("OUT-007", "2028-01-10", [rx("2028-01-01", 30, "医療機関記号A", [line("daily", 14, started_on="2028-01-04"), line("daily", 30, started_on="2028-01-06")])], {"supply_end_on": "2028-01-17", "next_prescription_on": "2028-01-18", "flags": ["days_vary", "start_dates_vary"]}),
        case("OUT-008", "2028-01-10", [
            rx("2028-01-01", 14, "医療機関記号A", [line("daily", 14, started_on="2028-01-04")]),
            rx("2028-01-03", 7, "医療機関記号B", [line("daily", 7, started_on="2028-01-05")]),
        ], {"by_institution": {"医療機関記号A": "2028-01-18", "医療機関記号B": "2028-01-12"}, "flags": ["multiple_institutions"]}),
        case("OUT-009", "2028-01-10", [rx("2028-01-08", 7, "医療機関記号A", [line("daily", 7, started_on="2028-01-09")], cancelled=True)], {"supply_end_on": None, "next_prescription_on": None, "flags": ["cancelled"]}),
        case("OUT-010", "2028-01-10", [rx("2028-01-01", 14, "医療機関記号A", [line("prn", 14, started_on="2028-01-04", include_in_outlook=True)])], {"supply_end_on": "2028-01-17", "next_prescription_on": "2028-01-18", "flags": ["included_line_kind_exception"]}),
        case("OUT-011", "2028-01-10", [rx("2028-01-01", 4, "医療機関記号A", [line("weekly", 4, started_on="2028-01-04", dose_count_unit="times", include_in_outlook=False)])], {"supply_end_on": None, "next_prescription_on": None, "flags": ["dose_count_not_days"]}),
        case("OUT-012", "2028-01-10", [rx("2028-01-01", 14, "医療機関記号A", [line("daily", 14, started_on="2028-01-04")], manual_next_on="2028-01-13")], {"next_prescription_on": "2028-01-13", "flags": ["manual_override"]}),
        case("OUT-013", "2028-01-10", [
            rx("2028-01-01", 14, "医療機関記号A", [line("daily", 14, started_on="2028-01-04")], prescription_kind="regular"),
            rx("2028-01-06", 3, "医療機関記号A", [line("daily", 3, started_on="2028-01-07")], prescription_kind="temporary"),
        ], {"regular_supply_end_on": "2028-01-17", "regular_next_prescription_on": "2028-01-18", "temporary_supply_end_on": "2028-01-09", "flags": ["temporary_does_not_replace"]}),
        case("OUT-014", "2028-01-10", [rx("2028-01-01", 14, "医療機関記号A", [
            line("daily", 14, started_on="2028-01-04", drug_name="合成薬R-01", residual_use=True, residual_units=42, used_units=6, daily_units=3),
            line("daily", 14, started_on="2028-01-04", drug_name="合成薬R-02", residual_use=False, residual_units=20, used_units=6, daily_units=1),
        ])], {"residual_units_by_drug": {"合成薬R-01": 36, "合成薬R-02": 20}, "confirmation_state": "pharmacist_confirmation_required", "flags": ["residual_use_per_drug", "residual_auto_decrement", "pharmacist_confirmation_required"]}),
    ]


def make_visit_schedule_dataset(individual_patients=40) -> dict:
    patients = []
    facility_patients = 16
    for index in range(individual_patients + facility_patients):
        facility_id = None
        if index >= individual_patients + 8:
            facility_id = "FAC-SYN-G"
        elif index >= individual_patients:
            facility_id = "FAC-SYN-A"
        patients.append({
            "patient_id": f"HC{index + 1:03d}",
            "display_name": f"台帳記号 {index + 1:03d}",
            "kana": f"ダイチョウキゴウ {index + 1:03d}",
            "home_kind": "facility" if facility_id else "individual_home",
            "facility_id": facility_id,
            "status": ("suspended" if index == 10 else "ended" if index == 11 else "active"),
        })

    prescriptions = []
    for index, patient in enumerate(patients):
        if index % 5 == 0:
            # A twelve-week series across the year boundary. The dates are fixed so tests pass `today` explicitly.
            series = [("2027-11-06", 28), ("2027-12-04", 28), ("2028-01-01", 28), ("2028-01-29", 28)]
        elif index % 5 == 1:
            series = [("2027-12-15", 14), ("2027-12-29", 30)]
        elif index % 5 == 2:
            series = [("2027-12-20", None)]
        elif index % 5 == 3:
            series = [("2028-01-20", 7)]
        else:
            series = [("2027-12-01", 365)]
        for script_index, (issued_on, days) in enumerate(series, start=1):
            institution = "医療機関記号A" if index % 7 else "医療機関記号A（表記揺れ）"
            line_count = 30 if index == 4 else 1 + (index % 3)
            lines = []
            from datetime import date, timedelta
            medication_started_on = (date.fromisoformat(issued_on) + timedelta(days=1)).isoformat()
            for position in range(1, line_count + 1):
                kind = "daily"
                if index % 9 == 0 and position == 1:
                    kind = "prn"
                elif index % 9 == 1 and position == 1:
                    kind = "external"
                elif index % 9 == 2 and position == 1:
                    kind = "weekly"
                lines.append({
                    "position": position,
                    "drug_name": f"合成薬{index + 1:03d}-{position:02d}",
                    "kind": kind,
                    "usage": ("朝食後" if position % 4 == 1 else "昼食後" if position % 4 == 2 else "夕食後" if position % 4 == 3 else "眠前"),
                    "days": days,
                    "started_on": medication_started_on if position != 3 else (date.fromisoformat(medication_started_on) + timedelta(days=1)).isoformat(),
                    "include_in_outlook": kind == "daily",
                    "residual_use": position == 1 and index % 4 == 0,
                })
            prescriptions.append({
                "prescription_id": f"RX{index + 1:03d}-{script_index}",
                "patient_id": patient["patient_id"],
                "issued_on": issued_on,
                "days": days,
                "institution": institution,
                "prescriber": "医師記号D-01",
                "kind": "temporary" if index % 13 == 0 else "regular",
                "cancelled": index == 12,
                "lines": lines,
            })
    prescriptions.append({
        "prescription_id": "RX-LEAP-001",
        "patient_id": "HC001",
        "issued_on": "2028-02-28",
        "days": 2,
        "institution": "医療機関記号A",
        "prescriber": "医師記号D-01",
        "kind": "regular",
        "cancelled": False,
        "lines": [{"position": 1, "drug_name": "合成薬LEAP", "kind": "daily", "usage": "朝食後", "days": 2, "started_on": "2028-02-28", "include_in_outlook": True, "residual_use": False}],
    })
    prescriptions.extend([
        {
            "prescription_id": "RX-SAMEDAY-001",
            "patient_id": "HC002",
            "issued_on": "2028-01-03",
            "days": 14,
            "institution": "医療機関記号A",
            "prescriber": "医師記号D-01",
            "kind": "regular",
            "cancelled": False,
            "lines": [{"position": 1, "drug_name": "合成薬SD-01", "kind": "daily", "usage": "朝食後", "days": 14, "started_on": "2028-01-04", "include_in_outlook": True, "residual_use": False}],
        },
        {
            "prescription_id": "RX-SAMEDAY-002",
            "patient_id": "HC002",
            "issued_on": "2028-01-03",
            "days": 7,
            "institution": "医療機関記号B",
            "prescriber": "医師記号D-02",
            "kind": "temporary",
            "cancelled": False,
            "lines": [{"position": 1, "drug_name": "合成薬SD-02", "kind": "daily", "usage": "夕食後", "days": 7, "started_on": "2028-01-04", "include_in_outlook": True, "residual_use": False}],
        },
        {
            "prescription_id": "RX-YEAREND-001",
            "patient_id": "HC003",
            "issued_on": "2027-12-30",
            "days": 14,
            "institution": "医療機関記号A",
            "prescriber": "医師記号D-01",
            "kind": "regular",
            "cancelled": False,
            "lines": [{"position": 1, "drug_name": "合成薬YE-01", "kind": "daily", "usage": "朝食後", "days": 14, "started_on": "2027-12-31", "include_in_outlook": True, "residual_use": False}],
        },
    ])

    schedule_examples = [
        {"case_id": "SCH-001", "kind": "overlap", "expected_flag": "staff_overlap"},
        {"case_id": "SCH-002", "kind": "absence", "expected_flag": "patient_absent"},
        {"case_id": "SCH-003", "kind": "patient_preference", "expected_flag": "preference_conflict"},
        {"case_id": "SCH-004", "kind": "frequency_excess", "expected_flag": "frequency_exceeded"},
        {"case_id": "SCH-005", "kind": "hospitalized", "expected_flag": "hospitalized"},
        {"case_id": "SCH-006", "kind": "overdue_planned", "expected_flag": "planned_date_passed"},
        {"case_id": "SCH-007", "kind": "unassigned", "expected_flag": "staff_unassigned"},
        {"case_id": "SCH-008", "kind": "inactive_patient", "expected_flag": "patient_inactive"},
        {"case_id": "SCH-009", "kind": "jst_day_boundary", "expected_flag": "date_boundary"},
    ]

    inference_examples = [
        {
            "case_id": "INF-001",
            "body": "【合成投稿】台帳記号001さん、入院の連絡です。",
            "gold_candidates": [{"kind": "absence.start", "patient_id": "HC001", "confidence_target": "rules"}],
        },
        {
            "case_id": "INF-002",
            "body": "【合成投稿】台帳記号002さんは入院していません。",
            "gold_candidates": [],
            "hard_negative": "negation",
        },
        {
            "case_id": "INF-003",
            "body": "【合成投稿】別の人から聞いた話では台帳記号003さんが退院したとのこと。",
            "gold_candidates": [{"kind": "absence.end.review", "patient_id": "HC003", "confidence_target": "hearsay"}],
        },
    ]
    document_examples = [
        {
            "case_id": "DOC-RX-001",
            "document_kind": "prescription",
            "text": "【合成処方箋】台帳記号001 医療機関記号A 合成薬D-01 14日分 朝食後 服用開始2028-01-04",
            "gold_candidates": [{"kind": "prescription.draft", "patient_id": "HC001", "started_on": "2028-01-04", "days": 14}],
        },
        {
            "case_id": "DOC-INST-001",
            "document_kind": "nursing_instruction",
            "text": "【合成指示書】台帳記号002 訪問看護の指示期間は2028-01-31まで。",
            "gold_candidates": [{"kind": "schedule.notice", "patient_id": "HC002", "due_on": "2028-01-31"}],
        },
        {
            "case_id": "DOC-CARE-001",
            "document_kind": "care_plan",
            "text": "【合成ケアプラン】台帳記号003 週1回の訪問。家族への連絡は事前確認。",
            "gold_candidates": [{"kind": "care_context.note", "patient_id": "HC003", "frequency": "weekly"}],
        },
    ]
    return {
        "schema": "hermes-mcs.visit-schedule-synthetic.v1",
        "synthetic": True,
        "notice": NOTICE,
        "seed": SEED,
        "base_date": BASE_DATE,
        "scale": {
            "patients": len(patients),
            "staff": 8,
            "weeks": 12,
            "individual_home_patients": individual_patients,
            "facility_patients": facility_patients,
        },
        "staff": [{"staff_id": f"STF-SYN-V{index:02d}", "display_name": f"職員記号V-{index:02d}", "role": "pharmacist" if index <= 5 else "office"} for index in range(1, 9)],
        "patients": patients,
        "facilities_ref": "evaluation/v150_homecare/facility_synthetic.json",
        "prescriptions": prescriptions,
        "prescription_outlook_boundary_cases": make_boundary_cases(),
        "schedule_examples": schedule_examples,
        "inference_examples": inference_examples,
        "document_examples": document_examples,
        "generation": {"deterministic": True, "date_rule": "all dates are fixed absolute dates derived from the fixed base date"},
    }


SCREEN_EXAMPLES = [
    ("01-today.svg", "今日"),
    ("02-patient-board.svg", "患者ボード"),
    ("03-facility-board.svg", "施設ボード"),
    ("04-visits.svg", "訪問"),
    ("05-office.svg", "事業所"),
    ("06-smartphone-today.svg", "スマホ: 今日"),
    ("07-smartphone-visits.svg", "スマホ: 訪問"),
]
BANNED_REALISTIC_NAMES = ("佐藤", "鈴木", "高橋", "田中", "山田", "渡辺", "伊藤", "中村", "小林", "加藤")


def make_screen_demo_dataset() -> dict:
    residents = make_residents()
    staff = [
        {"staff_id": "STF-SYN-PH1", "role": "pharmacist", "display_name": "職員記号P-01"},
        {"staff_id": "STF-SYN-PH2", "role": "pharmacist", "display_name": "職員記号P-02"},
        {"staff_id": "STF-SYN-PH4", "role": "office", "display_name": "職員記号P-04"},
    ]
    patients = []
    for index in range(90):
        number = index + 1
        fetch_state = "fetched"
        fetch_error = None
        if number == 11:
            fetch_state = "unfetched"
        elif number == 12:
            fetch_state = "failed"
            fetch_error = "合成の取得失敗: 一時的な応答なし"
        patients.append({
            "patient_id": f"HC{number:03d}",
            "project_id": 6100 + number,
            "display_name": f"台帳記号 {number:03d}",
            "kana": f"ダイチョウキゴウ {number:03d}",
            "home_kind": "individual_home",
            "facility_id": None,
            "unit_id": None,
            "room": None,
            "resident_ref": None,
            "status": "active",
            "fetch_state": fetch_state,
            "fetch_error": fetch_error,
        })
    for resident in residents:
        number = int(resident["resident_id"][1:])
        patients.append({
            "patient_id": f"HCF{number:03d}",
            "project_id": 6200 + number,
            "display_name": resident["display_name"],
            "kana": resident["kana"],
            "home_kind": "facility",
            "facility_id": resident["facility_id"],
            "unit_id": resident["unit_id"],
            "room": resident["room"],
            "resident_ref": resident["resident_id"],
            "status": "hospitalized" if resident["resident_id"] == "R005" else "active",
            "fetch_state": "fetched",
            "fetch_error": None,
        })
    posts = [
        {
            "post_id": "DEMO-P-RES-001",
            "synthetic": True,
            "occurred_on": day(5),
            "room_ref": "facility_group:FAC-SYN-A",
            "author_role": "facility_care_day",
            "body": "【合成投稿D01】架装 一号さんの日中の様子を連絡します。",
            "resident_refs": ["R001"],
            "resolution": "resident",
        },
        {
            "post_id": "DEMO-P-UNK-001",
            "synthetic": True,
            "occurred_on": day(6),
            "room_ref": "facility_group:FAC-SYN-A",
            "author_role": "facility_care_night",
            "body": "【合成投稿D02】入居者名の書かれていない夜間連絡です。",
            "resident_refs": [],
            "resolution": "unknown_resident",
        },
        {
            "post_id": "DEMO-P-HOSP-001",
            "synthetic": True,
            "occurred_on": day(6),
            "room_ref": "facility_group:FAC-SYN-A",
            "author_role": "facility_social_worker",
            "body": "【合成投稿D03】検崎 五号さんは入院中のため本日の薬の確認を保留します。",
            "resident_refs": ["R005"],
            "resolution": "resident",
        },
    ]
    requests = [
        {
            "request_id": "DEMO-REQ-001",
            "synthetic": True,
            "patient_id": "HCF001",
            "title": "【合成依頼】処方変更の確認",
            "requested_on": day(5),
            "confirmation_record": None,
            "state": "open",
        },
        {
            "request_id": "DEMO-REQ-002",
            "synthetic": True,
            "patient_id": "HCF002",
            "title": "【合成依頼】配薬時刻の確認",
            "requested_on": day(5),
            "confirmation_record": {"kind": "reply", "recorded_on": day(5)},
            "state": "closed",
        },
    ]
    today_items = [
        {
            "item_id": "DEMO-ITEM-001",
            "kind": "request",
            "patient_id": "HCF001",
            "patient_name": "架装 一号",
            "place": "施設記号A-01 / ユニット記号A-1 / A-101",
            "title": "確認の記録が無い依頼",
            "reason": "処方変更の確認依頼に返信も確認スタンプもありません",
            "state": "open",
            "evidence_ref": "DEMO-REQ-001",
        },
        {
            "item_id": "DEMO-ITEM-002",
            "kind": "unknown_resident_post",
            "patient_id": None,
            "patient_name": "入居者不明",
            "place": "施設記号A-01",
            "title": "入居者を特定できない投稿",
            "reason": "施設グループの投稿に入居者名がありません",
            "state": "open",
            "evidence_ref": "DEMO-P-UNK-001",
        },
        {
            "item_id": "DEMO-ITEM-003",
            "kind": "fetch_failure",
            "patient_id": "HC012",
            "patient_name": "台帳記号 012",
            "place": "個人宅",
            "title": "取得失敗の患者",
            "reason": "MCS の最新状態を取得できていません",
            "state": "open",
            "evidence_ref": "HC012",
        },
    ]
    visits = [
        {
            "visit_id": "DEMO-VIS-001",
            "date": day(6),
            "patient_id": "HCF001",
            "patient_name": "架装 一号",
            "place": "施設記号A-01 / ユニット記号A-1",
            "staff_id": "STF-SYN-PH1",
            "status": "planned",
        },
        {
            "visit_id": "DEMO-VIS-002",
            "date": day(6),
            "patient_id": "HC001",
            "patient_name": "台帳記号 001",
            "place": "個人宅",
            "staff_id": "STF-SYN-PH2",
            "status": "done",
        },
        {
            "visit_id": "DEMO-VIS-003",
            "date": day(6),
            "patient_id": "HCF005",
            "patient_name": "検崎 五号",
            "place": "施設記号A-01 / ユニット記号A-2",
            "staff_id": "STF-SYN-PH1",
            "status": "hospitalized_hold",
        },
    ]
    workdays = [
        {"date": day(5), "close_record": {"closed_by": "STF-SYN-PH4", "closed_at": f"{day(5)}T18:30:00+09:00"}},
        {"date": day(6), "close_record": None},
    ]
    return {
        "schema": "hermes-mcs.v150-homecare-screen-demo.v1",
        "synthetic": True,
        "notice": NOTICE,
        "seed": SEED,
        "base_date": BASE_DATE,
        "scale": {
            "patients": 120,
            "individual_home_patients": 90,
            "facility_resident_patients": 30,
            "facilities": 2,
            "units_by_facility": [3, 2],
            "staff": 3,
        },
        "composition_note": "施設・入居者名・ユニット構成は facility_synthetic.json / resident_matching_cases.json と同じ合成宇宙を使う。個人宅患者は visit_schedule_synthetic.json の台帳記号名を使う。",
        "facilities": make_facility_dataset()["facilities"],
        "staff": staff,
        "patients": patients,
        "posts": posts,
        "requests": requests,
        "today_items": today_items,
        "visits": visits,
        "workdays": workdays,
        "required_states": {
            "unfetched_patient": "HC011",
            "fetch_failure": "HC012",
            "hospitalized_resident": "HCF005",
            "post_with_unknown_resident": "DEMO-P-UNK-001",
            "request_without_confirmation_record": "DEMO-REQ-001",
            "day_without_close_record": day(6),
        },
        "screen_examples": [{"file": name, "screen": label} for name, label in SCREEN_EXAMPLES],
    }


def strings_deep(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from strings_deep(child)
    elif isinstance(value, list):
        for child in value:
            yield from strings_deep(child)


def validate_screen_demo_dataset(data: dict) -> list[str]:
    problems = []
    if data.get("synthetic") is not True or "完全合成" not in data.get("notice", ""):
        problems.append("demo data is not marked fully synthetic")
    patients = data.get("patients", [])
    if len(patients) != 120:
        problems.append(f"demo patient count is {len(patients)}, not 120")
    if sum(row["home_kind"] == "individual_home" for row in patients) != 90:
        problems.append("individual-home patient count is not 90")
    if sum(row["home_kind"] == "facility" for row in patients) != 30:
        problems.append("facility patient count is not 30")
    if [len(row["units"]) for row in data.get("facilities", [])] != [3, 2]:
        problems.append("facility unit counts are not 3 and 2")
    if len(data.get("staff", [])) != 3:
        problems.append("staff count is not 3")
    by_id = {row["patient_id"]: row for row in patients}
    required = data.get("required_states", {})
    if by_id.get(required.get("unfetched_patient"), {}).get("fetch_state") != "unfetched":
        problems.append("unfetched patient state is missing")
    if by_id.get(required.get("fetch_failure"), {}).get("fetch_state") != "failed":
        problems.append("fetch failure state is missing")
    if by_id.get(required.get("hospitalized_resident"), {}).get("status") != "hospitalized":
        problems.append("hospitalized resident state is missing")
    unknown_post = next((row for row in data.get("posts", []) if row["post_id"] == required.get("post_with_unknown_resident")), None)
    if not unknown_post or unknown_post.get("resolution") != "unknown_resident" or unknown_post.get("resident_refs"):
        problems.append("post with unknown resident is missing")
    unconfirmed = next((row for row in data.get("requests", []) if row["request_id"] == required.get("request_without_confirmation_record")), None)
    if not unconfirmed or unconfirmed.get("confirmation_record") is not None:
        problems.append("request without confirmation record is missing")
    if not any(row["date"] == required.get("day_without_close_record") and row.get("close_record") is None for row in data.get("workdays", [])):
        problems.append("day without close record is missing")
    family_names = "|".join(FAMILY_NAMES)
    given_names = "|".join(GIVEN_NAMES + ("三子", "参子"))
    facility_name = re.compile(rf"^(?:{family_names}) (?:{given_names})$")
    for row in patients:
        if row["home_kind"] == "individual_home" and not re.fullmatch(r"台帳記号 \d{3}", row["display_name"]):
            problems.append(f"unexpected individual patient display name: {row['display_name']}")
        if row["home_kind"] == "facility" and not facility_name.fullmatch(row["display_name"]):
            problems.append(f"unexpected facility patient display name: {row['display_name']}")
    if any(not row["display_name"].startswith("職員記号") for row in data.get("staff", [])):
        problems.append("staff display name does not use the synthetic staff notation")
    if any(not row["name"].startswith("施設記号") for row in data.get("facilities", [])):
        problems.append("facility name does not use the synthetic facility notation")
    if any(not row["body"].startswith("【合成投稿") for row in data.get("posts", [])):
        problems.append("post body does not carry the synthetic post marker")
    if any(not row["title"].startswith("【合成依頼") for row in data.get("requests", [])):
        problems.append("request title does not carry the synthetic request marker")
    for text in strings_deep(data):
        if any(name in text for name in BANNED_REALISTIC_NAMES):
            problems.append("realistic family-name token found in synthetic demo data")
            break
    return problems


def esc(text) -> str:
    return html.escape(str(text), quote=True)


def svg_text(x, y, text, size=14, weight=400, fill="#243142", anchor="start"):
    return f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" fill="{fill}" text-anchor="{anchor}">{esc(text)}</text>'


def svg_rect(x, y, width, height, fill="#fff", stroke="#d7dee8", radius=12, extra=""):
    return f'<rect x="{x}" y="{y}" width="{width}" height="{height}" rx="{radius}" fill="{fill}" stroke="{stroke}" {extra}/>'


def svg_pill(x, y, text, fill="#eef4ff", ink="#2451a6"):
    width = max(54, 12 * len(text) + 18)
    return svg_rect(x, y, width, 24, fill, fill, 12) + svg_text(x + width / 2, y + 16, text, 12, 650, ink, "middle")


def svg_card(x, y, width, height, title, lines, note=None):
    parts = [svg_rect(x, y, width, height), svg_text(x + 18, y + 30, title, 17, 700)]
    cy = y + 58
    for line in lines:
        parts.append(svg_text(x + 18, cy, line, 13, 450, "#41536b"))
        cy += 24
    if note:
        parts.append(svg_text(x + 18, y + height - 14, note, 11, 500, "#7a6a2f"))
    return "".join(parts)


def svg_item_row(x, y, width, title, patient, place, reason, state):
    parts = ['<g data-component="item-row">', svg_rect(x, y, width, 74, "#ffffff", "#cbd5e1", 10)]
    parts.append(svg_text(x + 14, y + 22, patient, 14, 700))
    parts.append(svg_pill(x + width - 112, y + 10, state, "#fff3d6", "#795300"))
    parts.append(svg_text(x + 14, y + 43, f"{title} — {place}", 12, 550, "#52627a"))
    parts.append(svg_text(x + 14, y + 64, reason, 12, 400, "#6a7688"))
    parts.append("</g>")
    return "".join(parts)


def svg_frame(filename, title, subtitle, width, height, body, mobile=False, active="today"):
    labels = [("today", "今日"), ("patients", "患者"), ("facilities", "施設"), ("visits", "訪問"), ("office", "事業所")]
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" font-family="Hiragino Sans, Yu Gothic, Noto Sans CJK JP, sans-serif">',
        "<!-- fully synthetic schematic screen example; not an application screenshot -->",
        svg_rect(0, 0, width, height, "#f4f7fb", "#f4f7fb", 0),
        svg_text(24, 38, title, 22, 750),
        svg_text(24, 60, subtitle, 12, 450, "#66758a"),
    ]
    if mobile:
        tab_y = height - 58
        parts.append(svg_rect(0, tab_y, width, 58, "#ffffff", "#d7dee8", 0))
        step = width / 5
        for index, (key, label) in enumerate(labels):
            ink = "#2451a6" if key == active else "#6a7688"
            parts.append(svg_text(step * index + step / 2, tab_y + 35, label, 11, 700 if key == active else 450, ink, "middle"))
    else:
        x = 24
        for key, label in labels:
            selected = key == active
            parts.append(svg_rect(x, 82, 92, 32, "#e8f0ff" if selected else "#ffffff", "#c9d7ee" if selected else "#d7dee8", 16))
            parts.append(svg_text(x + 46, 103, label, 13, 700 if selected else 500, "#2451a6" if selected else "#52627a", "middle"))
            x += 102
    parts.append(body)
    footer_y = height - 66 if mobile else height - 14
    parts.append(svg_text(width - 24, footer_y, filename + " / 完全合成の説明図", 10, 450, "#8a95a5", "end"))
    parts.append("</svg>\n")
    return "".join(parts)


def make_screen_example_svgs(data: dict) -> dict[str, bytes]:
    scale = data["scale"]
    states = data["required_states"]
    files = {}
    rows = []
    y = 132
    for item in data["today_items"]:
        rows.append(svg_item_row(250, y, 620, item["title"], item["patient_name"], item["place"], item["reason"], "開いています"))
        y += 86
    today_body = "".join(rows) + svg_card(892, 132, 276, 300, "右の詳細", [
        "種類: 確認の記録が無い依頼",
        "患者: 架装 一号（MCS ID 6201）",
        "根拠: 【合成依頼】処方変更の確認",
        "見つかっていないこと: 確認の記録",
        "操作: MCSの外で対応済み / 確認した",
    ], "未取得と区別する例")
    files["01-today.svg"] = svg_frame("01-today.svg", "今日", f"患者{scale['patients']}人の事業所で、連絡と作業を同じ行部品で並べる例", 1200, 760, today_body, active="today").encode()

    patient_lines = [
        f"患者数: {scale['patients']}人（個人宅90人・施設入居者30人）",
        "台帳記号 011 — 未取得（まだ取得していません）",
        "台帳記号 012 — 取得失敗（合成の応答なし）",
        "架装 一号 — 施設記号A-01 / ユニット記号A-1 / A-101",
        "検崎 五号 — 入院中",
        "患者ボードでは0件と未取得を分けて表示します",
    ]
    patient_body = svg_card(250, 132, 880, 500, "患者ボード", patient_lines, "120人規模でも検索・状態表示が崩れないかを見る合成例")
    files["02-patient-board.svg"] = svg_frame("02-patient-board.svg", "患者ボード", "個人宅と施設入居者を同じ台帳で見る例", 1200, 760, patient_body, active="patients").encode()

    facility_body = svg_card(250, 132, 420, 300, "施設記号A-01", [
        "ユニット3つ（A-1 / A-2 / A-3）",
        "入居者18人",
        "検崎 五号: 入院中",
        "入居者不明の投稿 1件",
    ]) + svg_card(700, 132, 420, 300, "施設記号G-02", [
        "ユニット2つ（G-1 / G-2）",
        "入居者12人",
        "夫婦部屋・部屋替えの合成例",
        "巡回はユニット順",
    ]) + svg_card(250, 462, 870, 150, "施設ボードで確かめる状態", [
        "同姓・同音の入居者、部屋移動、ユニット移動を区別する",
        "施設の投稿と患者台帳の入居者を二重に登録しない",
    ])
    files["03-facility-board.svg"] = svg_frame("03-facility-board.svg", "施設ボード", "2施設・ユニット3+2の施設在宅の見え方", 1200, 760, facility_body, active="facilities").encode()

    visit_rows = []
    y = 132
    for visit in data["visits"]:
        state = {"planned": "予定", "done": "実施済み", "hospitalized_hold": "入院中"}[visit["status"]]
        visit_rows.append(svg_item_row(250, y, 690, visit["visit_id"], visit["patient_name"], visit["place"], f"{visit['date']} / 担当 {visit['staff_id']}", state))
        y += 86
    visit_body = "".join(visit_rows) + svg_card(960, 132, 190, 260, "日の締め", [
        f"{day(5)}: 締め済み",
        f"{states['day_without_close_record']}: 締めなし",
        "締めの記録が無い日を",
        "未実施と混同しない",
    ])
    files["04-visits.svg"] = svg_frame("04-visits.svg", "訪問", "訪問予定・実施・入院中の保留を1日単位で見る例", 1200, 760, visit_body, active="visits").encode()

    office_body = svg_card(250, 132, 400, 280, "職員3人", [
        "職員記号P-01 — 薬剤師",
        "職員記号P-02 — 薬剤師",
        "職員記号P-04 — 事務",
        "当番と担当は職員記号だけを使う",
    ]) + svg_card(680, 132, 440, 280, "事業所の状態", [
        f"患者数: {scale['patients']}人",
        f"{day(5)}: 職員記号P-04 が締め済み",
        f"{states['day_without_close_record']}: 締めの記録なし",
        "取得失敗・未取得の患者を件数に混ぜない",
    ])
    files["05-office.svg"] = svg_frame("05-office.svg", "事業所", "職員・当番・日の締めを見る例", 1200, 760, office_body, active="office").encode()

    mobile_today_rows = []
    y = 96
    mobile_labels = {
        "DEMO-ITEM-001": ("確認なし依頼", "施設記号A-01 / A-1", "確認の記録がありません"),
        "DEMO-ITEM-002": ("入居者不明投稿", "施設記号A-01", "入居者名がありません"),
    }
    for item in data["today_items"][:2]:
        title, place, reason = mobile_labels[item["item_id"]]
        mobile_today_rows.append(svg_item_row(18, y, 354, title, item["patient_name"], place, reason, "開く"))
        y += 86
    mobile_today = "".join(mobile_today_rows) + svg_text(24, y + 20, "350〜430pxでは2段に折る行部品", 11, 500, "#66758a")
    files["06-smartphone-today.svg"] = svg_frame("06-smartphone-today.svg", "今日", "スマホ幅の対応待ち", 390, 844, mobile_today, mobile=True, active="today").encode()

    mobile_visit_rows = []
    y = 96
    for visit in data["visits"]:
        unit = visit["place"].split(" / ")[-1].replace("ユニット記号", "") if "施設記号" in visit["place"] else "個人宅"
        place = f"{visit['place'].split(' / ')[0]} / {unit}" if "施設記号" in visit["place"] else "個人宅"
        state = {"planned": "予定", "done": "実施済み", "hospitalized_hold": "入院中"}[visit["status"]]
        mobile_visit_rows.append(svg_item_row(18, y, 354, visit["visit_id"], visit["patient_name"], place, visit["date"], state))
        y += 86
    mobile_visits = "".join(mobile_visit_rows) + svg_text(24, y + 20, "下のタブで5つの場所を移動する例", 11, 500, "#66758a")
    files["07-smartphone-visits.svg"] = svg_frame("07-smartphone-visits.svg", "訪問", "スマホ幅の訪問一覧", 390, 844, mobile_visits, mobile=True, active="visits").encode()
    return files


def make_import_files() -> dict[str, bytes]:
    normal = (
        "# completely synthetic generic import sample; not NSIPS\n"
        "synthetic_patient_ref,issued_on,drug_name,days\n"
        "HC001,2028-01-03,合成薬001-01,14\n"
        "HC002,2028-01-03,合成薬002-01,28\n"
    )
    truncated = (
        "# completely synthetic generic import sample; not NSIPS\n"
        "synthetic_patient_ref,issued_on,drug_name,days\n"
        "HC003,2028-01-04,合成薬003-01,"
    )
    unmatched = (
        "# completely synthetic generic import sample; not NSIPS\n"
        "synthetic_patient_ref,issued_on,drug_name,days\n"
        "UNKNOWN-SYN-001,2028-01-05,合成薬999-01,7\n"
    )
    mojibake = normal.encode("cp932", errors="replace")[:-12] + b"\x82\xa0\x82"
    return {
        "normal_generic.csv": normal.encode("utf-8"),
        "truncated_generic.csv": truncated.encode("utf-8"),
        "unmatched_patient_generic.csv": unmatched.encode("utf-8"),
        "mojibake_generic.csv": mojibake,
        "normal_generic_resend.csv": normal.encode("utf-8"),
    }


def write_all(output: Path, individual_patients=40, screen_output: Path | None = None) -> dict:
    output.mkdir(parents=True, exist_ok=True)
    import_dir = output.parent / "v150_import_files"
    import_dir.mkdir(parents=True, exist_ok=True)
    demo = make_screen_demo_dataset()
    problems = validate_screen_demo_dataset(demo)
    if problems:
        raise ValueError("; ".join(problems))
    demo_bytes = canonical(demo).encode("utf-8")
    artifacts = {
        "facility_synthetic.json": canonical(make_facility_dataset()).encode("utf-8"),
        "resident_matching_cases.json": canonical(make_matching_cases()).encode("utf-8"),
        "visit_schedule_synthetic.json": canonical(make_visit_schedule_dataset(individual_patients)).encode("utf-8"),
        "demo_ui_data.json": demo_bytes,
    }
    for name, data in artifacts.items():
        # codeql[py/clear-text-storage-sensitive-data] -- fully synthetic fixture data only
        (output / name).write_bytes(data)
    for name, data in make_import_files().items():
        # codeql[py/clear-text-storage-sensitive-data] -- fully synthetic import fixture data only
        (import_dir / name).write_bytes(data)
    if screen_output is not None:
        screen_output.mkdir(parents=True, exist_ok=True)
        screens = make_screen_example_svgs(demo)
        for name, data in screens.items():
            # codeql[py/clear-text-storage-sensitive-data] -- fully synthetic schematic screen data only
            (screen_output / name).write_bytes(data)
        assets = {
            "schema": "hermes-mcs.v150-homecare-screen-assets.v1",
            "synthetic": True,
            "notice": NOTICE,
            "source": "evaluation/v150_homecare/demo_ui_data.json",
            "source_sha256": sha256_bytes(demo_bytes),
            "mapping": "synthetic schematic SVGs based on the local-chat screen structure; not application screenshots",
            "files": {name: {"sha256": sha256_bytes(data), "bytes": len(data)} for name, data in sorted(screens.items())},
        }
        # codeql[py/clear-text-storage-sensitive-data] -- fully synthetic asset manifest only
        (screen_output / "assets.json").write_text(canonical(assets), encoding="utf-8")
    import_manifest = {
        "schema": "hermes-mcs.import-file-synthetic-manifest.v1",
        "synthetic": True,
        "notice": NOTICE,
        "format_status": "generic_shape_not_nsips; NSIPS項目名・レコードレイアウトは公開条件が決まるまで使わない",
        "cases": {
            "normal_generic.csv": {"expect": "parsed"},
            "truncated_generic.csv": {"expect": "truncated"},
            "unmatched_patient_generic.csv": {"expect": "patient_unmatched"},
            "mojibake_generic.csv": {"expect": "decode_problem"},
            "normal_generic_resend.csv": {"expect": "duplicate_of_normal"},
        },
    }
    manifest_data = canonical(import_manifest).encode("utf-8")
    # codeql[py/clear-text-storage-sensitive-data] -- fully synthetic import manifest only
    (import_dir / "manifest.json").write_bytes(manifest_data)
    files = {}
    for path in sorted(output / name for name in artifacts) + sorted(import_dir.iterdir()):
        if path.is_file():
            files[str(path.relative_to(output.parent))] = {"sha256": sha256_bytes(path.read_bytes()), "bytes": path.stat().st_size}
    manifest = {
        "schema": "hermes-mcs.v150-synthetic-manifest.v1",
        "synthetic": True,
        "notice": NOTICE,
        "seed": SEED,
        "files": files,
    }
    # codeql[py/clear-text-storage-sensitive-data] -- fully synthetic fixture manifest only
    (output / "manifest.json").write_text(canonical(manifest), encoding="utf-8")
    return manifest


def validate_screen_documentation(screen_dir: Path, guide_path: Path) -> list[str]:
    problems = []
    readme = screen_dir / "README.md"
    if not readme.is_file():
        problems.append("screen example README is missing")
    if not guide_path.is_file():
        problems.append("homecare demo screen guide is missing")
        return problems
    guide = guide_path.read_text(encoding="utf-8")
    for name, _label in SCREEN_EXAMPLES:
        path = screen_dir / name
        if not path.is_file():
            problems.append(f"screen example is missing: {name}")
            continue
        if name not in guide:
            problems.append(f"screen example is not referenced from the guide: {name}")
        text = path.read_text(encoding="utf-8")
        if "not an application screenshot" not in text or "fully synthetic" not in text:
            problems.append(f"screen example lacks the synthetic/non-screenshot marker: {name}")
    if "アプリの実画面を撮影したものではありません" not in guide:
        problems.append("guide does not state that the examples are not real application screenshots")
    if "item-row" not in guide or "hcScreens" not in guide:
        problems.append("guide does not map examples to the DOM structure precisely")
    return problems


def compare_trees(left: Path, right: Path) -> list[str]:
    problems = []
    derived = {Path("README.md"), Path("resident_matching_rules_baseline.json")}
    left_files = sorted(path.relative_to(left) for path in left.rglob("*") if path.is_file() and path.relative_to(left) not in derived)
    right_files = sorted(path.relative_to(right) for path in right.rglob("*") if path.is_file() and path.relative_to(right) not in derived)
    if left_files != right_files:
        problems.append("file list differs")
    for rel in sorted(set(left_files) & set(right_files)):
        if (left / rel).read_bytes() != (right / rel).read_bytes():
            problems.append(f"content differs: {rel}")
    return problems


def main() -> int:
    repo = Path(__file__).resolve().parents[3]
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=repo / "evaluation" / "v150_homecare")
    parser.add_argument("--screens-output", type=Path, default=repo / "docs" / "screenshots" / "v150-homecare")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--individual-patients", type=int, default=40,
                        help="scale of the generated business; the checked default is 40 individual-home patients")
    args = parser.parse_args()
    if args.individual_patients < 40:
        parser.error("--individual-patients must be at least 40 so the fixed edge cases remain present")
    try:
        if not args.check:
            write_all(args.output, individual_patients=args.individual_patients, screen_output=args.screens_output)
            return 0
        with tempfile.TemporaryDirectory() as tmp:
            generated = Path(tmp) / "v150_homecare"
            generated_screens = Path(tmp) / "v150-homecare-screens"
            write_all(generated, individual_patients=args.individual_patients, screen_output=generated_screens)
            problems = compare_trees(generated, args.output)
            problems += compare_trees(generated.parent / "v150_import_files", args.output.parent / "v150_import_files")
            problems += compare_trees(generated_screens, args.screens_output)
        problems += validate_screen_documentation(args.screens_output, repo / "docs" / "guides" / "HOMECARE_DEMO_SCREENS.md")
    except ValueError as error:
        print(error)
        return 1
    if problems:
        for problem in problems:
            print(problem)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

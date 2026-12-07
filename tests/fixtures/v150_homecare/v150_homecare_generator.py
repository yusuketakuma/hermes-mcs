"""Generate the fully synthetic v1.5.0 home-care evaluation fixtures."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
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


def make_import_files() -> dict[str, bytes]:
    normal = (
        "# completely synthetic generic import sample; not NSIPS\n"
        "synthetic_patient_key,issued_on,drug_name,days\n"
        "HC001,2028-01-03,合成薬001-01,14\n"
        "HC002,2028-01-03,合成薬002-01,28\n"
    )
    truncated = (
        "# completely synthetic generic import sample; not NSIPS\n"
        "synthetic_patient_key,issued_on,drug_name,days\n"
        "HC003,2028-01-04,合成薬003-01,"
    )
    unmatched = (
        "# completely synthetic generic import sample; not NSIPS\n"
        "synthetic_patient_key,issued_on,drug_name,days\n"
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


def write_all(output: Path, individual_patients=40) -> dict:
    output.mkdir(parents=True, exist_ok=True)
    import_dir = output.parent / "v150_import_files"
    import_dir.mkdir(parents=True, exist_ok=True)
    artifacts = {
        "facility_synthetic.json": canonical(make_facility_dataset()).encode("utf-8"),
        "resident_matching_cases.json": canonical(make_matching_cases()).encode("utf-8"),
        "visit_schedule_synthetic.json": canonical(make_visit_schedule_dataset(individual_patients)).encode("utf-8"),
    }
    for name, data in artifacts.items():
        (output / name).write_bytes(data)
    for name, data in make_import_files().items():
        (import_dir / name).write_bytes(data)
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
    (output / "manifest.json").write_text(canonical(manifest), encoding="utf-8")
    return manifest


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
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parents[3] / "evaluation" / "v150_homecare")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--individual-patients", type=int, default=40,
                        help="scale of the generated business; the checked default is 40 individual-home patients")
    args = parser.parse_args()
    if args.individual_patients < 40:
        parser.error("--individual-patients must be at least 40 so the fixed edge cases remain present")
    if not args.check:
        write_all(args.output, individual_patients=args.individual_patients)
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        generated = Path(tmp) / "v150_homecare"
        write_all(generated, individual_patients=args.individual_patients)
        problems = compare_trees(generated, args.output)
        problems += compare_trees(generated.parent / "v150_import_files", args.output.parent / "v150_import_files")
    if problems:
        for problem in problems:
            print(problem)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

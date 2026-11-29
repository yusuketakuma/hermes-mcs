"""Independent fully synthetic verification of unit-less electrolyte readings."""
import time

import pytest

import clinical_values
import extract_validation


def _validated(name, value, unit, body):
    raw = {"name": name, "value": value, "evidence": body}
    if unit is not None:
        raw["unit"] = unit
    return extract_validation.validate({"labs": [raw]}, body)["labs"][0]


# Medication rows are synthetic combinations of salt names, in-band numbers, dose counts,
# schedules and punctuation. None is a laboratory reading, even when the number itself is in
# the unit-less electrolyte band.
def _medication_rows():
    drugs = {
        "カリウム": ["塩化カリウム", "アスパラギン酸カリウム", "ワルファリンカリウム", "ヨウ化カリウム"],
        "カルシウム": ["炭酸カルシウム", "乳酸カルシウム", "グルコン酸カルシウム", "アトルバスタチンカルシウム",
                      "ロスバスタチンカルシウム", "ポリカルボフィルカルシウム"],
        "ナトリウム": ["炭酸水素ナトリウム", "バルプロ酸ナトリウム", "ロキソプロフェンナトリウム",
                      "アレンドロン酸ナトリウム", "リセドロン酸ナトリウム"],
        "マグネシウム": ["酸化マグネシウム", "水酸化マグネシウム"],
    }
    values = {
        "カリウム": ["2", "3", "4", "5", "6"],
        "カルシウム": ["6", "7", "8", "9", "10", "12"],
        "ナトリウム": ["115", "120", "130", "140", "150", "160"],
        "マグネシウム": ["1", "2", "3"],
    }
    templates = [
        "{drug} {value} 分{count}", "{drug} {value}、分{count}", "{drug} {value} を分{count}",
        "・{drug} {value} 分{count} 継続", "{drug} {value} {count}錠 分2", "{drug} {value} {count}包 分2",
        "{drug} {value} 朝食後", "{drug} {value} 毎食後", "{drug} {value} 1日{count}回", "{drug} {value} 頓服",
        "{drug} {value} 朝夕", "{drug} {value} を継続", "{drug} {value} 分{count}。",
        "{drug} {value}、分{count}。合成薬A 1 分1", "内服: {drug} {value} 分{count}", "処方 {drug} {value} 分{count}",
    ]
    rows = []
    for analyte, spellings in drugs.items():
        for drug in spellings:
            for value in values[analyte]:
                for index, template in enumerate(templates):
                    rows.append((analyte, value, template.format(drug=drug, value=value, count=index % 3 + 1)))
    return rows


def test_more_than_400_realistic_medication_rows_confirm_no_laboratory_value():
    rows = _medication_rows()
    assert len(rows) >= 400
    confirmed = [(analyte, value, row) for analyte, value, row in rows
                 if clinical_values.lab_candidate(analyte, value, None, row)["confirmation"] == "quote_supported"]
    assert confirmed == []


# Real readings may remain unverified, but validation must retain the candidate value.
def _laboratory_rows():
    rows = []
    electrolytes = [
        ("ナトリウム", "mEq/L", ["114", "115", "140", "165", "166"]),
        ("カリウム", "mEq/L", ["1.4", "1.5", "4.2", "7.0", "7.1"]),
        ("カルシウム", "mg/dL", ["5.9", "6.0", "9.2", "12.0", "12.1"]),
    ]
    for name, unit, values in electrolytes:
        for value in values:
            rows.extend([
                (name, value, None, f"{name} {value}"),
                (name, value, None, f"{name}: {value}"),
                (name, value, unit, f"{name} {value}{unit}"),
                (name, value, unit, f"採血結果 {name} {value}{unit}です"),
            ])
    rows.extend([
        ("カリウム", "4.2", None, "Na 140 K 4.2 Ca 9.2"),
        ("カリウム", "4.2", "mEq/L", "Na 140mEq/L、カリウム 4.2mEq/L、Ca 9.2mg/dL"),
        ("カリウム", "4.2", None, "血液検査\nNa 140\nカリウム 4.2\nCa 9.2"),
        ("カリウム", "4.2", None, "生化学検査：Na 140、カリウム 4.2"),
        ("カリウム", "4.2", None, "カリウム 4.2、クレアチニン 0.8"),
    ])
    return rows


def test_real_laboratory_values_never_disappear_from_validation_results():
    missing = []
    judgments = {"quote_supported": 0, "unverified": 0}
    unverified = set()
    for name, value, unit, body in _laboratory_rows():
        raw = {"name": name, "value": value, "evidence": body}
        if unit is not None:
            raw["unit"] = unit
        labs = extract_validation.validate({"labs": [raw]}, body)["labs"]
        if len(labs) != 1 or labs[0].get("value") != value:
            missing.append((name, value, unit, body))
        else:
            confirmation = labs[0]["normalized"]["confirmation"]
            judgments[confirmation] += 1
            if confirmation == "unverified":
                unverified.add((name, value, unit, body))
    assert missing == []
    assert judgments == {"quote_supported": 52, "unverified": 13}
    assert unverified == {
        *{(name, value, None, f"{name}{sep}{value}")
          for name, values in (("ナトリウム", ("114", "166")), ("カリウム", ("1.4", "7.1")), ("カルシウム", ("5.9", "12.1")))
          for value in values for sep in (" ", ": ")},
        ("カリウム", "4.2", None, "Na 140 K 4.2 Ca 9.2"),
    }


@pytest.mark.parametrize("name,value,body,expected", [
    ("カリウム", "4", "カリウム 4、分2", "quote_supported"),
    ("カリウム", "4", "カリウム 4（前回2）", "quote_supported"),
    ("カリウム", "4.2", "朝食後 カリウム 4.2", "unverified"),
    ("カリウム", "4.2", "カリウム 4.2→4.6", "unverified"),
    ("ナトリウム", "115", "ナトリウムが115と危機的", "unverified"),
])
def test_the_known_unitless_electrolyte_shapes_keep_their_required_judgment(name, value, body, expected):
    assert clinical_values.lab_candidate(name, value, None, body)["confirmation"] == expected


@pytest.mark.parametrize("name,inside,outside", [
    ("ナトリウム", ["115", "165"], ["114", "166"]),
    ("カリウム", ["1.5", "7.0"], ["1.4", "7.1"]),
    ("カルシウム", ["6.0", "12.0"], ["5.9", "12.1"]),
])
def test_unitless_electrolyte_bands_include_only_their_fixed_endpoints(name, inside, outside):
    for value in inside:
        assert clinical_values.lab_candidate(name, value, None, f"{name} {value}")["confirmation"] == "quote_supported"
    for value in outside:
        assert clinical_values.lab_candidate(name, value, None, f"{name} {value}")["confirmation"] == "unverified"


# A run of readings that ends in a character no grammar accepts must fail in bounded time.
_LAYOUT_RUNS = ("cr1.0、", "cr1.0", "cr1", "カリウム4.0", "hba1c6.5%", "na140mmol/l", "検査結果", "↑", "低下")


@pytest.mark.parametrize("grammar", ["_LAB_PREFIX", "_LAB_TAIL"])
@pytest.mark.parametrize("count", [22, 60, 200])
@pytest.mark.parametrize("run", _LAYOUT_RUNS)
def test_a_layout_grammar_fails_a_long_run_in_bounded_time(grammar, count, run):
    pattern = getattr(clinical_values, grammar)
    began = time.perf_counter()
    assert pattern.fullmatch(run * count + "※") is None
    assert time.perf_counter() - began < 1


@pytest.mark.parametrize("run", ["内服", "cr1.0", "cr1", "2錠"])
@pytest.mark.parametrize("count", [22, 60, 200])
def test_the_result_tail_fails_a_long_ambiguous_run_in_bounded_time(run, count):
    began = time.perf_counter()
    assert clinical_values._LAB_RESULT_TAIL.fullmatch(run * count + "※") is None
    assert time.perf_counter() - began < 1


@pytest.mark.parametrize("count", [22, 60, 200])
@pytest.mark.parametrize("body,run", [
    ("Cr 1.0、{run}追記 カリウム 4.0", "HbA1c 6.5%、"),
    ("カリウム 4.0 {run}※", "HbA1c 6.5% "),
])
def test_a_long_panel_with_an_unmatched_word_is_read_in_bounded_time(count, body, run):
    began = time.perf_counter()
    lab = clinical_values.lab_candidate("カリウム", "4.0", None, body.format(run=run * count))
    assert time.perf_counter() - began < 1
    assert lab["confirmation"] == "unverified" and lab["value"] == "4"


def test_the_reported_exponential_layout_reproducer_is_read_in_bounded_time():
    body = "Cr 1.0、" * 22 + "追記 カリウム 4.0"
    began = time.perf_counter()
    lab = clinical_values.lab_candidate("カリウム", "4.0", None, body)
    assert time.perf_counter() - began < 1
    assert lab["confirmation"] == "unverified" and lab["value"] == "4"


@pytest.mark.parametrize("grammar,text", [
    *(("_LAB_PREFIX", text) for text in (
        "cr1", "cr1.0", "hba1c6.5", "hba1c6.5%", "cr1.0mg2.0", "spo298%", "na140k4.0", "電解質検査",
        "今回の検査", "生化学", "2026/11/16採血cr0.9", "・1)検査結果:cr0.9、bun15/")),
    *(("_LAB_TAIL", text) for text in (
        "cr1", "hba1c6.5%", "低下", "低", "↑↑", "高値です", "報告しました", "cr0.9mg/dl", "前回4.2", "(h)",
        "正常範囲内")),
])
def test_the_layout_grammars_still_accept_their_readings(grammar, text):
    assert getattr(clinical_values, grammar).fullmatch(clinical_values.fold_surface(text))


# A specimen heading names every result of its section, across line breaks and sentence ends,
# up to another heading or a blank line after one of its results.
_SPECIMEN_SECTIONS = (
    "{s}検査：{item}", "{s}検査\n{item}", "{s}検査\npH 6.0\n{item}",
    "{s}検査\npH 6.0\n比重 1.015\nRBC 2/μL\n{item}", "【{s}検査】\npH 6.0\n{item}",
    "【{s}】\npH 6.0\n比重 1.015\n{item}", "{s}検査：pH 6.0、{item}", "{s}：\n・pH 6.0\n・{item}",
    "{s}検査\n\n{item}\n蛋白 (1+)", "【{s}検査】\n\n{item}", "{s}検査：\n\n{item}", "{s}検査\n \n{item}",
    "{s}\n\n{item}", "{s}検査：pH 6.0。{item}", "{s}検査：pH 6.0。{item}。蛋白(1+)。", "{s}検査の結果です。\n{item}",
    "{s}検査の結果：{item}", "{s}検査の結果、{item}", "{s}の検査結果：{item}", "{s}定性：{item}", "{s}一般：{item}",
    "{s}生化学：{item}", "{s}穿刺 {item}", "{s}の性状：{item}", "{s}検査（外注検査）\n{item}",
    "{s}検査\npH 6.0 再検査\n{item}", "{s}検査\n検査値 {item}", "{s}検査\n本日測定 {item}",
    "{s}検査\n【看護師より】\n{item}", "{s}検査\n合成薬A 1錠\n{item}", "{s}\n蛋白(1+)\n{item}", "{s}検査：\n蛋白 1+\n{item}",
)
_SECTION_ENDS = (
    "{s}検査は異常なし。血液検査 {item}", "{s}検査\npH 6.0\n\n{item}", "{s}検査\npH 6.0\n血液検査\n{item}",
    "【{s}検査】\npH 6.0\n【血液検査】\n{item}", "{s}検査：pH 6.0、血液検査 {item}",
    "{s}検査：蛋白(1+)、血液検査では {item}", "{s}検査：異常なし; 血算 {item}", "{s}検査：蛋白(1+)\n採血\n{item}",
)
_SPECIMEN_WORDS = ("尿", "髄液", "胸水", "腹水", "便", "喀痰")
_SHARED_ITEMS = (("WBC", "5200", "/μL"), ("白血球", "5200", "/μL"), ("TP", "6.5", "g/dL"),
                 ("Ca", "9.0", "mg/dL"), ("Mg", "2.0", "mg/dL"), ("T-Bil", "0.8", "mg/dL"))


@pytest.mark.parametrize("specimen", _SPECIMEN_WORDS)
@pytest.mark.parametrize("layout", _SPECIMEN_SECTIONS)
@pytest.mark.parametrize("name,value,unit", _SHARED_ITEMS)
def test_a_specimen_heading_names_every_result_of_its_section(specimen, layout, name, value, unit):
    body = layout.format(s=specimen, item=f"{name} {value}{unit}")
    lab = _validated(name, value, unit, body)
    assert lab["normalized"]["confirmation"] == "unverified" and lab["value"] == value, body


@pytest.mark.parametrize("specimen", _SPECIMEN_WORDS)
@pytest.mark.parametrize("layout", _SECTION_ENDS)
@pytest.mark.parametrize("name,value,unit", _SHARED_ITEMS)
def test_a_statement_blank_line_or_blood_heading_ends_the_specimen_section(specimen, layout, name, value, unit):
    body = layout.format(s=specimen, item=f"{name} {value}{unit}")
    assert _validated(name, value, unit, body)["normalized"]["confirmation"] == "quote_supported", body


@pytest.mark.parametrize("specimen", _SPECIMEN_WORDS)
@pytest.mark.parametrize("layout", _SPECIMEN_SECTIONS + _SECTION_ENDS)
def test_an_item_not_shared_with_other_specimens_keeps_its_reading(specimen, layout):
    body = layout.format(s=specimen, item="Cr 0.9mg/dL")
    assert _validated("Cr", "0.9", "mg/dL", body)["normalized"]["confirmation"] == "quote_supported", body


@pytest.mark.parametrize("name,value,unit,body", [
    ("WBC", "5200", "/μL", "尿酸 7.0mg/dL\nWBC 5200/μL"),
    ("Ca", "9.0", "mg/dL", "尿素窒素 15mg/dL\nCa 9.0mg/dL"),
    ("WBC", "5200", "/μL", "便秘あり\nWBC 5200/μL"),
    ("WBC", "5200", "/μL", "尿検査は異常なし、WBC 5200/μL"),
    ("TP", "6.5", "g/dL", "尿量 1200mL\nTP 6.5g/dL"),
])
def test_a_specimen_word_that_heads_no_section_does_not_hide_the_blood_item(name, value, unit, body):
    assert _validated(name, value, unit, body)["normalized"]["confirmation"] == "quote_supported", body


@pytest.mark.parametrize("name,value,unit,body,expected", [
    ("WBC", "30", "/μL", "尿沈渣：白血球 多数。\nWBC 30/μL", "unverified"),
    ("Ca", "9.0", "mg/dL", "尿検査\npH 6.0\n血清Ca 9.0mg/dL", "quote_supported"),
    ("カリウム", "4.0", "mEq/L", "カリウム 4.0mEq/L 正常値 内服中", "quote_supported"),
    ("WBC", "30", "/μL", "髄液検査\n蛋白 40\n血液混入 (+)\nWBC 30/μL", "unverified"),
    ("WBC", "30", "/μL", "髄液検査\n蛋白 40\n血液混入量 0.1mL\nWBC 30/μL", "unverified"),
    ("WBC", "5200", "/μL", "尿検査\npH 6.0\n血算赤血球 450万/μL\nWBC 5200/μL", "quote_supported"),
    ("WBC", "5200", "/μL", "尿検査\npH 6.0\n血液白血球数：5200/μL", "quote_supported"),
    ("WBC", "30", "/μL", "髄液検査\n蛋白 40\n末梢血混入 (+)\nWBC 30/μL", "unverified"),
    ("カリウム", "4.0", "mEq/L", "カリウム 4.0mEq/L 正常範囲内 服用中", "quote_supported"),
])
def test_specimen_qualitative_results_glued_blood_headings_and_dosing_tails(name, value, unit, body, expected):
    assert clinical_values.lab_candidate(name, value, unit, body)["confirmation"] == expected


@pytest.mark.parametrize("body", [
    "カリウム 4.2\x00",
    "カリウム 4.2" + "\x1f" * 100,
    "カリウム " + "9" * 10000,
    "カリウム 4.2 " + "内因性" * 1000,
    "カリウム 4.2\n" + "合成薬A 1錠\n" * 500,
])
def test_abnormal_and_long_inputs_raise_no_exception(body):
    began = time.perf_counter()
    lab = clinical_values.lab_candidate("カリウム", "4.2", None, body)
    assert time.perf_counter() - began < 1
    assert lab["value"] == "4.2"

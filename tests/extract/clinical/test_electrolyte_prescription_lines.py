"""Unitless medication amounts must remain visible as unverified lab candidates."""
import extract_validation


def test_prescription_lines_keep_unitless_electrolyte_amounts_unverified():
    items = (("カリウム", ("4", "5"), "塩化"), ("カルシウム", ("8", "9"), "乳酸"),
             ("ナトリウム", ("120", "150"), "炭酸水素"))
    instructions = ("分2", "分３で継続", "朝夕食後", "朝1錠", "1日2回", "1回1包",
                    "就寝前に服用", "頓服", "シロップ1mL", "カプセル1個", "シロップは1mL", "カプセルを1個")
    for name, values, stem in items:
        for value in values:
            for label in (name, stem + name, f"{stem} {name}", f"処方：{name}"):
                for separator in (" ", "、", "，"):
                    for instruction in instructions:
                        body = f"{label} {value}{separator}{instruction}"
                        raw = {"name": name, "value": value, "evidence": body}
                        lab, = extract_validation.validate({"labs": [raw]}, body)["labs"]
                        assert lab["normalized"]["confirmation"] == "unverified", body
                        assert lab["value"] == value and lab["unverified"], body


def test_electrolyte_results_keep_values_across_layouts_and_ranges():
    items = (("カリウム", "mEq/L", ("3.7", "6.8"), ("1.2", "7.5")),
             ("ナトリウム", "mEq/L", ("134", "162"), ("111", "170")),
             ("カルシウム", "mg/dL", ("8.3", "11.8"), ("5.3", "13.7")))
    for name, unit, inside, outside in items:
        for value in (*inside, *outside):
            reading = f"{name} {value}"
            for quote, expected in (
                    (reading, value in inside), (f"採血 {reading}", value in inside),
                    (f"採血\n{reading}\nCr 0.8", value in inside),
                    (f"{reading}、Cr 0.8", value in inside),
                    (f"採血 {reading}{unit}", True), (f"食後 {reading}", False)):
                raw = {"name": name, "value": value, "evidence": quote}
                lab, = extract_validation.validate({"labs": [raw]}, quote)["labs"]
                assert lab["value"] == value, quote
                assert (lab["normalized"]["confirmation"] == "quote_supported") == expected, quote


def test_blood_test_comments_and_dosage_forms_after_a_comma():
    for separator in ("、", ","):
        for tail, expected in (
                ("異常なし", "quote_supported"), ("経過観察", "quote_supported"),
                ("次回再検", "quote_supported"), ("異常なし、分2", "unverified"),
                ("ドライシロップは1mL", "unverified"), ("ドライシロップ1包", "unverified"),
                ("アスパラK 分3", "quote_supported"), ("炭酸水素ナトリウム 1錠", "quote_supported")):
            body = f"採血 カリウム 4.5{separator}{tail}"
            raw = {"name": "カリウム", "value": "4.5", "evidence": body}
            lab, = extract_validation.validate({"labs": [raw]}, body)["labs"]
            assert lab["normalized"]["confirmation"] == expected, body
            assert lab["value"] == "4.5"


def test_unit_bearing_panel_results_keep_later_explanations_and_punctuation():
    cases = (
        ("採血 Cr 1.2mg/dL、BUN 20mg/dL、本人に説明しました。", "Cr", "1.2", "mg/dL"),
        ("カリウム 4.5mEq/L．", "カリウム", "4.5", "mEq/L"),
        ("カリウム 4.5mEq/L.", "カリウム", "4.5", "mEq/L"),
        ("カリウム 4.5mEq/L-", "カリウム", "4.5", "mEq/L"),
        ("前行の終わりは酸\n採血 カリウム 4.5mEq/L", "カリウム", "4.5", "mEq/L"),
    )
    for body, name, value, unit in cases:
        raw = {"name": name, "value": value, "unit": unit, "evidence": body}
        lab, = extract_validation.validate({"labs": [raw]}, body)["labs"]
        assert lab["normalized"]["confirmation"] == "quote_supported", body
        assert lab["value"] == value


def test_short_unit_bearing_quotes_allow_sentence_punctuation_and_line_breaks():
    cases = (
        ("カリウム 4.5mEq/L．", "カリウム 4.5mEq/L"),
        ("カリウム 4.5mEq/L.", "カリウム 4.5mEq/L"),
        ("カリウム 4.5mEq/L-", "カリウム 4.5mEq/L"),
        ("前行の終わりは酸\n採血 カリウム 4.5mEq/L", "採血 カリウム 4.5mEq/L"),
    )
    for body, evidence in cases:
        raw = {"name": "カリウム", "value": "4.5", "unit": "mEq/L", "evidence": evidence}
        lab, = extract_validation.validate({"labs": [raw]}, body)["labs"]
        assert lab["normalized"]["confirmation"] == "quote_supported", body


def test_short_unit_bearing_quotes_still_reject_ranges_and_salts():
    cases = (
        ("カリウム 4.5mEq/L-5.0", "カリウム 4.5mEq/L"),
        ("カリウム 4.5mEq/L- 5.0mEq/L", "カリウム 4.5mEq/L"),
        ("塩化 カリウム 4.5mEq/L", "カリウム 4.5mEq/L"),
        ("塩化\nカリウム 4.5mEq/L", "カリウム 4.5mEq/L"),
        ("塩化カリウム 4.5mEq/L", "カリウム 4.5mEq/L"),
    )
    for body, evidence in cases:
        raw = {"name": "カリウム", "value": "4.5", "unit": "mEq/L", "evidence": evidence}
        lab, = extract_validation.validate({"labs": [raw]}, body)["labs"]
        assert lab["normalized"]["confirmation"] == "unverified", body


def test_decimal_points_in_later_panel_results_do_not_close_conditional_tail():
    body = "カリウム 4.5、補正カルシウム 8.5未満なら連絡"
    raw = {"name": "カリウム", "value": "4.5", "evidence": "カリウム 4.5"}
    lab, = extract_validation.validate({"labs": [raw]}, body)["labs"]
    assert lab["normalized"]["confirmation"] == "unverified"


def _confirmation(body, evidence, name, value, unit=None):
    raw = {"name": name, "value": value, "evidence": evidence, **({"unit": unit} if unit else {})}
    lab, = extract_validation.validate({"labs": [raw]}, body)["labs"]
    assert lab["value"] == value, body
    return lab["normalized"]["confirmation"]


def test_a_quote_cut_after_a_salt_on_the_same_line_stays_unverified():
    # A space on the same line does not part a salt from its acid; a line break
    # sets an acid-ending lab item (尿酸) apart from the next reading.
    for body, evidence, name, value, unit, expected in (
            ("バルプロ酸 ナトリウム 140mEq/L", "ナトリウム 140mEq/L", "ナトリウム", "140", "mEq/L", "unverified"),
            ("バルプロ酸　ナトリウム 140mEq/L", "ナトリウム 140mEq/L", "ナトリウム", "140", "mEq/L", "unverified"),
            ("乳酸 カルシウム 9.0mg/dL", "カルシウム 9.0mg/dL", "カルシウム", "9.0", "mg/dL", "unverified"),
            ("尿酸\nカリウム 4.5mEq/L", "カリウム 4.5mEq/L", "カリウム", "4.5", "mEq/L", "quote_supported"),
            ("採血 カルシウム 9.0mg/dL", "カルシウム 9.0mg/dL", "カルシウム", "9.0", "mg/dL", "quote_supported")):
        assert _confirmation(body, evidence, name, value, unit) == expected, body


def test_a_quote_cut_at_the_lower_end_of_a_range_stays_unverified():
    # Every range mark is read at the cut, past the unit the quote kept and the spaces around the mark.
    for mark in ("～", "〜", " - ", "-", "から", " から ", "–", "—", "−", "‐", "‑", "‒", "―", " 〜 "):
        body = f"カリウム 4.5mEq/L{mark}5.0mEq/L"
        assert _confirmation(body, "カリウム 4.5mEq/L", "カリウム", "4.5", "mEq/L") == "unverified", body
        body = f"カリウム 4.5{mark}5.0mEq/L"
        assert _confirmation(body, "カリウム 4.5", "カリウム", "4.5", "mEq/L") == "unverified", body
    body = "カリウム 4.5mEq/L、Cr 0.9mg/dL"
    assert _confirmation(body, "カリウム 4.5mEq/L", "カリウム", "4.5", "mEq/L") == "quote_supported"


def test_a_sentence_period_after_a_unitless_reading_is_no_decimal():
    for body, evidence, name, value, expected in (
            ("採血 カリウム 4.5.", "採血 カリウム 4.5.", "カリウム", "4.5", "quote_supported"),
            ("採血 カリウム 4.5.", "採血 カリウム 4.5", "カリウム", "4.5", "quote_supported"),
            # the existing unit-less protections still hold
            ("採血 カリウム 4.5.2", "採血 カリウム 4.5", "カリウム", "4.5", "unverified"),
            ("採血 カリウム 4.5.2", "採血 カリウム 4.5.2", "カリウム", "4.5", "unverified"),
            ("採血 カリウム 45.", "採血 カリウム 45.", "カリウム", "45", "unverified"),
            ("採血 塩化カリウム 4.5.", "採血 塩化カリウム 4.5.", "カリウム", "4.5", "unverified"),
            ("採血 Mg 2.0.", "採血 Mg 2.0.", "Mg", "2.0", "unverified")):
        assert _confirmation(body, evidence, name, value) == expected, body


def test_a_hyphen_closes_a_result_only_at_the_end_of_its_line():
    # A trailing hyphen after a unit ends the result; after a bare number it may open
    # a range (128-), and words after a hyphen leave the statement open (- 安定).
    for body, evidence, name, value, unit, expected in (
            ("カリウム 4.5mEq/L-", "カリウム 4.5mEq/L-", "カリウム", "4.5", "mEq/L", "quote_supported"),
            ("カリウム 4.5mEq/L-\nCr 0.9mg/dL", "カリウム 4.5mEq/L-\nCr 0.9mg/dL", "カリウム", "4.5", "mEq/L",
             "quote_supported"),
            ("ナトリウム 128。 - 安定", "ナトリウム 128。 - 安定", "ナトリウム", "128", None, "quote_supported"),
            ("カリウム 4.5-", "カリウム 4.5-", "カリウム", "4.5", None, "unverified"),
            ("ナトリウム 128 - 安定", "ナトリウム 128 - 安定", "ナトリウム", "128", None, "unverified"),
            ("カリウム 4.5mEq/L - 安定", "カリウム 4.5mEq/L - 安定", "カリウム", "4.5", "mEq/L", "unverified")):
        assert _confirmation(body, evidence, name, value, unit) == expected, body


def test_a_named_prescription_line_after_a_unitless_reading_keeps_it():
    for tail in ("アスパラギン酸カリウム 分3", "グルコン酸カリウム 分3", "ラシックス錠20mg 1錠 分1",
                 "アムロジピン錠5mg 1錠", "アムロジピンOD錠5mg 1錠", "ＫＣＬ 分3", "塩化カリウム徐放錠 2錠",
                 "アスパラK 分3", "塩化カリウム 分3"):
        body = f"採血 カリウム 3.2、{tail}"
        raw = {"name": "カリウム", "value": "3.2", "evidence": body}
        lab, = extract_validation.validate({"labs": [raw]}, body)["labs"]
        assert lab["normalized"]["confirmation"] == "quote_supported", body
        assert lab["value"] == "3.2"
    # A dose direction or a dosage form without a drug name is still the reading's own dose.
    for tail in ("分2", "ドライシロップは1mL", "1錠", "錠 分3", "追加 分3", "内服 分3", "カリウム製剤 分3",
                 "ドライシロップ 分3", "シロップ 分3",
                 # Only a listed Latin name (KCL) is a drug name; any other Latin word may be a dose
                 # direction or a unit (synthetic, from review).
                 "po 分3", "Po 分3", "bid 2錠", "tab 1錠", "tabs 2錠", "cap 1錠", "mg 2錠", "mL 分2", "tds 分3",
                 "ivd 2錠", "sl 1錠", "eq 分2", "meq 分2", "g 分2", "gm 分2", "amp 1本", "de 分3", "ER 1錠",
                 "kclx 分3"):
        body = f"採血 カリウム 3.2、{tail}"
        raw = {"name": "カリウム", "value": "3.2", "evidence": body}
        lab, = extract_validation.validate({"labs": [raw]}, body)["labs"]
        assert lab["normalized"]["confirmation"] == "unverified", body

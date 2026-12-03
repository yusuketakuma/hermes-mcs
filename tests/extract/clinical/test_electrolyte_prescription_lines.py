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

"""Crafted post bodies must not make rule regexes backtrack super-linearly.

Fully synthetic strings only. The bounds are generous: the old patterns took
minutes on these inputs, the bounded ones take milliseconds.
"""
import extract_validation_vocab
import time

import clinical_chunking
import extract_rx_actions
import extract_schema
import rollup_vitals
import rules_message


def _fast(fn, budget=1.0):
    start = time.perf_counter()
    fn()
    assert time.perf_counter() - start < budget


def test_med_token_is_linear_on_name_then_digits_without_unit():
    _fast(lambda: extract_schema.MEDICATION_TOKEN.findall("処方" * 750 + "1" * 3000))


def test_dose_and_inquiry_cues_are_bounded_on_long_runs():
    _fast(lambda: clinical_chunking._DOSE.search("1" * 20000))
    _fast(lambda: extract_validation_vocab.EVENT_CUES["prescription_inquiry"].search("処方" * 5000))


def test_bounded_patterns_keep_realistic_matches():
    assert extract_schema.MEDICATION_TOKEN.findall("アムロジピン錠5mg 1錠") == [("アムロジピン錠", "5", "mg")]
    assert extract_schema.MEDICATION_TOKEN.findall("マグミット錠330mg") == [("マグミット錠", "330", "mg")]
    assert [m.group(0) for m in clinical_chunking._DOSE.finditer("朝0.5mg 夕1.25 mg 10錠")] \
        == ["0.5mg", "1.25 mg", "10錠"]
    # over-long numbers are not split into a smaller "dose"
    assert clinical_chunking._DOSE.search("0.1234567mg") is None
    assert extract_schema.MEDICATION_TOKEN.findall("ロキソニン1234567mg") == []
    assert extract_validation_vocab.EVENT_CUES["prescription_inquiry"].search("処方について先生へ照会しました")


STAMP = "2026-11-20T10:00:00+09:00"


def test_blank_runs_after_a_reading_or_a_date_are_read_once():
    # Rule extraction runs inside the collection tick: one post padded with blanks must not hold it.
    for fill in (" ", "\t", "　"):
        run = fill * 20000
        for body in ("血圧120/80" + run + "です", "11/20訪問" + run + "です",
                     "次回訪問は11/20" + run + "次回訪問は11/20", run + "体温37.5℃"):
            _fast(lambda: rules_message.extract_message(body, STAMP))
    blanks = "　 " * 10000 + "x"
    _fast(lambda: rules_message._VITAL_CHANGE_AFTER.match(blanks))
    _fast(lambda: rules_message._VISIT_DATE.search("11/20" + blanks))
    _fast(lambda: rules_message._PLANNED_AFTER.match(blanks))
    _fast(lambda: rules_message._NEXT_CANCELLED.match(blanks))
    _fast(lambda: extract_rx_actions._RX_PLAN_DENIED.match(blanks))
    _fast(lambda: rollup_vitals._VITAL_UNCERTAIN_TAIL.search(blanks))


def test_blank_tolerant_patterns_keep_their_matches():
    changed = rules_message._VITAL_CHANGE_AFTER
    for tail in ("→95", " ％ ⇒ 9", "mmHg から 1", "、その後 90%", "% , 再検で 36.8 ℃", "　その後110/"):
        assert changed.match(tail), tail
    for tail in ("、その後30分", "です", " 、 、その後90%", "度"):
        assert not changed.match(tail), tail
    visit = rules_message._VISIT_DATE
    assert visit.search("2026年11月20日 訪問診療").groups() == ("2026", "11", "20")
    for text in ("11/20（木）訪問", "11月20日 (木) 往診", "11/20木）診察", "11/20　）　訪問", "11/20日訪問"):
        assert visit.search(text).groups() == (None, "11", "20"), text
    for text in ("11/20 未定", "11/20（木木）訪問", "11/20（）（訪問"):
        assert not visit.search(text), text
    planned = rules_message._PLANNED_AFTER
    assert all(planned.match(text) for text in ("予定", "　の 予定", " を いたします", "します"))
    assert not any(planned.match(text) for text in ("でした", "のを予定", " は予定"))
    cancelled = rules_message._NEXT_CANCELLED
    for text in ("　延期", "、10時 の訪問予定でしたが、中止", "（14：30　往診は , キャンセル", "10時30分、未定"):
        assert cancelled.match(text), text
    for text in ("10時に伺います", "10時、 の訪問は中止", "x中止"):
        assert not cancelled.match(text), text
    denied = extract_rx_actions._RX_PLAN_DENIED
    assert all(denied.match(text) for text in ("はありません", " も して いない", "されていません", "なし", " が 無し"))
    assert not any(denied.match(text) for text in ("です", "は あります", "しあり ません"))
    uncertain = rollup_vitals._VITAL_UNCERTAIN_TAIL
    for text in ("ではありません", " は現在 未確認", "　本日 測定していない", "も 不明", "　かもしれません", "現在　の可能性"):
        assert uncertain.search(text), text
    for text in ("です", " は 現在 安定", "現在本日 不明"):
        assert not uncertain.search(text), text

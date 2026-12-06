"""Fully synthetic measurement trend: only dated, same-condition readings line up, and stored series stay put."""
from contextlib import closing

import measurement_trend
import post_summary_tiers
import structured_view
from extract_testkit import _message
from test_measurement_sources import _setup, _save

NOW = 1800000000


def _lab_post(ledger, mid, day, value, *, condition="空腹時", posted=None, name="Cr"):
    body = f"本人は{day}の{condition}採血 {name} {value} mg/dL。"
    _save(ledger, mid, body, {"labs": [{"name": name, "value": value, "unit": "mg/dL", "condition": condition,
          "evidence": body, "subject": "patient", "status": "current"}]},
          posted or f"{day if len(day) == 10 else '2026-10-20'}T09:00:00+09:00")


def _course(ledger):
    _lab_post(ledger, 1, "2026-10-01", "1.0")
    _lab_post(ledger, 2, "2026-10-08", "1.2")
    _lab_post(ledger, 3, "2026-10-15", "1.5")


def _values(series):
    return [(point["day"], point["value"]) for point in series["points"]]


def test_each_post_ends_a_series_of_the_dated_same_condition_readings(tmp_path, monkeypatch):
    with closing(_setup(tmp_path, monkeypatch)) as ledger:
        _course(ledger)
        found = measurement_trend.read(ledger.db, 1, cfg={}, now=NOW)
        assert sorted(found) == [2, 3]
        assert _values(found[3][0]) == [("2026-10-01", "1.0"), ("2026-10-08", "1.2"), ("2026-10-15", "1.5")]
        assert _values(found[2][0]) == [("2026-10-01", "1.0"), ("2026-10-08", "1.2")]
        assert found[3][0]["condition"] == "空腹時" and found[3][0]["unit"] == "mg/dL" and found[3][0]["name"] == "Cr"


def test_a_reading_without_a_full_date_or_with_another_condition_is_not_lined_up(tmp_path, monkeypatch):
    with closing(_setup(tmp_path, monkeypatch)) as ledger:
        _lab_post(ledger, 1, "2026-10-01", "1.0")
        _lab_post(ledger, 2, "10/8", "1.2")                         # no year: the measurement day is not certain
        _lab_post(ledger, 3, "2026-10-10", "1.3", condition="食後")  # another condition is another series
        _lab_post(ledger, 4, "2026-10-15", "1.5")
        found = measurement_trend.read(ledger.db, 1, cfg={}, now=NOW)
        assert sorted(found) == [4]
        assert _values(found[4][0]) == [("2026-10-01", "1.0"), ("2026-10-15", "1.5")]


def test_two_different_values_on_one_day_give_no_series(tmp_path, monkeypatch):
    with closing(_setup(tmp_path, monkeypatch)) as ledger:
        _course(ledger)
        _lab_post(ledger, 4, "2026-10-08", "1.9", posted="2026-10-16T09:00:00+09:00")
        assert measurement_trend.read(ledger.db, 1, cfg={}, now=NOW) == {}


def test_a_post_that_may_correct_another_gives_no_series(tmp_path, monkeypatch):
    with closing(_setup(tmp_path, monkeypatch)) as ledger:
        _course(ledger)
        ledger.save_messages([_message(mid=4, body="先日の検査値は誤りでした。訂正します。")])
        assert measurement_trend.read(ledger.db, 1, cfg={}, now=NOW) == {}


def test_reader_that_cannot_examine_the_patient_gives_no_series(tmp_path, monkeypatch):
    with closing(_setup(tmp_path, monkeypatch)) as ledger:
        _course(ledger)
        assert measurement_trend.read(ledger.db, 1, cfg={"semantic": {"fact_source": "canonical"}}, now=NOW) == {}
        monkeypatch.setattr(measurement_trend.measurement_reader, "_MAX_MESSAGES", 2)
        assert measurement_trend.read(ledger.db, 1, cfg={}, now=NOW) == {}


def test_stored_series_is_read_once_and_dropped_when_a_source_changes(tmp_path, monkeypatch):
    with closing(_setup(tmp_path, monkeypatch)) as ledger:
        _course(ledger)
        reads = []
        read = measurement_trend.read
        monkeypatch.setattr(measurement_trend, "read", lambda *a, **k: reads.append(1) or read(*a, **k))
        with ledger.db:
            measurement_trend.freeze(ledger.db, 1, [1, 2, 3], cfg={}, now=NOW)
            measurement_trend.freeze(ledger.db, 1, [1, 2, 3], cfg={}, now=NOW)
        assert len(reads) == 1
        assert measurement_trend.frozen(ledger.db, 1) == []
        assert _values(measurement_trend.frozen(ledger.db, 3)[0])[-1] == ("2026-10-15", "1.5")
        # a later post never refreshes what an earlier post stored
        _lab_post(ledger, 4, "2026-10-05", "1.1", posted="2026-10-20T09:00:00+09:00")
        with ledger.db:
            measurement_trend.freeze(ledger.db, 1, [1, 2, 3], cfg={}, now=NOW)
        assert len(reads) == 1 and len(measurement_trend.frozen(ledger.db, 3)[0]["points"]) == 3
        # an edited earlier post takes its value off the later posts' series, without a new read
        with ledger.db:
            ledger.db.execute("UPDATE messages SET content_hash=? WHERE message_id=1", ("f" * 64,))
        assert measurement_trend.frozen(ledger.db, 3) == [] and measurement_trend.frozen(ledger.db, 2) == []
        stored = "SELECT content FROM artifacts WHERE kind='measurement_trend_v1' AND message_id=3"
        assert '"1.0"' in ledger.db.execute(stored).fetchone()[0]
        with ledger.db:
            measurement_trend.freeze(ledger.db, 1, [2, 3], cfg={}, now=NOW)
        # the next issue of the card also removes the stored copy of the edited post's value
        assert ledger.db.execute(stored).fetchone()[0] == "[]"
        assert len(reads) == 1


def test_a_new_analysis_result_of_the_post_itself_is_read_again(tmp_path, monkeypatch):
    with closing(_setup(tmp_path, monkeypatch)) as ledger:
        _course(ledger)
        with ledger.db:
            measurement_trend.freeze(ledger.db, 1, [3], cfg={}, now=NOW)
        assert measurement_trend.frozen(ledger.db, 3)
        _lab_post(ledger, 3, "2026-10-15", "1.4")       # the post is analysed again
        assert measurement_trend.frozen(ledger.db, 3) == []
        with ledger.db:
            measurement_trend.freeze(ledger.db, 1, [3], cfg={}, now=NOW)
        assert _values(measurement_trend.frozen(ledger.db, 3)[0])[-1] == ("2026-10-15", "1.4")
        assert ledger.db.execute("SELECT COUNT(*) FROM artifacts WHERE kind=? AND message_id=3",
                                 (measurement_trend.KIND,)).fetchone()[0] == 1


def test_trend_line_draws_dated_values_and_joins_blood_pressure():
    def series(key, values, **extra):
        return {"kind": "vital", "key": key, "name": None, "unit": "mmHg", "condition": "起床時",
                "points": [{"day": day, "value": value, "message_id": at + 1, "content_hash": "a" * 64}
                           for at, (day, value) in enumerate(values)], **extra}

    high = series("sbp", [("2026-11-20", "132"), ("2026-11-27", "128"), ("2026-12-04", "124")])
    low = series("dbp", [("2026-11-20", "80"), ("2026-11-27", "76"), ("2026-12-04", "70")])
    assert post_summary_tiers.trend_lines([high, low]) == [
        "推移 血圧（起床時）█▅▁ 11/20 132/80 → 11/27 128/76 → 12/4 124/70 mmHg"]
    # a pair over different days stays two lines
    apart = series("dbp", [("2026-11-27", "76"), ("2026-12-04", "70")])
    assert [line.split("（")[0] for line in post_summary_tiers.trend_lines([high, apart])] == [
        "推移 収縮期血圧", "推移 拡張期血圧"]
    lab = {"kind": "lab", "key": "creatinine", "name": "Cr", "unit": "mg/dL", "condition": "空腹時",
           "points": [{"day": "2025-12-20", "value": "1.2", "message_id": 1, "content_hash": "a" * 64},
                      {"day": "2026-01-10", "value": "1.2", "message_id": 2, "content_hash": "b" * 64}]}
    assert post_summary_tiers.trend_lines([lab]) == ["推移 Cr（空腹時）▄▄ 2025/12/20 1.2 → 2026/1/10 1.2 mg/dL"]


def test_tiered_summary_closes_the_measurement_zone_with_the_stored_series(tmp_path, monkeypatch):
    with closing(_setup(tmp_path, monkeypatch)) as ledger:
        _course(ledger)
        before = structured_view.structured_lines(ledger.db, 3, tiered=True)
        assert not any("推移" in line for line in before)
        with ledger.db:
            measurement_trend.freeze(ledger.db, 1, [3], cfg={}, now=NOW)
        lines = structured_view.structured_lines(ledger.db, 3, tiered=True)
        # the reading itself keeps the place the summary gives it; the series closes the measurement zone
        assert lines == ["🌡 測定: 推移 Cr（空腹時）▁▄█ 10/1 1.0 → 10/8 1.2 → 10/15 1.5 mg/dL",
                         "❔ 原文で確かめる 1件: Cr 1.5mg/dL(条件:空腹時)"]
        # earlier card layouts keep their wording
        assert structured_view.structured_lines(ledger.db, 3, grouped=True) == \
            [line for line in structured_view.structured_lines(ledger.db, 3, grouped=True) if "推移" not in line]
        zones = structured_view.tiered_summary(ledger.db, 3)[2]
        measured = next(zone for zone in zones if zone.key == "measurements")
        assert measured.items[-1].text.startswith("推移 Cr") and measured.items[-1].rows == ()

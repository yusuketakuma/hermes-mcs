"""自事業所宛ての判定（#519・#520）を1か所の入口として固定する（完全合成）。"""
import re
import sqlite3
from pathlib import Path

import pytest

import addressee
import self_identity
from addressee import (TargetWords, addressed_to_us, mention_hit, own_target_words,
                       target_sql, target_text_matches)
from message_metadata import mentions_own_station, mentions_self
from signal_detector_testkit import led  # noqa: F401  (pytest fixture)

REPO = Path(__file__).resolve().parents[2]
SELF, STAFF, STRANGER = 1001, 1002, 1999

# Each profession key and its words must be classified here when the table
# changes (#520): an owner-reviewed vocabulary, not a guess.
REVIEWED_PROFESSION_TARGET_WORDS = {
    "薬剤師": ("薬剤師", "薬局", "調剤"),
    "看護師": ("看護師", "訪問看護", "ステーション"),
    "医師": ("医師", "先生", "クリニック"),
}

# The former PHARM_TARGET_SQL (a901bdab) — the default must keep its result.
_OLD_PHARM = ("t LIKE '%薬剤師%' OR t LIKE '%薬局%' OR t LIKE '%調剤%'")
_TARGETS = ("薬剤師", "薬局さま", "みどり調剤", "管理薬剤師", "医師", "看護師",
            "訪問看護ステーション", "ケアマネ", "", "不明", None, "薬の確認")


def _meta(mentions):
    return {"mentions": mentions}


def test_profession_table_is_reviewed():
    assert addressee.PROFESSION_TARGET_WORDS == REVIEWED_PROFESSION_TARGET_WORDS
    assert addressee.DEFAULT_PROFESSION in REVIEWED_PROFESSION_TARGET_WORDS


@pytest.mark.parametrize("professions", [
    None, ["薬剤師"], ["管理薬剤師"], ["医療事務"], ["薬剤師", "ケアマネジャー"], []])
def test_pharmacy_profiles_keep_former_target_sql_result(led, professions):  # noqa: F811
    """A pharmacy keeps the former words whatever specialist names its profile lists."""
    if professions is not None:
        with led.db:
            self_identity.record_self_profile(led.db, {
                "sender_id": SELF, "name": "synthetic", "professions": professions,
                "organizations": [], "stations": []})
    words = own_target_words({}, led.db)
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE r(t)")
    db.executemany("INSERT INTO r VALUES (?)", [(t,) for t in _TARGETS])
    pred = target_sql("t", words)
    new = [t for (t,) in db.execute(f"SELECT t FROM r WHERE {pred.sql}", pred.params)]
    old = [t for (t,) in db.execute(f"SELECT t FROM r WHERE {_OLD_PHARM}")]
    assert new == old == ["薬剤師", "薬局さま", "みどり調剤", "管理薬剤師"]
    assert [t for t in _TARGETS if target_text_matches(t, words)] == old


def test_nurse_profession_selects_nurse_words():
    words = own_target_words({"self_professions": ["看護師"]}, None)
    assert words.role_words == ("看護師", "訪問看護", "ステーション")
    assert target_text_matches("訪問看護ステーション", words)
    assert not target_text_matches("薬剤師", words)


def test_target_sql_is_literal_and_case_sensitive():
    """Words never act as LIKE wildcards; SQL and Python agree on case."""
    words = TargetWords(("a_b", "50%", "Dr"), ("x' OR 1=1 --",))
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE r(t)")
    rows = ("axb", "a_b", "500", "50%", "dr", "Dr", "x' OR 1=1 --", "y")
    db.executemany("INSERT INTO r VALUES (?)", [(t,) for t in rows])
    pred = target_sql("t", words)
    assert "a_b" not in pred.sql and "x'" not in pred.sql
    got = [t for (t,) in db.execute(f"SELECT t FROM r WHERE {pred.sql}", pred.params)]
    assert got == ["a_b", "50%", "Dr", "x' OR 1=1 --"]
    assert got == [t for t in rows if target_text_matches(t, words)]


def test_no_target_word_sql_outside_addressee():
    """#520: request-target SQL is built only by addressee.target_sql."""
    pattern = re.compile(r"PHARM_TARGET_SQL|'\$\.to'\)\s+(?:NOT\s+)?(?:LIKE|IN)\b")
    offenders = [str(p.relative_to(REPO)) for p in (REPO / "mcs").rglob("*.py")
                 if p.name != "addressee.py" and pattern.search(p.read_text(encoding="utf-8"))]
    assert offenders == []


def test_mention_fixtures_self_staff_station_other_unfetched():
    """#519: the five synthetic kinds, plus unknown own identities."""
    users, stations = frozenset({SELF, STAFF}), frozenset({5, 6})
    cases = [
        ([{"type": "user", "id": SELF}], True),
        ([{"type": "user", "id": STAFF}], True),
        ([{"type": "station", "id": 6}], True),
        ([{"type": "station", "id": 99}], False),
        (None, None),
    ]
    for mentions, expected in cases:
        assert mention_hit(_meta(mentions), user_ids=users, station_ids=stations) is expected
    station = _meta([{"type": "station", "id": 99}])
    # Own stations unknown: a station mention is undecided, never "another facility".
    assert mention_hit(station, user_ids=users, station_ids=frozenset()) is None
    assert mentions_own_station(station, frozenset()) is None
    # Own users unknown: a user mention is undecided; a station hit still decides.
    user = [{"type": "user", "id": STRANGER}]
    assert mention_hit(_meta(user), user_ids=frozenset(), station_ids=stations) is None
    assert mention_hit(_meta(user + [{"type": "station", "id": 5}]),
                       user_ids=frozenset(), station_ids=stations) is True
    assert mention_hit(_meta([]), user_ids=users, station_ids=frozenset()) is False
    assert mentions_self(_meta(user), None) is None
    assert mentions_self(_meta(user), SELF) is False
    assert mentions_own_station(_meta(user), stations) is False


def test_addressed_to_us_reads_stored_identity(led):  # noqa: F811
    meta = _meta([{"type": "station", "id": 6}])
    kw = {"metadata": meta, "own_user_ids": frozenset()}
    assert addressed_to_us(led.db, 1, self_id=SELF, station_ids=frozenset(), **kw) is None
    assert addressed_to_us(led.db, 1, self_id=SELF, station_ids=frozenset({6}), **kw) is True
    with led.db:
        self_identity.record_self_profile(led.db, {
            "sender_id": SELF, "name": "synthetic", "professions": ["薬剤師"],
            "organizations": [], "stations": [{"id": 5, "name": "試験薬局"}]})
    assert addressed_to_us(led.db, 1, metadata=meta) is False

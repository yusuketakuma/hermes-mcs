"""selectable_pending answers exactly what run_pending's walk would select now (fully synthetic).

Every state is checked against the selection itself, so the probe cannot drift from it:
retry backoff, exhausted retries, live and expired claims of another lane, a closed
upgrade scope, admission, shard and the arrival window. Temp DB only."""
import json
import time

import pytest

import extract_llm as llm
import extract_llm_selection
import inference_dependency_loss
import mcs_util
from extract_testkit import _hash, _ledger, _message
from inference_version import CURRENT_VERSION, VERSION_KEY
from ledger import Ledger

OLD = llm.EXTRACT_VERSION - 1


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(mcs_util, "CONF_PATH", str(tmp_path / "config.json"))
    ledger = _ledger(tmp_path)
    yield ledger
    ledger.close()


def _scope(tmp_path, value):
    (tmp_path / "config.json").write_text(
        json.dumps({"extract": {"upgrade_scope": value}}), encoding="utf-8")


def _artifact(db, version, **meta):
    db.artifact_add(llm.KIND, "{}" if meta.get("error") else '{"summary":"合成の結果"}',
                    project_id=1, message_id=1, model=llm.MODEL,
                    meta={VERSION_KEY: CURRENT_VERSION, "hash": _hash(db, 1),
                          "extract_version": version, **meta})


def _claim(db, *, expired=False):
    db.db.commit()
    row = dict(db.db.execute("SELECT * FROM messages WHERE message_id=1").fetchone())
    row["_source_binding"] = inference_dependency_loss.source_binding(db.db, 1, 1)
    assert llm._claim(db, row) is not None
    if expired:
        db.db.execute("UPDATE fetch_jobs SET next_try=? WHERE kind='extract_claim'", (time.time() - 1,))
        db.db.commit()


def _selected(db, **kwargs) -> bool:
    rows, _fresh = llm._select_pending(db, 100, kwargs.get("admitted_ids"), kwargs.get("shard"), False)
    return bool(rows)


def _probe(db, **kwargs) -> bool:
    answer = extract_llm_selection.selectable_pending(db, **kwargs)
    assert answer is _selected(db, **kwargs)
    return answer


def _post(db):
    db.save_messages([_message(body="完全合成の本文です。" * 10)])


def test_an_empty_ledger_has_nothing_to_select(db):
    assert _probe(db) is False


def test_a_new_post_is_selectable(db):
    _post(db)
    assert _probe(db) is True


@pytest.mark.parametrize("next_try,attempts,expected", [
    (3600, 1, False),   # still waiting out its retry backoff
    (-1, 1, True),      # backoff over: due again
    (-1, 5, False),     # retries exhausted
])
def test_error_rows_follow_backoff_and_retry_budget(db, next_try, attempts, expected):
    _post(db)
    _artifact(db, llm.EXTRACT_VERSION, error=1, attempts=attempts, next_try=time.time() + next_try)
    assert _probe(db) is expected


@pytest.mark.parametrize("expired,expected", [(False, False), (True, True)])
def test_another_lanes_claim_hides_the_post_until_it_expires(db, expired, expected):
    _post(db)
    _claim(db, expired=expired)
    assert _probe(db) is expected


@pytest.mark.parametrize("scope,expected", [("all", True), ("none", False),
                                            ({"project_ids": [1]}, True),
                                            ({"project_ids": [2]}, False)])
def test_a_closed_upgrade_scope_holds_earlier_generation_posts_back(db, tmp_path, scope, expected):
    _post(db)
    _artifact(db, OLD)
    _scope(tmp_path, scope)
    assert _probe(db) is expected


def test_a_closed_scope_still_lets_a_new_post_through(db, tmp_path):
    _post(db)
    _scope(tmp_path, "none")
    assert _probe(db) is True


def test_admission_and_shard_narrow_like_the_selection(db):
    _post(db)
    assert _probe(db, admitted_ids=set()) is False
    assert _probe(db, admitted_ids={1}) is True
    assert _probe(db, admitted_ids={2}) is False
    assert _probe(db, shard=(0, 2)) is False
    assert _probe(db, shard=(1, 2)) is True


def test_the_arrival_window_keeps_only_recently_notified_posts(db):
    _post(db)
    assert extract_llm_selection.selectable_pending(db, notified_since=time.time() - 60) is False
    db.db.execute("UPDATE messages SET notified_at=?", (time.time(),))
    assert extract_llm_selection.selectable_pending(db, notified_since=time.time() - 60) is True


def test_the_probe_registers_the_claim_binding_function_on_a_fresh_connection(db, tmp_path):
    """The claim filter calls a connection-local SQL function: the probe must register it
    itself, even as the first query of a new connection."""
    _post(db)
    _claim(db)
    db.db.execute("UPDATE fetch_jobs SET payload=json_set(payload,'$.binding','stale') "
                  "WHERE kind='extract_claim'")
    db.db.commit()
    fresh = Ledger(str(tmp_path / "ledger.db"))
    try:
        # the claim was taken for another source binding: it no longer covers the post
        assert extract_llm_selection.selectable_pending(fresh) is True
    finally:
        fresh.close()


def test_the_probe_uses_a_single_unordered_existence_query(db, monkeypatch):
    seen = []
    original = extract_llm_selection._selection_sql

    def spy(*args, **kwargs):
        sql = original(*args, **kwargs)
        seen.append((sql, kwargs))
        return sql

    monkeypatch.setattr(extract_llm_selection, "_selection_sql", spy)
    _post(db)
    assert extract_llm_selection.selectable_pending(db) is True
    assert len(seen) == 1
    sql, kwargs = seen[0]
    assert kwargs["existence"] is True
    assert "SELECT 1" in sql
    assert "ORDER BY m.posted_at_ts" not in sql
    assert sql.rstrip().endswith("LIMIT ?")

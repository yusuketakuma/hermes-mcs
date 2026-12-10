"""Synthetic coverage and bounded-work checks for patient context observation."""
import json
import sqlite3
import time

import pytest

import extract_llm
import patient_context_refresh as context
from extract_testkit import _hash, _ledger, _message
import inference_version
from inference_version import CURRENT_VERSION, VERSION_KEY


def _old_counts(db):
    active = db.execute("SELECT COUNT(*) FROM patients WHERE COALESCE(is_archived,0)=0").fetchone()[0]
    rows = db.execute(
        f"SELECT SUM(CASE WHEN ({extract_llm._retry_budget_sql()}) AND COALESCE((SELECT MAX(json_extract(e.meta,'$.next_try')) "
        f"{extract_llm._ERROR_ROWS_SQL}), 0) <= ? AND NOT {extract_llm._FRESH_SQL} THEN 1 ELSE 0 END) "
        "FROM messages m JOIN patients p ON p.project_id=m.project_id "
        f"WHERE COALESCE(p.is_archived,0)=0 AND {extract_llm.pending_pred(db)} GROUP BY m.project_id",
        (time.time(),)).fetchall()
    focus = sum(1 for row in rows if row[0])
    return {"active_patients": active, "extraction_complete": max(0, active - len(rows)),
            "focus_eligible": focus, "focus_targets": min(focus, extract_llm._FOCUS_PATIENTS)}


def _steps(db, fn):
    steps = [0]
    def tick():
        steps[0] += 100
        return 0
    db.set_progress_handler(tick, 100)
    try:
        result = fn(db)
    finally:
        db.set_progress_handler(None, 0)
    return result, steps[0]


def test_counts_preserve_retry_and_message_scope(tmp_path):
    ledger = _ledger(tmp_path)
    db = ledger.db
    db.executemany("INSERT INTO patients(project_id,patient_name,is_archived) VALUES (?,?,?)",
                   [(pid, 'synthetic', pid == 5) for pid in range(1, 6)])
    ledger.save_messages([_message(mid=pid, project_id=pid, body='合成の記録') for pid in range(1, 6)])
    for pid in (1, 2, 5):
        ledger.artifact_add(extract_llm.KIND, '{}', project_id=pid, message_id=pid,
                            meta={'hash': _hash(ledger, pid), 'extract_version': extract_llm.EXTRACT_VERSION - 1})
    ledger.artifact_add(extract_llm.KIND, '{}', project_id=2, message_id=2,
                        meta={VERSION_KEY: CURRENT_VERSION, 'hash': _hash(ledger, 2),
                              'extract_version': extract_llm.EXTRACT_VERSION, 'error': True, 'attempts': 5})
    db.execute("UPDATE messages SET body_state='deleted' WHERE message_id=4")
    before = db.total_changes
    expected = {'active_patients': 4, 'extraction_complete': 1, 'focus_eligible': 1, 'focus_targets': 1}
    assert _old_counts(db) == extract_llm.patient_progress_counts(db) == expected
    assert db.total_changes == before
    ledger.close()


def test_large_pending_corpus_uses_fewer_sql_steps(tmp_path):
    ledger = _ledger(tmp_path)
    db = ledger.db
    db.executemany("INSERT INTO patients(project_id,patient_name) VALUES (?,'synthetic')",
                   [(pid,) for pid in range(1, 21)])
    db.executemany("INSERT INTO messages(message_id,project_id,body_text,body_state,content_hash) VALUES (?,?,?,'full','synthetic')",
                   [(pid * 1000 + i, pid, '合成') for pid in range(1, 21) for i in range(200)])
    old, old_steps = _steps(db, _old_counts)
    new, new_steps = _steps(db, extract_llm.patient_progress_counts)
    assert new == old == {'active_patients': 20, 'extraction_complete': 0, 'focus_eligible': 0, 'focus_targets': 0}
    assert new_steps < old_steps, (old_steps, new_steps)
    print(f'SQL VM steps: old={old_steps}, new={new_steps}')
    ledger.close()


# The fresh probe as it read when focus first excluded released holds; frozen
# so the control keeps that release's plan.
_RELEASED_HOLD_FRESH = ("NOT EXISTS (SELECT 1 FROM artifacts x WHERE x.kind='" + extract_llm.KIND
                        + "' AND x.message_id=m.message_id AND (x.project_id IS NULL OR x.project_id=m.project_id))")


def _released_hold_counts(db):
    """patient_progress_counts as it read when focus first excluded released holds."""
    active = db.execute("SELECT COUNT(*) FROM patients WHERE COALESCE(is_archived,0)=0").fetchone()[0]
    pending = extract_llm.pending_pred(db)
    remaining, focus = db.execute(
        f"SELECT COUNT(*), COALESCE(SUM(EXISTS(SELECT 1 FROM messages m WHERE m.project_id=p.project_id "
        f"AND {pending} AND ({extract_llm._retry_budget_sql()}) AND COALESCE((SELECT MAX(json_extract(e.meta,'$.next_try')) "
        f"{extract_llm._ERROR_ROWS_SQL}), 0) <= ? AND NOT {_RELEASED_HOLD_FRESH} "
        f"AND NOT {extract_llm._rehold_sql()})), 0) "
        "FROM patients p WHERE COALESCE(p.is_archived,0)=0 "
        f"AND EXISTS(SELECT 1 FROM messages m WHERE m.project_id=p.project_id AND {pending})",
        (time.time(),)).fetchone()
    return {"active_patients": active, "extraction_complete": max(0, active - remaining),
            "focus_eligible": focus, "focus_targets": min(focus, extract_llm._FOCUS_PATIENTS)}


def _shaped_ledger(path, shape, per):
    """20 patients x ``per`` posts in one ledger shape, plus one focus patient
    (an earlier-generation row) and one patient with every post extracted."""
    path.mkdir()
    ledger = _ledger(path)
    db = ledger.db
    current = {VERSION_KEY: CURRENT_VERSION, 'extract_version': extract_llm.EXTRACT_VERSION}
    earlier = {VERSION_KEY: CURRENT_VERSION, 'extract_version': extract_llm.EXTRACT_VERSION - 1}
    posts = [(pid, pid * 1000 + i) for pid in range(1, 21) for i in range(per)]
    with db:
        db.executemany("INSERT INTO patients(project_id,patient_name) VALUES (?,'synthetic')",
                       [(pid,) for pid in range(1, 23)])
        db.executemany("INSERT INTO messages(message_id,project_id,body_text,body_state,content_hash) "
                       "VALUES (?,?,'合成','full',?)",
                       [(mid, pid, f'h{mid}') for pid, mid in posts + [(21, 21000), (22, 22000)]])
        ledger.artifact_add_tx(extract_llm.KIND, '{}', project_id=21, message_id=21000,
                               meta={**earlier, 'hash': 'h21000'})
        ledger.artifact_add_tx(extract_llm.KIND, '{}', project_id=22, message_id=22000,
                               meta={**current, 'hash': 'h22000'})
        for pid, mid in posts:
            last = mid == pid * 1000 + per - 1
            if shape == 'new' or (shape == 'mature' and last):
                continue
            if shape == 'released':
                prior = ledger.artifact_add_tx(extract_llm.KIND, '{}', project_id=pid, message_id=mid,
                                               meta={**earlier, 'hash': f'h{mid}'})
                ledger.artifact_add_tx(extract_llm.UPGRADE_KIND, json.dumps({
                    'state': 'held_prior', 'reason': 'protected_loss', 'hash': f'h{mid}',
                    'prior_artifact_id': prior, 'target_version': extract_llm.EXTRACT_VERSION,
                    'contract': 'older-code'}), project_id=pid, message_id=mid,
                    meta={VERSION_KEY: CURRENT_VERSION})
            else:
                ledger.artifact_add_tx(extract_llm.KIND, '{}', project_id=pid, message_id=mid,
                                       meta={**current, 'hash': f'h{mid}'})
    return ledger


@pytest.mark.parametrize('shape', ['new', 'released', 'mature'])
def test_focus_count_stays_linear_on_every_ledger_shape(tmp_path, shape):
    """Every post new, every post an update-released hold, or a mature ledger
    whose patients each have one new post: the counts stay exact and the cost
    grows with the posts, never with posts x extractions.

    The fresh probe's OR over project_id kept the planner on a kind-only index
    prefix, so each probe walked every extraction: on the mature shape a count
    that tested freshness first cost 42 M steps against 2.4 M at 4,000 posts
    (1,011 M at 20,000), and the released-hold shape was quadratic even with
    the old term order."""
    expected = {'active_patients': 22, 'extraction_complete': 1, 'focus_eligible': 1, 'focus_targets': 1}
    measured = {}
    for per in (50, 200):
        ledger = _shaped_ledger(tmp_path / str(per), shape, per)
        extract_llm.patient_progress_counts(ledger.db)  # one-time setup is not the count's cost
        counts, steps = _steps(ledger.db, extract_llm.patient_progress_counts)
        assert counts == expected
        if per == 50 or shape == 'mature':
            control, control_steps = _steps(ledger.db, _released_hold_counts)
            assert control == expected
            if shape == 'mature':
                assert steps <= control_steps, (per, control_steps, steps)
        measured[per] = steps
        ledger.close()
    # 4x the posts: linear growth is about 4x, a walk of every extraction per row 16x.
    assert measured[200] < 6 * measured[50], measured


def test_lane_counts_exclude_archived_and_count_invalid_current_json(tmp_path):
    ledger = _ledger(tmp_path)
    db = ledger.db
    db.executemany("INSERT INTO patients(project_id,patient_name,is_archived) VALUES (?,'synthetic',?)", [(1, 0), (2, 1)])
    meta = {VERSION_KEY: CURRENT_VERSION, 'published': True}
    for pid in (1, 2):
        ledger.artifact_add(context.PROGRESS, json.dumps({'failure': 'patient_context_length_stop'}), project_id=pid, meta=meta)
        ledger.artifact_add(context.SCAN, json.dumps({'complete': True, 'split': 1, 'repairs': 1}), project_id=pid,
                            meta={**meta, 'source_key': 1})
        ledger.artifact_add(context.KIND, '{}', project_id=pid, meta=meta)
    expected = context.lane_metrics(db)
    assert expected['published'] == 1 and expected['invalid_rows'] == 0
    assert expected['lanes']['A']['length_stop'] == 1
    assert expected['lanes']['B']['split'] == expected['lanes']['B']['repair'] == 1
    assert expected['quality'] == {'none': 1, 'pending': 0, 'deferred': 0, 'held': 0,
                                   'failed': 0, 'unavailable': 0, 'unknown': 0,
                                   'budget': 0, 'disabled': 0, 'other': 0}
    # Malformed latest rows of other sources (and an archived patient's) are counted, never raised.
    for key, content in ((2, '{'), (3, '[1]'), (4, '"synthetic"')):
        ledger.artifact_add(context.SCAN, content, project_id=1, meta={**meta, 'source_key': key})
    ledger.artifact_add(context.SCAN, '{', project_id=2, meta={**meta, 'source_key': 2})
    result = context.lane_metrics(db)
    assert result['invalid_rows'] == 3
    assert {k: result[k] for k in ('lanes', 'published', 'quality')} == {
        k: expected[k] for k in ('lanes', 'published', 'quality')}
    # A malformed newer row of the same source supersedes the valid one: invalid, not quality none.
    ledger.artifact_add(context.SCAN, '[]', project_id=1, meta={**meta, 'source_key': 1})
    result = context.lane_metrics(db)
    assert result['invalid_rows'] == 4
    assert result['lanes']['B']['split'] == result['lanes']['B']['repair'] == 0
    assert sum(result['quality'].values()) == 0
    assert result['lanes']['A'] == expected['lanes']['A']
    ledger.close()


def test_lane_quality_counts_group_scan_states_and_supersede(tmp_path):
    ledger = _ledger(tmp_path)
    db = ledger.db
    db.executemany("INSERT INTO patients(project_id,patient_name,is_archived) VALUES (?,'synthetic',?)",
                   [(1, 0), (2, 1), (3, 0)])
    meta = {VERSION_KEY: CURRENT_VERSION}
    # pid1: held→deferred の置き換えで最新のみ deferred に集計、suffix は state へ畳む
    ledger.artifact_add(context.SCAN, json.dumps({'complete': True, 'quality_state': 'held'}),
                        project_id=1, meta={**meta, 'source_key': 's1'})
    ledger.artifact_add(context.SCAN, json.dumps({'complete': True, 'quality_state': 'deferred'}),
                        project_id=1, meta={**meta, 'source_key': 's1'})
    ledger.artifact_add(context.SCAN, json.dumps({'complete': True,
                        'quality_state': 'unavailable:patient_summary_quality_source_changed'}),
                        project_id=1, meta={**meta, 'source_key': 's2'})
    # pid2 は archived で除外、pid3 は quality_state なしで none
    ledger.artifact_add(context.SCAN, json.dumps({'complete': True, 'quality_state': 'failed'}),
                        project_id=2, meta={**meta, 'source_key': 's1'})
    ledger.artifact_add(context.SCAN, json.dumps({'complete': True}),
                        project_id=3, meta={**meta, 'source_key': 's1'})
    result = context.lane_metrics(db)
    assert result['quality']['deferred'] == 1
    assert result['quality']['unavailable'] == 1
    assert result['quality']['none'] == 1
    assert result['quality']['held'] == result['quality']['failed'] == 0
    assert sum(v for k, v in result['quality'].items() if k != 'other') == 3
    ledger.close()


def test_health_patient_context_records_invalid_rows_and_recomputes_old_cache(tmp_path, monkeypatch):
    import health_report
    ledger = _ledger(tmp_path)
    db = ledger.db
    db.execute("INSERT INTO patients(project_id,patient_name) VALUES (1,'synthetic')")
    meta = {VERSION_KEY: CURRENT_VERSION}
    ledger.artifact_add(context.SCAN, '{', project_id=1, meta={**meta, 'source_key': 1})
    now = time.time()
    # A cached reading from before invalid_rows existed is recomputed, not reused.
    old = {'status': 'recorded', 'observed_at': now, 'source': 'synthetic',
           'extract_version': extract_llm.EXTRACT_VERSION, 'published': 0, 'active_patients': 1,
           'extraction_complete': 0, 'focus_eligible': 0, 'focus_targets': 0}
    monkeypatch.setattr(health_report, 'prev_health', lambda: {'patient_context': old})
    result = health_report.patient_context_health(db, None, now, 'synthetic')
    assert result['status'] == 'recorded' and result['invalid_rows'] == 1
    ledger.close()


def test_latest_scan_lookup_skips_other_kind_rows(tmp_path):
    """A latest-row check reads only the patient's same-kind artifacts.

    A correlated NOT EXISTS walked every newer artifact of the patient
    regardless of kind, so the bounded health read of a busy patient timed out
    (observation_limit) while identical counts were still correct.
    """
    import patient_context_status
    ledger = _ledger(tmp_path)
    db = ledger.db
    db.execute("INSERT INTO patients(project_id,patient_name) VALUES (1,'synthetic')")
    meta = {VERSION_KEY: CURRENT_VERSION}
    ledger.artifact_add(context.SCAN, json.dumps({'complete': True, 'quality_state': 'deferred'}),
                        project_id=1, meta={**meta, 'source_key': 's1'})
    # Newer artifacts of other kinds must not be visited by the latest check.
    for _ in range(1500):
        ledger.artifact_add('synthetic_unrelated', '{}', project_id=1)
    explain = ("EXPLAIN QUERY PLAN SELECT COUNT(*) FROM artifacts a WHERE a.kind=? AND "
               + patient_context_status.latest_current_pred())
    plan = db.execute(explain, (context.SCAN,) * explain.count('?')).fetchall()
    # The old per-candidate NOT EXISTS is a correlated subquery on any plan;
    # the grouped maximum is one uncorrelated list pass.
    assert any('LIST SUBQUERY' in row[3] for row in plan)
    assert not any('CORRELATED' in row[3] for row in plan)
    result, steps = _steps(db, context.lane_metrics)
    assert result['lanes']['C'] == {'length_stop': 0, 'unsupported': 0, 'other_failure': 0,
                                    'split': 0, 'repair': 0}
    assert result['quality']['deferred'] == 1
    assert steps < 800, steps   # one grouped pass; the rescan plan visited every newer artifact
    ledger.close()


def test_latest_scan_lookup_stays_linear_with_same_kind_history(tmp_path):
    """The latest-row check is one grouped pass, not a per-candidate rescan.

    Hinting the correlated NOT EXISTS at the same-kind index walks every
    same-kind row per candidate instead (~25x more VM steps when 600 rows
    cycle five source keys). The grouped maximum reads the active patients'
    same-kind rows once, keeping the bounded health read inside its budget in
    both regimes. Counts are identical either way.
    """
    import patient_context_status
    ledger = _ledger(tmp_path)
    db = ledger.db
    db.execute("INSERT INTO patients(project_id,patient_name) VALUES (1,'synthetic')")
    db.executemany(
        "INSERT INTO messages(message_id,project_id,body_text,body_state,content_hash) "
        "VALUES (?,1,'合成','full','h')", [(mid,) for mid in range(1, 602)])
    meta = {VERSION_KEY: CURRENT_VERSION}
    # Same-kind history cycling five source keys: only the newest of each counts.
    for i in range(600):
        state = 'deferred' if i % 5 == 4 else 'held'
        ledger.artifact_add(context.SCAN, json.dumps({'complete': True, 'quality_state': state}),
                            project_id=1, message_id=i + 1,
                            meta={**meta, 'source_key': 'k%d' % (i % 5)})
    # A different message can still share a source key and supersede its group.
    ledger.artifact_add(context.SCAN, json.dumps({'complete': True, 'quality_state': 'failed'}),
                        project_id=1, message_id=601, meta={**meta, 'source_key': 'k0'})
    # Rows without a source key form one group; its newest row wins.
    ledger.artifact_add(context.SCAN, json.dumps({'complete': True, 'quality_state': 'unavailable'}),
                        project_id=1, meta=dict(meta))
    ledger.artifact_add(context.SCAN, json.dumps({'complete': True, 'quality_state': 'pending'}),
                        project_id=1, meta=dict(meta))
    # Newer artifacts of other kinds must not be visited at all.
    for _ in range(1500):
        ledger.artifact_add('synthetic_unrelated', '{}', project_id=1)
    explain = ("EXPLAIN QUERY PLAN SELECT COUNT(*) FROM artifacts a WHERE a.kind=? AND "
               + patient_context_status.latest_current_pred())
    plan = db.execute(explain, (context.SCAN,) * explain.count('?')).fetchall()
    assert any('LIST SUBQUERY' in row[3] for row in plan)
    assert not any('CORRELATED' in row[3] for row in plan)
    result, steps = _steps(db, context.lane_metrics)
    assert result['quality'] == {'none': 0, 'pending': 1, 'deferred': 1, 'held': 3,
                                 'failed': 1, 'unavailable': 0, 'unknown': 0,
                                 'budget': 0, 'disabled': 0, 'other': 0}
    # ~97k for one grouped pass; the correlated rescan was 205k on this corpus
    # and ~3.49M under the same-kind index hint codex1 measured.
    assert steps < 150000, steps
    ledger.close()


def test_doctor_states_warn_on_the_rows_lane_metrics_counts_invalid(tmp_path):
    """health.json's invalid_rows and doctor's states.invalid_rows see the same latest rows."""
    import patient_context_status
    ledger = _ledger(tmp_path)
    db = ledger.db
    db.execute("INSERT INTO patients(project_id,patient_name) VALUES (1,'synthetic')")
    meta = {VERSION_KEY: CURRENT_VERSION}
    ledger.artifact_add(context.PROGRESS, '[1]', project_id=1, meta=meta)
    for key, content in ((1, '{'), (2, '"synthetic"')):
        ledger.artifact_add(context.SCAN, content, project_id=1, meta={**meta, 'source_key': key})
    assert context.lane_metrics(db)['invalid_rows'] == 3
    states = patient_context_status.sanitize(patient_context_status.state_counts(db))
    assert states['invalid_rows'] == 3 and patient_context_status.has_problem(states)
    ledger.close()


_CARRIED_COUNTS = {'published': 2, 'active_patients': 3, 'extraction_complete': 1,
                   'focus_eligible': 1, 'focus_targets': 1, 'invalid_rows': 0}


def _context_health(monkeypatch, previous, now, *, fail=None, cfg=None):
    """Run patient_context_health against ``previous`` with a refresh that fails as ``fail``."""
    import health_report
    reads = []

    def read(db, fn, seconds=None, **kwargs):
        reads.append(seconds)
        if fail is not None:
            raise fail
        return {'lanes': {}, 'quality': {}, **_CARRIED_COUNTS, 'published': 9}
    monkeypatch.setattr(health_report, 'prev_health', lambda: {'patient_context': previous})
    monkeypatch.setattr(health_report, 'bounded_health_read', read)
    return health_report.patient_context_health(None, cfg, now, 'synthetic', seconds=30), reads


def _recorded(observed_at, **extra):
    return {**_CARRIED_COUNTS, 'lanes': {}, 'quality': {}, 'publication': True, 'status': 'recorded',
            'observed_at': observed_at, 'source': 'synthetic',
            'extract_version': extract_llm.EXTRACT_VERSION, **extra}


@pytest.mark.parametrize('fail,reason', [(RuntimeError('observation_limit'), 'observation_limit'),
                                         (sqlite3.DatabaseError('synthetic'), 'observation_unavailable')])
def test_failed_refresh_carries_the_last_recorded_counts_as_stale(monkeypatch, fail, reason):
    import health_report
    now = 100_000.0
    observed = now - health_report.COVERAGE_COUNT_S - 5
    cfg = {'extract': {'patient_context': {'publication': False}}}
    result, reads = _context_health(monkeypatch, _recorded(observed), now, fail=fail, cfg=cfg)
    assert reads == [health_report.PATIENT_CONTEXT_S]       # the refresh was attempted within its bound
    assert result['status'] == 'stale_measurement' and result['reason'] == reason
    assert result['observed_at'] == observed and result['age_s'] == round(now - observed, 1)
    assert {k: result[k] for k in _CARRIED_COUNTS} == _CARRIED_COUNTS
    assert result['publication'] is False                   # current config, not the old block


def test_carried_counts_carry_again_with_the_original_time_and_still_retry(monkeypatch):
    import health_report
    now = 100_000.0
    observed = now - 2 * health_report.COVERAGE_COUNT_S
    carried = _recorded(observed, status='stale_measurement', reason='observation_limit', age_s=1.0)
    result, reads = _context_health(monkeypatch, carried, now, fail=RuntimeError('observation_limit'))
    assert len(reads) == 1 and result['status'] == 'stale_measurement'
    assert result['observed_at'] == observed and result['age_s'] == round(now - observed, 1)
    assert result['publication'] is None                    # unchecked config is unknown publication
    # a recent carried value is never reused as fresh: the refresh runs and replaces it
    recent = _recorded(now - 10, status='stale_measurement', reason='observation_limit', age_s=10.0)
    result, reads = _context_health(monkeypatch, recent, now)
    assert len(reads) == 1 and result['status'] == 'recorded' and result['observed_at'] == now
    assert result['published'] == 9


@pytest.mark.parametrize('previous', [
    'too_old', 'other_ledger', 'other_generation', 'unknown', 'missing_count'])
def test_unusable_previous_counts_stay_unknown(monkeypatch, previous):
    import health_report
    now = 100_000.0
    block = {'too_old': _recorded(now - health_report.PATIENT_CONTEXT_CARRY_S - 1),
             'other_ledger': _recorded(now - 4000, source='other'),
             'other_generation': _recorded(now - 4000, extract_version=extract_llm.EXTRACT_VERSION - 1),
             'unknown': {'status': 'unknown', 'observed_at': now - 600, 'reason': 'observation_limit',
                         'publication': True},
             'missing_count': {k: v for k, v in _recorded(now - 4000).items() if k != 'invalid_rows'}}[previous]
    result, _ = _context_health(monkeypatch, block, now, fail=RuntimeError('observation_limit'))
    assert result == {'status': 'unknown', 'observed_at': now, 'reason': 'observation_limit',
                      'publication': None}


def _reference_pending_pred(db):
    """pending_pred as composed before the observation-cost fix: the exact-version
    test on top of full source validity (canonical version syntax and object
    gates), and the exact thin fact count instead of the capped one."""
    import extract_llm_qc
    import extraction_predicates

    def reference_current(art="a", msg="m", *, content=True, error_check=True,
                          inference_target=CURRENT_VERSION):
        newer = extraction_predicates._newer_marked_extract(art, msg, inference_target)
        return (extraction_predicates.source_extract_pred(art, msg, content=content, error_check=error_check)
                + " AND " + inference_version.current_meta_pred(f"{art}.meta", target=inference_target)
                + f" AND ({art}.kind!='extract_llm' OR NOT EXISTS ({newer}))")

    original = extract_llm_qc.current_extract_pred
    extract_llm_qc.current_extract_pred = reference_current
    try:
        pred = extract_llm_qc.pending_pred(db)
    finally:
        extract_llm_qc.current_extract_pred = original
    return pred.replace("mcs_thin_fact_count(t.content, 2)", "mcs_thin_fact_count(t.content)")


def _counts_for_pending(db, pending):
    """patient_progress_counts with the pending predicate substituted by the caller."""
    active = db.execute("SELECT COUNT(*) FROM patients WHERE COALESCE(is_archived,0)=0").fetchone()[0]
    remaining, focus = db.execute(
        f"SELECT COUNT(*), COALESCE(SUM(EXISTS(SELECT 1 FROM messages m WHERE m.project_id=p.project_id "
        f"AND {pending} AND NOT {extract_llm._FRESH_SQL} AND NOT {extract_llm._rehold_sql()} AND ({extract_llm._retry_budget_sql()}) "
        f"AND COALESCE((SELECT MAX(json_extract(e.meta,'$.next_try')) {extract_llm._ERROR_ROWS_SQL}), 0) <= ?)), 0) "
        "FROM patients p WHERE COALESCE(p.is_archived,0)=0 "
        f"AND EXISTS(SELECT 1 FROM messages m WHERE m.project_id=p.project_id AND {pending})",
        (time.time(),)).fetchone()
    return {"active_patients": active, "extraction_complete": max(0, active - remaining),
            "focus_eligible": focus, "focus_targets": min(focus, extract_llm._FOCUS_PATIENTS)}


def _seed_mixed_extraction_corpus(db, patients, per, *, long_body):
    """A mature synthetic ledger: every patient has many long posts whose current
    extraction must be re-evaluated for thinness, plus a spread of edge shapes
    (malformed meta/content, legacy versions, settled retries, deleted bodies)."""
    current = {VERSION_KEY: CURRENT_VERSION, 'extract_version': extract_llm.EXTRACT_VERSION}
    rich = json.dumps({'meds': [{'name': '合成薬A', 'action': 'continue'},
                                {'name': '合成薬B', 'action': 'continue'}],
                       'symptoms': [{'text': '咳', 'status': 'ongoing'}]},
                      ensure_ascii=False, separators=(',', ':'))
    thin = json.dumps({'urgency': 'routine'}, separators=(',', ':'))
    body = ('合成の経過観察の本文です。' * (40 if long_body else 1))
    now = time.time()
    messages, artifacts = [], []
    for pid in range(1, patients + 1):
        for i in range(per):
            mid = pid * 100000 + i
            messages.append((mid, pid, body, 'full', f'h{mid}'))
            content, meta = rich, {**current, 'hash': f'h{mid}'}
            if i % 97 == 3:
                content = thin  # thin current rows: pending for their one retry
            elif i % 89 == 5:
                meta = {**current, 'hash': f'h{mid}', 'thin_retried': True}   # settled, never re-pends
            elif i % 83 == 7:
                meta = {'hash': f'h{mid}', 'extract_version': extract_llm.EXTRACT_VERSION}  # no public version key
            elif i % 79 == 11:
                meta = {**current, 'hash': f'h{mid}', 'invalidated': 1}
            elif i % 73 == 13:
                meta = 'not json'
            elif i % 71 == 17:
                meta = json.dumps([])  # valid JSON, wrong shape
            elif i % 67 == 19:
                meta = {**current, 'hash': 'wrong'}
            elif i % 61 == 23:
                meta = {**current, 'hash': f'h{mid}', 'extract_version': extract_llm.EXTRACT_VERSION - 1}
            elif i % 59 == 29:
                content = '{broken'
            artifacts.append((extract_llm.KIND, pid, mid, content,
                              json.dumps(meta, separators=(',', ':')) if isinstance(meta, dict) else meta, now))
    # A patient whose posts are all extracted must count as complete; a deleted
    # body and an archived patient must not count anywhere.
    complete_pid, deleted_pid, archived_pid = patients + 1, patients + 2, patients + 3
    messages.append((complete_pid * 100000, complete_pid, body, 'full', f'h{complete_pid}'))
    artifacts.append((extract_llm.KIND, complete_pid, complete_pid * 100000, rich,
                      json.dumps({**current, 'hash': f'h{complete_pid}'}, separators=(',', ':')), now))
    messages.append((deleted_pid * 100000, deleted_pid, body, 'deleted', f'h{deleted_pid}'))
    messages.append((archived_pid * 100000, archived_pid, body, 'full', f'h{archived_pid}'))
    with db:
        db.executemany("INSERT INTO patients(project_id,patient_name,is_archived) VALUES (?,'synthetic',?)",
                       [(pid, int(pid == archived_pid)) for pid in range(1, archived_pid + 1)])
        db.executemany("INSERT INTO messages(message_id,project_id,body_text,body_state,content_hash) VALUES (?,?,?,?,?)",
                       messages)
        db.executemany("INSERT INTO artifacts(kind,project_id,message_id,content,meta,created_at) VALUES (?,?,?,?,?,?)",
                       artifacts)


@pytest.mark.parametrize('long_body', [False, True])
def test_large_extraction_corpus_counts_match_reference_within_observation_limit(tmp_path, long_body):
    """Pre/post outputs agree on a mature mixed corpus, and the count stays well
    inside the observation bound that the tick enforces.

    The reference is the pre-fix predicate composition: full canonical-version
    validity under the exact-version test, exact thin fact counts. Long bodies
    force the thin decision on every current row — the production hot path."""
    import health_report
    (tmp_path / 'db').mkdir()
    ledger = _ledger(tmp_path / 'db')
    db = ledger.db
    _seed_mixed_extraction_corpus(db, patients=25, per=400, long_body=long_body)
    reference = _counts_for_pending(db, _reference_pending_pred(db))
    start = time.monotonic()
    counts, new_steps = _steps(db, extract_llm.patient_progress_counts)
    elapsed = time.monotonic() - start
    assert counts == reference
    _, reference_steps = _steps(db, lambda d: _counts_for_pending(d, _reference_pending_pred(d)))
    assert new_steps < reference_steps, (reference_steps, new_steps)
    assert elapsed < health_report.PATIENT_CONTEXT_S / 2, elapsed
    ledger.close()


def test_thin_capped_count_matches_exact_below_threshold(tmp_path):
    """The two-argument capped count is exact below the thinness threshold."""
    ledger = _ledger(tmp_path)
    db = ledger.db
    extract_llm._register_thin_fact_count(db)
    documents = [
        {'meds': [{'name': 'a'}, {'name': 'b'}, {'name': 'c'}]},
        {'meds': [{'name': 'a'}, {'name': 'a'}]},
        {'meds': [{'name': 'a'}], 'symptoms': [{'text': 'x'}]},
        {'symptoms': [{'text': 'x'}]},
        {'vitals': {'bt': 37.0}, 'reply': {'kind': 'ack'}},
        {'event_records': [{'kind': 'visit', 'span': [0, 2]}, {'span': [10, 12], 'kind': 'visit'}]},
        {'summary': 'だけ'},
        {'labs': [{'name': 't', 'subject': 'patient'}], 'allergies': [{'allergen': 'a'}]},
        {},
    ]
    for document in documents:
        raw = json.dumps(document, ensure_ascii=False)
        exact = db.execute('SELECT mcs_thin_fact_count(?)', (raw,)).fetchone()[0]
        capped = db.execute('SELECT mcs_thin_fact_count(?,2)', (raw,)).fetchone()[0]
        assert capped == min(exact, 2)
        assert (capped < 2) == (exact < 2)
    ledger.close()

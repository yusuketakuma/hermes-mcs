"""A scanned source reaches the overview before its audit; the audit result follows it."""
import json

import pytest

import patient_context_quality_controller
import patient_context_quality_identity
import patient_context_refresh_readiness as readiness
import patient_context_refresh_state as state
import patient_context_refresh_sources as sources
import patient_context_schedule
import semantic_policy
from anthropic_context_testkit import CFG, _REPAIR_BED, cloud, drain, runtime, source_repair, step
from test_patient_context_refresh import document, seed
from test_patient_context_refresh import step as base_step

__all__ = ['runtime', 'cloud', 'source_repair']


@pytest.fixture
def overview_before_audit(monkeypatch):
    rotate = patient_context_schedule.lane_rotation

    def rotation(best, bookmark):
        if 'A' in best and 'C' in best:
            best = {lane: unit for lane, unit in best.items() if lane != 'C'}
        return rotate(best, bookmark)

    monkeypatch.setattr(patient_context_schedule, 'lane_rotation', rotation)


def _publish_before_audit(runtime):
    led, _, _ = runtime
    for _ in range(12):
        step(runtime)
        if readiness.context_view_input(led.db, 1, cfg=CFG) is not None:
            break
    assert readiness.context_view_input(led.db, 1, cfg=CFG) is not None
    scan = document(led, state.SCAN)
    assert scan and scan['complete'] and not scan.get('audited')
    return led


def test_scanned_source_is_shown_before_its_audit_and_a_pass_keeps_the_overview(
        runtime, cloud, overview_before_audit):
    seed(runtime[0], body='本人の生活環境: 完全合成の居住記録。')
    led = _publish_before_audit(runtime)
    proof = readiness.inference_coverage(led.db, 1, CFG)
    assert proof['status'] == 'audit_pending' and not proof['complete']
    assert proof['publication_eligible'] is True
    overviews = [row['artifact_id'] for row in led.artifacts(state.KIND, project_id=1)]
    shown = readiness.context_view_input(led.db, 1, cfg=CFG)
    drain(runtime)
    assert document(led, state.SCAN)['audited']
    # The audit passed without changing a fact: no new overview, and the same one stays shown.
    assert [row['artifact_id'] for row in led.artifacts(state.KIND, project_id=1)] == overviews
    assert readiness.context_view_input(led.db, 1, cfg=CFG) == shown
    assert readiness.inference_coverage(led.db, 1, CFG)['complete']


@pytest.mark.parametrize('outcome', ['held', 'failed'])
def test_audit_that_refuses_the_source_takes_it_out_of_the_overview(
        runtime, cloud, overview_before_audit, monkeypatch, outcome):
    seed(runtime[0], body='本人の生活環境: 完全合成の居住記録。')
    led = _publish_before_audit(runtime)
    original = patient_context_quality_controller._quality_step

    def refuse(*args, **kwargs):
        if kwargs.get('source') is not None:
            return outcome, None
        return original(*args, **kwargs)

    monkeypatch.setattr(patient_context_quality_controller, '_quality_step', refuse)
    for _ in range(4):
        step(runtime)
        if readiness.context_view_input(led.db, 1, cfg=CFG) is None:
            break
    assert readiness.context_view_input(led.db, 1, cfg=CFG) is None
    assert not readiness.inference_coverage(led.db, 1, CFG)['complete']


def test_saved_source_rejection_hides_overview_until_repair_is_adopted(
        runtime, source_repair, overview_before_audit, monkeypatch):
    led = _publish_before_audit(runtime)
    _, clock, _ = runtime
    failure_kind = state._quality_kind(state.QUALITY_FAIL, {"purpose": "source"})
    for _ in range(8):
        step(runtime)
        if led.artifacts(failure_kind, project_id=1):
            break
    assert led.artifacts(failure_kind, project_id=1)
    assert not source_repair["sent"]

    def scan_state():
        snapshot = sources._snapshot(led.db, 1, CFG, hydrate=False)
        scans = sources._current_scans(led.db, 1, snapshot["sources"], snapshot["route"], cfg=CFG)
        return snapshot["sources"], scans

    scoped_sources, scans = scan_state()
    _, overview_meta = state._latest(led.db, state.KIND, 1)
    assert scans[1]["complete"] and scans[1]["quality_state"] == "pending"
    assert not sources._scan_usable(scans[1])
    assert sources._scan_facts_sig(scoped_sources, scans) != overview_meta["scan_facts_sig"]
    assert readiness.context_view_input(led.db, 1, cfg=CFG) is None

    with monkeypatch.context() as unavailable:
        def cannot_bind(*args, **kwargs):
            raise ValueError("patient_source_quality_scope")

        unavailable.setattr(sources, "_source_quality_capture", cannot_bind)
        scoped_sources, scans = scan_state()
        assert not sources._scan_usable(scans[1])
        assert sources._scan_facts_sig(scoped_sources, scans) != overview_meta["scan_facts_sig"]
        snapshot = sources._snapshot(led.db, 1, CFG)
        assert sources._all_facts(led.db, 1, snapshot, "synthetic", cfg=CFG) == ([], 0)
        assert readiness.context_view_input(led.db, 1, cfg=CFG) is None

    with monkeypatch.context() as blocked:
        blocked.setattr(patient_context_quality_controller, "_source_quality_repair_step",
                        lambda *args, **kwargs: ("deferred", None))
        assert step(runtime)["reason"] == "source_quality_deferred"
        assert not sources._scan_usable(scan_state()[1][1])
        assert readiness.context_view_input(led.db, 1, cfg=CFG) is None

    clock.wall += 3 * 3600 + 61
    drain(runtime)
    assert source_repair["sent"]
    repaired = scan_state()[1][1]
    assert repaired["accepted_candidate_ref"] and sources._scan_usable(repaired)
    overview = readiness.context_view_input(led.db, 1, cfg=CFG)
    assert overview is not None and _REPAIR_BED in {fact["text"] for fact in overview["facts"]}


def test_saved_source_failure_checks_each_unaudited_source_of_the_patient(
        runtime, source_repair, overview_before_audit, monkeypatch):
    led = _publish_before_audit(runtime)
    failure_kind = state._quality_kind(state.QUALITY_FAIL, {"purpose": "source"})
    for _ in range(8):
        step(runtime)
        if led.artifacts(failure_kind, project_id=1):
            break
    assert led.artifacts(failure_kind, project_id=1)

    def scans():
        snapshot = sources._snapshot(led.db, 1, CFG, hydrate=False)
        return sources._current_scans(led.db, 1, snapshot["sources"], snapshot["route"], cfg=CFG)

    # An audit turn may finish the first source's repair before lane B scans the second one.
    # This test checks the unread receipts, so the repair stays deferred while the second scan is made.
    monkeypatch.setattr(patient_context_quality_controller, "_source_quality_repair_step",
                        lambda *args, **kwargs: ("deferred", None))
    seed(led, mid=2, body='完全合成の連絡事項。')
    for _ in range(8):
        if scans().get(2, {}).get("complete"):
            break
        step(runtime)
    current = scans()
    # The failure is the first source's: a source that can be checked against it stays usable.
    assert current[1]["_quality_block"] == "rejected" and not sources._scan_usable(current[1])
    assert current[2]["_quality_block"] is None and sources._scan_usable(current[2])
    capture = sources._source_quality_capture

    def cannot_bind_second(db, pid, cfg, source_key, *args, **kwargs):
        if source_key == 2:
            raise ValueError("patient_source_quality_scope")
        return capture(db, pid, cfg, source_key, *args, **kwargs)

    monkeypatch.setattr(sources, "_source_quality_capture", cannot_bind_second)
    current = scans()
    # One that cannot be checked is left out until it can be.
    assert current[2]["_quality_block"] == "unverified" and not sources._scan_usable(current[2])
    assert current[1]["_quality_block"] == "rejected"


def test_saved_source_failure_outlives_a_changed_assessment_and_an_unreadable_policy(
        runtime, source_repair, overview_before_audit, monkeypatch):
    led = _publish_before_audit(runtime)
    failure_kind = state._quality_kind(state.QUALITY_FAIL, {"purpose": "source"})
    for _ in range(8):
        step(runtime)
        if led.artifacts(failure_kind, project_id=1):
            break
    assert led.artifacts(failure_kind, project_id=1)

    def scan():
        snapshot = sources._snapshot(led.db, 1, CFG, hydrate=False)
        return sources._current_scans(led.db, 1, snapshot["sources"], snapshot["route"], cfg=CFG)[1]

    # A process that stopped after the receipt was saved left no mark of the refusal on the scan row.
    with led.db:
        led.db.execute("UPDATE artifacts SET content=json_remove(content,'$.quality_refused_sig') "
                       "WHERE kind=? AND project_id=1", (state.SCAN,))
    assert "quality_refused_sig" not in document(led, state.SCAN)
    assert scan()["_quality_block"] == "rejected"
    # The receipt names the assessment that refused: a changed one does not readmit the same facts.
    with monkeypatch.context() as changed:
        changed.setattr(state, "_quality_assessment", lambda policy: {"code": "c" * 64, "policy": "d" * 64})
        assert scan()["_quality_block"] == "rejected"
    # A policy that cannot be read cannot rule the refusal out.
    with monkeypatch.context() as unreadable:
        unreadable.setattr(semantic_policy, "semantic_config",
                           lambda *args, **kwargs: ({}, ["synthetic_policy_error"]))
        current = scan()
        assert current["_quality_block"] == "unverified" and not sources._scan_usable(current)
    # A pass of the same facts saved after the refusal answers it: the next changed assessment
    # leaves the source in the overview while its audit is taken again.
    with led.db:
        led.db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,meta,created_at) "
                       "SELECT ?,project_id,message_id,content,meta,created_at FROM artifacts "
                       "WHERE kind=? AND project_id=1 ORDER BY artifact_id DESC LIMIT 1",
                       (state._quality_kind(state.QUALITY_PASS, {"purpose": "source"}), failure_kind))
    with monkeypatch.context() as changed:
        changed.setattr(state, "_quality_assessment", lambda policy: {"code": "e" * 64, "policy": "f" * 64})
        current = scan()
        assert current["_quality_block"] is None and sources._scan_usable(current)


def test_source_refused_then_passed_stays_usable_when_the_assessment_changes_again(
        runtime, source_repair, overview_before_audit, monkeypatch):
    """One assessment refuses the source, the next passes the same facts through the save path,
    and under a third, while the audit is due again, the earlier refusal does not take it out."""
    led = _publish_before_audit(runtime)
    failure_kind = state._quality_kind(state.QUALITY_FAIL, {"purpose": "source"})
    pass_kind = state._quality_kind(state.QUALITY_PASS, {"purpose": "source"})

    def scan():
        snapshot = sources._snapshot(led.db, 1, CFG, hydrate=False)
        return sources._current_scans(led.db, 1, snapshot["sources"], snapshot["route"], cfg=CFG)[1]

    def run_until(kind):
        for _ in range(8):
            if led.artifacts(kind, project_id=1):
                break
            step(runtime)
        return led.artifacts(kind, project_id=1)

    assert run_until(failure_kind) and not led.artifacts(pass_kind, project_id=1)
    assert scan()["_quality_block"] == "rejected"
    refused = {json.loads(row["meta"])["candidate_key"] for row in led.artifacts(failure_kind, project_id=1)}
    # The next assessment accepts the facts as they are: the audit runs again and saves its pass.
    source_repair["qa_pass"] = True
    monkeypatch.setattr(patient_context_quality_identity, "QA_VERSION", patient_context_quality_identity.QA_VERSION + 1)
    passed = run_until(pass_kind)
    assert passed and {json.loads(row["meta"])["candidate_key"] for row in passed} <= refused
    current = scan()
    assert current["audited"] and current["_quality_block"] is None
    # A third assessment makes the audit due again. The refusal is older than the pass of the
    # same facts, so the source stays in the overview while it waits.
    monkeypatch.setattr(patient_context_quality_identity, "QA_VERSION", patient_context_quality_identity.QA_VERSION + 1)
    current = scan()
    assert not current.get("audited") and current["_quality_block"] is None and sources._scan_usable(current)


@pytest.mark.parametrize('outcome', ['held', 'failed'])
def test_released_hold_keeps_the_source_out_until_an_audit_passes(
        runtime, cloud, overview_before_audit, monkeypatch, outcome):
    seed(runtime[0], body='本人の生活環境: 完全合成の居住記録。')
    led = _publish_before_audit(runtime)
    original = patient_context_quality_controller._quality_step

    def refuse(*args, **kwargs):
        if kwargs.get('source') is not None:
            return outcome, None
        return original(*args, **kwargs)

    with monkeypatch.context() as refused:
        refused.setattr(patient_context_quality_controller, '_quality_step', refuse)
        for _ in range(4):
            step(runtime)
            if readiness.context_view_input(led.db, 1, cfg=CFG) is None:
                break
    assert document(led, state.SCAN)['quality_state'] == outcome

    def scan_under(cfg):
        snapshot = sources._snapshot(led.db, 1, cfg, hydrate=False)
        return sources._current_scans(led.db, 1, snapshot['sources'], snapshot['route'], cfg=cfg)[1]

    assert scan_under(CFG)['_quality_held']
    # Any changed setting releases the hold, so the audit may run again ...
    changed = {**CFG, 'synthetic_unrelated_setting': True}
    released = scan_under(changed)
    assert not released['_quality_held'] and released['quality_state'] is None
    # ... and the source stays out of the overview until that audit has passed.
    assert not sources._scan_usable(released)
    assert readiness.context_view_input(led.db, 1, cfg=changed) is None
    runtime[1].wall += 61   # past the wait a refused audit leaves on its source
    for _ in range(8):
        base_step(runtime, cfg=changed)
        if document(led, state.SCAN).get('audited'):
            break
    passed = scan_under(changed)
    assert passed['audited'] and sources._scan_usable(passed)
    assert 'quality_refused_sig' not in document(led, state.SCAN)


def test_later_source_joins_the_overview_and_a_refused_one_leaves_it(
        runtime, cloud, overview_before_audit, monkeypatch):
    led, clock, _ = runtime
    seed(led, mid=1, body='本人の生活環境: 完全合成の居住記録。')
    _publish_before_audit(runtime)

    def shown():
        view = readiness.context_view_input(led.db, 1, cfg=CFG)
        return None if view is None else sorted({fact['source_key'] for fact in view['facts']})

    def run_until(done):
        for _ in range(30):
            if done():
                return True
            result = step(runtime)
            if result.get('status') != 'progressed':
                clock.wall += 3 * 3600 + 61   # past the generation interval
        return done()

    assert shown() == [1]
    original = patient_context_quality_controller._quality_step
    audits = {'answer': ('pending', None)}

    def source_audit(*args, **kwargs):
        if kwargs.get('source') is not None and kwargs['source']['message_id'] == 2:
            return audits['answer']
        return original(*args, **kwargs)

    monkeypatch.setattr(patient_context_quality_controller, '_quality_step', source_audit)
    # A source scanned after the first overview joins it while its own audit has not passed.
    seed(led, mid=2, body='本人の生活環境: 完全合成の居住記録二。')
    assert run_until(lambda: shown() == [1, 2])
    scans = {json.loads(row['meta'])['source_key']: json.loads(row['content'])
             for row in led.artifacts(state.SCAN, project_id=1)}
    assert scans[2]['complete'] and not scans[2].get('audited')
    # Its audit then refuses it: the overview is made again from the source that remains.
    audits['answer'] = ('held', None)
    assert run_until(lambda: shown() == [1])

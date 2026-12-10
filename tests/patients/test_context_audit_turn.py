"""One audit turn of the lane rotation takes several units in a row, each still one bounded pass."""
import patient_context_refresh_state as state
import patient_context_schedule as schedule
from test_patient_context_refresh import document, runtime, seed, step
from test_resident_lane_fairness import BUSY, _run_context_lane

__all__ = ["runtime"]   # the shared fixture is used by name below


def _cursor(led):
    return document(led, state.PROGRESS, pid=0)['cursor']


def _round(best, units):
    cursor, lanes = 0, []
    for _ in range(units):
        lane, _, cursor = schedule.lane_rotation(best, {'cursor': cursor})
        lanes.append(lane)
    return ''.join(lanes)


def test_one_audit_turn_takes_units_up_to_its_bound_while_audits_are_due():
    assert schedule.AUDIT_TURN_UNITS > 1
    # With scans and audits due, a round is three scans and one audit turn of the bound.
    assert _round({'B': 1, 'C': 1}, 3 + schedule.AUDIT_TURN_UNITS + 1) == (
        'BBB' + 'C' * schedule.AUDIT_TURN_UNITS + 'B')


def test_an_overview_due_keeps_the_six_three_one_round():
    # An overview never waits for audits: with one due, the audit keeps its one unit of the round.
    assert _round({'A': 1, 'B': 1, 'C': 1}, 21) == 'AAAAAABBBC' * 2 + 'A'
    assert schedule.lane_rotation({'A': 1, 'C': 1}, {'cursor': 9}) == ('C', 9, 0)
    # An overview due ends a running audit turn, as the round after an audit did before.
    assert schedule.lane_rotation({'A': 1, 'C': 1}, {'cursor': 19}) == ('A', 0, 1)


def test_a_patient_without_a_due_audit_ends_the_turn():
    # Two units into an audit turn, the next selected patient has only an overview and a scan due.
    assert schedule.lane_rotation({'A': 1, 'B': 1}, {'cursor': 19}) == ('A', 0, 1)
    assert schedule.lane_rotation({'B': 1}, {'cursor': 19}) == ('B', 6, 7)
    # Its next patient with an audit due starts a new turn from the audit slot.
    assert schedule.lane_rotation({'B': 1, 'C': 1}, {'cursor': 7}) == ('B', 7, 8)
    assert schedule.lane_rotation({'C': 1}, {'cursor': 8}) == ('C', 9, 19)


def test_the_cursor_slot_stays_readable_as_before():
    # Every cursor an audit turn writes keeps the audit slot as its remainder.
    cursor, written = 9, []
    for _ in range(schedule.AUDIT_TURN_UNITS):
        _, _, cursor = schedule.lane_rotation({'C': 1}, {'cursor': cursor})
        written.append(cursor)
    assert written[:-1] == [9 + 10 * n for n in range(1, schedule.AUDIT_TURN_UNITS)]
    assert written[-1] == 0


def test_an_audit_turn_runs_pass_by_pass_inside_each_deadline(runtime, audit_before_overview):
    led, _, calls = runtime
    seed(led)
    scanned = step(runtime)
    assert (scanned['status'], scanned['lane']) == ('progressed', 'B') and _cursor(led) == 7
    # A pass without time for a unit takes none, and the turn does not move.
    assert step(runtime, seconds=1) == {'status': 'deferred', 'done': 0}
    assert _cursor(led) == 7 and not document(led, state.SCAN).get('audited')
    before = len(calls)
    audited = step(runtime)
    assert (audited['status'], audited['lane']) == ('progressed', 'C'), audited
    # The audit asks the model nothing, and its turn stays open for the next due audit.
    assert len(calls) == before and document(led, state.SCAN)['audited'] and _cursor(led) == 19
    # Its overview is due and no other audit: the next unit is the overview, and the turn ends.
    overview = step(runtime)
    assert (overview['status'], overview['lane']) == ('progressed', 'A'), overview
    assert _cursor(led) == 1


def test_a_lane_yields_to_new_extraction_between_audit_units(monkeypatch, tmp_path):
    """The lane's yield to a new arrival (LS-A) is checked between audit units as between any units."""
    arrived = []

    def arrival_after_first_unit(module):
        scan = module._background_context_refresh

        def scan_then_arrive(*args, **kwargs):
            result = scan(*args, **kwargs)
            arrived.append(1)
            return result
        monkeypatch.setattr(module, '_background_context_refresh', scan_then_arrive)
        monkeypatch.setattr(module, '_extraction_pending',
                            lambda led, *, recent_only, **kw: recent_only and bool(arrived))

    audit = {'status': 'progressed', 'done': 1, 'lane': 'C'}
    events = [name for name, _, _ in _run_context_lane(
        monkeypatch, tmp_path, '3', BUSY, context_result=audit, prepare=arrival_after_first_unit)]
    assert events[:3] == ['context', 'extract', 'semantic']

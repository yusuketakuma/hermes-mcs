"""Borrowed SQLite/descriptor lifetime and stale-generation refusal use synthetic resources."""
import errno
import os
import sqlite3
from types import SimpleNamespace

import pytest

import writer_lock


@pytest.fixture
def resources(tmp_path, monkeypatch):
    monkeypatch.setattr(writer_lock, "HOME", str(tmp_path))
    monkeypatch.setattr(writer_lock, "code_stamp", lambda: 1)
    path = str(tmp_path / "run.lock")
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE synthetic(value)")
    fd = writer_lock.acquire_run_lock(path)
    try:
        yield db, fd, path
    finally:
        db.close()
        os.close(fd)


def test_active_transaction_refuses_unlock_without_committing_or_closing(resources):
    db, fd, path = resources
    db.execute("INSERT INTO synthetic VALUES(1)")
    with pytest.raises(RuntimeError, match="transport_inside_db_transaction"):
        with writer_lock.unlocked_transport(db, fd):
            pytest.fail("transport must not run inside a writer transaction")
    assert db.in_transaction
    assert db.execute("SELECT value FROM synthetic").fetchone() == (1,)
    assert writer_lock.acquire_run_lock(path) is None
    os.fstat(fd)
    db.rollback()
    assert db.execute("SELECT count(*) FROM synthetic").fetchone() == (0,)


@pytest.mark.parametrize("failure", [False, True])
def test_transport_borrows_connection_and_fd_across_normal_and_error_exit(resources, failure):
    db, fd, path = resources
    def transport():
        with writer_lock.unlocked_transport(db, fd):
            other = writer_lock.acquire_run_lock(path)
            assert other is not None
            os.close(other)
            if failure:
                raise ValueError("synthetic transport error")
    if failure:
        with pytest.raises(ValueError, match="synthetic transport error"):
            transport()
    else:
        transport()
    assert not db.in_transaction
    assert db.execute("SELECT count(*) FROM synthetic").fetchone() == (0,)
    assert writer_lock.acquire_run_lock(path) is None
    os.fstat(fd)


@pytest.mark.parametrize("cause", ["marker", "code"])
def test_wait_closes_only_the_stale_trial_descriptor(tmp_path, monkeypatch, cause):
    clock = [0.0]
    monkeypatch.setattr(writer_lock.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(writer_lock.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(writer_lock, "code_stamp", lambda: 2 if cause == "code" else 1)
    marker = tmp_path / "marker"
    path = str(tmp_path / "run.lock")
    opened = []
    original = writer_lock.acquire_run_lock
    def acquire(path):
        fd = original(path)
        opened.append(fd)
        if cause == "marker":
            # the update starts between the poll's marker check and the trial lock
            marker.write_text("synthetic")
        return fd
    monkeypatch.setattr(writer_lock, "acquire_run_lock", acquire)
    fresh = None
    try:
        with writer_lock.capture_writer_refusal() as diagnostic:
            assert writer_lock.wait_run_lock(path, wait_s=1, expected_code_stamp=1, marker_path=str(marker)) is None
        assert diagnostic == {
            'writer_reason': 'update_marker_present' if cause == 'marker' else 'source_generation_changed',
            'writer_stage': 'update_restore_fence' if cause == 'marker' else 'generation_fence'}
        with pytest.raises(OSError) as error:
            os.fstat(opened[0])
        assert error.value.errno == errno.EBADF
        fresh = original(path)
        assert fresh is not None
    finally:
        # Capture includes descriptors the tested implementation should close;
        # always clean up even if an earlier assertion catches a regression.
        for fd in set(opened + ([fresh] if fresh is not None else [])):
            if fd is None:
                continue
            try:
                os.close(fd)
            except OSError as error:
                if error.errno != errno.EBADF:
                    raise


def test_wait_leaves_without_trying_the_lock_once_an_update_marker_appears(tmp_path, monkeypatch):
    """IA-078: a waiting child exits promptly so the standalone quiesce sees it gone."""
    clock = [0.0]
    monkeypatch.setattr(writer_lock.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(writer_lock.time, 'sleep', lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    marker = tmp_path / 'marker'
    trials = []

    def acquire(path):
        trials.append(path)
        marker.write_text('synthetic')      # the updater holds the lock and then marks
        return None

    monkeypatch.setattr(writer_lock, 'acquire_run_lock', acquire)
    with writer_lock.capture_writer_refusal() as diagnostic:
        assert writer_lock.wait_run_lock(str(tmp_path / 'run.lock'), wait_s=900,
                                         expected_code_stamp=1, marker_path=str(marker)) is None
    assert diagnostic == {'writer_reason': 'update_marker_present', 'writer_stage': 'update_restore_fence'}
    assert len(trials) == 1 and clock[0] < 1


def test_short_wait_polls_once_at_its_deadline_not_past_it(tmp_path, monkeypatch):
    """A wait shorter than one poll still tries the lock, at the deadline rather than a whole poll late."""
    clock = [0.0]
    trials = []
    monkeypatch.setattr(writer_lock.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(writer_lock.time, 'sleep', lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(writer_lock, 'acquire_run_lock', lambda path: trials.append(clock[0]))
    with writer_lock.capture_writer_refusal() as diagnostic:
        assert writer_lock.wait_run_lock(str(tmp_path / 'run.lock'), wait_s=0.1,
                                         expected_code_stamp=1, marker_path=str(tmp_path / 'marker')) is None
    assert trials == [pytest.approx(0.1)]
    assert diagnostic == {'writer_reason': 'run_lock_not_acquired', 'writer_stage': 'write_lock'}


def test_wait_expiry_reports_actual_lock_refusal_without_replacing_outer_capture(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(writer_lock.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(writer_lock.time, 'sleep', lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    trials = []
    monkeypatch.setattr(writer_lock, 'acquire_run_lock', lambda path: trials.append(path))
    with writer_lock.capture_writer_refusal() as outer:
        with writer_lock.capture_writer_refusal() as inner:
            assert writer_lock.wait_run_lock(str(tmp_path / 'run.lock'), wait_s=1,
                expected_code_stamp=1, marker_path=str(tmp_path / 'marker')) is None
        assert inner == {'writer_reason': 'run_lock_not_acquired', 'writer_stage': 'write_lock'}
        assert outer['writer_reason'] == 'writer_refusal_unclassified'
    assert trials and 1 <= clock[0] < 1.3



def test_no_lock_retains_existing_noop_even_inside_a_transaction(resources):
    db, fd, path = resources
    db.execute("INSERT INTO synthetic VALUES(1)")
    with writer_lock.unlocked_transport(db, None):
        assert db.in_transaction
    assert db.in_transaction
    assert writer_lock.acquire_run_lock(path) is None
    os.fstat(fd)


def test_single_baseexception_identity_is_shared_by_callers():
    import run_check
    assert run_check.RunLockLost is writer_lock.RunLockLost
    assert issubclass(writer_lock.RunLockLost, BaseException)
    assert not issubclass(writer_lock.RunLockLost, Exception)


def _restart_intent(tmp_path, **overrides):
    import json as _json
    started = int(__import__('time').time())
    row = {"schema": "gateway-restart-intent/1",
           "request_id": "a" * 32,
           "helper_pid": 4242,
           "helper_started_at": started,
           "not_after": started + 660}
    row.update(overrides)
    (tmp_path / writer_lock.RESTART_INTENT_NAME).write_text(_json.dumps(row))
    return row


def _clear_intent_cache():
    writer_lock._restart_helper_check.clear()


def _fake_clock(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(writer_lock.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(writer_lock.time, "sleep",
                        lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    return clock


def test_wait_yields_early_for_a_live_restart_intent(tmp_path, monkeypatch):
    _clear_intent_cache()
    row = _restart_intent(tmp_path)
    monkeypatch.setattr(writer_lock, "_helper_process_started_at",
                        lambda pid, **kw: row["helper_started_at"])
    _fake_clock(monkeypatch)
    trials = []
    monkeypatch.setattr(writer_lock, "acquire_run_lock", lambda path: trials.append(path))
    with writer_lock.capture_writer_refusal() as diagnostic:
        assert writer_lock.wait_run_lock(str(tmp_path / "run.lock"), wait_s=10,
            expected_code_stamp=1, marker_path=str(tmp_path / "marker")) is None
    assert diagnostic == {"writer_reason": "restart_intent_active",
                          "writer_stage": "write_lock"}
    assert trials == []


@pytest.mark.parametrize("fault", ["schema", "expired", "dead_pid", "started_at",
                                   "request_id", "expected_pid", "absent"])
def test_stale_or_forged_restart_intent_never_shortens_the_wait(tmp_path, monkeypatch, fault):
    _clear_intent_cache()
    if fault != "absent":
        if fault == "schema":
            _restart_intent(tmp_path, schema="other/0")
        elif fault == "expired":
            import time as _time
            _restart_intent(tmp_path, helper_started_at=int(_time.time()) - 700,
                            not_after=int(_time.time()) - 1)
        elif fault == "request_id":
            _restart_intent(tmp_path, request_id="not-a-request")
        elif fault == "expected_pid":
            _restart_intent(tmp_path, expected_pid=-1)
    started = int(__import__('time').time())
    if fault == "dead_pid":
        _restart_intent(tmp_path, helper_started_at=started)
        monkeypatch.setattr(writer_lock, "_helper_process_started_at", lambda pid, **kw: None)
    elif fault == "started_at":
        _restart_intent(tmp_path, helper_started_at=started)
        monkeypatch.setattr(writer_lock, "_helper_process_started_at", lambda pid, **kw: started + 1)
    else:
        monkeypatch.setattr(writer_lock, "_helper_process_started_at", lambda pid, **kw: started)
    _fake_clock(monkeypatch)
    trials = []
    monkeypatch.setattr(writer_lock, "acquire_run_lock", lambda path: trials.append(path))
    with writer_lock.capture_writer_refusal() as diagnostic:
        assert writer_lock.wait_run_lock(str(tmp_path / "run.lock"), wait_s=1,
            expected_code_stamp=1, marker_path=str(tmp_path / "marker")) is None
    assert diagnostic == {"writer_reason": "run_lock_not_acquired",
                          "writer_stage": "write_lock"}
    assert trials


def test_restart_intent_appearing_mid_wait_ends_it(tmp_path, monkeypatch):
    _clear_intent_cache()
    monkeypatch.setattr(writer_lock, "acquire_run_lock", lambda path: None)
    clock = _fake_clock(monkeypatch)
    slept = [0]

    def sleep(seconds):
        slept[0] += 1
        if slept[0] == 2:
            _restart_intent(tmp_path)
        clock[0] += seconds

    monkeypatch.setattr(writer_lock.time, "sleep", sleep)
    started = int(__import__('time').time())
    monkeypatch.setattr(writer_lock, "_helper_process_started_at",
                        lambda pid, **kw: started)
    with writer_lock.capture_writer_refusal() as diagnostic:
        assert writer_lock.wait_run_lock(str(tmp_path / "run.lock"), wait_s=10,
            expected_code_stamp=1, marker_path=str(tmp_path / "marker")) is None
    assert diagnostic["writer_reason"] == "restart_intent_active"
    assert slept[0] == 2


def test_lock_won_as_the_intent_appears_is_given_back(tmp_path, monkeypatch):
    _clear_intent_cache()
    monkeypatch.setattr(writer_lock, "code_stamp", lambda: 1)
    row = _restart_intent(tmp_path)
    monkeypatch.setattr(writer_lock, "_helper_process_started_at",
                        lambda pid, **kw: row["helper_started_at"])
    checked = [0]

    def probe(path, limit, error, **kw):
        checked[0] += 1
        # First poll reads nothing yet; the second (post-acquire) finds it.
        if checked[0] == 1:
            raise OSError("no intent yet")
        import json as _json
        return _json.dumps(row).encode()

    monkeypatch.setattr(writer_lock, "read_regular_nofollow", probe)
    _fake_clock(monkeypatch)
    fd = writer_lock.acquire_run_lock(str(tmp_path / "run.lock"))
    monkeypatch.setattr(writer_lock, "acquire_run_lock", lambda path: fd)
    with writer_lock.capture_writer_refusal() as diagnostic:
        assert writer_lock.wait_run_lock(str(tmp_path / "run.lock"), wait_s=10,
            expected_code_stamp=1, marker_path=str(tmp_path / "marker")) is None
    assert diagnostic["writer_reason"] == "restart_intent_active"
    with pytest.raises(OSError):
        os.fstat(fd)


def _stub_clock():
    clock, sleeps = [0.0], []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds
    return SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep), clock, sleeps


def test_poll_keeps_the_shared_interval_and_wins_a_window_that_opens_mid_wait():
    stub, clock, sleeps = _stub_clock()
    polls = []
    fd, waited = writer_lock.poll_run_lock(
        10.0, clock=stub, acquire=lambda: polls.append(clock[0]) or (7 if clock[0] >= 1.0 else None))
    assert fd == 7 and waited == pytest.approx(1.0)
    assert sleeps and all(s == writer_lock.RUN_LOCK_POLL_S for s in sleeps)
    assert len(polls) == len(sleeps) + 1


def test_poll_stops_at_its_cap_its_deadline_or_a_refusing_fence():
    stub, clock, sleeps = _stub_clock()
    assert writer_lock.poll_run_lock(1.0, clock=stub, acquire=lambda: None) == (None, 1.0)
    assert clock[0] == pytest.approx(1.0)
    # A wait shorter than one interval still tries once more, at its end.
    del sleeps[:]
    start, tried = clock[0], []
    assert writer_lock.poll_run_lock(0.1, clock=stub, acquire=lambda: tried.append(clock[0])) == (None, 0.1)
    assert sleeps == [0.1] and tried == [start, start + 0.1]
    before = clock[0]
    fd, waited = writer_lock.poll_run_lock(10.0, clock=stub, acquire=lambda: None, deadline=before + 0.5)
    # The last sleep is cut to end on the deadline.
    assert fd is None and waited == pytest.approx(0.5) and clock[0] == pytest.approx(before + 0.5)
    # A refusing fence ends the wait before its first sleep, at any cadence.
    before = clock[0]
    assert writer_lock.poll_run_lock(10.0, clock=stub, acquire=lambda: None, fence=lambda: False) == (None, 0.0)
    assert clock[0] == before
    # fence_every_s=0 asks before every sleep.
    before = clock[0]
    assert writer_lock.poll_run_lock(10.0, clock=stub, acquire=lambda: None,
                                     fence=lambda: False, fence_every_s=0) == (None, 0.0)
    assert clock[0] == before


def test_poll_measures_the_pause_from_the_return_of_a_fence_that_took_time():
    stub, clock, sleeps = _stub_clock()
    tried = []

    def fence():
        clock[0] += 0.15   # the check reads files: it takes time of its own
        return True
    fd, waited = writer_lock.poll_run_lock(10.0, clock=stub, acquire=lambda: tried.append(clock[0]),
                                           deadline=0.1, fence=fence, fence_every_s=0)
    # The deadline passed inside the fence: no sleep runs past it, and the lock is tried once more.
    assert (fd, waited) == (None, 0.0) and sleeps == [] and tried == [0.0, 0.15]
    del tried[:]
    clock[0] = 0.0
    def acquire_at_deadline():
        tried.append(clock[0])
        return 7 if clock[0] >= 0.25 else None

    fd, waited = writer_lock.poll_run_lock(10.0, clock=stub, acquire=acquire_at_deadline,
                                           deadline=0.25, fence=fence, fence_every_s=0)
    # The remaining time caps the sleep, and acquisition can still win at the deadline.
    assert fd == 7 and waited == pytest.approx(0.1)
    assert sleeps == [pytest.approx(0.1)] and tried == [0.0, pytest.approx(0.25)]


def test_poll_asks_a_costly_fence_at_its_own_cadence():
    stub, _, sleeps = _stub_clock()
    asked = []

    def fence():
        asked.append(len(sleeps))
        return len(asked) < 3
    fd, waited = writer_lock.poll_run_lock(60, clock=stub, acquire=lambda: None, fence=fence)
    # The lock is tried five times a second; the fence before the first sleep and then once a second.
    assert fd is None and waited == pytest.approx(2.0) and asked == [0, 5, 10]


def test_poll_counts_slept_time_so_a_frozen_clock_cannot_extend_the_wait():
    slept = []
    frozen = SimpleNamespace(monotonic=lambda: 0.0, sleep=slept.append)
    assert writer_lock.poll_run_lock(2.0, clock=frozen, acquire=lambda: None) == (None, 2.0)
    assert len(slept) == 10


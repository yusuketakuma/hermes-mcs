"""Registry.batch closes under the instance lock — a to_thread save() racing
the closing batch is flushed, not left in memory (synthetic only, #861)."""
import threading

from adapters.common import registry


class _DepthGate(int):
    """An open batch depth whose truth test, read by the mutator thread inside
    save(), pauses there until the closing batch asks for the registry lock."""

    def __new__(cls, value, reader, read, release, waits):
        gate = super().__new__(cls, value)
        gate.reader, gate.read, gate.release, gate.waits = reader, read, release, waits
        return gate

    def __bool__(self):
        if threading.current_thread() is self.reader[0]:
            self.read.set()
            self.waits.append(self.release.wait(5))
        return int(self) != 0


class _ClosingLock:
    """The registry lock. Once the mutator has read the open depth, the test
    thread asking for it (the closing batch) releases the mutator: the release
    is the closing batch's lock request, not a timeout."""

    def __init__(self, lock, owner, read, release):
        self.lock, self.owner, self.read, self.release = lock, owner, read, release

    def __enter__(self):
        if threading.current_thread() is self.owner and self.read.is_set():
            self.release.set()
        return self.lock.__enter__()

    def __exit__(self, *exc):
        return self.lock.__exit__(*exc)


def test_a_save_that_saw_the_open_batch_is_flushed_when_the_batch_closes(tmp_path):
    reg = registry.Registry(str(tmp_path))
    read, release, reader, waits = threading.Event(), threading.Event(), [None], []
    reg._lock = _ClosingLock(reg._lock, threading.current_thread(), read, release)
    mutator = threading.Thread(target=reg.put_tokens,
                               args=({"tok-x": {"action": "ack"}},))
    reader[0] = mutator
    try:
        with reg.batch():
            reg._batch_depth = _DepthGate(1, reader, read, release, waits)
            mutator.start()
            # the mutator's save() has read depth 1 and has not set _dirty yet
            assert read.wait(5)
        # only the closing batch's lock request released the mutator
        assert release.is_set()
    finally:
        release.set()
        mutator.join(5)
    assert not mutator.is_alive()
    assert waits == [True]
    assert reg._batch_depth == 0
    assert registry.Registry(str(tmp_path)).token("tok-x") is not None

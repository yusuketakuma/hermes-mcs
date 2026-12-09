"""Registry.batch closes under the instance lock — a to_thread save() racing
the closing batch is flushed, not left in memory (synthetic only, #861)."""
import threading

from adapters.common import registry


class _DepthGate(int):
    """An open batch depth whose truth test, read by the mutator thread inside
    save(), pauses there until the test releases it."""

    def __new__(cls, value, reader, read, release):
        gate = super().__new__(cls, value)
        gate.reader, gate.read, gate.release = reader, read, release
        return gate

    def __bool__(self):
        if threading.current_thread() is self.reader[0]:
            self.read.set()
            self.release.wait(0.5)
        return int(self) != 0


def test_a_save_that_saw_the_open_batch_is_flushed_when_the_batch_closes(tmp_path):
    reg = registry.Registry(str(tmp_path))
    read, release, reader = threading.Event(), threading.Event(), [None]
    mutator = threading.Thread(target=reg.put_tokens,
                               args=({"tok-x": {"action": "ack"}},))
    reader[0] = mutator
    with reg.batch():
        reg._batch_depth = _DepthGate(1, reader, read, release)
        mutator.start()
        # the mutator's save() has read depth 1 and has not set _dirty yet
        assert read.wait(5)
    release.set()
    mutator.join(5)
    assert not mutator.is_alive()
    assert reg._batch_depth == 0
    assert registry.Registry(str(tmp_path)).token("tok-x") is not None

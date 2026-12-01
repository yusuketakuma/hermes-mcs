"""Stop one SQLite connection's statements at a monotonic deadline, and release it again."""
import time


def stop_at(db, deadline, *, steps=1000, clock=time.monotonic):
    """Interrupt this connection's running statement once ``clock()`` reaches ``deadline``.

    ``clock`` is passed by callers as their own ``time.monotonic`` so a test faking a module's
    clock moves the deadline too; ``steps`` is how many VM steps pass between checks."""
    db.set_progress_handler(lambda: int(clock() >= deadline), steps)


def release(db):
    """Remove the deadline from this connection."""
    db.set_progress_handler(None, 0)

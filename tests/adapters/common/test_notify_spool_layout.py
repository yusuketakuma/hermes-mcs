"""Adapter and runner copies of the spool layout stay byte-for-byte equivalent."""

from adapters.common import paths
import notify_spool_layout


def test_spool_layout_tables_and_rendered_paths_match():
    assert paths.TRANSPORT_SUBDIRS == notify_spool_layout.TRANSPORT_SUBDIRS
    assert paths.SHARED_SUBDIRS == notify_spool_layout.SHARED_SUBDIRS
    for transport in ("discord", "slack", "lineworks"):
        assert paths.transport_notify_dirs("/tmp/root", transport) == \
            notify_spool_layout.transport_notify_dirs("/tmp/root", transport)
    assert paths.runner_notify_dirs("/tmp/root") == notify_spool_layout.runner_notify_dirs("/tmp/root")

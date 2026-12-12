"""Cross-worker part-result ordering shared by every transport."""

from adapters.common import journal
import asyncio
import math

import pytest

from adapters.common.worker_parts import PartsMixin, _latest_result


def test_latest_part_result_uses_timestamp_not_worker_file_order(tmp_path):
    """Worker ``10`` sorts before worker ``20`` even when its row is older."""
    attempt = "synthetic-attempt"
    journal.append(str(tmp_path), "20", {
        "phase": "result", "attempt_id": attempt, "delivery_id": "delivery",
        "part_id": "body:0001", "result": "delivered", "ts": 200.0})
    journal.append(str(tmp_path), "10", {
        "phase": "result", "attempt_id": attempt, "delivery_id": "delivery",
        "part_id": "body:0001", "result": "not_sent", "ts": 100.0})
    rows = journal.scan(str(tmp_path))[attempt]
    assert [row["worker_id"] for row in rows] == ["10", "20"]
    assert _latest_result(rows)["result"] == "delivered"


class _PartsProbe(PartsMixin):
    transport = "synthetic"

    def __init__(self, root):
        self._dirs = {"render": str(root)}
        self.attempted = []
        self.republished = []
        self._reg = type("Reg", (), {"put_parts_done": lambda *_a, **_k: None})()

    def _part_result_resumable(self, spec, part, row):
        return row.get("error_code") == "channel_external_shared"

    async def _send_allowed(self, spec):
        return True

    async def _attempt_part(self, claim, part, ctx):
        self.attempted.append(part["part_id"])

    async def _republish_part_receipt(self, claim, part, rows):
        self.republished.append(part["part_id"])


def _drive(rows, tmp_path):
    (tmp_path / "d.json").write_text("{}")
    probe = _PartsProbe(tmp_path)
    spec = {"delivery_id": "d", "delivery": {"thread_id": None},
            "parts": {"manifest": [{"part_id": "body:0001", "kind": "body"}]}}
    claim = {"spec": spec}
    ctx = {"thread_id": "1.0"}
    asyncio.run(probe._drive_parts(claim, spec["parts"]["manifest"], ctx,
                                   {"p:d:body:0001": rows}))
    return probe


def test_later_started_survives_an_older_resumable_hold(tmp_path):
    rows = [
        {"phase": "started", "ts": 100.0},
        {"phase": "result", "ts": 101.0, "error_code": "channel_external_shared"},
        {"phase": "receipt", "ts": 102.0},
        {"phase": "started", "ts": 103.0},
    ]
    probe = _drive(rows, tmp_path)
    assert probe.attempted == [] and probe.republished == []


def test_receipt_republish_tracks_only_the_latest_result(tmp_path):
    rows = [
        {"phase": "result", "ts": 100.0, "result": "delivered", "receipt_envelope": {"result": "delivered"}},
        {"phase": "receipt", "ts": 101.0},
        {"phase": "result", "ts": 102.0, "result": "delivered", "receipt_envelope": {"result": "delivered"}},
    ]
    probe = _drive(rows, tmp_path)
    assert probe.republished == ["body:0001"]


def test_receipt_after_the_latest_result_is_not_republished(tmp_path):
    rows = [
        {"phase": "result", "ts": 100.0, "result": "delivered", "receipt_envelope": {"result": "delivered"}},
        {"phase": "result", "ts": 102.0, "result": "delivered", "receipt_envelope": {"result": "delivered"}},
        {"phase": "receipt", "ts": 103.0},
    ]
    probe = _drive(rows, tmp_path)
    assert probe.republished == []


@pytest.mark.parametrize("bad_ts", ["103.0", math.nan, math.inf])
def test_unorderable_part_timestamp_holds_the_part_as_unknown(tmp_path, bad_ts):
    rows = [
        {"phase": "started", "ts": 100.0},
        {"phase": "result", "ts": 101.0, "error_code": "channel_external_shared"},
        {"phase": "started", "ts": bad_ts},
    ]
    probe = _drive(rows, tmp_path)
    assert probe.attempted == [] and probe.republished == []


def test_unorderable_result_is_not_a_factual_latest_result(tmp_path):
    rows = [
        {"phase": "result", "ts": 100.0, "result": "delivered"},
        {"phase": "result", "ts": math.nan, "result": "not_sent"},
    ]
    assert _latest_result(rows)["result"] == "delivered"
    probe = _drive(rows, tmp_path)
    assert probe.attempted == [] and probe.republished == []

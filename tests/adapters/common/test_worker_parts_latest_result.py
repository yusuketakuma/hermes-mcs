"""Cross-worker part-result ordering shared by every transport."""

from adapters.common import journal
from adapters.common.worker_parts import _latest_result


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

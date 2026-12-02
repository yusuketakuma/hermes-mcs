import json

import cloud_inference


def test_repeated_history_error_is_coalesced(capsys):
    cloud_inference._EVENT_LOG_STATE.clear()
    error = ValueError("cloud_result_missing")
    cloud_inference._history_read_error("recover_response", error)
    cloud_inference._history_read_error("recover_response", error)
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert len(lines) == 1
    assert lines[0]["error_reason"] == "cloud_result_missing"

    key = ("cloud_history_read_error", tuple(sorted({
        "phase": "recover_response", "error_category": "value_error",
        "error_reason": "cloud_result_missing"}.items())))
    # Move the coalescing window in the same process without waiting.
    cloud_inference._EVENT_LOG_STATE[key] = (
        1, cloud_inference.time.monotonic() - cloud_inference._EVENT_COALESCE_S - 1)
    cloud_inference._history_read_error("recover_response", error)
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert lines[-1]["suppressed_count"] == 1


def test_repeated_send_block_is_coalesced(capsys):
    cloud_inference._EVENT_LOG_STATE.clear()
    cloud_inference._send_blocked("scope")
    cloud_inference._send_blocked("scope")
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert len(lines) == 1 and lines[0]["reason"] == "scope"

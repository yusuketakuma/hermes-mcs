"""Verified items of a retry-exhausted incomplete extraction are patient-context inputs."""
import pytest
import copy
import json

import extract_llm
import extract_llm_engine
import extract_llm_runner
import mcs_queries
from completeness_quality_testkit import OBSERVATIONS, PREFIX
from extract_testkit import _ledger, _message
from mcs_queries import selected_artifact_proof_valid

# These tests follow one source through scan, audit and overview in that order.
pytestmark = pytest.mark.usefixtures('audit_before_overview')


def _unresolved_extraction(tmp_path, monkeypatch):
    body = PREFIX + "本人の血圧120/80です。"
    led = _ledger(tmp_path)
    led.ensure_patient(1)
    led.save_messages([_message(body=body)])
    answer = copy.deepcopy(OBSERVATIONS)
    answer["summary"] = "合成の要約"
    answer["patient_context"] = [{
        "category": "observations", "text": "本人の血圧120/80です。",
        "evidence": "本人の血圧120/80です。", "subject": "patient", "details": []}]
    calls = []

    def model(*args, **kwargs):
        calls.append(args)
        return copy.deepcopy(answer)

    monkeypatch.setattr(extract_llm, "_llm_call", model)
    monkeypatch.setattr(extract_llm_engine, "_llm_call", extract_llm._llm_call)
    monkeypatch.setattr(extract_llm_runner, "_llm_call", extract_llm._llm_call)
    result = extract_llm.run_pending(led, budget_s=300)
    assert result["done"] == 1 and len(calls) == 2
    row = led.artifacts("extract_llm")[0]
    integrity = json.loads(row["meta"])["integrity"]
    assert {entry["state"] for entry in integrity["completeness"].values()} == {"unresolved"}
    assert sum(entry["remaining_hint_candidates"] for entry in integrity["completeness"].values()) > 0
    return led, row


def test_retry_exhausted_incomplete_extraction_is_explicitly_partial(tmp_path, monkeypatch):
    led, row = _unresolved_extraction(tmp_path, monkeypatch)
    try:
        artifact_id = row["artifact_id"]
        assert not selected_artifact_proof_valid(led.db, artifact_id, material=True)
        assert selected_artifact_proof_valid(led.db, artifact_id, material=True, allow_partial=True)
    finally:
        led.close()


def test_partial_items_are_used_without_summary_prose(tmp_path, monkeypatch):
    led, row = _unresolved_extraction(tmp_path, monkeypatch)
    try:
        source = next(mcs_queries.patient_context_sources(led.db, 1, mid=1))
        assert source["extraction_partial"]["remaining_hint_candidates"] > 0
        assert any(item["text"] == "本人の血圧120/80です。" for item in source["items"])
        assert source["derived_summaries"] == []
        document = json.loads(row["content"])
        assert document.get("summary")
    finally:
        led.close()


def test_unfinished_repair_is_not_partial_material(tmp_path, monkeypatch):
    body = PREFIX + "本人の血圧120/80です。"
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        led.save_messages([_message(body=body)])
        calls = []

        def model(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                return copy.deepcopy(OBSERVATIONS)
            extract_llm._CALL_NOTES.defer_reason = "busy"
            return extract_llm._DEFERRED

        monkeypatch.setattr(extract_llm, "_llm_call", model)
        monkeypatch.setattr(extract_llm_engine, "_llm_call", extract_llm._llm_call)
        monkeypatch.setattr(extract_llm_runner, "_llm_call", extract_llm._llm_call)
        result = extract_llm.run_pending(led, budget_s=300)
        assert result["done"] == 1
        row = led.artifacts("extract_llm")[0]
        integrity = json.loads(row["meta"])["integrity"]
        assert {entry["state"] for entry in integrity["completeness"].values()} != {"unresolved"}
        assert not selected_artifact_proof_valid(led.db, row["artifact_id"], material=True, allow_partial=True)
    finally:
        led.close()

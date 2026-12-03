"""Synthetic runner checks: a reextract request its own paid history ended goes local, recorded."""
import json

import pytest

import cloud_client
import cloud_inference
import extract_llm as worker
import extract_llm_runner
from extract_testkit import _ledger, _message
from test_extract_provider_provenance import _local


def _routed(monkeypatch):
    import extract
    import extract_llm_context
    import extract_llm_prepare
    import extract_llm_provider
    import extract_llm_qc
    import extract_llm_resident
    import extract_llm_selection
    import extract_llm_source_contract
    import extract_llm_store
    monkeypatch.setattr(worker.writer_lock, "updater_state", lambda: (False, 1))
    monkeypatch.setattr(worker, "_WRITER_STATE", (False, 1))
    monkeypatch.setattr(extract_llm_runner, '_WRITER_STATE', worker._WRITER_STATE)
    monkeypatch.setattr(extract_llm_source_contract, '_WRITER_STATE', worker._WRITER_STATE)
    monkeypatch.setattr(extract, "_WRITER_STATE", (False, 1))
    monkeypatch.setattr(worker, "_rerender_cards", lambda *a, **kw: None)
    monkeypatch.setattr(extract_llm_store, '_rerender_cards', worker._rerender_cards)
    cfg = {'cloud_llm': {'mode': 'on', 'provider': 'anthropic', 'project_ids': [1]}}
    monkeypatch.setattr(worker, "load_config", lambda: cfg)
    for module in (extract_llm_context, extract_llm_prepare, extract_llm_provider, extract_llm_qc,
                   extract_llm_resident, extract_llm_runner, extract_llm_selection, extract_llm_store):
        monkeypatch.setattr(module, 'load_config', worker.load_config)
    monkeypatch.setattr(cloud_inference, 'load_config', lambda: cfg)
    monkeypatch.setattr(worker, "_cloud_reextract", lambda *a, **kw: True)
    monkeypatch.setattr(extract_llm_prepare, '_cloud_reextract', worker._cloud_reextract)
    monkeypatch.setattr(worker, "_cloud_mode", lambda *a, **kw: "on")
    monkeypatch.setattr(extract_llm_prepare, '_cloud_mode', worker._cloud_mode)
    monkeypatch.setattr(worker, "_prefilter_enabled", lambda: False)
    monkeypatch.setattr(extract_llm_runner, '_prefilter_enabled', worker._prefilter_enabled)
    monkeypatch.setattr(worker, "circuit_open_s", lambda db: 0)
    monkeypatch.setattr(extract_llm_resident, 'circuit_open_s', worker.circuit_open_s)
    monkeypatch.setattr(extract_llm_runner, 'circuit_open_s', worker.circuit_open_s)
    monkeypatch.setattr(worker, "disk_free_mb", lambda db: 100000)
    monkeypatch.setattr(extract_llm_resident, 'disk_free_mb', worker.disk_free_mb)
    monkeypatch.setattr(extract_llm_runner, 'disk_free_mb', worker.disk_free_mb)


def _history_refused(superseded, ended):
    class HistoryRefused:
        """A unit whose own paid history refused the send; supersede_local is the real seam."""
        def __init__(self, *args, **kwargs):
            self.possibly_sent = True
            self.refusal = ("history", "result_missing")
            self.effect_started = False
            self.replacement_eligible = False
            self.completed_reservations, self.answered_reservations = [], []

        @property
        def unresolved(self):
            return self.possibly_sent

        def __call__(self, *args, **kwargs):
            raise cloud_client.CloudNotSent("budget_exceeded", "cloud_unit_unresolved")

        def supersede_local(self, local_admits=None):
            superseded.append(True)
            if not ended:
                raise cloud_client.CloudError("budget_exceeded", "cloud_unit_unresolved")
            return [1]

        def discard(self):
            pytest.fail("an ended request is not discarded")

        def commit_guard(self):
            pass
    return HistoryRefused


@pytest.mark.parametrize("ended", [True, False])
def test_ended_request_goes_local_only_after_its_replacement_is_recorded(tmp_path, monkeypatch, ended):
    ledger = _ledger(tmp_path)
    try:
        ledger.save_messages([_message(body="完全合成の記録です。")])
        _routed(monkeypatch)
        _local(monkeypatch, [{"summary": "合成"}])
        superseded = []
        monkeypatch.setattr(cloud_inference, "CloudInferenceUnit", _history_refused(superseded, ended))
        if not ended:
            monkeypatch.setattr(worker.local_llm, 'chat',
                                lambda *a, **k: pytest.fail('a held paid request never falls back'))
        outcome = worker.run_pending(ledger, budget_s=300)
        assert superseded == [True]
        if not ended:
            assert outcome['done'] == 0 and outcome['deferred'] == 1
            return
        assert outcome["done"] == 1
        proof = json.loads(ledger.artifacts(worker.KIND, message_id=1)[-1]["meta"])["provider_provenance"]
        assert proof["providers"] == ["local"] and proof["complete"] is True
    finally:
        ledger.close()


def test_cloud_only_pass_never_replaces(tmp_path, monkeypatch):
    ledger = _ledger(tmp_path)
    try:
        ledger.save_messages([_message(body="完全合成の記録です。")])
        _routed(monkeypatch)
        superseded = []
        monkeypatch.setattr(cloud_inference, "CloudInferenceUnit", _history_refused(superseded, True))
        monkeypatch.setattr(worker.local_llm, 'chat', lambda *a, **k: pytest.fail('cloud-only runs no local'))
        worker.run_pending(ledger, budget_s=300, cloud_only=True)
        assert superseded == []
    finally:
        ledger.close()

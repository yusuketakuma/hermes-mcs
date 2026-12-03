"""The OCR page extraction token follows a hand-raised generation, not file bytes (fully synthetic)."""
import hashlib
import importlib
import inspect

import pytest

import attachment_extraction
import extract_llm
import extract_llm_source_contract
import inference_version

# Sources whose edit can change what page extraction stores for the same page text. The shared
# engine's part is the set that already decides when a held post is tried again (the prompt, schema
# and engine, the rule and medication hints, the frozen context frame, the clinical interpretation,
# validation and quality code); this route adds its own call of the engine, its validation of a
# stored result and the correction notes it puts into the prompt.
OWN = frozenset({'attachment_inference', 'attachment_extraction', 'attachment_feedback'})
BOUND = extract_llm_source_contract._HOLD_SOURCES | OWN

# Every other loaded source: an edit of one of these is not asked about, apart from the definitions in
# PINNED below. A change there that does alter the stored result raises GENERATION by hand all the
# same. A source added to the loaded set fails the test below until it is placed in one of the two.
UNBOUND = frozenset({
    # extraction scheduling, selection, storage, leases, provenance, transport and limits
    'extract_llm', 'extract_llm_admission', 'extract_llm_call_context', 'extract_llm_carry',
    'extract_llm_context', 'extract_llm_errors', 'extract_llm_prepare', 'extract_llm_progress',
    'extract_llm_proofs', 'extract_llm_provider', 'extract_llm_qc', 'extract_llm_resident',
    'extract_llm_runner', 'extract_llm_pass_guards', 'extract_llm_selection', 'extract_llm_source_contract', 'extract_llm_store',
    'extraction_provenance', 'extraction_refresh', 'drug_map',
    # OCR text and its identity (the page text is bound by its own source binding), paid-response
    # bookkeeping, resumable leaves and the readers of stored page results
    'attachment_ocr', 'ocr_model_contract', 'original_source_keys', 'attachment_cloud_identity',
    'attachment_paid_results', 'attachment_inference_checkpoints', 'attachment_observation_seeds',
    # local and cloud transport, admission, accounting (a cloud result carries its provider contract)
    'local_llm', 'llm_retry', 'llm_availability', 'cloud_client', 'anthropic_client', 'openai_client',
    'cloud_inference', 'cloud_policy', 'cloud_backlog', 'cloud_history_scope', 'cloud_send_admission',
    'cloud_usage_accounting',
    # storage, configuration, locks and collection state
    'bounded_http', 'history_walk', 'initial_import_state', 'mcs_config', 'mcs_queries', 'mcs_util',
    'patient_read_scope', 'safe_io', 'self_identity', 'writer_lock', 'inference_dependency_loss',
    # patient context, rollup and measurements: they read page results
    'patient_context_artifacts', 'patient_context_plan', 'patient_context_quality_controller',
    'patient_context_quality_identity', 'patient_context_quality_receipts', 'patient_context_refresh',
    'patient_context_refresh_readiness', 'patient_context_refresh_sources', 'patient_context_refresh_state',
    'patient_context_scan', 'patient_context_schedule', 'patient_context_selection', 'patient_context_state',
    'patient_priority', 'patient_readiness_witness', 'rollup_builder', 'measurement_sources',
    'measurement_timeline',
    # semantic analysis of posts
    'semantic_assembly', 'semantic_assessment', 'semantic_audit', 'semantic_candidate',
    'semantic_drain_accounting', 'semantic_due_selection', 'semantic_fact_stages', 'semantic_jev',
    'semantic_job_processor', 'semantic_loops', 'semantic_notice', 'semantic_projection', 'semantic_render',
    'semantic_reprocess', 'semantic_runtime', 'semantic_scheduler_state', 'semantic_send_gate',
    'semantic_store', 'semantic_summary_stages', 'semantic_transport', 'semantic_usage_receipts',
    'semantic_v4', 'semantic_v4_cohort',
    # sources moved out of the files above by responsibility splits
    'semantic_job_run', 'semantic_job_assessment', 'semantic_job_summary', 'semantic_job_audit',
    'semantic_job_promotion', 'semantic_circuit', 'semantic_jev_window', 'semantic_audit_rules',
    'semantic_projection_provenance', 'semantic_request_following',
    'rollup_source_pages', 'rollup_vitals', 'rollup_request_replies',
    'extraction_predicates', 'medication_queries', 'karte_summary_queries',
    'cloud_profile_contract', 'cloud_request_guard', 'cloud_usage_record', 'cloud_usage_tally',
    'cloud_backlog_codes', 'cloud_backlog_pool', 'cloud_backlog_locks',
    'patient_context_refresh_selection', 'patient_context_refresh_unit', 'patient_context_refresh_work',
    'patient_context_refresh_save',
})

# The bytes of every bound source reviewed for the current generation. An edit of a bound source
# fails the test below until it is classified:
# - the edit changes what page extraction stores: raise attachment_extraction.GENERATION and
#   REVIEWED_GENERATION, and record the new digest. Every stored page is then extracted again;
# - the edit keeps that output (comments, renames, refactors, scheduling, speed): record the new
#   digest only. Stored page results stay current after the release.
#
# The shared part (extract_llm_source_contract._HOLD_SOURCES) also decides whether a held post can
# end differently when it is run again. An edit of it that can raise HOLD_EPOCH and
# REVIEWED_HOLD_EPOCH too: every held post is then run again once. Holds no longer follow file bytes.
#
# No binding of a post follows these bytes either (inference_version and patient_state_context
# included): its stored result, checkpoints, frozen context and paid cloud answers are bound by
# extract_llm_context._chunk_context and _context_contract to the versions, the prompt head and
# schema, the model and the source. An edit that changes what a post stores raises
# inference_version.CURRENT_VERSION, EXTRACT_VERSION, PATIENT_CONTEXT_VERSION or PLAN_VERSION;
# recording the new digest alone keeps every stored post result and paid answer current.
REVIEWED_GENERATION = 1
REVIEWED_HOLD_EPOCH = 1
REVIEWED = {
    'attachment_extraction': '4d04309d17958f4b72b8eb9ec97a6cc72eab2690e49226887efae96b2af51ea2',
    'attachment_feedback': 'ad9c9e4ca07834c0c8eff2e9ceb76e9fce15a2c2205a99a3ce8019b44a6b5f91',
    'attachment_inference': '0ffa9c1560c2233d292e45a7995d3af5c33aa12b64cdf83a747b2603d6ead363',
    'clinical_allergies': 'ad15fad18f19e153f607066f3634cd46b32e3597b3e5bccb70c1bba37df7f29b',
    'clinical_care_detail': '54c015cc26708059b452425121dced189fdac6bfb528d977f8d0fa080cb70d3a',
    'clinical_chunking': '2cbb005ec370c38fdd633f29c63d04d5686447bf3994e59b4d860dfc9b5b8a02',
    'clinical_dates': 'f9ebb2830894df6de6dc00f914464417c78c880f9239380a531cee357b4946ed',
    'clinical_events': '2a60b6dd94a22cceefb726910aede4807aae3032ef02ff149b7b397ab124c6ce',
    'clinical_labs': '9a949b3130c99b1b6607bbba6919ce6fed47893738f1432aea1d2614de60a6d3',
    'clinical_medication_text': 'c34407901d8aca1b5b4003221811dad8a3b3e2d2ddaac7457b19e51c1ad3cb43',
    'clinical_scope': '38d945e1be68f497de7be115dc1294dafd5de6dabed1d3acc3684c61451b1e35',
    'clinical_urgency': '92c467dd6bd8045cee6511d94ab180db6a64e527b3a0ff3cab5633935bd18364',
    'clinical_values': '2397af48c8600ffa380aefc5c9697d7679468c7f83a15ccf90e082989f5bb5b7',
    'drug_mentions': 'b50e22333e2bc05c49e73afb2ef62d9647013a38768f0e94ffee965899806870',
    'extract': 'be5cf27c4cb957190036235be962df91a8f66437fd00e310441490869596ea70',
    'extract_evidence_checks': 'be01bb9ca3054380fa511c23e9e883bfc8adda7d9720a675afb17b49f1afa6e3',
    'extract_field_validator': '9bab54c69bd6edfbc469b7ee0f12b77afbc8d9b98fba38effd058778c96c7d0b',
    'extract_llm_engine': '07effa0af6dfe788d2aad3aec6365e23e2ef364d75aca91f67dfefe0c21a16a4',
    'extract_llm_prompts': 'b1ebb8c8536db15e6d87918526bb9893e595cb02c14cf4b971fac33d071d5ba1',
    'extract_med_grounding': '1a00db7c4de9708a15aa09cd180b9520205e2025f64d1d88bf79b6f913eee5c3',
    'extract_quality': 'b0c67353cc29d76f51c5a819807aa5f338cd6795dbf056ee7c3cd789a188becd',
    'extract_request_cues': 'cfd6e1ecd2c3b382a421c0c225e19f47f95b7ae36e6555ce9b4ef0d1d310b2de',
    'extract_request_grounding': '32c9fb57c5d36f8b7a8344bb243e06ad96b839c2a2987c690ee57c6e77b59f0a',
    'extract_rx_actions': '4480f27bfe02f745fa87e2fdf1f99417202233da83ec2ce37e8fa261c33f9196',
    'extract_schema': '0aca914f3778978094542aaebbf8d7c943f70aaab1fc5eb0d6bd10ea04c2a8bd',
    'extract_validation': '30643f0c3376675362387810d074672bfc64d745e1ead36c6d9f253406c4a2b3',
    'extract_validation_vocab': '563e2ddf40c6daa4db60c3d37bbd0c443dbfe844a09c681d12d9d3d5fb1029ad',
    'extraction_medications': '7dc4e4ee48756d850523cf4f5adf6343a21db7a84624018c86f8c1be63eca62f',
    'inference_version': '11642404f30a83d2162a9e1f8203b4f1442aa8b09558e8e54ebe308970fc1068',
    'intervention_schedule': '76501f6393b5d6406078a66c82a74270c18e3cded5d5904b01b2e7c1fc844c4a',
    'patient_context': '2ff22d1d40a2e108750816461bf3b1e444084f73f21c8a792c444396ace54ff1',
    'patient_state_context': '36f3dc62d290bcc91ae767a56188403a6900ee4e15afb208fec253d495d9cf8a',
    'rules_message': 'c8e59533738aff8c53c2fa7df90d58e7809dfe8d53c061f706c3e9a595e1f600',
    'semantic_facts': '476d9f760cce58459285dfb636b4685171dfc660ac11039b69cd415dc2871160',
    'semantic_quantities': '3c0c5ad5979619e1290342ebbffd2c601cbbd70cd85e57eabcca3b6e71042110',
}

# Definitions that shape the stored result but live in unbound sources, because the rest of their
# file is transport, storage or the path list: the request the local model receives (sampling,
# thinking, response format), the choice of that response format (the probe ladder and the
# downgrade order), the parse of its answer, the rule hints put into the prompt and the chunk size.
# An edit of one is classified like an edit of a bound source.
PINNED = {
    ('local_llm', 'chat'): '89188a3cf79c0c255c4cac3280cc17227656296727369ec71460f82c82fb31c8',
    ('local_llm', 'probe_format'): 'b7906fa2f594974f1e930a2e289da7d0ed4041d55927d846d9d6fc2ca2925419',
    ('extract_llm_provider', '_llm_call'): 'e31f6756c3eecde4ef05b184d966c7f8bb8dd86e732318d4876c383c64468681',
    ('extract_llm_provider', '_probe_format'): '56cf8e0502bbdc4b7ca16ec648d80209937ae5f101f5865ffa482f9a2efe394e',
    ('mcs_util', 'json_object'): '47c9893fcfc1df06d2d1c77b5a4ca166f1eaf0b6d753b9de5417a3ccfcc379c6',
    ('extract_llm_source_contract', '_rule_hints'): 'b54446d3f1d322a060e236f42c4918b83c58469a53b054ca5bfed82cd3ac3354',
}
PINNED_VALUES = {
    ('extract_llm_source_contract', '_CHUNK_SIZE'): 3000,
    ('extract_llm_provider', '_NEXT_FMT'): {'schema': 'object', 'object': 'plain'},
}


def _text_digest(module, name):
    source = inspect.getsource(getattr(importlib.import_module(module), name))
    return hashlib.sha256(source.encode('utf-8')).hexdigest()


def test_every_loaded_source_is_classified():
    loaded = set(extract_llm._LOADED_SOURCE_DIGESTS)
    assert not BOUND & UNBOUND
    assert loaded - BOUND - UNBOUND == set(), 'new loaded sources: place each in BOUND (OWN) or UNBOUND'
    assert (BOUND | UNBOUND) - loaded == set(), 'sources that are no longer loaded'


def test_every_edit_of_a_bound_source_is_classified():
    assert REVIEWED_GENERATION == attachment_extraction.GENERATION
    assert REVIEWED_HOLD_EPOCH == extract_llm_source_contract.HOLD_EPOCH
    assert set(REVIEWED) == BOUND
    changed = sorted(name for name in BOUND if extract_llm._LOADED_SOURCE_DIGESTS[name] != REVIEWED[name])
    assert not changed, (
        f'page extraction sources changed: {changed}. Raise attachment_extraction.GENERATION if the stored '
        'result changes, extract_llm_source_contract.HOLD_EPOCH if a held post can end differently, and '
        'one of the four versions if what a post stores changes; otherwise record the new digest for '
        'the current generation')


def test_every_edit_of_a_pinned_definition_is_classified():
    assert REVIEWED_GENERATION == attachment_extraction.GENERATION
    assert not {module for module, _ in (*PINNED, *PINNED_VALUES)} & BOUND
    changed = sorted(f'{module}.{name}' for (module, name), digest in PINNED.items()
                     if _text_digest(module, name) != digest)
    changed += sorted(f'{module}.{name}' for (module, name), value in PINNED_VALUES.items()
                      if getattr(importlib.import_module(module), name) != value)
    assert not changed, (
        f'page extraction definitions changed: {changed}. Raise attachment_extraction.GENERATION if the '
        'stored result changes, otherwise record the new text digest or value for the current generation')


def test_token_ignores_the_bytes_of_every_loaded_source(monkeypatch):
    token = attachment_extraction.contract()
    for name in extract_llm._LOADED_SOURCE_DIGESTS:
        monkeypatch.setitem(extract_llm._LOADED_SOURCE_DIGESTS, name, '0' * 64)
    assert attachment_extraction.contract() == token


@pytest.mark.parametrize('module,name,value', [
    (attachment_extraction, 'GENERATION', attachment_extraction.GENERATION + 1),
    (inference_version, 'CURRENT_VERSION', '9.9'),
    (extract_llm, 'EXTRACT_VERSION', extract_llm.EXTRACT_VERSION + 1),
    (extract_llm, 'PATIENT_CONTEXT_VERSION', extract_llm.PATIENT_CONTEXT_VERSION + 1),
])
def test_token_follows_the_generation_and_the_versions(monkeypatch, module, name, value):
    token = attachment_extraction.contract()
    monkeypatch.setattr(module, name, value)
    changed = attachment_extraction.contract()
    assert changed != token and len(changed) == len(token) == 64

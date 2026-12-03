"""A stored paid answer is taken up by its prompt, model, source and versions, never by file bytes (fully synthetic)."""
from contextlib import nullcontext
from dataclasses import replace
import hashlib
import json

import pytest

import anthropic_client
import cloud_backlog
import cloud_policy
import cloud_usage_record
import cloud_usage_tally
import extract_llm as worker
import extract_llm_context
import extract_llm_runner
import extract_schema
from extract_testkit import _message
from test_anthropic_runtime import old, routed, real_usage_reserver, real_record_result
from test_cloud_response_recovery import legacy_cloud_routes
from test_detail_clinical_extraction import _context, _fake_backend, _framed_source
from test_extraction_review import _message as _review_message, db

__all__ = ['db', 'routed']

PROMPT = 'synthetic stable-identity prompt'
# Every row a paid request leaves in the accounting; adoption adds none of them.
PAID_KINDS = ('cloud_usage_reserve', 'cloud_usage_result', 'cloud_usage_disposition',
              'cloud_usage_validation_failure')
# The two sources whose bytes the bindings hashed until the era constants replaced them.
EDITED_SOURCES = ('inference_version', 'patient_state_context')
# The digest of inference_version.py the writers v1.3.0 to v1.3.4 hashed into every binding, the
# digest of the extraction_context.py v1.3.3 and v1.3.4 shipped, and the context contract both wrote.
ERA_INFERENCE_SOURCE = '11642404f30a83d2162a9e1f8203b4f1442aa8b09558e8e54ebe308970fc1068'
ERA_CONTEXT_SOURCE = '36f3dc62d290bcc91ae767a56188403a6900ee4e15afb208fec253d495d9cf8a'
V133_CONTEXT_CONTRACT = '1319bc783559cfddf3d5d51e633ba8d00beef97cba7a02fcd9186a71793b530c'


def _rows(ledger, kinds=PAID_KINDS):
    marks = ','.join('?' * len(kinds))
    return [dict(r) for r in ledger.db.execute(
        f'SELECT * FROM artifacts WHERE kind IN ({marks}) ORDER BY artifact_id', kinds)]


_paid_rows = _rows


def _edit_sources(monkeypatch):
    """What a deploy that edits inference_version.py and extraction_context.py changes at import."""
    for name in EDITED_SOURCES:
        monkeypatch.setitem(worker._LOADED_SOURCE_DIGESTS, name, hashlib.sha256(name.encode()).hexdigest())


def _buy(routed, monkeypatch, writer=None):
    """One post whose first pass bought one answer and deferred before adopting it.

    ``writer`` patches what differs in the release that bought it, for that pass only."""
    ledger, cfg, _fake_calls, _reserves, _results = routed
    old(ledger)
    monkeypatch.setattr(cloud_policy, 'usage_reserver', real_usage_reserver)
    monkeypatch.setattr(cloud_usage_record, 'record_result', real_record_result)
    monkeypatch.setattr(cloud_policy, 'pricing_valid', lambda *a, **kw: True)
    monkeypatch.setattr(cloud_backlog, 'owner_alive', lambda: True)
    monkeypatch.setattr(cloud_backlog, 'request_slot', lambda *a: nullcontext(True))
    client = anthropic_client.AnthropicClient.__bases__[0]
    posts, replay, prompt = [], [], [PROMPT]

    def request(self, method, body, timeout, **kw):
        posts.append(body)
        return 200, {}, json.dumps({'model': body['model'], 'stop_reason': 'end_turn',
            'content': [{'type': 'text', 'text': '{"symptoms":[]}'}],
            'usage': {'input_tokens': 10, 'output_tokens': 2}}).encode()
    monkeypatch.setattr(client, 'request', request)
    monkeypatch.setattr(anthropic_client, 'AnthropicClient', client)

    def extract(body, **kwargs):
        provider = kwargs.get('provider')
        if provider is not None:
            answer = provider(prompt[0], deadline=kwargs['deadline'], max_tokens=100)
            replay.append(bool(answer.get('reused_response')))
        return worker._DEFERRED   # never adopt, so the next pass meets the stored answer again
    monkeypatch.setattr(worker, 'llm_extract', extract)
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', worker.llm_extract)
    with monkeypatch.context() as earlier, legacy_cloud_routes():
        if writer is not None:
            writer(earlier)
        assert worker.run_pending(ledger, limit=1, budget_s=180)['deferred'] == 1
    assert len(posts) == 1 and replay == [False]
    # No new paid request can go out from here on: whatever the next pass gets, it got from the store.
    cfg['cloud_llm']['daily_cost_limit_usd'] = 0
    return ledger, cfg, posts, replay, prompt, _paid_rows(ledger)


@pytest.fixture
def paid(routed, monkeypatch):
    return _buy(routed, monkeypatch)


def _next_pass(ledger):
    with legacy_cloud_routes():
        worker.run_pending(ledger, limit=1, budget_s=180)


def test_a_stored_answer_is_adopted_after_the_version_and_context_sources_change(paid, monkeypatch):
    ledger, _cfg, posts, replay, _prompt, before = paid
    usage = cloud_usage_tally.usage_report(ledger)
    assert usage['daily_requests'] == 1 and not usage.get('pricing_unverified')
    _edit_sources(monkeypatch)
    _next_pass(ledger)
    assert replay == [False, True]
    # No new send, and no reservation or result added or changed: adoption bills nothing.
    assert len(posts) == 1
    assert _paid_rows(ledger) == before
    assert cloud_usage_tally.usage_report(ledger) == usage
    # The frozen input the answer was bought for is the one reused.
    assert len(_rows(ledger, ('extract_llm_context_v1',))) == 1


def test_a_different_prompt_is_not_adopted(paid, monkeypatch):
    ledger, _cfg, posts, replay, prompt, before = paid
    _edit_sources(monkeypatch)
    prompt[0] = PROMPT + ' with another body'
    _next_pass(ledger)
    assert replay == [False] and len(posts) == 1
    assert _paid_rows(ledger) == before


def test_a_different_model_and_effort_are_not_adopted(paid, monkeypatch):
    ledger, cfg, posts, replay, _prompt, before = paid
    _edit_sources(monkeypatch)
    cfg['cloud_llm']['provider_profiles'] = {'anthropic': {'backlog': 'sonnet-high'}}
    _next_pass(ledger)
    assert replay == [False] and len(posts) == 1
    assert _paid_rows(ledger) == before


def test_changed_source_content_is_not_adopted(paid, monkeypatch):
    ledger, _cfg, posts, replay, _prompt, before = paid
    _edit_sources(monkeypatch)
    body = ledger.db.execute('SELECT body_text FROM messages WHERE message_id=1').fetchone()[0]
    # The same body text in another occurrence: the source binding changes, the prompt does not.
    ledger.save_messages([replace(_message(body=body), sender_name='合成の別の投稿者')])
    _next_pass(ledger)
    assert replay == [False] and len(posts) == 1
    assert _paid_rows(ledger) == before


@pytest.mark.parametrize('name', ['_INFERENCE_VERSION', 'EXTRACT_VERSION', 'PATIENT_CONTEXT_VERSION', 'PLAN_VERSION'])
def test_a_raised_version_is_not_adopted(paid, monkeypatch, name):
    ledger, _cfg, posts, replay, _prompt, before = paid
    value = getattr(extract_llm_context, name)
    monkeypatch.setattr(extract_llm_context, name, '9.9' if isinstance(value, str) else value + 1)
    _next_pass(ledger)
    assert replay == [False] and len(posts) == 1
    assert _paid_rows(ledger) == before


def test_the_binding_is_the_one_the_byte_hashing_writers_stored(monkeypatch):
    """A record of v1.3.0 to v1.3.4 hashed the live file digests; the stable binding reproduces it exactly."""
    target = {'posted_at': '2026-09-20T00:00:00+09:00', '_target': ('', 'fictional-model'),
              '_source_binding': 'a' * 64, '_provider_contract': {'backend': 'anthropic', 'model': 'm', 'prompt': 'b' * 64},
              '_frame': {'digest': 'c' * 64}}
    era = [worker._INFERENCE_VERSION, ERA_INFERENCE_SOURCE, target['posted_at'], '合成の文脈', 'fictional-model',
           worker._PROMPT_HEAD, extract_schema.SCHEMA, 'clinical-plan/v4', worker.PLAN_VERSION,
           target['_source_binding'], target['_provider_contract'], target['_frame']['digest']]
    stored = hashlib.sha256(json.dumps(era, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    _edit_sources(monkeypatch)
    assert worker._chunk_context(target, '合成の文脈', checkpoint=True) == stored
    assert worker._context_contract() == V133_CONTEXT_CONTRACT
    assert extract_llm_context._ERA_INFERENCE_SOURCE == ERA_INFERENCE_SOURCE
    assert extract_llm_context._ERA_CONTEXT_SOURCE == ERA_CONTEXT_SOURCE


def test_an_answer_bound_before_the_era_is_not_adopted(routed, monkeypatch):
    """A writer whose binding hashed other bytes left no field that proves its source and versions:
    its answer stays as today, neither adopted nor sent again."""
    def older_writer(earlier):
        earlier.setattr(extract_llm_context, '_ERA_INFERENCE_SOURCE', '0' * 64)
    ledger, _cfg, posts, replay, _prompt, before = _buy(routed, monkeypatch, older_writer)
    _next_pass(ledger)
    assert replay == [False] and len(posts) == 1
    assert _paid_rows(ledger) == before


def test_a_validation_rejected_answer_is_neither_adopted_nor_sent_again(paid, monkeypatch):
    """Owner decision 2026-12-03: the next local-lane pass meets the guard's refusal of the
    same request and records it as replaced by local work, without a new paid send."""
    ledger, _cfg, posts, replay, _prompt, _before = paid
    reservation, = [json.loads(row['meta']) for row in _rows(ledger, ('cloud_usage_reserve',))]
    ledger.db.execute('BEGIN IMMEDIATE')
    cloud_usage_record.record_validation_failure_tx(ledger, reservation, failure_reason='cloud_validation_failed')
    ledger.db.commit()
    _next_pass(ledger)
    assert replay == [False] and len(posts) == 1
    assert len(_rows(ledger, ('cloud_usage_reserve',))) == len(_rows(ledger, ('cloud_usage_result',))) == 1
    ended = [json.loads(row['meta']) for row in _rows(ledger, ('cloud_usage_disposition',))]
    assert [(meta['reservation_id'], meta['disposition'], meta.get('supersede_reason')) for meta in ended] == [
        (reservation['reservation_id'], 'superseded_local', 'resend_refused')]


def test_a_stored_extraction_stays_current_after_the_sources_change(db, monkeypatch):
    """context_binding of a stored extraction follows the versions, not the bytes of the two sources."""
    body = '独居の合成本文です。'
    db.save_messages([_review_message(body=body)])
    _fake_backend(monkeypatch, lambda piece: {
        'status': 200, 'text': json.dumps({'patient_context': [_context(piece, 'living')]}),
        'finish_reason': 'stop'})
    assert worker.run_pending(db, limit=1, budget_s=200)['done'] == 1
    row = _framed_source(db, db.db.execute('SELECT * FROM messages WHERE message_id=1').fetchone())
    model = db.db.execute("SELECT model FROM artifacts WHERE kind='extract_llm'").fetchone()[0]
    assert worker.progress_for_message(db.db, row, model=model)['state'] == 'complete'
    contract = worker._context_contract()
    _edit_sources(monkeypatch)
    assert worker._context_contract() == contract
    assert worker.progress_for_message(db.db, row, model=model)['state'] == 'complete'
    assert worker.run_pending(db, limit=1, budget_s=200)['selected'] == 0


def test_post_bindings_ignore_the_bytes_of_every_loaded_source(monkeypatch):
    target = {'posted_at': '2026-09-20T00:00:00+09:00', '_target': ('', 'fictional-model'),
              '_source_binding': 'a' * 64, '_frame': {'digest': 'c' * 64}}
    bindings = (worker._context_contract(), worker._chunk_context(target, '合成の文脈', checkpoint=True),
                worker._chunk_context(target, '合成の文脈'))
    for name in worker._LOADED_SOURCE_DIGESTS:
        monkeypatch.setitem(worker._LOADED_SOURCE_DIGESTS, name, '0' * 64)
    assert (worker._context_contract(), worker._chunk_context(target, '合成の文脈', checkpoint=True),
            worker._chunk_context(target, '合成の文脈')) == bindings

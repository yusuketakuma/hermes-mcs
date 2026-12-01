"""Retained paid origins and repaired proof must survive normalizer compatibility changes."""
import copy
import hashlib
import json
import time
import pytest
from types import SimpleNamespace

import cloud_client
import cloud_inference
import cloud_policy
import cloud_profile_contract
import extract_llm as worker
import extract_llm_engine
import extract_field_validator
import extract_llm_progress
import extract_llm_qc
import mcs_util
from extract_testkit import _extract_artifact, _hash, _ledger, _message
from test_anthropic_runtime import _bound_source, real_record_result, real_usage_reserver, routed as routed
from test_cloud_repair_final_proof import _repair_run, _use_legacy_frame
from test_cloud_response_recovery import legacy_cloud_routes


def test_retained_paid_origin_with_legacy_default_false_remains_exact(tmp_path, monkeypatch):
    ledger = _ledger(tmp_path)
    try:
        body = '本人は合成薬Aを内服しています。本人の血圧120/80です。'
        ledger.save_messages([_message(body=body)])
        row = _bound_source(ledger)
        cfg = {'cloud_llm': {'mode': 'on', 'provider': 'openai', 'project_ids': [1]}}
        selection, errors = cloud_profile_contract.resolve_profile(cfg, route='reextract', purpose='backlog')
        assert not errors
        monkeypatch.setattr(cloud_policy, 'pricing_valid', lambda *args, **kwargs: True)
        contract = cloud_inference.cloud_provider_contract(selection=selection)
        row.update(_target=('', selection['model']), _provider_contract=contract)
        prefix, _ = worker._extract_prompt_context(None, None, None)
        hints = worker._rule_hints(row)
        prompt = prefix + worker._HINT_HEAD + worker._hint_block(hints) + worker._HINT_TAIL
        prompt += worker._target_head(row['posted_at']) + body + worker._PROMPT_TAIL
        raw = {'symptoms': [], 'meds': [{'name': '合成薬A', 'dose': None, 'status': 'current',
            'subject': 'patient', 'action': 'none', 'evidence': '本人は合成薬Aを内服しています。'}]}
        answer = json.dumps(raw, ensure_ascii=False)
        client = worker.openai_client.OpenAIClient('synthetic', model=selection['model'], effort=selection['effort'])
        request = client.body(prompt, selection['max_tokens'], None)
        with legacy_cloud_routes():
            reservation = real_usage_reserver(ledger, cfg, route='reextract', project_id=1, message_id=1,
                unit_key='1', owner={'lease': 'synthetic-owner'}, selection=selection)(request, 30)
        usage = {'input_tokens': 2, 'output_tokens': 1, 'total_tokens': 3,
            'input_tokens_details': {'cached_tokens': 0, 'cache_write_tokens': 0}}
        real_record_result(ledger, reservation, {'model': selection['model'], 'request_fp': reservation['request_fp'],
            'http_class': 'http_200', 'usage': usage, 'error_kind': None,
            'answer_text_sha256_v1': hashlib.sha256(answer.encode()).hexdigest(), 'answer_finish_reason_v1': 'stop'})
        unit = SimpleNamespace(completed_reservations=[reservation], ledger=ledger, contract=contract,
            purpose='backlog', dispatch=lambda fn, **kwargs: fn())
        origin = {**worker._cloud_origin_for_checkpoint(unit, prompt, answer), 'qc_src': None}
        legacy = copy.deepcopy(raw)
        legacy['meds'][0].update(negated=False, unverified=True)
        candidate = worker.extract_validation.validate_piece(legacy, body, body)
        assert candidate['meds'][0]['negated'] is False and candidate['meds'][0]['unverified'] is True
        before = [tuple(saved) for saved in ledger.db.execute('SELECT * FROM artifacts ORDER BY artifact_id')]
        assert worker._checkpoint_quality_origin(ledger.db, row, None, 0, worker._CHUNK_SIZE, {}, origin, candidate) == origin
        assert [tuple(saved) for saved in ledger.db.execute('SELECT * FROM artifacts ORDER BY artifact_id')] == before
    finally:
        ledger.close()


def test_protected_loss_repair_mints_v2_proof_and_replays(routed, monkeypatch, tmp_path):
    """A paid repair that restores a lost protected assertion binds the strict
    prior reference as proof v2; the final inline proof replays it after the
    original checkpoint rows are cleaned up."""
    body = "本人に発熱と咳があります。家族の発熱の既往があります。本人の血圧120/80です。"
    protected = {"text": "家族の発熱", "status": "past", "subject": "family",
                 "negated": False, "evidence": "家族の発熱の既往があります"}

    def hook(request, answer):
        if request["reasoning"]["effort"] == "high":
            answer["symptoms"].append(dict(protected))
        return answer

    led, row, context, result, meta, qc_id, prior, chunks, sends = _repair_run(
        routed, monkeypatch, tmp_path, {"sbp": 120},
        prior_content={"symptoms": [dict(protected)]}, answer_hook=hook, body=body)
    assert len(sends) == 2
    _, saved = worker._saved_chunk_state(led.db, row, context, chunk_size=row["_chunk_size"])
    assert saved and saved[0].repair_proof is not None
    proof = saved[0].repair_proof
    assert proof["version"] == 2
    assert proof["protected_prior_ref"] == row["_protected_prior_ref"]
    assert worker._commit_extraction_atomic(led, row, json.dumps(result, ensure_ascii=False), context,
        meta, {'qc': qc_id, 'applied': True}, None, tuple(chunks), check_current=False,
        expected_prior=prior) == 'written'
    assert len(sends) == 2


def test_protected_prior_length_split_repair_mints_v2_and_replays(routed, monkeypatch, tmp_path):
    """A paid length-truncated repair under a protected prior splits the leaf,
    keeps the v2 proof binding on the split plan, and the committed result
    replays through progress without another paid call."""
    protected = {"text": "家族の発熱", "status": "past", "subject": "family",
                 "negated": False, "evidence": "家族の発熱の既往があります"}
    filler = "経過は安定しており次回診察で再評価します。"
    body = ("家族の発熱の既往があります。" + filler * 149
            + "本人の血圧120/80です。" + "内服と休養を継続してください。" * 30)
    truncated_once = []

    def truncated(request):
        if request["reasoning"]["effort"] == "high" and not truncated_once:
            truncated_once.append(request)
            return True
        return False

    def hook(request, answer):
        if request["reasoning"]["effort"] == "high":
            answer["vitals"] = {"sbp": 120}
            if "家族の発熱の既往" in str(request):
                answer["symptoms"].append(dict(protected))
        return answer

    led, row, context, result, meta, qc_id, prior, chunks, sends = _repair_run(
        routed, monkeypatch, tmp_path, {"sbp": 120},
        prior_content={"symptoms": [dict(protected)]}, answer_hook=hook, body=body,
        expected_sends=10, truncated=truncated)
    assert truncated_once, "the targeted high repair was never length-truncated"
    _, saved = worker._saved_chunk_state(led.db, row, context, chunk_size=row["_chunk_size"])
    repairs = [item.repair_proof for item in saved.values()
               if getattr(item, "repair_proof", None)]
    assert any(proof["version"] == 2 for proof in repairs)
    results = [json.loads(item["meta"]) for item in
               led.artifacts("cloud_usage_result", project_id=1, message_id=1)]
    assert any(item.get("answer_finish_reason_v1") == "length" for item in results)
    # The saved-leaf check above can be satisfied by a split child; pin the v2
    # proof on the split parent record itself and bind its response to the
    # length receipt before commit cleanup removes the current checkpoint rows.
    parents = [item for item in led.artifacts("extract_llm_chunk", project_id=1, message_id=1)
               if "split_size" in json.loads(item["meta"] or "{}")]
    assert parents, "expected a persisted split parent checkpoint row"
    parent_repair = json.loads(parents[0]["content"]).get("__quality_repair_v1")
    assert isinstance(parent_repair, dict) and parent_repair.get("version") == 2
    assert parent_repair.get("protected_prior_ref") == row["_protected_prior_ref"]
    parent_receipt = cloud_policy.reservation_evidence(
        led.db, parent_repair["response"]["reservation_artifact_id"])
    assert parent_receipt["result"]["answer_finish_reason_v1"] == "length"
    assert parent_receipt["result"]["answer_text_sha256_v1"] == hashlib.sha256(
        parent_repair["response"]["answer_text"].encode()).hexdigest()
    sends_before = len(sends)
    assert worker._commit_extraction_atomic(led, row, json.dumps(result, ensure_ascii=False), context,
        meta, {'qc': qc_id, 'applied': True}, None, tuple(chunks), check_current=False,
        expected_prior=prior) == 'written'
    message = led.db.execute("SELECT * FROM messages WHERE message_id=1").fetchone()
    # attention alone cannot distinguish a verified proof from a rejected one;
    # pin that the progress read's inline-proof verification returned True.
    original_verify = extract_llm_progress._verify_inline_extract_proof
    verify_calls = []

    def spy(db, r, context, document, proof):
        outcome = original_verify(db, r, context, document, proof)
        verify_calls.append(outcome)
        return outcome

    monkeypatch.setattr(extract_llm_progress, "_verify_inline_extract_proof", spy)
    assert worker.progress_for_message(led.db, message, model=result["_model"])["state"] == "attention"
    assert verify_calls and all(verify_calls)
    assert len(sends) == sends_before


def test_v2_repair_leaf_resumes_from_checkpoint_without_redispatch(routed, monkeypatch, tmp_path):
    """A paid v2 repair leaf persisted by one pass is adopted by a later engine
    pass through chunks_in: the consumer replay already validated the proof at
    load time, and the resumed run dispatches no new paid call for that piece."""
    protected = {"text": "家族の発熱", "status": "past", "subject": "family",
                 "negated": False, "evidence": "家族の発熱の既往があります"}
    body = "本人に発熱と咳があります。家族の発熱の既往があります。本人の血圧120/80です。"

    def hook(request, answer):
        if request["reasoning"]["effort"] == "high":
            answer["vitals"] = {"sbp": 120}
            if "家族の発熱の既往" in str(request):
                answer["symptoms"].append(dict(protected))
        return answer

    led, row, context, result, meta, qc_id, prior, chunks, sends = _repair_run(
        routed, monkeypatch, tmp_path, {"sbp": 120},
        prior_content={"symptoms": [dict(protected)]}, answer_hook=hook, body=body)
    assert len(sends) == 2
    splits, saved = worker._saved_chunk_state(led.db, row, context, chunk_size=row["_chunk_size"])
    assert saved and any(getattr(item, "repair_proof", None) is not None
                         and item.repair_proof["version"] == 2 for item in saved.values())
    sends_before = len(sends)
    monkeypatch.setattr(worker.local_llm, "chat",
                        lambda *args, **kwargs: pytest.fail("resumed pass dispatched a call"))
    resumed_meta = {}
    resumed = worker.llm_extract(body, context=context, hints=worker._rule_hints(row),
        deadline=time.monotonic() + 60, chunks_in=saved, chunks_out={},
        posted_at=row["posted_at"], chunk_size=row["_chunk_size"], splits_in=splits,
        medication_hints=worker._frame_medications(row),
        protected_prior=json.loads(row["_protected_prior"]["content"]),
        protected_prior_ref=row.get("_protected_prior_ref"), meta_out=resumed_meta)
    assert isinstance(resumed, dict)
    assert resumed_meta.get("checkpoint_reuses", 0) >= 1
    assert len(sends) == sends_before


def _protected_v1_repair_run(routed, monkeypatch, tmp_path):
    """Run a protected-prior repair that yields an inline v1 proof and locate the
    v1 repair's started artifact."""
    protected = {"text": "家族の発熱", "status": "past", "subject": "family",
                 "negated": False, "evidence": "家族の発熱の既往があります"}
    filler = "経過は安定しており次回診察で再評価します。"
    body = ("家族の発熱の既往があります。" + filler * 149
            + "本人の血圧120/80です。" + "内服と休養を継続してください。" * 30)

    def hook(request, answer):
        if request["reasoning"]["effort"] == "high":
            answer["vitals"] = {"sbp": 120}
            if "家族の発熱の既往" in str(request):
                answer["symptoms"].append(dict(protected))
        return answer

    led, row, context, result, meta, qc_id, prior, chunks, sends = _repair_run(
        routed, monkeypatch, tmp_path, {"sbp": 120},
        prior_content={"symptoms": [dict(protected)]}, answer_hook=hook, body=body,
        expected_sends=4)
    assert row.get("_protected_prior_ref") is not None
    _, saved = worker._saved_chunk_state(led.db, row, context, chunk_size=row["_chunk_size"])
    repairs = [item.repair_proof for item in saved.values() if getattr(item, "repair_proof", None)]
    v1 = [proof for proof in repairs if proof["version"] == 1]
    v2 = [proof for proof in repairs if proof["version"] == 2]
    assert v1 and v2, f"expected v1+v2 repairs, got {[p.get('version') for p in repairs]}"
    return (led, row, context, result, meta, qc_id, prior, chunks,
            v1[0]["started_artifact_id"], v2[0]["started_artifact_id"])


def _downgrade_started_row(led, started_id):
    """Rewrite the started artifact to the pre-embedding format."""
    saved_row = led.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?", (started_id,)).fetchone()
    old_meta = json.loads(saved_row[0])
    assert "protected_prior_ref" in old_meta
    old_meta.pop("protected_prior_ref")
    if isinstance(old_meta.get("provider_leaf"), dict):
        old_meta["provider_leaf"].pop("protected_prior_ref", None)
    with led.db:
        led.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?",
                       (json.dumps(old_meta, ensure_ascii=False), started_id))


def _downgrade_committed_proof_row(led, row, started_id):
    """Rewrite the committed artifact's embedded proof rows so the v1 started row
    matches the pre-embedding format, reseal internal_proof_hash, and return the
    updated stored content."""
    committed = worker._prior_extract(led.db, row)
    content = json.loads(committed["content"])
    proof = content[worker._INTERNAL_REPAIR_PROOF]
    hit = False
    for record in proof["rows"]:
        if record["artifact_id"] != started_id:
            continue
        meta = json.loads(record["meta"])
        meta.pop("protected_prior_ref", None)
        if isinstance(meta.get("provider_leaf"), dict):
            meta["provider_leaf"].pop("protected_prior_ref", None)
        record["meta"] = json.dumps(meta, ensure_ascii=False)
        hit = True
    assert hit
    meta = json.loads(committed["meta"])
    meta["internal_proof_hash"] = worker._internal_proof_hash(proof)
    stored = json.dumps(content, ensure_ascii=False)
    with led.db:
        led.db.execute("UPDATE artifacts SET content=?, meta=? WHERE artifact_id=?",
                       (stored, json.dumps(meta, ensure_ascii=False), committed["artifact_id"]))
    return stored


def _commit_run(led, row, context, result, meta, qc_id, prior, chunks):
    return worker._commit_extraction_atomic(led, row, json.dumps(result, ensure_ascii=False), context,
        meta, {'qc': qc_id, 'applied': True}, None, tuple(chunks), check_current=False,
        expected_prior=prior)


def test_retained_v1_repair_without_prior_ref_replays_under_protected_prior(routed, monkeypatch, tmp_path):
    """A retained inline v1 repair whose started row predates protected_prior_ref
    embedding must still replay when the record carries a pinned prior: v1 proofs
    never bound the reference, so an absent meta ref is not a mismatch."""
    led, row, context, result, meta, qc_id, prior, chunks, started_id, _v2_id = _protected_v1_repair_run(
        routed, monkeypatch, tmp_path)
    _downgrade_started_row(led, started_id)
    assert _commit_run(led, row, context, result, meta, qc_id, prior, chunks) == 'written'


@pytest.mark.parametrize("trigger", ["kept_prior", "qc_failed", "human_failed"])
def test_kept_prior_retention_reverifies_downgraded_v1_repair(routed, monkeypatch, tmp_path, trigger):
    """Keeping the committed result re-verifies the stored inline proof through
    the retaining_prior branch (kept_prior / qc_failed / human_failed), which
    replays the downgraded v1 repair leaf through the same path."""
    led, row, context, result, meta, qc_id, prior, chunks, started_id, _v2_id = _protected_v1_repair_run(
        routed, monkeypatch, tmp_path)
    assert _commit_run(led, row, context, result, meta, qc_id, prior, chunks) == 'written'
    stored = _downgrade_committed_proof_row(led, row, started_id)
    committed = worker._prior_extract(led.db, row)
    assert committed is not None
    assert json.loads(committed["meta"]).get("internal_proof_version") == 1
    if trigger == "kept_prior":
        row["_kept_prior"] = True
        assert worker._replace_current(led, row, stored) is True
    elif trigger == "qc_failed":
        assert worker._replace_current(led, row, stored, qc_fix={"applied": False}) is True
    else:
        assert worker._replace_current(led, row, stored,
                                       extra_meta={"human_fix": {"applied": False}}) is True


def test_v2_repair_with_tampered_prior_ref_is_rejected(routed, monkeypatch, tmp_path):
    """A v2 repair whose started row carries a protected_prior_ref that no longer
    matches the current pinned prior must fail closed at commit."""
    led, row, context, result, meta, qc_id, prior, chunks, _v1_id, v2_id = _protected_v1_repair_run(
        routed, monkeypatch, tmp_path)
    saved_row = led.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?", (v2_id,)).fetchone()
    tampered = json.loads(saved_row[0])
    tampered["protected_prior_ref"] = {"version": 1, "artifact_id": 0,
                                     "identity_sha256": "0" * 64, "source_binding": "tampered"}
    with led.db:
        led.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?",
                       (json.dumps(tampered, ensure_ascii=False), v2_id))
    assert _commit_run(led, row, context, result, meta, qc_id, prior, chunks) == 'rejected'


def test_late_protected_prior_conflict_survives_recapture_and_refuses_commit(routed, monkeypatch, tmp_path):
    """A pinned protected prior that stops resolving after dispatch must surface
    as a durable checkpoint conflict on the next capture: the commit is refused
    and the started/paid evidence rows are left untouched for a later safe path."""
    led, row, context, result, meta, qc_id, prior, chunks, _v1_id, _v2_id = _protected_v1_repair_run(
        routed, monkeypatch, tmp_path)
    prior_id = row["_protected_prior"]["artifact_id"]
    with led.db:
        led.db.execute("UPDATE artifacts SET content='{}' WHERE artifact_id=?", (prior_id,))
    before = [tuple(saved) for saved in led.db.execute("SELECT * FROM artifacts ORDER BY artifact_id")]
    saved = worker._capture_checkpoint_state(led.db, row, context)
    assert saved, "prior conflict must not silently drop checkpoint records"
    assert row.get("_checkpoint_conflict") is True
    worker._capture_checkpoint_state(led.db, row, context)
    assert row.get("_checkpoint_conflict") is True
    assert _commit_run(led, row, context, result, meta, qc_id, prior, chunks) == 'rejected'
    assert row["_commit_reject_reason"] == "commit_checkpoint"
    assert [tuple(saved) for saved in led.db.execute("SELECT * FROM artifacts ORDER BY artifact_id")] == before


def test_guarded_checkpoint_divergence_refuses_paid_dispatch(routed, monkeypatch, tmp_path):
    """A guarded persist that observes a diverged checkpoint marks the row
    _checkpoint_conflict while the protected prior still resolves; the runner's
    dispatch_current fence then refuses the next paid dispatch as
    checkpoint_unverified and no new cloud_usage evidence appears."""
    protected = {"text": "家族の発熱", "status": "past", "subject": "family",
                 "negated": False, "evidence": "家族の発熱の既往があります"}
    filler = "経過は安定しており次回診察で再評価します。"
    body = ("家族の発熱の既往があります。" + filler * 149
            + "本人の血圧120/80です。" + "内服と休養を継続してください。" * 30)

    def hook(request, answer):
        if request["reasoning"]["effort"] == "high":
            answer["vitals"] = {"sbp": 120}
            if "家族の発熱の既往" in str(request):
                answer["symptoms"].append(dict(protected))
        return answer

    led, row, context, result, meta, qc_id, prior, chunks, sends = _repair_run(
        routed, monkeypatch, tmp_path, {"sbp": 120},
        prior_content={"symptoms": [dict(protected)]}, answer_hook=hook, body=body,
        expected_sends=4)
    _, cfg, *_ = routed
    money = [tuple(saved) for saved in led.db.execute(
        "SELECT * FROM artifacts WHERE kind IN "
        "('cloud_usage_reserve','cloud_usage_result','cloud_usage_disposition') "
        "ORDER BY artifact_id")]

    key = next(iter(row["_checkpoint_identity"]))
    artifact_id = row["_checkpoint_identity"][key][0]
    with led.db:
        led.db.execute("UPDATE artifacts SET content='diverged' WHERE artifact_id=?",
                       (artifact_id,))
    accepted = worker._persist_chunks(led, row, {key: chunks.get(key)}, context,
        chunk_size=row["_chunk_size"], splits=row["_splits"], lease=None,
        guard=row["_checkpoint_guard"])
    assert accepted is False
    assert row["_checkpoint_conflict"] is True
    # The prior still resolves: refusal below comes from the dispatch fence alone.
    assert extract_llm_qc._protected_prior_current(led.db, row)

    selection, errors = cloud_profile_contract.resolve_profile(cfg, route="reextract", purpose="backlog")
    assert not errors and selection is not None
    # Neutralize unrelated admission gates so the dispatch fence is the only
    # thing that can refuse; owner_alive/deadline/tightened stay real.
    monkeypatch.setattr(cloud_policy, "setting_block_reason", lambda *_a, **_k: None)
    monkeypatch.setattr(cloud_policy, "block_reason", lambda *_a, **_k: None)
    unit = cloud_inference.CloudInferenceUnit(
        led, cfg, route="reextract", project_id=1, message_id=1, unit_key="1",
        deadline=time.monotonic() + 600,
        current=lambda: (extract_llm_qc._prior_matches(led.db, row, row.get("_expected_prior"))
                         and extract_llm_qc._protected_prior_current(led.db, row)),
        dispatch=lambda fn, **_kwargs: fn(), owner={"lease": "synthetic-conflict"},
        selection=selection,
        dispatch_current=lambda: not row.get("_checkpoint_conflict"))
    with pytest.raises(cloud_client.CloudNotSent) as refused:
        unit.guard()
    assert cloud_client.not_sent_reason(refused.value) == "checkpoint_unverified"
    assert len(sends) == 4
    assert [tuple(saved) for saved in led.db.execute(
        "SELECT * FROM artifacts WHERE kind IN "
        "('cloud_usage_reserve','cloud_usage_result','cloud_usage_disposition') "
        "ORDER BY artifact_id")] == money


def test_retained_repaired_leaf_replays_legacy_default_false_without_rebilling(routed, monkeypatch, tmp_path):
    symptoms = extract_field_validator.Validator.symptoms
    def legacy_symptoms(self, document, out):
        old = copy.deepcopy(document)
        for item in old.get('symptoms', []):
            if isinstance(item, dict) and 'negated' not in item:
                item.update(negated=False, unverified=True)
        return symptoms(self, old, out)
    with monkeypatch.context() as legacy:
        legacy.setattr(extract_field_validator.Validator, 'symptoms', legacy_symptoms)
        ledger, row, context, result, meta, qc_id, prior, chunks, sends = _repair_run(
            routed, monkeypatch, tmp_path, {'sbp': 120})
    assert len(sends) == 2
    money = [tuple(saved) for saved in ledger.db.execute("SELECT * FROM artifacts WHERE kind IN "
        "('cloud_usage_reserve','cloud_usage_result','cloud_usage_disposition') ORDER BY artifact_id")]
    _, saved = worker._saved_chunk_state(ledger.db, row, context, chunk_size=row['_chunk_size'])
    assert saved and saved[0].repair_proof is not None
    assert worker._commit_extraction_atomic(ledger, row, json.dumps(result, ensure_ascii=False), context,
        meta, {'qc': qc_id, 'applied': True}, None, tuple(chunks), check_current=False,
        expected_prior=prior) == 'written'
    assert len(sends) == 2
    assert [tuple(saved) for saved in ledger.db.execute("SELECT * FROM artifacts WHERE kind IN "
        "('cloud_usage_reserve','cloud_usage_result','cloud_usage_disposition') ORDER BY artifact_id")] == money


def _resume_under_new_prior(routed, monkeypatch, led, body, source_id, prior_a_ref,
                            prior_b_content, sends, *, add_prior=True):
    """Optionally add a newer valid prior B on the same source, re-prepare, and
    run one engine pass over the persisted checkpoint state. With
    ``add_prior=False`` the same prior stays current — the positive control
    proving this fixture can still dispatch a repair when the basis is
    unchanged, so a refusal under B is attributable to the basis swap alone."""
    _, cfg, *_ = routed
    if add_prior:
        # A newer extract artifact on an older public inference version is not a
        # current extraction, so the QC-flagged pending route and frame stay
        # bound to prior A — but _prior_extract still resolves it as the newest
        # source-bound extract, making it the protected prior B.
        prior_b_id = _extract_artifact(led, 1, prior_b_content, _hash(led))
        with led.db:
            saved_meta = led.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?",
                                        (prior_b_id,)).fetchone()
            meta_b = json.loads(saved_meta[0])
            meta_b["inference_engine_version"] = "0.1"
            led.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?",
                           (json.dumps(meta_b, ensure_ascii=False), prior_b_id))
    with led.db:
        # The previous pass's claim lease is still live; expire it the way a
        # later run_pending pass would see it after the lease runs out.
        led.db.execute("UPDATE fetch_jobs SET next_try=0 "
                       "WHERE kind='extract_claim' AND message_id=1")
    rows, _ = worker._select_pending(led, 1, None, None, False)
    jobs, _, blocked = worker._prepare_jobs(led, rows, ("", "gpt-6-luna"), False, allow_cloud=False)
    assert not blocked and len(jobs) == 1
    row, context, _, hints, qc = jobs[0]
    context = _use_legacy_frame(led, row)
    assert row.get("_protected_prior_ref") is not None
    if add_prior:
        assert row["_protected_prior_ref"] != prior_a_ref
    else:
        assert row["_protected_prior_ref"] == prior_a_ref
    selection, errors = cloud_profile_contract.resolve_profile(cfg, route="reextract", purpose="backlog")
    assert not errors and selection is not None
    row["_provider_contract"] = cloud_inference.cloud_provider_contract(selection=selection)
    row["_target"] = ("", selection["model"])
    row["_proof_vital_policy"] = None
    lease = worker._claim(led, row)
    saved = worker._capture_checkpoint_state(led.db, row, context)
    real_client = worker.openai_client.OpenAIClient

    class Client(real_client):
        def request(self, method, request, timeout, **_kwargs):
            sends.append(request["model"])
            answer = {"symptoms": [{"text": text, "status": "ongoing", "subject": "patient",
                                    "evidence": text} for text in ("発熱", "咳")]}
            if request["reasoning"]["effort"] == "high":
                answer["vitals"] = {"sbp": 120}
                answer["symptoms"].append({"text": "家族の発熱", "status": "past",
                    "subject": "family", "negated": False,
                    "evidence": "家族の発熱の既往があります"})
            usage = {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}}
            return 200, {}, json.dumps({"status": "completed", "model": self.model,
                "service_tier": "default",
                "output": [{"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": json.dumps(answer, ensure_ascii=False)}]}],
                "usage": usage}).encode()

    monkeypatch.setattr(worker.openai_client, "OpenAIClient", Client)
    deadline = time.monotonic() + 600
    provider = cloud_inference.CloudInferenceUnit(led, cfg, route="reextract", project_id=1,
        message_id=1, unit_key="1", deadline=deadline,
        current=lambda: worker._owns_current_source(led, row, lease),
        dispatch=lambda fn, **_kwargs: fn(), owner={"lease": lease}, selection=selection)
    chunks, meta = {}, {}

    def checkpoint(key, value):
        accepted = worker._persist_chunks(led, row, {key: value}, context,
            chunk_size=row["_chunk_size"], splits=row["_splits"],
            lease=lease, guard=row["_checkpoint_guard"])
        if accepted and isinstance(value, worker._EvidenceLeaf):
            identity = row["_checkpoint_identity"].get(key)
            value.quality_started_id = identity[0] if identity is not None else None
        return accepted

    with legacy_cloud_routes():
        result = worker.llm_extract(body, context=context, hints=hints, deadline=deadline,
            meta_out=meta, posted_at=row["posted_at"], chunks_in=saved, chunks_out=chunks,
            feedback=qc["notes"], quality_qc_src=source_id, on_chunk=checkpoint,
            chunk_size=row["_chunk_size"], provider=provider,
            medication_hints=worker._frame_medications(row),
            protected_prior=mcs_util.loads_dict(row["_protected_prior"]["content"]),
            protected_prior_ref=row.get("_protected_prior_ref"),
            resume_refused=row.get("_resume_refused"))
    return result, row


def _quality_rows(led, status):
    return [item["artifact_id"] for item in
            led.artifacts("extract_llm_chunk", project_id=1, message_id=1)
            if json.loads(item["meta"]).get("quality_status") == status]


_PROTECTED_B_BODY = ("本人に発熱と咳があります。家族の発熱の既往があります。"
                     "本人の血圧120/80です。")
_PROTECTED_ITEM = {"text": "家族の発熱", "status": "past", "subject": "family",
                   "negated": False, "evidence": "家族の発熱の既往があります"}


def _evidence_dir():
    import os
    from pathlib import Path
    out = os.environ.get("MCS_TASK83_EVIDENCE_DIR")
    return Path(out) if out else None


def _dump_evidence(name, payload):
    """Persist RED/GREEN evidence (sends, reserve/result rows, asserts) for
    review — never just the xfail marker."""
    out = _evidence_dir()
    if out is None:
        return
    out.mkdir(parents=True, exist_ok=True)
    (out / name).write_text(json.dumps(payload, indent=2, sort_keys=True,
                                     default=str))


def _money_rows(led):
    return [list(row) for row in led.db.execute(
        "SELECT * FROM artifacts WHERE kind IN "
        "('cloud_usage_reserve','cloud_usage_result','cloud_usage_disposition') "
        "ORDER BY artifact_id")]


def test_pending_checkpoint_under_superseded_prior_must_defer(routed, monkeypatch, tmp_path):
    """A real pending checkpoint plus its paid first-response origin saved under
    prior A must not dispatch a repair once a newer valid prior B is current:
    the live-resume admission refuses the job-wide resume, keeps the old
    evidence, adds no repair send or started row, and defers fixed."""
    min_repair_s = extract_llm_engine._MIN_REPAIR_S
    led, row, context, result, meta, qc_id, prior, chunks, sends = _repair_run(
        routed, monkeypatch, tmp_path, {"sbp": 120},
        prior_content={"symptoms": [dict(_PROTECTED_ITEM)]},
        body=_PROTECTED_B_BODY, expected_sends=1, pending_only=True)
    # pending_only parked _MIN_REPAIR_S at 10**9 for the first pass only —
    # restore it so the second pass's budget is real and only the prior swap
    # can deny the repair.
    monkeypatch.setattr(extract_llm_engine, "_MIN_REPAIR_S", min_repair_s)
    prior_a_ref = row["_protected_prior_ref"]
    source_id = row["_protected_prior"]["artifact_id"]
    assert prior_a_ref is not None
    pending_before = _quality_rows(led, "pending")
    assert pending_before and not _quality_rows(led, "started")
    money_before = _money_rows(led)
    prior_b = {"symptoms": [dict(_PROTECTED_ITEM)], "summary": "合成の要約B"}
    result2, _row2 = _resume_under_new_prior(
        routed, monkeypatch, led, _PROTECTED_B_BODY, source_id, prior_a_ref,
        prior_b, sends)
    evidence = {
        "sends": list(sends), "money_before": money_before,
        "money_after": _money_rows(led),
        "pending_before": pending_before,
        "pending_after": _quality_rows(led, "pending"),
        "started_after": _quality_rows(led, "started"),
        "result2": "deferred" if result2 is extract_llm_engine._DEFERRED
                   else type(result2).__name__,
    }
    _dump_evidence("pending-prior-basis.json", evidence)
    # Old evidence must be preserved either way (new rows may be appended).
    assert set(pending_before) <= set(_quality_rows(led, "pending"))
    assert not _quality_rows(led, "started")
    assert len(sends) == 1, f"repair dispatched under prior B: {evidence}"
    assert result2 is extract_llm_engine._DEFERRED, evidence


def test_pending_checkpoint_under_same_prior_still_dispatches(routed, monkeypatch, tmp_path):
    """Positive control for the prior-basis RED: with the prior unchanged the
    same persisted pending checkpoint still earns its single repair dispatch —
    proving the fixture can send and that only the A→B swap denies it."""
    min_repair_s = extract_llm_engine._MIN_REPAIR_S
    led, row, context, result, meta, qc_id, prior, chunks, sends = _repair_run(
        routed, monkeypatch, tmp_path, {"sbp": 120},
        prior_content={"symptoms": [dict(_PROTECTED_ITEM)]},
        body=_PROTECTED_B_BODY, expected_sends=1, pending_only=True)
    monkeypatch.setattr(extract_llm_engine, "_MIN_REPAIR_S", min_repair_s)
    prior_a_ref = row["_protected_prior_ref"]
    source_id = row["_protected_prior"]["artifact_id"]
    assert len(sends) == 1
    result2, _row2 = _resume_under_new_prior(
        routed, monkeypatch, led, _PROTECTED_B_BODY, source_id, prior_a_ref,
        None, sends, add_prior=False)
    _dump_evidence("pending-same-prior-control.json", {
        "sends": list(sends),
        "result2": "deferred" if result2 is extract_llm_engine._DEFERRED
                   else type(result2).__name__})
    assert len(sends) == 2, "same-prior pending repair did not dispatch"
    assert result2 is not extract_llm_engine._DEFERRED


def test_started_checkpoint_under_superseded_prior_holds_without_redispatch(routed, monkeypatch, tmp_path):
    """Control: a started checkpoint at rest under prior A keeps its state and
    is not re-dispatched when prior B becomes current. Its recorded basis no
    longer matches the prepared basis, so live admission refuses before any
    rewrite — the row stays started, no new paid call, fixed defer."""
    original_prompt = extract_llm_engine._repair_prompt
    led, row, context, result, meta, qc_id, prior, chunks, sends = _repair_run(
        routed, monkeypatch, tmp_path, {"sbp": 120},
        prior_content={"symptoms": [dict(_PROTECTED_ITEM)]},
        body=_PROTECTED_B_BODY, expected_sends=1, crash_after_started=True)
    monkeypatch.setattr(extract_llm_engine, "_repair_prompt", original_prompt)
    assert result is None and len(sends) == 1
    prior_a_ref = row["_protected_prior_ref"]
    source_id = row["_protected_prior"]["artifact_id"]
    started_before = _quality_rows(led, "started")
    assert started_before and _quality_rows(led, "pending")
    prior_b = {"symptoms": [dict(_PROTECTED_ITEM)], "summary": "合成の要約B"}
    result2, _row2 = _resume_under_new_prior(
        routed, monkeypatch, led, _PROTECTED_B_BODY, source_id, prior_a_ref,
        prior_b, sends)
    assert len(sends) == 1
    assert result2 is extract_llm_engine._DEFERRED
    assert set(started_before) <= set(_quality_rows(led, "started"))
    assert _quality_rows(led, "started") == started_before

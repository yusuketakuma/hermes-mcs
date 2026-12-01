"""T18 — the unified self-correcting inference pipeline minted as v4.

Synthetic-only: temp Ledger, fake local LLM/Jev, no network. Covers
stage receipts S1–S8, the PASS-only read model boundary, generation
fencing, diagnostic (non-PASS) separation, pre-reserved repair, and
the finite retirement manifest.
"""
from semantic_testkit import stage_ledger
import extract_llm_engine
import extract_llm_runner
import semantic_fact_stages
import semantic_job_assessment
import semantic_job_promotion
import semantic_job_run
import semantic_job_summary
import semantic_summary_stages
import semantic_drain
import semantic_store
import json
import time

import pytest

import extract_llm
import cloud_inference
import semantic_publication as v4
import semantic_conversion as cohort
from inference_version import CURRENT_VERSION, VERSION_KEY
from extraction_predicates import current_fact_pred
from semantic_policy import KIND_FACT_REPAIR
from semantic_projection import PROJECTION_VERSION
import semantic_projection_provenance
from semantic_testkit import (_AuditFailJev, _cfg, _drain, _ledger,
                              _message, _PassJev, _patient, _seeded_two)

NOW = time.time()


def _rows(db, kind, mid):
    return db.db.execute(
        "SELECT artifact_id,content,meta FROM artifacts WHERE kind=? "
        "AND message_id=? ORDER BY artifact_id", (kind, mid)).fetchall()


def _fp(db, mid=1):
    return semantic_store.thread_bundle(db.db, 1, mid)["source_fingerprint"]


def test_v4_pass_publishes_read_model_and_stage_ledger(tmp_path):
    """A canonical drain reaching PASS mints a semantic_facts_v4 row
    bound to the audited doc_hash, with S1–S8 receipts persisted."""
    db = _seeded_two(tmp_path)
    try:
        out = _drain(db, jev=_PassJev())
        assert out["done"] == 1 and not out["failed"]
        fp = _fp(db)
        for mid in (1, 2):
            v4rows = _rows(db, v4.KIND_V4, mid)
            assert len(v4rows) == 1
            meta = json.loads(v4rows[0]["meta"])
            assert meta["engine_version"] == 4
            assert meta["extract_version"] == 4
            assert meta["doc_hash"]
            assert meta["fingerprint"] == fp
            # v4 content is the same audited projection the legacy
            # shape carries — identical canonical fact ids
            proj = json.loads(_rows(db, "canonical_projection",
                                    mid)[0]["content"])
            v4doc = json.loads(v4rows[0]["content"])
            assert [f["fact_id"] for f in v4doc["canonical_facts"]] \
                == [f["fact_id"] for f in proj["canonical_facts"]]
            stages = {s["stage"]: s["status"] for s in
                      stage_ledger(db, mid, fp)}
            for s in ("s0_prep", "s1_extract", "s2_fact_audit",
                      "s5_projection", "s6_summary", "s7_summary_audit",
                      "s8_publish"):
                assert s in stages, stages
            assert stages["s8_publish"] == "PASS"
        # no diagnostic rows on a clean run
        assert not _rows(db, v4.KIND_V4_DIAG, 1)
    finally:
        db.close()


def test_nonpass_leaves_diagnostic_only(tmp_path):
    """A NEEDS_REVIEW generation writes a v4_diagnostic receipt and NO
    semantic_facts_v4 row — and the shared read predicate can never
    select the diagnostic."""
    db = _seeded_two(tmp_path)
    try:
        _drain(db, jev=_AuditFailJev(
            choice_map={f"has_{c}": "absent"
                        for c in
                        __import__("semantic_facts").MANDATORY_CATEGORIES}
            | {"has_medication": "present"}))
        # no v4 read-model row for either target
        for mid in (1, 2):
            assert not _rows(db, v4.KIND_V4, mid)
        # the member processed first (mid=1) left a durable diagnostic
        diags = _rows(db, v4.KIND_V4_DIAG, 1)
        assert diags
        content = json.loads(diags[-1]["content"])
        assert content["status"] in ("NEEDS_REVIEW", "PENDING")
        # the diagnostic kind is not reachable through the shared
        # current-fact predicate at all
        sel = db.db.execute(
            f"""SELECT a.artifact_id FROM artifacts a
                JOIN messages m ON m.message_id=a.message_id
                WHERE a.kind='v4_diagnostic'
                  {current_fact_pred('a', 'm')}""").fetchall()
        assert sel == []
    finally:
        db.close()


def test_repair_receipt_reserved_before_dispatch(tmp_path):
    """S3: the 'started' repair receipt lands BEFORE repair_facts_v2
    runs — a seeded started receipt permanently consumes the dispatch
    (a crash never earns a second repair)."""
    db = _seeded_two(tmp_path)
    try:
        fp = _fp(db)
        calls = []
        real = __import__("semantic_extraction").repair_facts_v2

        def spied(*a, **k):
            import semantic_transport
            assert semantic_transport._inference_purpose.get() == 'quality_repair'
            assert json.loads(_rows(db, KIND_FACT_REPAIR, 1)[-1]['content'])['status'] == 'started'
            calls.append(1)
            return real(*a, **k)

        import semantic_extraction
        orig = semantic_extraction.repair_facts_v2
        semantic_extraction.repair_facts_v2 = spied
        try:
            _drain(db, jev=_AuditFailJev(
                choice_map={
                    f"has_{c}": "absent"
                    for c in __import__(
                        "semantic_facts").MANDATORY_CATEGORIES}
                | {"has_medication": "present"}))
        finally:
            semantic_extraction.repair_facts_v2 = orig
        assert calls                          # repair ran once
        repairs = _rows(db, KIND_FACT_REPAIR, 1)
        statuses = [json.loads(r["content"]).get("status")
                    for r in repairs]
        assert statuses[0] == "started"       # reservation precedes
        stage_seq = [s["stage"] + ":" + s["status"]
                     for s in stage_ledger(db, 1, fp)]
        assert "s3_repair:reserved" in stage_seq
        assert stage_seq.index("s3_repair:reserved") < \
            stage_seq.index("s3_repair:completed")

        # crash simulation: the 'started' receipt survives — a second
        # drain never calls repair again even though NEEDS_REVIEW stays
        calls.clear()
        semantic_extraction.repair_facts_v2 = spied
        try:
            _drain(db, jev=_AuditFailJev(
                choice_map={
                    f"has_{c}": "absent"
                    for c in __import__(
                        "semantic_facts").MANDATORY_CATEGORIES}
                | {"has_medication": "present"}))
        finally:
            semantic_extraction.repair_facts_v2 = orig
        assert calls == []                    # dispatch was consumed
    finally:
        db.close()


def test_repair_answer_record_keeps_answers_up_to_their_reservation_bound(monkeypatch):
    """A repair answer is kept as evidence up to its own reservation's read bound, never past it."""
    import cloud_client
    import hashlib
    import semantic_transport

    owner = {'semantic_target_id': 1}
    receipt = {'reservation_id': 'r' * 32, 'unit_key': 'semantic:synthetic', 'owner': owner, 'max_tokens': 1}
    monkeypatch.setattr(semantic_transport, 'inference_contract', lambda: {'synthetic': True})
    monkeypatch.setattr(semantic_transport, 'inference_receipt', lambda: dict(receipt))
    bound = cloud_client.response_limit(1)
    at_bound = 'a' * bound
    assert semantic_transport.repair_answer_record('prompt', at_bound, set()) == {
        'text': at_bound, 'prompt_sha256': hashlib.sha256(b'prompt').hexdigest(),
        'reservation_id': 'r' * 32, 'contract': {'synthetic': True},
        'unit_key': 'semantic:synthetic', 'owner': owner}
    assert semantic_transport.repair_answer_record('prompt', at_bound + 'a', set()) is None
    assert semantic_transport.repair_answer_record('prompt', at_bound, {'r' * 32}) is None
    for max_tokens in (None, True, 0, '1'):
        receipt['max_tokens'] = max_tokens
        assert semantic_transport.repair_answer_record('prompt', 'a', set()) is None
    receipt.pop('max_tokens')
    assert semantic_transport.repair_answer_record('prompt', 'a', set()) is None


@pytest.mark.parametrize('long_answer', [False, True])
def test_repaired_projection_replays_bound_answers_and_rejects_tampering(tmp_path, monkeypatch, long_answer):
    """A cloud answer over 256KiB (read whole by the transport) replays like any other."""
    import bounded_http
    import copy
    import hashlib
    import mcs_util
    import semantic_extraction
    import semantic_facts
    import semantic_transport
    from inference_dependency_loss import source_binding
    from semantic_testkit import facts_llm

    db = _seeded_two(tmp_path)
    try:
        bundle = semantic_store.thread_bundle(db.db, 1, 1)
        member = next(m for m in bundle['members'] if m['message_id'] == 1)
        fp, policy = bundle['source_fingerprint'], 'synthetic-policy'
        local = facts_llm([])

        def observed(prompt):
            semantic_transport._record_inference('local')
            return local(prompt)

        original = semantic_extraction.extract_facts_v2(
            observed, member, ledger=db, project_id=1, source_fingerprint=fp)['doc']
        common = {VERSION_KEY: CURRENT_VERSION, 'fingerprint': fp, 'policy_fingerprint': policy}
        original_meta = {**common, 'provider_provenance': {'version': 1, 'stage': 'facts',
            'providers': ['local'], 'complete': True, 'result_hash': mcs_util.payload_hash(original),
            'source_fingerprint': fp, 'policy_fingerprint': policy, 'target_revision': member['revision']}}
        original_id = db.artifact_add('semantic_facts_v2', json.dumps(original), project_id=1,
                                      message_id=1, meta=original_meta)
        original_hash = semantic_facts.doc_hash(original)
        audit = {'status': 'NEEDS_REVIEW', 'evaluated': True,
                 'findings': [{'code': 'source_fact_coverage_missing'}], 'fact_verdicts': {}}
        audit_id = db.artifact_add('semantic_facts_audit', json.dumps(audit), project_id=1, message_id=1,
            meta={**common, 'doc_hash': original_hash, 'jev_provenance': {
                  'version': 1, 'stage': 'fact_audit', 'doc_hash': original_hash, 'outcome': 'done',
                  'result_hash': mcs_util.payload_hash(audit), 'document_hash': mcs_util.payload_hash(original)}})
        started = db.artifact_add(KIND_FACT_REPAIR, json.dumps({'status': 'started', 'rejected': {}}),
                                  project_id=1, message_id=1, meta={**common, 'doc_hash': original_hash})
        text = facts_llm([])('synthetic')
        if long_answer:
            text += ' ' * bounded_http.MAX_RESPONSE_BYTES
        prompts = []

        def answer(prompt):
            prompts.append(prompt)
            return text

        repaired = semantic_extraction.repair_facts_v2(answer, member, original, {}, coverage_missing=True)
        assert repaired['repaired'] and len(prompts) == 1
        rid = 'a' * 32
        reserve_id = db.artifact_add('cloud_usage_reserve', '{}', project_id=1, message_id=1,
                                     meta={'reservation_id': rid})
        binding = source_binding(db.db, 1, 1)
        owner = {'semantic_target_id': 1, 'semantic_thread_root': 1, 'semantic_phase': 'facts',
                 'semantic_source': mcs_util.payload_hash([(1, binding)]), 'semantic_generation': 'synthetic'}
        contract = {'backend': 'openai', 'model': 'synthetic-sol', 'prompt': 'synthetic-contract'}
        answer_record = {'text': text, 'prompt_sha256': hashlib.sha256(prompts[0].encode()).hexdigest(),
                         'reservation_id': rid, 'unit_key': 'semantic:synthetic', 'owner': owner,
                         'contract': contract}
        evidence = {'version': 1, 'original_artifact_id': original_id, 'audit_artifact_id': audit_id,
                    'started_artifact_id': started, 'source_binding': binding, 'target_revision': member['revision'],
                    'original_doc_hash': original_hash, 'repaired_doc_hash': semantic_facts.doc_hash(repaired['doc']),
                    'coverage_missing': True, 'answers': [answer_record]}
        completed = {'repaired': True, 'rejected': {}, 'owner_chunk_ids': repaired['owner_chunk_ids'],
                     'repaired_fact_ids': repaired['repaired_fact_ids'], '__mcs_internal_proof_v1': evidence}
        completed_id = db.artifact_add(KIND_FACT_REPAIR, json.dumps(completed), project_id=1, message_id=1,
                                       meta=common)
        saved = db.db.execute('SELECT content,meta FROM artifacts WHERE artifact_id=?', (completed_id,)).fetchone()
        assert text not in saved['meta']
        assert json.loads(saved['content'])['__mcs_internal_proof_v1']['answers'][0]['text'] == text
        allowed = [True]

        def verify(_db, **kw):
            if (not allowed[0] or kw['reservation_artifact_id'] != reserve_id or kw['reservation_id'] != rid
                    or kw['prompt'] != prompts[0] or kw['answer_text'] != text or kw['owner'] != owner):
                raise ValueError('synthetic-receipt-invalid')
            return {}

        monkeypatch.setattr(cloud_inference, 'verify_cloud_repair_evidence', verify)
        result_meta = {**common, 'repaired': True, 'repair_artifact_id': completed_id}
        proof = semantic_projection_provenance._repaired_projection_producer(db.db, 1, 1, fp, policy, member, repaired['doc'], result_meta)
        assert proof['providers'] == ['local', 'openai'] and proof['repair'][0]['reservation_id'] == rid
        allowed[0] = False
        assert semantic_projection_provenance._repaired_projection_producer(db.db, 1, 1, fp, policy, member, repaired['doc'], result_meta) is None
        allowed[0] = True
        for key, value in [('source_binding', 'wrong-source'), ('target_revision', 'wrong-revision'),
                           ('original_doc_hash', 'wrong-original'), ('repaired_doc_hash', 'wrong-result'),
                           ('audit_artifact_id', started), ('started_artifact_id', audit_id)]:
            changed = copy.deepcopy(completed)
            changed['__mcs_internal_proof_v1'][key] = value
            db.db.execute('UPDATE artifacts SET content=? WHERE artifact_id=?', (json.dumps(changed), completed_id))
            assert semantic_projection_provenance._repaired_projection_producer(db.db, 1, 1, fp, policy, member, repaired['doc'], result_meta) is None
        completed['__mcs_internal_proof_v1']['answers'][0]['text'] += 'changed'
        db.db.execute('UPDATE artifacts SET content=? WHERE artifact_id=?', (json.dumps(completed), completed_id))
        assert semantic_projection_provenance._repaired_projection_producer(db.db, 1, 1, fp, policy, member, repaired['doc'], result_meta) is None
    finally:
        db.close()


def test_fact_repair_long_answer_is_recorded_by_the_fact_stage(tmp_path, monkeypatch):
    """A fact-repair cloud answer over 256KiB is kept as evidence by the stage itself.

    The fact audit finds a missing source fact and the stage dispatches its
    one coverage repair; the answer, longer than the default read bound but
    within its reservation's, is recorded on the completed repair, so the
    repaired document's producer replays and a later pass does not stop on
    ``fact_repaired_producer_unverified``."""
    import bounded_http
    import mcs_util
    import semantic_facts
    import semantic_policy
    import semantic_transport
    from inference_dependency_loss import source_binding
    from semantic_testkit import _canonical_cfg, _FakeJev

    first, second = "本人は朝の架空資料を希望します。", "本人は夕方の架空資料も希望します。"

    def preference(quote):
        return {"kind": "preference", "statement": quote, "subject_role": "patient",
                "polarity": "affirmed", "epistemic": "reported", "workflow_status": "reported",
                "evidence_quote": quote}

    class CoverageJev(_FakeJev):
        def __init__(self):
            super().__init__(choice_map={"has_" + category: "present" if category == "preference"
                                         else "absent" for category in semantic_facts.MANDATORY_CATEGORIES})

        def evaluate(self, state, questions, deadline):
            if "source_fact_coverage" in questions:
                statements = [row["text"] for row in state["context"]]
                self.choice_map["source_fact_coverage"] = "complete" if second in statements else "missing"
            return super().evaluate(state, questions, deadline)

    db = _ledger(tmp_path)
    _patient(db)
    db.save_messages([_message(1, body=first + second)])
    bundle = semantic_store.thread_bundle(db.db, 1, 1, [1])
    member = bundle["members"][0]
    fp = bundle["source_fingerprint"]
    scfg, errors = semantic_policy.semantic_config(_canonical_cfg())
    assert not errors
    policy = semantic_policy.policy_fingerprint(scfg)
    contract = {"backend": "openai", "model": "synthetic-sol", "prompt": "synthetic-contract"}
    state = {"requests": [], "receipt": None, "repairs": 0}

    def model(prompt):
        presence = dict.fromkeys(semantic_facts.MANDATORY_CATEGORIES, "none")
        presence["preference"] = "one"
        repair = semantic_transport._inference_purpose.get() == "quality_repair"
        value = json.dumps({"facts": [preference(first)] + ([preference(second)] if repair else []),
                            "category_presence": presence}, ensure_ascii=False)
        if not repair:
            semantic_transport._record_inference("local")
            return value
        state["repairs"] += 1
        value += " " * bounded_http.MAX_RESPONSE_BYTES
        rid = "b" * 32
        reserve_id = db.artifact_add("cloud_usage_reserve", "{}", project_id=1, message_id=1,
                                     meta={"reservation_id": rid})
        owner = {"semantic_target_id": 1, "semantic_thread_root": 1, "semantic_phase": "facts",
                 "semantic_generation": "synthetic",
                 "semantic_source": mcs_util.payload_hash([(1, source_binding(db.db, 1, 1))])}
        state.update(reserve_id=reserve_id, prompt=prompt, answer=value, owner=owner,
                     receipt={"reservation_id": rid, "unit_key": "semantic:synthetic", "owner": owner,
                              "max_tokens": 32768})
        state["requests"].append(rid)
        semantic_transport._record_inference("openai")
        return value

    def verify(_db, **kwargs):
        if (kwargs["reservation_artifact_id"] != state.get("reserve_id")
                or kwargs["prompt"] != state.get("prompt") or kwargs["answer_text"] != state.get("answer")
                or kwargs["owner"] != state.get("owner") or kwargs["contract"] != contract):
            raise ValueError("synthetic-receipt-invalid")
        return {}

    monkeypatch.setattr(cloud_inference, "verify_cloud_repair_evidence", verify)
    monkeypatch.setattr(semantic_transport, "inference_requests", lambda: list(state["requests"]))
    monkeypatch.setattr(semantic_transport, "inference_receipt", lambda: state["receipt"])
    monkeypatch.setattr(semantic_transport, "inference_contract", lambda: (
        contract if semantic_transport._inference_purpose.get() == "quality_repair" else None))
    try:
        stage = semantic_drain._fact_stage(db, scfg, member, 1, 1, fp, policy, CoverageJev(), model,
                                           time.monotonic() + 600)
        assert stage["outcome"] is None and state["repairs"] == 1
        assert stage["v2_doc"]["coverage"]["status"] == "complete"
        assert len(state["answer"].encode("utf-8")) > bounded_http.MAX_RESPONSE_BYTES
        completed = _rows(db, KIND_FACT_REPAIR, 1)[-1]
        evidence = json.loads(completed["content"])["__mcs_internal_proof_v1"]
        assert [answer["text"] for answer in evidence["answers"]] == [state["answer"]]
        repaired = semantic_store.current_artifact(db.db, "semantic_facts_v2", 1, fp)
        assert repaired["content"] == stage["v2_doc"] and repaired["meta"]["repaired"] is True
        assert repaired["meta"]["repair_artifact_id"] == completed["artifact_id"]
        proof = semantic_projection_provenance._repaired_projection_producer(db.db, 1, 1, fp, policy, member,
                                                 repaired["content"], repaired["meta"])
        assert proof is not None and proof["providers"] == ["local", "openai"]
        assert [item["reservation_id"] for item in proof["repair"]] == ["b" * 32]
        # A later pass under a cloud contract reads the repaired document back.
        monkeypatch.setattr(semantic_transport, "inference_contract", lambda: contract)
        early, _, _ = semantic_fact_stages._fact_v2_document(
            db, member, 1, 1, fp, policy, "canonical", None, None, time.monotonic() + 60)
        assert (early or {}).get("diagnostic_reason") != "fact_repaired_producer_unverified"
    finally:
        db.close()


@pytest.mark.parametrize('previous_contract,expected_hold', [(None, True), ('old', True), ('current', False)])
def test_repaired_document_does_not_revive_spent_repair_for_a_new_profile(
        monkeypatch, previous_contract, expected_hold):
    from types import SimpleNamespace
    import semantic_facts
    import semantic_transport

    document = {'synthetic': True}
    previous = {'content': document, 'meta': {'repaired': True}}
    monkeypatch.setattr(semantic_drain, 'current_artifact', lambda *_: previous)
    monkeypatch.setattr(semantic_fact_stages, 'current_artifact', semantic_drain.current_artifact)
    for _module in (semantic_job_run, semantic_job_assessment, semantic_job_summary, semantic_job_promotion):
        monkeypatch.setattr(_module, 'current_artifact', semantic_drain.current_artifact)
    monkeypatch.setattr(semantic_summary_stages, 'current_artifact', semantic_drain.current_artifact)
    monkeypatch.setattr(semantic_facts, 'cached_facts_plan', lambda *_: (previous, True, False))
    monkeypatch.setattr(semantic_transport, 'inference_contract', lambda: 'current')
    proof = None if previous_contract is None else {'base': [{'contract': previous_contract}]}
    monkeypatch.setattr(v4, '_repaired_projection_producer', lambda *_: proof)
    early, found, _ = semantic_drain._fact_v2_document(
        SimpleNamespace(db=object()), {}, 1, 1, 'fp', 'policy', 'shadow', None, None, 1)
    if expected_hold:
        assert early['outcome'] == 'incomplete' and found is None
    else:
        assert early is None and found == document


def _seed_legacy_and_v4(db, mid=1):
    """A message with a current extract_llm row, a canonical_projection
    row, and a PASS v4 row — the precedence fixture."""
    h = db.db.execute(
        "SELECT content_hash FROM messages WHERE message_id=?",
        (mid,)).fetchone()[0]
    for kind, ver in (("extract_llm", 3), ("canonical_projection", None),
                      (v4.KIND_V4, 4)):
        meta = {VERSION_KEY: CURRENT_VERSION, "hash": h}
        if kind in ("canonical_projection", v4.KIND_V4):
            meta["projection_version"] = PROJECTION_VERSION
        if ver == 4:
            meta.update({"engine_version": 4, "extract_version": 4,
                         "doc_hash": "d"})
        elif ver:
            meta["extract_version"] = ver
        db.artifact_add(kind, json.dumps(
            {"meds": [], "canonical_facts": [
                {"fact_id": f"from-{kind}",
                 "kind": "medication_event",
                 "validation_status": "verified"}]},
            ensure_ascii=False),
            project_id=1, message_id=mid, meta=meta)
    return h


def test_v4_outranks_legacy_and_projection(tmp_path):
    db = _ledger(tmp_path)
    _patient(db)
    db.save_messages([_message(1, body="synthetic")], project_id=1)
    try:
        _seed_legacy_and_v4(db)
        picked = db.db.execute(f"""
          SELECT a.kind, a.content FROM artifacts a
          JOIN messages m ON m.message_id=a.message_id
          WHERE a.kind IN ('extract_llm','canonical_projection',
                           'semantic_facts_v4')
            AND a.message_id=1 {current_fact_pred('a', 'm')}
        """).fetchall()
        assert [r["kind"] for r in picked] == ["semantic_facts_v4"]
        assert json.loads(picked[0]["content"])["canonical_facts"][0][
            "fact_id"] == "from-semantic_facts_v4"
        # bare qc_source_id with version=4 can never reach this kind
        from extraction_predicates import qc_source_id
        legacy = db.db.execute(
            f"SELECT {qc_source_id('m', version=4)} FROM messages m "
            "WHERE m.message_id=1").fetchone()[0]
        assert legacy is None
    finally:
        db.close()


def test_delayed_v3_writer_is_fenced(tmp_path):
    """Once v4 covers a source revision, a late extract_llm write for
    that hash is refused — not merely shadowed."""
    db = _ledger(tmp_path)
    _patient(db)
    db.save_messages([_message(1, body="synthetic")], project_id=1)
    try:
        _seed_legacy_and_v4(db)
        row = db.db.execute(
            "SELECT message_id,content_hash FROM messages "
            "WHERE message_id=1").fetchone()
        ok = extract_llm._replace_current(
            db, dict(row), json.dumps({"meds": [], "symptoms": []}))
        assert ok is False
        kinds = {r["kind"] for r in db.db.execute(
            "SELECT kind FROM artifacts WHERE message_id=1")}
        assert kinds == {"extract_llm", "canonical_projection",
                         "semantic_facts_v4"}
        assert db.db.execute(
            "SELECT COUNT(*) FROM artifacts WHERE kind='extract_llm' "
            "AND message_id=1").fetchone()[0] == 1
    finally:
        db.close()


def test_extract_admission_defaults_to_zero_under_v4(tmp_path, monkeypatch):
    """Under fact_source=canonical with no cohort, run_pending admits
    nothing — historical new inference is off by default."""
    db = _ledger(tmp_path)
    _patient(db)
    db.save_messages([_message(1, body="synthetic backlog")],
                     project_id=1)
    try:
        monkeypatch.setattr(extract_llm, "_llm_call",
                            lambda *a, **k: (_ for _ in ()).throw(
                                AssertionError("llm called")))
        monkeypatch.setattr(extract_llm_engine, '_llm_call', extract_llm._llm_call)
        monkeypatch.setattr(extract_llm_runner, '_llm_call', extract_llm._llm_call)
        res = extract_llm.run_pending(db, limit=5, budget_s=5,
                                      admitted_ids=set())
        assert res["done"] == 0 and res["failed"] == 0
        # Conversion manifests belong to v4; they never reopen v3.
        cohort.declare_cohort(
            db, "c1", [{"message_id": 1,
                        "content_hash": db.db.execute(
                            "SELECT content_hash FROM messages "
                            "WHERE message_id=1").fetchone()[0]}],
            {"items": 1}, NOW + 3600)
        assert cohort.active_legacy_admissions(db, NOW) == set()
        # an expired cohort admits nothing again
        assert cohort.active_legacy_admissions(db, NOW + 7200) == set()
    finally:
        db.close()


def test_cohort_schedules_bounded_and_restart_safe(tmp_path):
    db = _ledger(tmp_path)
    _patient(db)
    db.save_messages([_message(i, body=f"synthetic {i}")
                      for i in (1, 2, 3)], project_id=1)
    try:
        hashes = {r["message_id"]: r["content_hash"] for r in
                  db.db.execute("SELECT message_id,content_hash "
                                "FROM messages")}
        cohort.declare_cohort(
            db, "c2",
            [{"message_id": i, "content_hash": hashes[i]}
             for i in (1, 2, 3)],
            {"items": 2}, NOW + 3600)
        assert tuple(db.db.execute(
            "SELECT project_id,message_id FROM artifacts WHERE kind=?",
            (cohort.KIND_V4_COHORT,)).fetchone()) == (None, None)
        res = cohort.run_cohort(db, "c2", now=NOW, cfg=_cfg())
        assert res["scheduled"] == 2          # ceiling respected
        # item receipts bound the cursor — re-running doesn't re-seed
        cohort.mark_item_done(db, "c2", 1, "converted")
        res2 = cohort.run_cohort(db, "c2", now=NOW, cfg=_cfg())
        assert res2["scheduled"] == 0
        jobs = db.db.execute(
            "SELECT COUNT(*) FROM fetch_jobs WHERE kind='semantic'"
        ).fetchone()[0]
        assert jobs == 2
        # A terminal job cannot be revived by rerunning the cohort.
        db.db.execute("UPDATE fetch_jobs SET state='failed'")
        db.db.commit()
        assert cohort.run_cohort(db, "c2", now=NOW, cfg=_cfg())["scheduled"] == 0
        assert {r[0] for r in db.db.execute(
            "SELECT state FROM fetch_jobs")} == {"failed"}
        assert cohort.run_cohort(db, "c2", now=NOW + 7200, cfg=_cfg())["error"] == \
            "cohort_expired"
    finally:
        db.close()


def test_cohort_does_not_schedule_when_no_feature_reads_verdicts(tmp_path):
    db = _ledger(tmp_path)
    _patient(db)
    db.save_messages([_message(1, body="synthetic")], project_id=1)
    try:
        digest = db.db.execute("SELECT content_hash FROM messages").fetchone()[0]
        cohort.declare_cohort(db, "unread", [{"message_id": 1, "content_hash": digest}],
                              {"items": 1}, NOW + 3600)
        missing_config = cohort.run_cohort(db, "unread", now=NOW)
        assert missing_config["error"] == "config_not_supplied"
        assert missing_config["scheduled"] == 0
        cfg = _cfg("assist", summary_mode="off", loop_mode="off")
        result = cohort.run_cohort(db, "unread", now=NOW, cfg=cfg)
        assert result["error"] == "no_result_reader" and result["scheduled"] == 0
        assert db.db.execute("SELECT COUNT(*) FROM fetch_jobs WHERE kind='semantic'").fetchone()[0] == 0
    finally:
        db.close()


def test_gone_source_item_receipt_preserves_target_without_dangling_reference(tmp_path):
    db = _ledger(tmp_path)
    try:
        with db.db:
            cohort._item_receipt(db, "synthetic-cohort", 999, "source_changed")
        row = db.db.execute(
            "SELECT project_id,message_id,content FROM artifacts WHERE kind=?",
            (cohort.KIND_V4_ITEM,)).fetchone()
        assert tuple(row)[:2] == (None, None)
        assert json.loads(row["content"])["message_id"] == 999
    finally:
        db.close()


def test_retire_payloads_requires_separate_verified_cleanup(tmp_path):
    db = _ledger(tmp_path)
    _patient(db)
    db.save_messages([_message(1, body="synthetic"),
                      _message(2, body="synthetic two")], project_id=1)
    try:
        h = _seed_legacy_and_v4(db, 1)
        _seed_legacy_and_v4(db, 2)
        cohort.declare_cohort(
            db, "c3",
            [{"message_id": 1, "content_hash": h},
             {"message_id": 2, "content_hash": db.db.execute(
                 "SELECT content_hash FROM messages WHERE message_id=2"
             ).fetchone()[0]}],
            {"items": 2}, NOW + 3600, retire_after_at=NOW + 100)
        cohort.mark_item_done(db, "c3", 1, "converted")
        cohort.mark_item_done(db, "c3", 2, "converted")
        # QC reference pins message 2's extract_llm row
        src = db.db.execute(
            "SELECT artifact_id FROM artifacts WHERE kind='extract_llm'"
            " AND message_id=2").fetchone()[0]
        db.artifact_add("extract_qc", json.dumps({"qc": "done"}),
                        project_id=1, message_id=2,
                        meta={"source_artifact_id": src})
        # too early → held
        res = cohort.retire_payloads(db, "c3", now=NOW + 50)
        assert res["retired"] == 0
        before = [tuple(r) for r in db.db.execute(
            "SELECT * FROM artifacts ORDER BY artifact_id")]
        res = cohort.retire_payloads(db, "c3", now=NOW + 200)
        assert res["retired"] == []
        assert res["held"] == "cleanup_manifest_and_recovery_required"
        assert before == [tuple(r) for r in db.db.execute(
            "SELECT * FROM artifacts ORDER BY artifact_id")]
        # A conversion receipt alone never authorizes payload destruction.
        tombs = db.db.execute(
            "SELECT artifact_id FROM artifacts WHERE message_id=1 "
            "AND kind IN ('extract_llm','canonical_projection')").fetchall()
        assert len(tombs) == 2
        for (aid,) in tombs:
            c = json.loads(db.db.execute(
                "SELECT content FROM artifacts WHERE artifact_id=?",
                (aid,)).fetchone()[0])
            assert "_tombstone" not in c
        # The QC-referenced source is also intact.
        m2_ext = json.loads(db.db.execute(
            "SELECT content FROM artifacts WHERE artifact_id=?",
            (src,)).fetchone()[0])
        assert "_tombstone" not in m2_ext
        # the v4 rows themselves are never tombstoned
        v4c = json.loads(db.db.execute(
            "SELECT content FROM artifacts WHERE kind='semantic_facts_v4'"
            " AND message_id=1").fetchone()[0])
        assert "_tombstone" not in v4c
        # the source body is untouched
        assert db.db.execute(
            "SELECT body_text FROM messages WHERE message_id=1"
        ).fetchone()[0] == "synthetic"
    finally:
        db.close()


def test_v4_readers_skip_invalid_shapes_and_use_shared_generation_rule(tmp_path):
    db = _ledger(tmp_path)
    _patient(db)
    db.save_messages([_message(1, body="synthetic")], project_id=1)
    try:
        h = _seed_legacy_and_v4(db)
        expected = v4.current_v4(db, 1, h)["artifact_id"]
        # A later unrelated or mislabelled generation cannot shadow it.
        for meta in ({VERSION_KEY: CURRENT_VERSION, "projection_version": PROJECTION_VERSION,
                      "hash": "other", "engine_version": 4},
                     {VERSION_KEY: CURRENT_VERSION, "projection_version": PROJECTION_VERSION,
                      "hash": h, "engine_version": 3}):
            db.artifact_add(v4.KIND_V4, "{}", project_id=1,
                            message_id=1, meta=meta)
        assert v4.current_v4(db, 1, h)["artifact_id"] == expected
        for content, meta in (("[]", {VERSION_KEY: CURRENT_VERSION, "fingerprint": "fp"}),
                              ("{}", []), ("null", None)):
            db.artifact_add(v4.KIND_V4_STAGE, content, message_id=1,
                            meta=meta)
        assert stage_ledger(db, 1, "fp") == []
    finally:
        db.close()


def _stage_receipts(db, mid):
    """Receipts whose meta is a JSON object (malformed rows excluded)."""
    out = []
    for r in _rows(db, v4.KIND_V4_STAGE, mid):
        try:
            meta = json.loads(r["meta"])
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(meta, dict):
            out.append((json.loads(r["content"]), meta))
    return out


def test_record_stage_dedupes_identical_receipt(tmp_path):
    db = _ledger(tmp_path)
    _patient(db)
    db.save_messages([_message(1, body="synthetic")], project_id=1)
    try:
        for _ in range(2):
            v4.record_stage(db, 1, 1, "fp", "pol", "s1_extract", "PASS",
                            n=1)
        v4.record_stage(db, 1, 1, "fp", "pol", "s1_extract", "PENDING",
                        n=1)
        got = [(c["status"], m["stage"], m["fingerprint"])
               for c, m in _stage_receipts(db, 1)]
        assert got == [("PASS", "s1_extract", "fp"),
                       ("PENDING", "s1_extract", "fp")]
    finally:
        db.close()


def test_record_stage_skips_malformed_meta_rows_fail_open(tmp_path):
    db = _ledger(tmp_path)
    _patient(db)
    db.save_messages([_message(1, body="synthetic")], project_id=1)
    try:
        for raw in ("{not json", "[1,2]", '"s1_extract"', "5", None):
            aid = db.artifact_add(v4.KIND_V4_STAGE, "{}", project_id=1,
                                  message_id=1)
            db.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?",
                          (raw, aid))
        db.db.commit()
        # run twice: first writes, second is deduped against the first
        for _ in range(2):
            v4.record_stage(db, 1, 1, "fp", "pol", "s1_extract", "PASS",
                            n=1)
        with db.db:
            v4.record_stage(db, 1, 1, "fp", "pol", "s1_extract", "PASS",
                            tx=True, n=1)
        got = _stage_receipts(db, 1)
        assert len(got) == 1  # every pre-seeded meta is malformed
        content, meta = got[-1]
        assert content["status"] == "PASS" and content["n"] == 1
        assert meta["stage"] == "s1_extract" and meta["fingerprint"] == "fp"
        assert meta["policy_fingerprint"] == "pol"
        assert len(_rows(db, v4.KIND_V4_STAGE, 1)) == 6
    finally:
        db.close()


@pytest.mark.parametrize("ceilings,expiry", [
    ({"items": True}, NOW + 3600),
    ({"items": -1}, NOW + 3600),
    ({"calls": 1.5}, NOW + 3600),
    ({"tokens": -1}, NOW + 3600),
    ({}, float("nan")), ({}, float("inf")), ({}, True),
], ids=["bool-items", "negative-items", "fractional-calls", "negative-tokens",
        "nan-expiry", "infinite-expiry", "bool-expiry"])
def test_cohort_rejects_invalid_budgets_without_persistence(tmp_path,
                                                          ceilings, expiry):
    db = _ledger(tmp_path)
    try:
        with pytest.raises(ValueError):
            cohort.declare_cohort(db, "invalid", [], ceilings, expiry)
        assert db.db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0
    finally:
        db.close()


def test_cohort_never_dispatches_without_enforceable_token_budget(tmp_path):
    from semantic_policy import semantic_config
    db = _ledger(tmp_path)
    _patient(db)
    db.save_messages([_message(1, body="synthetic")], project_id=1)
    try:
        h = db.db.execute("SELECT content_hash FROM messages").fetchone()[0]
        cohort.declare_cohort(db, "bounded", [{"message_id": 1, "content_hash": h}],
                         {"calls": 4, "tokens": 1000}, NOW + 3600)
        cohort.run_cohort(db, "bounded", now=NOW, cfg=_cfg())
        job = db.db.execute("SELECT * FROM fetch_jobs WHERE kind='semantic'").fetchone()
        cfg = semantic_config({"semantic": {"mode": "shadow",
                                             "project_ids": [1]}})[0]
        calls = []
        result = semantic_drain._process_job(
            db, cfg, job, _PassJev(), lambda prompt: calls.append(prompt),
            time.monotonic() + 60, diagnostics=semantic_drain._job_diagnostics())
        assert result == "failed"
        assert calls == []
        assert cohort.cohort_items_done(db.db, "bounded")[1]["reason"] == \
            "token_budget_not_enforceable"
        count = len(_rows(db, cohort.KIND_V4_ITEM, 1))
        assert semantic_drain._process_job(
            db, cfg, job, _PassJev(), lambda prompt: calls.append(prompt),
            time.monotonic() + 60, diagnostics=semantic_drain._job_diagnostics()) == "failed"
        assert len(_rows(db, cohort.KIND_V4_ITEM, 1)) == count
    finally:
        db.close()


def test_cohort_reservation_rolls_back_with_job_and_survives_reopen(tmp_path,
                                                                 monkeypatch):
    db = _ledger(tmp_path)
    _patient(db)
    db.save_messages([_message(i, body=f"synthetic {i}") for i in (1, 2)],
                     project_id=1)
    items = [dict(r) for r in db.db.execute(
        "SELECT message_id,content_hash FROM messages ORDER BY message_id")]
    cohort.declare_cohort(db, "atomic", items, {"items": 1}, NOW + 3600)
    original = db.artifact_add_tx

    def fail_receipt(kind, *args, **kwargs):
        if kind == cohort.KIND_V4_ITEM:
            raise OSError("synthetic write failure")
        return original(kind, *args, **kwargs)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(db, "artifact_add_tx", fail_receipt)
            with pytest.raises(OSError):
                cohort.run_cohort(db, "atomic", NOW, cfg=_cfg())
        assert db.db.execute("SELECT COUNT(*) FROM fetch_jobs").fetchone()[0] == 0
        assert cohort.cohort_items_done(db.db, "atomic") == {}
        assert cohort.run_cohort(db, "atomic", NOW, cfg=_cfg())["scheduled"] == 1
    finally:
        db.close()
    db = _ledger(tmp_path)
    try:
        assert cohort.run_cohort(db, "atomic", NOW + 100, cfg=_cfg())["scheduled"] == 0
        assert db.db.execute("SELECT COUNT(*) FROM fetch_jobs").fetchone()[0] == 1
    finally:
        db.close()


def test_cohort_binds_dependency_closure_and_rejects_duplicate_targets(tmp_path):
    db = _ledger(tmp_path)
    _patient(db)
    db.save_messages([_message(1, body="synthetic root")], project_id=1)
    item = dict(db.db.execute("SELECT message_id,content_hash FROM messages").fetchone())
    try:
        with pytest.raises(ValueError):
            cohort.declare_cohort(db, "duplicate", [item, item], {}, NOW + 3600)
        cohort.declare_cohort(db, "context", [item], {}, NOW + 3600)
        # The target body is unchanged, but its dependency closure moved.
        db.save_messages([_message(2, parent=1, body="synthetic reply")], project_id=1)
        result = cohort.run_cohort(db, "context", NOW, cfg=_cfg())
        assert result["scheduled"] == 0 and result["remaining"] == 0
        assert cohort.cohort_items_done(db.db, "context")[1]["reason"] == "source_changed"
        before = [tuple(row) for row in db.db.execute("SELECT * FROM artifacts")]
        with pytest.raises(ValueError):
            cohort.retire_payloads(db, "context", float("nan"))
        assert before == [tuple(row) for row in db.db.execute("SELECT * FROM artifacts")]
    finally:
        db.close()


def test_v4_row_survives_into_read_model(tmp_path):
    """read_model distinguishes the v4 generation and reports
    engine_version on the extraction entry."""
    import read_model
    db = _ledger(tmp_path)
    _patient(db)
    db.save_messages([_message(1, body="synthetic")], project_id=1)
    try:
        _seed_legacy_and_v4(db)
        rec = read_model.read_model(db.db)["records"][0]
        assert rec["extraction"]["semantic_facts_v4"]["state"] == \
            "current"
        assert rec["extraction"]["semantic_facts_v4"][
            "engine_version"] == 4
        assert rec["state"] == "current"
    finally:
        db.close()


def test_cohort_read_helpers_borrow_connection_and_preserve_pending_transaction(tmp_path):
    db = _ledger(tmp_path)
    try:
        db.db.execute("BEGIN")
        db.artifact_add_tx(cohort.KIND_V4_COHORT, '{"cohort":"synthetic-borrowed"}')
        db.artifact_add_tx(cohort.KIND_V4_ITEM,
                           '{"cohort":"synthetic-borrowed","message_id":1,"action":"scheduled"}')
        assert cohort.cohort_document(db.db, "synthetic-borrowed") == {"cohort": "synthetic-borrowed"}
        assert cohort.cohort_items_done(db.db, "synthetic-borrowed")[1]["action"] == "scheduled"
        assert db.db.in_transaction
        with pytest.raises(ValueError, match="cohort_transaction_active"):
            cohort.run_cohort(db, "synthetic-borrowed", NOW, cfg=_cfg())
        assert db.db.in_transaction
        db.db.rollback()
        assert cohort.cohort_document(db.db, "synthetic-borrowed") is None
        assert cohort.cohort_items_done(db.db, "synthetic-borrowed") == {}
        assert db.db.execute("SELECT 1").fetchone()[0] == 1
    finally:
        db.close()

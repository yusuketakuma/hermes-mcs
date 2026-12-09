"""Synthetic request bindings protect unknown Jev results across later attempts."""

import json
import time

import pytest

import inference_version
import history_retention
import semantic_audit
import semantic_jev
import semantic_runtime as runtime
import semantic_usage_receipts
from mcs_util import payload_hash
from semantic_testkit import _ledger
from test_patient_summary_audit import sample


IDENTITY = {"input_key": "1" * 64, "candidate_key": "2" * 64,
            "failure_key": "3" * 64, "audit_key": "4" * 64}
FACT0, FACT1 = "a" * 64, "b" * 64
ANSWER = {"choice": "not_supported", "confidence": 0.9}


def body(qids=("q0", "q1")):
    return {"model": "synthetic", "state": {"target": {"facts": [
        {"id": "q0", "fact": {"id": FACT0}}, {"id": "q1", "fact": {"id": FACT1}}]}},
        "questions": {qid: {} for qid in qids}}


def reserve(db, pid=1, identity=IDENTITY, qids=("q0", "q1"), *, purpose="summary"):
    fn = runtime.patient_summary_usage_reserver(db, project_id=pid, guard=lambda _stage: None,
                                                daily_request_budget=100, identity=identity, purpose=purpose)
    return fn(body(qids), 10)


def save_answer(db, fid=FACT0, value=ANSWER, identity=IDENTITY, pid=1, *, purpose="summary"):
    kind = {"summary": "patient_context_summary_quality_v1", "source": "patient_context_source_quality_v1"}[purpose]
    return db.artifact_add_tx(kind, json.dumps(value), project_id=pid,
        meta={"inference_engine_version": inference_version.CURRENT_VERSION,
              "input_key": identity["input_key"], "audit_key": identity["audit_key"], "fact_id": fid})


def source_case(identity=IDENTITY, *, extra=False, source_input_key="7" * 64, assessment=None, coverage=False):
    _, facts, sources = sample()
    if extra:
        facts.append({**facts[0], "id": "c" * 64})
    assessment = assessment or {"code": "8" * 64, "policy": "9" * 64}
    pages = list(semantic_audit.patient_source_quality_pages(sources[0], facts,
        source_input_key=source_input_key, assessment=assessment))
    page = pages[-1] if coverage else pages[0]
    keys = {**identity, "source_input_key": source_input_key, "assessment": assessment,
            "question_keys": {fid: key for item in pages for fid, key in item["question_keys"].items()},
            "passing_choices": {fid: value for item in pages for fid, value in item["passing_choices"].items()}}
    wire = {"model": semantic_jev.JEV_MODEL, "state": page["state"], "questions": page["questions"]}
    return keys, wire, page["fact_ids"]


def reserve_source(db, identity, wire, qids=None, *, pid=1):
    wire = {**wire, "questions": {qid: value for qid, value in wire["questions"].items()
                                if qids is None or qid in qids}}
    return runtime.patient_summary_usage_reserver(db, project_id=pid, guard=lambda _stage: None,
        daily_request_budget=100, identity=identity, purpose="source")(wire, 10)


@pytest.mark.parametrize("malformed", [False, True])
def test_source_evidence_handles_string_summary_questions_without_parsing_them_as_json(tmp_path, malformed):
    db = _ledger(tmp_path)
    try:
        ticket = reserve(db)
        if malformed:
            row = db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?", (ticket.artifact_id,)).fetchone()
            meta = json.loads(row[0])
            meta["quality_request"]["questions"]["q0"] = "synthetic-invalid-hash"
            with db.db:
                db.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?", (json.dumps(meta), ticket.artifact_id))
        identity, _, fids = source_case()
        proof = runtime.patient_source_question_evidence(db.db, 1, identity, fids)
        assert proof["answers"] == {} and proof["references"] == {}
        assert proof["problems"] == (dict.fromkeys(fids, "unknown") if malformed else {})
    finally:
        db.close()


def save_source_answer(db, ticket, identity, fid=FACT0, value=ANSWER, *, pid=1, **change):
    binding = runtime.patient_source_answer_binding(db.db, pid, identity, ticket, [fid])[fid]
    return db.artifact_add_tx("patient_context_source_quality_v1", json.dumps(value), project_id=pid,
        meta={"inference_engine_version": inference_version.CURRENT_VERSION,
              "input_key": identity["input_key"], "audit_key": identity["audit_key"], "fact_id": fid,
              **binding, **change})


def test_bound_unknown_fences_overlap_not_other_patient_or_generation(tmp_path):
    db = _ledger(tmp_path)
    try:
        first = reserve(db)
        row = db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?", (first.artifact_id,)).fetchone()
        assert json.loads(row[0])["quality_request"]["questions"] == {"q0": FACT0, "q1": FACT1}
        assert runtime.patient_summary_request_problem(db.db, 1, IDENTITY, [FACT0]) == "patient_summary_request_unknown"
        with pytest.raises(semantic_jev.JevError):
            reserve(db, qids=("q0",))
        assert runtime.patient_summary_request_problem(db.db, 2, IDENTITY, [FACT0]) is None
        different = {**IDENTITY, "failure_key": "5" * 64}
        assert runtime.patient_summary_request_problem(db.db, 1, different, [FACT0]) is None
        reordered = {**IDENTITY, "audit_key": "6" * 64}
        assert runtime.patient_summary_request_problem(db.db, 1, reordered, [FACT0]) == "patient_summary_request_unknown"
    finally:
        db.close()


def test_resolution_requires_actual_answer_and_exact_question_coverage(tmp_path):
    db = _ledger(tmp_path)
    try:
        reservation = reserve(db)
        db.db.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError):
            runtime.patient_summary_resolve_request_tx(db, reservation, IDENTITY, {FACT0: ANSWER}, {FACT1}, project_id=1)
        save_answer(db)
        with pytest.raises(ValueError):
            runtime.patient_summary_resolve_request_tx(db, reservation, IDENTITY, {FACT0: ANSWER}, set(), project_id=1)
        with pytest.raises(ValueError):
            runtime.patient_summary_resolve_request_tx(db, reservation, IDENTITY, {FACT0: ANSWER}, {FACT1}, project_id=2)
        assert runtime.patient_summary_resolve_request_tx(db, reservation, IDENTITY, {FACT0: ANSWER}, {FACT1}, project_id=1) == 1
        assert runtime.patient_summary_resolve_request_tx(db, reservation, IDENTITY, {FACT0: ANSWER}, {FACT1}, project_id=1) == 0
        db.db.commit()
        assert runtime.patient_summary_request_problem(db.db, 1, IDENTITY, [FACT0, FACT1]) is None
        db.db.execute("DELETE FROM artifacts WHERE kind='patient_context_summary_quality_v1'")
        db.db.commit()
        assert runtime.patient_summary_request_problem(db.db, 1, IDENTITY, [FACT0]) == "patient_summary_request_unknown"
    finally:
        db.close()


def test_rollback_and_unbound_or_corrupt_metadata_remain_unknown(tmp_path):
    db = _ledger(tmp_path)
    try:
        reservation = reserve(db)
        db.db.execute("BEGIN IMMEDIATE")
        save_answer(db)
        runtime.patient_summary_resolve_request_tx(db, reservation, IDENTITY, {FACT0: ANSWER}, {FACT1}, project_id=1)
        db.db.rollback()
        assert runtime.patient_summary_request_problem(db.db, 1, IDENTITY, [FACT0]) == "patient_summary_request_unknown"
        db.artifact_add('semantic_usage', '{}', project_id=2,
                        meta={'operation': 'patient_summary_quality', 'jev_requests': 1})
        assert runtime.patient_summary_request_problem(db.db, 2, IDENTITY, [FACT0]) == "patient_summary_request_unknown"
        db.db.execute("INSERT INTO artifacts(kind,project_id,content,meta,created_at) "
                      "VALUES('semantic_usage',3,'{}',?,0)",
                      ('{"operation":"other","operation":"patient_summary_quality"}',))
        db.db.commit()
        assert runtime.patient_summary_request_problem(db.db, 3, IDENTITY, [FACT0]) == "patient_summary_request_unknown"
    finally:
        db.close()


def test_wire_binding_rejects_duplicate_facts_and_unmapped_questions(tmp_path):
    db = _ledger(tmp_path)
    try:
        fn = runtime.patient_summary_usage_reserver(db, project_id=1, guard=lambda _stage: None,
                                                    daily_request_budget=100, identity=IDENTITY)
        invalid = body()
        invalid["state"]["target"]["facts"][1]["fact"]["id"] = FACT0
        with pytest.raises(ValueError):
            fn(invalid, 10)
        with pytest.raises(ValueError):
            fn(body(("q2",)), 10)
        assert db.db.execute("SELECT COUNT(*) FROM artifacts WHERE kind='semantic_usage'").fetchone()[0] == 0
    finally:
        db.close()


def test_duplicate_or_changed_answer_evidence_never_resolves(tmp_path):
    db = _ledger(tmp_path)
    try:
        reservation = reserve(db, qids=("q0",))
        db.db.execute("BEGIN IMMEDIATE")
        save_answer(db)
        with pytest.raises(ValueError):
            runtime.patient_summary_resolve_request_tx(db, reservation, IDENTITY,
                {FACT0: {"choice": "supports", "confidence": 0.9}}, set(), project_id=1)
        save_answer(db)
        with pytest.raises(ValueError):
            runtime.patient_summary_resolve_request_tx(db, reservation, IDENTITY,
                {FACT0: ANSWER}, set(), project_id=1)
        db.db.rollback()
        assert runtime.patient_summary_request_problem(db.db, 1, IDENTITY, [FACT0]) == "patient_summary_request_unknown"
    finally:
        db.close()


def test_bad_result_metadata_cannot_be_hidden_by_another_generation(tmp_path):
    db = _ledger(tmp_path)
    try:
        reservation = reserve(db, qids=("q0",))
        raw = db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?", (reservation.artifact_id,)).fetchone()[0]
        meta = json.loads(raw)
        meta["quality_result"] = {"answers": {}, "invalid": [FACT1]}
        db.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?", (json.dumps(meta), reservation.artifact_id))
        db.db.commit()
        different = {**IDENTITY, "failure_key": "5" * 64}
        assert runtime.patient_summary_request_problem(db.db, 1, different, [FACT1]) == "patient_summary_request_unknown"
    finally:
        db.close()


@pytest.mark.parametrize("malformed", [
    '{"input_key":"' + "f" * 64 + '","input_key":"' + "1" * 64 + '"}',
    '{"number":1e999}',
    '{"broken":',
])
def test_ambiguous_answer_metadata_cannot_hide_from_scoped_receipt_validation(tmp_path, malformed):
    db = _ledger(tmp_path)
    try:
        reservation = reserve(db, qids=("q0",))
        db.db.execute("BEGIN IMMEDIATE")
        save_answer(db)
        db.db.execute("INSERT INTO artifacts(kind,project_id,content,meta,created_at) "
                      "VALUES('patient_context_summary_quality_v1',1,'{}',?,0)", (malformed,))
        with pytest.raises(ValueError):
            runtime.patient_summary_resolve_request_tx(db, reservation, IDENTITY,
                {FACT0: ANSWER}, set(), project_id=1)
        with pytest.raises(ValueError):
            runtime.patient_summary_resolve_request_tx(db, reservation, IDENTITY,
                {}, {FACT0}, project_id=1)
        db.db.rollback()
    finally:
        db.close()


def test_invalid_limit_survives_cleanup_and_clears_only_with_answer(tmp_path):
    db = _ledger(tmp_path)
    try:
        for attempt in range(2):
            ticket = reserve(db, qids=("q0",))
            db.db.execute("BEGIN IMMEDIATE")
            assert runtime.patient_summary_resolve_request_tx(
                db, ticket, IDENTITY, {}, {FACT0}, project_id=1) == 1
            db.db.commit()
            assert runtime.patient_summary_request_problem(db.db, 1, IDENTITY, [FACT0]) == (
                None if attempt == 0 else "patient_summary_invalid_exhausted")
        db.db.execute("UPDATE artifacts SET created_at=? WHERE kind='semantic_usage'", (time.time() - 9 * 86400,))
        db.db.commit()
        history_retention.prune_history(db.db)
        assert db.db.execute("SELECT count(*) FROM artifacts WHERE kind='semantic_usage'").fetchone()[0] == 2
        assert runtime.patient_summary_request_problem(db.db, 1, IDENTITY, [FACT0]) == "patient_summary_invalid_exhausted"
        with pytest.raises(semantic_jev.JevError) as error:
            reserve(db, qids=("q0",))
        assert error.value.detail == "patient_summary_invalid_exhausted"
        db.db.execute("BEGIN IMMEDIATE")
        save_answer(db)
        db.db.commit()
        history_retention.prune_history(db.db)
        assert db.db.execute("SELECT count(*) FROM artifacts WHERE kind='semantic_usage'").fetchone()[0] == 0
        assert runtime.patient_summary_request_problem(db.db, 1, IDENTITY, [FACT0]) is None
    finally:
        db.close()


@pytest.mark.parametrize("qid", ["q12", "q000", "q" + "1" * 1000, "q１"])
def test_wire_question_ids_are_limited_to_the_protocol(qid, tmp_path):
    db = _ledger(tmp_path)
    try:
        data = body((qid,))
        data["state"]["target"]["facts"][0]["id"] = qid
        fn = runtime.patient_summary_usage_reserver(db, project_id=1, guard=lambda _stage: None,
                                                    daily_request_budget=100, identity=IDENTITY)
        with pytest.raises(ValueError):
            fn(data, 10)
    finally:
        db.close()


def test_source_and_summary_receipts_are_separate_even_with_identical_identity(tmp_path):
    db = _ledger(tmp_path)
    try:
        source_identity, wire, _ = source_case()
        source = reserve_source(db, source_identity, wire, ("q0",))
        assert runtime.patient_summary_request_problem(db.db, 1, source_identity, [FACT0], purpose="source") == "patient_summary_request_unknown"
        assert runtime.patient_summary_request_problem(db.db, 1, IDENTITY, [FACT0]) is None
        summary = reserve(db, qids=("q0",))
        db.db.execute("BEGIN IMMEDIATE")
        save_answer(db, value=ANSWER)
        with pytest.raises(ValueError):
            runtime.patient_summary_resolve_request_tx(db, source, source_identity, {FACT0: ANSWER}, set(), project_id=1, purpose="source")
        with pytest.raises(ValueError):
            runtime.patient_summary_resolve_request_tx(db, source, IDENTITY, {FACT0: ANSWER}, set(), project_id=1)
        save_source_answer(db, source, source_identity)
        assert runtime.patient_summary_resolve_request_tx(db, source, source_identity, {FACT0: ANSWER}, set(), project_id=1, purpose="source") == 1
        assert runtime.patient_summary_resolve_request_tx(db, summary, IDENTITY, {FACT0: ANSWER}, set(), project_id=1) == 1
        db.db.commit()
        assert runtime.patient_summary_request_problem(db.db, 1, source_identity, [FACT0], purpose="source") is None
        assert runtime.patient_summary_request_problem(db.db, 1, IDENTITY, [FACT0]) is None
        db.db.execute("DELETE FROM artifacts WHERE kind='patient_context_source_quality_v1'")
        db.db.commit()
        assert runtime.patient_summary_request_problem(db.db, 1, source_identity, [FACT0], purpose="source") == "patient_summary_request_unknown"
        assert runtime.patient_summary_request_problem(db.db, 1, IDENTITY, [FACT0]) == "patient_summary_request_unknown"
    finally:
        db.close()


@pytest.mark.parametrize("choice", ["supports", "contradicts", "not_supported", "ambiguous", "complete", "missing"])
def test_source_supported_answers_resolve_but_summary_choices_do_not(tmp_path, choice):
    db = _ledger(tmp_path)
    try:
        source_identity, wire, ids = source_case(coverage=choice in ("complete", "missing"))
        fid = ids[0]
        ticket = reserve_source(db, source_identity, wire, ("q0",))
        value = {"choice": choice, "confidence": 0.9}
        db.db.execute("BEGIN IMMEDIATE")
        save_source_answer(db, ticket, source_identity, fid, value)
        assert runtime.patient_summary_resolve_request_tx(db, ticket, source_identity, {fid: value}, set(), project_id=1, purpose="source") == 1
        db.db.commit()
        assert runtime.patient_summary_request_problem(db.db, 1, source_identity, [fid], purpose="source") is None
    finally:
        db.close()


@pytest.mark.parametrize("purpose,choice", [("source", "omission_ok"), ("source", "important_missing"),
                                           ("summary", "complete"), ("summary", "missing")])
def test_other_purpose_answer_is_rejected(tmp_path, purpose, choice):
    db = _ledger(tmp_path)
    try:
        identity, wire, _ = source_case() if purpose == "source" else (IDENTITY, None, None)
        ticket = reserve_source(db, identity, wire, ("q0",)) if purpose == "source" else reserve(db, qids=("q0",))
        value = {"choice": choice, "confidence": 0.9}
        db.db.execute("BEGIN IMMEDIATE")
        if purpose == "source":
            save_source_answer(db, ticket, identity, value=value)
        else:
            save_answer(db, value=value)
        with pytest.raises(ValueError):
            runtime.patient_summary_resolve_request_tx(db, ticket, identity, {FACT0: value}, set(), project_id=1, purpose=purpose)
        db.db.rollback()
    finally:
        db.close()


def test_source_invalid_attempts_and_unknown_survive_cleanup(tmp_path):
    db = _ledger(tmp_path)
    try:
        source_identity, wire, _ = source_case()
        for _ in range(2):
            ticket = reserve_source(db, source_identity, wire, ("q0",))
            db.db.execute("BEGIN IMMEDIATE")
            assert runtime.patient_summary_resolve_request_tx(db, ticket, source_identity, {}, {FACT0}, project_id=1, purpose="source") == 1
            db.db.commit()
        assert runtime.patient_summary_request_problem(db.db, 1, source_identity, [FACT0], purpose="source") == "patient_summary_invalid_exhausted"
        assert runtime.patient_summary_request_problem(db.db, 1, IDENTITY, [FACT0]) is None
        unknown = reserve_source(db, source_identity, wire, ("q1",))
        db.db.execute("UPDATE artifacts SET created_at=? WHERE kind='semantic_usage'", (time.time() - 9 * 86400,))
        db.db.commit()
        history_retention.prune_history(db.db)
        assert db.db.execute("SELECT COUNT(*) FROM artifacts WHERE kind='semantic_usage'").fetchone()[0] == 3
        assert runtime.patient_summary_request_problem(db.db, 1, source_identity, [FACT1], purpose="source") == "patient_summary_request_unknown"
        db.db.execute("BEGIN IMMEDIATE")
        # An unbound answer is not proof that either spent invalid request received it.
        save_answer(db, value={"choice": "complete", "confidence": 0.9}, purpose="source")
        db.db.commit()
        history_retention.prune_history(db.db)
        assert db.db.execute("SELECT COUNT(*) FROM artifacts WHERE artifact_id=?", (unknown.artifact_id,)).fetchone()[0] == 1
        assert runtime.patient_summary_request_problem(db.db, 1, source_identity, [FACT0], purpose="source") == "patient_summary_request_unknown"
    finally:
        db.close()


@pytest.mark.parametrize("purpose", ["source", "summary"])
def test_corrupt_other_purpose_receipt_is_neither_ignored_nor_pruned(tmp_path, purpose):
    db = _ledger(tmp_path)
    try:
        other = "summary" if purpose == "source" else "source"
        source_identity, wire, _ = source_case()
        ticket = reserve_source(db, source_identity, wire, ("q0",)) if other == "source" else reserve(db, qids=("q0",))
        raw = db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?", (ticket.artifact_id,)).fetchone()[0]
        meta = json.loads(raw)
        meta["quality_request"]["questions"] = {"q12": FACT0}
        db.db.execute("UPDATE artifacts SET meta=?,created_at=? WHERE artifact_id=?",
                      (json.dumps(meta), time.time() - 9 * 86400, ticket.artifact_id))
        db.db.commit()
        identity = source_identity if purpose == "source" else IDENTITY
        assert runtime.patient_summary_request_problem(db.db, 1, identity, [FACT0], purpose=purpose) == "patient_summary_request_unknown"
        history_retention.prune_history(db.db)
        assert db.db.execute("SELECT COUNT(*) FROM artifacts WHERE artifact_id=?", (ticket.artifact_id,)).fetchone()[0] == 1
    finally:
        db.close()


def finish_source(db, ticket, identity, values=None, invalid=()):
    values = values or {}
    db.db.execute("BEGIN IMMEDIATE")
    saved = {fid: save_source_answer(db, ticket, identity, fid, value) for fid, value in values.items()}
    runtime.patient_summary_resolve_request_tx(db, ticket, identity, values, set(invalid), project_id=1, purpose="source")
    db.db.commit()
    return saved


def test_source_v2_persists_only_actual_questions_and_the_original_answer_reference(tmp_path):
    db = _ledger(tmp_path)
    try:
        identity, wire, _ = source_case()
        identity["question_keys"].update({payload_hash(["extra", i]): payload_hash(["key", i]) for i in range(1000)})
        identity["passing_choices"].update(dict.fromkeys(identity["question_keys"], "supports"))
        ticket = reserve_source(db, identity, wire, ("q0",))
        row = db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?", (ticket.artifact_id,)).fetchone()
        request = json.loads(row[0])["quality_request"]
        assert request == {"v": 2, **IDENTITY, "source_input_key": identity["source_input_key"],
            "assessment_hash": payload_hash(identity["assessment"]),
            "questions": {"q0": {"fact_id": FACT0, "question_key": identity["question_keys"][FACT0]}}}
        assert len(row[0]) < 32768 and "assessment" not in request
        [answer_id] = finish_source(db, ticket, identity, {FACT0: ANSWER}).values()
        evidence = runtime.patient_source_question_evidence(db.db, 1, identity, [FACT0])
        assert evidence["answers"] == {FACT0: ANSWER} and evidence["problems"] == {}
        reference = evidence["references"][FACT0]
        assert reference["usage_artifact_id"] == ticket.artifact_id and reference["answer_artifact_id"] == answer_id
        assert reference["answer_hash"] == payload_hash(ANSWER)
        meta = json.loads(db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?", (ticket.artifact_id,)).fetchone()[0])
        assert meta["quality_result"] == {"answers": {FACT0: {"answer_artifact_id": answer_id,
            "answer_hash": payload_hash(ANSWER)}}, "invalid": []}
    finally:
        db.close()


def test_negative_source_answer_survives_new_candidate_without_copying_or_resending(tmp_path):
    db = _ledger(tmp_path)
    try:
        identity, wire, _ = source_case()
        ticket = reserve_source(db, identity, wire, ("q0",))
        finish_source(db, ticket, identity, {FACT0: ANSWER})
        before = [tuple(row) for row in db.db.execute("SELECT artifact_id,content,meta FROM artifacts "
            "WHERE kind IN ('semantic_usage','patient_context_source_quality_v1') ORDER BY artifact_id")]
        changed, next_wire, _ = source_case({**IDENTITY, "candidate_key": "5" * 64, "audit_key": "6" * 64}, extra=True)
        assert changed["question_keys"][FACT0] == identity["question_keys"][FACT0]
        proof = runtime.patient_source_question_evidence(db.db, 1, changed, [FACT0, "c" * 64])
        assert proof["answers"] == {FACT0: ANSWER} and not proof["problems"]
        assert proof["references"][FACT0]["usage_artifact_id"] == ticket.artifact_id
        with pytest.raises(semantic_jev.JevError) as caught:
            reserve_source(db, changed, next_wire, ("q0",))
        assert caught.value.detail == "patient_source_question_answered"
        assert before == [tuple(row) for row in db.db.execute("SELECT artifact_id,content,meta FROM artifacts "
            "WHERE kind IN ('semantic_usage','patient_context_source_quality_v1') ORDER BY artifact_id")]
        reserve_source(db, changed, next_wire, ("q2",))
        assert db.db.execute("SELECT COUNT(*) FROM artifacts WHERE kind='semantic_usage'").fetchone()[0] == 2
        assert db.db.execute("SELECT COUNT(*) FROM artifacts WHERE kind='patient_context_source_quality_v1'").fetchone()[0] == 1
    finally:
        db.close()


@pytest.mark.parametrize("state", ["unknown", "invalid_exhausted"])
def test_source_unknown_and_two_invalid_answers_follow_the_question_across_audits(tmp_path, state):
    db = _ledger(tmp_path)
    try:
        identity, wire, _ = source_case()
        ticket = reserve_source(db, identity, wire, ("q0",))
        if state == "invalid_exhausted":
            finish_source(db, ticket, identity, invalid=[FACT0])
            ticket = reserve_source(db, identity, wire, ("q0",))
            finish_source(db, ticket, identity, invalid=[FACT0])
        changed, next_wire, _ = source_case({key: payload_hash([key, "new"]) for key in IDENTITY}, extra=True)
        proof = runtime.patient_source_question_evidence(db.db, 1, changed, [FACT0, "c" * 64])
        assert proof["problems"] == {FACT0: state} and not proof["answers"]
        with pytest.raises(semantic_jev.JevError):
            reserve_source(db, changed, next_wire, ("q0",))
        reserve_source(db, changed, next_wire, ("q2",))
    finally:
        db.close()


@pytest.mark.parametrize("change", ["source", "assessment"])
def test_only_changed_source_or_interpretation_can_start_a_new_question(tmp_path, change):
    db = _ledger(tmp_path)
    try:
        identity, wire, _ = source_case()
        reserve_source(db, identity, wire, ("q0",))
        options = {"source_input_key": "e" * 64} if change == "source" else {
            "assessment": {"code": "e" * 64, "policy": "9" * 64}}
        changed, next_wire, _ = source_case(**options)
        assert identity["question_keys"][FACT0] != changed["question_keys"][FACT0]
        assert not runtime.patient_source_question_evidence(db.db, 1, changed, [FACT0])["problems"]
        reserve_source(db, changed, next_wire, ("q0",))
    finally:
        db.close()


@pytest.mark.parametrize("change", ["answer", "usage", "source_input_key", "question_key", "reservation_artifact_id",
                                     "reservation_id", "qid", "duplicate"])
def test_original_source_evidence_cannot_be_deleted_changed_or_copied(tmp_path, change):
    db = _ledger(tmp_path)
    try:
        identity, wire, _ = source_case()
        ticket = reserve_source(db, identity, wire, ("q0",))
        answer_id = finish_source(db, ticket, identity, {FACT0: ANSWER})[FACT0]
        if change in ("answer", "usage"):
            db.db.execute("DELETE FROM artifacts WHERE artifact_id=?", (answer_id if change == "answer" else ticket.artifact_id,))
        else:
            raw = db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?", (answer_id,)).fetchone()[0]
            meta = json.loads(raw)
            if change == "duplicate":
                db.artifact_add_tx('patient_context_source_quality_v1', json.dumps(ANSWER), project_id=1, meta=meta)
            else:
                meta[change] = (ticket.artifact_id + 1 if change == "reservation_artifact_id" else
                                "0" * 32 if change == "reservation_id" else "q1" if change == "qid" else "e" * 64)
                db.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?", (json.dumps(meta), answer_id))
        db.db.commit()
        assert runtime.patient_source_question_evidence(db.db, 1, identity, [FACT0])["problems"] == {FACT0: "unknown"}
        with pytest.raises(semantic_jev.JevError):
            reserve_source(db, identity, wire, ("q0",))
    finally:
        db.close()


def test_source_v1_without_question_meaning_holds_source_but_not_summary(tmp_path):
    db = _ledger(tmp_path)
    try:
        db.artifact_add('semantic_usage', '{}', project_id=1, meta={"jev_requests": 1, "reserved": True,
            "operation": "patient_source_quality", "request_fp": payload_hash(body()), "timeout_seconds": 10,
            "reservation_id": "f" * 32, "quality_request": runtime._quality_request(IDENTITY, body())})
        identity, wire, _ = source_case()
        assert runtime.patient_source_question_evidence(db.db, 1, identity, [FACT0])["problems"] == {FACT0: "unknown"}
        assert runtime.patient_summary_request_problem(db.db, 1, IDENTITY, [FACT0]) is None
        with pytest.raises(semantic_jev.JevError):
            reserve_source(db, identity, wire, ("q0",))
        reserve(db, qids=("q0",))
    finally:
        db.close()


@pytest.mark.parametrize("change", ["question", "fact", "source", "model", "identity"])
def test_source_reservation_recomputes_actual_body_question_meaning(tmp_path, change):
    from copy import deepcopy
    db = _ledger(tmp_path)
    try:
        identity, original, _ = source_case()
        wire = deepcopy(original)
        if change == "question":
            wire["questions"]["q0"]["instructions"] += " Different synthetic rule."
        elif change == "fact":
            wire["state"]["target"]["facts"][0]["fact"]["temporality"] = "planned"
        elif change == "source":
            wire["state"]["context"][0]["text"] += "追加。"
        elif change == "model":
            wire["model"] = "different-synthetic-model"
        else:
            identity["question_keys"][FACT0] = "e" * 64
        with pytest.raises(ValueError):
            reserve_source(db, identity, wire, ("q0",))
        assert not db.artifacts('semantic_usage')
    finally:
        db.close()


def test_new_answer_binding_cannot_borrow_an_old_reservation_or_a_sealed_result(tmp_path):
    db = _ledger(tmp_path)
    try:
        identity, wire, _ = source_case()
        ticket = reserve_source(db, identity, wire, ("q0",))
        with pytest.raises(RuntimeError):
            runtime.patient_source_answer_binding(db.db, 1, identity, ticket, [FACT0])
        db.db.execute("BEGIN IMMEDIATE")
        for pid, changed, ids in ((2, identity, [FACT0]), (1, {**identity, "audit_key": "e" * 64}, [FACT0]),
                                  (1, identity, [FACT1])):
            with pytest.raises(ValueError):
                runtime.patient_source_answer_binding(db.db, pid, changed, ticket, ids)
        binding = runtime.patient_source_answer_binding(db.db, 1, identity, ticket, [FACT0])[FACT0]
        assert binding["reservation_artifact_id"] == ticket.artifact_id and binding["qid"] == "q0"
        db.db.rollback()
        finish_source(db, ticket, identity, {FACT0: ANSWER})
        db.db.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError):
            runtime.patient_source_answer_binding(db.db, 1, identity, ticket, [FACT0])
        db.db.rollback()
    finally:
        db.close()


def test_source_request_lookup_decodes_only_relevant_questions_and_handles_scalar_corruption(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    try:
        identity, wire, _ = source_case()
        ticket = reserve_source(db, identity, wire, ("q0",))
        raw = db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?", (ticket.artifact_id,)).fetchone()[0]
        for i in range(40):
            meta = json.loads(raw)
            meta['reservation_id'] = payload_hash(['reservation', i])[:32]
            meta['quality_request']['source_input_key'] = payload_hash(['source', i])
            meta['quality_request']['questions']['q0']['question_key'] = payload_hash(['question', i])
            db.artifact_add_tx('semantic_usage', '{}', project_id=1, meta=meta)
        db.db.commit()
        parsed = []
        original = semantic_usage_receipts._quality_json
        def decode(value):
            parsed.append(value)
            return original(value)
        monkeypatch.setattr(semantic_usage_receipts, '_quality_json', decode)
        assert runtime.patient_source_question_evidence(db.db, 1, identity, [FACT0])["problems"] == {FACT0: "unknown"}
        assert len(parsed) == 1  # Unrelated source requests remain SQL-filtered, not Python-decoded.
        meta = json.loads(raw)
        meta['quality_request']['questions']['q0'] = 'not a JSON object'
        db.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?", (json.dumps(meta), ticket.artifact_id))
        db.db.commit()
        assert runtime.patient_source_question_evidence(db.db, 1, identity, [FACT0])["problems"] == {FACT0: "unknown"}
        with pytest.raises(ValueError):
            runtime.patient_source_question_evidence(db.db, 1, identity, [FACT0] * 13)
    finally:
        db.close()


@pytest.mark.parametrize('count', [13, 257])
@pytest.mark.parametrize('state', ['unknown', 'invalid_exhausted'])
def test_source_problem_checks_the_entire_denominator_in_bounded_pages(tmp_path, count, state):
    db = _ledger(tmp_path)
    try:
        _, original, sources = sample()
        facts = [{**original[0], 'id': payload_hash(['denominator', i])} for i in range(count)]
        assessment = {'code': '8' * 64, 'policy': '9' * 64}
        pages = list(semantic_audit.patient_source_quality_pages(sources[0], facts,
            source_input_key='7' * 64, assessment=assessment))
        identity = {**IDENTITY, 'source_input_key': '7' * 64, 'assessment': assessment,
            'question_keys': {fid: key for page in pages for fid, key in page['question_keys'].items()},
            'passing_choices': {fid: value for page in pages for fid, value in page['passing_choices'].items()}}
        fid = max(identity['question_keys'])
        last = next(page for page in pages if fid in page['fact_ids'])
        qids = [qid for qid, target in zip(last['questions'], last['state']['target']['facts'])
                if target['fact']['id'] == fid]
        wire = {'model': semantic_jev.JEV_MODEL, 'state': last['state'], 'questions': last['questions']}
        ticket = reserve_source(db, identity, wire, qids)
        if state == 'invalid_exhausted':
            finish_source(db, ticket, identity, invalid=[fid])
            ticket = reserve_source(db, identity, wire, qids)
            finish_source(db, ticket, identity, invalid=[fid])
        ids = sorted(key for page in pages for key in page['fact_ids'])
        assert len(ids) == count + 1 and ids[-1] == fid
        assert runtime.patient_summary_request_problem(db.db, 1, identity, ids, purpose='source') == (
            'patient_summary_request_unknown' if state == 'unknown' else 'patient_summary_invalid_exhausted')
    finally:
        db.close()


@pytest.mark.parametrize('kind', ['semantic_usage', 'patient_context_source_quality_v1'])
def test_oversized_source_receipt_metadata_is_unknown_without_hydrating_it(tmp_path, kind):
    db = _ledger(tmp_path)
    try:
        identity, _, ids = source_case()
        db.db.execute('INSERT INTO artifacts(kind,project_id,content,meta,created_at) VALUES(?,1,?,?,0)',
                      (kind, '{}', 'x' * (256 * 1024)))
        db.db.commit()
        def bounded_text(raw):
            assert len(raw) <= 32768, 'oversized receipt metadata must remain inside SQLite'
            return raw.decode('utf-8')
        db.db.text_factory = bounded_text
        evidence = runtime.patient_source_question_evidence(db.db, 1, identity, ids)
        assert evidence['problems'] == dict.fromkeys(ids, 'unknown')
        assert not evidence['answers'] and not evidence['references']
    finally:
        db.close()


@pytest.mark.parametrize("purpose", ["summary", "source"])
def test_window_ending_after_the_reservation_seals_it_unsent_and_the_page_can_be_asked_again(tmp_path, purpose):
    conf = tmp_path / "config.json"
    def until(value):
        conf.write_text(json.dumps({"semantic": {"until": value}}))
    until("2999-01-01T00:00:00+00:00")
    db = _ledger(tmp_path)
    try:
        if purpose == "source":
            identity, wire, ids = source_case()
            reserver = runtime.patient_summary_usage_reserver(db, project_id=1, guard=lambda _stage: None,
                daily_request_budget=100, identity=identity, purpose="source")
        else:
            identity, wire, ids = IDENTITY, body(), [FACT0, FACT1]
            reserver = runtime.patient_summary_usage_reserver(db, project_id=1, guard=lambda _stage: None,
                daily_request_budget=100, identity=identity)

        def reserve_then_window_ends(payload, timeout):
            reservation = reserver(payload, timeout)
            until("2000-01-01T00:00:00+00:00")     # the window ended while BEGIN waited
            return reservation

        def seal(unsent, reason):
            db.db.execute("BEGIN IMMEDIATE")
            with db.db:
                runtime.patient_summary_resolve_request_tx(db, unsent, identity, {}, set(), project_id=1,
                                                           purpose=purpose, not_sent=reason)

        class Client:
            supports_attempt_hooks = True
            posted = False

            def evaluate(self, state, questions, deadline, *, before_attempt, after_result, reserve_fn, transport):
                before_attempt()
                reserve_fn(wire, 10)
                before_attempt()                 # the client's last hook before its POST
                self.posted = True

        client = Client()
        bound = runtime.bind_jev(client, lambda _stage: None, reserve_then_window_ends,
                                 config_path=conf, not_sent=seal)
        with pytest.raises(semantic_jev.JevError) as raised:
            bound.evaluate({}, {}, time.time() + 60)
        assert raised.value.detail == "semantic_until_expired" and not client.posted
        (meta,) = [json.loads(row[0]) for row in db.db.execute(
            "SELECT meta FROM artifacts WHERE kind='semantic_usage'")]
        assert meta["quality_result"] == {"answers": {}, "invalid": [], "not_sent": "semantic_until_expired"}
        # Settled, not unknown and not an invalid attempt: once the window reopens it is asked again.
        assert runtime.patient_summary_request_problem(db.db, 1, identity, ids, purpose=purpose) is None
        until("2999-01-01T00:00:00+00:00")
        assert reserver(wire, 10) is not None
    finally:
        db.close()


@pytest.mark.parametrize("purpose", ["summary", "source"])
@pytest.mark.parametrize("stop", ["guard", "key_changed", "sent_timeout"])
def test_only_a_reservation_whose_post_never_started_is_sealed_unsent(tmp_path, purpose, stop):
    conf = tmp_path / "config.json"
    conf.write_text(json.dumps({"semantic": {"until": "2999-01-01T00:00:00+00:00"}}))
    db = _ledger(tmp_path)
    try:
        identity, wire, ids = source_case() if purpose == "source" else (IDENTITY, body(), [FACT0, FACT1])
        reserver = runtime.patient_summary_usage_reserver(db, project_id=1, guard=lambda _stage: None,
            daily_request_budget=100, identity=identity, purpose=purpose)
        reserved, posted = [], []

        def reserve_fn(payload, timeout):
            reserved.append(reserver(payload, timeout))
            return reserved[-1]

        def guard(stage):
            # The input changes after the reservation, before the client's POST.
            if stop == "guard" and stage == "jev_attempt" and reserved:
                raise runtime.RuntimeStale(stage)

        def post(payload, timeout):
            posted.append(payload)
            raise TimeoutError("synthetic response lost")

        def seal(unsent, reason):
            db.db.execute("BEGIN IMMEDIATE")
            with db.db:
                runtime.patient_summary_resolve_request_tx(db, unsent, identity, {}, set(), project_id=1,
                                                           purpose=purpose, not_sent=reason)

        # The client's key source turns once the reservation is committed, before the POST.
        client = semantic_jev.JevClient(api_key="synthetic-jev-key", max_attempts=1, post_fn=post,
                                        key_current=lambda: stop != "key_changed" or not reserved)
        bound = runtime.bind_jev(client, guard, reserve_fn, config_path=conf, not_sent=seal)
        with pytest.raises((runtime.RuntimeStale, semantic_jev.JevError)):
            bound.evaluate(wire["state"], wire["questions"], time.monotonic() + 60)
        (meta,) = [json.loads(row[0]) for row in db.db.execute(
            "SELECT meta FROM artifacts WHERE kind='semantic_usage'")]
        problem = runtime.patient_summary_request_problem(db.db, 1, identity, ids, purpose=purpose)
        if stop != "sent_timeout":
            # Sealed with the stop that ended the attempt.
            reason = {"guard": "runtime_stale", "key_changed": "jev_key_changed"}[stop]
            assert not posted
            assert meta["quality_result"] == {"answers": {}, "invalid": [], "not_sent": reason}
            assert problem is None and reserver(wire, 10) is not None
        else:
            # Sent with an unknown outcome: it stays unresolved and is never asked again.
            assert len(posted) == 1 and "quality_result" not in meta
            assert problem == "patient_summary_request_unknown"
            with pytest.raises(semantic_jev.JevError):
                reserver(wire, 10)
    finally:
        db.close()


def test_source_reservation_unresolved_before_upgrade_is_superseded_once(tmp_path):
    db = _ledger(tmp_path)
    try:
        identity, wire, ids = source_case()
        old = reserve_source(db, identity, wire)
        # A database from before the disposition: its record does not exist yet.
        with db.db:
            db.db.execute("DELETE FROM fetch_jobs WHERE kind='patient_source_quality_supersede'")
        assert not runtime.source_requests_superseded(db.db)
        assert runtime.patient_summary_request_problem(db.db, 1, identity, ids, purpose="source") == \
            "patient_summary_request_unknown"
        again = reserve_source(db, identity, wire)     # asked again under the daily limit
        assert again.artifact_id != old.artifact_id
        sealed = json.loads(db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?",
                                          (old.artifact_id,)).fetchone()[0])
        assert sealed["quality_result"] == {"answers": {}, "invalid": [], "superseded": "unresolved_before_upgrade"}
        (marker,) = db.db.execute("SELECT state,payload FROM fetch_jobs "
                                  "WHERE kind='patient_source_quality_supersede'").fetchall()
        assert marker[0] == "done" and json.loads(marker[1]) == {"v": 1, "superseded": 1}
        # A late answer for the superseded request is never bound.
        db.db.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError):
            runtime.patient_source_answer_binding(db.db, 1, identity, old, [ids[0]])
        db.db.rollback()
        # The request closed at the upgrade is not an ask under the six-hour rule: once the new
        # request has waited that long without an answer, it may be asked once more like any other.
        created = db.db.execute("SELECT created_at FROM artifacts WHERE artifact_id=?",
                                (again.artifact_id,)).fetchone()[0]
        assert runtime.patient_source_reask_at(db.db, 1, identity, ids) == \
            created + semantic_usage_receipts.UNANSWERED_REASK_S
        assert runtime.patient_summary_request_problem(db.db, 1, identity, ids, purpose="source") == \
            "patient_summary_request_unknown"
        with pytest.raises(semantic_jev.JevError):
            reserve_source(db, identity, wire)
        db.db.execute("BEGIN IMMEDIATE")
        assert runtime.supersede_unresolved_source_requests_tx(db.db, time.time()) is None
        db.db.rollback()
        meta = json.loads(db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?",
                                        (again.artifact_id,)).fetchone()[0])
        assert "quality_result" not in meta
    finally:
        db.close()


@pytest.mark.parametrize("expires", ["while_waiting_for_the_lock", "before_the_commit"])
def test_one_time_disposition_is_committed_only_by_the_current_writer_generation(tmp_path, monkeypatch, expires):
    import os
    import extract_llm
    import patient_context_quality_controller as controller
    import patient_context_refresh_state as refresh_state
    db = _ledger(tmp_path)
    held = []
    try:
        identity, wire, _ = source_case()
        old = reserve_source(db, identity, wire)
        with db.db:
            db.db.execute("DELETE FROM fetch_jobs WHERE kind='patient_source_quality_supersede'")
        if expires == "while_waiting_for_the_lock":
            # Another writer holds the run lock; an update replaces this code while the step waits.
            generation = [True]
            monkeypatch.setattr(extract_llm, "_writer_current", lambda **_: generation[0])
            held.append(refresh_state.acquire_run_lock())
            assert held[0] is not None

            def sleep(_seconds):
                generation[0] = False
                os.close(held.pop())
            monkeypatch.setattr(refresh_state.time, "sleep", sleep)
        else:
            # The update lands between the disposition's writes and its commit.
            checks = iter([True, False])
            monkeypatch.setattr(extract_llm, "_writer_current", lambda **_: next(checks, False))
        assert controller._supersede_unresolved_source_requests(db, time.monotonic() + 600) is False
        meta = json.loads(db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?",
                                        (old.artifact_id,)).fetchone()[0])
        assert "quality_result" not in meta
        assert not runtime.source_requests_superseded(db.db)
        # The current generation records it, once.
        monkeypatch.setattr(extract_llm, "_writer_current", lambda **_: True)
        assert controller._supersede_unresolved_source_requests(db, time.monotonic() + 600) is True
        sealed = json.loads(db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?",
                                          (old.artifact_id,)).fetchone()[0])
        assert sealed["quality_result"] == {"answers": {}, "invalid": [], "superseded": "unresolved_before_upgrade"}
        (payload,) = db.db.execute("SELECT payload FROM fetch_jobs "
                                   "WHERE kind='patient_source_quality_supersede'").fetchone()
        assert json.loads(payload) == {"v": 1, "superseded": 1}
    finally:
        for fd in held:
            os.close(fd)
        db.close()


def _copy_usage(db, artifact_id, *, pid=None, reservation_id=None, result=None):
    """Insert a synthetic copy of one source reservation under another id, patient or result."""
    import uuid
    row = db.db.execute("SELECT project_id,model,meta FROM artifacts WHERE artifact_id=?", (artifact_id,)).fetchone()
    meta = {**json.loads(row[2]), "reservation_id": reservation_id or uuid.uuid4().hex}
    if result is not None:
        meta["quality_result"] = result
    with db.db:
        return db.db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at) "
                             "VALUES('semantic_usage',?,NULL,'{}',?,?,?)",
                             (row[0] if pid is None else pid, row[1], json.dumps(meta), time.time())).lastrowid


def _usage_result(db, artifact_id):
    return json.loads(db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?",
                                    (artifact_id,)).fetchone()[0]).get("quality_result")


def test_one_time_disposition_reads_every_reservation_id_in_one_pass(tmp_path):
    db = _ledger(tmp_path)
    try:
        identity, wire, _ = source_case()
        old = reserve_source(db, identity, wire)
        # Five unresolved reservations of one patient from before the disposition.
        copies = [_copy_usage(db, old.artifact_id) for _ in range(4)]
        with db.db:
            db.db.execute("DELETE FROM fetch_jobs WHERE kind='patient_source_quality_supersede'")
        probes = []
        db.db.set_trace_callback(lambda sql: probes.append(sql) if sql.lstrip().startswith("SELECT")
                                 and "reservation_id" in sql else None)
        try:
            db.db.execute("BEGIN IMMEDIATE")
            with db.db:
                assert runtime.supersede_unresolved_source_requests_tx(db.db, time.time()) == 5
        finally:
            db.db.set_trace_callback(None)
        # One read of the patient's reservation ids, not one search per unresolved reservation.
        assert len(probes) == 1
        for artifact_id in [old.artifact_id, *copies]:
            assert _usage_result(db, artifact_id) == {"answers": {}, "invalid": [], "superseded": "unresolved_before_upgrade"}
    finally:
        db.close()


def test_one_time_disposition_leaves_a_reservation_id_held_twice_in_the_patient_unresolved(tmp_path):
    db = _ledger(tmp_path)
    try:
        db.ensure_patient(2)
        identity, wire, _ = source_case()
        shared = reserve_source(db, identity, wire)
        # A sealed row of the same patient holds the same reservation id.
        _copy_usage(db, shared.artifact_id, reservation_id=json.loads(db.db.execute(
            "SELECT meta FROM artifacts WHERE artifact_id=?", (shared.artifact_id,)).fetchone()[0])["reservation_id"],
            result={"answers": {}, "invalid": [], "not_sent": "runtime_stale"})
        other = _copy_usage(db, shared.artifact_id, pid=2)
        # The other patient's reservation id is also held by a row of patient 1: that does not make it ambiguous.
        other_id = json.loads(db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?",
                                            (other,)).fetchone()[0])["reservation_id"]
        _copy_usage(db, shared.artifact_id, reservation_id=other_id,
                    result={"answers": {}, "invalid": [], "not_sent": "runtime_stale"})
        with db.db:
            db.db.execute("DELETE FROM fetch_jobs WHERE kind='patient_source_quality_supersede'")
        db.db.execute("BEGIN IMMEDIATE")
        with db.db:
            assert runtime.supersede_unresolved_source_requests_tx(db.db, time.time()) == 1
        assert _usage_result(db, shared.artifact_id) is None
        assert _usage_result(db, other) == {"answers": {}, "invalid": [], "superseded": "unresolved_before_upgrade"}
    finally:
        db.close()


@pytest.mark.parametrize("stop", ["deadline_passes_during_the_pass", "writer_busy"])
def test_one_time_disposition_ends_within_its_deadline_and_completes_on_a_later_pass(tmp_path, monkeypatch, stop):
    import sqlite3
    from contextlib import closing
    import extract_llm
    import patient_context_quality_controller as controller
    import patient_context_refresh_state as refresh_state
    db = _ledger(tmp_path)
    try:
        identity, wire, _ = source_case()
        old = reserve_source(db, identity, wire)
        with db.db:
            db.db.execute("DELETE FROM fetch_jobs WHERE kind='patient_source_quality_supersede'")
        monkeypatch.setattr(extract_llm, "_writer_current", lambda **_: True)
        if stop == "deadline_passes_during_the_pass":
            now = [time.monotonic()]
            monkeypatch.setattr(refresh_state.time, "monotonic", lambda: now[0])

            def trace(sql):
                # The clock reaches the deadline while the pass reads the usage rows.
                if sql.lstrip().startswith("SELECT") and "kind='semantic_usage'" in sql and "reservation_id" in sql:
                    now[0] += 1000
            db.db.set_trace_callback(trace)
            try:
                assert controller._supersede_unresolved_source_requests(db, now[0] + 600) is False
            finally:
                db.db.set_trace_callback(None)
            deadline = now[0] + 600
        else:
            # Another connection holds the SQLite writer lock past the deadline.
            path = db.db.execute("PRAGMA database_list").fetchone()[2]
            with closing(sqlite3.connect(path)) as other:
                other.execute("BEGIN IMMEDIATE")
                started = time.monotonic()
                try:
                    assert controller._supersede_unresolved_source_requests(
                        db, started + refresh_state.COMMIT_MARGIN + 1) is False
                finally:
                    other.rollback()
                # The wait ends at the deadline, not at the connection's busy timeout.
                assert time.monotonic() - started < refresh_state.COMMIT_MARGIN + 5
            deadline = time.monotonic() + 600
        assert not db.db.in_transaction
        assert _usage_result(db, old.artifact_id) is None
        assert not runtime.source_requests_superseded(db.db)
        # Nothing was kept from the cut-off pass; a later pass with time left completes it.
        assert controller._supersede_unresolved_source_requests(db, deadline) is True
        assert _usage_result(db, old.artifact_id) == {"answers": {}, "invalid": [], "superseded": "unresolved_before_upgrade"}
        assert runtime.source_requests_superseded(db.db)
    finally:
        db.close()


def test_not_sent_is_only_a_seal_without_answers(tmp_path):
    db = _ledger(tmp_path)
    try:
        reservation = reserve(db)
        db.db.execute("BEGIN IMMEDIATE")
        for answers, invalid, reason in (({FACT0: ANSWER}, set(), "semantic_until_expired"),
                                         ({}, {FACT0}, "semantic_until_expired"), ({}, set(), "http_200")):
            with pytest.raises(ValueError):
                runtime.patient_summary_resolve_request_tx(db, reservation, IDENTITY, answers, invalid,
                                                           project_id=1, not_sent=reason)
        db.db.rollback()
    finally:
        db.close()


def _age(db, artifact_id, seconds):
    with db.db:
        db.db.execute("UPDATE artifacts SET created_at=created_at-? WHERE artifact_id=?", (seconds, artifact_id))


def _seal_unanswered(db, identity, ids):
    db.db.execute("BEGIN IMMEDIATE")
    try:
        return runtime.seal_unanswered_source_requests_tx(db.db, 1, identity, ids, time.time())
    finally:
        db.db.commit()


def test_unanswered_source_request_is_asked_once_more_after_the_wait(tmp_path):
    db = _ledger(tmp_path)
    try:
        identity, wire, ids = source_case()
        first = reserve_source(db, identity, wire)
        reserved_at = db.db.execute("SELECT created_at FROM artifacts WHERE artifact_id=?",
                                    (first.artifact_id,)).fetchone()[0]
        assert runtime.patient_source_reask_at(db.db, 1, identity, ids) == \
            reserved_at + semantic_usage_receipts.UNANSWERED_REASK_S
        # Before the wait nothing is sealed and the outcome stays unknown.
        assert _seal_unanswered(db, identity, ids) == 0
        assert runtime.patient_summary_request_problem(db.db, 1, identity, ids, purpose="source") == \
            "patient_summary_request_unknown"
        _age(db, first.artifact_id, semantic_usage_receipts.UNANSWERED_REASK_S)
        assert _seal_unanswered(db, identity, ids) == 1
        sealed = json.loads(db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?",
                                          (first.artifact_id,)).fetchone()[0])
        assert sealed["quality_result"] == {"answers": {}, "invalid": [], "superseded": "unanswered_after_wait"}
        assert sealed["jev_requests"] == 1     # the sealed request stays counted
        assert runtime.patient_summary_request_problem(db.db, 1, identity, ids, purpose="source") is None
        # A late answer for the sealed request is never bound.
        db.db.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError):
            runtime.patient_source_answer_binding(db.db, 1, identity, first, [ids[0]])
        db.db.rollback()
        # Asked once more; when that request is left without an answer too, it stays unknown.
        second = reserve_source(db, identity, wire)
        _age(db, second.artifact_id, 2 * semantic_usage_receipts.UNANSWERED_REASK_S)
        assert runtime.patient_source_reask_at(db.db, 1, identity, ids) is None
        assert _seal_unanswered(db, identity, ids) == 0
        assert runtime.patient_summary_request_problem(db.db, 1, identity, ids, purpose="source") == \
            "patient_summary_request_unknown"
        with pytest.raises(semantic_jev.JevError):
            reserve_source(db, identity, wire)
    finally:
        db.close()


def test_unanswered_seal_needs_a_transaction_and_leaves_malformed_requests_unknown(tmp_path):
    db = _ledger(tmp_path)
    try:
        identity, wire, ids = source_case()
        ticket = reserve_source(db, identity, wire)
        with pytest.raises(RuntimeError):
            runtime.seal_unanswered_source_requests_tx(db.db, 1, identity, ids, time.time())
        row = db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?", (ticket.artifact_id,)).fetchone()
        meta = json.loads(row[0])
        meta["timeout_seconds"] = "synthetic"
        with db.db:
            db.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?", (json.dumps(meta), ticket.artifact_id))
        _age(db, ticket.artifact_id, 2 * semantic_usage_receipts.UNANSWERED_REASK_S)
        assert runtime.patient_source_reask_at(db.db, 1, identity, ids) is None
        assert _seal_unanswered(db, identity, ids) == 0
        assert runtime.patient_summary_request_problem(db.db, 1, identity, ids, purpose="source") == \
            "patient_summary_request_unknown"
    finally:
        db.close()


def test_local_quality_reservation_is_bound_but_not_external_jev_spend(tmp_path):
    db = _ledger(tmp_path)
    try:
        wire = body()
        wire.update(model="local-jev/synthetic", judge="local", _judge_model="synthetic",
                    local_judge={"prompt": "local-jev-prompt/1"})
        fn = runtime.patient_summary_usage_reserver(
            db, project_id=1, guard=lambda _stage: None,
            daily_request_budget=0, identity=IDENTITY, purpose="summary")
        ticket = fn(wire, 10)
        row = db.db.execute("SELECT model,meta FROM artifacts WHERE artifact_id=?",
                            (ticket.artifact_id,)).fetchone()
        meta = json.loads(row[1])
        assert row[0] == "local-jev/synthetic"
        assert meta["judge_provider"] == "local"
        assert meta["judge_model"] == "synthetic"
        assert meta["judge_prompt"] == "local-jev-prompt/1"
        assert semantic_usage_receipts._quality_bound(meta) is not None
        from semantic_store import jev_usage_today
        assert jev_usage_today(db) == 0
    finally:
        db.close()


def test_local_quality_reservation_requires_complete_provenance(tmp_path):
    db = _ledger(tmp_path)
    try:
        wire = body()
        wire.update(model="local-jev/synthetic", judge="local", _judge_model="synthetic")
        fn = runtime.patient_summary_usage_reserver(
            db, project_id=1, guard=lambda _stage: None,
            daily_request_budget=0, identity=IDENTITY, purpose="summary")
        with pytest.raises(ValueError, match="patient_summary_reservation_invalid"):
            fn(wire, 10)
        assert not db.artifacts("semantic_usage")
    finally:
        db.close()


def test_local_source_quality_request_shape_is_accepted(tmp_path):
    db = _ledger(tmp_path)
    try:
        identity, wire, _fids = source_case()
        wire.update(model="local-jev/synthetic", judge="local", _judge_model="synthetic",
                    local_judge={"prompt": "local-jev-prompt/1"})
        ticket = reserve_source(db, identity, wire)
        row = db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?",
                            (ticket.artifact_id,)).fetchone()
        meta = json.loads(row[0])
        request = semantic_usage_receipts._quality_bound(meta)
        assert request is not None and request["v"] == 2
        assert meta["judge_provider"] == "local"
    finally:
        db.close()

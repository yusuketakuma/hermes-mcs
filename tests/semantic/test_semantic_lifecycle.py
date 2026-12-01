"""Observed verified -> rendered -> delivered fact sets from a read-only
ledger snapshot (semantic_lifecycle). Every fixture is synthetic: the
stored artifacts and the frozen notice are built with the production
renderer/chunker on a temp ledger."""
import semantic_render
import semantic_facts
import copy
import json
import sqlite3

import pytest

import notify_flush
import notify_sender
import semantic_blind as blind
import semantic_evaluation as evaluation
import semantic_evaluation_records
import semantic_lifecycle as lifecycle
import semantic_publication
from inference_version import CURRENT_VERSION, VERSION_KEY
from semantic_evaluation_records import EvaluationError
from semantic_render import mandatory_render, render_notice
from semantic_testkit import (CRITERIA, MANIFEST, _ledger, _message, _patient,
                              _record, v2_doc, v2_fact)

FP, POLICY, REV = "fp-synthetic", "policy-synthetic", "rev-synthetic"
TARGET = "discord:synthetic"


def _doc(facts):
    return v2_doc(facts, source={"message_id": "m1", "revision": REV,
                                 "source_fingerprint": FP})


def _meta(**extra):
    return {VERSION_KEY: CURRENT_VERSION, "fingerprint": FP, "policy_fingerprint": POLICY, **extra}


def _audit(db, doc, status="PASS", evaluated=True):
    db.artifact_add("semantic_facts_audit", json.dumps(
        {"status": status, "evaluated": evaluated, "findings": [],
         "fact_verdicts": {}}), project_id=1, message_id=1,
        meta=_meta(doc_hash=semantic_facts.doc_hash(doc), audit_status=status))


def _chain(tmp_path, facts, audit="PASS", notice=True):
    """v2 doc + fact audit + summary (stored mandatory pages) + frozen
    semantic_notice for message 1. Returns (ledger, final_id, event_id,
    chunks, summary)."""
    db = _ledger(tmp_path)
    p = _patient(db)
    p.messages = [_message(1)]
    db.save_patient(p)
    doc = _doc(facts)
    db.artifact_add("semantic_facts_v2", json.dumps(doc, ensure_ascii=False),
                    project_id=1, message_id=1, meta=_meta())
    if audit is not None:
        _audit(db, doc, audit)
    rendered = mandatory_render(doc)
    summary = {"claims": [{"section": "status", "claim_kind": "fact",
                           "text": "合成の状態記述"}],
               "limitations": [],
               "mandatory_facts": rendered["facts"],
               "mandatory_fact_ids": rendered["fact_ids"],
               "mandatory_pages": rendered["pages"],
               "mandatory_overview": rendered["overview"]}
    final_id = db.artifact_add(
        "semantic_summary", json.dumps(summary, ensure_ascii=False),
        project_id=1, message_id=1,
        meta=_meta(audit_status="PASS", publication_mode="enforce",
                   target_revision=REV))
    event_id, chunks = None, []
    if notice:
        text = render_notice(db.db, 1, 1, summary, "PASS", targets=[1],
                             quality="full", focus_mid=1)
        chunks = semantic_render.semantic_chunks(text, notify_flush.TEXT_CHUNK_WIDTH)
        event_id = db.outbox_add("semantic_notice", 1, {
            "delivery_key": "dk", "root_id": 1, "target_message_id": 1,
            "target_revision": REV, "src_event_id": 1, "text": text,
            "fingerprint": FP, "policy_version": "pv",
            "policy_fingerprint": POLICY})
    return db, final_id, event_id, chunks, summary


def _receipt(db, event_id, state, accepted, fingerprint="synthetic"):
    db.db.execute(
        "UPDATE notify_outbox SET state=?,progress=? WHERE event_id=?",
        (state, json.dumps({"next": accepted,
                            "sent": [str(i) for i in range(1, accepted + 1)],
                            "fingerprint": fingerprint, "sending": None}),
         event_id))
    db.db.commit()


def _read(tmp_path, final_id, cfg=None):
    with sqlite3.connect((tmp_path / "ledger.db").resolve().as_uri()
                         + "?mode=ro", uri=True) as con:
        con.row_factory = sqlite3.Row
        if cfg is None:
            return lifecycle.fact_lifecycle(con, final_id)
        return lifecycle.fact_lifecycle(con, final_id, cfg=cfg)


def test_full_chain_yields_equal_sets_and_complete_evaluator_lifecycle(
        tmp_path, monkeypatch):
    db, final_id, event_id, chunks, _ = _chain(
        tmp_path, [v2_fact("f1", statement="薬剤A継続"), v2_fact("f2", statement="薬剤B中止")])
    try:
        _receipt(db, event_id, "accepted", len(chunks))
        before = list(db.db.iterdump())
        record = _record(source="human")
        for stage in semantic_evaluation_records.LIFECYCLE_STAGES:
            del record["candidate"][f"{stage}_fact_ids"]
        record["artifact_ids"] = {"final_id": final_id}
        source = tmp_path / "candidate-records.jsonl"
        source.write_text(json.dumps(record, ensure_ascii=False) + "\n")
        uris = []
        real_connect = sqlite3.connect

        def connect(target, *args, **kwargs):
            uris.append(target)
            return real_connect(target, *args, **kwargs)

        monkeypatch.setattr(lifecycle.sqlite3, "connect", connect)
        assert blind.main(["--input", str(source), "--output-dir",
                           str(tmp_path / "out"), "--lifecycle-snapshot",
                           str(tmp_path / "ledger.db")]) == 0
        assert uris and all(u.endswith("?mode=ro") for u in uris)
        assert list(db.db.iterdump()) == before
        out = json.loads((tmp_path / "out" / "candidate-records.jsonl").read_text())
        cand = out["candidate"]
        assert cand["verified_fact_ids"] == ["f1", "f2"]
        assert cand["rendered_fact_ids"] == ["f1", "f2"]
        assert cand["delivered_fact_ids"] == ["f1", "f2"]
        assert out["fact_lifecycle_observations"] == {
            "verified": "pass_audit", "rendered": "pages_complete",
            "delivered": "notice_receipt"}
        report = evaluation.evaluate_records([out], MANIFEST, CRITERIA)
        assert report["fact_lifecycle"]["complete"] == 1
        assert report["fact_lifecycle"]["missing_observations"] == 0
        assert "fact_lifecycle_incomplete" not in report["gate"]["reasons"]
        # stage lists already present are never overwritten
        with pytest.raises(EvaluationError, match="lifecycle_already_present"):
            lifecycle.attach_lifecycle(str(tmp_path / "ledger.db"), [out])
    finally:
        db.close()


def test_undelivered_chunk_drops_every_fact_it_carries(tmp_path):
    facts = [v2_fact(f"f{i}", statement=f"合成事実{i}：" + "長い記述" * 12)
             for i in range(1, 41)]
    db, final_id, event_id, chunks, summary = _chain(tmp_path, facts)
    try:
        assert len(chunks) >= 3
        fingerprint = notify_sender.delivery_fingerprint(
            TARGET, chunks, [])
        _receipt(db, event_id, "failed", 1, fingerprint)
        got = _read(tmp_path, final_id,
                    {"notify_target": TARGET})["fact_ids"]
        ids = [f["fact_id"] for f in facts]
        assert got["verified"] == ids and got["rendered"] == ids
        delivered = got["delivered"]
        assert delivered and len(delivered) < len(ids)
        first_body = chunks[0]
        lines = dict(zip(summary["mandatory_fact_ids"],
                         summary["mandatory_facts"], strict=True))
        for fid in ids:
            whole = ("・" + lines[fid]) in first_body
            assert (fid in delivered) == whole
        # a line split across the chunk 1/2 boundary counts as undelivered
        split = [fid for fid in ids if fid not in delivered
                 and lines[fid][:lines[fid].index("：") + 1] in first_body]
        assert split
        # once every chunk is accepted the same notice delivers them all
        _receipt(db, event_id, "accepted", len(chunks))
        assert _read(tmp_path, final_id)["fact_ids"]["delivered"] == ids
    finally:
        db.close()


def _cli(tmp_path, final_id, config=None):
    """semantic_blind --lifecycle-snapshot on a 40-fact candidate record;
    returns (annotated record, evaluator report)."""
    record = _record(source="human")
    for stage in semantic_evaluation_records.LIFECYCLE_STAGES:
        del record["candidate"][f"{stage}_fact_ids"]
    record["candidate"]["facts"].extend(
        {"fact_id": f"f{i}"} for i in range(3, 41))
    record["artifact_ids"] = {"final_id": final_id}
    source = tmp_path / "candidate-records.jsonl"
    source.write_text(json.dumps(record, ensure_ascii=False) + "\n")
    argv = ["--input", str(source), "--output-dir", str(tmp_path / "out"),
            "--lifecycle-snapshot", str(tmp_path / "ledger.db")]
    if config is not None:
        path = tmp_path / "config.json"
        path.write_text(json.dumps(config))
        argv += ["--config", str(path)]
    assert blind.main(argv) == 0
    out = json.loads((tmp_path / "out" / "candidate-records.jsonl")
                     .read_text())
    return out, evaluation.evaluate_records([out], MANIFEST, CRITERIA)


def test_cli_credits_a_matching_partial_receipt_from_supplied_config(
        tmp_path):
    facts = [v2_fact(f"f{i}", statement=f"合成事実{i}：" + "長い記述" * 12)
             for i in range(1, 41)]
    db, final_id, event_id, chunks, summary = _chain(tmp_path, facts)
    try:
        assert len(chunks) >= 3
        _receipt(db, event_id, "failed", 1,
                 notify_sender.delivery_fingerprint(TARGET, chunks, []))
        # the sender strips the target; the reader must resolve it alike
        out, report = _cli(tmp_path, final_id,
                           {"notify_target": f"  {TARGET}  ",
                            "notify_system_target": "slack:unrelated"})
        lines = dict(zip(summary["mandatory_fact_ids"],
                         summary["mandatory_facts"], strict=True))
        expected = [f["fact_id"] for f in facts
                    if "・" + lines[f["fact_id"]] in chunks[0]]
        assert expected and len(expected) < len(facts)
        assert out["candidate"]["delivered_fact_ids"] == expected
        assert out["fact_lifecycle_observations"]["delivered"] == \
            "notice_receipt"
        assert report["fact_lifecycle"]["missing_observations"] == 0
    finally:
        db.close()


@pytest.mark.parametrize("config", [None, {}, {"notify_target": TARGET}],
                         ids=["no-config", "empty-config", "config"])
def test_cli_partial_receipt_with_changed_chunk_width_is_unprovable(
        tmp_path, monkeypatch, config):
    facts = [v2_fact(f"f{i}", statement=f"合成事実{i}：" + "長い記述" * 12)
             for i in range(1, 41)]
    db, final_id, event_id, chunks, _ = _chain(tmp_path, facts)
    try:
        assert len(chunks) >= 3
        _receipt(db, event_id, "failed", 1,
                 notify_sender.delivery_fingerprint(TARGET, chunks, []))
        monkeypatch.setattr(notify_flush, 'TEXT_CHUNK_WIDTH', 1000)
        out, report = _cli(tmp_path, final_id, config)
        assert "delivered_fact_ids" not in out["candidate"]
        assert out["fact_lifecycle_observations"]["delivered"] == \
            "notice_receipt_unprovable"
        assert report["fact_lifecycle"]["missing_observations"] == 1
    finally:
        db.close()


@pytest.mark.parametrize("fingerprint", [None, 7, "wrong"])
def test_partial_receipt_without_valid_fingerprint_is_unprovable(
        tmp_path, fingerprint):
    facts = [v2_fact(f"f{i}", statement=f"合成事実{i}：" + "長い記述" * 12)
             for i in range(1, 41)]
    db, final_id, event_id, chunks, _ = _chain(tmp_path, facts)
    try:
        _receipt(db, event_id, "failed", 1, fingerprint)
        got = _read(tmp_path, final_id, {"notify_target": TARGET})
        assert "delivered" not in got["fact_ids"]
        assert got["observations"]["delivered"] == \
            "notice_receipt_unprovable"
    finally:
        db.close()


def test_unprovable_delivery_omits_the_stage(tmp_path):
    db, final_id, _, _, _ = _chain(tmp_path, [v2_fact("f1", statement="薬剤A継続")],
                                   notice=False)
    try:
        got = _read(tmp_path, final_id)
        assert "delivered" not in got["fact_ids"]
        assert got["observations"]["delivered"] == "notice_missing"
        assert got["fact_ids"]["rendered"] == ["f1"]
    finally:
        db.close()


def test_accepted_state_without_full_receipt_is_unprovable(tmp_path):
    db, final_id, event_id, chunks, _ = _chain(
        tmp_path, [v2_fact("f1", statement="薬剤A継続")])
    try:
        _receipt(db, event_id, "accepted", 0)
        got = _read(tmp_path, final_id)
        assert "delivered" not in got["fact_ids"]
        assert got["observations"]["delivered"] == "notice_receipt_unprovable"
        record = _record(source="human")
        del record["candidate"]["delivered_fact_ids"]
        report = evaluation.evaluate_records([record], MANIFEST, CRITERIA)
        assert report["fact_lifecycle"]["missing_observations"] == 1
        assert "fact_lifecycle_incomplete" in report["gate"]["reasons"]
    finally:
        db.close()


LATER = ("later_needs_review", "stale_doc", "later_unevaluated",
         "later_other_doc")


def _later_audit(db, facts, audit):
    """Rows appended after the PASS for the generation's doc."""
    if audit == "later_needs_review":
        _audit(db, _doc(facts), "NEEDS_REVIEW")
    if audit == "later_unevaluated":
        # a newer unevaluated run on the same doc: the drain re-audits
        # instead of reusing the older PASS, so it is not verified
        _audit(db, _doc(facts), "PENDING", evaluated=False)
    if audit == "later_other_doc":
        # the newest audit judged another document hash
        _audit(db, _doc([v2_fact("f8", statement="別文書")]))


@pytest.mark.parametrize("audit", [None, "NEEDS_REVIEW", *LATER])
def test_non_pass_fact_audit_leaves_verified_unobserved(tmp_path, audit):
    facts = [v2_fact("f1", statement="薬剤A継続")]
    db, final_id, event_id, chunks, _ = _chain(
        tmp_path, facts, audit="PASS" if audit in LATER else audit)
    try:
        _later_audit(db, facts, audit)
        if audit == "stale_doc":
            # a newer (e.g. repaired) doc for the generation has no audit
            newer = _doc([v2_fact("f1", statement="薬剤A継続"), v2_fact("f9", statement="合成")])
            db.artifact_add("semantic_facts_v2", json.dumps(newer),
                            project_id=1, message_id=1, meta=_meta())
        _receipt(db, event_id, "accepted", len(chunks))
        got = _read(tmp_path, final_id)
        assert "verified" not in got["fact_ids"]
        assert got["observations"]["verified"] in (
            "fact_audit_missing", "fact_audit_not_pass")
        # later stages are observed on their own — never imputed
        assert got["fact_ids"]["rendered"] == ["f1"]
        assert got["fact_ids"]["delivered"] == ["f1"]
    finally:
        db.close()


@pytest.mark.parametrize("audit", ["PASS", "NEEDS_REVIEW", "later_needs_review",
                                   "later_unevaluated", "later_other_doc"])
def test_verified_stage_matches_the_publication_gate(tmp_path, audit):
    """The evaluation's verified stage and the re-projection gate judge
    the same stored audit (semantic_audit.fact_audit_verdict): one never
    accepts a document the other rejects."""
    facts = [v2_fact("f1", statement="薬剤A継続")]
    db, final_id, _, _, _ = _chain(
        tmp_path, facts, audit="PASS" if audit in LATER else audit,
        notice=False)
    try:
        _later_audit(db, facts, audit)
        doc_hash = semantic_facts.doc_hash(_doc(facts))
        gate_doc, reason = semantic_publication.reproject_doc(
            db.db, 1, _meta(doc_hash=doc_hash))
        got = _read(tmp_path, final_id)
        if audit == "PASS":
            assert gate_doc == _doc(facts) and reason is None
            assert got["fact_ids"]["verified"] == ["f1"]
        else:
            assert gate_doc is None and reason == "audit_not_pass"
            assert "verified" not in got["fact_ids"]
    finally:
        db.close()


def test_artifact_binding_is_checked(tmp_path):
    db, final_id, _, _, _ = _chain(tmp_path, [v2_fact("f1", statement="薬剤A継続")])
    try:
        other = db.artifact_add("semantic_candidate", "{}", project_id=1,
                                message_id=1,
                                meta={"fingerprint": "another"})
        record = copy.deepcopy(_record())
        record["artifact_ids"] = {"final_id": final_id, "candidate_id": other}
        for stage in semantic_evaluation_records.LIFECYCLE_STAGES:
            del record["candidate"][f"{stage}_fact_ids"]
        with pytest.raises(EvaluationError, match="artifact_source_mismatch"):
            lifecycle.attach_lifecycle(str(tmp_path / "ledger.db"), [record])
        record["artifact_ids"] = {"final_id": other}
        with pytest.raises(EvaluationError, match="artifact_missing"):
            lifecycle.attach_lifecycle(str(tmp_path / "ledger.db"), [record])
    finally:
        db.close()


@pytest.mark.parametrize("fact_ids", [[{}], [[]], [1], [None], [""]])
def test_malformed_page_fact_ids_leave_rendered_unobserved(tmp_path, fact_ids):
    db, final_id, _, _, summary = _chain(tmp_path, [v2_fact("f1")], notice=False)
    try:
        summary["mandatory_pages"][0]["fact_ids"] = fact_ids
        with db.db:
            db.db.execute("UPDATE artifacts SET content=? WHERE artifact_id=?",
                          (json.dumps(summary), final_id))
        result = _read(tmp_path, final_id)
        assert "rendered" not in result["fact_ids"]
        assert "delivered" not in result["fact_ids"]
        assert result["observations"]["rendered"] == "pages_invalid"
        assert result["observations"]["delivered"] == "rendered_unobserved"
    finally:
        db.close()


# An unsent semantic_notice (no accepted chunk) is observed as delivered=[].
@pytest.mark.parametrize("cfg", [None, {"notify_target": TARGET}])
@pytest.mark.parametrize("progress", ["null", "zero"])
def test_unsent_notice_yields_empty_delivered(tmp_path, cfg, progress):
    db, final_id, event_id, _, _ = _chain(
        tmp_path, [v2_fact("f1", statement="薬剤A継続")])
    try:
        if progress == "zero":
            _receipt(db, event_id, "pending", 0, None)
        got = _read(tmp_path, final_id, cfg)
        assert got["fact_ids"]["delivered"] == []
        assert got["observations"]["delivered"] == "notice_receipt"
    finally:
        db.close()

"""Unreadable stored JSON stays isolated at receipt, publication, send and reporting boundaries."""
from semantic_testkit import stage_ledger
import semantic_notice
import semantic_send_gate
import semantic_transport
import json
import pytest

from inference_version import CURRENT_VERSION, VERSION_KEY
from ledger import Ledger
import semantic_publication as v4
import semantic_conversion as cohort
import semantic_send_gate as send_gate
import semantic_observe as observe
from semantic_projection import PROJECTION_VERSION
from semantic_testkit import _message
from test_semantic_poison_rows import poison_json
import semantic_circuit


@pytest.fixture
def ledger(tmp_path):
    result = Ledger(str(tmp_path / "synthetic.db"))
    result.save_messages([_message(mid=1)])
    yield result
    result.close()


def test_stage_receipt_can_replace_unreadable_previous_receipt(ledger):
    v4.record_stage(ledger, 1, 1, "fp", "policy", "s0_prep", "done")
    ledger.db.execute("UPDATE artifacts SET content=? WHERE kind=?", (poison_json(ledger), v4.KIND_V4_STAGE))
    ledger.db.commit()
    v4.record_stage(ledger, 1, 1, "fp", "policy", "s0_prep", "done")
    assert len(stage_ledger(ledger, 1, "fp")) == 1


def test_cohort_history_ignores_unreadable_siblings(ledger):
    ledger.artifact_add(cohort.KIND_V4_COHORT, '{"cohort":"SYNTH"}')
    ledger.artifact_add(cohort.KIND_V4_COHORT, poison_json(ledger))
    assert cohort.cohort_document(ledger.db, "SYNTH") == {"cohort": "SYNTH"}
    ledger.artifact_add(cohort.KIND_V4_ITEM, '{"cohort":"SYNTH","message_id":1,"action":"needs_review"}')
    ledger.artifact_add(cohort.KIND_V4_ITEM, poison_json(ledger))
    assert cohort.cohort_items_done(ledger.db, "SYNTH")[1]["action"] == "needs_review"


def test_current_v4_unreadable_content_is_unavailable(ledger):
    revision = ledger.db.execute("SELECT content_hash FROM messages WHERE message_id=1").fetchone()[0]
    aid = ledger.artifact_add(v4.KIND_V4, '{"meds":[]}', project_id=1, message_id=1,
                              meta={VERSION_KEY: CURRENT_VERSION, "hash": revision, "engine_version": 4, "extract_version": 4, "doc_hash": "d",
                                    "projection_version": PROJECTION_VERSION})
    assert v4.current_v4(ledger, 1, revision)
    ledger.db.execute("UPDATE artifacts SET content=? WHERE artifact_id=?", (poison_json(ledger), aid))
    ledger.db.commit()
    assert v4.current_v4(ledger, 1, revision) is None


def test_send_summary_and_origin_readers_reject_unreadable_rows(ledger):
    ledger.artifact_add("semantic_summary", poison_json(ledger), project_id=1, message_id=1,
                        meta={"audit_status": "PASS", "publication_mode": "enforce", "policy_fingerprint": "policy"})
    assert semantic_send_gate.current_summary(ledger.db, 1, 1, {}, 'policy') is None
    eid = ledger.outbox_add("new_messages", 1, {})
    ledger.db.execute("UPDATE notify_outbox SET payload=? WHERE event_id=?", (poison_json(ledger), eid))
    ledger.db.commit()
    with pytest.raises(send_gate._SourceUnverified):
        send_gate._source_event(ledger.db, 1, eid)


def test_poison_delivery_payload_does_not_hide_valid_delivery_key(ledger):
    eid = ledger.outbox_add("semantic_notice", 1, {})
    ledger.db.execute("UPDATE notify_outbox SET payload=? WHERE event_id=?", (poison_json(ledger), eid))
    ledger.db.commit()
    ledger.outbox_add("semantic_notice", 1, {"delivery_key": "SYNTH-key"})
    assert semantic_notice.outbox_has_delivery(ledger.db, "SYNTH-key")


def test_observe_ignores_unreadable_metric_rows(ledger):
    raw = poison_json(ledger)
    ledger.artifact_add("semantic_drain_run", raw)
    aid = ledger.artifact_add("extract_llm", "{}", meta={})
    ledger.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?", (raw, aid))
    ledger.db.commit()
    assert observe._recent_runs(ledger.db)["runs"] == 0
    assert observe._extract_recent(ledger.db)["artifacts"] == 0


def test_deep_circuit_content_preserves_bounded_fail_closed_cooldown(ledger, recursion_limited_json):
    raw = '[' * 20000 + '0' + ']' * 20000
    with pytest.raises(RecursionError):
        json.loads(raw)
    aid = ledger.artifact_add(semantic_circuit._CIRCUIT_ARTIFACT_KIND, raw)
    created_at = ledger.db.execute("SELECT created_at FROM artifacts WHERE artifact_id=?", (aid,)).fetchone()[0]
    assert semantic_circuit.circuit_open(ledger, created_at + 1)
    assert not semantic_circuit.circuit_open(ledger, created_at + semantic_circuit._CIRCUIT_COOLDOWN_SECONDS + 1)


@pytest.mark.parametrize("path_attr,reader", [("_FMT_PATH", semantic_transport._format_marks), ("_LONG_PATH", semantic_transport._long_marks)])
def test_deep_private_marker_cache_does_not_stop_model_preparation(tmp_path, monkeypatch, path_attr, reader, recursion_limited_json):
    path = tmp_path / "synthetic-markers.json"
    raw = '[' * 20000 + '0' + ']' * 20000
    with pytest.raises(RecursionError):
        json.loads(raw)
    path.write_text(raw)
    monkeypatch.setattr(semantic_transport, path_attr, str(path))
    assert reader() == {}

"""Automatic replacements retain source-grounded negation and nonpatient assertions."""
import extract_llm_context
import extract_llm_prepare
import extract_llm_provider
import extract_llm_qc
import extract_llm_resident
import extract_llm_runner
import extract_llm_selection
import extract_llm_source_contract
import extract_llm_store
import json

import pytest

import extract_llm as llm
import cloud_inference
import inference_dependency_loss
from inference_version import CURRENT_VERSION, LEGACY_VERSION, VERSION_KEY
from extract_testkit import _hash, _ledger, _message, _qc_artifact

BODY = "本人に息切れはありません。家族には軽い発熱があります。"
PRIOR = {"summary": "合成の報告", "symptoms": [
    {"text": "息切れ", "negated": True, "status": "ongoing", "subject": "patient", "evidence": "本人に息切れはありません。"},
    {"text": "発熱", "negated": False, "status": "ongoing", "subject": "family", "evidence": "家族には軽い発熱があります。"}]}


@pytest.mark.parametrize(("field", "value"), [
    ("daily_request_budget", 3), ("daily_cost_limit_usd", 1), ("monthly_cost_limit_usd", 2),
    ("max_concurrency", 1), ("usd_jpy", 100), ("window_budget_usd", 3),
    ("window_start", "2026-10-30T00:00:00+09:00"), ("until", "2026-11-01T00:00:00+09:00"),
    ("provider_budgets", {"openai": {"daily_cost_limit_usd": 1, "monthly_cost_limit_usd": 2}}),
])
def test_context_keeps_received_result_across_cloud_operating_limit_changes(field, value):
    base = {"semantic": {"mode": "shadow", "project_ids": [1], "daily_request_budget": 10},
            "cloud_llm": {"mode": "on", "provider": "openai", "project_ids": [1]}}
    changed = {**base, "cloud_llm": {**base["cloud_llm"], field: value}}
    assert llm._same_but_operating_limits(changed, base)


@pytest.mark.parametrize(("section", "field", "value"), [
    ("cloud_llm", "mode", "off"), ("cloud_llm", "provider", "anthropic"),
    ("cloud_llm", "project_ids", [2]), ("semantic", "daily_request_budget", 11),
])
def test_context_rejects_changed_scope_mode_provider_or_jev_budget(section, field, value):
    base = {"semantic": {"mode": "shadow", "project_ids": [1], "daily_request_budget": 10},
            "cloud_llm": {"mode": "on", "provider": "openai", "project_ids": [1]}}
    changed = {**base, section: {**base[section], field: value}}
    assert not llm._same_but_operating_limits(changed, base)


def _bound_row(db):
    row = dict(db.db.execute("SELECT * FROM messages WHERE message_id=1").fetchone())
    row["_source_binding"] = inference_dependency_loss.source_binding(db.db, row["project_id"], row["message_id"])
    return row


def seed(tmp_path, *, version=None, body=BODY):
    db = _ledger(tmp_path)
    db.save_messages([_message(body=body)])
    row = _bound_row(db)
    aid = db.artifact_add("extract_llm", json.dumps(PRIOR, ensure_ascii=False), project_id=1, message_id=1,
        meta={VERSION_KEY: CURRENT_VERSION, "hash": _hash(db),
              "source_binding": row["_source_binding"],
              "extract_version": llm.EXTRACT_VERSION - 1 if version is None else version})
    return db, aid, row


def test_a_resident_pass_stays_local_while_only_the_backlog_is_reopened(tmp_path, monkeypatch):
    """The bounded reopening covers the receipted history scope the background worker selects."""
    import cloud_policy
    db, _, _ = seed(tmp_path)
    try:
        cfg = {"cloud_llm": {"mode": "on", "provider": "anthropic", "project_ids": [1],
                             "window_start": "2026-11-01T00:00:00+09:00", "window_budget_usd": 60,
                             "reextract_backlog_until": "2999-01-01T00:00:00+09:00"}}
        monkeypatch.setattr(cloud_policy, "api_key", lambda *a: "synthetic-key")
        for module in (llm, extract_llm_context, extract_llm_prepare, extract_llm_provider, extract_llm_qc,
                       extract_llm_resident, extract_llm_runner, extract_llm_selection, extract_llm_store):
            monkeypatch.setattr(module, "load_config", lambda: cfg)
        monkeypatch.setattr(cloud_inference, 'load_config', lambda: cfg)
        assert cloud_policy.reextract_planned(cfg) and not cloud_policy.eligible(cfg, "reextract", 1)
        pending, _ = llm._select_pending(db, 1, None, None, False)
        jobs, skipped, blocked = llm._prepare_jobs(db, pending, ("", "synthetic-local"), False)
        assert len(jobs) == 1 and skipped == blocked == 0
        assert jobs[0][0]["_cloud_mode"] == "off" and jobs[0][0]["_target"][1] == "synthetic-local"
        # Positive control: the same row takes the cloud under the unconditional route.
        monkeypatch.setattr(cloud_policy, "send_route", lambda route: True)
        jobs, _, _ = llm._prepare_jobs(db, pending, ("", "synthetic-local"), False)
        assert jobs[0][0]["_cloud_mode"] == "on"
    finally:
        db.close()


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_closed_individual_dryrun_stays_local_without_usage_estimate(tmp_path, monkeypatch, provider):
    db, _, _ = seed(tmp_path)
    try:
        cfg = {"cloud_llm": {"mode": "dry_run", "provider": provider, "project_ids": [1]}}
        monkeypatch.setattr(llm, "load_config", lambda: cfg)
        monkeypatch.setattr(extract_llm_context, 'load_config', llm.load_config)
        monkeypatch.setattr(extract_llm_prepare, 'load_config', llm.load_config)
        monkeypatch.setattr(extract_llm_provider, 'load_config', llm.load_config)
        monkeypatch.setattr(extract_llm_qc, 'load_config', llm.load_config)
        monkeypatch.setattr(extract_llm_resident, 'load_config', llm.load_config)
        monkeypatch.setattr(extract_llm_runner, 'load_config', llm.load_config)
        monkeypatch.setattr(extract_llm_selection, 'load_config', llm.load_config)
        monkeypatch.setattr(extract_llm_store, 'load_config', llm.load_config)
        monkeypatch.setattr(cloud_inference, 'load_config', lambda: cfg)
        monkeypatch.setattr(llm, "_rerender_cards", lambda *_args: None)
        monkeypatch.setattr(extract_llm_store, '_rerender_cards', llm._rerender_cards)
        monkeypatch.setattr(cloud_inference, "CloudInferenceUnit", lambda *_args, **_kwargs: pytest.fail("dry run sent a request"))
        pending, _ = llm._select_pending(db, 1, None, None, False)
        jobs, skipped, blocked = llm._prepare_jobs(db, pending, ("", "synthetic-local"), False)
        assert len(jobs) == 1 and skipped == blocked == 0
        row = jobs[0][0]
        assert row["_cloud_mode"] == "off"
        assert row["_target"][1] == "synthetic-local"
        assert not db.artifacts("cloud_usage_dryrun")
        assert llm._replace_current(db, row, json.dumps(PRIOR, ensure_ascii=False))
        assert not db.artifacts("cloud_usage_dryrun")
    finally:
        db.close()


@pytest.mark.parametrize("route", ["upgrade", "thin", "qc"])
def test_automatic_replacements_preserve_the_original_artifact_and_stop_repeating(tmp_path, route):
    db, aid, row = seed(tmp_path, version=None if route == "upgrade" else llm.EXTRACT_VERSION)
    try:
        if route == "thin":
            # One assertion on a long body qualifies for the actual thin retry.
            db.save_messages([_message(body=BODY + "合成の経過報告です。" * 40)])
            row = _bound_row(db)
            with db.db:
                db.db.execute("UPDATE artifacts SET content=?,meta=? WHERE artifact_id=?",
                    (json.dumps({"symptoms": PRIOR["symptoms"][:1]}), json.dumps({
                        VERSION_KEY: CURRENT_VERSION, "hash": row["content_hash"],
                        "source_binding": row["_source_binding"],
                        "extract_version": llm.EXTRACT_VERSION}), aid))
        if route == "qc":
            _qc_artifact(db, 1, aid, row["content_hash"], {"qc": "done", "items": [{
                "section": "symptoms", "verdict": "NO_MATCH", "item": PRIOR["symptoms"][0]}]})
        assert db.db.execute("SELECT 1 FROM messages m WHERE " + llm.pending_pred(db.db)).fetchone()
        original = dict(db.db.execute("SELECT * FROM artifacts WHERE artifact_id=?", (aid,)).fetchone())
        kwargs = {"extra_meta": {"thin_retried": True}} if route == "thin" else (
            {"qc_fix": {"qc": 123, "applied": True}} if route == "qc" else {})
        for _ in range(2):
            assert llm._replace_current(db, row, json.dumps({"summary": "合成の候補", "symptoms": []}), **kwargs) is False
        assert dict(db.db.execute("SELECT * FROM artifacts WHERE artifact_id=?", (aid,)).fetchone()) == original
        receipts = db.artifacts("extract_upgrade_v1", message_id=1)
        assert len(receipts) == 1
        receipt = json.loads(receipts[0]["content"])
        assert receipt["state"] == "held_prior" and receipt["prior_artifact_id"] == aid
        assert receipt["target_version"] == llm.EXTRACT_VERSION
        assert not db.db.execute("SELECT 1 FROM messages m WHERE " + llm.pending_pred(db.db)).fetchone()
    finally:
        db.close()


def test_adding_attributes_to_protected_items_is_not_information_loss(tmp_path):
    db, aid, row = seed(tmp_path)
    try:
        candidate = json.loads(json.dumps(PRIOR))
        candidate["symptoms"][1]["severity"] = "mild"
        assert llm._replace_current(db, row, json.dumps(candidate)) is True
        assert not db.db.execute("SELECT 1 FROM artifacts WHERE artifact_id=?", (aid,)).fetchone()
        assert not db.artifacts("extract_upgrade_v1")
    finally:
        db.close()


def test_an_edited_body_does_not_inherit_a_prior_hashs_protection(tmp_path):
    db, _, _ = seed(tmp_path)
    try:
        db.save_messages([_message(body="本人の息切れが改善しました。")])
        row = _bound_row(db)
        assert llm._replace_current(db, row, json.dumps({"summary": "合成の新しい報告"})) is True
        assert not db.artifacts("extract_upgrade_v1")
    finally:
        db.close()


def test_replacement_rejects_the_old_source_occurrence_after_body_aba(tmp_path):
    db, aid, stale_row = seed(tmp_path)
    try:
        db.save_messages([_message(body="本人の息切れが改善しました。")])
        db.save_messages([_message(body=BODY)])
        original = dict(db.db.execute("SELECT * FROM artifacts WHERE artifact_id=?", (aid,)).fetchone())
        assert _bound_row(db)["_source_binding"] != stale_row["_source_binding"]
        assert llm._replace_current(db, stale_row, '{"summary":"合成の候補"}') is False
        assert dict(db.db.execute("SELECT * FROM artifacts WHERE artifact_id=?", (aid,)).fetchone()) == original
        assert not db.artifacts(llm.UPGRADE_KIND)
    finally:
        db.close()


def test_legacy_inference_generation_still_protects_original_assertions(tmp_path):
    db, aid, row = seed(tmp_path)
    try:
        meta = json.loads(db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?", (aid,)).fetchone()[0])
        meta[VERSION_KEY] = LEGACY_VERSION
        with db.db:
            db.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?", (json.dumps(meta), aid))
        original = dict(db.db.execute("SELECT * FROM artifacts WHERE artifact_id=?", (aid,)).fetchone())
        assert llm._replace_current(db, row, '{"summary":"合成の候補"}') is False
        assert dict(db.db.execute("SELECT * FROM artifacts WHERE artifact_id=?", (aid,)).fetchone()) == original
        receipt = json.loads(db.artifacts(llm.UPGRADE_KIND)[0]["content"])
        assert receipt["state"] == "held_prior" and receipt["prior_artifact_id"] == aid
    finally:
        db.close()


def test_unverified_prior_assertions_do_not_freeze_a_correction(tmp_path):
    db, aid, row = seed(tmp_path)
    try:
        with db.db:
            db.db.execute("UPDATE artifacts SET content=? WHERE artifact_id=?", (json.dumps({
                "symptoms": [{"text": "発熱", "negated": True, "subject": "family", "evidence": "本文にない引用"}]}), aid))
        assert llm._replace_current(db, row, json.dumps({"summary": "合成の候補"})) is True
    finally:
        db.close()


def test_a_located_legacy_negation_is_protected_even_without_new_optional_flags(tmp_path):
    db, aid, row = seed(tmp_path)
    try:
        with db.db:
            db.db.execute("UPDATE artifacts SET content=? WHERE artifact_id=?", (json.dumps({"symptoms": [{
                "text": "息切れ", "negated": True, "evidence": "本人に息切れはありません。"}]}), aid))
        assert llm._replace_current(db, row, json.dumps({"summary": "合成の候補"})) is False
        assert db.db.execute("SELECT 1 FROM artifacts WHERE artifact_id=?", (aid,)).fetchone()
    finally:
        db.close()


def test_human_confirmed_feedback_can_correct_an_old_wrong_flag(tmp_path, monkeypatch):
    from adapters.common import envelopes
    import mcs_requests
    db, aid, _ = seed(tmp_path)
    try:
        row = _bound_row(db)
        assert llm._replace_current(db, row, '{"summary":"合成の弱い自動候補"}') is False
        request = envelopes.extract_feedback("synthetic-operator", {"project_id": 1, "extract_ref": {
            "message_id": 1, "artifact_id": aid}}, "symptoms", "合成の確認結果")
        assert mcs_requests.apply_command(db, request)["outcome"] == "applied"
        calls = []
        monkeypatch.setattr(llm, "llm_extract", lambda *a, **k: calls.append(1) or {"summary": "人の確認に基づく合成訂正"})
        monkeypatch.setattr(extract_llm_runner, 'llm_extract', llm.llm_extract)
        assert llm.run_pending(db, limit=1, budget_s=10)["done"] == 1
        assert calls == [1]
        result = db.artifacts("extract_llm", message_id=1)
        assert len(result) == 1 and json.loads(result[0]["meta"])["human_fix"]["applied"] is True
    finally:
        db.close()


@pytest.mark.parametrize("field,item,body", [
    ("labs", {"name": "CRP", "value": 1, "subject": "family", "status": "current",
              "evidence": "家族のCRPは1です。"}, "家族のCRPは1です。"),
    ("patient_context", {"category": "living", "text": "独居", "subject": "other",
                         "evidence": "知人は独居です。"}, "知人は独居です。"),
])
def test_nonpatient_labs_and_context_are_also_protected(tmp_path, field, item, body):
    db, aid, row = seed(tmp_path, body=body)
    try:
        with db.db:
            db.db.execute("UPDATE artifacts SET content=? WHERE artifact_id=?",
                          (json.dumps({field: [item]}), aid))
        assert llm._replace_current(db, row, '{"summary":"合成の候補"}') is False
        assert json.loads(db.artifacts(llm.UPGRADE_KIND)[0]["content"])["lost"] == {field: 1}
    finally:
        db.close()


def test_lost_protection_settles_as_held_not_success_or_infinite_retry(tmp_path, monkeypatch):
    db, aid, _ = seed(tmp_path)
    calls = []
    monkeypatch.setattr(llm, "llm_extract", lambda *a, **k: calls.append(1) or {"summary": "合成の弱い候補"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', llm.llm_extract)
    try:
        result = llm.run_pending(db, limit=1, budget_s=10)
        assert (result["done"], result["held_prior"], result["deferred"], result["left"]) == (0, 1, 0, None)
        assert llm.run_pending(db, limit=1, budget_s=10)["selected"] == 0
        assert calls == [1] and db.db.execute("SELECT 1 FROM artifacts WHERE artifact_id=?", (aid,)).fetchone()
        status = llm.upgrade_status(db.db, model=llm.MODEL)
        assert status["held_prior"] == 1 and status["done_clean"] == status["pending"] == 0
    finally:
        db.close()


@pytest.mark.parametrize("route", ["thin", "qc"])
def test_actual_quality_retry_routes_reject_lost_protected_facts(tmp_path, monkeypatch, route):
    body = BODY + ("合成の経過報告です。" * 40 if route == "thin" else "")
    db, aid, _ = seed(tmp_path, version=llm.EXTRACT_VERSION, body=body)
    calls = []
    monkeypatch.setattr(llm, "llm_extract", lambda *a, **k: calls.append(1) or {"summary": "合成の弱い候補"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', llm.llm_extract)
    try:
        if route == "thin":
            with db.db:
                db.db.execute("UPDATE artifacts SET content=? WHERE artifact_id=?",
                              (json.dumps({"symptoms": PRIOR["symptoms"][:1]}), aid))
        else:
            _qc_artifact(db, 1, aid, _hash(db), {"qc": "done", "items": [{
                "section": "symptoms", "verdict": "NO_MATCH", "item": PRIOR["symptoms"][0]}]})
        original = dict(db.db.execute("SELECT * FROM artifacts WHERE artifact_id=?", (aid,)).fetchone())
        result = llm.run_pending(db, limit=1, budget_s=10)
        assert result["done"] == 0 and result["held_prior"] == 1
        assert dict(db.db.execute("SELECT * FROM artifacts WHERE artifact_id=?", (aid,)).fetchone()) == original
        assert llm.run_pending(db, limit=1, budget_s=10)["selected"] == 0 and calls == [1]
    finally:
        db.close()


@pytest.mark.parametrize("change", ["hash", "prior_artifact_id", "target_version", "contract", "project", "invalidated"])
def test_a_hold_is_only_valid_for_its_exact_source_and_contract(tmp_path, change):
    db, _, row = seed(tmp_path)
    try:
        assert llm._replace_current(db, row, '{"summary":"合成の候補"}') is False
        artifact = db.artifacts(llm.UPGRADE_KIND)[0]
        receipt = json.loads(artifact["content"])
        meta = json.loads(artifact["meta"])
        if change == "project":
            with db.db:
                db.db.execute("UPDATE artifacts SET project_id=NULL WHERE artifact_id=?", (artifact["artifact_id"],))
        else:
            if change == "invalidated":
                meta["invalidated"] = True
            else:
                receipt[change] = -1 if change in ("prior_artifact_id", "target_version") else "stale"
            with db.db:
                db.db.execute("UPDATE artifacts SET content=?,meta=? WHERE artifact_id=?",
                              (json.dumps(receipt), json.dumps(meta), artifact["artifact_id"]))
        assert db.db.execute("SELECT 1 FROM messages m WHERE " + llm.pending_pred(db.db)).fetchone()
    finally:
        db.close()


def test_failed_human_feedback_never_relabels_old_content_as_the_new_generation(tmp_path, monkeypatch):
    from adapters.common import envelopes
    import mcs_requests
    db, aid, _ = seed(tmp_path)
    monkeypatch.setattr(llm, "llm_extract", lambda *a, **k: None)
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', llm.llm_extract)
    monkeypatch.setattr(llm, "_llm_up", lambda **k: True)
    monkeypatch.setattr(extract_llm_runner, '_llm_up', llm._llm_up)
    try:
        request = envelopes.extract_feedback("synthetic-operator", {"project_id": 1, "extract_ref": {
            "message_id": 1, "artifact_id": aid}}, "symptoms", "合成の確認結果")
        assert mcs_requests.apply_command(db, request)["outcome"] == "applied"
        result = llm.run_pending(db, limit=1, budget_s=10)
        assert result["failed"] == 1 and result["deferred"] == result["done"] == 0
        kept = db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?", (aid,)).fetchone()
        assert json.loads(kept["meta"])["extract_version"] == llm.EXTRACT_VERSION - 1
        assert db.db.execute("SELECT (" + llm._human_flagged_sql() + ") FROM messages m").fetchone()[0] is None
        # A normal generation upgrade remains possible; only this report is consumed.
        assert db.db.execute("SELECT 1 FROM messages m WHERE " + llm.pending_pred(db.db)).fetchone()
    finally:
        db.close()


def test_terminal_upgrade_failure_keeps_prior_and_remains_revivable(tmp_path):
    db, aid, row = seed(tmp_path)
    try:
        llm._fail(db, row, 4)
        assert db.db.execute("SELECT 1 FROM artifacts WHERE artifact_id=?", (aid,)).fetchone()
        receipt = json.loads(db.artifacts(llm.UPGRADE_KIND)[0]["content"])
        assert receipt["reason"] == "attempts_exhausted" and receipt["prior_artifact_id"] == aid
        assert llm.upgrade_status(db.db, model=llm.MODEL)["failed"] == 1
        import time
        assert llm.revive_failed(db, now=time.time() + llm.REVIVE_COOLDOWN_S + 1)["revived"] == 1
        assert llm.upgrade_status(db.db, model=llm.MODEL)["pending"] == 1
    finally:
        db.close()


def test_dropped_unprotected_facts_are_counted_on_an_actual_new_result(tmp_path):
    db, aid, row = seed(tmp_path, body="本人に発熱があります。")
    try:
        with db.db:
            db.db.execute("UPDATE artifacts SET content=? WHERE artifact_id=?", (json.dumps({"symptoms": [{
                "text": "発熱", "status": "ongoing", "subject": "patient", "negated": False,
                "evidence": "本人に発熱があります。"}]}), aid))
        assert llm._replace_current(db, row, '{"summary":"合成の新結果"}') is True
        comparison = json.loads(db.artifacts(llm.KIND)[0]["meta"])["upgrade"]
        assert comparison == {"prior_artifact_id": aid, "prior_version": llm.EXTRACT_VERSION - 1, "facts_lost": 1}
    finally:
        db.close()


def test_prior_is_read_after_the_write_lock_including_a_concurrent_correction(tmp_path):
    db, _, row = seed(tmp_path)
    other = _ledger(tmp_path)
    published = []

    def publish_before_lock(sql):
        if not published and sql == "BEGIN IMMEDIATE":
            published.append(other.artifact_add(llm.KIND, json.dumps(PRIOR), project_id=1, message_id=1,
                meta={VERSION_KEY: CURRENT_VERSION, "hash": row["content_hash"],
                      "source_binding": row["_source_binding"],
                      "extract_version": llm.EXTRACT_VERSION - 1}))
    db.db.set_trace_callback(publish_before_lock)
    try:
        assert llm._replace_current(db, row, '{"summary":"合成の弱い候補"}') is False
        assert len(published) == 1
        receipt = json.loads(db.artifacts(llm.UPGRADE_KIND)[0]["content"])
        assert receipt["prior_artifact_id"] == published[0]
        assert db.db.execute("SELECT 1 FROM artifacts WHERE artifact_id=?", (published[0],)).fetchone()
    finally:
        db.db.set_trace_callback(None)
        other.close()
        db.close()


def _patch_loaded_digests(monkeypatch, changed):
    # Change the one dict every importer shares: rebinding a module's name would leave the
    # hold contract reading the unchanged dict through its own import.
    for name, digest in changed.items():
        monkeypatch.setitem(llm._LOADED_SOURCE_DIGESTS, name, digest)


@pytest.mark.parametrize("source_label", sorted(llm._LOADED_SOURCE_DIGESTS))
def test_an_update_of_any_loaded_source_keeps_the_hold_and_the_patient_complete(
        tmp_path, monkeypatch, source_label):
    # Every production update that touched a hashed source used to release each hold and
    # send the same post back through the model, which un-completed its patient.
    import semantic_candidate
    db, aid, row = seed(tmp_path)
    try:
        assert not llm._replace_current(db, row, '{"summary":"合成の候補"}')
        assert llm.patient_extraction_complete(db, 1)
        contract = llm._upgrade_contract()
        fingerprint = semantic_candidate.candidate_fingerprint({})
        assert len(llm._LOADED_SOURCE_DIGESTS[source_label]) == 64
        _patch_loaded_digests(monkeypatch, {source_label: "synthetic-changed-loaded-source"})
        assert llm._upgrade_contract() == contract
        # Source digests no longer feed the fingerprint either (#899): updating a
        # hashed source moves neither the hold contract nor the candidate identity.
        assert semantic_candidate.candidate_fingerprint({}) == fingerprint
        assert not db.db.execute("SELECT 1 FROM messages m WHERE " + llm.pending_pred(db.db)).fetchone()
        assert llm.patient_extraction_complete(db, 1)
        assert len(db.artifacts(llm.UPGRADE_KIND)) == 1
        assert db.db.execute("SELECT content FROM artifacts WHERE artifact_id=?", (aid,)).fetchone()[0] == json.dumps(PRIOR, ensure_ascii=False)
    finally:
        db.close()


def test_the_hold_epoch_releases_every_hold_without_losing_protected_assertions(tmp_path, monkeypatch):
    db, aid, row = seed(tmp_path)
    try:
        weak = '{"summary":"合成の候補"}'
        assert not llm._replace_current(db, row, weak)
        contract = llm._upgrade_contract()
        monkeypatch.setattr(extract_llm_qc, "HOLD_EPOCH", extract_llm_qc.HOLD_EPOCH + 1)
        assert llm._upgrade_contract() != contract
        assert db.db.execute("SELECT 1 FROM messages m WHERE " + llm.pending_pred(db.db)).fetchone()
        assert not llm.patient_extraction_complete(db, 1)
        assert not llm._replace_current(db, row, weak)
        receipts = [json.loads(r["content"]) for r in db.artifacts(llm.UPGRADE_KIND)]
        assert [r["contract"] for r in receipts] == [contract, llm._upgrade_contract()]
        assert all(r["state"] == "held_prior" and r["prior_artifact_id"] == aid for r in receipts)
        assert db.db.execute("SELECT content FROM artifacts WHERE artifact_id=?", (aid,)).fetchone()[0] == json.dumps(PRIOR, ensure_ascii=False)
        assert not db.db.execute("SELECT 1 FROM messages m WHERE " + llm.pending_pred(db.db)).fetchone()
    finally:
        db.close()


def _restamp(db, contract):
    artifact = db.artifacts(llm.UPGRADE_KIND)[0]
    with db.db:
        db.db.execute("UPDATE artifacts SET content=? WHERE artifact_id=?",
                      (json.dumps({**json.loads(artifact["content"]), "contract": contract}), artifact["artifact_id"]))


def test_the_raised_hold_epoch_ends_every_source_hash_token_hold(tmp_path):
    # HOLD_EPOCH 2 ended the era whose receipts carried one source hash per production update.
    db, _, row = seed(tmp_path)
    try:
        assert not llm._replace_current(db, row, '{"summary":"合成の候補"}')
        _restamp(db, "0123456789abcdef" * 4)
        assert db.db.execute("SELECT 1 FROM messages m WHERE " + llm.pending_pred(db.db)).fetchone()
        assert db.db.execute("SELECT 1 FROM messages m WHERE " + llm._rehold_sql()).fetchone()
        assert not llm.patient_extraction_complete(db, 1)
    finally:
        db.close()


@pytest.mark.parametrize("contract", ["older-code", "0123456789ABCDEF" * 4, "0123456789abcdef" * 4 + "0", 7, None])
def test_only_a_sha256_token_counts_as_a_source_hash_hold(tmp_path, contract):
    db, _, row = seed(tmp_path)
    try:
        assert not llm._replace_current(db, row, '{"summary":"合成の候補"}')
        _restamp(db, contract)
        assert db.db.execute("SELECT 1 FROM messages m WHERE " + llm.pending_pred(db.db)).fetchone()
    finally:
        db.close()


def test_a_version_change_ends_the_source_hash_holds(tmp_path, monkeypatch):
    db, _, row = seed(tmp_path)
    try:
        assert not llm._replace_current(db, row, '{"summary":"合成の候補"}')
        _restamp(db, "0123456789abcdef" * 4)
        monkeypatch.setattr(extract_llm_qc, "PATIENT_CONTEXT_VERSION", extract_llm_qc.PATIENT_CONTEXT_VERSION + 1)
        assert db.db.execute("SELECT 1 FROM messages m WHERE " + llm.pending_pred(db.db)).fetchone()
    finally:
        db.close()


def test_every_hold_source_is_a_loaded_source():
    assert extract_llm_source_contract._HOLD_SOURCES <= set(llm._LOADED_SOURCE_DIGESTS)


# First-party modules the candidate and comparison code import directly but
# that were reviewed as not deciding an extraction result: storage, query and
# entry-point helpers, the provider/accounting plumbing, the proof bookkeeping,
# transport outside the separately PINNED local call bodies, the fixed site
# UTC+09:00 offset (site_time), and the shared retry ceiling (llm_retry) that
# bounds which earlier retry counts a stored frame is recognized under.
_REVIEWED_NOT_DECIDING = frozenset({
    "mcs_util", "mcs_queries", "stats_math", "inference_dependency_loss", "drug_map",
    "cloud_inference", "cloud_policy", "cloud_profile_contract", "extract_llm_call_context", "extract_llm_proofs",
    "extract_llm_provider", "extract_llm_source_contract", "extraction_provenance", "local_llm",
    "_mcs_path", "ledger", "writer_lock", "original_source_keys", "upgrade_scope", "site_time", "llm_retry"})


def test_a_new_import_in_the_deciding_code_must_be_classified():
    """Import closure reaches the whole tree, so the set is declared; this
    forces a decision whenever the deciding code gains a first-party import."""
    import ast
    from pathlib import Path
    paths = {name: Path(path) for name, path in llm._LOADED_SOURCE_PATHS.items()}
    modules = {path.stem: name for name, path in paths.items()}
    first_party = {path.stem for path in Path(llm.__file__).resolve().parents[2].rglob("*.py")}
    unclassified = {}
    for name in sorted(extract_llm_source_contract._HOLD_SOURCES):
        tree = ast.parse(paths[name].read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        missing = {module for module in imported & first_party
                   if module != paths[name].stem and modules.get(module) not in extract_llm_source_contract._HOLD_SOURCES
                   and module not in _REVIEWED_NOT_DECIDING}
        if missing:
            unclassified[name] = sorted(missing)
    assert unclassified == {}


_CONSTANT_MEMBERS = frozenset({
    "SCHEMA", "MANIFEST_VERSION", "SCHED_KIND", "_AMOUNT_RE", "_VITAL_UNMEASURED",
    "MEDICATION_TOKEN", "VITAL_NUMBER_TOKEN", "_OUTPUT_BUDGET", "LONG_MIN_CALL_S",
    "PHARMACY_STATE_KEYS"})


@pytest.mark.parametrize("module_name,member", [
    ("semantic_notice", "origin_event_id"),
    ("semantic_notice", "record_notice_plan_tx"),
    ("semantic_notice", "emit_degraded"),
    ("semantic_send_gate", "semantic_gate"),
    ("semantic_render", "render_notice"),
    ("extract_schema", "SCHEMA"),
    ("extract_schema", "MEDICATION_TOKEN"),
    ("extract_field_validator", "Validator"),
    ("extract_quality", "quality_improves"),
    ("extract_quality", "completeness_resolved"),
    ("semantic_policy", "SCHED_KIND"),
    ("clinical_scope", "patient_source_scope"),
    ("clinical_values", "patient_vitals"),
    ("clinical_values", "vital_threshold_flags"),
    ("clinical_values", "prose_preserves_current_readings"),
    ("clinical_values", "grounded_vitals"),
    ("clinical_values", "VITAL_NUMBER_TOKEN"),
    ("clinical_values", "_VITAL_UNMEASURED"),
    ("patient_context", "pharmacy_state_items"),
    ("patient_context", "project_context_items"),
    ("patient_context", "PHARMACY_STATE_KEYS"),
    ("mcs_queries", "karte_summary_current"),
    ("mcs_queries", "karte_summary_block"),
    ("mcs_queries", "iter_artifacts"),
    ("semantic_quantities", "normalized_quantity_number"),
    ("semantic_quantities", "claim_quantity_findings"),
    ("semantic_quantities", "_AMOUNT_RE"),
    ("clinical_chunking", "plan_chunks"),
    ("clinical_chunking", "_OUTPUT_BUDGET"),
    ("semantic_loops", "rejected_relation_pair"),
    ("semantic_jev", "finite_value"),
    ("semantic_transport", "LONG_MIN_CALL_S"),
    ("semantic_conversion", "hold_unbounded_job"),
    ("semantic_conversion", "cohort_document"),
    ("semantic_conversion", "_valid_cohort"),
    ("patient_context_selection", "select_facts"),
    ("patient_context_plan", "scan_items"),
    ("patient_context_selection", "summary_selection"),
    ("mcs_queries", "source_patient_context"),
    ("mcs_queries", "extraction_kind_map"),
    ("mcs_queries", "_kind_state"),
    ("mcs_queries", "_canonical_shape"),
    ("semantic_assembly", "assemble_document"),
    ("semantic_assembly", "normalise_facts_v2"),
    ("semantic_assembly", "MANIFEST_VERSION"),
    ("semantic_facts", "text_sha256"),
    ("mcs_util", "text_sha256"),
    ("llm_availability", "circuit_failure"),
    ("llm_availability", "llm_health"),
    ("self_identity", "latest_self_profile"),
    ("self_identity", "self_sets"),
    ("safe_io", "publish_tmp"),
    ("safe_io", "atomic_publish_text"),
    ("mcs_queries", "register_search_fold"),
])
def test_moved_definition_changes_new_candidate_identity(monkeypatch, module_name, member):
    import importlib
    import semantic_candidate
    module = importlib.import_module(module_name)
    monkeypatch.setattr(semantic_candidate, "_LOADED_SOURCES", None)
    before = semantic_candidate.candidate_fingerprint({})
    assert module_name in semantic_candidate._LOADED_SOURCES
    if member == "SCHEMA":
        monkeypatch.setattr(module, member, {**module.SCHEMA, "synthetic_marker": True})
    elif member == "MANIFEST_VERSION":
        monkeypatch.setattr(module, member, "synthetic-manifest-version")
    elif member == "SCHED_KIND":
        monkeypatch.setattr(module, member, "synthetic-semantic-sched")
    elif member in ("_AMOUNT_RE", "_VITAL_UNMEASURED", "MEDICATION_TOKEN"):
        import re
        old = getattr(module, member)
        monkeypatch.setattr(module, member, re.compile(old.pattern + "(?:)", old.flags))
    elif member == "VITAL_NUMBER_TOKEN":
        monkeypatch.setattr(module, member, module.VITAL_NUMBER_TOKEN + "(?:)")
    elif member == "_OUTPUT_BUDGET":
        monkeypatch.setattr(module, member, module._OUTPUT_BUDGET + 1)
    elif member == "LONG_MIN_CALL_S":
        monkeypatch.setattr(module, member, module.LONG_MIN_CALL_S + 1)
    elif member == "PHARMACY_STATE_KEYS":
        monkeypatch.setattr(module, member, module.PHARMACY_STATE_KEYS | {"synthetic_marker"})
    else:
        def changed(*args, **kwargs):
            return None
        changed.__module__ = module_name
        if member == "Validator":
            monkeypatch.setattr(module.Validator, "meds", changed)
        else:
            monkeypatch.setattr(module, member, changed)
    # A running worker keeps its captured identity; only declarative constants
    # still invalidate a fresh capture — code moves do not (#899).
    if member != "SCHEMA":
        assert semantic_candidate.candidate_fingerprint({}) == before
    monkeypatch.setattr(semantic_candidate, "_LOADED_SOURCES", None)
    if member in _CONSTANT_MEMBERS:
        assert semantic_candidate.candidate_fingerprint({}) != before
    else:
        assert semantic_candidate.candidate_fingerprint({}) == before


@pytest.mark.parametrize("member", ["_scope_events", "_scope_puncts"])
def test_scope_cache_contents_do_not_replace_cached_definition_coverage(monkeypatch, member):
    import clinical_scope
    import semantic_candidate
    wrapper = getattr(clinical_scope, member)
    before = semantic_candidate._sources()
    body = "本人の体温は36.5℃です。家族の血圧は120/80です。"
    clinical_scope.patient_source_scope(body, 0, 2)
    assert wrapper.cache_info().currsize > 0
    assert semantic_candidate._sources() == before
    def changed(*args, **kwargs):
        return ()
    monkeypatch.setattr(wrapper.__wrapped__, "__code__", changed.__code__)
    assert semantic_candidate._sources()["clinical_scope"] != before["clinical_scope"]


def test_prepare_pins_the_exact_raw_protected_prior_before_inference(tmp_path, monkeypatch):
    db, aid, _ = seed(tmp_path)
    try:
        monkeypatch.setattr(extract_llm_prepare, "load_config", lambda: {})
        pending, _ = llm._select_pending(db, 1, None, None, False)
        jobs, skipped, blocked = extract_llm_prepare._prepare_jobs(
            db, pending, ("", "synthetic-local"), False, allow_cloud=False)
        assert len(jobs) == 1 and skipped == blocked == 0
        row = jobs[0][0]
        prior = db.db.execute("SELECT * FROM artifacts WHERE artifact_id=?", (aid,)).fetchone()
        assert row["_protected_prior"] == dict(prior)
        assert row["_expected_prior"] == extract_llm_qc._prior_identity(prior)
        assert json.loads(row["_protected_prior"]["content"]) == PRIOR
        assert extract_llm_qc._prior_matches(db.db, row, row["_expected_prior"])
        ref = row["_protected_prior_ref"]
        assert set(ref) == {"version", "artifact_id", "identity_sha256", "source_binding"}
        assert ref["version"] == 1 and ref["artifact_id"] == aid
        assert ref["source_binding"] == row["_source_binding"]
        assert extract_llm_qc._resolve_protected_prior_reference(
            db.db, row, ref)["artifact_id"] == aid
    finally:
        db.close()


@pytest.mark.parametrize("fault", ["digest", "binding", "artifact", "shape", "version",
                                   "extra", "meta_hash", "unprotected", "source"])
def test_protected_prior_reference_resolution_fails_closed(tmp_path, fault):
    db, aid, row = seed(tmp_path)
    try:
        prior = dict(db.db.execute(
            "SELECT * FROM artifacts WHERE artifact_id=?", (aid,)).fetchone())
        ref = extract_llm_qc._protected_prior_reference(prior, row["_source_binding"])
        r = dict(row)
        if fault == "digest":
            ref["identity_sha256"] = "0" * 64
        elif fault == "binding":
            ref["source_binding"] = "1" * 64
        elif fault == "artifact":
            ref["artifact_id"] = aid + 1000
        elif fault == "shape":
            ref = ["not", "a", "dict"]
        elif fault == "version":
            ref["version"] = 2
        elif fault == "extra":
            ref["extra"] = True
        elif fault == "meta_hash":
            with db.db:
                db.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?",
                              (json.dumps({**json.loads(prior["meta"]), "hash": "0" * 64}),
                               aid))
        elif fault == "unprotected":
            r["body_text"] = "関係のない本文です。"
        else:
            r["_source_binding"] = "2" * 64
        assert extract_llm_qc._resolve_protected_prior_reference(db.db, r, ref) is None
    finally:
        db.close()

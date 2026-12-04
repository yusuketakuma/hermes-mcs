"""Local-only cloud estimates and receipt-based global controls with synthetic data."""
import extract_llm_context
import extract_llm_errors
import extract_llm_prepare
import extract_llm_progress
import extract_llm_proofs
import extract_llm_provider
import extract_llm_qc
import extract_llm_resident
import extract_llm_selection
import extract_llm_store
import setup_config_snapshot
import setup_integration
import patient_context_plan as context_plan
from contextlib import closing
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import sqlite3
import os
from types import SimpleNamespace
import uuid

import pytest

import cloud_usage_tally
import cloud_client
import cloud_budget_cli
import cloud_cli as cli
import cloud_provider_cli
import cloud_policy
import cloud_usage_record
import extract_llm
import cloud_inference
import inference_version as inference
import mcs_operations
import mcs_requests
import mcs_setup
import mcs_util
from ledger import Ledger
from extract_testkit import _message, _hash
from test_cloud_response_recovery import legacy_cloud_routes


@pytest.fixture
def world(tmp_path, monkeypatch):
    now = datetime(2026, 11, 18, 12, tzinfo=cloud_policy.JST).timestamp()
    monkeypatch.setattr(cli.time, "time", lambda: now)
    for name in ("MCS_SETUP_PASSWORD", "TYPESAFE_API_KEY", "MCS_ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(mcs_util, "HOME", str(tmp_path))
    config = {"mcs_login_id": "synthetic", "notify_target": "slack:#synthetic",
              "cloud_llm": {"mode": "on", "project_ids": [1]}}
    (tmp_path / "config.json").write_text(json.dumps(config))
    monkeypatch.setattr(mcs_util, "load_config", lambda *a, **kw: config)
    monkeypatch.setattr(cloud_client.CloudClient, "complete", lambda *a, **k: pytest.fail("no API"))
    path = tmp_path / "data" / "ledger.db"
    path.parent.mkdir()
    with closing(Ledger(str(path))) as db:
        db.db.execute("INSERT INTO patients(project_id,patient_name,is_archived) VALUES(1,'synthetic-private-patient',0)")
        db.db.execute("INSERT INTO patients(project_id,patient_name,is_archived) VALUES(2,'synthetic-excluded-patient',0)")
        db.db.commit()
        for mid, pid in ((1, 1), (2, 2)):
            db.save_messages([_message(mid, body="synthetic private body", project_id=pid,
                                       posted_at="2026-11-18T10:00:00+09:00")])
            db.artifact_add("extract_llm", "{}", project_id=pid, message_id=mid,
                meta={"hash": _hash(db, mid), "extract_version": extract_llm.EXTRACT_VERSION - 1})
        with db.db:
            db.db.execute("UPDATE messages SET first_seen=?", (now - 3600,))
            db.db.execute("UPDATE message_revisions SET observed_at=?", (now - 3600,))
            cloud_policy.capture_history_tx(db.db, "synthetic-estimate-history", now)
    return tmp_path, path, config


def _key(root):
    path = root / ".env"
    path.write_text("MCS_ANTHROPIC_API_KEY=synthetic-secret-key\nTYPESAFE_API_KEY=synthetic-jev-key\n")
    path.chmod(0o600)
    return path


def _req(action, **kw):
    return {"version": 1, "cmd": "ops.cloud_" + action, "command_id": str(uuid.uuid4()),
            "actor": "synthetic-human", "human_confirmed": True, "project_id": None,
            "reason": "synthetic maintenance", **kw}


@pytest.mark.parametrize("action", ["stop", "resume"])
@pytest.mark.parametrize("witness", ["restored", "awaiting", "corrupt", "journal"])
def test_control_restore_hold_precedes_writer_under_the_lock(world, monkeypatch, action, witness):
    import ledger
    import notify_spool
    import update_journal
    import writer_lock

    root, path, _ = world
    data = path.parent
    marker = data / "restore_pending.json"
    if witness == "journal":
        state = update_journal.default_state()
        state["restore_consent"] = {"report_id": "synthetic"}
        (data / "update_state.json").write_text(json.dumps(state))
    elif witness == "corrupt":
        marker.write_text("{invalid")
    else:
        marker.write_text(json.dumps({"by": "mcs_update", "phase":
                                     "restored" if witness == "restored" else "awaiting_consent"}))
    before = path.read_bytes()
    gate = notify_spool.restore_writer_hold
    observed = []

    def locked_gate(destination):
        assert destination == str(data)
        assert writer_lock.acquire_run_lock(str(data / "run.lock")) is None
        observed.append(True)
        return gate(destination)

    monkeypatch.setattr(notify_spool, "restore_writer_hold", locked_gate)
    monkeypatch.setattr(ledger, "Ledger", lambda *a, **k: pytest.fail("restore-held CLI opened a writer"))
    assert mcs_setup.main(["cloud-llm", action, "--confirm-human", "--reason", "synthetic"]) == 1
    assert observed == [True]
    assert path.read_bytes() == before


def test_control_allows_adopted_backup_writer_but_keeps_delivery_hold(world, monkeypatch):
    import mcs_restore
    import notify_spool

    _, path, _ = world
    marker = path.parent / "restore_pending.json"
    marker.write_text(json.dumps({"by": "mcs_backup_restore", "phase": "awaiting_consent"}))
    before = marker.read_bytes()
    monkeypatch.setattr(mcs_restore, "writers_resumed", lambda destination: destination == str(path.parent))
    assert mcs_setup.main(["cloud-llm", "stop", "--confirm-human", "--reason", "synthetic"]) == 0
    assert notify_spool.restore_pending(str(path.parent)) is not None
    assert marker.read_bytes() == before


def test_plan_is_readonly_keyless_and_outputs_only_estimates(world):
    root, path, config = world
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    report = cli.observe(config, root=str(root))
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert report["send_decision"] == "no_api_key"
    # The dormant reextract lane reports no targets; the live route still does.
    assert report["routes"]["reextract"]["targets"] == 0
    assert report["routes"]["patient_context"]["targets"] == 1
    assert report["accounting"]["daily_requests"] == 0
    # log/compare share observe; only plan/estimate pay for the hold scan.
    assert "source_repair_evidence_holds" not in report
    holds = cli.observe(config, root=str(root), evidence_holds_wanted=True)["source_repair_evidence_holds"]
    assert (holds["unattributable_accounting_rows"], holds["old_reserved_repair_slots"],
            holds["unparseable_repair_slots"]) == (0, 0, 0)
    assert report["input_estimate_basis"] == "character_proxy"
    assert report["reservation_input_upper_bound_tokens"] == 1048576
    raw = json.dumps(report)
    assert "synthetic private body" not in raw and "synthetic-private-patient" not in raw
    assert "message_id" not in raw and "project_id" not in raw and str(root) not in raw


def test_recent_target_is_excluded_from_background_estimate(world):
    root, path, config = world
    with closing(Ledger(str(path))) as db, db.db:
        db.db.execute("UPDATE messages SET notified_at=? WHERE message_id=1", (cli.time.time(),))
    assert cli.observe(config, root=str(root))["routes"]["reextract"]["targets"] == 0
    with legacy_cloud_routes():
        # Even with the dormant route open, a recent target stays excluded.
        assert cli.observe(config, root=str(root))["routes"]["reextract"]["targets"] == 0


def test_estimate_has_daily_monthly_oneoff_and_optional_fx(world):
    root, _, config = world
    config["cloud_llm"]["usd_jpy"] = 150
    report = cli.observe(config, root=str(root), days=14)
    daily = report["patient_context_recurring_estimate"]["daily"]
    monthly = report["patient_context_recurring_estimate"]["monthly_30_days"]
    assert monthly["requests_estimate"] >= daily["requests_estimate"]
    assert Decimal(daily["estimated_cost_low_jpy"]) == Decimal(daily["estimated_cost_low_usd"]) * 150
    assert report["reextract_backlog_once"]["targets"] == 0
    assert report["new_posts_daily_estimate"] > 0



@pytest.mark.parametrize("public_version", [None, "0.1", inference.CURRENT_VERSION])
def test_reextract_estimate_includes_local_results_of_each_public_generation(world, public_version):
    root, path, config = world
    with closing(Ledger(str(path))) as db:
        meta = {"hash": _hash(db, 1), "extract_version": extract_llm.EXTRACT_VERSION}
        if public_version is not None:
            meta[inference.VERSION_KEY] = public_version
        db.artifact_add("extract_llm", "{}", project_id=1, message_id=1, meta=meta)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    report = cli.observe(config, root=str(root))
    assert report["routes"]["reextract"]["targets"] == 0
    with legacy_cloud_routes():
        # Local completion never proves the dormant lane's required cloud pass.
        report = cli.observe(config, root=str(root))
        assert report["routes"]["reextract"]["targets"] == 1
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_reextract_estimate_never_uses_legacy_facts_for_a_changed_source(world):
    root, path, config = world
    with closing(Ledger(str(path))) as db:
        db.save_messages([_message(1, body="different wholly synthetic source", project_id=1)])
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    assert cli.observe(config, root=str(root))["routes"]["reextract"]["targets"] == 0
    with legacy_cloud_routes():
        # A changed source stays uncounted even under the open regime.
        assert cli.observe(config, root=str(root))["routes"]["reextract"]["targets"] == 0
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_log_filter_never_displays_ids_or_untrusted_metadata(world):
    root, path, config = world
    with closing(Ledger(str(path))) as db:
        for pid in (1, 2):
            db.artifact_add("cloud_usage_dryrun", "synthetic hidden content", project_id=pid,
                meta={"route": "reextract", "requests": pid, "model": "synthetic hidden model",
                      "project_id": pid, "owner": "synthetic hidden owner", "error_kind": {"body": "hidden"}})
    report = cli.observe(config, root=str(root), project=1)
    assert len(report["log"]) == 1
    assert report["log"][0]["requests"] == 1
    assert "synthetic hidden" not in json.dumps(report)
    assert "owner" not in json.dumps(report) and "project_id" not in json.dumps(report)


def test_doctor_resolves_auto_without_exposing_keys(world):
    root, _, _ = world
    _key(root)
    defaults = cli.diagnostics({"mcs_login_id": "synthetic"}, root=str(root))["anthropic"]
    assert defaults["mode"] == "on" and defaults["block_reason"] is None
    assert (defaults["daily_cost_limit_usd"], defaults["monthly_cost_limit_usd"]) == (80, 350)
    uncapped = cli.diagnostics({"mcs_login_id": "synthetic", "cloud_llm": {
        "daily_cost_limit_usd": None, "monthly_cost_limit_usd": None}}, root=str(root))["anthropic"]
    assert (uncapped["mode"], uncapped["status"], uncapped["block_reason"]) == ("off", "local", "cost_limit_required")
    report = cli.diagnostics({"mcs_login_id": "synthetic", "cloud_llm": {"daily_cost_limit_usd": 2}}, root=str(root))
    assert report["jev"]["mode"] == "assist" and report["jev"]["daily_request_budget"] == 10000
    assert report["anthropic"]["mode"] == "on"
    # an unreadable config reaches the CLI as {}: shown off, like the runtime
    assert cli.diagnostics({}, root=str(root))["anthropic"]["mode"] == "off"
    assert report["jev"]["scope"] == "all" and report["anthropic"]["scope"] == "all"
    assert "synthetic-secret-key" not in json.dumps(report)
    assert str(root) not in json.dumps(report)


@pytest.mark.parametrize("mutation,error", [({"human_confirmed": False},"human_confirmation_required"),
                                           ({"reason": ""},"bad_reason"),
                                           ({"project_id": 1},"bad_project_id")])
def test_controls_keep_existing_human_boundary(world, mutation, error):
    _, path, _ = world
    with closing(Ledger(str(path))) as db:
        receipt = mcs_requests.apply_command(db, _req("stop", **mutation))
        assert receipt["outcome"] == "rejected" and receipt["error"] == error
        assert not db.artifacts("cloud_control")
        assert db.db.execute("SELECT COUNT(*) FROM command_receipts").fetchone()[0] == 1
    assert mcs_requests.validate({**_req("stop"), "cmd": "ops.pause", "feature": "semantic"}) == "bad_project_id"


def test_stop_resume_and_idempotent_receipt_share_one_transaction(world):
    root, path, _ = world
    env = _key(root)
    with closing(Ledger(str(path))) as db:
        stop = mcs_requests.apply_command(db, _req("stop"))
        assert stop["outcome"] == "applied"
        assert cloud_policy.global_block_reason(db) == "paused"
        req = _req("resume")
        resume = mcs_requests.apply_command(db, req)
        assert resume["outcome"] == "applied" and cloud_policy.global_block_reason(db) is None
        scope = db.db.execute("SELECT content FROM artifacts WHERE kind='cloud_history_scope' "
                              "ORDER BY artifact_id DESC LIMIT 1").fetchone()
        assert json.loads(scope[0]) == {'version': 2, 'command_id': req['command_id']}
        assert cloud_policy.history_thread_allowed(db.db, 1, 1)
        models = {m for (m,) in db.db.execute(
            "SELECT model FROM artifacts WHERE kind IN ('cloud_control','cloud_circuit')")}
        assert models == {""}      # provider-neutral: never a fixed Haiku label
        count = db.db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]
        env.unlink()
        assert mcs_requests.apply_command(db, req) == resume
        assert db.db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == count
        rejected = mcs_requests.apply_command(db, _req("resume"))
        assert rejected["error"] == "no_api_key"


def test_resume_clears_every_provider_stop_with_the_neutral_circuit(world):
    import openai_client
    import semantic_circuit
    root, path, _ = world
    _key(root)
    with closing(Ledger(str(path))) as db:
        db.db.execute("BEGIN IMMEDIATE")
        with db.db:
            semantic_circuit._write_provider_stop_tx(db, "anthropic", "payment_required")
            semantic_circuit._write_provider_stop_tx(db, "openai", "auth_error")
        assert cloud_policy.global_block_reason(db, model=cloud_policy.MODEL) == "payment_required"
        assert cloud_policy.global_block_reason(db, model=openai_client.MODEL) == "auth_error"
        assert mcs_requests.apply_command(db, _req("resume"))["outcome"] == "applied"
        assert cloud_policy.global_block_reason(db, model=cloud_policy.MODEL) is None
        assert cloud_policy.global_block_reason(db, model=openai_client.MODEL) is None


@pytest.mark.parametrize("blocked", ["key", "price", "config"])
def test_resume_rechecks_requirements_inside_receipt_writer(world, monkeypatch, blocked):
    root, path, config = world
    _key(root)
    if blocked == "key":
        monkeypatch.setattr(cloud_policy, "api_key", lambda root=None: None)
    elif blocked == "price":
        monkeypatch.setattr(cloud_policy, "pricing_valid", lambda **kw: False)
    else:
        config["cloud_llm"]["model"] = "invalid"
        (root / "config.json").write_text(json.dumps(config))
    with closing(Ledger(str(path))) as db:
        receipt = mcs_requests.apply_command(db, _req("resume"))
        assert receipt["outcome"] == "rejected"
        assert not db.artifacts("cloud_control") and not db.artifacts("cloud_circuit")


def test_control_and_receipt_rollback_together(world, monkeypatch):
    _, path, _ = world
    original = mcs_operations.apply_tx

    def fail_after_write(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("synthetic receipt failure")

    monkeypatch.setattr(mcs_operations, "apply_tx", fail_after_write)
    with closing(Ledger(str(path))) as db:
        with pytest.raises(RuntimeError):
            mcs_requests.apply_command(db, _req("stop"))
        assert not db.artifacts("cloud_control")
        assert db.db.execute("SELECT COUNT(*) FROM command_receipts").fetchone()[0] == 0


def test_cli_commands_use_nested_parser_and_never_touch_network(world, capsys):
    root, _, _ = world
    assert mcs_setup.main(["cloud-llm", "plan"]) == 0
    assert "no_api_key" in capsys.readouterr().out
    assert mcs_setup.main(["cloud-llm", "stop", "--reason", "synthetic"]) == 1
    _key(root)
    assert mcs_setup.main(["cloud-llm", "stop", "--confirm-human", "--reason", "synthetic"]) == 0
    assert '"outcome": "applied"' in capsys.readouterr().out


@pytest.mark.parametrize("action", ["plan", "outstanding", "resume"])
def test_corrupt_provider_settings_never_open_control_or_report(world, monkeypatch, capsys, action):
    import ledger
    root, _, _ = world
    marker = root / "data" / ".provider-settings-pending.json"
    marker.write_text('{"synthetic-secret-canary": true}')
    marker.chmod(0o600)
    monkeypatch.setattr(ledger, "Ledger", lambda *args, **kwargs: pytest.fail("must not open writer"))
    monkeypatch.setattr(cli, "observe", lambda *args, **kwargs: pytest.fail("must not read reports"))
    args = ["cloud-llm", action]
    if action in ("stop", "resume"):
        args += ["--confirm-human", "--reason", "synthetic"]
    assert mcs_setup.main(args) != 0
    captured = capsys.readouterr()
    assert "synthetic-secret-canary" not in captured.out + captured.err
    assert "Traceback" not in captured.out + captured.err
    assert marker.exists()


@pytest.mark.parametrize("action", ["resume"])
def test_control_rechecks_provider_settings_inside_transaction(world, monkeypatch, action):
    root, path, _ = world
    original = mcs_util._load_config
    calls = [0]
    def changed(config_path):
        calls[0] += 1
        if calls[0] > 1:
            raise mcs_util.ProviderSettingsUnreadable("synthetic-private-canary")
        return original(config_path)
    monkeypatch.setattr(mcs_util, "_load_config", changed)
    args = ["cloud-llm", action, "--confirm-human", "--reason", "synthetic"]
    assert mcs_setup.main(args) != 0
    with closing(Ledger(str(path))) as db:
        assert not db.artifacts("cloud_control") and not db.artifacts("cloud_circuit")
        [receipt] = db.db.execute("SELECT outcome,receipt_json FROM command_receipts").fetchall()
        assert receipt["outcome"] == "rejected"
        assert json.loads(receipt["receipt_json"])["error"] == "cloud_config_invalid"
    assert calls[0] >= 2 and root.exists()


def test_stop_is_recorded_even_when_provider_settings_are_unreadable(world, monkeypatch, capsys):
    root, path, _ = world
    def unreadable(config_path):
        raise mcs_util.ProviderSettingsUnreadable("synthetic-private-canary")
    monkeypatch.setattr(mcs_util, "_load_config", unreadable)
    assert mcs_setup.main(["cloud-llm", "stop", "--confirm-human", "--reason", "synthetic"]) == 0
    assert "synthetic-private-canary" not in capsys.readouterr().out
    with closing(Ledger(str(path))) as db:
        assert [row["content"] for row in db.artifacts("cloud_control")] == ["paused"]


@pytest.mark.parametrize("obstacle", ["busy", "updating", "code_changed"])
def test_control_cli_refuses_ledger_open_without_current_exclusive_owner(world, monkeypatch, obstacle):
    import ledger
    import writer_lock
    root, _, _ = world
    lock_path = str(root / "data" / "run.lock")
    fd = writer_lock.acquire_run_lock(lock_path) if obstacle == "busy" else None
    if obstacle == "busy":
        monkeypatch.setattr(writer_lock, "wait_run_lock", lambda *a, **k: None)
    if obstacle == "updating":
        (root / "data" / "update_in_progress.marker").write_text("synthetic")
    if obstacle == "code_changed":
        values = iter([1, 2])
        monkeypatch.setattr(writer_lock, "code_stamp", lambda: next(values))
    monkeypatch.setattr(ledger, "Ledger", lambda *a, **k: pytest.fail("rejected control must not open writer"))
    try:
        assert mcs_setup.main(["cloud-llm", "stop", "--confirm-human", "--reason", "synthetic"]) != 0
    finally:
        if fd is not None:
            os.close(fd)
    fd = writer_lock.acquire_run_lock(lock_path)
    assert fd is not None
    os.close(fd)


def test_control_cli_waits_boundedly_for_owner_and_rechecks_code(world, monkeypatch, capsys):
    import writer_lock
    root, _, _ = world
    acquire = writer_lock.acquire_run_lock
    monkeypatch.setattr(writer_lock, "acquire_run_lock", lambda _: None)
    monkeypatch.setattr(writer_lock, "code_stamp", lambda: 123)
    waits = []

    def wait(path, **options):
        waits.append(options)
        return acquire(path)

    monkeypatch.setattr(writer_lock, "wait_run_lock", wait)
    assert mcs_setup.main(["cloud-llm", "stop", "--confirm-human", "--reason", "synthetic"]) == 0
    # long enough to outlast one collection tick's hold, not the old 5 seconds
    assert waits == [{"wait_s": 180.0, "expected_code_stamp": 123,
                      "marker_path": str(root / "data" / "update_in_progress.marker")}]
    assert "最大180秒待ちます" in capsys.readouterr().err
    fd = acquire(str(root / "data" / "run.lock"))
    assert fd is not None
    os.close(fd)


@pytest.mark.parametrize("fail", [False, True])
def test_control_cli_holds_lock_for_receipt_and_releases_after_exception(world, monkeypatch, fail):
    import writer_lock
    root, _, _ = world
    lock_path = str(root / "data" / "run.lock")
    original = mcs_requests.apply_command

    def apply(ledger, req):
        assert writer_lock.acquire_run_lock(lock_path) is None
        if fail:
            raise ValueError("synthetic control failure")
        return original(ledger, req)

    monkeypatch.setattr(mcs_requests, "apply_command", apply)
    result = mcs_setup.main(["cloud-llm", "stop", "--confirm-human", "--reason", "synthetic"])
    assert (result == 0) is not fail
    fd = writer_lock.acquire_run_lock(lock_path)
    assert fd is not None
    os.close(fd)


def test_init_secret_storage_uses_dotenv_without_printing_secret_or_path(world, monkeypatch, capsys):
    root, _, _ = world
    monkeypatch.setattr(mcs_setup, "ENV_PATH", str(root / ".env"))
    monkeypatch.setattr(setup_integration, "ENV_PATH", str(root / ".env"))
    monkeypatch.setenv("MCS_ANTHROPIC_API_KEY", "synthetic-incoming-key")
    monkeypatch.delenv("MCS_SETUP_PASSWORD", raising=False)
    assert mcs_setup._init_store_secrets(SimpleNamespace(yes=True), "synthetic") is None
    assert mcs_setup._init_store_api_keys() is None
    assert cloud_policy.api_key(str(root)) == "synthetic-incoming-key"
    output = capsys.readouterr().out
    assert "synthetic-incoming-key" not in output and str(root) not in output
    assert cli.pending_key_presence(str(root))["anthropic"]


def test_reader_has_row_and_time_budgets(world, monkeypatch):
    root, _, config = world
    monkeypatch.setattr(cli, "READ_ROWS", 1)
    report = cli.observe(config, root=str(root))
    assert report["state"] == "partial"
    assert report["incomplete_reason"] == "observation_budget_exceeded"
    assert report["send_decision"] == "observation_incomplete"


@pytest.mark.parametrize("content", ["{broken", "{}", "[]", '{"mcs_login_id":"synthetic"}',
                                      '{"mcs_login_id":"synthetic","notify_target":"slack:#synthetic","cloud_llm":{"mode":"wrong"}}'])
def test_resume_refuses_unreadable_or_schema_invalid_config_at_mutation_owner(world, content):
    root, path, _ = world
    _key(root)
    (root / "config.json").write_text(content)
    with closing(Ledger(str(path))) as db:
        receipt = mcs_requests.apply_command(db, _req("resume"))
        assert receipt["outcome"] == "rejected" and receipt["error"] == "cloud_config_invalid"
        assert not db.artifacts("cloud_control") and not db.artifacts("cloud_circuit")
        assert db.db.execute("SELECT COUNT(*) FROM command_receipts").fetchone()[0] == 1


def _complete_context(db, config):
    """Build a completed synthetic context with the original source QA evidence."""
    import patient_context_refresh as context
    import semantic_jev
    import semantic_policy
    import semantic_runtime

    with db.db:
        db.db.execute("UPDATE patients SET fetch_state='complete',fetch_reason=NULL,history_floor=-1 "
                      "WHERE project_id=1")
    route = context._route({**config, "cloud_llm": {"mode": "off"}})
    route["provider"] = cloud_inference.cloud_provider_contract()
    policy, errors = semantic_policy.semantic_config(config, key_present=True)
    assert not errors
    assessment = context._quality_assessment(policy)
    snapshot = context._snapshot(db.db, 1, config, hydrate=False, route=route)
    assert len(snapshot["sources"]) == 1
    source = snapshot["sources"][0]
    provenance = {"backend": route["provider"]["backend"], "model": cloud_policy.MODEL, "profile": None}
    meta = {"source_sig": context_plan.source_signature(source), "contract": route["contract"],
            "provider": route["provider"], "model": cloud_policy.MODEL, "provenance": provenance}
    span = [0, source["body_length"]]
    unit = context._digest([context_plan.source_key(source), meta["source_sig"], span])
    chunk = {"chunk_span": span, "part": 0, "parts": 1, "facts": []}
    chunk_key = context._digest([unit, 0])
    with db.db:
        context._replace(db, context.CHUNK, 1, chunk,
            {**meta, "unit_key": unit, "chunk_key": chunk_key}, source["message_id"])
        context._replace(db, context.SCAN, 1,
            {"complete": True, "audited": False, "facts": []}, meta, source["message_id"])

    db.db.execute("BEGIN")
    try:
        captured = context._source_quality_capture(db.db, 1, config, context_plan.source_key(source),
                                                    assessment, route=route)
    finally:
        db.db.rollback()
    identity = captured["identity"]
    assert not captured["facts"] and len(captured["pages"]) == 1
    page = captured["pages"][0]
    body = {"model": semantic_jev.JEV_MODEL, "state": page["state"], "questions": page["questions"]}
    reserve = semantic_runtime.patient_summary_usage_reserver(db, project_id=1, guard=lambda _stage: None,
        daily_request_budget=3000, identity=identity, purpose="source")
    reservation = reserve(body, 2)
    answers = {fid: {"choice": page["passing_choices"][fid], "confidence": 1.0} for fid in page["fact_ids"]}
    assert list(answers.values()) == [{"choice": "complete", "confidence": 1.0}]
    with db.db:
        db.db.execute("BEGIN IMMEDIATE")
        bindings = semantic_runtime.patient_source_answer_binding(db.db, 1, identity, reservation, page["fact_ids"])
        for fid, answer in answers.items():
            db.artifact_add_tx("patient_context_source_quality_v1", json.dumps(answer), project_id=1,
                meta={inference.VERSION_KEY: inference.CURRENT_VERSION, "input_key": identity["input_key"],
                      "audit_key": identity["audit_key"], "fact_id": fid, **bindings[fid]})
        assert semantic_runtime.patient_summary_resolve_request_tx(
            db, reservation, identity, answers, set(), project_id=1, purpose="source") == 1
        descriptor = semantic_runtime.patient_source_assessment_descriptor(assessment, policy)
        content = semantic_runtime.patient_source_pass_content(db.db, 1, identity, descriptor)
        assert content and content["source_fact_count"] == 0 and content["question_count"] == 1
        db.artifact_add_tx("patient_context_source_quality_pass_v1", json.dumps(content), project_id=1,
            meta={inference.VERSION_KEY: inference.CURRENT_VERSION, **{key: identity[key] for key in
                ("input_key", "candidate_key", "audit_key")}})
        context._replace(db, context.SCAN, 1,
            {"complete": True, "audited": True, "facts": [], "audited_chunks_sig": captured["chunks_sig"],
             "source_quality_audit_key": identity["audit_key"]}, meta, source["message_id"])

    projection = {"groups": {}, "relations": []}
    db.db.execute("BEGIN")
    try:
        summary = context._quality_capture(db.db, 1, config, "synthetic", [], assessment, projection,
                                           route=route)
    finally:
        db.db.rollback()
    summary_identity = summary["identity"]
    assert not summary["facts"] and not summary_identity["fact_ids"]
    with db.db:
        db.db.execute("BEGIN IMMEDIATE")
        summary_content = context._quality_pass_content(db.db, 1, summary_identity)
        assert summary_content == {"fact_count": 0, "zero_questions": True}
        db.artifact_add_tx(context.QUALITY_PASS, json.dumps(summary_content), project_id=1,
            meta={inference.VERSION_KEY: inference.CURRENT_VERSION, **{key: summary_identity[key] for key in
                ("input_key", "candidate_key", "audit_key")}})
        context._replace(db, context.KIND, 1, {"facts": [], "summary": [], "temporal_view": projection},
            {"source_sig": snapshot["source_sig"], "contract": route["contract"],
             "provider": route["provider"], "model": cloud_policy.MODEL, "provenance": provenance,
             "published": context.options(config)["publication"], "summary_checked": True,
             "quality_audit_key": summary_identity["audit_key"],
             "quality_schedule_key": context._digest([config, assessment["code"]]),
             "scan_sig": context._scan_sig(db.db, 1)})
    assert not any(context._pending(db.db, 1, config, route=route)[2].values())



def test_extraction_generation_alone_keeps_cloud_context_targets_at_zero(world, monkeypatch):
    root, path, config = world
    with closing(Ledger(str(path))) as db:
        _complete_context(db, config)
    assert cli.observe(config, root=str(root))["routes"]["patient_context"]["targets"] == 0
    # Neither a code release nor an extraction generation is a scan input;
    # only a changed item or summary of a source makes it a target.
    monkeypatch.setattr(extract_llm, "_upgrade_contract", lambda: "f" * 64)
    monkeypatch.setattr(extract_llm_qc, '_upgrade_contract', extract_llm._upgrade_contract)
    monkeypatch.setattr(extract_llm_store, '_upgrade_contract', extract_llm._upgrade_contract)
    assert cli.observe(config, root=str(root))["routes"]["patient_context"]["targets"] == 0
    for module in (extract_llm, extract_llm_context, extract_llm_errors, extract_llm_prepare,
                   extract_llm_progress, extract_llm_proofs, extract_llm_provider, extract_llm_qc,
                   extract_llm_resident, extract_llm_selection, extract_llm_store):
        monkeypatch.setattr(module, "EXTRACT_VERSION", module.EXTRACT_VERSION + 1)
    monkeypatch.setattr(extract_llm.extract, "RULE_VERSION", extract_llm.extract.RULE_VERSION + 1)
    assert cli.observe(config, root=str(root))["routes"]["patient_context"]["targets"] == 0


@pytest.mark.parametrize("change", ["extraction", "karte"])
def test_current_context_targets_follow_runtime_signatures_without_message_timestamp_change(world, monkeypatch, change):
    root, path, config = world
    with closing(Ledger(str(path))) as db:
        _complete_context(db, config)
        timestamps = tuple(db.db.execute("SELECT first_seen,updated_seen,posted_at_ts FROM messages WHERE message_id=1").fetchone())
    assert cli.observe(config, root=str(root))["routes"]["patient_context"]["targets"] == 0
    with closing(Ledger(str(path))) as db:
        if change == "extraction":
            # A new rule row adds a patient-context item the scan reads.
            db.artifact_add("extract_v1", json.dumps({"patient_context": [
                {"category": "living", "text": "synthetic private body",
                 "evidence": "synthetic private body", "subject": "patient"}]}),
                project_id=1, message_id=1,
                meta={inference.VERSION_KEY: inference.CURRENT_VERSION, "hash": _hash(db, 1),
                      "rule_version": extract_llm.extract.RULE_VERSION})
        else:
            db.db.execute("UPDATE patients SET karte_id=10 WHERE project_id=1")
            db.db.commit()
            db.artifact_add("karte_summary", '{"comment":"完全合成の追加背景。"}',
                            project_id=1, meta={"karte_id": 10})
        assert tuple(db.db.execute("SELECT first_seen,updated_seen,posted_at_ts FROM messages WHERE message_id=1").fetchone()) == timestamps
    report = cli.observe(config, root=str(root))
    assert report["routes"]["patient_context"]["targets"] == 1
    assert report["patient_context_basis"] == "runtime_pending_source_contract"
    assert report["recurring_basis"] == "stored_message_timestamp_proxy"


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_current_context_planning_never_reads_an_implicit_installation_key(world, monkeypatch, provider):
    root, _, config = world
    (root / ".env").write_text(("MCS_OPENAI_API_KEY" if provider == "openai" else "MCS_ANTHROPIC_API_KEY") + "=synthetic\n")
    (root / ".env").chmod(0o600)
    original = cloud_policy.provider_key
    def key(name, path=None):
        assert path == str(root), "planning must not inspect a different installation"
        return original(name, path)
    monkeypatch.setattr(cloud_policy, "provider_key", key)
    report = cli.observe(config, root=str(root))
    assert report["routes"]["patient_context"]["targets"] == 1 and report["provider"] == provider


def test_estimate_separates_chunk_repair_and_shadow_without_fabricating_output_usage(world):
    root, path, config = world
    config["cloud_llm"]["mode"] = "shadow"
    with closing(Ledger(str(path))) as db:
        db.save_messages([_message(1, body="合成文。" * 3000, project_id=1,
                                   posted_at="2026-11-18T10:00:00+09:00")])
        db.artifact_add("extract_llm", "{}", project_id=1, message_id=1,
            meta={"hash": _hash(db, 1), "extract_version": extract_llm.EXTRACT_VERSION - 1})
        with db.db:
            db.db.execute("UPDATE message_revisions SET observed_at=? WHERE message_id=1", (cli.time.time() - 3600,))
            cloud_policy.capture_history_tx(db.db, "synthetic-chunk-estimate", cli.time.time())
    report = cli.observe(config, root=str(root))
    parts = report["estimate_components"]
    assert parts["current_backlog"]["reextract"]["basic_requests_estimate"] == 0
    assert parts["current_backlog"]["patient_context"]["targets"] == 1
    assert parts["chunk_repair_retry_additions"]["chunk_requests_current"] > 0
    assert parts["chunk_repair_retry_additions"]["repair_requests_estimate"] is None
    assert parts["chunk_repair_retry_additions"]["retry_requests_estimate"] is None
    assert parts["shadow_additions"]["enabled"]
    assert parts["shadow_additions"]["cloud_work_current"] == report["routes"]
    assert report["usage_calibration"]["status"] == "unmeasured"
    assert report["routes"]["reextract"]["estimated_output_tokens"] is None
    assert report["routes"]["reextract"]["output_token_request_ceiling"] == 0
    assert report["routes"]["patient_context"]["output_token_request_ceiling"] > 0
    assert report["cost_basis"] == "reference_range_not_budget_reservation_or_invoice"


def test_usage_calibration_reports_its_measured_denominator_and_output_mean(world):
    root, path, config = world
    with closing(Ledger(str(path))) as db:
        body = {"model": cloud_policy.MODEL, "system": "s" * 12,
                "messages": [{"role": "user", "content": "c" * 18}], "max_tokens": 1600}
        reserve = cloud_policy.usage_reserver(db, config, route="patient_context", project_id=1,
            unit_key="synthetic", message_id=1)(body, 1)
        cloud_usage_record.record_result(db, reserve, {"model": cloud_policy.MODEL,
            "request_fp": reserve["request_fp"], "usage": {"input_tokens": 60, "output_tokens": 10},
            "http_class": "http_200", "request_id": "req_synthetic", "error_kind": None})
    report = cli.observe(config, root=str(root))
    calibration = report["usage_calibration"]
    assert calibration["status"] == "measured"
    assert calibration["settled_requests_with_characters"] == 1
    assert calibration["input_chars"] == 30 and calibration["input_tokens"] == 60
    assert Decimal(calibration["tokens_per_character"]) == 2
    assert Decimal(calibration["output_tokens_per_request"]) == 10
    for item in report["routes"].values():
        assert item["estimated_input_tokens"] == 2 * item["input_chars"]
        assert item["estimated_output_tokens"] == 10 * item["requests_estimate"]


def test_shadow_rates_keep_failure_and_legacy_unknowns_out_of_measured_denominators(world):
    root, path, config = world
    with closing(Ledger(str(path))) as db:
        for values in ({"version": 2, "units": 1, "local_facts": 3, "cloud_facts": 2,
            "matched": 1, "validated": 2, "validated_units": 1, "rejected": 4,
            "rejected_units": 1, "rejection_observations": 1, "held": 0, "held_observations": 1,
            "repairs": 2, "repaired_units": 1, "repair_observations": 1},
            {"version": 2, "units": 1, "local_facts": 3, "cloud_facts": None,
             "matched": None, "validated": None, "validated_units": 0, "rejected": None,
             "rejected_units": None, "rejection_observations": 0, "held": None,
             "held_observations": 0, "repairs": None, "repaired_units": None, "repair_observations": 0},
            {"local_facts": 2, "cloud_facts": 2, "matched": 2, "held": 0, "repairs": 0}):
            db.artifact_add("cloud_compare_v1", "{}", meta={"route": "reextract", **values})
    report = cli.observe(config, root=str(root))["shadow_comparison"]
    assert report["units"] == 2 and report["unvalidated_units"] == 1
    assert report["legacy_records_without_unit_denominators"] == 1
    assert report["rate_denominators"] == {"rejection": 1, "held": 1, "repair": 1}
    assert report["rejection_rate"] == report["repair_rate"] == 1
    assert report["held_rate"] == 0
    assert report["local_recall"] == 3 / 5
    unknown = cli._comparison_report([])
    assert unknown["rejected"] is unknown["rejection_rate"] is unknown["repair_rate"] is None


def test_unknown_local_grounding_is_not_an_empty_measured_comparison(world):
    root, path, config = world
    with closing(Ledger(str(path))) as db:
        extract_llm._cloud_compare(db, route="patient_context", project_id=1,
                                  local_facts=None, cloud_facts={"synthetic"})
        extract_llm._cloud_compare(db, route="patient_context", project_id=1,
                                  local_facts={"synthetic"}, cloud_facts=None)
    report = cli.observe(config, root=str(root))["shadow_comparison"]
    assert report["units"] == 2 and report["validated_units"] == report["unvalidated_units"] == 1
    assert report["local_facts"] == report["cloud_facts"] == 1
    assert report["matched"] is report["local_recall"] is report["cloud_only"] is None
    assert report["local_recall_fact_denominator"] == 0
    assert report["metric_records_observed"]["matched"] == 0


def test_disposition_receipt_is_auditable_without_double_count_or_identity_leak(world):
    root, path, config = world
    with closing(Ledger(str(path))) as db:
        db.artifact_add("cloud_usage_disposition", "{}", project_id=1, message_id=1,
            meta={"route": "reextract", "disposition": "discarded_scope", "reservation_id": "private-id",
                  "request_id": "private-request", "unit_key": "private-unit"})
    report = cli.observe(config, root=str(root), project=1)
    receipt = next(row for row in report["log"] if row["kind"] == "cloud_usage_disposition")
    assert receipt["disposition"] == "discarded_scope"
    assert report["accounting"]["daily_requests"] == 0
    assert Decimal(report["accounting"]["monthly_cost_usd"]) == 0
    assert "private-" not in json.dumps(receipt)



def _real_interrupt(monkeypatch):
    original = cloud_usage_tally.evidence_hold_counts

    def interrupted(db, *, now):
        db.set_progress_handler(lambda: 1, 1)   # SQLite raises SQLITE_INTERRUPT inside the reader TX
        return original(db, now=now)
    monkeypatch.setattr(cloud_usage_tally, "evidence_hold_counts", interrupted)


def test_block_reason_bound_failure_is_structured_with_observation(world, monkeypatch):
    root, _path, config = world
    _key(root)

    def interrupted(ledger, *, model):
        raise ValueError("observation_budget_exceeded")

    monkeypatch.setattr(cli.policy, "global_block_reason", interrupted)
    report = cli.observe(config, root=str(root), evidence_holds_wanted=True)
    assert report["send_decision"] == "block_reason_unverified"
    retained = report["retained_records_observation"]
    assert retained["state"] == "complete" and retained["scope"] == "retained_records"
    assert retained["records_scanned"] == 0


def test_exhausted_reader_budget_returns_partial_report(world, monkeypatch):
    # The real failure: the reader budget is spent inside the block check, so every
    # later query fails too. The report must stay a structured partial, not a generic error.
    root, _path, config = world
    monkeypatch.setattr(cli, "READ_BYTES", 64)

    def heavy(ledger, *, model):
        ledger.db.execute("SELECT printf('%.4096c','x') AS pad").fetchone()
        return None

    monkeypatch.setattr(cli.policy, "global_block_reason", heavy)
    report = cli.observe(config, root=str(root), evidence_holds_wanted=True)
    assert report["state"] == "partial"
    assert report["send_decision"] == "observation_incomplete"
    assert report["incomplete_reason"] == "observation_budget_exceeded"
    assert report["interrupted_section"] in report["sections_unverified"]
    assert "accounting" in report["sections_verified"] + report["sections_unverified"]
    assert report["retained_records_observation"]["state"] == "unknown"


def test_deadline_inside_reader_returns_partial_report(world, monkeypatch):
    root, _path, config = world

    def interrupted(ledger, *, model):
        ledger.db.set_progress_handler(lambda: 1, 1)   # every later statement aborts
        return None

    monkeypatch.setattr(cli.policy, "global_block_reason", interrupted)
    report = cli.observe(config, root=str(root))
    assert report["state"] == "partial"
    assert report["send_decision"] == "observation_incomplete"
    assert report["incomplete_reason"] == "read_deadline"
    assert report["retained_records_observation"]["state"] == "unknown"
    assert report["retained_records_observation"]["observed"] is None


def test_bound_failure_at_accounting_returns_partial_report(world, monkeypatch):
    root, _path, config = world
    original = cloud_usage_tally.usage_report

    def failing(ledger, **kw):
        ledger.db.set_progress_handler(lambda: 1, 1)
        return original(ledger, **kw)

    monkeypatch.setattr(cloud_usage_tally, "usage_report", failing)
    report = cli.observe(config, root=str(root))
    assert report["state"] == "partial"
    assert report["interrupted_section"] == "accounting"
    assert report["sections_verified"] == []
    assert report["accounting"]["pricing_unverified"] is True


def test_period_budget_interruption_marks_the_right_section(world, monkeypatch):
    root, _path, config = world
    config["cloud_llm"].update(window_start="2026-11-18T00:00:00+09:00", window_budget_usd=80)

    def broken(ledger, cfg):
        raise sqlite3.OperationalError("synthetic failure")

    monkeypatch.setattr(cli.policy, "window_history_pruned", broken)
    report = cli.observe(config, root=str(root))
    assert report["state"] == "partial"
    assert report["interrupted_section"] == "period_budget"
    assert report["sections_verified"] == ["accounting", "retained_records"]
    assert "accounting" not in report["sections_unverified"]


def test_failed_block_reason_is_not_counted_verified(world, monkeypatch):
    root, _path, config = world

    def interrupted(ledger, *, model):
        ledger.db.set_progress_handler(lambda: 1, 1)
        raise ValueError("observation_budget_exceeded")

    monkeypatch.setattr(cli.policy, "global_block_reason", interrupted)
    report = cli.observe(config, root=str(root))
    assert report["state"] == "partial"
    assert report["interrupted_section"] == "usage_calibration"
    assert report["sections_verified"] == ["accounting"]
    assert "block_reason" in report["sections_unverified"]


def test_unverified_period_spend_is_not_counted_verified(world, monkeypatch):
    root, _path, config = world
    config["cloud_llm"].update(window_start="2026-11-18T00:00:00+09:00", window_budget_usd=80)
    monkeypatch.setattr(cli.policy, "window_history_pruned", lambda ledger, cfg: True)

    def interrupted(ledger, *, model):
        ledger.db.set_progress_handler(lambda: 1, 1)
        return None

    monkeypatch.setattr(cli.policy, "global_block_reason", interrupted)
    report = cli.observe(config, root=str(root))
    assert report["state"] == "partial"
    assert "period_budget" in report["sections_unverified"]
    assert "period_budget" not in report["sections_verified"]


@pytest.mark.parametrize('phase', ['accounting', 'period_budget', 'block_reason', 'source_repair_evidence_holds'])
def test_actual_shared_reader_budget_stops_at_original_section(world, monkeypatch, phase):
    import cloud_observation

    root, _path, config = world
    config['cloud_llm'].update(window_start='2026-11-18T00:00:00+09:00', window_budget_usd=80)
    observed = []

    def exhaust(db):
        monkeypatch.setattr(cli, 'READ_BYTES', 1)
        try:
            db.execute("SELECT 'synthetic-private-detail'").fetchone()
        except ValueError:
            observed.append('swallowed')  # policy helpers may turn this into unknown

    if phase == 'accounting':
        def accounting(ledger):
            exhaust(ledger.db)
            return {'pricing_unverified': True}
        monkeypatch.setattr(cloud_usage_tally, 'usage_report', accounting)
    elif phase == 'period_budget':
        def pruned(ledger, settings):
            exhaust(ledger.db)
            return False
        monkeypatch.setattr(cli.policy, 'window_history_pruned', pruned)
    elif phase == 'block_reason':
        def blocked(ledger, *, model):
            exhaust(ledger.db)
            return 'pricing_unverified'
        monkeypatch.setattr(cli.policy, 'global_block_reason', blocked)
    else:
        def holds(db, *, now):
            exhaust(db)
            return {'unknown': 'observation_budget_exceeded'}
        monkeypatch.setattr(cloud_usage_tally, 'evidence_hold_counts', holds)

    monkeypatch.setattr(cloud_observation, 'observe', lambda *a, **kw: pytest.fail('exhausted reader reused'))
    report = cli.observe(config, root=str(root), evidence_holds_wanted=True)
    assert observed == ['swallowed']
    assert report['state'] == 'partial' and report['interrupted_section'] == phase
    assert report['incomplete_reason'] == 'observation_budget_exceeded'
    assert phase in report['sections_unverified'] and phase not in report['sections_verified']
    assert report['retained_records_observation']['state'] == 'unknown'
    assert 'synthetic-private-detail' not in json.dumps(report)
    if phase == 'source_repair_evidence_holds':
        assert all(key in report['sections_verified'] for key in (
            'accounting', 'period_budget', 'block_reason', 'usage_calibration', 'routes', 'history_days', 'artifact_log'))
        assert report['period_budget']['spent_or_reserved_usd'] is not None
        assert report['block_reason'] is None
        assert isinstance(report['usage_calibration'], dict)
        assert isinstance(report['routes'], dict) and isinstance(report['history_days'], list)
        assert isinstance(report['log'], list)


@pytest.mark.parametrize('state', ['complete', 'partial', 'unknown'])
def test_partial_report_marks_retained_records_verified_only_if_complete(world, monkeypatch, state):
    import cloud_observation

    root, _path, config = world
    monkeypatch.setattr(cli, '_route_counts', lambda *a, **kw: (_ for _ in ()).throw(ValueError('synthetic failure')))
    monkeypatch.setattr(cloud_observation, 'observe', lambda *a, **kw: {'state': state})
    report = cli.observe(config, root=str(root))
    assert report['state'] == 'partial' and report['interrupted_section'] == 'routes'
    assert report['retained_records_observation']['state'] == state
    assert ('retained_records' in report['sections_verified']) is (state == 'complete')
    assert ('retained_records' in report['sections_unverified']) is (state != 'complete')
    assert report['routes'] is None and report['history_days'] is None
    json.dumps(report)


def test_sqlite_interrupt_during_block_check_stops_in_that_section(world, monkeypatch):
    import cloud_observation

    root, _path, config = world

    def interrupted(ledger, *, model):
        ledger.db.set_progress_handler(lambda: 1, 1)
        ledger.db.execute('SELECT 1').fetchone()

    monkeypatch.setattr(cli.policy, 'global_block_reason', interrupted)
    monkeypatch.setattr(cloud_observation, 'observe', lambda *a, **kw: pytest.fail('interrupted reader reused'))
    report = cli.observe(config, root=str(root))
    assert report['state'] == 'partial' and report['interrupted_section'] == 'block_reason'
    assert report['incomplete_reason'] == 'read_deadline'


def _cloud_args(action):
    import argparse
    parser = argparse.ArgumentParser()
    cli.add_parsers(parser.add_subparsers(dest="command", required=True))
    return parser.parse_args(["cloud-llm", action])


def _cloud_json(capsys):
    return json.loads(capsys.readouterr().out.split("\n件数・文字数", 1)[0])


def test_compare_and_log_on_unverified_partial_report_none_not_zeros(world, monkeypatch, capsys):
    root, _path, config = world
    monkeypatch.setattr(cli, "READ_BYTES", 64)
    assert _cloud_args("compare").fn(_cloud_args("compare")) == 0
    result = _cloud_json(capsys)
    assert result["comparisons"] is None and result["observation"]["state"] == "partial"
    assert _cloud_args("log").fn(_cloud_args("log")) == 0
    result = _cloud_json(capsys)
    assert result["entries"] is None and result["observation"]["state"] == "partial"


def test_compare_keeps_observed_zero_when_log_was_verified(world, monkeypatch, capsys):
    root, _path, config = world
    monkeypatch.setattr(mcs_util, "HOME", str(root))
    fake = {"state": "partial", "incomplete_reason": "read_deadline",
            "interrupted_section": "source_repair_evidence_holds",
            "sections_verified": ["accounting", "artifact_log"], "log": []}
    monkeypatch.setattr(cli, "observe", lambda *a, **k: fake)
    assert _cloud_args("compare").fn(_cloud_args("compare")) == 0
    result = _cloud_json(capsys)
    assert result["units"] == 0 and result["observation"]["state"] == "partial"


def test_unverified_accounting_attaches_retained_observation(world, monkeypatch):
    root, _path, config = world
    monkeypatch.setattr(cloud_usage_tally, "usage_report", lambda *a, **k: {
        "daily_requests": None, "monthly_cost_usd": None, "settled_cost_usd": None,
        "max_reserved_cost_usd": None, "unresolved_requests": None, "pricing_unverified": True})
    report = cli.observe(config, root=str(root))
    assert report["retained_records_observation"]["state"] == "complete"


def test_unverifiable_hold_counts_attach_retained_observation(world, monkeypatch):
    root, _path, config = world
    monkeypatch.setattr(cloud_usage_tally, "evidence_hold_counts", lambda db, *, now: {
        "unattributable_accounting_rows": None, "old_reserved_repair_slots": 0,
        "unparseable_repair_slots": 0, "reserved_age_s": 600, "scan_limit": 20000})
    report = cli.observe(config, root=str(root), evidence_holds_wanted=True)
    assert report["retained_records_observation"]["state"] == "complete"


def test_interrupted_hold_scan_is_unknown_and_keeps_the_estimate(world, monkeypatch):
    root, _path, config = world
    _real_interrupt(monkeypatch)
    report = cli.observe(config, root=str(root), evidence_holds_wanted=True)
    assert report["source_repair_evidence_holds"] == {"unknown": "observation_incomplete"}
    assert report["state"] == "partial"
    assert report["interrupted_section"] == "source_repair_evidence_holds"
    assert report["incomplete_reason"] == "read_deadline"
    assert report["routes"]["reextract"]["targets"] == 0
    assert report["routes"]["patient_context"]["targets"] == 1


def test_oversized_slot_is_unknown_and_keeps_the_estimate(world):
    root, path, config = world
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO artifacts(kind,project_id,content,meta,created_at) VALUES(?,?,?,?,?)",
                   ("patient_context_source_quality_repair_candidate_v1", 1, "x" * (3 * 1024 * 1024), "{}", 1.0))
    report = cli.observe(config, root=str(root), evidence_holds_wanted=True)
    # The reader's 2 MiB value limit stops the scan; the estimate is still printed.
    assert report["source_repair_evidence_holds"] == {"unknown": "value_too_large"}
    assert report["routes"]["reextract"]["targets"] == 0
    assert report["routes"]["patient_context"]["targets"] == 1


def test_period_spending_is_unknown_once_usage_inside_it_was_pruned(world):
    root, path, config = world
    config["cloud_llm"].update(window_start="2026-11-18T00:00:00+09:00", window_budget_usd=80)
    assert cli.observe(config, root=str(root))["period_budget"]["spent_or_reserved_usd"] == "0"
    with closing(Ledger(str(path))) as db:
        db.db.execute("INSERT INTO artifacts(kind,content,created_at) VALUES(?,?,?)",
                      (cloud_policy.PRUNE_MARK_KIND, repr(cli.time.time() - 3600), cli.time.time()))
        db.db.commit()
    # a pruned range would make the sum look smaller; it is shown as unknown instead
    assert cli.observe(config, root=str(root))["period_budget"]["spent_or_reserved_usd"] is None


def test_an_expired_period_older_than_the_usage_history_is_unknown_even_without_a_mark(world):
    root, path, config = world
    config["cloud_llm"].update(window_start="2026-08-01T00:00:00+09:00", window_budget_usd=80,
                               until="2026-10-01T00:00:00+09:00")
    assert cli.observe(config, root=str(root))["period_budget"]["spent_or_reserved_usd"] is None


def test_dryrun_report_respects_provider_and_historical_versions(world):
    _, path, _ = world
    with closing(Ledger(str(path))) as db:
        with db.db:
            db.db.execute("BEGIN")
            cloud_usage_record.dryrun_tx(db, route="reextract", project_id=1, unit_key="a", input_chars=10)
            cloud_usage_record.dryrun_tx(db, route="reextract", project_id=1, unit_key="b", input_chars=20,
                                   model=cloud_policy.openai_client.MODEL)
        now = cli.time.time()
        anthropic = cli._dryrun_report(db.db, float("inf"), now, "anthropic")
        openai = cli._dryrun_report(db.db, float("inf"), now, "openai")
        assert anthropic["days"][0]["input_chars"] == 10
        assert openai["days"][0]["input_chars"] == 20
        row = db.db.execute("SELECT artifact_id,meta FROM artifacts WHERE kind='cloud_usage_dryrun' ORDER BY artifact_id LIMIT 1").fetchone()
        bad = json.loads(row["meta"])
        bad["price_version"] = "synthetic-unknown-version"
        with db.db:
            db.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?", (json.dumps(bad), row["artifact_id"]))
        with pytest.raises(ValueError, match="dryrun_observation_invalid"):
            cli._dryrun_report(db.db, float("inf"), now, "anthropic")


def test_provider_dialog_keeps_unset_provider_budgets_under_current_shared_cap(tmp_path, monkeypatch, capsys):
    import api_key_setup

    monkeypatch.setattr(api_key_setup, "is_terminal", lambda: True)
    monkeypatch.setattr(mcs_util, "HOME", str(tmp_path))
    monkeypatch.setattr(cloud_budget_cli, "_settings_for_edit", lambda: {
        "cloud_llm": {"daily_cost_limit_usd": 10, "monthly_cost_limit_usd": 75}})
    answers = iter(["2", "", "", "", "", "1"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    saved = []
    monkeypatch.setattr(cloud_provider_cli, "providers_command",
                        lambda args, *, origin: saved.append(vars(args)) or (0 if origin == "provider_dialog" else 1))

    assert cloud_provider_cli.provider_dialog(tmp_path) == 0
    assert saved == [{"provider": "openai", "priority": "anthropic,openai"}]
    assert "合計上限は1日 10 USD、1か月 75 USD" in capsys.readouterr().out


def test_provider_dialog_preserves_existing_caps_unless_changed(tmp_path, monkeypatch):
    import api_key_setup

    monkeypatch.setattr(api_key_setup, "is_terminal", lambda: True)
    monkeypatch.setattr(mcs_util, "HOME", str(tmp_path))
    monkeypatch.setattr(cloud_budget_cli, "_settings_for_edit", lambda: {"cloud_llm": {
        "daily_cost_limit_usd": 10, "monthly_cost_limit_usd": 75,
        "provider_budgets": {"openai": {"daily_cost_limit_usd": 4, "monthly_cost_limit_usd": 30}}}})
    answers = iter(["2", "", "", "5", "", "1"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    saved = []
    monkeypatch.setattr(cloud_provider_cli, "providers_command",
                        lambda args, *, origin: saved.append(vars(args)) or (0 if origin == "provider_dialog" else 1))

    assert cloud_provider_cli.provider_dialog(tmp_path) == 0
    assert saved == [{"provider": "openai", "priority": "anthropic,openai", "openai_daily_usd": "5"}]


def test_api_menu_accepts_only_its_own_verified_config_save(tmp_path, monkeypatch):
    import config_edit
    import credential_setup_menu

    tmp_path.chmod(0o700)
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"mcs_login_id": "synthetic", "notify_target": "slack:#synthetic"}))
    config_path.chmod(0o600)
    monkeypatch.setattr(mcs_setup, "HOME", str(tmp_path))
    monkeypatch.setattr(mcs_setup, "CONF_PATH", str(config_path))
    monkeypatch.setattr(setup_config_snapshot, "CONF_PATH", str(config_path))
    monkeypatch.setattr(mcs_util, "HOME", str(tmp_path))
    monkeypatch.setattr(mcs_util, "CONF_PATH", str(config_path))

    def run(root, cfg, *, current, admission, on_saved):
        assert current()
        _, errors = config_edit.apply({"cloud_llm.provider": "openai"}, admission=admission, on_saved=on_saved)
        assert errors == []
        assert current()
        other = tmp_path / "replacement.json"
        other.write_bytes(config_path.read_bytes())
        other.chmod(0o600)
        os.replace(other, config_path)
        assert not current()
        return 0

    monkeypatch.setattr(credential_setup_menu, "run", run)
    assert mcs_setup.main(["api-keys"]) == 0


def test_cloud_budget_until_does_not_change_jev_deadline(monkeypatch):
    import config_edit

    cfg = {"cloud_llm": {"mode": "off"}, "semantic": {"until": "2026-11-30T23:59:59+09:00"}}
    monkeypatch.setattr(cloud_budget_cli, "_settings_for_edit", lambda: cfg)
    saved = []
    def apply(changes, defaults, *, origin):
        assert origin == "cloud_llm_budget"
        saved.append(changes)
        return cfg, []
    monkeypatch.setattr(config_edit, "apply", apply)
    assert cloud_budget_cli.budget_command(SimpleNamespace(until="2026-11-05")) == 0
    assert saved == [{"cloud_llm.until": "2026-11-05T23:59:59+09:00"}]
    assert cfg["semantic"]["until"] == "2026-11-30T23:59:59+09:00"


@pytest.mark.parametrize("kind", ["cloud_usage_disposition", "cloud_usage_result"])
def test_safe_log_reports_a_superseded_local_disposition(kind):
    meta = {"disposition": "superseded_local", "reservation_id": "synthetic-private", "route": "patient_context"}
    safe = cli._safe_log({"kind": kind, "created_at": 1, "model": None}, meta)
    assert safe["disposition"] == "superseded_local"
    assert "synthetic-private" not in json.dumps(safe)
    unknown = cli._safe_log({"kind": kind, "created_at": 1, "model": None}, {**meta, "disposition": "synthetic"})
    assert "disposition" not in unknown


@pytest.mark.parametrize(("given", "stored"), [
    ("2026-12-31T23:59:59.5Z", "2026-12-31T23:59:59.500000+00:00"),
    ("2026-12-31T23:59:59+0900", "2026-12-31T23:59:59+09:00"),
    ("20261231T235959+09:00", "2026-12-31T23:59:59+09:00"),
    ("2026-12-31T23:59:59+09:00", "2026-12-31T23:59:59+09:00"),
])
def test_cloud_budget_saves_times_in_a_form_python39_helpers_can_read(monkeypatch, given, stored):
    # install.sh reads these with the PATH python3 (3.9), whose fromisoformat
    # rejects 3.11-only spellings; the saved text must be the canonical form.
    import config_edit

    cfg = {"cloud_llm": {"mode": "off"}}
    monkeypatch.setattr(cloud_budget_cli, "_settings_for_edit", lambda: cfg)
    saved = []
    def apply(changes, defaults, *, origin):
        assert origin == "cloud_llm_budget"
        saved.append(changes)
        return cfg, []
    monkeypatch.setattr(config_edit, "apply", apply)
    assert cloud_budget_cli.budget_command(SimpleNamespace(until=given)) == 0
    assert saved == [{"cloud_llm.until": stored}]
    assert mcs_util.until_epoch(stored) == mcs_util.until_epoch(given)


def test_outstanding_lists_only_verified_next_actions(world, monkeypatch, capsys):
    import cloud_observation
    monkeypatch.setattr(cloud_observation, "observe", lambda db, full=False: {
        "state": "complete", "missing_results": 2, "unsettled_results": 1,
        "carried_unresolved_requests": 3})
    args = SimpleNamespace(cloud_action="outstanding", full=False)
    assert cli.command(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert [row["action"] for row in result["next_actions"]] == [
        "recheck_outstanding", "review_context_reset_carryover"]
    assert all("local-rebuild-plan" not in row["command"] for row in result["next_actions"])
    assert all("回答はあります" not in row["reason"] for row in result["next_actions"])


def test_outstanding_omits_actions_for_unknown_counts(world, monkeypatch, capsys):
    import cloud_observation
    monkeypatch.setattr(cloud_observation, "observe", lambda db, full=False: {
        "state": "unknown", "missing_results": None, "unsettled_results": None,
        "carried_unresolved_requests": 0})
    args = SimpleNamespace(cloud_action="outstanding", full=False)
    assert cli.command(args) == 1
    result = json.loads(capsys.readouterr().out)
    assert "next_actions" not in result


def test_status_names_the_provider_serving_for_a_stopped_one(world, monkeypatch):
    import semantic_circuit
    root, path, config = world
    monkeypatch.delenv("MCS_OPENAI_API_KEY", raising=False)
    env = root / ".env"
    env.write_text("MCS_ANTHROPIC_API_KEY=synthetic-a\nMCS_OPENAI_API_KEY=synthetic-b\n")
    env.chmod(0o600)
    assert cli.observe(config, root=str(root))["serving_provider"] is None
    with closing(Ledger(str(path))) as db:
        db.db.execute("BEGIN IMMEDIATE")
        with db.db:
            semantic_circuit._write_provider_stop_tx(db, "anthropic", "payment_required")
    report = cli.observe(config, root=str(root))
    assert report["send_decision"] == "payment_required" and report["serving_provider"] == "openai"

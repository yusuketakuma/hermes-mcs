"""Under provider auto, a provider stopped for its account or key yields to the next usable one (synthetic only)."""
from contextlib import closing
from datetime import datetime
import json
import time

import pytest

import cloud_policy
import cloud_profile_contract
import external_transfer
import mcs_util
import semantic_circuit
from ledger import Ledger


@pytest.fixture
def world(tmp_path, monkeypatch):
    now = datetime(2026, 11, 25, 12, tzinfo=cloud_policy.JST).timestamp()
    monkeypatch.setattr(cloud_policy.time, "time", lambda: now)
    for name in ("MCS_ANTHROPIC_API_KEY", "MCS_OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(mcs_util, "HOME", str(tmp_path))
    import cloud_inference
    monkeypatch.setattr(cloud_inference, "HOME", str(tmp_path))
    env = tmp_path / ".env"
    env.write_text("MCS_ANTHROPIC_API_KEY=synthetic-a\nMCS_OPENAI_API_KEY=synthetic-b\n")
    env.chmod(0o600)
    with closing(Ledger(str(tmp_path / "ledger.db"))) as db:
        yield tmp_path, db


def _cfg(root, **kw):
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "provider": "auto",
                         "provider_order": ["anthropic", "openai"], **kw}}
    (root / "config.json").write_text(json.dumps(cfg))
    return cfg


def _stop(db, provider, kind="payment_required"):
    db.db.execute("BEGIN IMMEDIATE")
    with db.db:
        semantic_circuit._write_provider_stop_tx(db, provider, kind)


def _choose(root, db, cfg, route="reextract", purpose="backlog"):
    return cloud_profile_contract.resolve_profile(cfg, route=route, purpose=purpose, root=str(root),
                                                  ledger=db, ordered=True)


@pytest.mark.parametrize("route,purpose", [("reextract", "backlog"), ("semantic_backlog", "quality_repair")])
@pytest.mark.parametrize("kind", ["payment_required", "auth_error"])
def test_a_stopped_provider_yields_to_the_next_usable_one_both_ways(world, route, purpose, kind):
    root, db = world
    cfg = _cfg(root)
    assert _choose(root, db, cfg, route, purpose)[0]["provider"] == "anthropic"
    _stop(db, "anthropic", kind)
    selection, errors = _choose(root, db, cfg, route, purpose)
    assert errors == [] and selection["provider"] == "openai"
    # The other direction: openai first, openai stopped, anthropic takes the work.
    cfg = _cfg(root, provider_order=["openai", "anthropic"])
    cloud_policy.resume(db)
    _stop(db, "openai", kind)
    selection, errors = _choose(root, db, cfg, route, purpose)
    assert errors == [] and selection["provider"] == "anthropic"


def test_every_provider_stopped_keeps_the_first_with_its_reason(world):
    root, db = world
    cfg = _cfg(root)
    _stop(db, "anthropic")
    _stop(db, "openai", "auth_error")
    selection, errors = _choose(root, db, cfg)
    assert selection["provider"] == "anthropic" and errors == ["payment_required"]


def test_a_keyless_alternate_is_skipped(world):
    root, db = world
    (root / ".env").write_text("MCS_ANTHROPIC_API_KEY=synthetic-a\n")
    cfg = _cfg(root)
    _stop(db, "anthropic")
    selection, errors = _choose(root, db, cfg)
    assert selection["provider"] == "anthropic" and errors == ["payment_required"]


def test_an_alternate_without_facility_approval_is_skipped(world):
    root, db = world
    external_transfer.require(str(root))
    external_transfer.acknowledge(by="synthetic", reason="synthetic", services=["anthropic"],
                                  confirm_human=True, root=str(root), now=1_790_000_000)
    cfg = _cfg(root)
    _stop(db, "anthropic")
    selection, errors = _choose(root, db, cfg)
    assert selection["provider"] == "anthropic" and errors == ["payment_required"]


def test_an_alternate_over_its_own_cap_is_skipped(world, monkeypatch):
    root, db = world
    cfg = _cfg(root)
    real = cloud_policy.budget_block_reason

    def capped(ledger, settings, *, selection=None, **kwargs):
        if selection is not None and selection["provider"] == "openai":
            return "provider_daily_cap"
        return real(ledger, settings, selection=selection, **kwargs)
    monkeypatch.setattr(cloud_policy, "budget_block_reason", capped)
    _stop(db, "anthropic")
    selection, errors = _choose(root, db, cfg)
    assert selection["provider"] == "anthropic" and errors == ["payment_required"]


def test_global_stops_and_caps_never_fail_over(world):
    root, db = world
    cfg = _cfg(root)
    # A neutral payment row (written before provider stops existed) stops every provider.
    import cloud_usage_record
    from anthropic_client import AnthropicError
    cloud_usage_record._circuit_result(db, AnthropicError("payment_required"))
    selection, errors = _choose(root, db, cfg)
    assert selection["provider"] == "anthropic" and errors == ["payment_required"]
    cloud_policy.resume(db)
    cloud_policy.stop(db)
    selection, errors = _choose(root, db, cfg)
    assert selection["provider"] == "anthropic" and errors == ["paused"]


def test_an_explicit_provider_stays_pinned(world):
    root, db = world
    cfg = _cfg(root, provider="anthropic")
    _stop(db, "anthropic")
    selection, errors = _choose(root, db, cfg)
    assert selection["provider"] == "anthropic" and errors == ["payment_required"]


@pytest.mark.parametrize("purpose", ["patient_context", "quality_repair"])
def test_patient_context_also_moves_to_the_alternate(world, purpose):
    root, db = world
    cfg = _cfg(root)
    _stop(db, "anthropic")
    selection, errors = _choose(root, db, cfg, "patient_context", purpose)
    assert errors == [] and selection["provider"] == "openai"
    (root / ".env").write_text("MCS_ANTHROPIC_API_KEY=synthetic-a\n")
    selection, errors = _choose(root, db, cfg, "patient_context", purpose)
    assert selection["provider"] == "anthropic" and errors == ["payment_required"]


def _unit(db, cfg, route="reextract"):
    import cloud_inference
    return cloud_inference.CloudInferenceUnit(db, cfg, route=route, project_id=1, unit_key="synthetic",
                                              deadline=time.monotonic() + 60, current=lambda: True,
                                              dispatch=lambda fn, **_kw: fn())


def test_a_unit_on_the_alternate_sends_under_that_providers_own_contract_and_key(world):
    import openai_client
    root, db = world
    cfg = _cfg(root)
    first = _unit(db, cfg)
    assert first.pin is None and first.selection["provider"] == "anthropic"
    _stop(db, "anthropic")
    unit = _unit(db, cfg)
    assert unit.selection["provider"] == "openai" and unit.model == openai_client.MODEL
    assert unit.pin == cloud_profile_contract.route_contract(cfg, {"provider": "openai"}, route="reextract",
                                                             purpose="backlog", root=str(root))
    assert isinstance(unit.client, openai_client.OpenAIClient)


def test_backlog_workers_take_new_work_on_the_alternate_while_the_primary_is_stopped(world):
    import cloud_backlog_pool
    root, db = world
    cfg = _cfg(root)
    settings = cloud_policy.resolve_settings(cfg, str(root))[0]
    _stop(db, "anthropic")
    assert cloud_backlog_pool._backlog_admission(str(root), cfg, settings, db, "reextract") == (None, None)
    _stop(db, "openai")
    assert cloud_backlog_pool._backlog_admission(str(root), cfg, settings, db, "reextract")[1] == "payment_required"


def _origin(cfg, root, provider):
    pin = cloud_profile_contract.route_contract(cfg, {"provider": provider}, route="reextract",
                                                purpose="backlog", root=str(root))
    state = cloud_profile_contract.resolve_contract(cfg, pin, route="reextract", purpose="backlog", root=str(root))
    primary = cloud_policy.resolve_settings(cfg, str(root))[0]["provider"] == provider
    scope = cloud_policy.scope_generation({"cloud_llm": state.settings}, None if primary else pin)
    return {"selection": dict(state.selection), "purpose": "backlog", "scope": scope}


def test_a_paid_attachment_answer_stays_current_across_a_provider_switch(world):
    import attachment_paid_results
    root, db = world
    cfg = _cfg(root)
    on_primary, on_alternate = _origin(cfg, root, "anthropic"), _origin(cfg, root, "openai")
    assert not attachment_paid_results._origin_withdrawn(cfg, on_primary)
    assert not attachment_paid_results._origin_withdrawn(cfg, on_alternate)
    # A provider no longer offered (its key removed) keeps the answer bought there, as a stored
    # page answer is kept; only that provider's changed profile ends it.
    (root / ".env").write_text("MCS_ANTHROPIC_API_KEY=synthetic-a\n")
    assert not attachment_paid_results._origin_withdrawn(cfg, on_alternate)
    cfg = _cfg(root, provider_profiles={"openai": {"backlog": "sol-medium"}})
    assert attachment_paid_results._origin_withdrawn(cfg, on_alternate)
    assert not attachment_paid_results._origin_withdrawn(cfg, on_primary)


def test_a_stand_in_that_cannot_send_gets_no_settings(world):
    root, db = world
    cfg = _cfg(root)
    settings = cloud_policy.resolve_settings(cfg, str(root))[0]
    _stop(db, "anthropic")
    selection = _choose(root, db, cfg)[0]

    def judged():
        return cloud_profile_contract.selection_settings(cfg, settings, selection, route="reextract",
                                                         purpose="backlog", root=str(root))
    assert judged()["provider"] == "openai"
    cfg["cloud_llm"]["mode"] = "dry_run"
    assert judged() is None
    cfg["cloud_llm"]["mode"] = "on"
    (root / ".env").write_text("MCS_ANTHROPIC_API_KEY=synthetic-a\n")
    assert judged() is None


def test_status_names_the_provider_serving_while_the_configured_one_is_stopped(world):
    root, db = world
    cfg = _cfg(root)
    assert cloud_profile_contract.serving_provider(cfg, db, str(root)) is None
    _stop(db, "anthropic")
    assert cloud_profile_contract.serving_provider(cfg, db, str(root)) == "openai"
    _stop(db, "openai")
    assert cloud_profile_contract.serving_provider(cfg, db, str(root)) is None


def test_a_stand_in_send_reaches_the_alternate_and_is_reserved_at_its_price(world, monkeypatch):
    from contextlib import nullcontext
    import cloud_backlog
    import openai_client
    root, db = world
    cfg = _cfg(root)
    monkeypatch.setattr(cloud_policy, "send_route", lambda route: True)
    monkeypatch.setattr(cloud_backlog, "request_slot", lambda *_args: nullcontext(True))
    monkeypatch.setattr(cloud_backlog, "owner_alive", lambda: True)
    import cloud_inference
    monkeypatch.setattr(cloud_inference, "load_config", lambda: cfg)
    received = []

    def request(self, method, body, timeout, **kwargs):
        received.append(body)
        return 200, {}, json.dumps({"status": "completed", "model": body["model"], "service_tier": "default",
            "output": [{"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "{}"}]}],
            "usage": {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3,
                      "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}}}).encode()
    monkeypatch.setattr(openai_client.OpenAIClient, "request", request)
    _stop(db, "anthropic")
    unit = _unit(db, cfg)
    response = unit("synthetic prompt", deadline=time.monotonic() + 60, max_tokens=100)
    assert response["status"] == 200 and len(received) == 1
    assert received[0]["model"] == openai_client.MODEL
    reserve, = db.artifacts("cloud_usage_reserve")
    assert json.loads(reserve["meta"])["model"] == openai_client.MODEL
    assert db.artifacts("cloud_usage_result")

"""A stand-in provider builds patient contexts while the route's provider is stopped (synthetic only)."""
import json

import pytest

import cloud_inference
import cloud_backlog_codes
import cloud_profile_contract
import patient_context_refresh_readiness
import patient_context_refresh_sources
import patient_context_refresh_state
from anthropic_context_testkit import CFG, drain, priced_wall, step as context_step
from anthropic_context_testkit import cloud as cloud, runtime as runtime
from test_patient_context_refresh import seed, stamp

pytestmark = pytest.mark.usefixtures('audit_before_overview')

_STAND_IN = {"cloud_llm": {"mode": "on", "project_ids": [1], "provider": "openai"}}


@pytest.fixture
def failover(monkeypatch):
    """Commit-2 failover decision, held fixed: while ``stopped`` the ordered choice is OpenAI."""
    stopped = [False]
    original = cloud_profile_contract.resolve_profile

    def resolve(cfg, *, route, purpose, root=None, ledger=None, ordered=False):
        if stopped[0] and ordered and ledger is not None:
            return original(_STAND_IN, route=route, purpose=purpose)
        return original(cfg, route=route, purpose=purpose, root=root, ledger=ledger, ordered=ordered)
    monkeypatch.setattr(cloud_profile_contract, "resolve_profile", resolve)
    import cloud_policy
    # The stand-in is judged under its own settings, which read its own (synthetic) key.
    monkeypatch.setattr(cloud_policy, "provider_key", lambda provider, root=None: "synthetic-" + provider)
    return stopped


def _scans(led):
    return [json.loads(row[0]) for row in led.db.execute(
        "SELECT meta FROM artifacts WHERE kind=? ORDER BY artifact_id", (patient_context_refresh_state.SCAN,))]


def _route_provider():
    return cloud_inference.cloud_provider_contract(CFG, route="patient_context", purpose="patient_context")


def _fresh(led):
    snapshot, _, pending = patient_context_refresh_readiness._pending(led.db, 1, CFG)
    return not pending["A"] and not pending["B"] and not snapshot["unfinished"]


def test_a_stopped_route_provider_is_answered_by_the_stand_in_under_the_routes_identity(runtime, cloud, failover):
    led, clock, local_calls = runtime
    clock.wall = priced_wall(stamp("2026-10-18T12:00:00"))
    failover[0] = True
    seed(led, body="見出しのない完全合成の居住記録。")
    drain(runtime)
    assert cloud[0] and not local_calls
    scan = _scans(led)[-1]
    stand_in = cloud_inference.cloud_provider_contract(selection=cloud_profile_contract.resolve_profile(
        _STAND_IN, route="patient_context", purpose="patient_context")[0])
    assert scan["provider"] == _route_provider() and scan["sent_provider"] == stand_in
    assert scan["provenance"]["backend"] == stand_in["backend"] == "openai"
    assert patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG)
    assert _fresh(led)
    # A -> B -> A: the route's provider is back; nothing is rebuilt or bought again.
    failover[0] = False
    sent = len(cloud[0])
    drain(runtime)
    assert len(cloud[0]) == sent and _fresh(led)


def test_unresolvable_stand_in_settings_waits_instead_of_churning(runtime, cloud, failover, monkeypatch):
    led, clock, _ = runtime
    clock.wall = priced_wall(stamp("2026-10-18T12:00:00"))
    failover[0] = True
    seed(led, body="見出しのない完全合成の居住記録。")
    monkeypatch.setattr(cloud_profile_contract, "selection_settings", lambda *args, **kwargs: None)
    result = context_step(runtime)
    assert (result["status"], result.get("reason")) == (
        "deferred", "patient_context_cloud_deferred:profile_invalid")
    assert cloud_backlog_codes._context_retry_delay(result) == 60


def test_contexts_built_before_the_change_stay_current_when_the_stand_in_takes_over(runtime, cloud, failover):
    led, clock, local_calls = runtime
    clock.wall = priced_wall(stamp("2026-10-18T12:00:00"))
    seed(led, body="見出しのない完全合成の居住記録。")
    drain(runtime)
    assert all("sent_provider" not in scan for scan in _scans(led))
    snapshot = patient_context_refresh_sources._snapshot(led.db, 1, CFG, hydrate=False)
    signature = snapshot["source_sig"]
    sent = len(cloud[0])
    failover[0] = True
    assert patient_context_refresh_sources._snapshot(led.db, 1, CFG, hydrate=False)["source_sig"] == signature
    assert _fresh(led)
    drain(runtime)
    assert len(cloud[0]) == sent and not local_calls

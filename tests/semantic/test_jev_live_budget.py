"""Explicit live tools share scheduled Jev reservations without sending any HTTP."""
from contextlib import closing
import json
import time

import pytest

import inference_version
from ledger import Ledger
import mcs_util
import semantic_jev as jev
import semantic_runtime as runtime
from llm_retry import CLOUD_MAX_ATTEMPTS
from semantic_store import jev_usage_today


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(mcs_util, "HOME", str(tmp_path))
    (tmp_path / "data").mkdir()
    Ledger(str(tmp_path / "data" / "ledger.db")).close()
    monkeypatch.setattr(jev.time, "sleep", lambda seconds: None)
    return tmp_path


def _answer(body, timeout):
    return 200, {}, json.dumps({"model": jev.JEV_MODEL,
        "answers": {key: {"type": "noul", "noul": .9} for key in body["questions"]},
        "usage": {"input_tokens": 1, "output_tokens": 1}}).encode()


def _evaluate(client):
    return client.evaluate({}, {"q": jev.noul_question("synthetic", "yes", "no")}, time.monotonic() + 10)


def _used(home):
    with closing(Ledger(str(home / "data" / "ledger.db"))) as db:
        return jev_usage_today(db)


@pytest.mark.parametrize("cap", [None, 20000])
def test_manual_post_and_models_get_cannot_exceed_shared_10000(home, monkeypatch, cap):
    if cap is not None:
        (home / "config.json").write_text(json.dumps({"semantic": {"daily_request_budget": cap}}))
    with closing(Ledger(str(home / "data" / "ledger.db"))) as db:
        db.artifact_add("semantic_usage", "{}", meta={"jev_requests": jev.DAILY_REQUEST_LIMIT - 1})
    calls = []
    with jev.live_client("synthetic", operation="jev_value", root=str(home),
                         post_fn=lambda *args: calls.append("post") or _answer(*args)) as client:
        _evaluate(client)
        monkeypatch.setattr(client._client, "request", lambda *a, **k: pytest.fail("GET beyond daily cap"))
        with pytest.raises(jev.JevError, match="budget_exceeded"):
            client.models()
    assert calls == ["post"] and _used(home) == jev.DAILY_REQUEST_LIMIT


def test_lower_explicit_budget_zero_is_respected_without_mode_or_scope_gate(home):
    (home / "config.json").write_text(json.dumps({"semantic": {
        "mode": "off", "project_ids": [], "daily_request_budget": 0}}))
    with jev.live_client("synthetic", operation="jev_value", root=str(home),
                         post_fn=lambda *a: pytest.fail("zero budget must not send")) as client:
        with pytest.raises(jev.JevError, match="budget_exceeded"):
            _evaluate(client)
    assert _used(home) == 0


@pytest.mark.parametrize("mode", ["off", "shadow", "assist", "enforce"])
def test_explicit_mode_without_budget_preserves_zero_default(home, mode):
    (home / "config.json").write_text(json.dumps({"semantic": {"mode": mode}}))
    assert jev._live_request_budget(home) == 0
    with jev.live_client("synthetic", operation="jev_value", root=str(home),
                         post_fn=lambda *a: pytest.fail("omitted explicit budget must not send")) as client:
        with pytest.raises(jev.JevError, match="budget_exceeded"):
            _evaluate(client)
    assert _used(home) == 0


def test_budget_above_the_config_range_is_rejected_by_live_tools_too(home):
    (home / "config.json").write_text(json.dumps({"semantic": {
        "daily_request_budget": jev.DAILY_REQUEST_BUDGET_MAX + 1}}))
    with pytest.raises(jev.JevError, match="budget_exceeded"):
        with jev.live_client("synthetic", operation="jev_value", root=str(home),
                             post_fn=lambda *a: pytest.fail("out-of-range budget must not send")):
            pass
    assert _used(home) == 0


def test_retries_reserve_each_http_and_preserve_unknown_attempt(home):
    (home / "config.json").write_text(json.dumps({"semantic": {"daily_request_budget": 2}}))
    sent = []

    def refused(*args):
        sent.append(1)
        raise ConnectionRefusedError("synthetic refusal before dispatch")

    with jev.live_client("synthetic", operation="semantic_bench", root=str(home), post_fn=refused) as client:
        with pytest.raises(jev.JevError, match="budget_exceeded"):
            _evaluate(client)
    assert len(sent) == 2 and _used(home) == 2


def test_lost_response_retries_within_budget_and_keeps_its_reservations(home):
    # An uncertain failure — the response may be lost after the server counted the
    # request — is retried within the deadline like any transport failure, every
    # attempt billed: the budget, not the error kind, bounds the resends.
    (home / "config.json").write_text(json.dumps({"semantic": {"daily_request_budget": 2}}))
    sent = []

    def lost(*args):
        sent.append(1)
        raise OSError("synthetic lost response")

    with jev.live_client("synthetic", operation="semantic_bench", root=str(home), post_fn=lost) as client:
        with pytest.raises(jev.JevError, match="budget_exceeded") as raised:
            _evaluate(client)
    assert raised.value.retryable is False
    assert len(sent) == 2 and _used(home) == 2


def test_lost_response_retry_stops_at_the_bounded_ceiling(home):
    (home / "config.json").write_text(json.dumps({"semantic": {"daily_request_budget": CLOUD_MAX_ATTEMPTS}}))
    sent = []

    def lost(*args):
        sent.append(1)
        raise OSError("synthetic lost response")

    with jev.live_client("synthetic", operation="semantic_bench", root=str(home), post_fn=lost) as client:
        with pytest.raises(jev.JevError, match="transport") as raised:
            _evaluate(client)
    assert raised.value.retryable is True
    assert len(sent) == CLOUD_MAX_ATTEMPTS and _used(home) == CLOUD_MAX_ATTEMPTS


def test_models_get_consumes_same_shared_reservation(home, monkeypatch):
    with jev.live_client("synthetic", operation="wire_smoke", root=str(home)) as client:
        def request(*a, reservation_day=None, **k):
            assert reservation_day is not None
            return 200, {}, json.dumps({"data": [{"id": jev.JEV_MODEL}]}).encode()
        monkeypatch.setattr(client._client, "request", request)
        assert client.models() == [jev.JEV_MODEL]
    assert _used(home) == 1


def test_scheduled_and_manual_reservations_do_not_double_count(home):
    with closing(Ledger(str(home / "data" / "ledger.db"))) as db:
        from extract_testkit import _message
        db.save_messages([_message(1, body="synthetic scheduled source")], project_id=1)
        db.job_add("semantic", 1, 1, payload={"generation": "synthetic",
                   inference_version.VERSION_KEY: inference_version.CURRENT_VERSION})
        token = runtime.JobToken.from_row(db.db.execute("SELECT * FROM fetch_jobs WHERE kind='semantic'").fetchone())
        assert runtime.job_matches(db, token)
        runtime.usage_reserver(db, token, kind="semantic_usage", model=jev.JEV_MODEL,
                              project_id=1, message_id=1, config_path=home / "config.json")({}, 1)
        assert jev_usage_today(db) == 1
    with jev.live_client("synthetic", operation="semantic_detect", root=str(home), post_fn=_answer) as client:
        _evaluate(client)
    assert _used(home) == 2


@pytest.mark.parametrize("contents", ['{"semantic":{"daily_request_budget":null}}', '{broken',
                                       '{"semantic":{"daily_request_budget":true}}'])
def test_invalid_budget_configuration_never_sends_or_resets_count(home, contents):
    (home / "config.json").write_text(contents)
    with pytest.raises(jev.JevError, match="budget_exceeded"):
        with jev.live_client("synthetic", operation="jev_value", root=str(home), post_fn=_answer):
            pytest.fail("invalid config must not enter live scope")
    assert _used(home) == 0


def test_bench_live_entry_uses_budget_context_and_offline_entry_does_not(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    import semantic_bench as bench
    case = bench._synthetic_cases()[0]
    corpus, output = tmp_path / "cases.json", tmp_path / "out.json"
    corpus.write_text(json.dumps({"corpus_version": 1, "source": "fully_synthetic", "cases": [case]}))
    events = []

    @contextmanager
    def live(key, **kwargs):
        events.append(("enter", key, kwargs["operation"]))
        yield object()
        events.append("exit")

    monkeypatch.setattr(jev, "api_key", lambda: "synthetic")
    monkeypatch.setattr(jev, "live_client", live)
    monkeypatch.setattr(bench, "_run_case", lambda *a, **k: {"case_id": case["case_id"], "findings": [], "n_claims": 0})
    args = SimpleNamespace(corpus=corpus, out=str(output), tag="synthetic", jev=True, job_budget=1)
    assert bench.cmd_run(args) == 0
    assert events == [("enter", "synthetic", "semantic_bench"), "exit"]
    monkeypatch.setattr(jev, "api_key", lambda: pytest.fail("offline run must not read key"))
    monkeypatch.setattr(jev, "live_client", lambda *a, **k: pytest.fail("offline run must not reserve"))
    args.jev = False
    assert bench.cmd_run(args) == 0


def test_shadow_cli_live_entry_uses_shared_budget_context(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    import importlib.util
    from pathlib import Path
    import sys
    script = Path(__file__).resolve().parents[2] / "scripts/evaluation/semantic_shadow_e2e.py"
    spec = importlib.util.spec_from_file_location("synthetic_shadow_driver", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    import semantic_evaluation
    cases, output = tmp_path / "cases.json", tmp_path / "out.json"
    asset = script.parents[2] / "evaluation/semantic_completeness_cases.json"
    bundled = json.loads(asset.read_text(encoding="utf-8"))["cases"][:1]
    cases.write_text(json.dumps({"source": "synthetic", "cases": bundled}, ensure_ascii=False))
    calls = []

    @contextmanager
    def live(key, **kwargs):
        calls.append(kwargs["operation"])
        yield "synthetic-client"

    def run(cases, model, client, **kwargs):
        assert client == "synthetic-client"
        return {"cases": 1, "complete": 0}

    monkeypatch.setattr(jev, "api_key", lambda: "synthetic")
    monkeypatch.setattr(jev, "live_client", live)
    monkeypatch.setitem(sys.modules, "semantic_evaluation", SimpleNamespace(
        bundled_synthetic_cases=semantic_evaluation.bundled_synthetic_cases))
    monkeypatch.setitem(sys.modules, "semantic_evaluation_shadow", SimpleNamespace(run_shadow_e2e=run))
    monkeypatch.setattr(sys, "argv", ["shadow", "--cases", str(cases), "--out", str(output), "--jev"])
    assert module.main() == 0
    assert calls == ["semantic_shadow_e2e"]


def test_live_scope_has_no_writer_or_run_lock_during_http(home, monkeypatch):
    import os
    import writer_lock
    from ledger import Ledger as LedgerType
    opened = []
    def open_ledger(path):
        ledger = LedgerType(path)
        opened.append(ledger)
        return ledger
    monkeypatch.setattr("ledger.Ledger", open_ledger)
    def transport_unlocked():
        fd = writer_lock.acquire_run_lock(str(home / "data" / "run.lock"))
        assert fd is not None
        os.close(fd)
        for ledger in opened:
            import sqlite3
            with pytest.raises(sqlite3.ProgrammingError):
                ledger.db.execute("SELECT 1")
    def post(body, timeout):
        transport_unlocked()
        return _answer(body, timeout)
    with jev.live_client("synthetic", operation="wire_smoke", root=str(home), post_fn=post) as client:
        assert not opened
        _evaluate(client)
        def get(*args, reservation_day=None, **kwargs):
            assert reservation_day is not None
            transport_unlocked()
            return 200, {}, json.dumps({"data": [{"id": jev.JEV_MODEL}]}).encode()
        monkeypatch.setattr(client._client, "request", get)
        assert client.models() == [jev.JEV_MODEL]
    assert len(opened) == 2 and _used(home) == 2


@pytest.mark.parametrize("blocked", ["lock", "update", "code", "restore"])
def test_blocked_live_reservation_opens_no_ledger_and_sends_nothing(home, monkeypatch, blocked):
    import os
    import notify_spool
    import writer_lock
    stamp = [123]
    monkeypatch.setattr(writer_lock, "code_stamp", lambda: stamp[0])
    monkeypatch.setattr(jev, "LIVE_LOCK_WAIT_S", 0.05)
    fd = writer_lock.acquire_run_lock(str(home / "data" / "run.lock")) if blocked == "lock" else None
    try:
        with jev.live_client("synthetic", operation="jev_value", root=str(home),
                             post_fn=lambda *a: pytest.fail("blocked attempt sent HTTP")) as client:
            monkeypatch.setattr("ledger.Ledger", lambda *a, **kw: pytest.fail("writer opened before safety guard"))
            if blocked == "update":
                (home / "data" / "update_in_progress.marker").write_text("synthetic")
            elif blocked == "code":
                stamp[0] += 1
            elif blocked == "restore":
                notify_spool.mark_restored(str(home / "data"), by="mcs_update")
            with pytest.raises(jev.JevError, match="budget_exceeded") as error:
                _evaluate(client)
            expected = {"lock": "usage_lock_busy", "restore": "usage_restore_in_progress"}
            assert error.value.detail == expected.get(blocked, "usage_code_changed")
    finally:
        if fd is not None:
            os.close(fd)
    assert _used(home) == 0


def _hold_lock_until_first_poll(home, monkeypatch, on_poll):
    import os
    import writer_lock
    fd = [writer_lock.acquire_run_lock(str(home / "data" / "run.lock"))]
    def poll(seconds):
        if fd[0] is not None:
            on_poll()
            os.close(fd[0])
            fd[0] = None
    monkeypatch.setattr(writer_lock.time, "sleep", poll)
    return fd


def test_live_reservation_waits_for_a_background_writer_to_release(home, monkeypatch):
    fd = _hold_lock_until_first_poll(home, monkeypatch, lambda: None)
    with jev.live_client("synthetic", operation="jev_value", root=str(home), post_fn=_answer) as client:
        _evaluate(client)
    assert fd[0] is None and _used(home) == 1


@pytest.mark.parametrize("change", ["update", "code"])
def test_update_or_code_change_during_lock_wait_is_code_changed(home, monkeypatch, change):
    import writer_lock
    stamp = [123]
    monkeypatch.setattr(writer_lock, "code_stamp", lambda: stamp[0])
    def on_poll():
        if change == "update":
            (home / "data" / "update_in_progress.marker").write_text("synthetic")
        else:
            stamp[0] += 1
    with jev.live_client("synthetic", operation="jev_value", root=str(home),
                         post_fn=lambda *a: pytest.fail("changed code must not send")) as client:
        fd = _hold_lock_until_first_poll(home, monkeypatch, on_poll)
        monkeypatch.setattr("ledger.Ledger", lambda *a, **kw: pytest.fail("writer opened after code change"))
        with pytest.raises(jev.JevError, match="budget_exceeded") as error:
            _evaluate(client)
    assert fd[0] is None and error.value.detail == "usage_code_changed"


def test_sqlite_busy_ledger_is_a_retryable_reservation_refusal(home, monkeypatch):
    import os
    import sqlite3
    import writer_lock
    def busy(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")
    with jev.live_client("synthetic", operation="jev_value", root=str(home),
                         post_fn=lambda *a: pytest.fail("busy ledger must not send")) as client:
        monkeypatch.setattr("ledger.Ledger", busy)
        with pytest.raises(jev.JevError, match="budget_exceeded") as error:
            _evaluate(client)
    assert error.value.detail == "usage_ledger_busy" and error.value.retryable
    fd = writer_lock.acquire_run_lock(str(home / "data" / "run.lock"))
    assert fd is not None
    os.close(fd)


def test_restore_hold_while_reserving_keeps_reservation_without_http(home, monkeypatch):
    import notify_spool
    original = runtime.manual_usage_reserver
    def factory(*args, **kwargs):
        reserve = original(*args, **kwargs)
        def held(body, timeout):
            reserved = reserve(body, timeout)
            notify_spool.mark_restored(str(home / "data"), by="mcs_update")
            return reserved
        return held
    monkeypatch.setattr(runtime, "manual_usage_reserver", factory)
    with jev.live_client("synthetic", operation="jev_value", root=str(home),
                         post_fn=lambda *a: pytest.fail("restore hold must stop reserved HTTP")) as client:
        with pytest.raises(jev.JevError, match="budget_exceeded") as error:
            _evaluate(client)
        assert error.value.detail == "usage_restore_in_progress"
    assert _used(home) == 1


@pytest.mark.parametrize("failure", ["constructor", "reservation"])
def test_live_reservation_exception_always_releases_run_lock(home, monkeypatch, failure):
    import os
    import writer_lock
    def fail(*args, **kwargs):
        raise ValueError("synthetic_" + failure)
    if failure == "constructor":
        monkeypatch.setattr("ledger.Ledger", fail)
    else:
        monkeypatch.setattr(runtime, "manual_usage_reserver", fail)
    with jev.live_client("synthetic", operation="jev_value", root=str(home),
                         post_fn=lambda *a: pytest.fail("failed reservation sent HTTP")) as client:
        with pytest.raises(ValueError, match="synthetic_" + failure):
            _evaluate(client)
    fd = writer_lock.acquire_run_lock(str(home / "data" / "run.lock"))
    assert fd is not None
    os.close(fd)
    assert _used(home) == 0


def test_lowered_budget_is_read_before_each_request_in_same_live_scope(home):
    sent = []
    with jev.live_client("synthetic", operation="jev_value", root=str(home),
                         post_fn=lambda *args: sent.append(1) or _answer(*args)) as client:
        _evaluate(client)
        (home / "config.json").write_text(json.dumps({"semantic": {"daily_request_budget": 0}}))
        with pytest.raises(jev.JevError, match="budget_exceeded"):
            _evaluate(client)
    assert sent == [1] and _used(home) == 1


def test_update_between_retries_preserves_first_reservation(home):
    # Only a provably unsent attempt is retried; a lost response is never resent
    # (test_lost_response_is_not_resent_and_keeps_its_reservation).
    sent = []
    def failed_post(*args):
        sent.append(1)
        (home / "data" / "update_in_progress.marker").write_text("synthetic")
        raise ConnectionRefusedError("synthetic_refused_before_dispatch")
    with jev.live_client("synthetic", operation="semantic_bench", root=str(home), post_fn=failed_post) as client:
        with pytest.raises(jev.JevError, match="budget_exceeded") as error:
            _evaluate(client)
        assert error.value.detail == "usage_code_changed"
    assert sent == [1] and _used(home) == 1



def test_budget_lowered_while_reserving_keeps_reservation_without_http(home, monkeypatch):
    original = runtime.manual_usage_reserver
    def factory(*args, **kwargs):
        reserve = original(*args, **kwargs)
        def lowered(body, timeout):
            reserved = reserve(body, timeout)
            (home / "config.json").write_text(json.dumps({"semantic": {"daily_request_budget": 0}}))
            return reserved
        return lowered
    monkeypatch.setattr(runtime, "manual_usage_reserver", factory)
    with jev.live_client("synthetic", operation="jev_value", root=str(home),
                         post_fn=lambda *a: pytest.fail("lower cap must stop reserved HTTP")) as client:
        with pytest.raises(jev.JevError, match="budget_exceeded") as error:
            _evaluate(client)
        assert error.value.detail == "semantic_daily_budget_changed"
    assert _used(home) == 1


def _synthetic_split_budget(root, budget):
    import hashlib
    import provider_settings

    data = root / 'data'
    data.mkdir(mode=0o700, exist_ok=True)
    directory = data / 'provider_settings'
    directory.mkdir(mode=0o700)
    common = {'mcs_login_id': 'synthetic-login', 'notify_target': 'synthetic-target',
              'semantic': {'mode': 'off'}, 'cloud_llm': {'mode': 'off', 'project_ids': []}}
    providers = {'anthropic': {}, 'openai': {}, 'jev': {'daily_request_budget': budget}}
    def write(path, value):
        raw = json.dumps(value, ensure_ascii=False).encode('utf-8')
        path.write_bytes(raw)
        path.chmod(0o600)
        return hashlib.sha256(raw).hexdigest()
    write(root / 'config.json', common)
    hashes = {name: write(directory / (name + '.json'), providers[name])
              for name in provider_settings.PROVIDERS}
    write(data / '.provider-settings-authority.json', {
        'version': 2, 'state': 'committed', 'files': hashes,
        'common_policy_sha256': provider_settings.common_policy_digest(common),
    })


@pytest.mark.parametrize('damage', ['missing_config', 'pending', 'pending_missing', 'provider', 'authority'])
def test_manual_jev_split_missing_pending_or_corrupt_never_sends(home, monkeypatch, damage):
    import cloud_policy

    _synthetic_split_budget(home, 2)
    monkeypatch.setattr(cloud_policy, 'provider_key', lambda *_args, **_kwargs: None)
    config, data = home / 'config.json', home / 'data'
    if damage in ('missing_config', 'pending_missing'):
        config.unlink()
    if damage in ('pending', 'pending_missing'):
        pending = data / '.provider-settings-pending.json'
        pending.write_text('{}')
        pending.chmod(0o600)
    elif damage == 'provider':
        (data / 'provider_settings' / 'jev.json').write_text('{broken')
    elif damage == 'authority':
        (data / '.provider-settings-authority.json').write_text('{}')
    with pytest.raises(jev.JevError, match='budget_exceeded'):
        with jev.live_client('synthetic', operation='jev_value', root=str(home),
                             post_fn=lambda *_args: pytest.fail('unverified split sent HTTP')):
            pytest.fail('unverified split entered live scope')
    assert _used(home) == 0


def test_split_read_failure_does_not_fall_back_if_marker_disappears(home, monkeypatch):
    import provider_settings

    calls = []
    def active(_path):
        calls.append(True)
        return len(calls) == 1
    def pending(*_args, **_kwargs):
        raise ValueError('provider_settings_pending')
    monkeypatch.setattr(mcs_util, '_provider_config_active', active)
    monkeypatch.setattr(provider_settings, 'read', pending)
    with pytest.raises(jev.JevError, match='budget_exceeded') as error:
        with jev.live_client('synthetic', operation='jev_value', root=str(home),
                             post_fn=lambda *_args: pytest.fail('failed split read sent HTTP')):
            pytest.fail('failed split read entered live scope')
    assert error.value.detail == 'semantic_daily_budget_invalid'
    assert calls and _used(home) == 0


def test_manual_jev_reads_separate_root_split_budget(home, tmp_path, monkeypatch):
    import cloud_policy

    other = tmp_path / 'other-install'
    other.mkdir(mode=0o700)
    _synthetic_split_budget(other, 0)
    Ledger(str(other / 'data' / 'ledger.db')).close()
    monkeypatch.setattr(cloud_policy, 'provider_key', lambda *_args, **_kwargs: None)
    assert jev._live_request_budget(other) == 0
    with jev.live_client('synthetic', operation='jev_value', root=str(other),
                         post_fn=lambda *_args: pytest.fail('zero budget sent HTTP')) as client:
        with pytest.raises(jev.JevError, match='budget_exceeded'):
            _evaluate(client)
    assert _used(other) == 0 and _used(home) == 0


def test_manual_jev_split_budget_lowered_during_reservation_blocks_post(home, monkeypatch):
    import cloud_policy
    import provider_settings

    _synthetic_split_budget(home, 2)
    monkeypatch.setattr(cloud_policy, 'provider_key', lambda *_args, **_kwargs: None)
    original = runtime.manual_usage_reserver
    owners = {model: name for name, model in cloud_policy.PROVIDERS.items()}
    def factory(*args, **kwargs):
        reserve = original(*args, **kwargs)
        def lowered(body, timeout):
            reservation = reserve(body, timeout)
            state = provider_settings.read(home, model_owners=owners, jev_model=jev.JEV_MODEL)
            state['providers']['jev']['daily_request_budget'] = 0
            provider_settings.commit(home, state['snapshot'], state['common'], state['providers'],
                                     selected_provider='anthropic', model_owners=owners, jev_model=jev.JEV_MODEL)
            return reservation
        return lowered
    monkeypatch.setattr(runtime, 'manual_usage_reserver', factory)
    with jev.live_client('synthetic', operation='jev_value', root=str(home),
                         post_fn=lambda *_args: pytest.fail('lower cap sent HTTP')) as client:
        with pytest.raises(jev.JevError, match='budget_exceeded') as error:
            _evaluate(client)
        assert error.value.detail == 'semantic_daily_budget_changed'
    assert _used(home) == 1


def test_non_contention_ledger_error_is_not_retryable(home, monkeypatch):
    import sqlite3
    def readonly(*args, **kwargs):
        raise sqlite3.OperationalError("attempt to write a readonly database")
    with jev.live_client("synthetic", operation="jev_value", root=str(home),
                         post_fn=lambda *a: pytest.fail("unusable ledger must not send")) as client:
        monkeypatch.setattr("ledger.Ledger", readonly)
        with pytest.raises(jev.JevError, match="budget_exceeded") as error:
            _evaluate(client)
    assert error.value.detail == "usage_ledger_unavailable" and not error.value.retryable


def test_lock_won_after_the_request_time_never_records_usage(home, monkeypatch):
    import writer_lock
    holder = writer_lock.acquire_run_lock(str(home / "data" / "run.lock"))
    real_wait = writer_lock.wait_run_lock
    def late_wait(path, **kwargs):
        import os
        os.close(holder)
        fd = real_wait(path, **kwargs)
        monkeypatch.setattr(jev.time, "monotonic", lambda: float("inf"))   # the scheduler woke it late
        return fd
    monkeypatch.setattr(writer_lock, "wait_run_lock", late_wait)
    with jev.live_client("synthetic", operation="jev_value", root=str(home),
                         post_fn=lambda *a: pytest.fail("late lock must not send")) as client:
        monkeypatch.setattr("ledger.Ledger", lambda *a, **kw: pytest.fail("usage recorded after the wait budget"))
        with pytest.raises(jev.JevError, match="budget_exceeded") as error:
            _evaluate(client)
    assert error.value.detail == "usage_lock_busy" and _used(home) == 0
    fd = writer_lock.acquire_run_lock(str(home / "data" / "run.lock"))
    assert fd is not None
    import os
    os.close(fd)

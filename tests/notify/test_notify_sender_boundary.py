"""The CLI wire owner has no callback to outbox state or live connection."""
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import notify_sender


def test_sender_import_and_target_need_no_flush_owner(tmp_path):
    repo = Path(__file__).resolve().parents[2]
    code = """
import importlib.abc
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / 'mcs'))
import _mcs_path
class Refuse(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {'notify_flush', 'ledger', 'notify_cards'}:
            raise AssertionError('sender called back to state owner')
sys.meta_path.insert(0, Refuse())
import notify_sender
assert notify_sender.target({'notify_target': 'slack:SYNTHETIC'}, 'new_messages') == 'slack:SYNTHETIC'
assert notify_sender.target({'notify_system_target': 'slack:SYSTEM'}, 'new_messages') is None
assert notify_sender.target({'notify_system_target': 'slack:SYSTEM'}, 'run_failed') == 'slack:SYSTEM'
"""
    result = subprocess.run([sys.executable, '-I', '-c', code, str(repo)],
                            cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('direct,code,error', [
    (True, 75, notify_sender.SendFailed),
    (False, 75, notify_sender.SendUncertain),
    (True, 2, notify_sender.SendUsage),
    (False, 1, notify_sender.SendUncertain),
])
def test_sender_exit_classification_preserves_negative_proof(monkeypatch, direct, code, error):
    argv = ['synthetic-python', '/synthetic/mcs_standalone/__main__.py'] if direct else ['hermes', 'send']
    seen = []

    def fake(args, **kwargs):
        seen.append((args, kwargs))
        return SimpleNamespace(returncode=code, stdout='', stderr='synthetic_fixed_code')

    monkeypatch.setattr(notify_sender.subprocess, 'run', fake)
    with pytest.raises(error):
        notify_sender.send(argv, 'synthetic')
    assert len(seen) == 1 and seen[0][0] == argv
    assert seen[0][1]['timeout'] == 180


@pytest.mark.parametrize("payload,code", [
    ({"error": "Platform 'slack' is not configured. Looked in: synthetic"}, "hermes_platform_not_configured"),
    ({"error": "Could not resolve 'synthetic' on slack. Run `hermes send --list` to see available targets."},
     "hermes_target_unresolved"),
    ({"error": "Slack send failed: SLACK_BOT_TOKEN not configured", "retryable": True},
     "slack_bot_token_not_configured"),
    ({"error": "Slack send failed: synthetic transport", "retryable": True}, "slack_transport_not_sent"),
    ({"error": "Send failed: name '_run_async' is not defined"}, "hermes_async_runner_missing"),
])
def test_hermes_json_pre_delivery_errors_are_safe_to_retry(monkeypatch, payload, code):
    import json
    monkeypatch.setattr(notify_sender.subprocess, 'run', lambda *args, **kwargs:
                        SimpleNamespace(returncode=1, stdout=json.dumps(payload), stderr=''))
    with pytest.raises(notify_sender.SendFailed) as caught:
        notify_sender.send(['hermes', 'send'], 'synthetic')
    assert caught.value.code == code


@pytest.mark.parametrize("payload,code", [
    ({"error": "Slack API error: channel_not_found"}, "slack_api_channel_not_found"),
    ({"error": "Slack send failed: synthetic transport"}, "slack_send_failed"),
    ({"error": "Adapter send failed: synthetic"}, "adapter_send_failed"),
    ({"error": "Plugin standalone send failed: synthetic"}, "plugin_standalone_send_failed"),
    ({"error": "synthetic unknown shape"}, "hermes_send_error"),
    (None, "hermes_exit_1"),
])
def test_hermes_json_delivery_errors_remain_uncertain_but_coded(monkeypatch, payload, code):
    import json
    stdout = 'not-json' if payload is None else json.dumps(payload)
    monkeypatch.setattr(notify_sender.subprocess, 'run', lambda *args, **kwargs:
                        SimpleNamespace(returncode=1, stdout=stdout, stderr=''))
    with pytest.raises(notify_sender.SendUncertain) as caught:
        notify_sender.send(['hermes', 'send'], 'synthetic')
    assert caught.value.code == code


def test_unknown_json_option_retries_once_without_json(monkeypatch):
    calls=[]
    def child(argv, **kwargs):
        calls.append(argv)
        if '--json' in argv:
            return SimpleNamespace(returncode=2, stdout='', stderr='usage: x\nerror: unrecognized arguments: --json')
        return SimpleNamespace(returncode=0, stdout='{"success":true}', stderr='')
    monkeypatch.setattr(notify_sender.subprocess,'run',child)
    notify_sender.send(['hermes','send','--json'],'synthetic')
    assert len(calls)==2 and '--json' not in calls[1]


def test_unknown_json_retry_budget_stays_deferral(monkeypatch):
    calls = []
    clock = [100.0]
    monkeypatch.setattr(notify_sender.time, "monotonic", lambda: clock[0])

    def child(argv, **kwargs):
        calls.append(argv)
        clock[0] = 100.2
        return SimpleNamespace(returncode=2, stdout='', stderr='usage: x\nerror: unrecognized arguments: --json')

    monkeypatch.setattr(notify_sender.subprocess, 'run', child)
    with pytest.raises(notify_sender.SendBudget):
        notify_sender.send(['hermes', 'send', '--json'], 'synthetic', deadline=130)
    assert len(calls) == 1


def test_other_usage_errors_do_not_retry(monkeypatch):
    calls=[]
    def child(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=2, stdout='', stderr='usage: x\nerror: synthetic bad argument')
    monkeypatch.setattr(notify_sender.subprocess,'run',child)
    with pytest.raises(notify_sender.SendUsage):
        notify_sender.send(['hermes','send','--json'],'synthetic')
    assert len(calls)==1


def test_delivery_markers_block_pre_send_reclassification(monkeypatch):
    import json
    payload={'success':True,'error':"Send failed: name '_run_async' is not defined"}
    monkeypatch.setattr(notify_sender.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=1,stdout=json.dumps(payload),stderr=''))
    with pytest.raises(notify_sender.SendUncertain) as caught:
        notify_sender.send(['hermes','send'],'synthetic')
    assert caught.value.code=='hermes_send_error'


def test_nonexact_internal_error_is_not_pre_send(monkeypatch):
    import json
    payload={'error':"Send failed: name '_run_async' is not defined elsewhere"}
    monkeypatch.setattr(notify_sender.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=1,stdout=json.dumps(payload),stderr=''))
    with pytest.raises(notify_sender.SendUncertain):
        notify_sender.send(['hermes','send'],'synthetic')


def test_negative_returncode_is_named_by_signal(monkeypatch):
    monkeypatch.setattr(notify_sender.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=-15,stdout='',stderr=''))
    with pytest.raises(notify_sender.SendUncertain) as caught:
        notify_sender.send(['hermes','send'],'synthetic')
    assert caught.value.code=='hermes_sig_15'

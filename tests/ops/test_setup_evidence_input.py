"""Canonical promotion consumes only a complete regular evidence file."""
import mcs_util
import service_launchd
import setup_config_snapshot
import json
import os
from types import SimpleNamespace

import pytest

import mcs_setup
import setup_fact_source
from ops_testkit import bounded_python


@pytest.mark.parametrize("kind", ["oversized", "fifo", "symlink"])
def test_invalid_evidence_never_reaches_gate_or_config_write(tmp_path, monkeypatch, capsys, kind):
    evidence = tmp_path / "gate.json"
    # fact-source refuses a missing config.json before it reads the evidence,
    # so the evidence reader is only reached with an existing config.
    (tmp_path / "config.json").write_text('{"mcs_login_id": "synthetic"}')
    raw = json.dumps({"schema_version": 1, "gate": {"pass": True,
                     "g6_eligible": True, "reasons": []},
                      "label_provenance": {"human": 1}}).encode()
    if kind == "oversized":
        monkeypatch.setattr(setup_fact_source, "EVALUATION_INPUT_BYTES", len(raw))
        evidence.write_bytes(raw + b" ")
    elif kind == "fifo":
        os.mkfifo(evidence)
        result = bounded_python(tmp_path, """
from types import SimpleNamespace
import mcs_setup
import mcs_util
import service_launchd
import setup_config_snapshot
import setup_fact_source
mcs_setup.CONF_PATH = sys.argv[2]
setup_config_snapshot.CONF_PATH = sys.argv[2]
mcs_setup._guard_config = lambda yes: True
mcs_util.load_config = lambda: {}
def forbidden(*args, **kwargs):
    raise SystemExit('unsafe evidence reached promotion or write')
setup_fact_source._shipped_g6_criteria = forbidden
service_launchd.write_service_file = forbidden
assert mcs_setup.cmd_fact_source(SimpleNamespace(
    fact_source='canonical', gate_evidence=sys.argv[1])) == 1
""", evidence, tmp_path / "config.json")
        assert "評価証拠を読み取れません" in result.stdout
        return
    else:
        target = tmp_path / "target.json"
        target.write_bytes(raw)
        evidence.symlink_to(target)
    monkeypatch.setattr(mcs_setup, "CONF_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(setup_config_snapshot, "CONF_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(mcs_setup, "_guard_config", lambda yes: True)
    monkeypatch.setattr(mcs_util, 'load_config', lambda: {})

    def forbidden(*args, **kwargs):
        pytest.fail("unsafe evidence reached promotion or write")

    monkeypatch.setattr(setup_fact_source, "_shipped_g6_criteria", forbidden)
    monkeypatch.setattr(service_launchd, 'write_service_file', forbidden)
    assert mcs_setup.cmd_fact_source(SimpleNamespace(
        fact_source="canonical", gate_evidence=str(evidence))) == 1
    # The reader refuses the file before any gate or write is reached.
    assert "評価証拠を読み取れません" in capsys.readouterr().out

"""Jev value evaluation dispatches only checked-in synthetic cases."""
import mcs_util
from contextlib import nullcontext
from copy import deepcopy
import json
import os
from pathlib import Path

import pytest

import mcs_setup
import setup_fact_source
import semantic_evaluation
import semantic_jev
from ops_testkit import bounded_python


def _case(name="extract_cases.json"):
    asset = Path(mcs_setup.__file__).resolve().parents[2] / "evaluation" / name
    return deepcopy(json.loads(asset.read_text())["cases"][0])


def _isolate(monkeypatch):
    calls = []
    monkeypatch.setattr(mcs_util, 'load_config', lambda: calls.append("config") or {})
    monkeypatch.setattr(semantic_jev, "api_key", lambda root=None: calls.append("credentials") or "synthetic-key")
    monkeypatch.setattr(semantic_jev, "live_client", lambda *a, **kw: calls.append("client") or nullcontext(object()))
    def evaluate(cases, llm_fn, client, **kw):
        calls.append(("evaluate", cases, kw))
        return {"cases": len(cases), "evaluated": True,
                "audit": {"deterministic_findings": 0, "jev_incremental_findings": 0}}
    monkeypatch.setattr(semantic_evaluation, "evaluate_jev_incremental", evaluate)
    return calls


@pytest.mark.parametrize("alteration", ["unknown", "body", "expect", "duplicate", "id-type"])
def test_unbound_cases_are_refused_before_credentials_or_dispatch(tmp_path, monkeypatch, alteration):
    case = _case()
    if alteration == "unknown":
        case["id"] = "synthetic-unbound-case"
    elif alteration == "body":
        case["body"] = "完全合成の改変本文"
    elif alteration == "expect":
        case["expect"] = {"facts": [{"statement": "完全合成の改変期待値"}]}
    elif alteration == "id-type":
        case["id"] = []
    cases = [case, deepcopy(case)] if alteration == "duplicate" else [case]
    source, out = tmp_path / "cases.json", tmp_path / "report.json"
    source.write_text(json.dumps({"source": "fully_synthetic", "cases": cases}))
    calls = _isolate(monkeypatch)
    assert mcs_setup.main(["jev-value", "--cases", str(source), "--out", str(out)]) == 1
    assert calls == [] and not out.exists()


@pytest.mark.parametrize("deadline", ["nan", "inf", "-inf", "0", "-1"])
def test_invalid_deadline_is_refused_before_dispatch(tmp_path, monkeypatch, deadline):
    source, out = tmp_path / "cases.json", tmp_path / "report.json"
    source.write_text(json.dumps({"cases": [_case()]}))
    calls = _isolate(monkeypatch)
    assert mcs_setup.main(["jev-value", "--cases", str(source), "--out", str(out),
                           "--deadline=" + deadline]) == 1
    assert calls == [] and not out.exists()


@pytest.mark.parametrize("contents", [b"[" * 10000 + b"]" * 10000, b'{"cases":["\xff"]}'],
                         ids=["deep-json", "invalid-utf8"])
def test_unreadable_json_is_a_clean_refusal(tmp_path, monkeypatch, contents):
    source, out = tmp_path / "cases.json", tmp_path / "report.json"
    source.write_bytes(contents)
    calls = _isolate(monkeypatch)
    assert mcs_setup.main(["jev-value", "--cases", str(source), "--out", str(out)]) == 1
    assert calls == [] and not out.exists()


@pytest.mark.parametrize("asset", ["extract_cases.json", "extract_cases_labs.json",
                                  "semantic_completeness_cases.json"])
def test_copied_synthetic_subset_preserves_evaluation_and_report(tmp_path, monkeypatch, asset):
    source, out = tmp_path / "cases.json", tmp_path / "report.json"
    cases = [_case(asset)]
    source.write_text(json.dumps({"cases": cases}))
    calls = _isolate(monkeypatch)
    assert mcs_setup.main(["jev-value", "--cases", str(source), "--out", str(out)]) == 0
    assert calls == ["credentials", "client", ("evaluate", cases, {"deadline_s": 120.0})]
    assert json.loads(out.read_text())["label_provenance"] == {"human": 0, "synthetic": 1}


def test_missing_synthetic_asset_refuses_before_credentials(tmp_path, monkeypatch):
    source, out = tmp_path / "cases.json", tmp_path / "report.json"
    source.write_text(json.dumps({"cases": [_case()]}))
    calls = _isolate(monkeypatch)
    def missing(*args, **kwargs):
        raise OSError("synthetic-asset-missing")
    monkeypatch.setattr(Path, "read_text", missing)
    assert mcs_setup.main(["jev-value", "--cases", str(source), "--out", str(out)]) == 1
    assert calls == [] and not out.exists()


def test_valid_json_prefix_of_oversized_cases_is_not_evaluated(tmp_path, monkeypatch):
    source, out = tmp_path / "cases.json", tmp_path / "report.json"
    raw = json.dumps({"cases": [_case()]}).encode()
    source.write_bytes(raw + b" " * (8 * 1024 * 1024 + 1 - len(raw)))
    calls = _isolate(monkeypatch)
    assert mcs_setup.main(["jev-value", "--cases", str(source), "--out", str(out)]) == 1
    assert calls == [] and not out.exists()


@pytest.mark.parametrize("kind", ["fifo", "symlink"])
def test_nonregular_cases_are_refused_before_credentials(tmp_path, monkeypatch, kind):
    source, out = tmp_path / "cases.json", tmp_path / "report.json"
    if kind == "fifo":
        os.mkfifo(source)
        bounded_python(tmp_path, """
from pathlib import Path
import mcs_setup
import mcs_util
def forbidden(*args, **kwargs):
    raise AssertionError('unsafe cases reached config or credentials')
mcs_util.load_config = forbidden
mcs_setup.env_value = forbidden
assert mcs_setup.main(['jev-value', '--cases', sys.argv[1], '--out', sys.argv[2]]) == 1
assert not Path(sys.argv[2]).exists()
""", source, out)
        return
    else:
        target = tmp_path / "target.json"
        target.write_text(json.dumps({"cases": [_case()]}))
        source.symlink_to(target)
    calls = _isolate(monkeypatch)
    assert mcs_setup.main(["jev-value", "--cases", str(source), "--out", str(out)]) == 1
    assert calls == [] and not out.exists()


def test_evaluation_input_rejects_growth_after_stat(monkeypatch):
    monkeypatch.setattr(setup_fact_source, "EVALUATION_INPUT_BYTES", 64)
    monkeypatch.setattr(setup_fact_source, "read_regular_nofollow", lambda *a: b" " * 65)
    with pytest.raises(ValueError, match="evaluation_input_too_large"):
        setup_fact_source._evaluation_input("synthetic-path")

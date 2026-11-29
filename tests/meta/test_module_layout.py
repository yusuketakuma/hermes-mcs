"""Fresh imports use this checkout and retain clinical behavior in either import order."""
import ast
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODULES = {
    'anthropic_client': 'llm/providers/anthropic_client.py',
    'openai_client': 'llm/providers/openai_client.py',
    'cloud_client': 'llm/transport/cloud_client.py',
    'local_llm': 'llm/transport/local_llm.py',
    'llm_retry': 'llm/transport/llm_retry.py',
    'llm_admission': 'llm/admission/llm_admission.py',
    'llm_availability': 'llm/admission/llm_availability.py',
    'cloud_send_admission': 'llm/admission/cloud_send_admission.py',
    'extract': 'extract/rules/extract.py',
    'extract_llm': 'extract/llm/extract_llm.py',
    'clinical_values': 'extract/clinical/clinical_values.py',
    'clinical_chunking': 'extract/clinical/clinical_chunking.py',
    'semantic_quantities': 'extract/clinical/semantic_quantities.py',
    'patient_context': 'patients/patient_context.py',
    'patient_context_refresh': 'patients/patient_context_refresh.py',
    'patient_context_projection': 'patients/patient_context_projection.py',
    'patient_context_selection': 'patients/patient_context_selection.py',
    'extraction_context': 'extract/llm/extraction_context.py',
    'semantic_publication': 'semantic/semantic_publication.py',
    'semantic_conversion': 'semantic/semantic_conversion.py',
    'rollup': 'patients/rollup.py',
    'drug_map': 'medications/drug_map.py',
    'drug_alias': 'medications/drug_alias.py',
    'c1_contract': 'export/c1_contract.py',
    'c1_receiver': 'export/c1_receiver.py',
    'snapshot_evidence': 'core/snapshot_evidence.py',
    'semantic_snapshot_contract': 'semantic/eval/semantic_snapshot_contract.py',
    'mcs_signals': 'signals/mcs_signals.py',
    'present_slack': 'notify/presentation/present_slack.py',
    'present_discord': 'notify/presentation/present_discord.py',
    'present_lineworks': 'notify/presentation/present_lineworks.py',
}


def test_extracted_shared_contracts_do_not_reintroduce_module_cycles():
    pairs = {
        ROOT / 'mcs/ops/diagnostics/attachment_audit.py': 'mcs_repair',
        ROOT / 'mcs/semantic/eval/semantic_snapshot_blind.py': 'semantic_snapshot',
    }
    for path, forbidden in pairs.items():
        tree = ast.parse(path.read_text())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split('.')[0])
        assert forbidden not in imported


def test_queue_module_does_not_own_generic_validation_primitives():
    generic = {'canonical', 'payload_hash', 'positive', 'valid_text', 'valid_uuid'}
    offenders = []
    source_roots = ('mcs', 'adapters', 'hermes_plugin', 'lineworks_adapter',
                    'mcs_standalone', 'integration', 'scripts', 'deployment')
    paths = [path for source_root in source_roots
             for path in (ROOT / source_root).rglob('*.py')]
    queue_only = {
        'ALIAS_RETIRED_KIND', 'ALIAS_RETIRED_LIMIT', 'AliasCommitUnknown',
        'AliasRetirementUnavailable', 'MAX_COMMAND_BYTES', 'QUEUED_REQUEST_RE',
        'STATUSES', 'alias_retired_commands', 'apply_command',
        'apply_local_operation', 'candidates', 'enqueue', 'parse_command',
        'queue_lock', 'read_command', 'read_scheduled_receipt', 'replay_receipt',
        'validate',
    }
    for path in paths:
        tree = ast.parse(path.read_text())
        aliases = {'mcs_requests'}
        queue_objects = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                aliases.update(alias.asname or alias.name for alias in node.names
                               if alias.name == 'mcs_requests')
            elif (isinstance(node, ast.Attribute) and node.attr in queue_only
                    and isinstance(node.value, ast.Name)):
                queue_objects.add(node.value.id)
        owners = aliases | queue_objects
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == 'mcs_requests':
                hit = {alias.name for alias in node.names} & generic
                if hit:
                    offenders.append(f'{path.relative_to(ROOT)}:{node.lineno}: {sorted(hit)}')
            elif (isinstance(node, ast.Attribute) and node.attr in generic
                    and isinstance(node.value, ast.Name) and node.value.id in owners):
                offenders.append(f'{path.relative_to(ROOT)}:{node.lineno}: {node.attr}')
    assert offenders == []


@pytest.mark.parametrize('first', ['extract', 'clinical_values'])
def test_fresh_imports_and_lazy_clinical_calls_use_the_current_layout(tmp_path, first):
    code = f'''
import sys, importlib, json, hashlib
from pathlib import Path
sys.path.insert(0, {str(ROOT / 'mcs')!r})
import _mcs_path
importlib.import_module({first!r})
for name, relative in {MODULES!r}.items():
    module = importlib.import_module(name)
    assert Path(module.__file__).resolve() == Path({str(ROOT / 'mcs')!r}) / relative, name
import extract_llm
for source_label, module_name in {{
    "semantic_v4": "semantic_publication",
    "semantic_v4_cohort": "semantic_conversion",
    "patient_state_context": "extraction_context",
    "patient_context_state": "patient_context_projection",
}}.items():
    module = importlib.import_module(module_name)
    assert extract_llm._LOADED_SOURCE_DIGESTS[source_label] == hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()
    assert module_name not in extract_llm._LOADED_SOURCE_DIGESTS
for name in ("CloudFallback", "CloudBusy", "_CloudProvider", "_current_cloud_settings", "_cloud_settings",
             "_cloud_contract", "_known_cloud_contract", "_cloud_repair_answer_evidence"):
    assert not hasattr(extract_llm, name), name
import clinical_values
assert clinical_values.grounded_vitals('本人P72 家族80', {{'hr':72}}) == {{'hr':72}}
assert clinical_values.patient_current_vitals({{'hr':80}}, '本日ご家族P80') == {{}}
assert clinical_values.patient_current_vitals({{'spo2':2}}, 'SpO2 95% 酸素2L') == {{}}
print(json.dumps({{'ok':True}}))
'''
    result = subprocess.run([sys.executable, '-c', code], cwd=tmp_path,
                            env={**os.environ, 'MCS_ROOT': str(tmp_path / 'data-root')},
                            capture_output=True, text=True, timeout=30, check=True)
    assert json.loads(result.stdout) == {'ok': True}


@pytest.mark.parametrize("isolated", [False, True], ids=["normal", "isolated"])
def test_snapshot_cli_bootstraps_before_extraction_imports_from_other_cwd(tmp_path, isolated):
    args = [sys.executable, "-B", *(["-I"] if isolated else []),
            str(ROOT / "mcs/semantic/eval/semantic_snapshot.py"), "--help"]
    result = subprocess.run(args, cwd=tmp_path,
                            env={**os.environ, "HOME": str(tmp_path / "home"),
                                 "MCS_ROOT": str(tmp_path / "data-root")},
                            capture_output=True, text=True, timeout=30, check=True)
    assert "blind-prepare" in result.stdout and "generate" in result.stdout
    assert "ModuleNotFoundError" not in result.stderr
    assert not (tmp_path / "data-root").exists()

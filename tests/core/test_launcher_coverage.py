"""launcher coverage: 全業務入口がruntime_entry bootstrapを通り、迂回経路がないことを固定する。"""
import ast
import re
from pathlib import Path

import runtime_entry

ROOT = Path(__file__).resolve().parents[2]

# 常駐業務入口。各々がapp importより前にQ SHを取得する(m3-autoupdate-design §3.3)。
_MANAGED = {
    'mcs_standalone/__main__.py': '_runtime_entry.acquire(',
    'lineworks_adapter/__main__.py': '_runtime_entry.acquire()',
    'hermes_plugin/__init__.py': 'runtime_entry.acquire()',
}

# 業務入口の本体だけを持つ __main__.py。入口(lineworks_adapter)がQ SH取得後にimportする。
# 単独では起動しない(起動の分岐を持たない)ので、Qを取らない迂回入口にならない(#858)。
_LIBRARY_MAIN = frozenset({'adapters/lineworks/__main__.py'})

# mcs/ops/*.py の __main__ は操作者CLI(都度起動・非永続)であり業務入口ではない。
# ここに無い __main__.py が増えたら、業務入口かどうかを判定してこの表を更新する。
_NON_BUSINESS_MAIN = frozenset()


def _main_files():
    found = set()
    for path in ROOT.rglob('__main__.py'):
        rel = path.relative_to(ROOT).as_posix()
        parts = rel.split('/')
        # root hidden directories (.git, a checkout-local .venv) and caches hold no repository
        # entry point; a hidden directory inside the tree is still scanned
        if (len(parts) > 1 and parts[0].startswith('.')) or '__pycache__' in parts:
            continue
        found.add(rel)
    return found


def test_every_main_module_is_classified():
    """新しい __main__.py は managed か非業務のどちらかに明示分類される。"""
    unclassified = (_main_files() - set(_MANAGED) - set(_NON_BUSINESS_MAIN)
                    - set(_LIBRARY_MAIN))
    assert not unclassified, f'unclassified __main__.py: {sorted(unclassified)}'


def test_library_main_modules_never_start_on_their_own():
    """本体だけの __main__.py は、直接実行や -m でQなしに業務を始める分岐を持たない。"""
    for rel in _LIBRARY_MAIN:
        tree = ast.parse((ROOT / rel).read_text())
        guards = [node.lineno for node in ast.walk(tree)
                  if isinstance(node, ast.Compare)
                  and isinstance(node.left, ast.Name) and node.left.id == '__name__']
        assert not guards, f'{rel}: __name__ guard at lines {guards}'
        assert '_runtime_entry' not in (ROOT / rel).read_text(), rel


def test_main_scan_excludes_only_root_hidden_directories(tmp_path, monkeypatch):
    monkeypatch.setitem(globals(), 'ROOT', tmp_path)
    for rel in ('.venv/lib/pkg/__main__.py', '.git/hooks/__main__.py', 'new_package/__main__.py',
                'new_package/.venv/__main__.py', 'new_package/__pycache__/__main__.py'):
        path = tmp_path / rel
        path.parent.mkdir(parents=True)
        path.touch()
    assert _main_files() == {'new_package/__main__.py', 'new_package/.venv/__main__.py'}


def test_managed_entries_present():
    # hermes_plugin は plugin 形式で __init__.py が入口(__main__.py ではない)
    missing = {rel for rel in _MANAGED if not (ROOT / rel).is_file()}
    assert not missing, f'managed entrypoint missing: {sorted(missing)}'


def test_managed_entries_acquire_q():
    for rel, marker in _MANAGED.items():
        text = (ROOT / rel).read_text()
        assert marker in text, f'{rel}: {marker} not found'


def test_no_role_flag_bypass():
    """--role/--as等の引数でQ取得を迂回する分岐が入口に存在しない。"""
    for rel in _MANAGED:
        text = (ROOT / rel).read_text()
        for pattern in (r'--role', r'add_argument\(.role', r'argv.*role'):
            assert not re.search(pattern, text), f'{rel}: role bypass pattern {pattern}'


def test_child_spawn_surface_contract():
    """M5/M6 launcherが使う公開面: child_env/pass_fds/pycache_prefix/adopted。"""
    legacy = runtime_entry.RuntimeEntry()
    assert legacy.child_env() == {}
    assert legacy.pass_fds() == ()
    assert legacy.pycache_prefix is None or isinstance(legacy.pycache_prefix, str)
    assert legacy.managed is False and legacy.adopted is False


def test_standalone_workers_inherit_q():
    """mcs_standalone の子process起動が runtime_entry.current() 経由でQを継承する。"""
    text = (ROOT / 'mcs_standalone/runtime.py').read_text()
    assert 'runtime_entry.current()' in text
    assert 'child_env()' in text and 'pass_fds()' in text

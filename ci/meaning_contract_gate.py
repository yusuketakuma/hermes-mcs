"""Fail when the semantic pipeline modules change without a meaning-contract decision.

The candidate fingerprint no longer reads module code bytes (owner-approved #899):
meaning changes invalidate stored candidates only through
``semantic_candidate.MEANING_CONTRACT_VERSION``. Forgetting to bump it would keep
stale results valid, so any pull request touching the fingerprinted pipeline
modules must either bump the constant or record an explicit
``"meaning_contract": "unchanged"`` declaration in a ``changes/*.json`` fragment.
"""
import ast
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CANDIDATE = "mcs/semantic/semantic_candidate.py"


def _git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True,
                          capture_output=True, timeout=60).stdout.decode()


def _module_paths():
    sys.path.insert(0, str(ROOT / "mcs"))
    import _mcs_path  # noqa: F401  (installs the flat import path)
    import semantic_candidate
    import importlib
    from extract_llm_source_contract import _LOADED_SOURCE_PATHS
    out = {CANDIDATE}
    out.update(str(Path(path).resolve().relative_to(ROOT)) for path in _LOADED_SOURCE_PATHS.values())
    for name in semantic_candidate._MODULES:
        module = importlib.import_module(name)
        if module.__file__:
            out.add(str(Path(module.__file__).resolve().relative_to(ROOT)))
    return out


def _version(source):
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "MEANING_CONTRACT_VERSION"
                for target in node.targets):
            value = ast.literal_eval(node.value)
            if type(value) is not int or value < 1:
                raise ValueError("invalid MEANING_CONTRACT_VERSION")
            return value
    return 0  # Before the meaning contract was introduced.


def main(argv):
    base = argv[1] if len(argv) > 1 else None
    if not base:
        print("meaning-contract gate: no merge base given, skipped")
        return 0
    changed = _git("diff", "--name-only", "-z", base, "HEAD").split("\0")
    paths = _module_paths()
    touched = sorted(path for path in changed if path in paths)
    if not touched:
        print("meaning-contract gate: no pipeline module changed")
        return 0
    previous = _version(_git("show", f"{base}:{CANDIDATE}"))
    current = _version(_git("show", f"HEAD:{CANDIDATE}"))
    if not current or current < previous:
        print("::error::meaning-contract gate: missing or decreased contract version")
        return 1
    if current > previous:
        print(f"meaning-contract gate: contract bumped with {len(touched)} module change(s)")
        return 0
    for path in _git("diff", "--name-only", "-z", "--diff-filter=AM", base, "HEAD", "--", "changes").split("\0"):
        if not path.endswith(".json"):
            continue
        try:
            fragment = json.loads(_git("show", f"HEAD:{path}"))
        except json.JSONDecodeError:
            continue
        if isinstance(fragment, dict) and fragment.get("meaning_contract") == "unchanged":
            if _git("ls-tree", base, "--", path):
                old = json.loads(_git("show", f"{base}:{path}"))
                if isinstance(old, dict) and old.get("meaning_contract") == "unchanged":
                    continue
            print(f"meaning-contract gate: explicit unchanged declaration in {path}")
            return 0
    print("::error::meaning-contract gate: pipeline modules changed without a contract decision:")
    for path in touched:
        print(f"  - {path}")
    print("Either bump MEANING_CONTRACT_VERSION in mcs/semantic/semantic_candidate.py "
          "(the change alters how facts are interpreted), or add a changes/*.json fragment "
          'with "meaning_contract": "unchanged" (it does not).')
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))

"""Fail when the semantic pipeline modules change without a meaning-contract decision.

The candidate fingerprint no longer reads module code bytes (owner-approved #899):
meaning changes invalidate stored candidates only through
``semantic_candidate.MEANING_CONTRACT_VERSION``. Forgetting to bump it would keep
stale results valid, so any pull request touching the fingerprinted pipeline
modules must either bump the constant or record an explicit
``"meaning_contract": "unchanged"`` declaration in a ``changes/*.json`` fragment.
"""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True,
                          capture_output=True, timeout=60).stdout.decode()


def _module_paths():
    sys.path.insert(0, str(ROOT / "mcs"))
    import _mcs_path  # noqa: F401  (installs the flat import path)
    import semantic_candidate
    import importlib
    out = {}
    for name in semantic_candidate._MODULES:
        module = importlib.import_module(name)
        if module.__file__:
            out[str(Path(module.__file__).resolve().relative_to(ROOT))] = name
    return out


def main(argv):
    base = argv[1] if len(argv) > 1 else None
    if not base:
        print("meaning-contract gate: no merge base given, skipped")
        return 0
    changed = _git("diff", "--name-only", base, "HEAD").split()
    paths = _module_paths()
    touched = sorted(path for path in changed if path in paths)
    if not touched:
        print("meaning-contract gate: no pipeline module changed")
        return 0
    diff = _git("diff", base, "HEAD", "--", "mcs/semantic/semantic_candidate.py")
    bumped = any(line.startswith("+MEANING_CONTRACT_VERSION") or line.startswith("+ MEANING_CONTRACT_VERSION")
                 for line in diff.splitlines())
    if bumped:
        print(f"meaning-contract gate: contract bumped with {len(touched)} module change(s)")
        return 0
    for path in changed:
        if not (path.startswith("changes/") and path.endswith(".json")) or not (ROOT / path).exists():
            continue
        try:
            fragment = json.loads((ROOT / path).read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if fragment.get("meaning_contract") == "unchanged":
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

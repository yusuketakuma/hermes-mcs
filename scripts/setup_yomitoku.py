#!/usr/bin/env python3
"""Install the optional OCR runtime without changing MCS's Python or configuration."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcs"))
import _mcs_path  # noqa: E402,F401
import mcs_util  # noqa: E402
from ocr_model_contract import ENGINE_VERSION as VERSION, MODEL_JSON, hf_home  # noqa: E402


def run(args, *, env):
    return subprocess.run(args, check=True, env=env, stdin=subprocess.DEVNULL)


def setup(root: Path, repo: Path, *, packages_only=False):
    root = root.absolute()
    venv = root / 'ocr-venv'
    if venv.is_symlink():
        raise ValueError('OCR environment must not be a symlink')
    requirements = repo / 'deployment' / 'requirements-ocr.txt'
    lock = requirements.with_suffix('.lock')
    requirements_digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
    lock_digest = hashlib.sha256(lock.read_bytes()).hexdigest()
    marker = venv / '.mcs-ocr-requirements'
    # Brackets this installer's own `uv venv`, so an interrupted creation is resumed.
    creating = venv / '.mcs-ocr-creating'
    python = venv / 'bin' / 'python'
    env = os.environ.copy()
    for name in ('PYTHONPATH', 'PYTHONHOME', 'VIRTUAL_ENV', 'HF_HUB_OFFLINE', 'TRANSFORMERS_OFFLINE',
                 'HF_HOME', 'HF_HUB_CACHE', 'HUGGINGFACE_HUB_CACHE', 'XDG_CACHE_HOME'):
        env.pop(name, None)
    env["HF_HOME"] = str(hf_home(Path(mcs_util.HOME) / "data"))
    if not python.exists():
        # An empty directory holds nothing to preserve (e.g. killed between mkdir and touch).
        if venv.exists() and not creating.is_file() and (not venv.is_dir() or any(venv.iterdir())):
            raise ValueError(f'{venv} exists without a Python and was not created by this installer; '
                             'move it aside (keep it until its contents are checked) and retry')
        uv = shutil.which('uv')
        if not uv:
            raise ValueError('uv is required to prepare the separate Python 3.13 OCR environment')
        venv.mkdir(parents=True, exist_ok=True)
        creating.touch()
        run([uv, 'venv', '--python', '3.13', '--allow-existing', str(venv)], env=env)
    run([str(python), '-I', '-c',
         'import sys; assert sys.version_info[:2] == (3, 13), "OCR requires Python 3.13"'], env=env)
    creating.unlink(missing_ok=True)
    dependencies = (f'requirements-sha256={requirements_digest}\n'
                    f'lock-sha256={lock_digest}\n'
                    f'engine-version={VERSION}\n').encode()
    expected = dependencies + (MODEL_JSON + '\n').encode()
    if not marker.exists() or not marker.read_bytes().startswith(dependencies):
        uv = shutil.which('uv')
        if not uv:
            raise ValueError('uv is required to install the optional OCR dependencies')
        run([uv, 'pip', 'install', '--python', str(python), '--reinstall', '--no-deps',
             '-r', str(requirements)], env=env)
        run([uv, 'pip', 'install', '--python', str(python), '--reinstall', '--no-deps',
             '--require-hashes', '-r', str(lock)], env=env)
        run([uv, 'pip', 'check', '--python', str(python)], env=env)
    run([str(python), '-I', '-c',
         f'from importlib.metadata import version; assert version("yomitoku") == {VERSION!r}'], env=env)
    if not (venv / 'bin' / 'yomitoku').is_file():
        raise ValueError('OCR executable was not installed')
    if packages_only:
        return
    # Local-only lookup needs each weight, since a snapshot directory alone can be incomplete.
    run([str(python), '-I', '-c',
         "from huggingface_hub import snapshot_download, hf_hub_download; from huggingface_hub.errors import LocalEntryNotFoundError; import sys, json\n"
         "for repo, revision in json.loads(sys.argv[1]).values():\n"
         "    try:\n"
         "        hf_hub_download(repo_id=repo, filename='model.safetensors', revision=revision, local_files_only=True)\n"
         "    except LocalEntryNotFoundError:\n"
         "        snapshot_download(repo_id=repo, revision=revision)\n"
         "        hf_hub_download(repo_id=repo, filename='model.safetensors', revision=revision, local_files_only=True)\n", MODEL_JSON], env=env)
    marker.write_bytes(expected)
    print(f'OCR runtime ready: {venv / "bin" / "yomitoku"}')
    print('OCR remains disabled until attachment_ocr is configured. Model licence: noncommercial use only.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--packages-only', action='store_true', help='Install and verify packages without downloading OCR weights')
    args = parser.parse_args()
    try:
        setup(args.root, Path(__file__).resolve().parent.parent, packages_only=args.packages_only)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f'OCR installation failed: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

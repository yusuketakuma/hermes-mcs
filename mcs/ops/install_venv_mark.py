"""Validate and write the installer's interrupted-venv proof."""
import json
import os
from pathlib import Path
import re
import sys

_VERSION = 1
_TOKEN_FILE = '.mcs-venv-install-token'
_TOKEN_RE = re.compile(r'[0-9a-f]{32}\Z')


def _token():
    return os.urandom(16).hex()


def _write_exclusive(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        data = text.encode()
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError('short write')
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_mark(path: Path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, ValueError, RecursionError):
        return None
    if (type(value) is not dict or set(value) != {'version', 'token'}
            or value['version'] != _VERSION or type(value['token']) is not str
            or not _TOKEN_RE.fullmatch(value['token'])):
        return None
    return value['token']


def begin(path: str) -> int:
    token = _token()
    try:
        _write_exclusive(Path(path), json.dumps({'version': _VERSION, 'token': token},
                                                separators=(',', ':'), sort_keys=True) + '\n')
    except OSError:
        return 1
    print(token)
    return 0


def read_token(path: str) -> int:
    token = _read_mark(Path(path))
    if token is None:
        return 1
    print(token)
    return 0


def write_token(path: str, token: str) -> int:
    if not _TOKEN_RE.fullmatch(token):
        return 1
    try:
        Path(path).write_text(token + '\n', encoding='ascii')
    except (OSError, UnicodeError):
        return 1
    return 0


def matches(path: str, venv: str) -> int:
    token = _read_mark(Path(path))
    if token is None:
        return 1
    try:
        written = (Path(venv) / _TOKEN_FILE).read_text(encoding='ascii')
    except (OSError, UnicodeError):
        return 1
    return 0 if written == token + '\n' else 1


def main(argv):
    try:
        if len(argv) == 2 and argv[0] == 'begin':
            return begin(argv[1])
        if len(argv) == 2 and argv[0] == 'read':
            return read_token(argv[1])
        if len(argv) == 3 and argv[0] == 'token':
            return write_token(argv[1], argv[2])
        if len(argv) == 3 and argv[0] == 'matches':
            return matches(argv[1], argv[2])
    except (OSError, ValueError, TypeError, RecursionError):
        return 1
    return 2


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))

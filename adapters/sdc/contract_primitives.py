"""Shared pure contract predicates and bounded JSON helpers for adapters.sdc."""
from __future__ import annotations

import hashlib
import json
import re
import uuid

MAX_SAFE_INTEGER = 2**53 - 1
_MISSING = object()
UUID4_PATTERN = r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}'


def check(ok, error, code=_MISSING):
    if not ok:
        raise error() if code is _MISSING else error(code)


def exact_fields(value, names) -> bool:
    names = names.split() if type(names) is str else names
    return type(value) is dict and set(value) == set(names)


def integer(value, minimum=0, maximum=MAX_SAFE_INTEGER) -> bool:
    return type(value) is int and minimum <= value <= maximum


def hex_lower(value, length=64) -> bool:
    return type(value) is str and re.fullmatch('[0-9a-f]{' + str(length) + '}', value) is not None


def uuid4(value) -> bool:
    try:
        parsed = uuid.UUID(value) if type(value) is str else None
    except ValueError:
        parsed = None
    return parsed is not None and parsed.version == 4 and str(parsed) == value


def copy_json(value):
    return json.loads(json.dumps(value, ensure_ascii=True, separators=(',', ':'), allow_nan=False))


def sha256_bytes(raw) -> str:
    return hashlib.sha256(raw).hexdigest()


def sha256_canonical(value, max_bytes, canonical) -> str:
    return hashlib.sha256(canonical(value, max_bytes=max_bytes).encode('ascii')).hexdigest()


def scoped_identity(value, *, case=True, case_before_environment=False) -> bool:
    for key in ('tenant', 'installation'):
        if type(value[key]) is not str or re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', value[key]) is None:
            return False
    if type(value['device_id']) is not str or re.fullmatch(UUID4_PATTERN, value['device_id']) is None:
        return False

    def case_valid():
        return not case or (type(value['case_id']) is str
                            and re.fullmatch(UUID4_PATTERN, value['case_id']) is not None)

    if case_before_environment and not case_valid():
        return False
    if type(value['environment']) is not str or re.fullmatch(r'[a-z0-9_-]{1,32}', value['environment']) is None:
        return False
    return case_valid()

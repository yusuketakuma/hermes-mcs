"""Shared root-bound state reads and uncertain atomic writes for adapters.sdc."""
from __future__ import annotations


def read_root_state(store, name, validate, error, *, missing_code='MISSING', conflict_code='CONFLICT',
                    pass_timeout=False):
    try:
        root = store.root_fingerprint()
        state = store.read(name)
        if state is None:
            raise error(missing_code)
        state = validate(state)
        if state['root_fingerprint'] != root:
            raise error(conflict_code)
        return state
    except error:
        raise
    except TimeoutError:
        if pass_timeout:
            raise
        raise error() from None
    except (OSError, ValueError, TypeError):
        raise error() from None


def write_root_state(store, name, state, validate, error, uncertain_attr, *,
                     conflict_code='CONFLICT', uncertain_code='UNCERTAIN', on_error=None, pass_timeout=True):
    state = validate(state)
    try:
        if store.root_fingerprint() != state['root_fingerprint']:
            raise error(conflict_code)
        store.write(name, state)
        if store.root_fingerprint() != state['root_fingerprint']:
            raise error(conflict_code)
    except BaseException as exc:
        setattr(store, uncertain_attr, True)
        if on_error is not None:
            on_error()
        if (pass_timeout and isinstance(exc, TimeoutError)) or not isinstance(exc, Exception):
            raise
        raise error(uncertain_code) from None
    return state

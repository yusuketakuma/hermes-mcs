"""Compatibility facade for the split provider-settings implementation.

Tests and callers import this flat module. The implementation is divided by
responsibility into provider_settings_model, provider_settings_files,
provider_settings_read and provider_settings_write; this module re-exports the
same names and keeps the historical monkeypatch surface while a public entry
point runs.
"""
from __future__ import annotations

from copy import deepcopy
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Literal, TypedDict
from functools import wraps as _wraps
import re
import stat
import sys
import uuid

from mcs_util import CONFIG_MAX_BYTES, _provider_artifact_present, _weak_warned, canonical, strict_json, until_epoch
from safe_io import create_exclusive, fdopen_owned

import provider_settings_files as _files_impl
import provider_settings_model as _model_impl
import provider_settings_read as _read_impl
import provider_settings_write as _write_impl

# Keep the incidental module attributes the historical flat module exposed.
_COMPATIBILITY_IMPORTS = (deepcopy, nullcontext, datetime, timezone, fcntl, hashlib, json, math, os,
                          Path, Literal, TypedDict, re, stat, sys, uuid, CONFIG_MAX_BYTES,
                          _provider_artifact_present, _weak_warned, canonical, strict_json, until_epoch,
                          create_exclusive, fdopen_owned)


# Pure settings shapes and change-record documents.
# v1.4.2 update/recovery grep this exact line before trusting a split checkout.
SINGLE_FILE_AUTHORITY_VERSION = 3
PROVIDERS = _model_impl.PROVIDERS
CLOUD_PROVIDERS = _model_impl.CLOUD_PROVIDERS
LEGACY_PROFILES_PROVIDER = _model_impl.LEGACY_PROFILES_PROVIDER
_JEV_KEYS = _model_impl._JEV_KEYS
_CLOUD_KEYS = _model_impl._CLOUD_KEYS
_FILES = _model_impl._FILES
ALIAS_CONFIG_MAX_BYTES = _model_impl.ALIAS_CONFIG_MAX_BYTES
_INDEPENDENT_ROOTS = _model_impl._INDEPENDENT_ROOTS
_config_limit = _model_impl._config_limit
common_policy_digest = _model_impl.common_policy_digest
_budget = _model_impl._budget
JEV_RETIRED_PINS = _model_impl.JEV_RETIRED_PINS
_JEV_MODEL_ID = _model_impl._JEV_MODEL_ID
jev_model_version = _model_impl.jev_model_version
effective_jev_model = _model_impl.effective_jev_model
jev_model_pin_ok = _model_impl.jev_model_pin_ok
_jev_values = _model_impl._jev_values
_profiles = _model_impl._profiles
_owner = _model_impl._owner
split_legacy = _model_impl.split_legacy
compose = _model_impl.compose
execution_view = _model_impl.execution_view
_json_bytes = _model_impl._json_bytes
SETTINGS_ORIGINS = _model_impl.SETTINGS_ORIGINS
CHANGE_RECORD = _model_impl.CHANGE_RECORD
CHANGE_RECORDS_MAX = _model_impl.CHANGE_RECORDS_MAX
_CHANGE_RECORD_MAX_BYTES = _model_impl._CHANGE_RECORD_MAX_BYTES
_CHANGE_RECORD_KEYS = _model_impl._CHANGE_RECORD_KEYS
_STAGE_NAME = _model_impl._STAGE_NAME
_SAVED_AT = _model_impl._SAVED_AT
_SHA256 = _model_impl._SHA256
_BUDGET_FIELDS = _model_impl._BUDGET_FIELDS
_JEV_LIMITS = _model_impl._JEV_LIMITS
_LIMIT_INT_MAX = _model_impl._LIMIT_INT_MAX
ABSENT = _model_impl.ABSENT
INVALID = _model_impl.INVALID
_MISSING = _model_impl._MISSING
_MALFORMED = _model_impl._MALFORMED
require_origin = _model_impl.require_origin
_cloud_limit_keys = _model_impl._cloud_limit_keys
_member = _model_impl._member
_number = _model_impl._number
_limit_value = _model_impl._limit_value
_limits = _model_impl._limits
_split_limits = _model_impl._split_limits
view_limits = _model_impl.view_limits
_source_limits = _model_impl._source_limits
_authority_state = _model_impl._authority_state
_change_record = _model_impl._change_record
_stored_limit_ok = _model_impl._stored_limit_ok
_hashes_ok = _model_impl._hashes_ok
_state_ok = _model_impl._state_ok
_checked_record = _model_impl._checked_record

# Verified filesystem primitives.
_identity = _files_impl._identity
_RootHandle = _files_impl._RootHandle
_directory = _files_impl._directory
_read_file = _files_impl._read_file
_document = _files_impl._document
_must_be_absent = _files_impl._must_be_absent
_config_presence = _files_impl._config_presence
_PROVIDER_NAMESPACE = _files_impl._PROVIDER_NAMESPACE
_provider_namespace = _files_impl._provider_namespace
_write_new = _files_impl._write_new
_replace = _files_impl._replace
_directory_anchor = _files_impl._directory_anchor
_verify_lock = _files_impl._verify_lock
_drop_staged_originals = _files_impl._drop_staged_originals

# Read-only views and audit reads.
VerifiedCommonUnavailable = _read_impl.VerifiedCommonUnavailable
_owned_root_anchor = _read_impl._owned_root_anchor
_read_common = _read_impl._read_common
_read_provider_values = _read_impl._read_provider_values
_checked_authority = _read_impl._checked_authority
_provider_documents = _read_impl._provider_documents
_common_holds_provider_keys = _read_impl._common_holds_provider_keys
_authority_mode = _read_impl._authority_mode
_recheck_provider_files = _read_impl._recheck_provider_files
_recheck_directories = _read_impl._recheck_directories
_warn_weak_config = _read_impl._warn_weak_config

# Atomic publication and bootstrap entry points.
_validate_standard = _write_impl._validate_standard
_validate_bootstrap = _write_impl._validate_bootstrap
_bootstrap_common_valid = _write_impl._bootstrap_common_valid
_initial_budgets = _write_impl._initial_budgets
bootstrap_settings_valid = _write_impl.bootstrap_settings_valid
_PROTECTED_SNAPSHOT_KEYS = _write_impl._PROTECTED_SNAPSHOT_KEYS
_protected_snapshot_changed = _write_impl._protected_snapshot_changed
_bootstrap_markers_absent = _write_impl._bootstrap_markers_absent
_SettingsPublication = _write_impl._SettingsPublication

_IMPL_PROBE = _read_impl.probe
_IMPL_READ = _read_impl.read
_IMPL_READ_WITH_VERIFIED_COMMON = _read_impl.read_with_verified_common
_IMPL_COMMITTED_PENDING = _read_impl.committed_pending
_IMPL_CHANGE_RECORDS = _read_impl.change_records
_IMPL_RETIRE_STAGED_ORIGINALS = _write_impl.retire_staged_originals
_IMPL_COMMIT = _write_impl.commit
_IMPL_COMMIT_LOCKED = _write_impl.commit_locked
_IMPL_BOOTSTRAP_SINGLE_LOCKED = _write_impl.bootstrap_single_locked
_IMPL_CONSOLIDATE_LOCKED = _write_impl.consolidate_locked
_IMPL_BOOTSTRAP_LOCKED = _write_impl.bootstrap_locked
_IMPL_BOOTSTRAP_RUNTIME_LOCKED = _write_impl.bootstrap_runtime_locked
_IMPL__READ = _read_impl._read
_IMPL__COMMIT = _write_impl._commit
_IMPL__EDIT_LOCK_AT = _files_impl._edit_lock_at

_HOOK_MODULES = (_model_impl, _files_impl, _read_impl, _write_impl)
# These are the seams tests patch on the historical flat module. Copy them
# into each implementation module that exposes the same global while a facade
# entry point runs; all other implementation references stay direct.
_HOOK_NAMES = ('_change_record', '_directory', '_read_file', '_replace', '_write_new', 'create_exclusive',
               'probe', 'read', 'read_with_verified_common', 'committed_pending', 'change_records',
               'commit', 'commit_locked', 'bootstrap_locked', 'bootstrap_runtime_locked',
               'bootstrap_single_locked', 'consolidate_locked', 'bootstrap_settings_valid', '_commit')


@contextmanager
def _legacy_hook_surface():
    """Expose facade monkeypatches to the implementation modules temporarily."""
    saved = []
    for module in _HOOK_MODULES:
        for name in _HOOK_NAMES:
            if name in globals() and hasattr(module, name):
                saved.append((module, name, getattr(module, name)))
                setattr(module, name, globals()[name])
    try:
        yield
    finally:
        for module, name, value in reversed(saved):
            setattr(module, name, value)


@_wraps(_IMPL_PROBE)
def probe(*args, **kwargs):
    with _legacy_hook_surface():
        return _IMPL_PROBE(*args, **kwargs)
@_wraps(_IMPL_READ)
def read(*args, **kwargs):
    with _legacy_hook_surface():
        return _IMPL_READ(*args, **kwargs)
@_wraps(_IMPL_READ_WITH_VERIFIED_COMMON)
def read_with_verified_common(*args, **kwargs):
    with _legacy_hook_surface():
        return _IMPL_READ_WITH_VERIFIED_COMMON(*args, **kwargs)
@_wraps(_IMPL_COMMITTED_PENDING)
def committed_pending(*args, **kwargs):
    with _legacy_hook_surface():
        return _IMPL_COMMITTED_PENDING(*args, **kwargs)
@_wraps(_IMPL_CHANGE_RECORDS)
def change_records(*args, **kwargs):
    with _legacy_hook_surface():
        return _IMPL_CHANGE_RECORDS(*args, **kwargs)
@contextmanager
@_wraps(_IMPL_RETIRE_STAGED_ORIGINALS)
def retire_staged_originals(*args, **kwargs):
    with _legacy_hook_surface():
        with _IMPL_RETIRE_STAGED_ORIGINALS(*args, **kwargs) as value:
            yield value
@_wraps(_IMPL_COMMIT)
def commit(*args, **kwargs):
    with _legacy_hook_surface():
        return _IMPL_COMMIT(*args, **kwargs)
@_wraps(_IMPL_COMMIT_LOCKED)
def commit_locked(*args, **kwargs):
    with _legacy_hook_surface():
        return _IMPL_COMMIT_LOCKED(*args, **kwargs)
@_wraps(_IMPL_BOOTSTRAP_SINGLE_LOCKED)
def bootstrap_single_locked(*args, **kwargs):
    with _legacy_hook_surface():
        return _IMPL_BOOTSTRAP_SINGLE_LOCKED(*args, **kwargs)
@_wraps(_IMPL_CONSOLIDATE_LOCKED)
def consolidate_locked(*args, **kwargs):
    with _legacy_hook_surface():
        return _IMPL_CONSOLIDATE_LOCKED(*args, **kwargs)
@_wraps(_IMPL_BOOTSTRAP_LOCKED)
def bootstrap_locked(*args, **kwargs):
    with _legacy_hook_surface():
        return _IMPL_BOOTSTRAP_LOCKED(*args, **kwargs)
@_wraps(_IMPL_BOOTSTRAP_RUNTIME_LOCKED)
def bootstrap_runtime_locked(*args, **kwargs):
    with _legacy_hook_surface():
        return _IMPL_BOOTSTRAP_RUNTIME_LOCKED(*args, **kwargs)
@_wraps(_IMPL__READ)
def _read(*args, **kwargs):
    with _legacy_hook_surface():
        return _IMPL__READ(*args, **kwargs)
@_wraps(_IMPL__COMMIT)
def _commit(*args, **kwargs):
    with _legacy_hook_surface():
        return _IMPL__COMMIT(*args, **kwargs)
@contextmanager
@_wraps(_IMPL__EDIT_LOCK_AT)
def _edit_lock_at(*args, **kwargs):
    with _legacy_hook_surface():
        with _IMPL__EDIT_LOCK_AT(*args, **kwargs) as value:
            yield value

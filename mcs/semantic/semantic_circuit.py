"""意味解析の Jev・クラウド通信の回路遮断の状態を台帳に記録し、開閉を判定する。"""
from __future__ import annotations

import json
import math
import time

from mcs_util import strict_json
from llm_retry import CLOUD_MAX_ATTEMPTS


_CIRCUIT_ARTIFACT_KIND = "semantic_circuit"
_CIRCUIT_FAILURE_LIMIT = CLOUD_MAX_ATTEMPTS
_CIRCUIT_COOLDOWN_SECONDS = 300.0
_CIRCUIT_RETRYABLE_KINDS = frozenset({"rate_limited", "transport", "timeout"})
_CIRCUIT_FAILURE_CLASSES = _CIRCUIT_RETRYABLE_KINDS | {
    "http_402", "http_429", "http_529", "http_5xx"
}
# Classes only the cloud circuit records: contract errors count; the other three latch.
_CLOUD_CIRCUIT_CLASSES = frozenset({"auth_error", "payment_required", "pricing_unverified", "contract_error"})
# One provider's terminal stop: rows keyed by provider name in ``model``, latched until resume.
PROVIDER_STOP_KIND = "cloud_provider_stop"
PROVIDER_STOP_CLASSES = frozenset({"auth_error", "payment_required"})


def _circuit_now(now) -> float:
    if now is None:
        return time.time()
    try:
        valid = (type(now) in (int, float) and math.isfinite(float(now)))
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError("circuit_time_invalid")
    return float(now)


def _circuit_status(error) -> int:
    status = getattr(error, "status", None)
    if status is None:
        status = getattr(error, "code", None)
    return status if type(status) is int and 100 <= status <= 599 else 0


def _circuit_failure_class(error) -> str | None:
    """Return a bounded failure label, never the error/detail text."""
    if error is None:
        return None
    if getattr(error, "kind", "") == "payment_required":
        # not retryable within a job, but every call fails until the
        # account is settled: open the circuit like a persistent 5xx
        return "http_402"
    retryable = getattr(error, "retryable", None)
    if retryable is not None and retryable is not True:
        return None
    status = _circuit_status(error)
    if status == 429:
        return "http_429"
    if status == 529:
        return "http_529"
    if 500 <= status <= 599:
        return "http_5xx"
    if status:
        # An HTTP status outside the retryable set is terminal even when a
        # caller attached a misleading ``transport`` kind.
        return None
    kind = getattr(error, "kind", None)
    if kind == "rate_limited":
        return "http_429"
    if kind in ("transport", "timeout"):
        return kind
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, OSError):      # URLError included
        return "transport"
    return None


def _circuit_state(ledger, now=None, *, kind=_CIRCUIT_ARTIFACT_KIND) -> dict:
    row = ledger.db.execute(
        "SELECT content,created_at FROM artifacts WHERE kind=? AND project_id IS NULL "
        "AND message_id IS NULL ORDER BY artifact_id DESC LIMIT 1",
        (kind,)).fetchone()
    if row is None:
        return {"consecutive_failures": 0, "open_until": 0.0,
                "failure_class": None}
    try:
        state = strict_json(row["content"] or "{}")
        count = state.get("consecutive_failures")
        open_until = state.get("open_until", 0.0)
        failure_class = state.get("failure_class")
        if (not isinstance(state, dict) or type(count) is not int or count < 0
                or type(open_until) not in (int, float)
                or not math.isfinite(float(open_until))
                or (failure_class is not None
                    and failure_class not in (_CIRCUIT_FAILURE_CLASSES |
                        (_CLOUD_CIRCUIT_CLASSES if kind == "cloud_circuit" else set())))
                or (kind == "cloud_circuit"
                    and failure_class in {"auth_error", "payment_required", "pricing_unverified"}
                    and open_until <= _circuit_now(now))):
            raise ValueError
        return {"consecutive_failures": min(count, _CIRCUIT_FAILURE_LIMIT),
                "open_until": float(open_until),
                "failure_class": failure_class}
    except (AttributeError, OverflowError, TypeError, ValueError, RecursionError,
            json.JSONDecodeError):
        # A malformed circuit record is fail-closed for one bounded cooldown.
        # Its artifact timestamp survives a process restart, so corruption
        # cannot turn into a permanent outage and can be healed by the next
        # successful Jev call after the cooldown.
        try:
            created_at = float(row["created_at"])
            if not math.isfinite(created_at):
                raise ValueError
        except (KeyError, OverflowError, TypeError, ValueError):
            created_at = _circuit_now(now)
        return {"consecutive_failures": _CIRCUIT_FAILURE_LIMIT,
                "open_until": 1e30 if kind == "cloud_circuit" else created_at + _CIRCUIT_COOLDOWN_SECONDS,
                "failure_class": "pricing_unverified" if kind == "cloud_circuit" else "malformed"}


def _circuit_is_open(state: dict, now: float) -> bool:
    return float(state.get("open_until", 0.0)) > now


def _write_circuit_state(ledger, state: dict, now: float, *, kind=_CIRCUIT_ARTIFACT_KIND) -> None:
    payload = {
        "consecutive_failures": int(state["consecutive_failures"]),
        "open_until": float(state["open_until"]),
        "failure_class": state.get("failure_class"),
        "updated_at": now,
    }
    write = ledger.artifact_add_tx if kind == "cloud_circuit" else ledger.artifact_add
    write(
        kind,
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                   allow_nan=False),
        model="jev" if kind == _CIRCUIT_ARTIFACT_KIND else "",  # circuit row is provider-neutral
        meta={"state": "open" if payload["open_until"] > now else "closed"},
    )


def circuit_open(ledger, now=None, *, kind=_CIRCUIT_ARTIFACT_KIND) -> bool:
    """Return whether the durable Jev circuit is within its cooldown."""
    current = _circuit_now(now)
    return _circuit_is_open(_circuit_state(ledger, current, kind=kind), current)


def record_circuit_result(ledger, error, now=None, *, kind=_CIRCUIT_ARTIFACT_KIND, reset=False) -> bool:
    """Persist one result; cloud read/write owns one immediate transaction.

    Cloud rejects a borrowed active transaction without committing caller work.
    Terminal cloud failures survive successful results until explicit reset;
    the existing Jev cooldown and transaction behavior remain unchanged.
    """
    if kind != "cloud_circuit":
        return _record_circuit_result(ledger, error, now, kind=kind, reset=reset)
    if ledger.db.in_transaction:
        raise RuntimeError("cloud_circuit_transaction_active")
    ledger.db.execute("BEGIN IMMEDIATE")
    with ledger.db:
        return _record_cloud_circuit_result_tx(ledger, error, now, reset=reset)


def _record_cloud_circuit_result_tx(ledger, error, now=None, *, reset=False) -> bool:
    """Update the cloud circuit inside its caller's active transaction."""
    if not ledger.db.in_transaction:
        raise RuntimeError("cloud_circuit_transaction_required")
    return _record_circuit_result(ledger, error, now, kind="cloud_circuit", reset=reset)


def provider_stop_reason(ledger, provider) -> str | None:
    """Return a provider's latched auth/payment stop; an unreadable row is ``pricing_unverified``."""
    row = ledger.db.execute(
        "SELECT content FROM artifacts WHERE kind=? AND model=? AND project_id IS NULL "
        "AND message_id IS NULL ORDER BY artifact_id DESC LIMIT 1",
        (PROVIDER_STOP_KIND, provider)).fetchone()
    if row is None:
        return None
    try:
        state = strict_json(row["content"] or "")
        failure_class, open_until = state.get("failure_class"), state.get("open_until")
    except (AttributeError, TypeError, ValueError, RecursionError, json.JSONDecodeError):
        return "pricing_unverified"
    if type(open_until) is not float:
        return "pricing_unverified"
    if failure_class is None and open_until == 0.0:
        return None
    if failure_class in PROVIDER_STOP_CLASSES and open_until == 1e30:
        return failure_class
    return "pricing_unverified"


def _insert_circuit_row(db, kind, model, failure_class, now) -> None:
    """Insert one closed (``None``) or latched terminal circuit row in the caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("cloud_circuit_transaction_required")
    payload = {"consecutive_failures": 0 if failure_class is None else _CIRCUIT_FAILURE_LIMIT,
               "open_until": 0.0 if failure_class is None else 1e30,
               "failure_class": failure_class, "updated_at": now}
    db.execute(
        "INSERT INTO artifacts(kind,content,model,meta,created_at) VALUES(?,?,?,?,?)",
        (kind, json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
         model, json.dumps({"state": "closed" if failure_class is None else "open"}), now))


def _write_provider_stop_tx(ledger, provider, failure_class, now=None) -> None:
    """Latch one provider's auth/payment stop inside the caller's transaction."""
    if failure_class not in PROVIDER_STOP_CLASSES:
        raise ValueError("provider_stop_class_invalid")
    _insert_circuit_row(ledger.db, PROVIDER_STOP_KIND, provider, failure_class, _circuit_now(now))


def reset_cloud_circuits_tx(db, providers, now) -> None:
    """Close the provider-neutral cloud circuit and every provider's stop in one transaction."""
    _insert_circuit_row(db, "cloud_circuit", "", None, now)
    for provider in providers:
        _insert_circuit_row(db, PROVIDER_STOP_KIND, provider, None, now)


def _record_circuit_result(ledger, error, now=None, *, kind=_CIRCUIT_ARTIFACT_KIND, reset=False) -> bool:
    """Persist one Jev result and return the resulting open state.

    Retryable rate-limit/5xx/transport/timeout failures count; cloud circuits
    also count contract errors and hold auth/payment/pricing failures.
    Error details are reduced to a fixed class label before storage.
    ``None`` represents a successful Jev call and resets the consecutive
    failure count.
    """
    current = _circuit_now(now)
    state = _circuit_state(ledger, current, kind=kind)
    terminal = {"auth_error", "payment_required", "pricing_unverified"}
    if (kind == "cloud_circuit" and not reset
            and state["failure_class"] in terminal):
        return True
    if kind == "cloud_circuit" and getattr(error, "kind", "") in terminal:
        updated = {"consecutive_failures": _CIRCUIT_FAILURE_LIMIT,
                   "open_until": 1e30, "failure_class": error.kind}
        _write_circuit_state(ledger, updated, current, kind=kind)
        return True
    failure_class = _circuit_failure_class(error)
    if (kind == "cloud_circuit" and getattr(error, "kind", "") == "contract_error"
            # A refusal belongs to its unit's input, not to the provider's health.
            and getattr(error, "detail", "") != "refusal"
            # Only a 200 contract violation is provider-health evidence; a
            # non-retryable 4xx (e.g. input too large) is the unit's own request.
            and _circuit_status(error) == 200):
        failure_class = "contract_error"
    if error is None:
        if kind == "cloud_circuit" and not reset and _circuit_is_open(state, current):
            return True
        if state["consecutive_failures"] == 0 and not _circuit_is_open(state, current):
            return False
        clean = {"consecutive_failures": 0, "open_until": 0.0,
                 "failure_class": None}
        _write_circuit_state(ledger, clean, current, kind=kind)
        return False
    if failure_class is None or _circuit_is_open(state, current):
        return _circuit_is_open(state, current)
    failures = state["consecutive_failures"]
    if state["open_until"] > 0 and current >= state["open_until"]:
        failures = 0
    failures = min(_CIRCUIT_FAILURE_LIMIT, failures + 1)
    open_until = (current + _CIRCUIT_COOLDOWN_SECONDS
                  if failures >= _CIRCUIT_FAILURE_LIMIT else 0.0)
    updated = {"consecutive_failures": failures, "open_until": open_until,
               "failure_class": failure_class}
    _write_circuit_state(ledger, updated, current, kind=kind)
    return open_until > current

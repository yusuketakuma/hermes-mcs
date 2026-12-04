"""クラウド要求の結果・破棄・検証失敗を記録し、保存済みの回答を復元する。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import hashlib
import json
import re

import cloud_client
from anthropic_client import AnthropicError, MODEL
from cloud_usage_accounting import (
    KINDS, ROUTES, _BINDING_KEYS, _accounting_meta, _accounting_snapshot, _confirmed_anthropic_payment,
    _confirmed_anthropic_spend_limit, _confirmed_anthropic_usage_limit, _confirmed_openai_quota,
    _confirmed_openai_rate_diagnostic, _decimal, _loads, _matching_bound_rows, _matching_rows,
    _price_definition, _receipt_binding, _receipt_meta, _reserve_valid, _settled, _stored_reservation,
    _unbilled, reservation_evidence, result_evidence_error, usage_cost)
from llm_retry import http_error
from mcs_util import strict_json, valid_hash


def _observe_recovery(observation, path):
    try:
        if type(observation) is dict:
            observation['recovery_path'] = path
    except Exception:
        pass
# Dispositions that end a reservation without an adopted answer; none of them permits a resend.
SUPERSEDED_LOCAL = "superseded_local"
_INLINE_DISPOSITIONS = frozenset({"discarded_scope", "discarded_workday"})
_ENDED_DISPOSITIONS = _INLINE_DISPOSITIONS | {SUPERSEDED_LOCAL}
# Routes whose paid requests local work may replace. Patient context replaces every verified
# same request; the others only a request the send path will never send again, or on semantic
# one an account stop holds (see _guard_repeated_request), and each such row names why in
# ``supersede_reason``.
SUPERSEDE_ROUTES = frozenset({"patient_context", "semantic_backlog", "reextract"})
SUPERSEDE_REASONS = frozenset({
    "result_missing_stale",   # no result past RESULT_STALE_MARGIN_S
    "retry_cap_reached",      # FAILED_SEND_BILLED_LIMIT retryable failures of the same request
    "resend_refused",         # a failure the send path never resends (4xx, provider refusal,
                              # a length stop under the same output bound, a patient-context
                              # answer local validation rejected)
    "not_billed",             # a free attempt of a request ended by one of the above
    "account_stopped",        # the provider's account stop latched the circuit until a person
                              # resumes it (owner decision 2026-12-03)
})
# Routes whose unit local work replaces whole (owner decision 2026-12-03): a paid answer local
# validation rejected is never sent again under the same prompt, whatever the output bound, model
# or effort. Elsewhere a unit with saved cloud parts may have no local path, so such a failure
# keeps the bounded resend (FAILED_SEND_BILLED_LIMIT).
NO_RESEND_AFTER_VALIDATION_ROUTES = frozenset({"patient_context"})
# A paid answer cut at its output bound fails the same way under the same bound.
LENGTH_STOP_FAILURE = "length_stop"
# A provider answer can be financially successful yet unusable after local
# schema/source validation. This receipt-bound annotation lets accounting treat
# it as a settled failure without mutating the immutable paid result receipt.
VALIDATION_FAILURE_KIND = "cloud_usage_validation_failure"


def _validation_failures(ledger, reservation_id, reservation=None):
    rows = _matching_bound_rows(ledger, VALIDATION_FAILURE_KIND, reservation_id)
    if reservation is None:
        return rows
    bound = _receipt_binding(reservation)
    for row in rows:
        meta = _receipt_meta(row["meta"])
        if (any(meta.get(key) != bound[key] for key in bound)
                or any(key in meta and key not in bound for key in _BINDING_KEYS)
                or row["project_id"] != reservation["project_id"]
                or row["message_id"] != reservation.get("message_id")
                or row["model"] != reservation["model"]):
            raise AnthropicError("pricing_unverified", "usage_invalid")
    return rows


def _resendable_failure(previous, candidate, result, settled, validation_rows):
    """Whether the send path may send this same request again as a new billed attempt.

    Retryable transport loss, a 5xx/429 and a paid contract or protocol failure are; a 4xx,
    a provider refusal, a success and a never-sent attempt are not. A paid answer rejected by
    local validation is, except one cut at its output bound (``length_stop``): the same bound
    would cut it again, so only a larger ``max_tokens`` may resend it. On a
    :data:`NO_RESEND_AFTER_VALIDATION_ROUTES` route no other rejected answer is resent at all:
    the same prompt passes only by chance and is billed each time, so local work replaces it.
    The route is the candidate's, the one the guard's history scan is keyed on."""
    if (result.get('http_class') == 'not_sent'
            or result.get('contract_error_detail') in cloud_client.CONTRACT_ERROR_DETAILS):
        return False
    if validation_rows:
        if any(_receipt_meta(row['meta']).get('failure_reason') == LENGTH_STOP_FAILURE
               for row in validation_rows):
            old, new = previous.get('max_tokens'), candidate.get('max_tokens')
            return (type(old) is int and type(new) is int and new > old)
        return candidate.get('route') not in NO_RESEND_AFTER_VALIDATION_ROUTES
    if result.get('usage') is not None and result.get('http_class') == 'http_200' \
            and result.get('error_kind') is None:
        return False
    return (result.get('error_kind') in ('rate_limited', 'transport', 'timeout')
            or (settled and result.get('http_class') == 'http_200'
                and result.get('error_kind') in ('contract_error', 'protocol_error')))


def _disposition_core(meta):
    """A disposition row's binding and value; its supersede reason is a note, not identity."""
    return {key: value for key, value in meta.items() if key != 'supersede_reason'}


def _superseded_local_ended(db, reservation, row):
    """True when this reservation's one disposition row is a local replacement bound to it.

    Read for ownership only: anything missing, repeated or unreadable is not proof."""
    try:
        from types import SimpleNamespace
        rows = _matching_bound_rows(SimpleNamespace(db=db), 'cloud_usage_disposition',
                                    reservation['reservation_id'])
        if len(rows) != 1:
            return False
        ended = _receipt_meta(rows[0]['meta'])
        return (_disposition_core(ended) == {**_receipt_binding(reservation), 'disposition': SUPERSEDED_LOCAL}
                and rows[0]['project_id'] == row['project_id']
                and rows[0]['message_id'] == row['message_id'] and rows[0]['model'] == row['model'])
    except Exception:
        return False


def _fixed_failure_code(value):
    return (value if type(value) is str and len(value) <= 64
            and all(c in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in value) else None)


def record_validation_failure_tx(ledger, reservation, *, failure_reason=None, repair_issues=None):
    """Annotate a paid answer rejected by local validation; billing receipts stay immutable."""
    if not ledger.db.in_transaction:
        raise RuntimeError("cloud_validation_failure_transaction_required")
    if not isinstance(reservation, dict) or type(reservation.get("reservation_id")) is not str:
        raise ValueError("cloud_validation_failure_invalid")
    existing = _validation_failures(ledger, reservation["reservation_id"], reservation)
    if existing:
        return existing[0]["artifact_id"]
    meta = _receipt_binding(reservation)
    meta["validation_failure"] = True
    reason = _fixed_failure_code(failure_reason)
    if reason is not None:
        meta["failure_reason"] = reason
    if isinstance(repair_issues, dict) and len(repair_issues) <= 32:
        issues = {}
        for key, count in repair_issues.items():
            key = _fixed_failure_code(key)
            if key is not None and type(count) is int and 0 <= count <= 1000000:
                issues[key] = count
        if issues:
            meta["repair_issues"] = issues
    return ledger.artifact_add_tx(VALIDATION_FAILURE_KIND, "{}",
        project_id=reservation["project_id"], message_id=reservation.get("message_id"),
        model=reservation["model"], meta=meta)


def _circuit_result(ledger, error, *, reset=False):
    from semantic_runtime import record_circuit_result
    return record_circuit_result(ledger, error, kind="cloud_circuit", reset=reset)


def _never_sent(result, settled):
    return settled and result.get('http_class') == 'not_sent'


def _confirmed_rejection(result, settled, model):
    # A known rejection permits another attempt while retaining its reserved cost.
    return (_never_sent(result, settled)
            or result.get('http_class') == 'http_429' and result.get('error_kind') == 'rate_limited'
            and result.get('usage') is None or _confirmed_openai_quota(result, model)
            or _confirmed_anthropic_payment(result, model))


def _answerless_transport_failure(result):
    """A recorded transport/timeout/5xx failure has no reusable answer.

    Accounting still charges the reserved maximum because the provider may
    have processed the request.  The immutable failure receipt is final for
    recovery, though: holding it as unsettled prevents the send guard from
    applying its bounded retry policy at all.
    """
    http_class = result.get('http_class')
    status = int(http_class[5:]) if isinstance(http_class, str) and http_class[5:].isdigit() else None
    return (result.get('usage') is None
            and (http_class in ('transport', 'timeout') or status is not None and 500 <= status <= 599)
            and result.get('error_kind') in ('transport', 'timeout'))


def _saved_answer(answer, metadata, reservation):
    if (not isinstance(answer, dict) or not isinstance(answer.get('text'), str)
            or answer.get('finish_reason') not in ('stop', 'length')):
        raise ValueError('cloud_answer_invalid')
    encoded = answer['text'].encode('utf-8')
    if (len(encoded) > cloud_client.response_limit(reservation["max_tokens"])
            or metadata.get('answer_text_sha256_v1') != hashlib.sha256(encoded).hexdigest()
            or metadata.get('answer_finish_reason_v1') != answer['finish_reason']):
        raise ValueError('cloud_answer_invalid')
    return {key: answer[key] for key in ('text', 'finish_reason')}


def recover_response(ledger, *, route, project_id, message_id, unit_key, input_binding, request_fp,
                     logical_request_fp=None, model=None, effort=None,
                     owner=None, scope=None, observation=None):
    """Read one exact paid answer; ambiguous, discarded or answerless attempts stay closed."""
    with _accounting_snapshot(ledger.db):
        rows = ledger.db.execute("SELECT artifact_id,kind,project_id,message_id,model,meta,created_at "
            "FROM artifacts WHERE kind=? AND project_id=? AND message_id IS ? AND "
            "CASE WHEN json_valid(meta) THEN json_extract(meta,'$.route')=? AND "
            "json_extract(meta,'$.unit_key')=? AND json_extract(meta,'$.input_binding')=? AND "
            "json_extract(meta,'$.request_fp')=? END ORDER BY artifact_id",
            (KINDS[0], project_id, message_id, route, unit_key, input_binding, request_fp)).fetchall()
        if not rows and logical_request_fp is not None:
            # An output-bound change rewrites the envelope fingerprint while the
            # prompt itself stays identical. A settled answer for the same prompt,
            # model and effort is reused; the send guard still refuses the resend.
            rows = ledger.db.execute("SELECT artifact_id,kind,project_id,message_id,model,meta,created_at "
                "FROM artifacts WHERE kind=? AND project_id=? AND message_id IS ? AND "
                "CASE WHEN json_valid(meta) THEN json_extract(meta,'$.route')=? AND "
                "json_extract(meta,'$.unit_key')=? AND json_extract(meta,'$.input_binding')=? AND "
                "json_extract(meta,'$.logical_request_fp')=? AND json_extract(meta,'$.model')=? AND "
                "json_extract(meta,'$.effort') IS ? END ORDER BY artifact_id",
                (KINDS[0], project_id, message_id, route, unit_key, input_binding,
                 logical_request_fp, model, effort)).fetchall()
        if route == 'reextract' and message_id is None and owner is not None and valid_hash(scope):
            from attachment_cloud_identity import recovery_rows
            rows.extend(recovery_rows(ledger.db, project_id=project_id, unit_key=unit_key,
                binding=input_binding, request_fp=request_fp, owner=owner, scope=scope,
                logical_request_fp=logical_request_fp, model=model, effort=effort))
        observed = observation if route == 'reextract' and message_id is not None else None
        _observe_recovery(observed, 'unknown' if rows else 'no_exact_rows')
        saved = None
        settled_failure = False
        for row in rows:
            reservation = _receipt_meta(row['meta'])
            maximum = _reserve_valid(reservation, row)
            results = _matching_bound_rows(ledger, KINDS[1], reservation['reservation_id'])
            dispositions = _matching_bound_rows(ledger, 'cloud_usage_disposition',
                                                reservation['reservation_id'])
            # Reasons surfaced below are proven by checks recover_response
            # already performs; a bare ValueError from the shared settlement
            # proof stays an ambiguous receipt, never permission to resend.
            ended = ('cloud_result_superseded' if dispositions and all(
                         _accounting_meta(item['meta']).get('disposition') == SUPERSEDED_LOCAL
                         for item in dispositions) else 'cloud_result_discarded')
            if not results:
                raise ValueError(ended if dispositions else 'cloud_result_missing')
            matches = [(_receipt_meta(r['meta']), r) for r in results]
            try:
                _, settled = _settled(reservation, maximum, matches)
            except ValueError:
                raise ValueError('cloud_receipt_invalid') from None
            if (len(matches) == 1 and not matches[0][0].get('disposition')
                    and _confirmed_rejection(matches[0][0], settled, reservation['model'])
                    and not dispositions):
                continue
            if dispositions:
                raise ValueError(ended)
            result_meta = matches[0][0]
            if not settled or result_meta.get('disposition'):
                if not result_meta.get('disposition') and _answerless_transport_failure(result_meta):
                    settled_failure = True
                    continue
                raise ValueError('cloud_result_unsettled')
            if (result_meta.get('http_class') != 'http_200'
                    or result_meta.get('error_kind')
                    or _validation_failures(ledger, reservation['reservation_id'], reservation)):
                # A settled failure is fully accounted and answered nothing: like a
                # confirmed rejection it holds no answer to reuse. The reservation
                # guard alone decides whether a new billed attempt is allowed.
                settled_failure = True
                continue
            evidence = reservation_evidence(ledger.db, row['artifact_id'])
            raw = ledger.db.execute("SELECT CASE WHEN typeof(content)='text' AND length(content)<=? "
                                   "THEN content END FROM artifacts WHERE artifact_id=?",
                                   (6 * cloud_client.response_limit(reservation["max_tokens"]) + 128, results[0]['artifact_id'])).fetchone()[0]
            answer = strict_json(raw)
            if not isinstance(answer, dict) or set(answer) != {'text', 'finish_reason'} or saved is not None:
                raise ValueError('cloud_answer_unresolved')
            answer = _saved_answer(answer, evidence['result'], reservation)
            saved = (evidence, {'status': 200, **answer, 'model': reservation['model'],
                                'usage': evidence['result']['usage']})
        if rows and saved is None:
            _observe_recovery(observed, 'settled_failure_only' if settled_failure
                              else 'confirmed_rejection_only')
        return saved


def record_result(ledger, reservation, metadata, *, answer=None):
    """Settle only a matching, validated result; repeat delivery is idempotent."""
    # Accounting owns its transaction.  In particular, a result callback can
    # run while a caller's transaction is open; do not commit or roll it back.
    if ledger.db.in_transaction:
        raise RuntimeError("cloud_result_owner_transaction_active")
    from semantic_runtime import reserve_artifact, _record_cloud_circuit_result_tx
    from semantic_circuit import PROVIDER_STOP_CLASSES, _write_provider_stop_tx
    error_kind = metadata.get("error_kind")
    http_class = metadata.get("http_class")
    if (http_class == "http_200" and metadata.get("usage") is None
            and error_kind != cloud_client.RESPONSE_TOO_LARGE):
        # An oversized response is the reader's own bound, not a failed price check: it is
        # charged at the reserved maximum and stays unsettled without stopping other sends.
        error_kind = "pricing_unverified"
    error = None
    if error_kind:
        # Rebuild the attempt's failure with its retry class; semantic_runtime
        # applies the cloud circuit's transient, contract and terminal policy.
        status = int(http_class[5:]) if isinstance(http_class, str) and http_class[5:].isdigit() else 0
        retryable = (False if error_kind in ("auth_error", "payment_required", "pricing_unverified")
                     else http_error(status)[1] if status and status != 200
                     else error_kind in ("transport", "timeout"))
        error = AnthropicError(error_kind, retryable=retryable, status=status)
    try:
        # Settle at the price table the reservation was made with: a result that arrives
        # after PRICE_VALID_UNTIL is still saved; only new sends stop (owner decision 2026-10-28).
        model = reservation["model"]
        if not isinstance(reservation.get("price_version"), str):
            raise AnthropicError("pricing_unverified", "result_mismatch")
        definition = _price_definition(model, reservation["price_version"])
        if metadata.get("model") != model or metadata.get("request_fp") != reservation["request_fp"]:
            raise AnthropicError("pricing_unverified", "result_mismatch")
        if "openai_error_code" in metadata and not _confirmed_openai_quota(metadata, model):
            raise AnthropicError("pricing_unverified", "result_mismatch")
        if "openai_429_diagnostic" in metadata and not _confirmed_openai_rate_diagnostic(metadata, model):
            raise AnthropicError("pricing_unverified", "result_mismatch")
        if "anthropic_error_code" in metadata and not _confirmed_anthropic_spend_limit(metadata, model):
            raise AnthropicError("pricing_unverified", "result_mismatch")
        if "anthropic_400_diagnostic" in metadata and not _confirmed_anthropic_usage_limit(metadata, model):
            raise AnthropicError("pricing_unverified", "result_mismatch")
        usage = definition["validate_usage"](metadata["usage"]) if metadata.get("usage") is not None else None
        evidence_error = result_evidence_error(metadata)
        if evidence_error is not None:
            raise AnthropicError("pricing_unverified", evidence_error)
        if "contract_error_detail" in metadata:
            error.detail = metadata["contract_error_detail"]
        maximum = _decimal(reservation["max_cost_usd"])
        cost = (usage_cost(usage, model=model, price_version=reservation["price_version"]) if usage is not None
                else Decimal(0) if _unbilled(metadata.get("http_class")) else maximum)
        if cost > maximum or (usage is not None and usage["output_tokens"] > reservation["max_tokens"]):
            raise AnthropicError("pricing_unverified", "cost_exceeds_reserve")
        result = _receipt_binding(reservation)
        request_id = metadata.get("request_id")
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id):
            request_id = None
        result.update(usage=usage, cost_usd=str(cost), http_class=metadata.get("http_class"),
                      request_id=request_id, error_kind=error_kind)
        if "openai_error_code" in metadata:
            result["openai_error_code"] = metadata["openai_error_code"]
        if "openai_429_diagnostic" in metadata:
            result["openai_429_diagnostic"] = metadata["openai_429_diagnostic"]
        if "anthropic_error_code" in metadata:
            result["anthropic_error_code"] = metadata["anthropic_error_code"]
        if "anthropic_400_diagnostic" in metadata:
            result["anthropic_400_diagnostic"] = metadata["anthropic_400_diagnostic"]
        if "contract_error_detail" in metadata:
            result["contract_error_detail"] = metadata["contract_error_detail"]
        if "answer_text_sha256_v1" in metadata:
            result["answer_text_sha256_v1"] = metadata["answer_text_sha256_v1"]
        if "answer_finish_reason_v1" in metadata:
            result["answer_finish_reason_v1"] = metadata["answer_finish_reason_v1"]
        if "disposition" in metadata:
            if metadata["disposition"] not in ("discarded_scope", "discarded_workday"):
                raise AnthropicError("pricing_unverified", "disposition_invalid")
            result["disposition"] = metadata["disposition"]
        content = (json.dumps(_saved_answer(answer, result, reservation), ensure_ascii=False)
                   if answer is not None and reservation.get('input_binding') is not None else '{}')
    except (AnthropicError, ValueError, KeyError, TypeError, InvalidOperation):
        _circuit_result(ledger, AnthropicError("pricing_unverified"))
        raise AnthropicError("pricing_unverified", "result_invalid") from None

    invalid = []

    def check():
        try:
            _stored_reservation(ledger, reservation, bound_only=True)
        except (AnthropicError, ValueError, KeyError, TypeError, InvalidOperation):
            invalid.append(True)

    def write():
        rows, stored = [], None
        if not invalid:
            try:
                rows = _matching_bound_rows(ledger, KINDS[1], reservation["reservation_id"])
                if len(rows) == 1:
                    stored = _accounting_meta(rows[0]["meta"])
            except (AnthropicError, ValueError, KeyError, TypeError, InvalidOperation):
                invalid.append(True)
        if invalid:
            _record_cloud_circuit_result_tx(ledger, AnthropicError("pricing_unverified"))
            return "invalid"
        if rows:
            if len(rows) != 1:
                _record_cloud_circuit_result_tx(ledger, AnthropicError("pricing_unverified"))
                return "conflict"
            saved_content = ledger.db.execute('SELECT content FROM artifacts WHERE artifact_id=?',
                                               (rows[0]['artifact_id'],)).fetchone()[0]
            if stored == result and (answer is None or saved_content == content):
                return "ok"
            # Preserve the conflict durably; accounting must never pick the cheaper result.
            ledger.artifact_add_tx(KINDS[1], "{}", project_id=reservation["project_id"],
                                   message_id=reservation.get("message_id"), model=model,
                                   meta={**result, "usage": None, "cost_usd": str(maximum),
                                         "error_kind": "pricing_unverified"})
            _record_cloud_circuit_result_tx(ledger, AnthropicError("pricing_unverified"))
            return "conflict"
        ledger.artifact_add_tx(KINDS[1], content, project_id=reservation["project_id"],
                               message_id=reservation.get("message_id"), model=model, meta=result)
        if error is not None and error.kind in PROVIDER_STOP_CLASSES:
            # A rejected account or key stops only its own provider; others stay usable.
            _write_provider_stop_tx(ledger, definition["provider"], error.kind)
        else:
            _record_cloud_circuit_result_tx(ledger, error)
        return "ok"

    outcome = reserve_artifact(ledger, check, write)
    if outcome != "ok":
        raise AnthropicError("pricing_unverified", "result_" + outcome)
    if error_kind == "pricing_unverified":
        raise AnthropicError("pricing_unverified", "usage_unknown")


def _superseded_disposition(ledger, reservation):
    """True when the reservation's one disposition row is a local replacement; never raises."""
    try:
        rows = _matching_bound_rows(ledger, "cloud_usage_disposition", reservation["reservation_id"])
        return len(rows) == 1 and _loads(rows[0]["meta"]).get("disposition") == SUPERSEDED_LOCAL
    except Exception:
        return False


def record_disposition_tx(ledger, reservation, disposition, *, reason=None):
    """Record a discarded or locally replaced unit in its owner's transaction without changing billing.

    The first disposition wins: discarding a reservation already replaced by local work
    writes nothing and returns the existing row. A replacement by local work finds its
    reservation at any age, as the guard that chose it does (maintenance keeps receipts a
    current patient context cites past the usage window); a discard needs a retained one.
    ``reason`` (a :data:`SUPERSEDE_REASONS` code, local replacement only) is stored as the
    row's ``supersede_reason``; it is a note and never part of the row's identity."""
    if not ledger.db.in_transaction:
        raise RuntimeError("cloud_disposition_transaction_required")
    if disposition not in _ENDED_DISPOSITIONS or reason is not None and (
            disposition != SUPERSEDED_LOCAL or reason not in SUPERSEDE_REASONS):
        raise ValueError("cloud_disposition_invalid")
    if disposition == SUPERSEDED_LOCAL or _superseded_disposition(ledger, reservation):
        _stored_reservation(ledger, reservation, bound_only=True, retained=False)
        existing = _matching_bound_rows(ledger, "cloud_usage_disposition", reservation["reservation_id"])
    else:
        _stored_reservation(ledger, reservation)
        existing = _matching_rows(ledger, "cloud_usage_disposition", reservation["reservation_id"])
    meta = _receipt_binding(reservation)
    meta["disposition"] = disposition
    if existing:
        if (len(existing) == 1 and disposition != SUPERSEDED_LOCAL
                and _disposition_core(_loads(existing[0]["meta"])) == {**meta, "disposition": SUPERSEDED_LOCAL}):
            meta["disposition"] = SUPERSEDED_LOCAL
        if (len(existing) != 1 or _disposition_core(_loads(existing[0]["meta"])) != meta
                or existing[0]["project_id"] != reservation["project_id"]
                or existing[0]["message_id"] != reservation.get("message_id")
                or existing[0]["model"] != reservation["model"]):
            raise AnthropicError("pricing_unverified", "disposition_conflict")
        return existing[0]["artifact_id"]
    if reason is not None:
        meta["supersede_reason"] = reason
    return ledger.artifact_add_tx("cloud_usage_disposition", "{}",
        project_id=reservation["project_id"], message_id=reservation.get("message_id"),
        model=reservation["model"], meta=meta)


def dryrun_tx(ledger, *, route, project_id, unit_key, input_chars=0, max_tokens=8192, requests=1, model=MODEL):
    """Record aggregate estimates in the caller's active success transaction."""
    if not ledger.db.in_transaction:
        raise RuntimeError("cloud_dryrun_transaction_required")
    definition = _price_definition(model)
    if (route not in ROUTES or type(input_chars) is not int or input_chars < 0
            or type(requests) is not int or requests < 0
            or type(max_tokens) is not int or not 1 <= max_tokens <= definition["max_tokens"]):
        raise ValueError("dryrun_invalid")
    return ledger.artifact_add_tx(KINDS[2], "{}", model=model,
                        meta={"route": route, "requests": requests, "input_chars": input_chars,
                              "estimated_input_tokens": (input_chars + 2) // 3,
                              "estimated_output_tokens": max_tokens * requests,
                              "price_version": definition["price_version"]})

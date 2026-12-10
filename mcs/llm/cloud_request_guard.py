"""クラウド要求の所有と同一入力の再送を、保存済みの予約・結果の記録から判定する。"""
from __future__ import annotations

from collections.abc import Mapping
from decimal import InvalidOperation
from typing import NamedTuple
import json
import math
import re
import sqlite3
import time

import cloud_client
import provider_registry
from anthropic_client import AnthropicError
from cloud_usage_accounting import (
    KINDS, PROFILE_MAX_TOKENS, PROVIDERS, _accounting_meta, model_provider, _accounting_snapshot,
    _confirmed_account_rejection, _matching_bound_rows, _price_definition,
    _receipt_meta, _reserve_valid, _settled, profile_contract_valid, reservation_evidence_batch)
import cloud_usage_record
from cloud_usage_record import (SUPERSEDE_ROUTES, SUPERSEDED_LOCAL, _ENDED_DISPOSITIONS, _INLINE_DISPOSITIONS,
                               _never_sent, _resendable_failure, _superseded_local_ended)
import cloud_usage_tally
from ledger_cloud_usage_guard import CLOUD_USAGE_UNIT_KEY_SQL
from llm_retry import CLOUD_MAX_ATTEMPTS, http_error
from mcs_util import payload_hash, strict_json, valid_hash


# LP4's shared three-way ending for a cloud-owned unit. ``defer`` waits for a
# transient stop, ``hold`` keeps an unresolved paid unit out of local work, and
# ``local`` releases the unit to local replacement. Only these key-loss codes
# are permanent in themselves; every other private-key problem may be a
# security or formatting stop a person must repair rather than an absent key.
TERMINAL_KEY_LOSS_CODES = frozenset({"env_file_missing", "key_missing"})
TERMINAL_LOSS_CODES = TERMINAL_KEY_LOSS_CODES | {"expired"}
UNIT_VERDICTS = frozenset({"defer", "hold", "local"})


class UnitDecision(NamedTuple):
    """The shared three-way ending of one cloud-owned unit."""
    verdict: str
    code: str | None
    replace: bool

    @property
    def keeps_cloud(self):
        """Whether accounting ownership must still exclude the local result.

        A terminal stop releases the unit only through its replacement receipt;
        until that write, local work may run but must not satisfy the cloud unit.
        """
        return self.verdict != "local" or self.replace


def classify_unit_stop(stop, *, progress, history, cloud_requested=True):
    """One shared ``(verdict, code, replace)`` judgment for a cloud unit stop.

    ``progress`` is whether cloud work for the unit has already been stored,
    ``history`` whether any paid reservation exists. ``replace`` means the
    unit may record its earlier paid requests as superseded by local work; it
    is never permission to erase them. A wait for a cloud this installation
    never asked for the unit is a hold, not a promise that anything can come back."""
    import cloud_send_admission
    stage, code = stop if type(stop) is tuple and len(stop) == 2 else ("pre_send", "unknown")
    code = code if code in cloud_send_admission.REFUSAL_CODES else "unknown"
    verdict = cloud_send_admission.classify_refusal(stage, code, progress=progress)
    if verdict == "defer" and not cloud_requested:
        verdict = "hold"
    return verdict, code, verdict == "local" and (history or stage != "pre_send")


def terminal_loss_code(cfg=None, *, root=None, provider=None, settings=None, key_present=None):
    """The permanent cloud-loss stop for this installation, or None.

    A cloud window whose ``until`` has passed is definitive. A key that is
    absent because its private file or key entry is absent is definitive too.
    A temporarily unreadable or malformed file is not: it neither proves loss
    nor permits a paid request to be replaced.
    """
    try:
        import cloud_policy
        if settings is None:
            if cfg is None:
                from mcs_util import load_config
                cfg = load_config()
            settings, _errors = cloud_policy.resolve_settings(cfg, root)
        if cloud_policy.setting_block_reason(settings) == "expired":
            return "expired"
        provider = provider or settings.get("provider")
        module = provider_registry.provider_module(provider)
        # The unit's guard passes the key observation it already made (selected
        # for an unpinned unit, provider-specific for a pinned one). Coarse
        # ownership scans have no unit yet and use the provider's own reader.
        if module is None:
            return None
        if key_present is None:
            key_present = bool(cloud_policy.provider_key(provider, root))
        if key_present:
            return None
        problem = cloud_policy.private_env_problem(module.KEY_ENV, root)
        return problem if problem in TERMINAL_LOSS_CODES else None
    except (AnthropicError, OSError, ValueError, TypeError, KeyError):
        return None


def owned_unit_decision(cfg, *, route, project_id, owned, off_reason=None,
                        progress=True, history=True, cloud_requested=True):
    """The shared ending decision for one cloud-owned unit.

    ``owned`` is the caller's accounting ownership observation. Explicit
    scope revocation releases without replacement: the unit is outside cloud
    scope, not evidence of cloud loss. A closed send route alone is not an
    ``off_reason`` here because it retires new sends while paid recovery must
    continue. Key loss and expiry pass through the same classifier everywhere.
    """
    if not owned:
        return UnitDecision("local", None, False)
    import cloud_policy
    if cloud_policy.scope_revoked(cfg, route, project_id):
        return UnitDecision("local", "scope", False)
    if off_reason is None:
        return UnitDecision("hold", "cloud_owned", False)
    verdict, code, replace = classify_unit_stop(("pre_send", off_reason),
                                                progress=progress, history=history,
                                                cloud_requested=cloud_requested)
    return UnitDecision(verdict, code, replace)


def owns_request(db, *, route, project_id, message_id):
    """A durable reservation already owns this message's cloud unit on `route`.

    Send closure retires new sends, never the ownership a prior reservation
    created: the unit must still reach recovery or stay unresolved."""
    return owns_any_request(db, route=route, project_id=project_id, message_ids=[message_id])


def owns_unit_request(db, *, route, project_id, unit_key):
    """owns_request keyed on a durable unit_key for targets without a message id —
    attachment pages reserve `attachment_ocr:<id>:<page>:cloud`. A reservation
    whose meta binds the key but cannot prove a different route stays a
    conservative hold.

    The literal kind and the shared unit-key expression keep the scan narrow;
    rows proven ended by their bound local-replacement receipt own nothing."""
    rows = db.execute(f"SELECT project_id,message_id,model,meta FROM artifacts WHERE kind='{KINDS[0]}' "
        f"AND project_id=? AND {CLOUD_USAGE_UNIT_KEY_SQL}=? AND json_valid(meta) "
        "AND (json_extract(meta,'$.route')=? OR json_extract(meta,'$.route') IS NULL)",
        (project_id, unit_key, route)).fetchall()
    for row in rows:
        try:
            reservation = _receipt_meta(row['meta'])
        except (AnthropicError, ValueError, TypeError, KeyError):
            return True
        if not _superseded_local_ended(db, reservation, row):
            return True
    return False


def owns_member_request(db, *, route, project_id, target_id, identity=None):
    """Whether an unresolved reservation forbids member `target_id`'s local
    path — three verdicts, not strict equality. A candidate row already binds
    the target somewhere (row message_id or any member field); inside it:

    - Member fields (logical_target_id / owner.semantic_target_id) present:
      the reservation is a semantic member unit and it reached the target
      filter — hold, even when the fields contradict each other.
    - Member fields absent and the reservation is intact (valid meta with a
      unit_key and a message_id matching its row): provably a complete
      non-member unit — the member binding a member unit requires is missing
      — so it stays a send guard only and never forbids local.
    - Anything else (unparsable meta, missing unit/message identity):
      unproven — unknown paid state must never release the member to local.

    Only reservations on `route`, or unable to prove a different one, count.

    `identity` is the current request's verified unit tuple
    (target, semantic_source, phase) shared with the send guard. With it, a
    member-bound row still counts only after its own strict receipt and
    _reserve_valid checks pass and its _semantic_financial_identity proves
    the same input — a verified different unit stays a send guard, while an
    unverifiable or malformed member row still holds. A non-None identity
    that is malformed itself owns the member outright: an unproven current
    request never releases local. Generation and model differences inside a
    valid identity do not make a different input — same (target, source,
    phase) still owns. A member-bound row that passes those receipt checks but
    is ended by its one bound ``superseded_local`` disposition owns nothing,
    whatever its identity: local work already replaced it and it is never
    sent or adopted again."""
    if identity is not None and not (
            type(identity) is tuple and len(identity) == 3
            and type(identity[0]) is int and identity[0] > 0 and identity[0] == target_id
            and isinstance(identity[1], str)
            and re.fullmatch(r'[0-9a-f]{64}', identity[1]) is not None
            and identity[2] in ('facts', 'summary')):
        return True
    # model and project_id ride along so a member-bound row can run the full
    # _reserve_valid row checks before a verified different unit is skipped.
    rows = db.execute("SELECT message_id, project_id, model, meta FROM artifacts WHERE kind=? AND project_id=? AND ("
        "(message_id=? AND NOT json_valid(meta)) OR "
        "(json_valid(meta) AND (json_extract(meta,'$.route')=? OR json_extract(meta,'$.route') IS NULL) "
        "AND (message_id=? OR json_extract(meta,'$.message_id')=? "
        "OR json_extract(meta,'$.logical_target_id')=? "
        "OR json_extract(meta,'$.owner.semantic_target_id')=?)))",
        (KINDS[0], project_id, target_id, route,
         target_id, target_id, target_id, target_id)).fetchall()
    for row in rows:
        # With an identity every candidate is receipt-parsed before any
        # member/nonmember classification: json_extract reads the first of
        # duplicate keys while json.loads keeps the last, so a row that hides
        # member fields behind "owner":{...},"owner":null would otherwise skip
        # strict validation entirely via the non-member branch.
        try:
            meta = _receipt_meta(row["meta"]) if identity is not None else json.loads(row["meta"])
        except (TypeError, ValueError):
            return True
        if not isinstance(meta, dict):
            return True
        owner = meta.get("owner")
        if (meta.get("logical_target_id") is not None
                or isinstance(owner, dict) and owner.get("semantic_target_id") is not None):
            if identity is None:
                return True
            try:
                _reserve_valid(meta, row)
                old_identity = _semantic_financial_identity(meta)
            except (AnthropicError, ValueError, TypeError, KeyError):
                return True
            if old_identity is not None and old_identity != identity:
                continue
            # A valid request local work already replaced (superseded_local) owns nothing:
            # its send stays refused and its answer is never adopted.
            if _superseded_local_ended(db, meta, row):
                continue
            return True
        if (isinstance(meta.get("unit_key"), str) and meta["unit_key"]
                and meta.get("message_id") == row["message_id"]):
            continue
        return True
    return False


def owns_any_request(db, *, route, project_id, message_ids):
    """owns_request over a set of member targets: thread jobs reserve per
    member, so ownership is membership in the job's payload targets. A
    reservation whose meta cannot prove a different route stays a
    conservative hold — never an authorization to restart a unit locally.
    Rows proven ended by their bound local-replacement receipt own nothing."""
    ids = sorted({m for m in message_ids if type(m) is int and m > 0})
    if not ids:
        return False
    q = ",".join("?" * len(ids))
    rows = db.execute("SELECT project_id,message_id,model,meta FROM artifacts WHERE kind=? AND project_id=? AND ("
        "(json_valid(meta) AND json_extract(meta,'$.route')=? AND "
        f"(message_id IN ({q}) OR json_extract(meta,'$.message_id') IN ({q}) "
        f"OR json_extract(meta,'$.unit_key') IN ({q}) "
        f"OR json_extract(meta,'$.logical_target_id') IN ({q}) "
        f"OR json_extract(meta,'$.owner.semantic_target_id') IN ({q}))) OR "
        f"(message_id IN ({q}) AND (NOT json_valid(meta) OR json_extract(meta,'$.route') IS NULL)) "
        ")",
        (KINDS[0], project_id, route, *ids, *ids,
         *(str(m) for m in ids), *ids, *ids, *ids)).fetchall()
    for row in rows:
        try:
            reservation = _receipt_meta(row['meta'])
        except (AnthropicError, ValueError, TypeError, KeyError):
            return True
        if not _superseded_local_ended(db, reservation, row):
            return True
    return False


def _logical_request_fp(body):
    """Identify the same prompt across the two supported provider envelopes."""
    system = body.get('system', body.get('instructions'))
    prompt = body.get('input')
    if prompt is None:
        messages = body.get('messages')
        if not isinstance(messages, list) or len(messages) != 1 or not isinstance(messages[0], dict):
            return None
        if messages[0].get('role') != 'user':
            return None
        prompt = messages[0].get('content')
        if isinstance(prompt, list):
            if any(not isinstance(part, dict) or part.get('type') != 'text'
                   or not isinstance(part.get('text'), str) for part in prompt):
                return None
            prompt = ''.join(part['text'] for part in prompt)
    if not isinstance(system, str) or not isinstance(prompt, str):
        return None
    return payload_hash({'system': system, 'prompt': prompt})


def _semantic_financial_target(meta):
    owner = meta.get('owner')
    target = meta.get('logical_target_id')
    if (not isinstance(owner, dict) or type(target) is not int or target <= 0
            or target != meta.get('message_id') or type(owner.get('semantic_target_id')) is not int
            or owner.get('semantic_target_id') != target):
        return None
    return target


def _semantic_financial_identity(meta):
    """Verify the historical unit fingerprint before comparing raw source and phase."""
    target = _semantic_financial_target(meta)
    if target is None:
        return None
    owner = meta['owner']
    source, generation, phase = (owner.get('semantic_source'), owner.get('semantic_generation'),
                                 owner.get('semantic_phase'))
    if (not isinstance(source, str) or re.fullmatch(r'[0-9a-f]{64}', source) is None
            or not isinstance(generation, str) or not generation or len(generation) > 1024
            or phase not in ('facts', 'summary')):
        return None
    expected = payload_hash({'target': target, 'source': source, 'generation': generation, 'phase': phase})
    if meta.get('logical_unit_fp') != expected:
        return None
    return target, source, phase


def _semantic_generation_identity(meta):
    """Verify a semantic unit including the interpretation generation it answered."""
    identity = _semantic_financial_identity(meta)
    if identity is None:
        return None
    generation = meta['owner'].get('semantic_generation')
    return (*identity[:2], generation, identity[2])


# Member-bound semantic reservations carry generation/source/phase from the
# first target-aware semantic rollout (commit a4d590c74, 2026-10-30 00:46:08 +09).
# Rows before that boundary cannot prove which member or interpretation they
# answered; their shape is nevertheless a complete, valid legacy receipt.
SEMANTIC_MEMBER_BINDING_START_EPOCH = 1793288768.0


def _prebinding_semantic_reservation(meta, row):
    """Whether a valid receipt is the pre-member-binding semantic format."""
    owner = meta.get('owner')
    return (meta.get('route') == 'semantic_backlog'
            and isinstance(meta.get('unit_key'), str)
            and re.fullmatch(r'semantic:[0-9]+:[0-9a-f]+', meta['unit_key']) is not None
            and type(row['created_at']) in (int, float)
            and row['created_at'] < SEMANTIC_MEMBER_BINDING_START_EPOCH
            and isinstance(owner, dict)
            and all(key not in owner for key in (
                'semantic_target_id', 'semantic_source', 'semantic_generation', 'semantic_phase'))
            and meta.get('logical_target_id') is None
            and meta.get('logical_unit_fp') is None
            and meta.get('logical_request_fp') is None
            and meta.get('input_binding') is None)


def _legacy_request_effort(previous, current_body):
    """The effort an older record without one was proven to have sent, else None.
    The prompt is not persisted; each provider knows its own old request shape."""
    return next((effort for module in provider_registry.PROVIDER_MODULES.values()
                 if (effort := module.legacy_request_effort(previous, current_body)) is not None), None)


def _selection_differs(previous, candidate, current_body):
    if previous['model'] != candidate['model']:
        return True
    new_effort = candidate.get('effort')
    if not isinstance(new_effort, str):
        return False
    old_effort = previous.get('effort')
    if old_effort is None:
        old_effort = _legacy_request_effort(previous, current_body)
    return isinstance(old_effort, str) and old_effort != new_effort


def _answer_stale(previous, candidate, current_body, answer_current):
    """Whether a confirmed success may be bought again: the candidate differs from it (another
    model or a proven other effort) and the configuration no longer gives the answering provider
    the contract it was bought under (``answer_current`` judges a request contract,
    cloud_profile_contract.answer_current under the live configuration). Without that judge only
    the candidate's own provider is known. The identical request, one whose effort is unproven,
    an unknown contract and an unverified configuration never buy an answer again."""
    if not _selection_differs(previous, candidate, current_body):
        return False
    if answer_current is None:
        return model_provider(previous['model']) == model_provider(candidate['model'])
    from cloud_profile_contract import request_contract
    effort = previous['effort'] if 'effort' in previous else _legacy_request_effort(previous, current_body)
    contract = request_contract(model_provider(previous['model']), previous['model'], effort)
    return contract is not None and answer_current(contract) is False


def _verified_request_history(ledger, *, route, project_id, message_id, unit_key):
    """Enumerate the unit's reservation/result history and prove it well-formed:
    every receipt parses, every reservation validates, and each result settles
    against exactly one reservation. Unverifiable rows raise — they never
    pass silently. Returns the reservation rows for the caller's own scan."""
    # Each kind is processed separately. Ordering within kind lets SQLite seek by kind and patient.
    records = ledger.db.execute("SELECT artifact_id,kind,project_id,message_id,model,meta,created_at "
        "FROM artifacts WHERE kind IN (?,?) AND project_id=? AND (message_id IS ? OR ?='semantic_backlog') AND "
        "CASE WHEN typeof(meta)!='text' OR length(meta)>32768 OR NOT json_valid(meta) THEN 1 "
        "WHEN json_type(meta)!='object' THEN 1 "
        "WHEN (json_extract(meta,'$.route')=? OR json_type(meta,'$.route') IS NULL) AND "
        "(json_extract(meta,'$.unit_key')=? OR ? IN ('semantic_backlog','patient_context','reextract')) THEN 1 "
        "ELSE EXISTS (SELECT 1 FROM json_tree(meta) "
        "WHERE key IS NOT NULL GROUP BY parent,key HAVING COUNT(*)>1) END ORDER BY kind,artifact_id",
        (KINDS[0], KINDS[1], project_id, message_id, route,
         route, unit_key, route)).fetchall()
    rows = [row for row in records if row['kind'] == KINDS[0]]
    # Fiscal totals have a month window; same-input evidence does not. A
    # retained result without its exact reservation cannot prove a fresh input.
    reservations = {}
    try:
        for row in rows:
            previous = _receipt_meta(row['meta'])
            maximum = _reserve_valid(previous, row)
            reservations.setdefault(previous['reservation_id'], []).append((previous, maximum))
    except (AnthropicError, InvalidOperation, ValueError, TypeError, KeyError, OverflowError):
        raise _classified(AnthropicError('budget_exceeded', 'cloud_unit_unresolved'),
                          'receipt_inconsistent') from None
    checked_results = {}
    for row in records:
        if row['kind'] != KINDS[1]:
            continue
        try:
            result = _receipt_meta(row['meta'])
            rid = result.get('reservation_id')
            if not isinstance(rid, str) or re.fullmatch(r'[0-9a-f]{32}', rid) is None:
                raise ValueError('result_invalid')
            checked_results.setdefault(rid, []).append((result, row))
        except (InvalidOperation, ValueError, TypeError, KeyError, OverflowError):
            raise _classified(AnthropicError('pricing_unverified', 'cloud_unit_unresolved'),
                              'receipt_inconsistent') from None
    for rid, results in checked_results.items():
        matches = reservations.get(rid, [])
        if len(matches) != 1:
            raise _classified(AnthropicError('budget_exceeded', 'cloud_unit_unresolved'), 'receipt_inconsistent')
        previous, maximum = matches[0]
        try:
            # Validate the complete result set: two individually valid rows
            # are still ambiguous accounting, including on a same-prompt retry.
            _settled(previous, maximum, results)
        except (AnthropicError, InvalidOperation, ValueError, TypeError, KeyError, OverflowError):
            raise _classified(AnthropicError('pricing_unverified', 'cloud_unit_unresolved'),
                              'receipt_inconsistent') from None
    return rows


def unbound_member_history(ledger, *, route, project_id, message_id, unit_key, target_id,
                           identity=None):
    """Prove member `target_id` holds no paid unit on `route`: inside one
    accounting snapshot the fiscal tally is valid, the unit's whole
    reservation/result history verifies, and no reservation provably binds
    the member. A tainted or ambiguous history proves nothing — it never
    releases the member to a local path. `identity` scopes the ownership
    verdict to the current request's verified unit tuple; the history and
    tally checks are unchanged and run regardless."""
    try:
        with _accounting_snapshot(ledger.db):
            if cloud_usage_tally._tally(ledger).invalid:
                return False
            _verified_request_history(ledger, route=route, project_id=project_id,
                                      message_id=message_id, unit_key=unit_key)
            return not owns_member_request(ledger.db, route=route,
                                           project_id=project_id, target_id=target_id,
                                           identity=identity)
    except (AnthropicError, sqlite3.Error):
        return False


# Fixed classification of an accounting refusal, set where it is decided and read only by
# the history observation. It never changes the exception, its detail or any decision.
HISTORY_REFUSALS = frozenset({"repeat_success", "repeat_failed", "repeat_unsettled",
                              "result_missing", "disposition", "receipt_inconsistent"})
# The guard's final branch after the one validated result of the same request. Only
# _classified sets verified_repeat, so a converted or foreign exception never carries it.
REPEAT_REFUSALS = frozenset({"repeat_success", "repeat_failed", "repeat_unsettled"})
# Owner decision 2026-11-25: the same logical request may be billed for the first
# send plus five failure retries; the next verified repeat refuses like any other.
# Narrowed 2026-12-03 for NO_RESEND_AFTER_VALIDATION_ROUTES (patient context): an answer local
# validation rejected there is never resent, so it neither uses nor counts toward this limit;
# reextract and semantic keep it. A length stop resent under a larger output bound counts on
# every route. A constant, not a setting.
FAILED_SEND_BILLED_LIMIT = CLOUD_MAX_ATTEMPTS


def _classified(error, refusal):
    error.history_refusal = refusal
    error.verified_repeat = refusal in REPEAT_REFUSALS
    return error


def _repeat_comparison(previous, candidate, field):
    nullable = field in ('effort', 'profile')
    def valid(value):
        if field == 'max_tokens':
            return type(value) is int and value > 0
        return (value is None and nullable) or type(value) is str
    if field not in previous and field not in candidate:
        return 'unknown'
    if field not in previous:
        return 'stored_absent' if valid(candidate[field]) else 'unknown'
    if field not in candidate:
        return 'current_absent' if valid(previous[field]) else 'unknown'
    old, new = previous[field], candidate[field]
    if not valid(old) or not valid(new):
        return 'unknown'
    return 'same' if type(old) is type(new) and old == new else 'different'


def _repeat_observation(previous, candidate, match):
    values = {label + '_cmp': _repeat_comparison(previous, candidate, field) for label, field in (
        ('unit_key', 'unit_key'), ('binding', 'input_binding'), ('request_fp', 'request_fp'),
        ('model', 'model'), ('effort', 'effort'), ('profile', 'profile'), ('max_tokens', 'max_tokens'))}
    exact = ('unit_key_cmp', 'binding_cmp', 'request_fp_cmp')
    # Precedence groups observations; it does not establish why recovery missed.
    reason = ('recovery_not_requested' if 'input_binding' not in candidate else
              'unit_key_mismatch' if values['unit_key_cmp'] == 'different' else
              'stored_binding_missing' if values['binding_cmp'] == 'stored_absent' else
              'input_binding_mismatch' if values['binding_cmp'] == 'different' else
              'request_envelope_mismatch' if values['request_fp_cmp'] == 'different' else
              'exact_keys_same_unexplained' if all(values[key] == 'same' for key in exact) else
              'observation_unknown')
    return {**values, 'guard_match': match, 'primary_reason': reason}


# A request without its result is replaced by local work only after the longest live send and
# adoption could still land it: the attempt's own wait plus the 900 s unit deadline and the
# commit margin. The adoption fence (_published_version) covers a suspended clock.
RESULT_STALE_MARGIN_S = 905


def _result_stale(row, previous, now):
    """True once a reservation without its result is past the replacement threshold; never raises."""
    try:
        timeout = previous.get('timeout_seconds')
        if type(timeout) not in (int, float) or not math.isfinite(timeout) \
                or not 0 < timeout <= cloud_client.ATTEMPT_TIMEOUT_CEILING:
            timeout = cloud_client.ATTEMPT_TIMEOUT_CEILING
        created = row['created_at']
        current = time.time() if now is None else now
        if (type(created) not in (int, float) or not math.isfinite(created)
                or type(current) not in (int, float) or not math.isfinite(current)):
            return False
        return created + timeout + RESULT_STALE_MARGIN_S <= current
    except Exception:
        return False


def _guard_repeated_request(ledger, candidate, *, current_body=None, local_fallback=False,
                            supersede=None, supersede_reasons=None, already_ended=None, now=None,
                            account_stopped=False, cloud_lost=False, answer_current=None):
    """Keep an unresolved or already answered logical request from being sent again.

    With ``supersede`` (a list; local fallback on a :data:`SUPERSEDE_ROUTES` route) the guard
    also judges which paid requests local work may replace. A reservation already ended by a
    disposition, or whose result carries a discarded one, passes without a new row. A verified
    same request of this unit key whose result is still missing past
    :data:`RESULT_STALE_MARGIN_S` is appended to the list instead of refusing. On patient
    context a settled repeat is appended too. On the other routes only a request the send path
    will never send again is: every own-unit row of it is appended once one row is missing
    past the threshold, is a failure :func:`_resendable_failure` refuses, or the retryable
    failures reach :data:`FAILED_SEND_BILLED_LIMIT`; a success, a request still resendable
    and a result without settlement younger than the threshold refuse as before.
    ``supersede_reasons`` (a dict) then maps each appended reservation id to its
    :data:`SUPERSEDE_REASONS` code, and ``already_ended`` (a list, optional) collects the ids of
    this unit's same-prompt requests a ``superseded_local`` row already ended. On the
    send path (``local_fallback`` false) a proven same request whose verified results
    are retryable cloud failures may be sent again as a separate billed attempt, at most
    :data:`FAILED_SEND_BILLED_LIMIT` billed attempts in total; a provider-proven
    refusal (``contract_error_detail``) is never resent or counted, nor is a length stop under
    an unchanged output bound or, on patient context, any answer local validation rejected; local fallback
    never passes a settled failure without a disposition. Everything else refuses exactly as
    without it. Without ``local_fallback`` the clock is never read.

    ``account_stopped`` (the provider's account stop latched the circuit until a person
    resumes it, owner decision of 2026-12-03) and ``cloud_lost`` (the provider's key is
    permanently absent or the cloud period expired) let the strict replacement also end a
    request the send path would send again: each own-unit row of that provider whose result
    is settled (a paid answer included) or answered nothing (not sent, or a 4xx without usage),
    which is then never sent or adopted again. Terminal cloud loss also reaches another chunk
    prompt bound to the same unit input. A result still missing before its stale threshold,
    and any other unsettled one, refuses as before."""
    if supersede is not None and (type(supersede) is not list or not local_fallback
                                  or candidate.get('route') not in SUPERSEDE_ROUTES):
        raise ValueError('cloud_supersede_scope_invalid')
    # Semantic and reextract replace only a request that can never be sent again, and
    # semantic also one an account stop holds (``account_stopped``).
    strict = supersede is not None and candidate['route'] != 'patient_context'
    if strict and type(supersede_reasons) is not dict or already_ended is not None and (
            not strict or type(already_ended) is not list):
        raise ValueError('cloud_supersede_scope_invalid')
    ended_rows, retryable_rows, free_rows = [], [], []
    rows = _verified_request_history(ledger, route=candidate['route'],
        project_id=candidate['project_id'], message_id=candidate['message_id'],
        unit_key=candidate['unit_key'])
    result_map = None
    disposition_ids = None
    candidate_occurrence, occurrence_checked = None, False
    failed_sends = 0
    retry_cap_reached = False
    for row in rows:
        refusal = None
        guard_match = None
        superseded = stale = None
        try:
            previous = _receipt_meta(row['meta'])
            maximum = _reserve_valid(previous, row)
            if candidate['route'] == 'semantic_backlog':
                old_target = _semantic_financial_target(previous)
                new_target = _semantic_financial_target(candidate)
                if old_target is not None and new_target is not None and old_target != new_target:
                    continue
                old_identity = _semantic_generation_identity(previous)
                new_identity = _semantic_generation_identity(candidate)
                if old_identity is not None and new_identity is not None and old_identity != new_identity:
                    # A worker can resume the very same job after its local model
                    # changes. The generation alone cannot make its identical
                    # paid cloud prompt a new request of that attempt.
                    same_attempt = (previous['unit_key'] == candidate['unit_key']
                                    and old_identity[:2] == new_identity[:2]
                                    and old_identity[3] == new_identity[3])
                    if not same_attempt:
                        continue
                if new_identity is not None and _prebinding_semantic_reservation(previous, row):
                    # The first target-aware rollout made interpretation generation part of
                    # the semantic unit. Earlier receipts can neither be reused for a reprocess
                    # nor prove that they answered this member's current generation; keeping them
                    # as duplicate evidence wedged every later send in the project. They remain
                    # fiscally valid, but a generation-bound candidate is allowed one fresh unit.
                    continue
            old_fp, new_fp = previous.get('logical_request_fp'), candidate.get('logical_request_fp')
            if (local_fallback and candidate['route'] == 'patient_context'
                    and candidate['unit_key'] == 'summary' and old_fp != new_fp):
                new_fp = _context_summary_fallback_fp(current_body, previous)
            prompt_verified = False
            # Only this unit key's own requests are replaced: another unit (another source,
            # contract or provider) holding the same prompt keeps its refusal.
            own_unit = previous.get('unit_key') == candidate['unit_key']
            same_provider = model_provider(previous['model']) == model_provider(candidate['model'])
            same_input = (isinstance(previous.get('input_binding'), str)
                          and previous.get('input_binding') == candidate.get('input_binding'))
            cloud_loss_unit_input = bool(cloud_lost and own_unit and same_input)
            if old_fp is not None and new_fp is not None:
                if old_fp != new_fp:
                    if not cloud_loss_unit_input:
                        continue
                    guard_match = 'cloud_loss_unit_input'
                else:
                    prompt_verified = True
                    guard_match = 'logical_equal'
            elif _legacy_request_effort(previous, current_body) is not None:
                prompt_verified = True
                guard_match = 'legacy_low_verified'
            else:
                guard_match = 'legacy_unproven'
            if (candidate['route'] == 'reextract' and candidate.get('message_id') is None
                    and isinstance(candidate.get('owner'), dict)
                    and candidate['owner'].get('source_type') == 'attachment_ocr'):
                from attachment_cloud_identity import occurrence
                if not occurrence_checked:
                    candidate_occurrence = occurrence(ledger.db, candidate)
                    occurrence_checked = True
                old_source = occurrence(ledger.db, previous) if candidate_occurrence is not None else None
                if (old_source is not None
                        and old_source[0]['source_key'] != candidate_occurrence[0]['source_key']):
                    continue
            # Legacy reservations contain only an envelope hash. A model or
            # token-limit change cannot prove that their prompt is different.
            if result_map is None:
                result_map = {}
                disposition_ids = {}
                results = ledger.db.execute("SELECT artifact_id,kind,project_id,message_id,model,meta,created_at "
                    "FROM artifacts WHERE kind IN (?,?) AND project_id=? AND (message_id IS ? OR ?='semantic_backlog') "
                    "ORDER BY artifact_id",
                    (KINDS[1], 'cloud_usage_disposition', candidate['project_id'],
                     candidate['message_id'], candidate['route']))
                for result_row in results:
                    result_meta = _receipt_meta(result_row['meta'])
                    reservation_id = result_meta.get('reservation_id')
                    if result_row['kind'] == 'cloud_usage_disposition':
                        if not isinstance(reservation_id, str) or re.fullmatch(r'[0-9a-f]{32}', reservation_id) is None:
                            raise ValueError('invalid_disposition')
                        value = result_meta.get('disposition')
                        # an unreadable value is kept as None: it blocks and never raises here
                        disposition_ids.setdefault(reservation_id, set()).add(
                            value if type(value) is str else None)
                    else:
                        result_map.setdefault(reservation_id, []).append((result_meta, result_row))
            if previous['reservation_id'] in disposition_ids:
                ended = disposition_ids[previous['reservation_id']]
                if local_fallback and candidate['route'] in SUPERSEDE_ROUTES:
                    # Local work already replaced this request; it is never sent again.
                    if ended == {SUPERSEDED_LOCAL}:
                        if already_ended is not None and own_unit and (prompt_verified or cloud_loss_unit_input):
                            already_ended.append(previous['reservation_id'])
                        continue
                    # First disposition wins: an ended request needs no new row.
                    if supersede is not None and ended <= _ENDED_DISPOSITIONS:
                        continue
                superseded = SUPERSEDED_LOCAL in ended
                refusal = 'disposition'
                raise ValueError('discarded')
            matches = result_map.get(previous['reservation_id'], [])
            if not matches:
                refusal = 'result_missing'   # no result yet: the send's outcome is unknown, not a broken receipt
                # Staleness is the missing result's own age diagnostic; the prompt
                # and unit proofs gate only what that age may decide below.
                stale = _result_stale(row, previous, now)
                if supersede is not None and own_unit and stale and (
                        prompt_verified or cloud_loss_unit_input and same_provider):
                    if strict:
                        ended_rows.append((_accounting_meta(row['meta']), 'result_missing_stale'))
                    else:
                        supersede.append(_accounting_meta(row['meta']))
                    continue
            _, settled = _settled(previous, maximum, matches)
            result = matches[0][0]
            validation_rows = cloud_usage_record._validation_failures(ledger, previous['reservation_id'], previous)
            validation_failed = bool(validation_rows)
            if result.get('disposition'):
                # record_result writes only a discarded value inline; anything else blocks
                if supersede is not None and result['disposition'] in _INLINE_DISPOSITIONS:
                    continue
                refusal = 'disposition'
                raise ValueError('discarded')
            http_class = result.get('http_class')
            if strict and own_unit and (prompt_verified or cloud_loss_unit_input):
                # Account stops and key loss belong to one provider. A same-prompt
                # row another provider may still answer never becomes evidence
                # for this provider's terminal replacement.
                terminal_stop = (account_stopped or cloud_lost) and same_provider
                if terminal_stop and (settled or _answerless_rejection(result)):
                    ended_rows.append((_accounting_meta(row['meta']),
                                       'account_stopped' if account_stopped else 'cloud_lost'))
                    continue
                # Collected here and decided after the scan: whether the request can ever
                # be sent again depends on all of its rows (the shared retry cap).
                if (_never_sent(result, settled) or _confirmed_account_rejection(result, previous['model'])
                        or (http_class == 'http_429' and result.get('error_kind') == 'rate_limited'
                            and result.get('usage') is None)):
                    free_rows.append((_accounting_meta(row['meta']), 'not_billed'))
                    continue
                successful = (not validation_failed and result.get('usage') is not None
                              and http_class == 'http_200' and result.get('error_kind') is None)
                if successful:
                    refusal = 'repeat_success'
                    raise ValueError('already_sent_or_unknown')
                if not settled:
                    # Charged at its maximum and never settled: the same age rule as a
                    # missing result decides whether anything may still change it.
                    refusal = 'repeat_unsettled'
                    if not _result_stale(row, previous, now):
                        raise ValueError('already_sent_or_unknown')
                if _resendable_failure(previous, candidate, result, settled, validation_rows):
                    retryable_rows.append((_accounting_meta(row['meta']), 'retry_cap_reached'))
                else:
                    ended_rows.append((_accounting_meta(row['meta']), 'resend_refused'))
                refusal = None
                continue
            if (local_fallback and isinstance(http_class, str)
                    and re.fullmatch(r'http_[45][0-9]{2}', http_class)
                    and result.get('error_kind') == http_error(int(http_class[5:]))[0]
                    and result.get('usage') is None):
                continue  # The failed HTTP result stays charged; this grants no new cloud send.
            if (cloud_usage_record._never_sent(result, settled)
                    or _confirmed_account_rejection(result, previous['model'])
                    or (http_class == 'http_429' and result.get('error_kind') == 'rate_limited'
                        and result.get('usage') is None)):
                # Never-sent attempts and provider-proven unbilled rate limits are free;
                # account/payment refusals reopen only through their explicit human-resume contract.
                continue
            # A confirmed successful result is bought again, on whichever provider
            # takes the work, only once its own provider's contract changed
            # (_answer_stale); the order or a failover never buys it again.
            # An ambiguous send never grants that retry.
            if (not local_fallback and prompt_verified and settled and not validation_failed
                    and result.get('usage') is not None and result.get('http_class') == 'http_200'
                    and result.get('error_kind') is None
                    and _answer_stale(previous, candidate, current_body, answer_current)):
                continue
            # The one validated result of the same request: a proven success, a settled
            # failure, or an unsettled one. A verified settled failure permits a resend on
            # the send path only (the unit stayed unanswered and fully accounted; the new
            # send is a separate billed attempt, capped at FAILED_SEND_BILLED_LIMIT
            # billed attempts). A provider-proven refusal detail, and on patient context an
            # answer local validation rejected, are excluded (_resendable_failure): the identical
            # resend is refused again or passes only by chance, so it refuses and is never counted. Local
            # fallback never passes a settled failure without a disposition, and success,
            # unproven and unknown outcomes still refuse duplicates.
            successful = (not validation_failed
                          and result.get('usage') is not None and result.get('http_class') == 'http_200'
                          and result.get('error_kind') is None)
            refusal = ('repeat_unsettled' if not settled else
                       'repeat_success' if successful else 'repeat_failed')
            if supersede is not None and prompt_verified and own_unit:
                supersede.append(_accounting_meta(row['meta']))
                continue
            failed_send = (not successful
                           and _resendable_failure(previous, candidate, result, settled, validation_rows))
            if failed_send and not local_fallback and prompt_verified:
                failed_sends += 1
                if failed_sends < FAILED_SEND_BILLED_LIMIT:
                    continue
                retry_cap_reached = True
            raise ValueError('already_sent_or_unknown')
        except (AnthropicError, InvalidOperation, ValueError, TypeError, KeyError, OverflowError):
            error = _classified(AnthropicError('budget_exceeded', 'cloud_unit_unresolved'),
                                refusal or 'receipt_inconsistent')
            if retry_cap_reached and refusal == 'repeat_failed':
                error.retry_cap_reached = True
            if refusal == 'disposition':
                error.history_superseded = superseded is True
            elif refusal == 'result_missing' and local_fallback:
                error.history_stale = stale is True
            if guard_match and (candidate['route'] == 'patient_context' or (
                    candidate['route'] == 'reextract' and candidate.get('message_id') is not None)):
                try:
                    error.history_observation = _repeat_observation(previous, candidate, guard_match)
                except Exception:
                    error.history_observation = {}
            raise error from None
    if strict and (ended_rows or retryable_rows):
        # The send path refuses this request for good once one row ended it or the retryable
        # failures used the shared cap; until then the next billed retry is still its own.
        capped = len(retryable_rows) >= FAILED_SEND_BILLED_LIMIT
        if not ended_rows and not capped:
            raise _classified(AnthropicError('budget_exceeded', 'cloud_unit_unresolved'), 'repeat_failed')
        for meta, reason in ended_rows + retryable_rows + free_rows:
            if reason == 'retry_cap_reached' and not capped:
                reason = 'resend_refused'   # retryable, but another row already ended the request
            supersede.append(meta)
            supersede_reasons.setdefault(meta['reservation_id'], reason)



def _context_summary_fallback_fp(body, previous):
    # A backend/contract signature alone never makes the same reports a new input.
    owner = previous.get('owner')
    signature = owner.get('source_sig') if isinstance(owner, dict) else None
    if not isinstance(signature, str) or re.fullmatch(r'[0-9a-f]{64}', signature) is None:
        return None
    prompt = body.get('input') if isinstance(body, dict) else None
    if prompt is None and isinstance(body, dict):
        messages = body.get('messages')
        if isinstance(messages, list) and len(messages) == 1:
            prompt = messages[0].get('content')
    if not isinstance(prompt, str):
        return None
    try:
        payload = strict_json(prompt)
        if (not isinstance(payload, dict) or set(payload) != {'instruction', 'reports', 'source_identity'}
                or not isinstance(payload['source_identity'], dict)
                or set(payload['source_identity']) != {'signature'}):
            return None
        payload['source_identity']['signature'] = signature
        prompt = json.dumps(payload, ensure_ascii=False)
        changed = ({**body, 'input': prompt} if 'input' in body else
                   {**body, 'messages': [{**body['messages'][0], 'content': prompt}]})
        return _logical_request_fp(changed)
    except (ValueError, TypeError, KeyError, RecursionError):
        return None



def guard_context_origins(ledger, project_id, origins):
    """Verify exact retained context-answer receipts without changing their accounting."""
    expected, legacy = {}, {}
    with _accounting_snapshot(ledger.db):
        for mid, unit, model, metadata in origins:
            binding = mid, unit, model
            legacy_refs = 'cloud_receipts' not in metadata
            refs = metadata.get('cloud_receipts')
            if legacy_refs:
                # Without a stored pointer, this source's retained sends must all
                # verify; a missing history cannot establish an adopted answer.
                if binding not in legacy:
                    history = _verified_request_history(ledger, route='patient_context',
                        project_id=project_id, message_id=mid, unit_key=unit)
                    legacy[binding] = [row['artifact_id'] for row in history
                        if _receipt_meta(row['meta']).get('route') == 'patient_context'
                        and _receipt_meta(row['meta']).get('unit_key') == unit]
                refs = [{'artifact_id': aid, 'witness': None} for aid in legacy[binding]]
            if (type(refs) is not list or not 1 <= len(refs) <= 128
                    or any(type(ref) is not dict or set(ref) != {'artifact_id', 'witness'}
                           or type(ref['artifact_id']) is not int or ref['artifact_id'] <= 0
                           or (not legacy_refs or ref['witness'] is not None)
                           and not valid_hash(ref['witness']) for ref in refs)
                    or len({ref['artifact_id'] for ref in refs}) != len(refs)):
                raise ValueError('patient_context_cloud_source_unverified')
            for ref in refs:
                proof = binding, ref['witness']
                if ref['artifact_id'] in expected and expected[ref['artifact_id']] != proof:
                    raise ValueError('patient_context_cloud_source_unverified')
                expected[ref['artifact_id']] = proof
        evidence = reservation_evidence_batch(ledger.db, expected)
        for aid, ((mid, unit, model), witness) in expected.items():
            proof = evidence[aid]
            reservation = proof['reservation']
            if (reservation.get('route') != 'patient_context' or reservation['project_id'] != project_id
                    or reservation.get('message_id') != mid or reservation['unit_key'] != unit
                    or reservation['model'] != model or witness is not None and proof['witness'] != witness):
                raise ValueError('patient_context_cloud_source_unverified')

def guard_local_fallback(ledger, *, route, project_id, message_id, unit_key, request_factory,
                         allow_supersede=False):
    """Prove local substitution safe without sending, reserving, or changing accounting.

    ``allow_supersede`` (a :data:`SUPERSEDE_ROUTES` route) also passes the paid requests that
    :func:`supersede_local_tx` would record as replaced; it still writes nothing. Returns the
    reservation ids of those requests: empty when there is nothing left to record, as after
    that function ran, and always empty without ``allow_supersede``."""
    if allow_supersede and (route not in SUPERSEDE_ROUTES
                            or route not in ('patient_context', 'reextract') and message_id is None):
        raise ValueError('cloud_supersede_scope_invalid')
    targets, reasons = [], {}
    with _accounting_snapshot(ledger.db):
        rows = _verified_request_history(ledger, route=route, project_id=project_id,
                                        message_id=message_id, unit_key=unit_key)
        if cloud_usage_tally._tally(ledger).invalid:
            raise AnthropicError('budget_exceeded', 'cloud_unit_unresolved')
        if rows:
            candidate, body = request_factory()
            _guard_repeated_request(ledger, candidate, current_body=body, local_fallback=True,
                                    **({'supersede': targets, 'supersede_reasons': reasons}
                                       if allow_supersede else {}))
    return [reservation['reservation_id'] for reservation in targets]


def _answerless_rejection(result):
    """A result the provider never answered: not sent, or refused with a 4xx and no usage."""
    http_class = result.get('http_class')
    return (result.get('usage') is None and isinstance(http_class, str)
            and (http_class == 'not_sent' or re.fullmatch(r'http_4[0-9]{2}', http_class) is not None))


def _account_stopped(ledger, candidate):
    """Whether an account stop holds the provider the request is reserved with."""
    from cloud_circuit import account_stop
    return account_stop(ledger, model_provider(candidate['model'])) is not None


def supersede_local_tx(ledger, *, route, project_id, message_id, unit_key, request_factory, now=None,
                       ended=None, local_admits=None, cloud_lost=False):
    """Record this unit key's verified paid requests as replaced by local work, in the caller's transaction.

    Appends one ``superseded_local`` disposition per replaced reservation and returns their
    artifact ids, each a newly written row; reservation and result rows, and so every total,
    stay as they are. The targets are what ``guard_local_fallback(allow_supersede=True)``
    passes with a replacement: on patient context same-prompt requests whose stored
    ``unit_key`` is this one, at any age; on semantic and reextract (including a messageless attachment unit) such
    a request only once the send path will never send it again, each row with its
    ``supersede_reason``. Any refusal, by the guard or by a write, raises with none of this
    call's rows left in the transaction. The caller commits them together with the local
    result, or ahead of the local work that replaces them: no paid send follows either way.
    ``ended`` (a list; semantic and reextract only) receives the reservation ids of every
    same-prompt request of this unit that is now ended by local replacement, including ones an
    earlier call already recorded. Terminal cloud loss also ends another chunk prompt
    when its reservation binds the same unit input; an unknown missing result still holds.
    Empty means nothing proved the request ended. While the
    provider's account stop holds the circuit (read in this transaction), semantic also ends
    such a request the send path would send again after a resume, but only when
    ``local_admits`` (a callable read on this connection after those rows are written) says
    local work takes the member over: otherwise those rows are rolled back and the request
    is judged as without the stop, so it stays held for the cloud once a person resumes it."""
    if not ledger.db.in_transaction:
        raise RuntimeError('cloud_disposition_transaction_required')
    if (route not in SUPERSEDE_ROUTES
            or route not in ('patient_context', 'reextract') and message_id is None):
        raise ValueError('cloud_supersede_route_invalid')
    with _accounting_snapshot(ledger.db):
        rows = _verified_request_history(ledger, route=route, project_id=project_id,
                                        message_id=message_id, unit_key=unit_key)
        if cloud_usage_tally._tally(ledger).invalid:
            raise AnthropicError('budget_exceeded', 'cloud_unit_unresolved')
        if not rows:
            return []
        candidate, body = request_factory()
        stopped = route == 'semantic_backlog' and local_admits is not None and _account_stopped(ledger, candidate)
        # A terminal stop may end a request the send path would send again after a resume,
        # so it applies only to work local takes over; otherwise the ordinary rules judge.
        passes = ([(True, False)] if stopped else []) + ([(False, True)] if cloud_lost else [])
        for account_stopped, terminal_loss in passes + [(False, False)]:
            targets, reasons, earlier = [], {}, ([] if ended is not None else None)
            _guard_repeated_request(ledger, candidate, current_body=body, local_fallback=True,
                                    supersede=targets, supersede_reasons=reasons, now=now,
                                    account_stopped=account_stopped, cloud_lost=terminal_loss,
                                    **({'already_ended': earlier} if earlier is not None else {}))
            written, seen = [], set()
            ledger.db.execute('SAVEPOINT cloud_supersede_local')
            try:
                for reservation in targets:
                    if reservation['reservation_id'] not in seen:
                        seen.add(reservation['reservation_id'])
                        written.append(cloud_usage_record.record_disposition_tx(
                            ledger, reservation, SUPERSEDED_LOCAL,
                            reason=reasons.get(reservation['reservation_id'])))
                terminal = account_stopped or terminal_loss
                admitted = (not terminal or local_admits is None or local_admits() is True)
            except BaseException:
                ledger.db.execute('ROLLBACK TO cloud_supersede_local')
                ledger.db.execute('RELEASE cloud_supersede_local')
                raise
            if not admitted:
                ledger.db.execute('ROLLBACK TO cloud_supersede_local')
                ledger.db.execute('RELEASE cloud_supersede_local')
                continue
            ledger.db.execute('RELEASE cloud_supersede_local')
            if ended is not None:
                ended.extend(dict.fromkeys([*earlier, *(item['reservation_id'] for item in targets)]))
            return written


def _proven_unsent(ledger, row):
    """True when a reservation row is proven to have left nothing with the provider: its one
    result settles it as never sent and no disposition names it. Anything missing, repeated
    or unreadable is not proof."""
    try:
        reservation = _receipt_meta(row['meta'])
        maximum = _reserve_valid(reservation, row)
        rid = reservation['reservation_id']
        results = _matching_bound_rows(ledger, KINDS[1], rid)
        if (len(results) != 1 or len(_matching_bound_rows(ledger, KINDS[0], rid)) != 1
                or _matching_bound_rows(ledger, 'cloud_usage_disposition', rid)):
            return False
        result = _receipt_meta(results[0]['meta'])
        _, settled = _settled(reservation, maximum, [(result, results[0])])
        return bool(cloud_usage_record._never_sent(result, settled) and result.get('usage') is None
                    and not result.get('disposition'))
    except (AnthropicError, InvalidOperation, ValueError, TypeError, KeyError, OverflowError):
        return False


def unit_reserved(ledger, *, route, project_id, message_id, unit_key, source_sig=None, sent_only=False):
    """True when this unit key has any reservation for the message; an unreadable one counts.

    With ``source_sig`` only a reservation made for that input (its owner's source signature)
    counts: one unit key serves every later input of the same message or patient, and a request
    made for an earlier input can never be taken up by the current one.

    With ``sent_only`` a reservation proven never sent does not count. A request is reserved
    before the last checks ahead of its send; one they refuse is settled as ``not_sent``, costs
    nothing and holds no answer, now or later. Every other reservation holds or may hold paid
    work and still counts, as does one whose rows cannot prove it."""
    with _accounting_snapshot(ledger.db):
        rows = ledger.db.execute(
            "SELECT artifact_id,kind,project_id,message_id,model,meta,created_at FROM artifacts "
            "WHERE kind=? AND project_id=? AND message_id IS ? AND "
            "CASE WHEN typeof(meta)!='text' OR length(meta)>32768 OR NOT json_valid(meta) THEN 1 "
            "WHEN json_type(meta)!='object' THEN 1 "
            "ELSE json_extract(meta,'$.route') IS ? AND json_extract(meta,'$.unit_key') IS ? "
            "AND (? IS NULL OR json_extract(meta,'$.owner.source_sig') IS ?) END ORDER BY artifact_id"
            + ("" if sent_only else " LIMIT 1"),
            (KINDS[0], project_id, message_id, route, unit_key, source_sig, source_sig)).fetchall()
        return any(not sent_only or not _proven_unsent(ledger, row) for row in rows)


def _selection_model(settings, selection, max_tokens):
    if selection is None:
        return settings["model"]
    if (not isinstance(selection, Mapping) or set(selection) !=
            {"provider", "model", "effort", "max_tokens", "price_version", "profile"}
            or selection["provider"] != settings["provider"]):
        raise AnthropicError("contract_error", "cloud_profile_invalid")
    model, effort, profile = selection["model"], selection["effort"], selection["profile"]
    if (not isinstance(model, str) or effort is not None and not isinstance(effort, str)
            or profile is not None and not isinstance(profile, str)
            or selection["max_tokens"] is not None and type(selection["max_tokens"]) is not int):
        raise AnthropicError("contract_error", "cloud_profile_invalid")
    definition = _price_definition(model)
    if (definition["provider"] != settings["provider"] or selection["price_version"] != definition["price_version"]
            or selection["max_tokens"] is not None and selection["max_tokens"] != max_tokens):
        raise AnthropicError("contract_error", "cloud_profile_invalid")
    module = provider_registry.PROVIDER_MODULES[settings["provider"]]
    if (not profile_contract_valid(settings["provider"], model, effort, profile, selection["max_tokens"])
            or profile is None and not module.original_selection_valid(
                model, selection["max_tokens"], default_model=PROVIDERS[settings["provider"]],
                purpose_limits=PROFILE_MAX_TOKENS)):
        raise AnthropicError("contract_error", "cloud_profile_invalid")
    return model


def _request_identity(c, body, *, route, project_id, unit_key, message_id, owner,
                      selection, input_binding):
    # A reservation and a pre-send history check must identify the same input.
    if not isinstance(body, dict):
        raise AnthropicError("contract_error", "model_not_allowed")
    # Unresolved settings ("auto") reserve under the default provider's request shape.
    module = provider_registry.PROVIDER_MODULES.get(c["provider"],
                                                    provider_registry.PROVIDER_MODULES[provider_registry.DEFAULT_PROVIDER])
    body_tokens = body.get(module.MAX_TOKENS_FIELD)
    model = _selection_model(c, selection, body_tokens)
    if body.get("model") != model:
        raise AnthropicError("contract_error", "model_not_allowed")
    refusal = module.request_contract_error(body, selection)
    if refusal is not None:
        raise AnthropicError("contract_error", refusal)
    meta = {"route": route, "project_id": project_id, "message_id": message_id,
            "unit_key": str(unit_key), "model": model, "max_tokens": body_tokens,
            "request_fp": payload_hash(body), "logical_request_fp": _logical_request_fp(body),
            "logical_target_id": (message_id if route == 'semantic_backlog' and isinstance(owner, dict)
                                  and owner.get('semantic_target_id') == message_id else None),
            "owner": owner or {}}
    if selection is not None:
        meta.update(effort=selection["effort"], profile=selection["profile"])
    if input_binding is not None:
        if not isinstance(input_binding, str) or re.fullmatch(r'[0-9a-f]{64}', input_binding) is None:
            raise AnthropicError('contract_error', 'input_binding_invalid')
        meta['input_binding'] = input_binding
    if (route == 'semantic_backlog' and isinstance(owner, dict)
            and owner.get('semantic_target_id') == message_id
            and all(isinstance(owner.get(k), str) and owner[k]
                    for k in ('semantic_source', 'semantic_generation', 'semantic_phase'))):
        meta['logical_unit_fp'] = payload_hash({
            'target': message_id, 'source': owner['semantic_source'],
            'generation': owner['semantic_generation'], 'phase': owner['semantic_phase']})

    return meta

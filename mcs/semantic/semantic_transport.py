"""Local semantic inference transport and its process-local/durable retry state."""
import safe_io
import json
import os
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial, wraps
from typing import NamedTuple

import local_llm
import semantic_runtime as runtime
from mcs_util import HOME, load_config, json_object

LLM_ENDPOINT = local_llm.ENDPOINT
LLM_MODEL = local_llm.MODEL
_LLM_EPIN, _LLM_MPIN = LLM_ENDPOINT, LLM_MODEL
_job_model = ContextVar("semantic_job_model", default=None)
_inference_trace = ContextVar("semantic_inference_trace", default=None)
_inference_target = ContextVar("semantic_inference_target", default=None)
_inference_generation = ContextVar("semantic_inference_generation", default=None)
_inference_purpose = ContextVar("semantic_inference_purpose", default="backlog")
_job_providers = ContextVar("semantic_job_providers", default=None)
_member_dispatch = ContextVar("semantic_member_dispatch", default=None)
_local_model_scope = ContextVar("semantic_local_model_scope", default=None)


@contextmanager
def quality_repair():
    """Select the repair profile only while executing a reserved QC repair."""
    purpose = _inference_purpose.set("quality_repair")
    model = _job_model.set(_job_model.get())
    try:
        yield
    finally:
        _job_model.reset(model)
        _inference_purpose.reset(purpose)


@contextmanager
def inference_targets(generation=None):
    token = _inference_target.set(None)
    generation_token = _inference_generation.set(generation)
    try:
        yield
    finally:
        _inference_generation.reset(generation_token)
        _inference_target.reset(token)


def set_inference_target(message_id, phase="facts"):
    _inference_target.set((message_id, phase))
    dispatch = _member_dispatch.get()
    if dispatch is not None:
        # The local/owned route is fixed at member selection — before any
        # persisted-chunk read — so expected_provider/contract reflect the
        # producer the member will actually use.
        dispatch(message_id)


@contextmanager
def trace_inference():
    """Capture accepted responses inside one source-bound stage."""
    providers = []
    token = _inference_trace.set(providers)
    try:
        yield providers
    finally:
        _inference_trace.reset(token)


def _record_inference(provider):
    providers = _inference_trace.get()
    if providers is not None and provider is not None:
        providers.append(provider)


def llm_conf(cfg: dict | None = None) -> tuple[str, str]:
    """(endpoint, model) — local_llm.url/local_llm.model over the pinned
    defaults; patched module constants take precedence (test seam)."""
    ep, mdl = local_llm.resolve(
        cfg if cfg is not None else load_config())
    if LLM_ENDPOINT != _LLM_EPIN:
        ep = LLM_ENDPOINT
    if LLM_MODEL != _LLM_MPIN:
        mdl = LLM_MODEL
    return ep, mdl


def llm_model(cfg: dict | None = None) -> str:
    return llm_conf(cfg)[1]


@contextmanager
def local_model_scope(model: str | None = None):
    """Fix the local model for one operation; an unnamed one is read at most once, on first use.

    A nested unnamed scope shares the enclosing value."""
    outer = _local_model_scope.get()
    if model is None and outer is not None:
        yield
        return
    token = _local_model_scope.set({"model": model})
    try:
        yield
    finally:
        _local_model_scope.reset(token)


def config_model_scope(cfg: dict | None):
    """Scope the local model of a supplied config without opening host configuration.

    With no config the host's is read at most once, on first use."""
    return local_model_scope(None if cfg is None else llm_model(cfg))


def with_local_model_scope(fn):
    """Run one scan under a single lazily read local model."""
    @wraps(fn)
    def scoped(*args, **kwargs):
        with local_model_scope():
            return fn(*args, **kwargs)
    return scoped


def scoped_local_model() -> str:
    """The local model that decides whether a locally produced artifact is current."""
    holder = _local_model_scope.get()
    if holder is None:
        return llm_model()
    if holder["model"] is None:
        holder["model"] = llm_model()
    return holder["model"]


def inference_model() -> str:
    """Identify the actual backend without changing the shared source/cache contract."""
    provider = _job_model.get()
    return provider.model if provider is not None else llm_model()


def inference_contract():
    """Return the fixed request contract of the active cloud producer."""
    provider = _job_model.get()
    return dict(provider.contract) if provider is not None else None


def inference_receipt():
    """Return the last completed cloud reservation for the active producer."""
    provider = _job_model.get()
    if provider is None or not provider.completed_reservations:
        return None
    return dict(provider.completed_reservations[-1])


def record_cloud_validation_failure(error):
    """Annotate the active paid cloud answer as rejected by local validation."""
    provider = _job_model.get()
    receipt = inference_receipt()
    ledger = getattr(provider, 'ledger', None)
    if provider is None or receipt is None or ledger is None:
        return
    import cloud_usage_record
    def write():
        cloud_usage_record.record_validation_failure_tx(ledger, receipt, failure_reason=error)
    if ledger.db.in_transaction:
        write()
    else:
        ledger.db.execute('BEGIN IMMEDIATE')
        with ledger.db:
            write()


def repair_answer_record(prompt, value, previous_requests):
    """Return the replay record of one new cloud answer, or None.

    The answer is kept up to the read bound of its own reservation, the bound
    the transport read it with and ``verify_cloud_repair_evidence`` checks,
    so a long answer the transport accepted stays provable."""
    receipt, contract = inference_receipt(), inference_contract()
    if (not isinstance(value, str) or receipt is None or contract is None
            or receipt.get('reservation_id') in previous_requests):
        return None
    import cloud_client
    import hashlib
    try:
        if len(value.encode('utf-8')) > cloud_client.response_limit(receipt.get('max_tokens')):
            return None
        prompt_sha256 = hashlib.sha256(prompt.encode('utf-8')).hexdigest()
    except (UnicodeError, ValueError):
        return None
    return {'text': value, 'prompt_sha256': prompt_sha256, 'reservation_id': receipt.get('reservation_id'),
            'contract': contract, 'unit_key': receipt.get('unit_key'), 'owner': receipt.get('owner')}


def inference_provider() -> str:
    """Identify the current inference backend without inferring old provenance."""
    provider = _job_model.get()
    if provider is None:
        return 'local'
    return provider.selection['provider']


def inference_requests() -> list:
    """Keep actual paid calls distinct from reused local or cloud stage results."""
    providers = _job_providers.get()
    if providers is None:
        provider = _job_model.get()
        providers = [provider] if provider is not None else []
    else:
        current = _job_model.get()
        providers = [p for p in providers if p is not current] + ([current] if current is not None else [])
    return [r["reservation_id"] for provider in providers for r in provider.completed_reservations]


# LLMNotSent stages that prove nothing was dispatched — every CloudNotSent
# subclass lands here through not_sent_reason; settled chunks keep receipts.
# The local path only runs after every provider is proven not possibly_sent,
# so its refusals cannot taint cloud receipts either.  Admission verdicts are
# dynamic (llm_admission:<state>) and checked by prefix at the discard site.
_PRESEND_REFUSAL_STAGES = frozenset({
    "cloud_not_sent", "cloud_unit_unresolved", "cloud_superseded_local", "cloud_owner_transaction",
    "cloud_deadline", "cloud_budget_blocked", "cloud_pricing_unverified", "checkpoint_unverified",
    "cloud_capacity", "cloud_profile_unavailable", "realtime_target",
    "probe_unsent", "long_output_needs_budget", "llm_turn_busy",
    "llm_unreachable", "llm_unavailable"})
# An unreadable observation cannot prove scope loss even after a paid response.
_NON_DISCARD_STAGES = _PRESEND_REFUSAL_STAGES | {'cloud_guard'}

# Stage of a member whose local path is refused. The name alone proves no
# unsent call: the refusal carries ``unsent`` when this pass cannot have sent
# the member's request, ``parked`` when this pass proved that request ended
# for good while the local-path check (local_fallback_allowed: a cloud chunk
# or an unproven chunk of the local model) still refuses it, and otherwise
# ``worker_wait`` when this process may not send the phase and the backlog
# worker may still lift it (the member's own paid unit, or its cloud prefix).
LOCAL_REFUSED_STAGE = "cloud_fallback_unavailable"

# LLMNotSent stages bound to the member target being inferred — the member's
# own paid unit, possibly-sent trace, or local-fallback provenance held, not
# the job's generation/permission/lease. A member-level hold must not stop
# the other members' pass: the held member waits, the rest still run.
MEMBER_HOLD_STAGES = frozenset({
    "cloud_unit_unresolved", "cloud_superseded_local", "cloud_target_unverified", "realtime_target",
    LOCAL_REFUSED_STAGE, "cloud_capacity", "cloud_guard",
    "cloud_profile_unavailable"})

# Guard verdicts (cloud_request_guard.REPEAT_REFUSALS) whose earlier result of the
# same request is settled. ``repeat_unsettled`` also refuses the send, but its
# outcome may still settle without any input change.
_SETTLED_REPEAT_REFUSALS = frozenset({"repeat_success", "repeat_failed"})

# fetch_jobs.reason_code of a job a process that may not send left for the
# backlog worker: the worker selects it without waiting for next_try.
WORKER_WAIT_REASON = "cloud_worker_wait"

# fetch_jobs.reason_code of a job parked for the hour (``parked``): a member's
# cloud request was proven ended and the member still may not take the local
# path (refused chunk rows, or another request still owns it).
HANDOVER_REFUSED_REASON = "cloud_handover_refused"


class CloudLaneAdmission(NamedTuple):
    """The cloud backlog lane's shared send/scope decision and the settings it read."""
    open: bool
    settings: dict
    semantic: dict
    errors: tuple


def cloud_send_capabilities(cfg, *, settings=None) -> dict:
    """Which semantic cloud phases this process may send, from one configuration."""
    import cloud_policy
    cfg_dict = settings if isinstance(settings, dict) else cfg if isinstance(cfg, dict) else {}
    worker = cloud_policy.route_open("semantic_backlog", cfg_dict)
    summary = cloud_policy.semantic_summary_route_open(cfg if isinstance(cfg, dict) else {})
    return {"worker": worker, "summary": summary, "any": worker or summary}


def cloud_lane_admission(cfg, *, lane, project_id=None) -> CloudLaneAdmission:
    """The cloud-only lane's live admission, shared by selection and the job recheck."""
    import cloud_inference
    import cloud_policy
    from semantic_policy import local_judge, runtime_config
    settings = cloud_inference.resolve_cloud_settings(cfg)
    semantic, errors = runtime_config(cfg)
    open_ = (lane == "backlog" and not errors and semantic["mode"] != "off"
             and not local_judge(semantic)
             and settings["mode"] == "on" and "semantic_backlog" in settings["routes"]
             and cloud_send_capabilities(cfg, settings=settings)["worker"]
             and bool(cloud_policy.selected_key()))
    if project_id is not None:
        open_ = open_ and (
            (settings["project_ids"] is None or project_id in settings["project_ids"])
            and project_id not in settings["exclude_project_ids"]
            and (semantic["project_ids"] is None or project_id in semantic["project_ids"]))
    return CloudLaneAdmission(open_, settings, semantic, tuple(errors))


@contextmanager
def backlog_inference(ledger, cfg, job, deadline, current, transport, *, local_fallback=None,
                      fallback_current=None):
    """Route historical semantic inference through the existing cloud budget guards."""
    import cloud_mode
    import cloud_inference
    import cloud_client
    import cloud_policy
    import cloud_request_guard
    import writer_lock
    pl = runtime.parse_payload(job)
    cfg_dict = cfg if isinstance(cfg, dict) else {}
    send_open = cloud_send_capabilities(cfg_dict)["any"]
    targets = pl.get("targets") or [job["message_id"]]
    # Ownership is decided on the job's payload targets: reservations bind
    # the member target, never the thread root, so a root-only check misses
    # member units while a project-wide check would hold independent targets.
    # It reopens recovery only inside the configured scope: a revoked scope
    # still yields no transport for an owned target.
    # Ownership is durable and precedes settings: an owned target stays
    # held unless the config itself declares the retirement — explicit
    # off/dry_run or a verifiable route/project exclusion. A computed
    # 'off' (mode omitted, key unreadable) proves nothing.
    reserved = cloud_request_guard.owns_any_request(ledger.db, route="semantic_backlog",
                                                    project_id=job["project_id"], message_ids=targets)
    cloud_loss = cloud_request_guard.terminal_loss_code(cfg, root=HOME) if reserved else None
    decision = cloud_request_guard.owned_unit_decision(
        cfg, route="semantic_backlog", project_id=job["project_id"], owned=reserved,
        off_reason=cloud_loss, progress=True, history=True)
    owned = reserved and decision.keeps_cloud
    if not cloud_policy.history_target_ready(ledger.db, job["project_id"], job["message_id"]) \
            or not cloud_policy.history_thread_ready(ledger.db, job["project_id"], job["message_id"]) \
            or not cloud_policy.history_thread_allowed(ledger.db, job["project_id"], job["message_id"]):
        if owned:
            raise runtime.LLMNotSent('cloud_source_unverified')
        yield None
        return
    if cloud_mode._cloud_mode(ledger, cfg, "semantic_backlog", job["project_id"],
                              send_open=send_open) != "on" and not owned:
        # A closed send route retires new sends, never the unit a prior
        # reservation created: owned targets still reach recovery/hold.
        yield None
        return
    scope_snapshot = cloud_policy.history_thread_snapshot(ledger.db, job['project_id'], job['message_id'])
    if scope_snapshot is None:
        if owned:
            raise runtime.LLMNotSent('cloud_source_unverified')
        yield None
        return
    lock_lost = None

    def dispatch(call, **unused):
        # A lost run lock leaves the reservation held; callbacks must not write.
        if lock_lost is not None:
            raise lock_lost
        return call()

    def request(call, *args, **kwargs):
        nonlocal lock_lost
        try:
            return transport(call, *args, **kwargs)
        except writer_lock.RunLockLost as error:
            lock_lost = error
            raise

    def scoped_current():
        return current() and cloud_policy.history_thread_snapshot(
            ledger.db, job["project_id"], job["message_id"]) == scope_snapshot

    providers = {}

    def get_provider(purpose):
        if purpose not in providers:
            import semantic_llm
            providers[purpose] = cloud_inference.CloudInferenceUnit(
                ledger, cfg, route="semantic_backlog", purpose=purpose, project_id=job["project_id"],
                message_id=job["message_id"], unit_key=f"semantic:{job['job_id']}:{pl.get('generation', '')}",
                deadline=deadline, current=scoped_current, dispatch=dispatch, transport=request,
                cache_heads=semantic_llm._CLOUD_CACHE_HEADS)
        return providers[purpose]

    try:
        provider = get_provider("backlog")
    except (cloud_inference.CloudFallback, TypeError, ValueError, KeyError, AttributeError, OSError):
        # A member whose paid unit cannot even build a provider holds at its
        # own call; a member proven to own nothing on a closed route never
        # needs one — the job's entry must not fail for it. Config-shape or
        # key-read failures count like an unbuildable profile.
        provider = None

    switched = set()
    possibly_sent_targets = set()
    send_capabilities = cloud_send_capabilities(cfg_dict)

    def send_capable():
        if send_capabilities["worker"]:
            return True
        target = _inference_target.get()
        return bool(send_capabilities["summary"] and target and target[1] == "summary")

    def switch_key(mid):
        target = _inference_target.get()
        return mid, target[1] if target else "facts"

    def target_id():
        target = _inference_target.get()
        return target[0] if target else job["message_id"]

    def thread_occurrences():
        # The thread's (member, source_binding) pairs — the same derivation
        # chat() uses for provider.owner. None when any binding is unproven.
        from inference_dependency_loss import source_binding
        members = ledger.db.execute("SELECT message_id FROM messages WHERE project_id=? "
            "AND (message_id=? OR parent_id=?) ORDER BY message_id",
            (job["project_id"], job["message_id"], job["message_id"])).fetchall()
        occurrences = [(row[0], source_binding(ledger.db, job["project_id"], row[0])) for row in members]
        if not occurrences or any(binding is None for _, binding in occurrences):
            return None
        return occurrences

    def current_unit_identity(mid):
        # The current request's verified (target, semantic_source, phase)
        # tuple — the same identity _semantic_financial_identity returns for
        # reservations, built from the real owner derivation. None when the
        # member's source cannot be proven: callers then keep the broad hold.
        target = _inference_target.get()
        if not target or target[0] != mid or not _inference_generation.get():
            return None
        occurrences = thread_occurrences()
        if occurrences is None:
            return None
        selected = ([item for item in occurrences if item[0] == mid]
                    if target[1] == 'facts' else occurrences)
        if not selected:
            return None
        from mcs_util import payload_hash
        return (mid, payload_hash(selected), target[1])

    def target_owned(mid):
        # Per-actual-target ownership on the strict member binding: a member
        # reservation must never take the job-level local switch — its unit
        # still needs recovery or a hold. An alien reservation on the same
        # thread stays a send guard only and never forbids this target's local.
        reserved = cloud_request_guard.owns_member_request(ledger.db, route="semantic_backlog",
                                                           project_id=job["project_id"], target_id=mid,
                                                           identity=current_unit_identity(mid))
        decision = cloud_request_guard.owned_unit_decision(
            cfg, route="semantic_backlog", project_id=job["project_id"], owned=reserved,
            off_reason=cloud_loss if reserved else None, progress=True, history=True)
        return reserved and decision.keeps_cloud

    def member_unbound(mid):
        # The closed-route member may take the existing local() only when its
        # non-ownership is proven in one snapshot: a valid tally, the unit's
        # whole reservation/result history verified, and no reservation
        # provably bound to it. Unverifiable accounting never releases it.
        return cloud_request_guard.unbound_member_history(
            ledger, route="semantic_backlog", project_id=job["project_id"],
            message_id=job["message_id"],
            unit_key=f"semantic:{job['job_id']}:{pl.get('generation', '')}", target_id=mid,
            identity=current_unit_identity(mid))

    def member_dispatch(mid):
        if not send_capable() and member_unbound(mid):
            _job_model.set(None)
            return
        try:
            _job_model.set(get_provider(_inference_purpose.get()))
        except (cloud_inference.CloudFallback, TypeError, ValueError, KeyError, AttributeError, OSError):
            _job_model.set(None)

    def local_refused(mid, *, ended=False, stage=LOCAL_REFUSED_STAGE):
        # ``ended``: this pass proved the member's own request ended for good,
        # so no worker send can continue its persisted cloud prefix.
        error = runtime.LLMNotSent(stage)
        error.unsent = mid not in possibly_sent_targets
        error.parked = (error.unsent and ended
                        and fallback_current is not None and not fallback_current(mid))
        error.worker_wait = (error.unsent and not error.parked and local_fallback is not None
                             and not send_capable()
                             and (target_owned(mid)
                                  or fallback_current is not None and not fallback_current(mid)))
        return error

    def call_local(prompt, timeout, max_tokens=None):
        if not scoped_current():
            raise runtime.LLMNotSent('cloud_fallback_source_changed')
        kwargs = {}
        if timeout is not None:
            kwargs['timeout'] = timeout
        if max_tokens is not None and runtime.accepts_keyword(local_fallback, 'max_tokens'):
            kwargs['max_tokens'] = max_tokens
        result = local_fallback(prompt, **kwargs)
        if not scoped_current():
            raise runtime.LLMNotSent('cloud_fallback_source_changed')
        return result

    def local_open(mid, *, sent=None):
        # local()'s gate apart from whether this lane runs the local model: nothing this
        # pass may have sent (``sent`` overrides the set), no request still owning the
        # member, its non-ownership proven on a closed route, no persisted cloud prefix.
        # Read-only on ledger.db, so it can also judge inside the replacement transaction.
        sent = mid in possibly_sent_targets if sent is None else sent
        return not (sent or target_owned(mid)
                    or (not send_capable() and not member_unbound(mid))
                    or fallback_current is not None and not fallback_current(mid))

    def local(prompt, timeout, *, ended=False, max_tokens=None):
        nonlocal switched
        mid = target_id()
        if not scoped_current():
            raise runtime.LLMNotSent('cloud_fallback_source_changed')
        if local_fallback is None or not local_open(mid):
            raise local_refused(mid, ended=ended)
        switched.add(switch_key(mid))
        _job_model.set(None)
        return call_local(prompt, timeout, max_tokens=max_tokens)

    def chat(prompt, timeout=None, max_tokens=None):
        mid = target_id()
        if switch_key(mid) in switched and not target_owned(mid):
            if not local_open(mid):
                raise local_refused(mid)
            _job_model.set(None)
            return call_local(prompt, timeout, max_tokens=max_tokens)
        if not send_capable() and member_unbound(mid):
            # A member proven unbound on a closed route never builds a
            # CloudInferenceUnit: a missing key or unverifiable config cannot
            # hold its local path. local() re-checks the member binding,
            # persisted-chunk provenance and the source snapshot per call.
            return local(prompt, timeout, max_tokens=max_tokens)
        try:
            provider = get_provider(_inference_purpose.get())
        except (cloud_inference.CloudFallback, TypeError, ValueError, KeyError, AttributeError, OSError) as error:
            raise runtime.LLMNotSent('cloud_profile_unavailable') from error
        _job_model.set(provider)
        _failed(None)
        target = _inference_target.get()
        provider.message_id = target[0] if target else job["message_id"]
        if not cloud_policy.history_target_ready(ledger.db, job["project_id"], provider.message_id):
            raise runtime.LLMNotSent('realtime_target')
        provider.owner = {"semantic_target_id": provider.message_id, "semantic_thread_root": job["message_id"]}
        if target and _inference_generation.get():
            from mcs_util import payload_hash
            occurrences = thread_occurrences()
            if occurrences is None:
                raise runtime.LLMNotSent('cloud_source_unverified')
            source_occurrences = ([item for item in occurrences if item[0] == provider.message_id]
                                  if target[1] == 'facts' else occurrences)
            if not source_occurrences:
                raise runtime.LLMNotSent('cloud_target_unverified')
            provider.owner.update(semantic_source=payload_hash(source_occurrences),
                                  semantic_generation=_inference_generation.get(), semantic_phase=target[1])
        provider.input_binding = payload_hash(provider.owner) if provider.owner.get('semantic_source') else None
        sent_before = provider.possibly_sent
        try:
            response = provider(prompt, deadline=min(deadline, time.monotonic() + (timeout or LLM_TIMEOUT)),
                                max_tokens=provider.selection['max_tokens'] or LLM_LONG_MAX_TOKENS)
        except cloud_client.CloudNotSent as error:
            reason = cloud_client.not_sent_reason(error)
            held_before = provider.message_id in possibly_sent_targets
            # This call ended unverifiable — the flag may already be True from
            # an earlier member's residue, but this member's own pre-send check
            # also failed, so mark it too. The flag can only be True here when
            # the call could not prove the request fresh.
            if provider.possibly_sent:
                possibly_sent_targets.add(provider.message_id)
            # An account stop or terminal cloud loss ends a request only for a member a
            # local lane can take over; judged as it stands once the request ended.
            ended = reason == 'cloud_unit_unresolved' and cloud_inference.supersede_refused(
                provider, local_admits=lambda: local_open(provider.message_id, sent=held_before))
            if ended:
                # The member's own paid history ended this request for good (missing past
                # the stale threshold, or a failure never sent again): its rows now carry
                # superseded_local receipts, the send stays refused, and only local work
                # may answer. A target still owned by another live request keeps its hold.
                if not held_before:
                    possibly_sent_targets.discard(provider.message_id)
                if not target_owned(provider.message_id):
                    if local_fallback is None:
                        # The cloud-only lane cannot run it: it hands the slot on and
                        # leaves the job to a local lane, or parks it when the member's
                        # cloud prefix refuses that lane's local path too.
                        raise local_refused(provider.message_id, ended=True,
                                            stage='cloud_superseded_local') from error
                    return local(prompt, timeout, ended=True, max_tokens=max_tokens)
            if (reason == 'cloud_unit_unresolved' and local_fallback is not None
                    and provider.message_id not in possibly_sent_targets
                    and not target_owned(provider.message_id)):
                # The project-level accounting scan cannot prove this send is
                # fresh while an alien member's evidence is unverifiable — but
                # this target is provably unbound, so its local path cannot
                # replace any paid unit of its own. local() re-checks the same
                # member binding and persisted-chunk provenance.
                return local(prompt, timeout, max_tokens=max_tokens)
            not_sent = runtime.LLMNotSent("cloud_not_sent" if reason == "not_sent" else reason)
            # Only this call's guard verdict that the same request already
            # settled, with no unit work begun, proves a stop that lasts until
            # the input changes; a history read failure or an unsettled
            # earlier result may clear by itself. A request proven ended for
            # good on a member another of its requests still owns is refused
            # the same way on every retry, here and in the worker, and its
            # owned member never takes the local path: it is parked.
            refusal = getattr(provider, "refusal", None)
            not_sent.parked = ended and getattr(provider, "effect_started", True) is False
            not_sent.settled_repeat = (getattr(provider, "replacement_eligible", False) is True
                                       and type(refusal) is tuple and len(refusal) == 2
                                       and refusal[0] == "history"
                                       and refusal[1] in _SETTLED_REPEAT_REFUSALS)
            raise not_sent from error
        except cloud_inference.CloudObservationIncomplete:
            raise runtime.LLMNotSent('cloud_guard') from None
        except cloud_inference.CloudBusy:
            if provider.possibly_sent and not sent_before:
                possibly_sent_targets.add(provider.message_id)
            if local_fallback is not None and not target_owned(provider.message_id):
                return local(prompt, timeout, max_tokens=max_tokens)
            raise runtime.LLMNotSent("cloud_capacity") from None
        except cloud_inference.CloudFallback as error:
            if provider.possibly_sent and not sent_before:
                possibly_sent_targets.add(provider.message_id)
            if (local_fallback is not None and str(error) != 'cloud_unit_changed'
                    and provider.message_id not in possibly_sent_targets
                    and not target_owned(provider.message_id)):
                return local(prompt, timeout, max_tokens=max_tokens)
            if str(error) == 'cloud_send_blocked':
                # A history-checked fresh request denied before reservation is
                # a wait in the cloud-only lane, never a failed paid generation.
                # For an owned member the wait is bound to its own unit, not
                # the job: stage it so one member's hold cannot stop siblings.
                owned = target_owned(provider.message_id)
                if (owned and local_fallback is not None and cloud_inference.supersede_refused(
                        provider, local_admits=lambda: local_open(provider.message_id))):
                    # An account stop or terminal cloud loss ends the member's own requests
                    # with superseded_local receipts and local work answers.
                    # A member local work cannot take over (a kept cloud chunk, another live
                    # request) records nothing and stays held for the cloud.
                    return local(prompt, timeout, ended=True, max_tokens=max_tokens)
                not_sent = runtime.LLMNotSent('cloud_unit_unresolved' if owned else 'cloud_not_sent')
                # This process may not send this phase at all, so no retry of
                # its own can settle the owned unit: only a process that may
                # send (the backlog worker) can.
                not_sent.worker_wait = owned and not send_capable()
                raise not_sent from error
            current()
            return _failed("cloud_failed")
        error = local_llm.acceptance_error(response)
        if error:
            record_cloud_validation_failure(error)
            return _failed(error, {"backend": "cloud"})
        _record_inference(provider.selection['provider'])
        return response["text"]

    token = _job_model.set(provider)
    providers_token = _job_providers.set(providers.values())
    dispatch_token = _member_dispatch.set(member_dispatch)
    try:
        yield chat
    except runtime.RuntimeBudgetShort:
        # The next call did not start; previously persisted chunks keep their receipts.
        raise
    except runtime.RuntimeGuardError as error:
        # A definite pre-send refusal is a harmless budget wait: already
        # settled chunks/receipts stay. Scope or lease loss and every other
        # guard failure still discards the unit's dispositions.
        stage = getattr(error, "stage", None)
        if (lock_lost is None and stage not in _NON_DISCARD_STAGES
                and not (isinstance(stage, str) and stage.startswith("llm_admission:"))):
            for selected in providers.values():
                try:
                    selected.discard()
                except Exception:
                    # An undiscardable receipt stays settled and visible; a
                    # bookkeeping failure must not replace the guard error.
                    pass
        raise
    finally:
        _member_dispatch.reset(dispatch_token)
        _job_providers.reset(providers_token)
        _job_model.reset(token)
# The per-call timeout allows bounded fact documents to finish under
# shared load. The drain also uses this as timeout_cap, except in the
# backlog lane, where the job deadline bounds the call instead.
LLM_TIMEOUT = 600

# Fact documents and summaries can exceed the shared output default.
# A length-truncated document fails acceptance and must not become an
# endless model retry. The ceiling bounds output; timeout bounds wall time.
LLM_MAX_TOKENS = 4096
LLM_SUMMARY_MAX_TOKENS = 2048


# ---------- local LLM (existing endpoint, same isolation) ----------

# Constrained JSON output for every semantic prompt (facts v2, legacy
# facts, summary, repairs all end in "JSON:"): the server's json_object
# grammar removes prose-wrapped/unterminated replies that have no
# parseable summary. Same probe/cooldown/degrade ladder as
# extract_llm, minus the schema rung; a rejected format degrades to
# plain for one retry and re-probes after the cooldown.
_FMT_MODE = None      # legacy newest verdict mirror: None=unprobed | "object" | "plain"
_FMT_TS = 0.0
_FMT_CACHE = {}
_FMT_MIRROR = None
_PROBE_RETRY_S = local_llm.FORMAT_PROBE_RETRY_S
_FMT_REJECT_STATUSES = local_llm.FORMAT_REJECT_STATUSES
_FMT_PATH = os.path.join(HOME, "data", "semantic_format_rejections.json")


def _format_key(endpoint: str, model: str) -> str:
    return local_llm.format_key(endpoint, model)


def _format_marks() -> dict:
    return local_llm.format_rejection_marks(_FMT_PATH, _PROBE_RETRY_S)


def _remember_plain(endpoint: str, model: str) -> None:
    local_llm.remember_plain_format(_FMT_PATH, endpoint, model, retry_s=_PROBE_RETRY_S)


def _mirror_format(mode, ts):
    """Update the legacy newest-verdict pair and remember it as internally synced."""
    global _FMT_MODE, _FMT_TS, _FMT_MIRROR
    _FMT_MODE, _FMT_TS = mode, ts
    _FMT_MIRROR = (mode, ts)


def _format_memory(endpoint: str, model: str) -> dict:
    """Keyed verdict memory, with the legacy newest pair as a compatibility seed."""
    global _FMT_MIRROR
    key = (endpoint, model)
    current = (_FMT_MODE, _FMT_TS) if _FMT_MODE is not None else None
    if current != _FMT_MIRROR:
        # The legacy pair was semantic's whole in-memory verdict before the
        # keyed cache. An outside change therefore resets/overrides the pair's
        # entry, while values written through _mirror_format do not leak
        # across endpoint/model keys.
        if current is None:
            _FMT_CACHE.clear()
        else:
            _FMT_CACHE[key] = current
        _FMT_MIRROR = current
    return _FMT_CACHE


def _cached_format(endpoint: str, model: str, memory: dict | None = None) -> str | None:
    """The endpoint/model pair's usable verdict, mirroring the probe's early returns."""
    if _format_key(endpoint, model) in _format_marks():
        return "plain"
    memory = _format_memory(endpoint, model) if memory is None else memory
    ladder = ("schema", "object", "plain") if memory is _SUMMARY_FMT_CACHE else ("object", "plain")
    return local_llm.cached_format(
        memory, endpoint, model, ladder, _PROBE_RETRY_S)


def _probe_format(endpoint: str, model: str, timeout: float = 10,
                  deadline: float | None = None,
                  error_out: dict | None = None, *, schema: dict | None = None,
                  schema_name: str | None = None, memory: dict | None = None) -> str | None:
    global _FMT_MODE, _FMT_TS
    memory = _format_memory(endpoint, model) if memory is None else memory
    mode = local_llm.probe_format_cached(
        endpoint, model, schema, memory=memory, client_route="mcs.semantic",
        retry_s=_PROBE_RETRY_S, durable_path=_FMT_PATH,
        timeout=min(10, timeout), deadline=deadline,
        request_fn=local_llm.bounded_request, slot=local_llm.request_slot(),
        error_out=error_out, verify=lambda text: json_object(text) is not None,
        catch_exceptions=True)
    if mode is None:
        return None
    entry = memory.get((endpoint, model))
    if schema is None and entry is not None:
        _mirror_format(*entry)
    return mode


# Summary answers have a fixed machine-checked envelope. Keeping their schema
# probe cache separate prevents a schema verdict for summaries from changing the
# object/plain path of fact extraction on the same endpoint/model.
_SUMMARY_FMT_CACHE = {}
_SUMMARY_SCHEMA_NAME = "semantic_summary"
_SUMMARY_RESPONSE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "claims": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "section": {"type": "string"},
                "text": {"type": "string", "minLength": 1},
                "claim_kind": {"type": "string"},
                "fact_refs": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                "status": {"type": "string"},
                "polarity": {"type": "string"}},
            "required": ["section", "text", "claim_kind", "fact_refs", "status", "polarity"]}},
        "limitations": {"type": "array", "items": {"type": "string"}}},
    "required": ["claims", "limitations"]}


def _summary_target() -> bool:
    target = _inference_target.get()
    return isinstance(target, tuple) and len(target) == 2 and target[1] == "summary"


# Fact-rich messages may exceed the normal output ceiling. Repeating
# the same request can reproduce the same length stop and waste a slot.
# A length stop retries ONCE with LLM_LONG_MAX_TOKENS in the remaining
# budget. The prompt is remembered (1 = start at the long ceiling,
# 2 = even that stopped on length: fail fast without a model call), so
# later attempts spend the long call only once. The retry ceiling is
# reduced to what the deployed 16384-token slot can hold, using the
# server-reported prompt tokens when available and a conservative
# one-token-per-character fallback when they are not.
LLM_LONG_MAX_TOKENS = 8192
LOCAL_SLOT_TOKENS = 16384
LOCAL_TOKEN_RESERVE = 256
_LONG_PATH = os.path.join(HOME, "data", "semantic_long_output.json")
_LONG_MAX = 500
# A long-ceiling call is deferred when its remaining budget is too
# short to complete. Deferral consumes no attempt; background lanes
# with sufficient time may take it, while a short tick lane cannot.
LONG_MIN_CALL_S = 620.0
# Least time a send may have left after the backlog GPU turn is won;
# capped at half the live window so a short job budget never reports
# busy uncontended, and a turn won with scraps is deferred, not sent.
_TURN_MIN_CALL_S = 60.0


def _long_key(model: str, prompt: str) -> str:
    import hashlib
    return hashlib.sha256(f"{model}\0{prompt}".encode("utf-8")).hexdigest()


def _long_output_budget(prompt: str, response: dict | None) -> int:
    """Output tokens a long retry may use inside one deployed slot."""
    usage = response.get("usage") if isinstance(response, dict) else None
    prompt_tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
    if type(prompt_tokens) is not int or prompt_tokens < 0:
        # Worst case for CJK-dense text, not a tokenizer measurement.
        prompt_tokens = len(prompt)
    return max(0, min(LLM_LONG_MAX_TOKENS,
                      LOCAL_SLOT_TOKENS - prompt_tokens - LOCAL_TOKEN_RESERVE))


def _long_marks() -> dict:
    try:
        with open(_LONG_PATH, encoding="utf-8") as f:
            marks = json.load(f)
    except (OSError, ValueError, RecursionError):
        marks = {}
    if not isinstance(marks, dict):
        marks = {}
    # hand-edited values (non-int) would raise at `level >= 2`
    out = {k: v for k, v in marks.items() if type(v) is int}
    # marks this process could not persist still apply here (T8)
    for k, v in _LONG_UNSAVED.items():
        out[k] = max(v, out.get(k, 0))
    return out


# Marks whose durable save failed (lock busy, disk/permission error):
# kept in-process so this worker does not repeat the doomed base-ceiling
# call, bounded like the file. Counted for the run record instead of
# being dropped silently (T8).
_LONG_UNSAVED: dict = {}
_LONG_MARK_FAILURES = {"busy": 0, "error": 0}


def long_mark_failures() -> dict:
    """Cumulative unsaved long-output marks of this process by cause."""
    return dict(_LONG_MARK_FAILURES)


def _long_mark(key: str, level: int) -> None:
    """Keep retry suppression monotonic without waiting for another worker.
    A failed save stays non-fatal but is logged, counted and remembered
    in-process."""
    import fcntl
    try:
        os.makedirs(os.path.dirname(_LONG_PATH), exist_ok=True)
        with open(_LONG_PATH + ".lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            marks = _long_marks()
            level = max(level, marks.pop(key, 0))
            marks[key] = level
            while len(marks) > _LONG_MAX:
                marks.pop(next(iter(marks)))
            safe_io.atomic_publish_text(_LONG_PATH, json.dumps(marks))
        _LONG_UNSAVED.clear()   # the merged write persisted them all
    except Exception as e:
        cause = "busy" if isinstance(e, BlockingIOError) else "error"
        _LONG_MARK_FAILURES[cause] += 1
        _LONG_UNSAVED[key] = max(level, _LONG_UNSAVED.pop(key, 0))
        while len(_LONG_UNSAVED) > _LONG_MAX:
            _LONG_UNSAVED.pop(next(iter(_LONG_UNSAVED)))
        # code and exception class only — never the prompt or its key
        print(json.dumps({"event": "semantic_long_mark_unsaved",
                          "cause": cause, "error": type(e).__name__,
                          "level": level}),
              file=sys.stderr, flush=True)


_LLM_FAILURE: str | None = None
_LLM_FAILURE_DETAIL: dict | None = None
_LLM_FAILURE_SEQ = 0


def llm_failure_state() -> tuple[int, str | None, dict | None]:
    """Monotonic failure-write generation, fixed code, and fixed backend detail."""
    return _LLM_FAILURE_SEQ, _LLM_FAILURE, _LLM_FAILURE_DETAIL


def last_llm_failure() -> str | None:
    """Failure code of the latest llm_chat call, or None after a success.

    Run records carry the code only — never model text."""
    return _LLM_FAILURE


def _failed(code: str | None, detail: dict | None = None):
    global _LLM_FAILURE, _LLM_FAILURE_DETAIL, _LLM_FAILURE_SEQ
    _LLM_FAILURE_SEQ += 1
    _LLM_FAILURE = code
    _LLM_FAILURE_DETAIL = detail
    return None


def _wire_metric_route() -> str:
    """Stable route label for the shared local-LLM wire metric."""
    if _inference_purpose.get() == "quality_repair":
        return "semantic.quality_repair"
    target = _inference_target.get()
    phase = target[1] if isinstance(target, tuple) and len(target) == 2 else "backlog"
    if not isinstance(phase, str) or not phase or len(phase) > 70 or not phase.isascii() \
            or not all(c.islower() or c.isdigit() or c in "._-" for c in phase):
        phase = "backlog"
    return "semantic." + phase


def llm_chat(prompt: str, timeout: int = LLM_TIMEOUT,
             max_tokens: int = LLM_MAX_TOKENS) -> str | None:
    """One local-llama.cpp chat call via the shared loopback adapter.
    The model gets no tools and no send capability; worker-isolated
    request, no proxy, no redirect, bounded bytes (INV-13, §15.3).
    Returns raw text or None (a model failure); raises
    ``semantic_runtime.LLMNotSent`` when the request never left — an
    admission hold/deferral or a refused connection — so callers can
    wait without consuming an attempt (mirrors extract_llm's
    ``_DEFERRED``)."""
    endpoint, model = llm_conf()
    err_out: dict = {}
    _failed(None)
    metric_route = _wire_metric_route()
    global _FMT_MODE, _FMT_TS
    # T20: under admission each send (retries included) takes its own
    # class permit; the loop below is otherwise identical
    send = partial(local_llm.admitted_chat, "mcs.semantic") \
        if local_llm.admission_enabled() else local_llm.chat
    # the probe spends the caller's budget, never adds to it: the
    # runtime sized ``timeout`` to the job deadline (absolute)
    call_deadline = time.monotonic() + timeout
    key = _long_key(model, prompt)
    level = _long_marks().get(key, 0)
    summary_target = _summary_target()
    if summary_target:
        max_tokens = min(max_tokens, LLM_SUMMARY_MAX_TOKENS)
        if level:
            if level < 2:
                _long_mark(key, 2)
            return _failed("long_ceiling")
    if level >= 2:
        return _failed("long_ceiling")   # even the long ceiling stopped on length
    remaining = call_deadline - time.monotonic()
    # reserve the body floor for the real call: the probe's deadline
    # stops short of it; one physical turn covers probe+first body so
    # the body reuses the probed slot, while every resend re-acquires
    floor = LONG_MIN_CALL_S if level \
        else min(_TURN_MIN_CALL_S, remaining / 2)
    if level and 0 < remaining < LONG_MIN_CALL_S:
        _failed("long_output_needs_budget")
        raise runtime.LLMNotSent("long_output_needs_budget")
    # resolve the format cache once: a hit is used to completion and only a
    # miss pays the probe margin inside the shared turn — a TTL crossing
    # between two reads must not split probe and body turns
    format_memory = _SUMMARY_FMT_CACHE if summary_target else _format_memory(endpoint, model)
    schema = _SUMMARY_RESPONSE_SCHEMA if summary_target else None
    schema_name = _SUMMARY_SCHEMA_NAME if summary_target else None
    cached = _cached_format(endpoint, model, format_memory)
    probe_due = cached is None
    margin = local_llm.PROBE_TURN_MIN_S if probe_due else 0.0
    fmt = cached
    long_ceiling = LLM_LONG_MAX_TOKENS
    probe_err: dict = {}
    first_send = True
    first_call = True

    def _probe(probe_error):
        if summary_target:
            return _probe_format(endpoint, model, timeout,
                                 call_deadline - floor, probe_error,
                                 schema=schema, schema_name=schema_name,
                                 memory=format_memory)
        return _probe_format(endpoint, model, timeout,
                             call_deadline - floor, probe_error)

    def _probe_turn_fit(held):
        return held is not None and call_deadline - time.monotonic() >= floor + margin

    def _send_budget_open(_fmt, sends, downgrades):
        remaining = call_deadline - time.monotonic()
        if first_send:
            if not level and remaining < floor:
                # the probe's own elapsed time can spend the floor the turn
                # was acquired for — the first body never leaves below it
                return "deadline"
            if remaining <= 0:
                return "deadline"
            if level and remaining < LONG_MIN_CALL_S:
                return "long_output_needs_budget"
        elif remaining <= 0:
            return "deadline"
        return None

    def _retry_budget_open(_fmt, _response, _err, _downgrades):
        remaining = call_deadline - time.monotonic()
        if remaining <= 0 or (level and remaining < LONG_MIN_CALL_S):
            # A format refusal is not a plain-prompt rejection. Exhausted or
            # under-sized work stays retryable without another send.
            return "format_rejected"
        return None

    def _send_kwargs(_fmt, _response_format, _sends, _downgrades):
        nonlocal first_send
        first_send = False
        remaining = call_deadline - time.monotonic()
        return {"timeout": remaining,
                "max_tokens": max(max_tokens, long_ceiling) if level else max_tokens,
                "extra_payload": {"id_slot": local_llm.request_slot()},
                "turn_min_s": LONG_MIN_CALL_S if level
                else min(_TURN_MIN_CALL_S, remaining / 2)}

    def _format_downgraded(next_fmt, _response, _err, _count):
        format_memory[(endpoint, model)] = (next_fmt, time.monotonic())
        if not summary_target:
            _mirror_format(next_fmt, time.monotonic())
            _FMT_CACHE[(endpoint, model)] = (_FMT_MODE, _FMT_TS)
        if next_fmt == "plain":
            _remember_plain(endpoint, model)

    while True:
        probing = probe_due and first_call
        with local_llm.call_route(metric_route):
            result = local_llm.formatted_chat(
                prompt, endpoint=endpoint, model=model, fmt=fmt,
                client_route="mcs.semantic", timeout=timeout, schema=schema,
                schema_name=schema_name,
                deadline=call_deadline, max_tokens=max_tokens,
                request_fn=local_llm.bounded_request, error_out=err_out,
                probe=_probe, probe_due=probing, probe_error=probe_err,
                hold_probe_turn=True, turn_deadline=call_deadline,
                floor_s=floor, probe_margin_s=margin,
                turn_slot=local_llm.request_slot() if probing else None,
                turn_fit=_probe_turn_fit,
                sender=send, prepare_send=_send_kwargs,
                before_send=_send_budget_open, before_retry=_retry_budget_open,
                on_downgrade=_format_downgraded)
        first_call = False
        response = result.response
        fmt = result.format

        if result.outcome == "turn_unfit":
            _failed("probe_unsent")
            raise runtime.LLMNotSent("probe_unsent")
        if result.outcome == "probe_unobserved":
            kind = probe_err.get("kind")
            if probe_err.get("status") == 503:
                _failed("unavailable")
                raise runtime.LLMNotSent("llm_unavailable")
            if kind == "unreachable":
                _failed("unreachable")
                raise runtime.LLMNotSent("llm_unreachable")
            if kind == "transport":
                # the probe left and died in transport — work was consumed;
                # a model failure, never a not-sent defer
                return _failed("transport")
            _failed("probe_unsent")
            raise runtime.LLMNotSent("probe_unsent")
        if result.outcome == "send_blocked":
            if result.detail == "long_output_needs_budget":
                _failed("long_output_needs_budget")
                raise runtime.LLMNotSent("long_output_needs_budget")
            return _failed("deadline")
        if result.outcome == "format_retry_blocked":
            return _failed("format_rejected")
        if result.outcome == "admission":
            # a denial/deferral never left — the verdict, never model text
            raise runtime.LLMNotSent(f"llm_admission:{response['admission']}")

        if response is not None and response.get("finish_reason") == "length":
            if summary_target:
                level = 2
                _long_mark(key, level)
            else:
                level += 1
                long_ceiling = _long_output_budget(prompt, response)
                if level == 1 and long_ceiling <= max_tokens:
                    # The retry cannot add output room inside this slot. Treat it
                    # as the already-exhausted ceiling so later runs do not keep
                    # buying the same first length stop.
                    level = 2
                _long_mark(key, level)
                if level == 1 and call_deadline - time.monotonic() >= LONG_MIN_CALL_S:
                    continue  # one long-ceiling retry in what is left
        break

    if response is None and err_out.get("kind") == "busy":
        # the other backlog lane held the GPU turn past the deadline:
        # nothing sent, endpoint healthy — a short defer, no backoff
        _failed("busy")
        raise runtime.LLMNotSent("llm_turn_busy")
    if response is None and err_out.get("kind") in ("unreachable", "not_sent"):
        _failed("unreachable")
        raise runtime.LLMNotSent("llm_unreachable")
    if response is not None and response.get("status") == 503:
        # llama-server answers 503 while it is still loading the model
        # (daily restart): no work was done, so defer like a refused connection
        _failed("unavailable")
        raise runtime.LLMNotSent("llm_unavailable")
    if response is not None and response.get("status") == 400:
        # the server definitively rejected the request (context oversize under
        # a fixed slot, or a malformed body) — retrying the same input can
        # never succeed, so this is terminal, not a retryable model failure
        _failed("prompt_rejected")
        raise runtime.LLMRejected("prompt_rejected")
    acceptance = result.acceptance
    if acceptance is not None:
        detail = {"backend": "local"}
        if acceptance == "length_stop":
            detail["length_level"] = level
        return _failed(acceptance, detail)
    _record_inference("local")
    return response["text"]

"""Process one durable semantic job with guarded inference and stage commits."""
from __future__ import annotations
import semantic_store
import semantic_transport
import functools
from contextlib import ExitStack
import time
from mcs_util import load_config, loads_dict
import semantic_jev as jev
import semantic_runtime as runtime
import semantic_publication as v4
from semantic_policy import (KIND_DRAIN_RUN, KIND_FACT_PROJ,
                             KIND_LOOP, KIND_LOOP_EVENT,
                             KIND_PLAN, KIND_USAGE,
                             SCHED_KIND,
                             runtime_config)

from semantic_summary_stages import (
    _why,
)

from semantic_job_assessment import (
    _assess_target as _assess_target,  # re-exported through semantic_drain
    assess_targets,
)
from semantic_job_promotion import (
    _promote_loops as _promote_loops,  # re-exported through semantic_drain
    commit_partial,
    promote,
)
from semantic_job_run import JobRun
from semantic_job_summary import (
    _obtain_summary as _obtain_summary,  # re-exported through semantic_drain
    summarize_targets,
)


def _process_job_inner(ledger, scfg, job, jev_client, llm_fn, deadline,
                       cfg_path: str | None = None,
                       config_generation: str | None = None,
                       reserve_fn=None, lane: str | None = None, *,
                       jev_transport=None, jev_timing=None,
                       diagnostics: dict, shadow_stats: dict | None = None,
                       jev_skip: str | None = None) -> str:
    """One semantic job -> durable artifacts + job state transition.
    Returns 'done'|'deferred'|'deferred_short'|'retry'|'failed'|'stale'."""
    run = JobRun(ledger, scfg, job, jev_client, llm_fn, deadline,
                 cfg_path=cfg_path, config_generation=config_generation,
                 reserve_fn=reserve_fn, lane=lane, jev_transport=jev_transport,
                 jev_timing=jev_timing, diagnostics=diagnostics,
                 shadow_stats=shadow_stats, jev_skip=jev_skip)
    outcome = run.open()
    if outcome is not None:
        return outcome
    outcome = run.admit()
    if outcome is not None:
        return outcome
    run.bind_transports()
    run.record_bundle()
    assess_targets(run)
    if run.incomplete:
        return run.assessment_outcome()
    summarize_targets(run)
    if run.incomplete:
        return commit_partial(run)
    return promote(run)


NOT_SENT_BACKOFF_S = 3600
# Cloud refusals semantic_transport raises before any reservation or send
# (CloudNotSent, or a send blocked before reservation). A refused call of
# these stages is timed like any call but is not evidence that a model ran
# or a request left; only one the transport marks ``settled_repeat`` or
# ``parked`` is known to wait on an input change, and one it marks
# ``worker_wait`` on a send this process may not make. A refused local path
# (semantic_transport.LOCAL_REFUSED_STAGE) and the cloud-only lane's
# hand-over of an ended request (``cloud_superseded_local``) count the same
# way only when the transport marks that refusal ``unsent``.
UNSENT_HOLD_STAGES = frozenset({"cloud_unit_unresolved"})


_LLM_DOWN_REASONS = frozenset({"llm_unreachable", "llm_unavailable"})


def local_fallback_allowed(db, project_id, message_id, fingerprint) -> bool:
    """Whether a member may fall back to the local model after a cloud refusal.

    Never join a member's local result to a previously persisted cloud
    prefix, or to a chunk whose producer cannot be proven — decided per
    actual target, so one member's cloud chunks never forbid another's
    local. A readable row of another local model is reused by neither
    side, so only a proven cloud row or an unproven row of the configured
    local model (or an unreadable one) forbids the fallback."""
    import semantic_chunk_cache
    import semantic_extraction
    rows = db.execute("SELECT * FROM artifacts WHERE project_id=? AND kind IN (?,?) "
        "AND message_id IS ? AND (NOT json_valid(meta) OR json_extract(meta,'$.source_fingerprint')=?)",
        (project_id, semantic_extraction.KIND_CHUNK,
         semantic_extraction.KIND_CHUNK_V2, message_id, fingerprint)).fetchall()
    model = semantic_transport.scoped_local_model()
    return all(provider == 'local' or provider is None and row['model'] != model
               and loads_dict(row['meta']) is not None
               for row, provider in ((row, semantic_chunk_cache._cached_provider(db, row))
                                     for row in rows))


def _process_job(ledger, scfg, job, jev_client, llm_fn, deadline,
                 cfg_path: str | None = None,
                 config_generation: str | None = None,
                 reserve_fn=None, lane: str | None = None, *,
                       jev_transport=None, jev_timing=None, cloud_transport=None, llm_timing=None,
                       cloud_only=False,
                 diagnostics: dict, shadow_stats: dict | None = None,
                 jev_skip: str | None = None) -> str:
    """Preserve stale workers while bounding timeouts after dispatched work."""
    requests_before = jev_client.requests_made if jev_client is not None else 0
    llm_started = False
    local_llm_fn = llm_fn

    @functools.wraps(llm_fn)
    def tracked_llm(*args, **kwargs):
        nonlocal llm_started
        llm_started = True
        return llm_fn(*args, **kwargs)

    def jev_sent():
        return (jev_client is not None
                and jev_client.requests_made > requests_before)

    try:
        with ExitStack() as stack:
            stack.enter_context(semantic_transport.inference_targets(runtime.execution_generation(scfg)))
            if cloud_transport is not None and lane == "backlog":
                token = runtime.JobToken.from_row(job)
                payload = runtime.parse_payload(job)
                targets = payload.get("targets", [job["message_id"]])

                def source():
                    bundle = semantic_store.thread_bundle(
                        ledger.db, job["project_id"], job["message_id"], targets)
                    return bundle["source_fingerprint"] if bundle else None

                fingerprint = source()

                def fallback_current(mid):
                    return local_fallback_allowed(ledger.db, job['project_id'], mid, fingerprint)

                def current():
                    try:
                        runtime.guard(ledger, token, deadline=deadline,
                            expected_config_generation=config_generation,
                            expected_execution_generation=runtime.execution_generation(scfg),
                            expected_mode=scfg["mode"], cfg_path=cfg_path,
                            load_cfg=load_config, parse_cfg=runtime_config,
                            source_fingerprint=fingerprint, current_source=source, stage="cloud")
                    except runtime.RuntimeGuardError:
                        return False
                    return True

                # The cloud-only lane never runs the local model; it reads the
                # same local-path check only to tell whether a member it hands
                # over after an ended request could be taken by a local lane.
                cloud = stack.enter_context(semantic_transport.backlog_inference(
                    ledger, load_config() if cfg_path is None else load_config(cfg_path),
                    job, runtime.job_deadline(scfg, deadline), current, cloud_transport,
                    local_fallback=local_llm_fn if not cloud_only else None,
                    fallback_current=fallback_current))
                if cloud_only and cloud is None:
                    raise runtime.LLMNotSent("cloud_scope_or_budget")
                if cloud is not None:
                    def cloud_call(prompt, timeout=None, max_tokens=None):
                        started = time.perf_counter()
                        before = llm_timing["s"] if llm_timing is not None else 0.0
                        unsent = False
                        try:
                            kwargs = {"timeout": timeout}
                            if max_tokens is not None and runtime.accepts_keyword(cloud, "max_tokens"):
                                kwargs["max_tokens"] = max_tokens
                            return cloud(prompt, **kwargs)
                        except runtime.LLMNotSent as error:
                            unsent = (getattr(error, "stage", None) in UNSENT_HOLD_STAGES
                                      or getattr(error, "unsent", False) is True)
                            if unsent:
                                # The long wait needs every such refusal of
                                # this pass proven a settled repeat, a parked
                                # hand-over or a send only another process
                                # may make.
                                worker_wait = getattr(error, "worker_wait", False) is True
                                parked = getattr(error, "parked", False) is True
                                diagnostics["unsent_settled"] = (
                                    diagnostics.get("unsent_settled", True)
                                    and (worker_wait or parked
                                         or getattr(error, "settled_repeat", False) is True))
                                if worker_wait:
                                    diagnostics["unsent_worker_wait"] = True
                                if parked:
                                    diagnostics["unsent_parked"] = True
                            raise
                        finally:
                            if llm_timing is not None:
                                elapsed = time.perf_counter() - started
                                # A fallback can already have charged this same accumulator.
                                llm_timing["s"] += max(0.0, elapsed - (llm_timing["s"] - before))
                                # The refusal's time is still charged; only a
                                # call that may have run or sent is evidence.
                                if not unsent:
                                    llm_timing["dispatched"] = True
                    llm_fn = cloud_call
            status = _process_job_inner(
                ledger, scfg, job, jev_client, tracked_llm, deadline,
                cfg_path=cfg_path, config_generation=config_generation,
                reserve_fn=reserve_fn, lane=lane, diagnostics=diagnostics, shadow_stats=shadow_stats,
                jev_transport=jev_transport, jev_timing=jev_timing, jev_skip=jev_skip)
        from extraction_refresh import refresh_extraction_cards
        if semantic_store.refresh_cards_allowed(ledger.db, job['project_id'], job['message_id']):
            refresh_extraction_cards(ledger, job["project_id"], job["message_id"])
        return status
    except runtime.RuntimeOff as error:
        _why(diagnostics, 'permission_refused' if error.stage.endswith(':permission') else 'off_or_scope')
        # The row itself is unchanged: a lasting refusal waits like the
        # drain's own pause, off, scope and Jev-skip checks. A review
        # withdrawn mid-job is not one: the next pass runs it with Jev skipped.
        diagnostics["runtime_off"] = not error.stage.endswith(':jev_review')
        return "stale"
    except runtime.RuntimeStale as error:
        _why(diagnostics, 'source_changed' if error.stage.endswith(':source') else 'generation_changed')
        return "stale"
    except runtime.LLMNotSent as e:
        diagnostics["not_sent"] = getattr(e, "stage", None)
        if diagnostics["not_sent"] in ("llm_turn_busy", "probe_unsent"):
            # the other lane held the GPU turn (for the call or its format
            # probe): the endpoint is healthy and the next pass normally
            # gets it, so no hourly backoff. The chunk preflight runs after
            # the call, so this pass's Jev spend is durable and reused
            return "deferred"
        # admission hold / refused connection: the LLM request never
        # left, so no attempt is consumed — but Jev calls this pass
        # already made (e.g. the per-chunk preflight) are real spend:
        # back off hourly so a held LLM cannot re-spend the Jev budget
        # every minute
        return "deferred_backoff" if jev_sent() else "deferred"
    except runtime.RuntimeBudgetShort as error:
        # earlier calls of this pass completed and persisted; the next
        # one could not start in the remaining budget — resume next
        # tick from the durable stages without charging an attempt.
        # Distinct from "deferred" so run_due stops the pass: the
        # remaining budget cannot fit another long generation either
        _why(diagnostics, "budget_short")
        if not jev_sent() and not llm_started:
            diagnostics["not_sent"] = error.stage
        return "deferred_short"
    except runtime.RuntimeBudget as e:
        _why(diagnostics, f"budget_{e.stage}")
        return "retry" if jev_sent() or llm_started else "deferred"


def _jev_error_brief(error) -> dict | None:
    """Kind/class of a JevError for run-record diagnostics (no bodies)."""
    if error is None:
        return None
    return {"kind": str(getattr(error, "kind", "") or "")[:40],
            # JevError.detail is a code (never a response body) — the
            # protocol_error variant is only diagnosable from it
            "detail": str(getattr(error, "detail", "") or "")[:60],
            "status": getattr(error, "status", 0) or 0,
            "class": jev.failure_class(error)}


_STAGE_KINDS = (KIND_FACT_PROJ, v4.KIND_V4_STAGE, KIND_LOOP,
                KIND_LOOP_EVENT, KIND_PLAN)


def _last_stage_artifact(ledger, project_id) -> int:
    """Highest id of a semantic stage artifact for this project (Jev
    usage receipts and drain bookkeeping excluded) — a pass that raised
    it made durable progress."""
    ph = ",".join("?" * len(_STAGE_KINDS))
    return ledger.db.execute(
        "SELECT COALESCE(MAX(artifact_id),0) FROM artifacts "
        # GLOB, not LIKE: a case-insensitive LIKE cannot seek
        # idx_artifacts_lookup, and its OR branch forced a full
        # artifacts scan for every job, twice per pass
        "WHERE project_id=? AND (kind GLOB 'semantic_*' "
        f"OR kind IN ({ph})) AND kind NOT IN (?,?,?)",
        (project_id, *_STAGE_KINDS, KIND_USAGE, KIND_DRAIN_RUN,
         SCHED_KIND)).fetchone()[0]


def _timed_llm(fn):
    """Wrap an injected llm_fn so wall time accumulates without
    changing its signature contract — ``timeout`` and ``max_tokens`` are forwarded only
    when the inner callable accepts them (``llm_call`` inspects the
    signature the same way). ``dispatched`` records, apart from the
    measured time, that a call was made that may have run a model."""
    acc = {"s": 0.0, "dispatched": False}
    accepts_max_tokens = runtime.accepts_keyword(fn, "max_tokens")
    if runtime.accepts_timeout(fn) and accepts_max_tokens:
        def timed(prompt, timeout=None, max_tokens=None):
            started = time.perf_counter()
            try:
                kwargs = {"timeout": timeout}
                if max_tokens is not None:
                    kwargs["max_tokens"] = max_tokens
                return fn(prompt, **kwargs)
            finally:
                acc["s"] += time.perf_counter() - started
                acc["dispatched"] = True
    elif runtime.accepts_timeout(fn):
        def timed(prompt, timeout=None):
            started = time.perf_counter()
            try:
                return fn(prompt, timeout=timeout)
            finally:
                acc["s"] += time.perf_counter() - started
                acc["dispatched"] = True
    elif accepts_max_tokens:
        def timed(prompt, max_tokens=None):
            started = time.perf_counter()
            try:
                kwargs = {"max_tokens": max_tokens} if max_tokens is not None else {}
                return fn(prompt, **kwargs)
            finally:
                acc["s"] += time.perf_counter() - started
                acc["dispatched"] = True
    else:
        def timed(prompt):
            started = time.perf_counter()
            try:
                return fn(prompt)
            finally:
                acc["s"] += time.perf_counter() - started
                acc["dispatched"] = True
    return timed, acc

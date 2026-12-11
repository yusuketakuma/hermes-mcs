"""意味解析ジョブ1回分の入力・世代確認・推論経路と、各段が共有する状態を持つ。"""
from __future__ import annotations
import json
import sqlite3
from mcs_util import load_config, loads_dict
from inference_version import (CURRENT_VERSION, VERSION_KEY, is_current)
import semantic_jev as jev
import semantic_runtime as runtime
import semantic_jev_window
import semantic_conversion as cohort
import semantic_store
import semantic_transport
from semantic_policy import (KIND_AUDIT, KIND_BUNDLE, KIND_FACTS, KIND_FACTS_V2, SCHEMA_VERSION,
                             policy_fingerprint, runtime_config, local_judge)
from semantic_store import current_artifact
from semantic_due_selection import _backlog_commit_reserve

# Step results that end a per-target step early: stop the pass's target loop,
# or go on with the next target.
STOP = "stop"
NEXT = "next"


def _fixed_stop_reason(reason, fallback):
    import cloud_backlog_codes
    return (reason if isinstance(reason, str) and reason in cloud_backlog_codes._SEMANTIC_STOP_REASONS
            else fallback)


def _fact_kind(scfg) -> str:
    return KIND_FACTS_V2 if scfg.get("fact_source", "legacy") == "canonical" else KIND_FACTS


class JobRun:
    """One semantic job pass: its bound inputs, guarded transports and the outcome flags its steps share."""

    def __init__(self, ledger, scfg, job, jev_client, llm_fn, deadline, *,
                 cfg_path, config_generation, reserve_fn, lane,
                 jev_transport, jev_timing, diagnostics, shadow_stats, jev_skip):
        self.ledger = ledger
        self.scfg = scfg
        self.job = job
        self.jev_client = jev_client
        self.llm_fn = llm_fn
        self.cfg_path = cfg_path
        self.config_generation = config_generation
        self.reserve_fn = reserve_fn
        self.lane = lane
        self.jev_transport = jev_transport
        self.jev_timing = jev_timing
        self.diagnostics = diagnostics
        self.shadow_stats = shadow_stats
        self.jev_skip = jev_skip
        self.pid, self.root = job["project_id"], job["message_id"]
        if jev_skip is not None:
            diagnostics["jev_skip_reason"] = jev_skip
        self.token = runtime.JobToken.from_row(job)
        self.deadline = runtime.job_deadline(scfg, deadline)
        # Stages and their result guards keep the job deadline. In the backlog
        # lane every unlocked transport (local model and Jev) must end a commit
        # reserve earlier, so its result can wait out a tick's hold on the run
        # lock and still be written in time.
        self.transport_deadline = self.deadline - (_backlog_commit_reserve(scfg)
                                                   if lane == "backlog" else 0.0)
        self.pl = None
        self.targets = None
        self.bundle = None
        self.fp = None
        self.policy = None
        self.all_targets = []
        self.members = {}
        self.fact_source = "legacy"
        self.facts_by_target: dict[int, list] = {}
        self.v2_docs_by_target: dict[int, dict] = {}
        self.coverage_by_target: dict[int, list] = {}
        self.detail_findings: dict[int, list] = {}
        self.verdicts: dict[int, dict] = {}
        self.incomplete = False
        self.hard_fail = False   # non-retryable Jev error — bound the retries
        self.not_sent = None     # a summary/repair could not dispatch
        self.retryable_failure = False
        self.resource_wait = False
        self.results = {}
        self.held_empty_targets = set()
        self.held_member_targets = {}    # target -> the member-bound refusal that held it

    def open(self):
        """Load the payload and the thread bundle; returns the outcome when the job cannot run."""
        pl = self.pl = loads_dict(self.job["payload"])
        if pl is None or not is_current(pl):
            return "failed"
        targets = self.targets = pl.get("targets", [self.root])
        if targets is None:
            return "failed"
        try:
            self.bundle = semantic_store.thread_bundle(self.ledger.db, self.pid, self.root, targets)
        except ValueError:
            return "failed"
        if self.bundle is None:
            # source vanished — nothing to preserve for it; mark done so
            # the row does not re-run as a no-op on every drain
            return "done" if runtime.transition(self.ledger, self.token, "done") \
                else "stale"
        self.fp = self.bundle["source_fingerprint"]
        self.policy = policy_fingerprint(self.scfg)
        return None

    def current_source_fp(self):
        fresh = semantic_store.thread_bundle(self.ledger.db, self.pid, self.root,
                                             self.targets or [self.root])
        return fresh["source_fingerprint"] if fresh else None

    def guard(self, stage):
        ledger, scfg, fp = self.ledger, self.scfg, self.fp
        try:
            if self.jev_skip is not None and not local_judge(scfg):
                # Even a skipped external call must not bypass a malformed/expired
                # authorization window or an unreadable usage ledger. A local
                # judgment has neither an external window nor external spend to verify.
                try:
                    semantic_jev_window.verify_jev_skip(ledger, self.jev_skip, scfg, lane=self.lane,
                                                        cfg_path=self.cfg_path)
                except (jev.JevError, ValueError, sqlite3.Error):
                    raise runtime.RuntimeOff(stage + ':jev_unverified') from None
            runtime.guard(
                ledger, self.token, deadline=self.deadline,
                expected_config_generation=self.config_generation,
                expected_execution_generation=runtime.execution_generation(scfg),
                expected_mode=scfg["mode"], cfg_path=self.cfg_path,
                load_cfg=load_config, parse_cfg=runtime_config,
                source_fingerprint=fp, current_source=self.current_source_fp,
                stage=stage)
        except runtime.RuntimeStale as error:
            # Keep the stale marker bound to the worker's original
            # fingerprint.  A fresh bundle must never be used to label an
            # old worker's result.
            if error.stage.endswith(":source"):
                ledger.artifact_add(
                    KIND_AUDIT,
                    json.dumps({"status": "STALE", "findings": [],
                                "target_message_id": self.root},
                               ensure_ascii=False),
                    project_id=self.pid, message_id=self.root, model=jev.model_in_use(scfg),
                    meta={VERSION_KEY: CURRENT_VERSION, "inference_requests": semantic_transport.inference_requests(), "fingerprint": fp, "policy_fingerprint": self.policy, "schema": SCHEMA_VERSION,
                          "audit_status": "STALE",
                          "technical_status": "stale"})
            raise

    def owner_guard(self, stage):
        runtime.owner_guard(self.ledger, self.token, source_fingerprint=self.fp,
                            current_source=self.current_source_fp, stage=stage)

    def admit(self):
        """Admission guard and the unbounded-job hold; returns the outcome when held."""
        self.guard("admission")
        if cohort.hold_unbounded_job(self.ledger, self.job):
            return "failed"
        return None

    def bind_transports(self):
        """Route every actual Jev/local-model boundary through the same identity check."""
        # A real Jev client additionally gets a hook before each internal
        # retry attempt and a durable reservation immediately before the POST.
        scfg = self.scfg
        raw_jev_client = self.jev_client
        self.llm_fn = runtime.guarded_llm(
            # a backlog worker owns its slot: one long-output call may use the
            # transport deadline instead of burning 600 s per attempt (2026-10-10)
            self.llm_fn, self.guard, self.transport_deadline,
            timeout_cap=None if self.lane == "backlog" else semantic_transport.LLM_TIMEOUT,
            # the shared follow-up reserve or two thirds of the per-job budget,
            # whichever is smaller — a call that cannot fit defers the pass
            # instead of overrunning it
            call_reserve=min(runtime.LLM_CALL_RESERVE_S,
                             float(scfg["job_budget_seconds"]) * 2 / 3))
        local_judge_transport = None
        if getattr(raw_jev_client, "uses_jev_window", True) is False:
            # The local judge is another use of this job's guarded local-model
            # path, never an external transport with a Jev timing/lock lane.
            # Keep the shared client unmutated: another job binds its own guard.
            def local_judge_transport(_generate, prompt, timeout):
                kwargs = {"timeout": timeout}
                max_tokens = getattr(raw_jev_client, "max_tokens", None)
                if max_tokens is not None:
                    kwargs["max_tokens"] = max_tokens
                return self.llm_fn(prompt, **kwargs)
        self.jev_client = runtime.bind_jev(
            raw_jev_client, self.guard, self.reserve_fn,
            cutoff=self.transport_deadline if self.lane == "backlog" else None,
            transport=(local_judge_transport if local_judge_transport is not None else self.jev_transport),
            timing=self.jev_timing, config_path=self.cfg_path)

    def record_bundle(self):
        """Record the evaluated bundle once and select the targets with a full body."""
        pl, bundle, scfg = self.pl, self.bundle, self.scfg
        root, fp, policy = self.root, self.fp, self.policy
        # provenance on the recorded bundle (spec §12.1): which stored
        # origin event / capture path this evaluation descends from
        origin = pl.get("origin") if isinstance(pl.get("origin"), dict) \
            else {}
        bundle["origin_event_id"] = origin.get("event_id")
        bundle["capture_origin"] = origin.get("source")
        if current_artifact(self.ledger.db, KIND_BUNDLE, root, fp, policy) is None:
            self.ledger.artifact_add(
                KIND_BUNDLE, json.dumps(bundle, ensure_ascii=False, separators=(',', ':')),
                project_id=self.pid, message_id=root, model=jev.model_in_use(scfg),
                meta={VERSION_KEY: CURRENT_VERSION, "inference_requests": semantic_transport.inference_requests(), "fingerprint": fp, "policy_fingerprint": policy, "schema": SCHEMA_VERSION,
                      "input_generation": semantic_store.semantic_input_generation_from_members(bundle["members"])})
        self.all_targets = [t for t in (self.targets or [root])
                            if any(m["message_id"] == t
                                   and m['body_state'] == 'full' and m['body_original']
                                   for m in bundle["members"])]
        self.members = {m["message_id"]: m for m in bundle["members"]}
        self.fact_source = scfg.get("fact_source", "legacy")

    def activate_skip(self, reason):
        self.jev_skip = reason
        self.jev_client = None
        self.diagnostics["jev_skip_reason"] = reason
        self.guard("jev_skip")

    def skip_jev(self, reason, stage):
        """Continue the pass without Jev for the given reason, guarded at ``stage``."""
        self.jev_skip = reason
        self.diagnostics["jev_skip_reason"] = reason
        self.jev_client = None
        self.guard(stage)

    def assessment_outcome(self):
        """Outcome of a pass that stopped before any summary was attempted."""
        if (self.held_member_targets and set(self.held_member_targets) == set(self.all_targets)
                and not self.hard_fail and not self.retryable_failure and self.not_sent is None):
            # Every target met its own member-bound refusal before any summary:
            # the drain can judge the hold of a multi-target job from them.
            self.diagnostics["held_target_codes"] = dict(self.held_member_targets)
        if self.hard_fail:
            return "failed"
        if self.retryable_failure:
            # deterministic failure (e.g. protocol_error, oversized
            # payload) — deferring forever would burn a Jev call every
            # tick on an input that can never pass; bounded retry ends
            # 'failed' where status_report can surface it
            return "retry"
        return "deferred"

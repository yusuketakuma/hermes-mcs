"""抽出パスの保留時間・再開可否・採用時ガードを判定する補助処理。"""
import json
import os
import sqlite3
import sys
import time

import cloud_backlog_codes
import extract_llm_local_rebuild as local_rebuild
from extract_llm_context import _pending_superseded_scan
from extract_llm_engine import _resume_promotion_refusal
from extract_llm_source_contract import REVIVE_COOLDOWN_S, _PREPARE_HOLD_S


def _resume_admission_refused(r, saved, hints):
    """Live-resume admission shared with the engine preflight.

    A sticky refused flag or a promote candidate that would stay
    unresolved under this run's hints refuses the whole job. Detecting a
    promote refusal here marks the row so later captures and checkpoint
    writes stay refused instead of re-arming the slot."""
    if r.get("_resume_refused") or r.get("_checkpoint_conflict"):
        return True
    if not saved:
        return False
    if _resume_promotion_refusal(
            saved, body=r["body_text"], chunk_size=r["_chunk_size"],
            splits=r["_splits"], hints=hints,
            posted_at=r["posted_at"]) is not None:
        r["_resume_refused"] = True
        return True
    return False


def _prepare_hold_s(ledger, row, reasons):
    """How long a prepare refusal keeps its bounded claim. A positive mismatch of a local-rebuild
    approval (PROOF_CHANGED) waits the long revive interval, but only while the approval it was
    decided against is still the current one; a changed approval, UNVERIFIED and every other
    refusal keep the short prepare hold. A superseded hold (prepare_context_load_superseded:
    the migration's financial guard held one of its prompts) waits the same long interval,
    but only while the pending set is still provably retired-generation apart from the
    migration's own checkpoints; a regenerated pending set, an unreadable scan and every
    other refusal keep the short hold so the next selection reconsiders the row on the
    normal path.
    Not terminal: a later re-match is seen after the wait.
    Called by _claim inside its writer transaction, so the approval match and the long claim
    commit together."""
    if not isinstance(row, dict):
        # a sqlite3.Row candidate has no .get and never holds long
        return _PREPARE_HOLD_S
    if any(reason in cloud_backlog_codes._INPUT_STABLE_DEFER_REASONS for reason in reasons):
        # A rejection whose result cannot change while the input stays the same
        # must not re-head the queue every pass. The claim payload binds the
        # source binding (_claim input_bound), so a changed source is
        # re-selected without waiting out the hold.
        return REVIVE_COOLDOWN_S
    if "prepare_context_load_superseded" in reasons:
        if row.get("_superseded_local"):
            try:
                if _pending_superseded_scan(ledger.db, row):
                    return REVIVE_COOLDOWN_S
            except sqlite3.Error:
                pass
        return _PREPARE_HOLD_S
    if local_rebuild.PROOF_CHANGED not in reasons:
        return _PREPARE_HOLD_S
    held = row.get("_local_rebuild_held")
    if held is None:
        return _PREPARE_HOLD_S
    try:
        current = local_rebuild.approved_units(ledger.db).get((row["project_id"], row["message_id"]))
    except sqlite3.Error:
        return _PREPARE_HOLD_S
    return REVIVE_COOLDOWN_S if current is not None and local_rebuild.tag(current) == local_rebuild.tag(held) \
        else _PREPARE_HOLD_S


def _rebuild_meta(r, extra):
    """An approved local rebuild's settling write (QC, human report, thin retry) keeps its tag."""
    if r.get("_local_rebuild") is None:
        return extra
    return {**(extra or {}), "local_rebuild": local_rebuild.tag(r["_local_rebuild"])}


def _qc_fix(r, qc):
    """The adopted qc_fix marker; an adopted cloud second attempt records attempt 2 (a missing attempt reads as 1)."""
    marker = {"qc": qc["qc"], "applied": True}
    if r.get("qc_cloud") and r.get("_cloud_mode") == "on":
        marker["attempt"] = 2
    return marker


def _rebuild_guard(ledger, r):
    """...and re-proves its permit inside the same adoption transaction (other rows: unchanged)."""
    if r.get("_local_rebuild") is None:
        return None
    return lambda: local_rebuild.permit_for(ledger, r["_local_rebuild"]) in local_rebuild.RUNNABLE


def _cloud_guard_fence(db):
    """COUNT+MAX snapshot of every cloud_* artifact kind the accounting guard reads.

    Cloud accounting rows are append-only with monotonic artifact ids and no
    UPDATE path touches them, so any reserve/result/disposition/carryover or
    control/circuit write moves this snapshot while unrelated artifact traffic
    does not."""
    return {kind: (count, top) for kind, count, top in db.execute(
        "SELECT kind, COUNT(*), COALESCE(MAX(artifact_id),0) FROM artifacts "
        "WHERE kind GLOB 'cloud_*' GROUP BY kind")}


class _DeferredGuard:
    """Evaluate an adoption guard before the write transaction, then re-prove
    its artifact fence inside it.

    ``prepare`` runs the guard once outside the transaction and captures the
    fence; an in-transaction call accepts that verdict only while the fence
    still matches. A stale fence rejects the adoption — the row stays pending
    and the next attempt re-evaluates — so the write transaction never rescans
    accounting. A held verdict rejects outright, and a prepare-time failure
    leaves the guard unprepared so in-transaction calls evaluate normally."""

    def __init__(self, evaluate, fence, event_extra=None):
        self._evaluate = evaluate
        self._fence = fence
        self._event_extra = event_extra
        self._prepared = None
        self._resolved = None
        self.path = "none"
        self.verdict = None

    def prepare(self):
        self._prepared = self._resolved = None
        self.path = "prepare_failed"
        try:
            # The fence must precede the evaluation: the guard reads a pinned
            # snapshot, so a cloud write landing mid-evaluation is invisible to
            # the verdict yet present in a post-evaluation fence — capturing
            # first makes any such write break the commit-time comparison.
            fence = self._fence()
            verdict = bool(self._evaluate())
            self._prepared = (verdict, fence if verdict else None)
            self.path = "prepared"
        except Exception:
            self._prepared = None

    def __call__(self):
        if self._resolved is not None:
            return self._resolved
        if self._prepared is None:
            self.path = "direct"
            self.verdict = bool(self._evaluate())
            return self.verdict
        verdict, fence = self._prepared
        if fence is None:
            self.path = "prepared_hold"
            self.verdict = False
            return False
        try:
            fresh = self._fence() == fence
        except Exception:
            fresh = False
        if fresh:
            self.path, self.verdict = "reuse", verdict
            return verdict
        self.path, self.verdict = "miss_reject", False
        print(json.dumps({"event": "extract_guard_fence_miss",
                          "pid": os.getpid(), "ts": time.time(),
                          **(self._event_extra or {})}),
              file=sys.stderr, flush=True)
        return False

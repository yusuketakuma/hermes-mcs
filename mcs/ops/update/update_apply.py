"""Apply approved source changes with journals and guarded post-merge effects."""
from __future__ import annotations
import copy
import json
import os
import shlex
import sys
import time
import uuid
from contextlib import ExitStack
import mcs_runtime  # noqa: E402
import mcs_util  # noqa: E402
import install_options  # noqa: E402
import install_options_contract  # noqa: E402
import update_migrations  # noqa: E402
import settings_migration_receipt  # noqa: E402
import update_journal as journal_store  # noqa: E402
import owned_process  # noqa: E402
import update_discovery  # noqa: E402
import restore_evidence  # noqa: E402
import notify_flush  # noqa: E402,F401 - restore text quarantine
import notify_digest  # noqa: E402,F401 - restored digest card reissue
import notify_urgent  # noqa: E402,F401 - restored alert settlement
import alert_view  # noqa: E402,F401 - restored alert card reissue
import extraction_progress  # noqa: E402,F401 - restored card presentation
import present_discord  # noqa: E402,F401 - restored card presentation
import present_slack  # noqa: E402,F401 - restored card presentation
import present_lineworks  # noqa: E402,F401 - restored card presentation
import local_llm  # noqa: E402,F401 - postcheck model/admission diagnostics
import llm_admission  # noqa: E402,F401 - postcheck admission diagnostics
import mcs_restore  # noqa: E402,F401 - existing backup-adoption marker gate
import cloud_inference  # noqa: E402,F401 - rollback cloud-contract validation
from mcs_util import HOME, REPO


from update_execution import (
    _apply_record_success,
    _apply_runtime_gate_errors,
    _apply_tag_gate,
    _apply_validate_args,
    _read_manifest_snapshot,
    _record_attempt,
    _run_post_merge,
)
from update_lifecycle_context import (
    DATA,
    LEDGER,
    ProviderRollbackUnverified,
    RestoreConsentPending,
    STATE_PATH,
    T_FETCH,
    T_MERGE,
    UpdateError,
    _POST_MERGE_UPDATE_FD,
    _PROVIDER_SETTINGS_ONLY,
    _TRANSIENT_BAIL,
    INSTALL_ARGS,
    _NETWORK_BAIL,
    _PRE_CHANGE_STAGES,
    _acquire_run_lock_wait,
    _alert_due,
    _alert_key,
    _bounded_timeout,
    _call_legacy,
    _enqueue_notice,
    _ensure_recovery_marker,
    _hold_after_interrupt,
    _legacy_entry,
    _pin_recovery_marker,
    _record_executed,
    _release_legacy_hold,
    _remove_marker,
    _report,
    _restore_hold_active,
    acquire_update_lock,
    journal,
)
from update_planning import (
    _candidate_commit,
    _plugin_changed,
    _release_migration_probe,
)
from update_preflight import (
    _baseline_check,
    _freeze_schema_rollback,
    _fresh_rollback_state,
    _install_options_snapshot,
    _precheck_target_runtime_files,
    _precheck_target_tree,
    _provider_bridge_verified,
    _provider_migration_needed,
    _provider_rollback_preflight,
    _standalone_sdk_rollback_error,
    precheck_local,
)
from update_recovery import (
    _provider_migration_recovery_hold,
    recover_interrupted,
)
from update_repository import (
    _git,
    _git_out,
    _head_sha,
    _local_changes_outside,
    _release_git_scope,
    _split_source_extras,
    _tree_clean,
)
from update_restore import (
    _adopted_marker,
    _consent_hold,
    _hold_rollback_for_consent,
    _rollback_applying,
    _rollback_backup_error,
    _rollback_layout_error,
    _rollback_tree,
)
from update_runtime_migration import (
    _check_runtime_restore,
    _plan_runtime_migration,
    _verify_install_options_base,
)
from update_services import (
    _quiesce_for_mode,
    quiesce,
    restart_agents,
    restart_services,
)


def _completed_reinstall_forward_safe(failed_state: dict) -> bool:
    """A finished installer is stable only after service rendering has succeeded."""
    applying = failed_state.get("applying") or {}
    if not applying.get("reinstall_done"):
        return False
    rendered = {"services", "restart", "postcheck", "done"}
    if not any(stage.get("stage") in rendered for stage in failed_state.get("stages") or []):
        return False
    return True


def _runtime_migration_interrupted_steps(entry: dict, cfg: dict | None = None) -> list[str]:
    """Safe operator instructions when a runtime migration interrupt cannot be rerun."""
    migration = entry.get("runtime_migration") or {}
    backup = migration.get("backup_path") or "<退避先不明>"
    configured = (cfg or {}).get("recovery_python")
    # During the migration the interpreter running this updater may itself have
    # been moved aside. The independent recovery Python is outside the update
    # tree precisely so this report remains actionable in that window.
    python = configured if isinstance(configured, str) and os.path.isabs(configured) else sys.executable
    py = shlex.quote(python)
    updater = shlex.quote(os.path.join(REPO, "mcs/ops/mcs_update.py"))
    if isinstance(configured, str) and os.path.isabs(configured):
        status = f"{py} {updater} status"
    else:
        status = f"checkout外のPython 3.10以上で {updater} status を実行する"
    return [status,
            f"既存のPython環境と退避候補 {backup} を移動・削除せず保持する",
            "docs/guides/UPGRADE_AGENT.md の runtime_migration_pending を確認し、担当者が復旧方針を決める"]


def _reinstall_manual_completion_steps(entry: dict) -> list[str]:
    """Operator commands for an installer interrupted before its first durable completion."""
    saved_args = install_options.recorded(mcs_util.CONF_PATH,
                                          os.path.join(DATA, "install_options.json")) or []
    merged = list(dict.fromkeys([*saved_args,
                                 *[a for a in entry.get("install_args") or [] if a in INSTALL_ARGS]]))
    args = [shlex.quote(str(arg)) for arg in merged]
    installer = "cd " + shlex.quote(REPO) + " && ./install.sh"
    if args:
        installer += " " + " ".join(args)
    installer += " --no-services"
    py = shlex.quote(sys.executable)
    setup = shlex.quote(os.path.join(REPO, "mcs/ops/mcs_setup.py"))
    updater = shlex.quote(os.path.join(REPO, "mcs/ops/mcs_update.py"))
    return [f"{py} {updater} status",
            "install.sh の失敗原因（空き容量不足を含む）を解消したことを担当者が確認する",
            installer,
            f"{py} {setup} services",
            f"{py} {updater} reinstall-done",
            f"{py} {setup} check"]


def _recover_first() -> int:
    """An open journal belongs to recovery; say the requested change did not run."""
    print("中断した更新の記録があるため、要求した更新・巻戻しは行わず、中断した更新の復旧を先に行います。")
    return recover_interrupted()


def apply(tag: str | None, sha: str | None, command_id: str | None,
          base_sha: str | None = None, reinstall: bool = False,
          install_args: tuple = (), *, candidate_sha: str | None = None,
          confirm_human: bool = False, reason: str | None = None) -> int:
    rc = _apply_validate_args(tag, sha, command_id, reinstall, install_args,
                              candidate_sha=candidate_sha, base_sha=base_sha,
                              confirm_human=confirm_human, reason=reason)
    if rc is not None:
        return rc
    return _call_legacy(_apply_pipeline, tag, sha, command_id, base_sha, reinstall, install_args,
                        candidate_sha=candidate_sha, confirm_human=confirm_human, reason=reason)


def _apply_pre_lock_checks(tag, sha, command_id, base_sha, reinstall,
                           install_args, *, candidate_sha, confirm_human,
                           reason):
    """Non-borrowed entry's pre-lock validation: argument re-check, candidate
    resolution, runtime/config gates, journal health, install-options pin.
    Returns the resolved context dict, or an int return code to stop the apply."""
    rc = _apply_validate_args(tag, sha, command_id, reinstall, install_args,
                              candidate_sha=candidate_sha, base_sha=base_sha,
                              confirm_human=confirm_human, reason=reason)
    if rc is not None:
        return rc
    candidate = candidate_sha is not None
    target_ref = candidate_sha if candidate else f"refs/tags/{tag}"
    if candidate:
        try:
            _candidate_commit(candidate_sha)
        except UpdateError:
            print("未公開候補はローカルに存在するコミットだけを指定してください（変更はありません）")
            return 2
        tag = "candidate:" + candidate_sha
        sha = candidate_sha
    cfg = mcs_util.load_config()
    expected_runtime = os.environ.get('MCS_UPDATE_RUNTIME_EXPECTED')
    if expected_runtime is not None and (
            expected_runtime != 'standalone' or cfg.get('runtime_mode') != expected_runtime):
        print('確認後に実行モードが変わったか確認できないため、更新を開始しません。mcs update で確認し直してください。')
        return 2
    runtime_errors = _apply_runtime_gate_errors(cfg, reinstall, install_args)
    if runtime_errors:
        # Even acquiring update.lock or writing local_checks is a mutation.
        # Keep an existing interrupted journal untouched for safe recovery.
        print("更新を開始できません。実行環境の問題を解消してください（変更はありません）: " + "; ".join(runtime_errors))
        return 1
    state = journal_store.load_state(STATE_PATH)
    if state.get("_corrupt"):
        print("更新履歴を読み取れないため停止しました。update_state.jsonを削除せず、管理者に確認してください")
        return 2
    if state.get("applying") or state.get("stages"):
        return _recover_first()
    options_base = None
    try:
        options_base, current_options = _install_options_snapshot()
        encoded_expected = os.environ.get("MCS_UPDATE_OPTIONS_EXPECTED")
        if encoded_expected is not None:
            expected_options = json.loads(encoded_expected)
            if (expected_options is not None and not install_options_contract.valid(expected_options)) \
                    or current_options != (sorted(set(expected_options)) if expected_options is not None else None):
                raise ValueError("install_options_changed")
    except (OSError, ValueError, TypeError, RecursionError):
        if reinstall or os.environ.get("MCS_UPDATE_OPTIONS_EXPECTED") is not None:
            print("導入設定が変更されたか確認できないため更新を開始しません。設定を確認してください。")
            return 1
    return {"candidate": candidate, "target_ref": target_ref, "tag": tag,
            "sha": sha, "cfg": cfg, "expected_runtime": expected_runtime,
            "options_base": options_base, "state": state}


def _apply_pipeline(tag: str | None, sha: str | None, command_id: str | None,
          base_sha: str | None = None, reinstall: bool = False,
          install_args: tuple = (), *, candidate_sha: str | None = None,
          confirm_human: bool = False, reason: str | None = None, _release_cap=None) -> int:
    """The staged apply pipeline (④).

    Lock discipline: update.lock is acquired BEFORE the first journal
    write and held for the whole pipeline, so every mutation of
    update_state.json is serialized and 'journal exists + lock free'
    reliably means the writer died. run.lock is taken second (after
    the long pre-checks) — run.lock holders (drainer ticks) never
    block on update.lock, so no lock-order inversion exists. A verified
    release entry instead borrows its already-held gate/update/run locks."""
    borrowed = None
    options_base = None
    lifetime = ExitStack()
    if settings_migration_receipt.pending(DATA):
        print('導入設定の移行結果を確認できません。保留記録と設定を保持し、担当者に確認してください。')
        return 2
    if _release_cap is not None:
        import release_apply_owner
        borrowed = release_apply_owner._claim_effect_entry(_release_cap,
            arguments=(tag, sha, command_id, base_sha, reinstall, install_args, candidate_sha, confirm_human, reason),
            runtime_home=HOME, repository=REPO, journal_path=STATE_PATH)
    try:
        if borrowed is not None:
            lifetime.enter_context(_release_git_scope())
            lifetime.enter_context(owned_process.lifetime_fds(borrowed.locks))
        if borrowed is None:
            prepared = _apply_pre_lock_checks(
                tag, sha, command_id, base_sha, reinstall, install_args,
                candidate_sha=candidate_sha, confirm_human=confirm_human,
                reason=reason)
            if isinstance(prepared, int):
                return prepared
            candidate = prepared["candidate"]
            target_ref = prepared["target_ref"]
            tag = prepared["tag"]
            sha = prepared["sha"]
            cfg = prepared["cfg"]
            expected_runtime = prepared["expected_runtime"]
            options_base = prepared["options_base"]
            state = prepared["state"]

        else:
            deadline = borrowed.prequiesce_deadline
            _bounded_timeout(None, deadline)
            release_apply_owner._effect_artifact(borrowed)
            cfg = mcs_util.load_config()
            state = journal_store.load_state(STATE_PATH)
            if cfg != borrowed.configuration or state != borrowed.journal:
                raise release_apply_owner.ReleaseApplyError('EFFECT_HOLD')
            _bounded_timeout(None, deadline)
            state = copy.deepcopy(state)
            candidate = False
            target_ref = sha = borrowed.reference['target_commit']
            base_sha = borrowed.spent['preconditions']['current_commit']
            tag = 'release:' + str(borrowed.reference['target_code_seq'])
        run_fd = borrowed.locks[2] if borrowed is not None else None
        upd_fd = borrowed.locks[1] if borrowed is not None else None
        before_args = {} if borrowed is None else {'deadline': borrowed.prequiesce_deadline}
        quiesced = False
        rollback_failed = False
        consent_hold = False
        delegated = False
        hold_mode = None
        # An interrupt (KeyboardInterrupt, SystemExit) is no settled outcome: the unfinished
        # journal keeps its update marker for recover_interrupted instead of the finally's cleanup.
        interrupted = False
        terminal = False   # the journal's terminal save happened (bail or success)

        # This attempt's home-care copy. It becomes a real generation once the
        # tree may change; an attempt that stops before that discards it.
        homecare_copy = None
        tree_may_change = False

        def bail(reason: str) -> int:
            nonlocal interrupted
            try:
                return _bail(reason)
            except BaseException as error:
                if not isinstance(error, Exception):
                    interrupted = True
                    if quiesced and not terminal:
                        _hold_after_interrupt(error)
                raise

        def _bail(reason: str) -> int:
            nonlocal rollback_failed, consent_hold, state, terminal
            stopped = False                # set only once a rollback quiesce returned
            stages = [s.get("stage") for s in state.get("stages", [])]
            unreachable = (any(reason == code or reason.startswith(code + ":") or reason.startswith(code + " ")
                               for code in _NETWORK_BAIL)
                           and set(stages) <= _PRE_CHANGE_STAGES)
            transient = reason.split(":")[0] in _TRANSIENT_BAIL or unreachable
            merged = "merge" in stages or "post_merge" in stages
            if merged and state.get("applying"):
                # A recovery hold can return before the final failure bookkeeping.
                # Preserve the apply error without consuming its command receipt.
                try:
                    failed_state = journal_store.load_state(STATE_PATH)
                    if failed_state.get("_corrupt"):
                        raise UpdateError("failure_journal_unreadable")
                    if failed_state.get("applying") is None and "done" in [
                            s.get("stage") for s in failed_state.get("stages", [])]:
                        # The child applied and announced the update; only the
                        # parent's tail failed. Recovery completes 'done'
                        # bookkeeping — never roll back a finished update.
                        rollback_failed = True
                        _report("recovery_incomplete", "after_done: " + reason[:200])
                        print("更新は適用されましたが、その後の記録処理を完了できませんでした。"
                              "mcs recover で後始末を完了してください。")
                        return 1
                    _record_attempt(failed_state, tag, "failed", reason)
                    journal_store.save_state(STATE_PATH, failed_state)
                except Exception:
                    rollback_failed = True  # A failed diagnostic write must keep the marker.
                    raise
                child = failed_state.get("applying") or {}
                if (child.get("sha"), child.get("prev_sha")) == (
                        state["applying"].get("sha"), state["applying"].get("prev_sha")):
                    # The child may have journaled more (runtime_migration,
                    # reinstall_done); roll back and save from its record.
                    state = failed_state
                # the tree is already on the new code — a plain abort would
                # leave the system running NEW code while claiming nothing
                # happened; fall back to the surgical rollback path
                entry = state["applying"]
                if (borrowed is None and entry.get("provider_settings_migration_required") is True
                        and entry.get("provider_settings_migration_started") is not None):
                    rollback_failed = True
                    return _provider_migration_recovery_hold(expected_mode=hold_mode or "")
                ran = failed_state.get("applying") or {}
                try:
                    if entry.get("schema_bump") and _adopted_marker():
                        # before any journal rewrite, like rollback()
                        raise UpdateError("restore_marker_adopted")
                    _provider_rollback_preflight(entry.get("prev_sha"))
                    _check_runtime_restore(entry)
                    # only install.sh changes the venv's SDK pins
                    sdk_error = (_standalone_sdk_rollback_error(entry, cfg)
                                 if ran.get("reinstall_started") or ran.get("reinstall_done") else None)
                    if sdk_error:
                        raise UpdateError(sdk_error)
                except UpdateError as e:
                    rollback_failed = True

                    def tell_held() -> None:
                        # The hold lasts until a recovery pass; never leave it silent.
                        # Fixed text only: the child's output stays in the report.
                        print("更新後の処理に失敗し、元の版へ自動で戻せないため保留しました。"
                              "mcs_update.py status と recovery_report.json を確認し、管理者に連絡してください。")
                        _enqueue_notice(f"[MCS] 更新 {tag or ''} を元の版へ戻せないため保留しました（要手動対応）",
                                        use_run_lock=run_fd is None, notice_code="rollback_failed", tag=tag)
                    recovery_action = None
                    if isinstance(e, ProviderRollbackUnverified):
                        forward = False
                        if str(e).startswith("provider_rollback_target_unverified") \
                                and _completed_reinstall_forward_safe(failed_state):
                            try:
                                _provider_rollback_preflight(_PROVIDER_SETTINGS_ONLY)
                            except UpdateError:
                                forward = False
                            else:
                                forward = True
                        if forward:
                            # A completed reinstall leaves the current tree and runtime
                            # internally consistent even when the old provider-settings
                            # reader makes rollback impossible. Resume that version and
                            # let the existing forward recovery finish its journal.
                            try:
                                problems = restart_agents()
                            except Exception as restart_error:
                                problems = [type(restart_error).__name__]
                            if not problems:
                                _report("provider_rollback_blocked", str(e), writers_stopped=False,
                                        apply_failure=reason,
                                        recovery_action="forward_recovery_after_completed_reinstall")
                                print("元の版へ戻せませんが、再導入済みの現在版を再開しました。"
                                      "mcs_update.py recover で更新の後処理を確認してください。")
                                _enqueue_notice(f"[MCS] 更新 {tag or ''} を元の版へ戻せないため、現在版で復旧を続けます",
                                                use_run_lock=run_fd is None, notice_code="rollback_failed", tag=tag)
                                return 1
                        elif ran.get("reinstall_started") and not ran.get("reinstall_done"):
                            recovery_action = ("runtime_migration_interrupted_manual_recovery"
                                               if ran.get("runtime_migration") else
                                               "reinstall_incomplete_manual_completion")
                    try:
                        marker = _ensure_recovery_marker()
                        if hold_mode is None:
                            raise UpdateError("runtime_mode_unverifiable")
                        with _pin_recovery_marker(marker):
                            _quiesce_for_mode(hold_mode)
                            if _ensure_recovery_marker() != marker:
                                raise UpdateError("update_marker_changed")
                    except Exception as stop_error:
                        _report("runtime_restore_blocked", str(e) + "; stop_unverified: "
                                + type(stop_error).__name__, writers_stopped=False,
                                apply_failure=reason)
                        tell_held()
                        return 1           # retain journal; stopping was not proven
                    recovery_extra = {}
                    if recovery_action:
                        steps = (_runtime_migration_interrupted_steps(ran, cfg)
                                 if recovery_action == "runtime_migration_interrupted_manual_recovery"
                                 else _reinstall_manual_completion_steps(ran))
                        recovery_extra = {"recovery_action": recovery_action,
                                          "recovery_steps": steps}
                    _report("runtime_restore_blocked", str(e), writers_stopped=True,
                            apply_failure=reason, **recovery_extra)
                    tell_held()
                    return 1               # retain the original journal and marker
                try:
                    # The post-merge child may have restarted writers before failing.
                    quiesce()
                    stopped = True
                    if entry.get("schema_bump") and entry.get("backup_path"):
                        # journal rollback-shaped BEFORE the reset, like
                        # rollback(): a failed/interrupted DB restore must
                        # classify as head == target on the next recover pass
                        # and retry _restore_db — an apply-shaped record would
                        # read head == prev and 'finish' on the newer schema.
                        # A failed quiesce changed nothing, so it keeps the
                        # apply-shaped record (forward recovery, no freeze).
                        state["applying"] = _rollback_applying(
                            entry, entry.get("sha"),
                            command_id or entry.get("command_id"))
                        try:
                            journal(state, "rollback")
                        except BaseException:
                            state["applying"] = entry   # nothing reset: never record a frozen restore
                            raise
                    schema_hold = bool(entry.get("schema_bump") and entry.get("backup_path"))
                    if schema_hold:
                        consent_hold = True
                    _freeze_schema_rollback(state, entry)
                    expected_rollback = dict(state["applying"])
                    _rollback_tree(entry, lambda report: _consent_hold(
                        _fresh_rollback_state(expected_rollback)[0],
                        RestoreConsentPending(report), entry["backup_path"]),
                        **({"expected_rollback": expected_rollback} if schema_hold else {}))
                    if schema_hold:
                        state, _current = _fresh_rollback_state(expected_rollback)
                    consent_hold = False
                    state.pop("restore_consent", None)
                    reason += " (rolled back)"
                except RestoreConsentPending as e:
                    # the post-merge child may already have restarted the
                    # drainers (and removed the marker) — hold exactly like
                    # rollback(): writers stopped, marker kept until consent
                    # record the hold FIRST: a failing quiesce must never
                    # lose the consent record or let finally drop the marker
                    consent_hold = True
                    try:
                        state, _current = _fresh_rollback_state(expected_rollback)
                    except UpdateError as err:
                        _report("restore_consent_blocked", str(err))
                        return 2
                    rc = _hold_rollback_for_consent(
                        state, e, tag, command_id, reason)
                    try:
                        quiesce()
                    except Exception as qe:
                        # keep the consent report intact — the hold (and its
                        # awaiting-consent freeze) already stands; log only
                        print("復元の承認待ちは維持していますが、処理の一時停止に失敗しました。詳細:",
                              f"{type(qe).__name__}: {qe}"[:200])
                    return rc
                except Exception as e:
                    if consent_hold or _restore_hold_active():
                        consent_hold = True
                        _report("restore_consent_blocked", str(e))
                        try:
                            state, current = _fresh_rollback_state(state["applying"])
                            if not current.get("restore_incomplete"):
                                return 2
                            reason += f" (rollback failed: {e} — escalate)"
                            if command_id:
                                _record_executed(state, command_id, "failed", reason)
                            _record_attempt(state, tag, "failed", reason)
                            journal_store.save_state(STATE_PATH, state)
                        except Exception:
                            return 2
                        return 1
                    rollback_failed = True
                    reason += f" (rollback failed: {e} — escalate)"
                    if state["applying"].get("rollback"):
                        # the tree may be on the old code while the DB keeps the
                        # newer schema: recovery keeps writers stopped until the
                        # restore completes (no consent report exists to hold on)
                        state["applying"]["restore_incomplete"] = True
            stages_before_abort = list(state.get("stages") or [])
            if not rollback_failed:
                # keep remnants when the rollback itself failed — recovery
                # must still be able to see and escalate the wedged state
                state["applying"] = None
            if quiesced and not rollback_failed:
                # The update is unfinished until the drainers are restarted: save the journal with
                # its stages first, so an interrupt during the restart keeps the marker and
                # recovery (finish_pre_merge) restarts them, as it does after a failed restart.
                # A non-transient abort consumes its command in that same save, so the approval
                # never becomes a candidate again once applying is cleared.
                state["stages"] = [row for row in stages_before_abort if row.get("stage") != "done"]
                if command_id and not transient:
                    _record_executed(state, command_id, "failed", reason)
                journal_store.save_state(STATE_PATH, state)
            problems = restart_agents() if quiesced and not rollback_failed else []
            if problems:
                reason += " restart:" + ",".join(problems)
            if not rollback_failed:
                # a failed restart keeps the stages: recovery then restarts
                # the drainers instead of seeing a finished journal
                state["stages"] = state["stages"] if problems else []
            if transient and not rollback_failed:
                # never attempted: clean journal, leave the receipt
                # pending, no attempt record, no notification — the next
                # check retries
                state["stages"] = []
                journal_store.save_state(STATE_PATH, state)
                terminal = True
                print("origin に接続できないため、この更新は開始していません。承認は保留のまま、次の確認で再試行します。"
                      if unreachable else
                      "実行ロックを取得できないため、この更新は開始していません。承認は保留のまま、次の確認で再試行します。")
                return 2
            if command_id:
                _record_executed(state, command_id, "failed", reason)
            _record_attempt(state, tag, "failed", reason)
            journal_store.save_state(STATE_PATH, state)
            terminal = not rollback_failed   # a failed rollback keeps its applying record
            if rollback_failed and state["applying"].get("restore_incomplete"):
                # same report-only freeze as recover_interrupted's escalate: an
                # outbox notice would write the newer-schema DB under the old
                # code and join the later restore's loss report
                _report("escalate", reason, writers_stopped=stopped)
                return 1
            if quiesced and not rollback_failed:
                _remove_marker()
            text = f"[MCS] 更新 {tag or ''} を中止しました: {reason}"
            notice_id = uuid.uuid4().hex
            if not _enqueue_notice(text, use_run_lock=run_fd is None,
                                   notice_code="aborted", tag=tag, notice_id=notice_id) and run_fd is None:
                # A tick held run.lock and the receipt is already consumed:
                # keep the notice for the next daily check to send.
                state["pending_notices"] = [*(state.get("pending_notices") or []),
                                            {"text": text, "notice_code": "aborted", "tag": tag,
                                             "notice_id": notice_id}][-10:]
                journal_store.save_state(STATE_PATH, state)
            return 1

        try:
            # update.lock BEFORE the first journal write (F6/H2): from now
            # on a free lock proves no updater is alive, and every state
            # write below is serialized.
            if borrowed is None:
                upd_fd = acquire_update_lock()
                if upd_fd is None:
                    print("別の導入または更新が進行中です。完了後に状況を確認してください。この更新は開始していません。")
                    return 2                    # this apply was not started
                state = journal_store.load_state(STATE_PATH)            # fresh view under the lock
                if _release_legacy_hold(state):
                    return 2
                if state.get("_corrupt"):
                    return 2
                if state.get("applying") or state.get("stages"):
                    os.close(upd_fd)
                    upd_fd = None
                    # the journal is ANOTHER run's: whatever recover raises must
                    # propagate (as in rollback()), never reach bail() below,
                    # which would treat that journal as this apply's own and
                    # _rollback_tree it unlocked, then overwrite it
                    delegated = True
                    return _recover_first()
                if _restore_hold_active():
                    # Same restore gate as plan and recover: writes now would join its loss report.
                    print("DBの復元が承認待ちまたは未完了のため、更新を開始しません（変更はありません）。"
                          "復元を完了してから再実行してください。")
                    return 2

            journal(state, "local_checks")
            errors = precheck_local(cfg, **before_args)
            if errors:
                return bail("precheck_local: " + ",".join(errors))
            try:
                hold_mode = mcs_runtime.mode(cfg)
            except (ValueError, TypeError, AttributeError):
                return bail("runtime_mode_unverifiable")

            if borrowed is not None:
                journal(state, 'release_verify')
                release_apply_owner._import_started_artifact(borrowed)
            elif candidate:
                journal(state, "candidate_verify")
                _candidate_commit(candidate_sha)
                if _head_sha() != base_sha:
                    return bail("base_sha_mismatch: 承認時点と HEAD が異なる — 要再レビュー")
            else:
                journal(state, "remote_verify")
                try:
                    remote = update_discovery.remote_tag_sha(tag, checkout=REPO, environment=os.environ)
                except update_discovery.DiscoveryError as exc:
                    raise UpdateError(str(exc)) from exc
                if remote is None:
                    return bail("tag_not_on_origin: origin にこの版がありません — 要再レビュー")
                if sha is None:
                    sha = remote                # manual `apply --tag` convenience
                if remote != sha:
                    return bail("tag_moved: remote sha changed — 要再レビュー")

                journal(state, "fetch")
                _git(["fetch", "--tags", "origin"], timeout=T_FETCH)
                local_sha = _git_out(
                    ["rev-parse", target_ref + "^{commit}"]).strip()
                if local_sha != sha:
                    return bail("local_tag_sha_mismatch")

            journal(state, "tag_checks")
            if borrowed is None:
                gate_problem, bump = _apply_tag_gate(candidate_sha if candidate else tag,
                                                      cfg, command_id, reinstall)
                if gate_problem:
                    return bail(gate_problem)

            else:
                standalone = mcs_runtime.standalone(cfg)
                errors, _ = _precheck_target_tree(target_ref, standalone, **before_args,
                    installed_schema=borrowed.spent['preconditions']['installed_schema'],
                    expected_target_schema=borrowed.reference['target_schema'])
                errors.extend(_precheck_target_runtime_files(target_ref, standalone, **before_args))
                bump = [error for error in errors if error.startswith('schema_bump:')]
                errors = [error for error in errors if not error.startswith('schema_bump:')]
                if errors:
                    return bail('tag_checks: ' + ','.join(errors))
                # The live factory binds actual TTY change consent to this exact Core, including its schema.

            if borrowed is not None and _release_migration_probe(borrowed.prequiesce_deadline) != 'none':
                return bail('settings_migration_requires_manual_update')

            # Both refusals run before the backup and the settings migration so
            # their "nothing changed" text holds; an already-applied target exits below.
            if borrowed is None and _head_sha() != sha:
                try:
                    bridge_needed = _provider_migration_needed()
                except (OSError, ValueError, TypeError, KeyError, RecursionError, ImportError):
                    return bail("provider_settings_unverified")
                # Check the migration source before stopping writers, using the
                # same evidence required of the post-merge child.
                if bridge_needed and not _provider_bridge_verified(_head_sha(), sha):
                    return bail("provider_update_bridge_required: 現在の版から設定を移行できることを確認できません。"
                                "docs/guides/UPGRADE_AGENT.md で移行元の版を確認してください（変更はありません）")
                # The same guard refuses any untracked file in the source trees
                # (ignored ones such as .DS_Store included); name it while nothing changed.
                extras = _split_source_extras()
                if extras:
                    return bail("source_untracked_files: " + ",".join(extras)[:160]
                                + " — 追跡外のファイルを移動してから再実行してください（変更はありません）")

            journal(state, "backup")
            import local_backup
            try:
                bpath = local_backup.preupdate_backup(LEDGER, **before_args)
            except local_backup.MaintenanceError as e:
                return bail(str(e))
            # Restoring the home-care records stays manual. After a rollback the
            # older code refuses a database the new version migrated; this is its
            # copy, with its own room check. A re-run that will exit as already
            # applied makes none, so it neither needs that room nor rotates the
            # copies that still predate the real update.
            if _head_sha(**before_args) != sha and not (
                    command_id and state.get("executed", {}).get(command_id)):
                try:
                    homecare_copy = local_backup.preupdate_homecare_backup(**before_args)
                except local_backup.MaintenanceError as e:
                    return bail(f"homecare_{e}")
            snap = _read_manifest_snapshot(**before_args)
            state["baseline_check"] = _baseline_check(cfg, **before_args)
            journal_store.save_state(STATE_PATH, state)

            journal(state, "lock")
            if borrowed is None:
                run_fd = _acquire_run_lock_wait()
                if run_fd is None:
                    return bail("run_lock_timeout")
            # re-verify inside the locks (TOCTOU on state + tree, S11/S20)
            if not _tree_clean(**before_args):
                return bail("tree_dirty_after_lock")
            if base_sha and _head_sha(**before_args) != base_sha:
                return bail("base_sha_mismatch: 承認時点と HEAD が異なる"
                            " — 要再レビュー")
            if borrowed is None:
                # Existing command drainers hold run.lock while writing config.
                if expected_runtime is not None and mcs_util.load_config().get('runtime_mode') != expected_runtime:
                    return bail('runtime_mode_changed')
                # The old watchdog treats this applying-free journal as pre-merge.
                receipt = None
                def before_settings_publication():
                    nonlocal receipt
                    _, legacy_digest = install_options._legacy(os.path.join(DATA, 'install_options.json'))
                    receipt = settings_migration_receipt.Receipt(DATA, options_base, legacy_digest)
                    receipt.begin()
                    receipt.check()
                    journal(state, "settings_migration")
                try:
                    migrated = update_migrations.apply(
                        mcs_util.CONF_PATH, os.path.join(DATA, "install_options.json"), options_base,
                        before_settings_publication)
                    if migrated and update_migrations.plan(
                            mcs_util.CONF_PATH, os.path.join(DATA, "install_options.json"))[0]:
                        raise ValueError('settings_migration_lost')
                    options_base, options_before_merge = _install_options_snapshot()
                    if receipt is not None:
                        receipt.finish()
                except (update_migrations.MigrationError, OSError, ValueError, TypeError, RecursionError):
                    if receipt is not None:
                        try:
                            receipt._parent()
                        except (OSError, ValueError):
                            print('導入設定の保存先が変更されたため停止しました。保留記録と設定を保持し、担当者に確認してください。')
                            return 2
                    return bail("settings_migration_unverified: 設定の移行結果を確認してください")
                finally:
                    if receipt is not None:
                        receipt.close()
            if _head_sha(**before_args) == sha:
                # idempotent: already on the target — record and exit
                if borrowed is None:
                    _verify_install_options_base({"install_options_base": options_base})
                state["stages"] = []
                if command_id:
                    _record_executed(state, command_id, "already_applied")
                journal_store.save_state(STATE_PATH, state)
                return 0
            if command_id and state.get("executed", {}).get(command_id):
                state["stages"] = []
                journal_store.save_state(STATE_PATH, state)
                return 0

            try:
                provider_migration_needed = _provider_migration_needed()  # re-read under run.lock
            except (OSError, ValueError, TypeError, KeyError, RecursionError, ImportError):
                return bail("provider_settings_unverified")
            state["applying"] = {
                "tag": tag, "sha": sha, "prev_sha": _head_sha(**before_args),
                "plugin_changed": _plugin_changed(target_ref if borrowed is not None else candidate_sha if candidate else tag, cfg, **before_args),
                "schema_bump": bool(bump),
                "reinstall": reinstall, "install_args": list(install_args),
                **({"install_options_base": options_base} if borrowed is None else {}),
                "backup_path": bpath, "manifest_snapshot": snap,
                "command_id": command_id, "at": time.time()}
            if provider_migration_needed:
                state["applying"]["provider_settings_migration_required"] = True
            if borrowed is not None:
                state['applying'].update(target_kind='release', release_ref=copy.deepcopy(borrowed.reference))
            elif candidate:
                state["applying"].update(target_kind="local_candidate",
                                         human_confirmed=True, reason=reason)
            journal(state, "applying")

            if borrowed is not None:
                _bounded_timeout(None, borrowed.prequiesce_deadline)
            journal(state, "quiesce")
            if borrowed is not None:
                _bounded_timeout(None, borrowed.prequiesce_deadline)
            # mark BEFORE quiesce: a partial quiesce (one drainer stopped,
            # then a stop failure) must still trigger restart in bail —
            # restart_agents() is idempotent
            quiesced = True
            quiesce()

            if borrowed is not None:
                release_apply_owner._check_git_metadata(REPO, deadline=time.monotonic() + 10)
            journal(state, "merge")
            tree_may_change = True
            r = _git(["merge", "--ff-only", target_ref],
                     timeout=T_MERGE)
            if r.returncode != 0:
                raise UpdateError("merge_failed: " + r.stderr.strip()[:200])
            if _head_sha() != sha or not _tree_clean():
                raise UpdateError("merge_verify_failed")

            # post-merge under NEW code; parent keeps both locks held.
            if borrowed is None:
                _plan_runtime_migration(state, run_fd)
            else:
                release_apply_owner._verify_merged_source(borrowed)
            journal(state, "post_merge")
            if borrowed is None:
                token = _POST_MERGE_UPDATE_FD.set(upd_fd)
                try:
                    _run_post_merge(sha, run_lock_fd=run_fd)
                finally:
                    _POST_MERGE_UPDATE_FD.reset(token)
                if provider_migration_needed:
                    if _provider_migration_needed():
                        raise UpdateError("provider_settings_migration_unverified")
                    # The v2 base includes the retired rollback file. The v3
                    # snapshot validates the new authority and the same selection.
                    if _install_options_snapshot()[1] != options_before_merge:
                        raise UpdateError("install_options_unverified")
                else:
                    _verify_install_options_base({"install_options_base": options_base})
            else:
                _run_post_merge(sha, run_lock_fd=run_fd, _release_entry=borrowed)

            state = _apply_record_success(tag, command_id)
            terminal = True
            if homecare_copy is not None:
                local_backup.rotate_homecare_preupdate()
            quiesced = False
            # gateway restart is fire-and-forget AFTER applied is durable —
            # a synchronous restart would deadlock when this updater is a
            # gateway descendant (S12)
            applied_entry = state.get("applied") or [{}]
            restart_services(cfg, applied_entry[-1].get("plugin_changed"))
            return 0
        except Exception as e:
            if delegated:
                raise
            if borrowed is not None and isinstance(e, release_apply_owner.ReleaseApplyError):
                return bail(e.code)
            if isinstance(e, UpdateError):
                return bail(str(e))
            return bail(f"unexpected:{type(e).__name__}")
        except BaseException as error:
            interrupted = True
            if quiesced and not terminal:
                _hold_after_interrupt(error)
            raise
        finally:
            if homecare_copy is not None and not tree_may_change:
                import local_backup
                local_backup.discard_homecare_preupdate(homecare_copy)
            if quiesced and not consent_hold and not rollback_failed and (not interrupted or terminal):
                _remove_marker()
            if borrowed is None:
                for fd in (run_fd, upd_fd):
                    if fd is not None:
                        os.close(fd)

    finally:
        try:
            lifetime.close()
        finally:
            if borrowed is not None:
                release_apply_owner._finish_effect_entry(borrowed)


@_legacy_entry
def rollback(command_id: str | None = None) -> int:
    """Restore the latest applied entry's prev_sha (⑤).

    Journaled exactly like apply(): a crash after quiesce must still be
    recoverable, so a rollback-shaped `applying` record is written
    before anything is stopped."""
    state = journal_store.load_state(STATE_PATH)
    if state.get("_corrupt"):
        print("更新履歴を読み取れないため停止しました。update_state.jsonを削除せず、管理者に確認してください")
        return 2
    # an interrupted apply/rollback journal belongs to recovery — rolling
    # back the last APPLIED entry would overwrite it (same rule as apply)
    if state.get("applying") or state.get("stages"):
        return _recover_first()
    upd_fd = acquire_update_lock()
    if upd_fd is None:
        print("別の更新処理が動いています。完了するまで待ってから再実行してください")
        return 2
    run_fd = None
    quiesced = False
    consent_hold = False
    interrupted = False   # as in apply(): an interrupted rollback journal keeps its marker
    journal_open = False  # the rollback journal is written and its terminal save not yet done
    try:
        state = journal_store.load_state(STATE_PATH)            # fresh view under the lock
        if _release_legacy_hold(state):
            return 2
        if state.get("_corrupt"):
            return 2
        if state.get("applying") or state.get("stages"):
            os.close(upd_fd)
            upd_fd = None
            return _recover_first()
        applied = state.get("applied") or []
        entry = applied[-1] if applied else None
        if not entry or not entry.get("prev_sha"):
            if command_id:
                _record_executed(state, command_id, "nothing_to_rollback")
                journal_store.save_state(STATE_PATH, state)
            print("元に戻す更新はありません（nothing_to_rollback）")
            return 0
        run_fd = _acquire_run_lock_wait()
        if run_fd is None:
            print("実行ロックを取得できないため、巻戻しは開始していません。承認は保留のまま、次の確認で再試行します。")
            return 2                    # transient — receipt stays
        prev = entry["prev_sha"]
        try:
            if not _tree_clean():
                raise UpdateError("tree_dirty_before_rollback")
            _provider_rollback_preflight(prev)
            # an unusable backup aborts before the journal: nothing runs
            err = (_rollback_backup_error(entry) or _rollback_layout_error(entry)
                   or _standalone_sdk_rollback_error(entry, mcs_util.load_config()))
            if err:
                raise UpdateError(err)
            try:
                _check_runtime_restore(entry)
            except UpdateError as e:
                # The receipt stays so the rollback can run once the checkout is
                # fixed; the approver hears about the hold once per condition (IA-090).
                key = _alert_key({"applying": {"rollback_of": entry.get("sha"), "command_id": command_id}},
                                 "runtime_restore_blocked")
                notify, notified_at = _alert_due("runtime_restore_blocked", key, time.time())
                _report("runtime_restore_blocked", str(e), alert_key=key, notified_at=notified_at)
                print("Hermes のソースが更新記録と一致しないため、変更せず停止しました。詳細:", e)
                if notify and not _enqueue_notice(
                        "[MCS] 元の版へ戻す操作を保留しました（要手動対応）: Hermes のソースが更新記録と一致しません。"
                        "承認は保留のままです。mcs_update.py status を確認してください",
                        notice_code="rollback_failed"):
                    _report("runtime_restore_blocked", str(e), alert_key=key)   # retry the notice next pass
                return 1
            foreign = _local_changes_outside(entry.get("sha"), prev)
            if foreign:
                raise UpdateError("local changes outside update: "
                                  + ",".join(foreign)[:160])
            # crash-visible journal BEFORE quiesce (H4): recover can
            # converge the tree toward prev even if we die mid-reset
            state["applying"] = _rollback_applying(
                entry, _head_sha(), command_id)
            journal(state, "rollback")
            journal_open = True
            quiesced = True
            quiesce()
            schema_hold = bool(entry.get("schema_bump") and entry.get("backup_path"))
            if schema_hold:
                consent_hold = True
            rb_error = None
            try:
                _freeze_schema_rollback(state, entry)
                expected_rollback = dict(state["applying"])
                _rollback_tree(entry, lambda report: _consent_hold(
                    _fresh_rollback_state(expected_rollback)[0],
                    RestoreConsentPending(report), entry["backup_path"]),
                    **({"expected_rollback": expected_rollback} if schema_hold else {}))
                if schema_hold:
                    state, _current = _fresh_rollback_state(expected_rollback)
                _provider_rollback_preflight(_PROVIDER_SETTINGS_ONLY)
                consent_hold = False
            except RestoreConsentPending as e:
                # HOLD, don't unwind: drainers stay stopped, senders
                # stay denied (awaiting_consent marker + update marker),
                # the rollback receipt stays pending, and every later
                # check/watchdog pass re-evaluates the same report until
                # a bound ops.restore_approve receipt lands.
                try:
                    state, _current = _fresh_rollback_state(expected_rollback)
                except UpdateError as err:
                    _report("restore_consent_blocked", str(err))
                    return 2
                rid = _consent_hold(state, e, entry.get("backup_path"))
                print("復元は承認待ちです。restore_report.jsonで影響を確認してください。確認番号:", rid)
                print(restore_evidence.RESTORE_LOSS_NOTICE)
                consent_hold = True
                return 2
            except ProviderRollbackUnverified as e:
                # The preflight can change after quiesce. Keep the durable
                # rollback journal and marker; never restart against an
                # unverified settings generation.
                consent_hold = True
                _report("provider_rollback_blocked", str(e))
                return 2
            except Exception as e:
                try:
                    _provider_rollback_preflight(_PROVIDER_SETTINGS_ONLY)
                except ProviderRollbackUnverified as error:
                    consent_hold = True
                    _report("provider_rollback_blocked", str(error))
                    return 2
                if consent_hold or _restore_hold_active():
                    consent_hold = True
                    _report("restore_consent_blocked", str(e))
                    return 2
                # not just UpdateError — any failure here must still
                # reach restart_agents() below (drainers are quiesced)
                rb_error = e
            # restart ALWAYS runs after quiesce — a failed rollback
            # must never leave drainers down (H4)
            problems = restart_agents()
            _remove_marker()
            quiesced = False
            if rb_error or problems:
                raise UpdateError(
                    "rollback_failed: "
                    + ",".join(filter(None,
                                      [str(rb_error) if rb_error else None,
                                       ",".join(problems)])))
            state = journal_store.load_state(STATE_PATH)
            state["applied"] = applied[:-1]
            state["applying"] = None
            state["stages"] = []
            state.pop("restore_consent", None)
            state.setdefault("attempts", {})[
                entry.get("tag") or "?"] = {
                "result": "rolled_back", "at": time.time()}
            if command_id:
                _record_executed(state, command_id, "rolled_back")
            journal_store.save_state(STATE_PATH, state)
            journal_open = False
            # gateway restart AFTER the durable save (self-deadlock)
            restart_services(mcs_util.load_config(), entry.get("plugin_changed"))
            _enqueue_notice(f"[MCS] ロールバックしました: "
                            f"{entry.get('tag')} → {prev[:12]}", notice_code="rolled_back")
            return 0
        except Exception as e:
            if consent_hold:
                _report("restore_consent_blocked", str(e))
                return 2
            if not isinstance(e, UpdateError):
                raise
            if quiesced:
                # quiesce itself failed part-way (one drainer already
                # stopped) — restart before reporting (H4)
                problems = restart_agents()
                _remove_marker()
                quiesced = False
                if problems:
                    e = UpdateError(f"{e} restart:" + ",".join(problems))
            # consume the receipt — the attempt genuinely ran and the
            # human must see a result, not an infinite retry
            if command_id:
                _record_executed(state, command_id, "rollback_failed", str(e))
                journal_store.save_state(STATE_PATH, state)
            journal_open = False   # escalate-like contract: the applying record stays, the hold is released
            _enqueue_notice(f"[MCS] ロールバックに失敗しました: {e}",
                            use_run_lock=run_fd is None, notice_code="rollback_failed")
            print("元の版に戻せませんでした。管理者に確認してください。詳細:", e)
            return 1
    except BaseException as error:
        interrupted = not isinstance(error, Exception)
        if interrupted and journal_open:
            _hold_after_interrupt(error)
        raise
    finally:
        # a consent hold keeps BOTH markers: they are what durably holds
        # writers/senders frozen until the bound approval arrives
        if quiesced and not consent_hold and not interrupted:
            _remove_marker()
        for fd in (run_fd, upd_fd):
            if fd is not None:
                os.close(fd)

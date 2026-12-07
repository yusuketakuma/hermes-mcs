"""読取り専用の動作診断（doctor）の各範囲の確認と表示。"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Literal, TypedDict

import environment_diagnostics
import lifecycle_io
import mcs_runtime
import mcs_util
import runtime_inspection
import service_contract
import service_runtime_gate
from setup_config_snapshot import _DiagnosticConfigUnreadable
import sql_deadline


class DoctorCheck(TypedDict):
    status: Literal["healthy", "warning", "blocked", "not_checked"]
    errors: int
    warnings: int


def _doctor_check(errors: list[str], warnings: list[str]) -> DoctorCheck:
    """Discard arbitrary diagnostic text at the shared-output boundary."""
    return {"status": "blocked" if errors else "warning" if warnings else "healthy",
            "errors": len(errors), "warnings": len(warnings)}


def _doctor_v3_status(cfg: dict):
    """v3 release owner状態のread-only DTO。正本はcontrol_root配下。"""
    try:
        import release_auto_status as v3_status
        from runtime_entry import control_root
        return v3_status.status_dto_at(str(control_root()))
    except Exception:
        return {'schema_version': 'mcs.release-status-local.v1',
                'state': 'unreadable', 'phase': None, 'reason': None,
                'verified_release': None, 'pending_outbox': None,
                'consent': None, 'health': None}


_CONTEXT_REFRESH_COUNTS = ("initial_pending", "delta_pending", "history_pending",
                   "audit_pending", "failed", "complete", "invalid")
_CONTEXT_REFRESH_LANE_CODES = ("length_stop", "unsupported", "other_failure", "split", "repair")


def _bounded_read(db, read):
    """Run one read-only diagnostic step under its own 1-second SQL budget; failure is None, never zero.

    ``read`` receives that budget's ``time.monotonic()`` deadline."""
    deadline = time.monotonic() + 1
    sql_deadline.stop_at(db, deadline, steps=1000, clock=time.monotonic)
    try:
        return read(deadline)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return None
    finally:
        sql_deadline.release(db)


def _doctor_context_refresh(cfg: dict, *, probe: bool, home) -> dict:
    """患者コンテキスト作成を、明示診断時だけ読取り専用で件数確認する。

    `states` is the cheap per-state count of last stored outcomes; `counts` is the
    work-state count the refresh worker stored after its last complete pass, with
    `recorded` saying whether that value is `fresh`, `stale` (with its `age_s`),
    `missing` or `invalid`. Only without a usable stored value the per-patient
    work scan runs here, bounded: `counts` then stays None when it does not
    finish in time, and `partial` holds the counts of the patients checked before
    it stopped (with `checked` and `total`), never a total. `archived` keeps the
    counts of archived patients, which are never published, apart from `counts`."""
    from patient_context_refresh import options
    result = {"status": "not_checked", **options(cfg), "counts": None, "partial": None,
              "lanes": None, "states": None, "recorded": None, "archived": None}
    if not probe:
        return result
    result["status"] = "unknown"
    try:
        ledger = Path(home) / "data" / "ledger.db"
        if ledger.is_symlink():
            return result
        with closing(sqlite3.connect(ledger.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=1)) as db:
            from patient_context_refresh import lane_metrics
            import patient_context_status
            db.row_factory = sqlite3.Row
            states = _bounded_read(db, lambda _deadline: patient_context_status.state_counts(db))
            lanes = _bounded_read(db, lambda _deadline: lane_metrics(db)["lanes"])
            now = time.time()
            recorded = _bounded_read(db, lambda _deadline: patient_context_status.recorded_work_counts(db, now))
            raw = None
            if recorded is None or recorded["state"] not in ("fresh", "stale"):
                from patient_context_refresh import status
                raw = _bounded_read(db, lambda deadline: status(db, cfg, deadline=deadline))
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return result
    result["states"] = patient_context_status.sanitize(states)
    if recorded is not None:
        result["recorded"] = {key: recorded[key] for key in ("state", "computed_at", "age_s")}
    if recorded is not None and recorded["counts"] is not None:
        result["counts"], result["archived"] = recorded["counts"], recorded["archived"]
    scan = raw.get("scan") if isinstance(raw, dict) else None
    if isinstance(scan, dict) and type(scan.get("checked")) is int and type(scan.get("total")) is int \
            and 0 <= scan["checked"] <= scan["total"] and scan.get("complete") is (scan["checked"] == scan["total"]) \
            and all(type(raw.get(key)) is int and raw[key] >= 0 for key in _CONTEXT_REFRESH_COUNTS):
        counts = {key: raw[key] for key in _CONTEXT_REFRESH_COUNTS}
        if scan["complete"]:
            result["counts"] = counts
            archived = raw.get("archived")
            if isinstance(archived, dict) and all(type(archived.get(key)) is int and archived[key] >= 0
                                                  for key in ("patients", *_CONTEXT_REFRESH_COUNTS)):
                result["archived"] = {key: archived[key] for key in ("patients", *_CONTEXT_REFRESH_COUNTS)}
        elif scan["checked"]:  # nothing checked is no reading, never zero counts
            result["partial"] = {"checked": scan["checked"], "total": scan["total"], "counts": counts}
    # fixed lane codes and counts only; a malformed block stays unknown, not zero
    result["lanes"] = {lane: {code: lanes[lane][code] for code in _CONTEXT_REFRESH_LANE_CODES}
                       for lane in "ABC"} if isinstance(lanes, dict) and all(
        isinstance(lanes.get(lane), dict) and all(
            type(lanes[lane].get(code)) is int and lanes[lane][code] >= 0
            for code in _CONTEXT_REFRESH_LANE_CODES) for lane in "ABC") else None
    # a problem already seen in the checked part of a stopped scan is still a problem
    scanned = result["counts"] or (result["partial"] or {}).get("counts")
    problem = bool(scanned and (scanned["failed"] or scanned["invalid"])) or bool(
        result["states"] and patient_context_status.has_problem(result["states"]))
    # healthy needs both readings: a missing, partial or stale work-queue count is unknown, never fine
    stale = (result["recorded"] or {}).get("state") == "stale"
    result["status"] = ("warning" if problem else "unknown" if None in (result["states"], result["counts"]) or stale
                        else "healthy")
    return result


def _context_refresh_lines(result: dict) -> list[str]:
    """Doctor display of patient context counts; an unobtained count is said so, never shown as 0."""
    if result["status"] == "not_checked":
        return []
    lines = []
    counts, partial, states = result["counts"], result.get("partial"), result["states"]
    recorded, archived = result.get("recorded") or {}, result.get("archived")
    names = ("初回未生成", "差分待ち", "過去走査待ち", "根拠点検待ち", "失敗", "完了", "読めない記録")

    def joined(values):
        return "、".join(f"{name}{values[key]}件" for key, name in zip(_CONTEXT_REFRESH_COUNTS, names))

    if counts is not None and recorded.get("state") in ("fresh", "stale"):
        minutes = recorded["age_s"] // 60
        when = ("1分以内に" if minutes < 1 else f"{minutes}分前に" if minutes < 120
                else f"約{minutes // 60}時間前に")
        note = "。古い値のため、今の状態とは限りません" if recorded["state"] == "stale" else ""
        lines.append(f"作業待ちの件数（{when}作成の処理が数えた値{note}）: {joined(counts)}")
    elif counts is not None:
        lines.append(joined(counts))
    elif partial is not None:
        lines.append(f"作業待ちの件数: 患者{partial['total']}人のうち{partial['checked']}人まで確認"
                     "（確認した範囲の件数です。残りは時間内に確認できず、0件とは扱いません）: "
                     + "、".join(f"{name}{partial['counts'][key]}件"
                                for key, name in zip(_CONTEXT_REFRESH_COUNTS, names)))
    else:
        stored = {"missing": "作成の処理が数えた値もまだありません。",
                  "invalid": "作成の処理が保存した値も読めません。"}.get(recorded.get("state"), "")
        lines.append(f"作業待ちの件数: 時間内に確認できませんでした（{stored}0件とは扱いません）")
    if archived is not None:
        lines.append(f"終了済みの患者{archived['patients']}人（公開の対象外のため、上の件数に含めません）: "
                     + joined(archived))
    if states is None:
        lines.append("記録上の状態: 確認できませんでした（0件とは扱いません）")
        return lines
    part = states["partition"]
    lines.append(f"記録上の状態（最後に保存された結果、対象{states['patients_total']}人）: "
                 f"公開済み{part['published']}人、作成途中{part['in_progress']}人、保留{part['held']}人、"
                 f"解析失敗{part['failed']}人、依存の不足が未解消{part['dependency_gap']}人、"
                 f"読めない記録あり{part['invalid']}人、未着手{part['no_record']}人")
    if states["dependency_loss"]["patients"]:
        lines.append(f"依存喪失の記録を保持している患者 {states['dependency_loss']['patients']}人"
                     "（解除可否は未分類、注意には数えません）")

    def reasons(*blocks):
        merged = {}
        for block in blocks:
            for code, n in block["codes"].items():
                merged[code] = merged.get(code, 0) + n
        return "、".join(f"{code} {n}件" for code, n in sorted(merged.items()))
    held = (states["summary_held"], states["scan_held"])
    if any(block["codes"] for block in held):
        lines.append(f"保留の理由別（要約は患者、資料は投稿の件数）: {reasons(*held)}")
    failed = (states["summary_failed"], states["scan_failed"])
    if any(block["codes"] for block in failed):
        lines.append(f"解析失敗の理由別（要約は患者、資料は投稿の件数）: {reasons(*failed)}")
    if states["invalid_rows"]:
        lines.append(f"読めない行 {states['invalid_rows']}件（完了には数えません）")
    return lines


def _doctor_collection(cfg: dict, *, probe: bool, home) -> dict:
    """Read the latest bounded collection observation only when explicitly requested."""
    result = {"status": "not_checked", "counts": None, "stop": None}
    if not probe:
        return result
    from health_policy import HEALTH_REL, freshness_deadline
    from health_watch import classify_health
    observed = classify_health(os.path.join(home, HEALTH_REL), time.time(), freshness_deadline(cfg))
    result["status"] = "stale" if observed["status"] == "stale" else "unknown"
    if observed["status"] not in ("ok", "degraded", "failed"):
        return result
    result["stop"] = observed.get("run_stop")
    counts = observed.get("collection_diagnostics")
    if counts is None:
        return result
    errors, incomplete = counts["errors"], counts["incomplete"]
    if errors["state"] != "known" or incomplete["state"] != "known":
        result["counts"] = counts
        return result
    result["status"] = "warning" if errors["total"] or incomplete["projects"] else "healthy"
    result["counts"] = counts
    return result


def _doctor_optional_features(cfg) -> dict:
    """The guidance choice per optional feature; never a registration or operating state."""
    from mcs_config import OPTIONAL_FEATURE_DEFAULTS, feature_enabled
    values = cfg.get("optional_features") if isinstance(cfg, dict) else None
    return {name: {"choice": ("explicit" if isinstance(values, dict)
                              and type(values.get(name)) is bool else "default"),
                   "guidance_shown": feature_enabled(cfg, name), "release_default": default}
            for name, default in OPTIONAL_FEATURE_DEFAULTS.items()}



def cmd_doctor(args, *, home, agents_dir, checkout, service_paths, read_config, validate) -> int:
    """Local read-only diagnostics; explicit probes return only safe counts."""
    try:
        cfg = read_config()
    except mcs_util.ProviderSettingsUnreadable as error:
        legacy_unreadable = isinstance(error, _DiagnosticConfigUnreadable)
        checks = {scope: {"status": "not_checked", "errors": 0, "warnings": 0}
                  for scope in ("interpreter", "runtime", "recovery_runtime", "llm", "services",
                                "credentials", "data", "card_worker", "restore_delivery", "bcp")}
        checks["configuration"] = {"status": "blocked", "errors": 1, "warnings": 0}
        report = {"mode": "invalid", "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
                  "checks": checks, "collection": {"status": "not_checked", "counts": None, "stop": None},
                  "runtimes": {"selected": None, "recovery": None, "desired_recovery": None},
                  "patient_context": {"status": "not_checked", "enabled": None, "publication": None,
                                      "counts": None, "partial": None, "lanes": None, "states": None,
                                      "recorded": None, "archived": None},
                  "optional_features": None, "operations": None, "card_worker": None,
                  "providers": None, "source": None,
                  "recovery_selection": {"explicit": None, "matches_deployed": None},
                  "reason": "configuration_unreadable" if legacy_unreadable else "provider_settings_unreadable"}
        if getattr(args, "share", False):
            from support_diagnostics import shared_report
            print(json.dumps(shared_report(report), ensure_ascii=False, indent=2))
        elif getattr(args, "json", False):
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            problem = "設定ファイルを読み取れないか、形式が不正です" if legacy_unreadable else "提供元設定を確認できません"
            print(f"動作診断: 要修正（{problem}。設定を保持して確認してください）")
        return 1
    config_errors, config_warnings = validate(cfg)
    import cloud_cli
    providers = cloud_cli.diagnostics(cfg, root=home, probe="data" in set(getattr(args, "probe", None) or []))
    checks: dict[str, DoctorCheck] = {
        "configuration": _doctor_check(config_errors, config_warnings),
        "interpreter": _doctor_check(
            [] if mcs_runtime.sqlite_wal_safe(sqlite3.sqlite_version_info)
            else ["SQLite WAL-reset fix missing"], []),
    }
    selected = None
    recovery = None
    checks["recovery_runtime"] = {"status": "not_checked", "errors": 0, "warnings": 0}
    try:
        mcs_runtime.mode(cfg)
    except ValueError:
        mode = "invalid"
        checks["runtime"] = _doctor_check(["runtime mode invalid"], [])
    else:
        mode = mcs_runtime.mode(cfg)
        selected = runtime_inspection.probe_python(service_runtime_gate.selected_python(cfg, paths=service_paths()))
        why = mcs_runtime.runtime_problem(selected)
        checks["runtime"] = _doctor_check([why] if why else [], [])
        if sys.platform == "darwin" and os.path.isfile(
                os.path.join(agents_dir, f"{service_contract.RECOVERY_LABEL}.plist")):
            recovery = runtime_inspection.recovery_runtime(
                os.path.join(agents_dir, f"{service_contract.RECOVERY_LABEL}.plist"), checkout=checkout)
            why = mcs_runtime.runtime_problem(recovery, recovery=True)
            checks["recovery_runtime"] = _doctor_check([why] if why else [], [])
    probes = frozenset(getattr(args, "probe", None) or [])
    for scope in ("llm", "services", "credentials", "data"):
        checks[scope] = {"status": "not_checked", "errors": 0, "warnings": 0}
    checks["bcp"] = {"status": "not_checked", "errors": 0, "warnings": 0}
    if not config_errors and mode != "invalid":
        bcp_warnings = environment_diagnostics.bcp_power_warnings(
            lambda argv, **kwargs: lifecycle_io.run_bounded(argv, **kwargs), platform=sys.platform)
        checks["bcp"] = _doctor_check([], bcp_warnings)
        if "llm" in probes:
            checks["llm"] = _doctor_check(*environment_diagnostics.check_llm(cfg))
        if "services" in probes:
            if sys.platform == "darwin":
                domain = lifecycle_io.run_bounded(["launchctl", "print", f"gui/{os.getuid()}"],
                              timeout=10)
                if domain.returncode:
                    checks["services"]["warnings"] = 1
                else:
                    checks["services"] = _doctor_check(*service_runtime_gate.check_runtime(cfg, paths=service_paths()))
            elif mcs_runtime.standalone(cfg):
                checks["services"] = _doctor_check(*service_runtime_gate.check_runtime(cfg, paths=service_paths()))
    # No paths, values, messages from validators/subprocesses, IDs or raw
    # responses cross this boundary. Only process IDs/source hashes are exposed
    # by the explicit source probe; application/patient IDs stay private.
    # Unchecked scopes never imply health.
    desired = None
    matches = None
    if not config_errors and "recovery_python" in cfg:
        desired = runtime_inspection.probe_python(runtime_inspection.recovery_python(cfg))
        why = mcs_runtime.runtime_problem(desired, recovery=True)
        checks["desired_recovery_runtime"] = _doctor_check([why] if why else [], [])
        if os.path.lexists(os.path.join(agents_dir, f"{service_contract.RECOVERY_LABEL}.plist")):
            try:
                matches = runtime_inspection.recovery_executable(runtime_inspection.read_recovery_plist(
                    os.path.join(agents_dir, f"{service_contract.RECOVERY_LABEL}.plist"))) == runtime_inspection.recovery_python(cfg)
            except (OSError, ValueError, TypeError):
                matches = False
            checks["recovery_selection"] = _doctor_check(
                ["desired/deployed recovery selection drift"] if not matches else [], [])
    runtimes: dict[str, mcs_runtime.RuntimeFacts | None] = {
        "selected": selected, "recovery": recovery, "desired_recovery": desired}
    from operational_status import stored_status, status_lines
    operations = stored_status(home, cfg)
    from card_worker_status import diagnose
    # An invalid config cannot name the worker owner; the restore hold needs no cfg.
    worker = diagnose(os.path.join(home, 'data'), {} if config_errors else cfg,
                      probe_data='data' in probes and not config_errors)
    if config_errors:
        worker.update(state='unknown', reason='worker_start_unverified')
    checks['card_worker'] = _doctor_check([], [worker['reason']]
        if worker['state'] in ('unknown', 'disabled') else [])
    checks['restore_delivery'] = _doctor_check([],
        ['restore_delivery_unverified'] if worker['restore_delivery_held'] is None else
        ['restore_delivery_held'] if worker['restore_delivery_held'] else [])
    context_refresh_result = _doctor_context_refresh(cfg, probe="data" in probes and not config_errors, home=home)
    collection = _doctor_collection(cfg, probe="data" in probes and not config_errors, home=home)
    report = {"optional_features": _doctor_optional_features(cfg), "mode": mode, "python": sys.version.split()[0],
              "sqlite": sqlite3.sqlite_version, "checks": checks,
              "runtimes": runtimes,
              "operations": operations, "v3": _doctor_v3_status(cfg),
              "card_worker": worker,
              "patient_context": context_refresh_result, "collection": collection, "providers": providers,
              "source": environment_diagnostics.source_status(cfg, probe="services" in probes and not config_errors, paths=service_paths()),
              "recovery_selection": {"explicit": "recovery_python" in cfg,
                                     "matches_deployed": matches}}
    if getattr(args, "share", False):
        from support_diagnostics import shared_report
        print(json.dumps(shared_report(report), ensure_ascii=False, indent=2))
    elif getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        labels = {
            "hermes": "Hermes経由", "standalone": "独立動作", "invalid": "設定不正",
            "healthy": "正常", "warning": "注意あり", "blocked": "要修正",
            "not_checked": "未確認", "unknown": "確認できません", "stale": "古い記録",
            "started": "起動済み", "disabled": "停止・無効", "not_applicable": "対象外",
            "worker_started": "配送処理の起動を確認しました",
            "profile_mismatch": "使用するプロファイルが一致しません",
            "owner_unverified": "配送の担当を確認できません",
            "application_mismatch": "接続アプリが一致しません",
            "standalone_owned": "独立動作が配送を担当しています",
            "worker_start_failed": "配送処理の起動に失敗しました",
            "worker_restart_required": "配送処理の再起動が必要です",
            "worker_start_unverified": "配送処理の起動を確認できません",
            "worker_not_hermes_owned": "Hermes経由の配送は対象外です",
            "running_revision_unknown": "稼働中（読み込み済みの版は未確認）",
            "requested": "再起動を要求済み", "failed": "失敗",
            "supervisor_restart_verified": "管理プロセスの再起動を確認済み",
            "configuration": "設定", "interpreter": "この診断の実行環境",
            "runtime": "常駐処理の実行環境", "recovery_runtime": "復旧用の実行環境",
            "selected": "選択した実行環境", "recovery": "復旧用の実行環境",
            "llm": "ローカルAI", "services": "常駐処理", "credentials": "認証情報",
            "data": "保存データ", "current": "現在の実行環境", "bcp": "端末のBCP設定",
        }
        print(f"動作診断: 実行方法={labels.get(mode, mode)}、Python={report['python']}、SQLite={report['sqlite']}")
        ntf = cfg.get("notify") if not config_errors else None
        lineworks = isinstance(ntf, dict) and ntf.get("interactive") == "lineworks" \
            and worker['state'] != 'not_applicable'
        print(f"  通知の配送処理{'（LINE WORKSアダプター）' if lineworks else ''}: "
              f"{labels.get(worker['state'], '未確認')}"
              f"（{labels.get(worker['reason'], '診断コード: ' + worker['reason'])}）")
        if lineworks:
            # Same remedy text health_watch alerts show for the separate adapter.
            from health_alert_text import _lineworks_actions
            actions = _lineworks_actions()
            if worker['reason'] in actions:
                print(f"    対処: {actions[worker['reason']]}")
        if worker['restore_delivery_held']:
            print("  復元後の保留: 収集のみ継続し、配送は保留しています")
        elif worker['restore_delivery_held'] is None:
            print("  復元後の保留: 状態を確認できません")
        import cloud_policy
        import external_transfer
        import provider_registry
        for name, provider in providers.items():
            print(f"  {name}: mode={provider['mode']}、キー={'登録済み' if provider['key_present'] else '未登録'}、"
                  f"状態={provider['status']}")
            if provider.get("block_reason") == external_transfer.HOLD_CODE:
                # the cloud entry is named after the selected provider
                held = "Jev" if name == "jev" else provider_registry.display_name(
                    cloud_policy.resolve_selection(cfg, home)[2], "外部AI")
                print("    " + external_transfer.hold_message(held, external_transfer.status(home)))
            if provider.get("block_reason") == "no_api_key":
                module = provider_registry.provider_module(name)
                key_name = module.KEY_ENV if module is not None else "TYPESAFE_API_KEY"
                print(f"    鍵が未登録のためローカルで処理中です。MCSの.envに{key_name}を権限0600で登録してください。")
            if provider.get("price_recheck_due") and provider["key_present"] and provider["mode"] != "off":
                if provider.get("price_valid"):
                    print(f"    料金表の再確認期限が近づいています（{provider['price_valid_until']}まで、"
                          f"残り{provider['price_days_remaining']}日）。期限を過ぎると新しいクラウド送信を止めます。"
                          "公式料金を確認した更新版を適用してください。")
                else:
                    print(f"    料金表の再確認期限（{provider['price_valid_until']}）を過ぎたため、新しいクラウド送信を止めています。"
                          "公式料金を確認した更新版を適用してください。")
            for day in (provider.get("dry_run") or {}).get("days", []):
                print(f"    ドライラン {day['day']}（JST）: {day['units']}単位・{day['requests']}要求相当、"
                      f"入力{day['input_chars']}字／推定{day['estimated_input_tokens']}tokens、"
                      f"出力上限{day['estimated_output_tokens']}tokens（実使用量ではありません）")
        print(f"  患者コンテキスト作成: {labels.get(context_refresh_result['status'], '未確認')}、"
              f"生成={'有効' if context_refresh_result['enabled'] else '無効'}、"
              f"限定閲覧={'有効' if context_refresh_result['publication'] else '無効'}")
        for line in _context_refresh_lines(context_refresh_result):
            print("    " + line)
        for name, feature in report["optional_features"].items():
            choice = ("既定に従う" if feature["choice"] == "default" else "明示の選択")
            print(f"  任意機能の案内（{name}）: {choice}、現在は案内を"
                  f"{'表示' if feature['guidance_shown'] else '省略'}"
                  "（登録・同意・稼働の状態はこの項目では判断しません）")
        print(f"  収集の内訳: {labels.get(collection['status'], '未確認')}")
        from collection_diagnostics import detail_lines, guidance, stop_explanation
        stop = stop_explanation(collection["stop"])
        if stop is not None:
            stage, label, what, todo = stop
            print(f"    前回の収集は「{stage}」で止まりました（{label}）: {what}")
            print(f"      → {todo}")
        if collection["counts"] is not None:
            for section in ("errors", "incomplete"):
                for line in detail_lines(collection["counts"], section):
                    print("    " + line)
            for label, n, what, todo in guidance(collection["counts"]) or ():
                print(f"    ・{label}（{n}件）: {what}")
                print(f"      → {todo}")
        for line in status_lines(operations):
            print(line)
        source = report["source"]
        dirty = {True: "あり", False: "なし", None: "未確認"}[source['disk']['dirty']]
        print(f"  保存されているプログラムの版: {source['disk']['revision'] or '未確認'}、"
              f"未コミットの変更={dirty}")
        started_at = source['gateway']['started_at']
        started = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(started_at)) if started_at else "未確認"
        print(f"  接続サービス: {labels.get(source['gateway']['status'], '未確認')}、"
              f"プロセスID={source['gateway']['pid'] or '未確認'}、開始時刻={started}、"
              f"読み込み済みの版={source['gateway']['source_revision'] or '未確認'}")
        print(f"  接続サービスの再起動: {labels.get(source['restart_request']['status'], '未確認')} "
              "（管理プロセスの確認結果です。アプリの正常動作は別途確認が必要です）")
        for role, facts in runtimes.items():
            if facts is not None:
                print(f"  {labels.get(role, role)}: Python={facts['python']}、SQLite={facts['sqlite']}、"
                      f"接続ライブラリの版={json.dumps(facts['packages'])}")
        for scope, check in checks.items():
            print(f"  {labels.get(scope, scope)}: {labels[check['status']]} "
                  f"（問題{check['errors']}件、注意{check['warnings']}件）")
        print("設定の修正方法はmcs setup checkで確認してください。Python・SQLiteの問題はmcs installの導入手順を確認してください。"
              "SQLiteは修正済みの対応系列（3.51.3以上、3.50.7以上、3.44.6以上）が必要です。"
              "追加診断: --probe llm（AI）、--probe services（常駐処理）、--probe data（保存データ）")
    return 1 if any(check["status"] == "blocked" for check in checks.values()) else 0
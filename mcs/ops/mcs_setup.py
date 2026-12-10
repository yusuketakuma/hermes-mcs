"""MCSの初期設定・動作確認・常駐サービスの設定。

`init` interactively (or via flags) provisions what a fresh machine
needs: ~/.mcs/config.json, ~/.mcs/.env secrets, and the macOS Keychain
entry the adapter reads at re-login (service 'mcs-adapter'). Existing values
are merged, never silently overwritten. An interactive run offers recommended or detailed setup
(sectioned, defaults shown, Enter keeps the current value); `--yes` skips prompts and `--set KEY=JSON` covers
any key non-interactively. With notify.interactive="slack"/"discord",
init also mirrors the plugin settings + bot token into hermes through
the public `hermes [-p profile] config set` CLI — never hermes-agent
internals.

`check` is the typesafe gate: every required key must exist with the
right type, optional keys are range-checked, the semantic block is
validated by the production `semantic_config` validator, and the
environment probes (Keychain entry, Chrome binary, local-LLM endpoint,
secret resolution, gateway supervision) report as warnings vs errors.
Exit 1 on any error so it can gate automation.

  python3 mcs/ops/mcs_setup.py init [--login-id ID ...]
  python3 mcs/ops/mcs_setup.py check    # blockers summarized last
  python3 mcs/ops/mcs_setup.py doctor   # local read-only counts by scope;
                                        # exit 1 only on a blocked scope

Secrets are never accepted as argv flags (they would persist in shell
history and `ps`). MCS / Jev and the existing Hermes integration keep
their environment or interactive inputs. Standalone connector tokens
use hidden prompts or explicitly named init environment inputs and private files.
Runtime connectors read private JSON first, then the compatible private .env file.
"""
from __future__ import annotations

import argparse
from copy import deepcopy as deepcopy
import stat as stat
from contextlib import suppress as suppress
import getpass as getpass
import subprocess as subprocess
import hashlib
import json
import os
import re
import sys
from pathlib import Path

# The old updater imports these helpers before migrating its Python runtime.
if sys.version_info < (3, 10):
    raise SystemExit(
        "設定ツールの読み込みにはPython 3.10以上が必要です。導入時のPythonを使ってください: "
        "~/.hermes/hermes-agent/venv/bin/python "
        "（/usr/bin/python3は古すぎます）")

# flat-import bootstrap: put mcs/ root on sys.path, then _mcs_path
# registers every subdirectory holding .py files (any depth) as an import root
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
import _mcs_path  # noqa: F401

import setup_check_warnings
import setup_doctor
import setup_fact_source
import setup_wizard
from setup_integration import (
    _hermes_config_get as _hermes_config_get,
    _hermes_config_set as _hermes_config_set,
    _csv_list as _csv_list,
    _csv_yaml as _csv_yaml,
    _project_ids_yaml as _project_ids_yaml,
    _apply_standalone_credentials as _apply_standalone_credentials,
    _plugin_settings_plan as _plugin_settings_plan,
    _secret_hermes as _secret_hermes,
    _hermes_token_state as _hermes_token_state,
    _plugin_store_tokens as _plugin_store_tokens,
    _plugin_profile as _plugin_profile,
    _apply_plugin_integration as _apply_plugin_integration,
    _init_apply_set_overrides as _init_apply_set_overrides,
    _reset_section as _reset_section,
    _init_apply_section_flags as _init_apply_section_flags,
    _init_standalone_grants as _init_standalone_grants,
    _init_store_secrets as _init_store_secrets,
    _init_store_api_keys as _init_store_api_keys,
    _init_standalone_connectors as _init_standalone_connectors,
    PLUGIN_SETTINGS as PLUGIN_SETTINGS,
)
from setup_config_snapshot import (
    _config_problem as _config_problem,
    _DiagnosticConfigUnreadable as _DiagnosticConfigUnreadable,
    _diagnostic_config as _diagnostic_config,
    _credential_config_snapshot as _credential_config_snapshot,
    _guard_config as _guard_config,
    _init_legacy_snapshot as _init_legacy_snapshot,
    _init_split_snapshot as _init_split_snapshot,
    _init_config_snapshot as _init_config_snapshot,
    _init_split_matches as _init_split_matches,
    _init_split_changes as _init_split_changes,
    _publish_split_config as _publish_split_config,
    _locked_current_state as _locked_current_state,
    _init_reselect_provider as _init_reselect_provider,
    _init_save_config as _init_save_config,
)
import service_management
import service_runtime_gate
import mcs_util
from mcs_util import env_value as env_value
from mcs_config import transport_enabled as transport_enabled
from lifecycle_io import KEYCHAIN_SERVICE as KEYCHAIN_SERVICE
from cli_args import JapaneseArgumentParser
from mcs_config import validate_config, validate_notify
import homecare_catalog  # noqa: F401 — registers the home-care module validator
import environment_diagnostics
import mcs_runtime
import runtime_inspection

from mcs_util import (CONF_PATH, HOME, REPO)

ENV_PATH = os.path.join(HOME, ".env")
CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def check_environment(cfg: dict) -> tuple[list[str], list[str]]:
    """旧updaterが読み込む診断入口。実際の観測は環境診断の正本へ委ねる。"""
    return environment_diagnostics.check_environment(
        cfg, paths=_service_paths(), chrome_bin=CHROME_BIN,
        credential_paths=(os.path.join(mcs_util.HOME, ".env"),
                          os.path.expanduser("~/.hermes/.env")),
        agents_dir=os.path.expanduser("~/Library/LaunchAgents"))


# ---- guided wizard ---------------------------------------------------
# Every settable config key, grouped for a beginner walkthrough.


def cmd_init(args) -> int:
    args._config_saved = False
    args._config_publication_started = False
    args._init_side_effects_started = False
    import config_backup
    import config_edit
    try:
        cfg, initial_config = _init_config_snapshot()
    except (OSError, ValueError, RecursionError):
        print('初期設定: 設定を安定して読み取れません。設定は保存していません')
        return 1
    if initial_config[0].startswith('invalid') and not args.yes:
        print('設定ファイルを読み取れないか、形式が不正です。保存していません。'
              'ファイルを確認して修正してください。対応する場合は `mcs_setup.py init --yes` で退避できます')
        return 1
    try:
        mode_before = mcs_runtime.mode(cfg)
    except ValueError:
        mode_before = None  # an explicit --runtime-mode may repair it
    if getattr(args, "runtime_mode", None):
        cfg["runtime_mode"] = args.runtime_mode
    if getattr(args, "recovery_python", None) is not None:
        cfg["recovery_python"] = args.recovery_python
    def pick(flag, key):
        # flag wins, else the existing value is kept — the wizard's req
        # items do the interactive prompting for these
        return flag if flag is not None else cfg.get(key)

    login_id = pick(args.login_id, "mcs_login_id")
    target = pick(args.notify_target, "notify_target")
    if login_id:
        cfg["mcs_login_id"] = login_id
    if target:
        cfg["notify_target"] = str(target)

    if _init_apply_set_overrides(cfg, args.set):
        return 1

    # before any secret reaches Keychain/.env
    try:
        mcs_runtime.mode(cfg)
    except ValueError:
        print("初期設定: 実行方法はhermesまたはstandaloneを指定してください。変更は保存していません")
        return 1
    why = runtime_inspection.configured_recovery_problem(cfg, checkout=REPO_ROOT)
    if why:
        print("初期設定: 復旧用Python " + why + "。変更は保存していません")
        return 1
    checked_recovery = cfg.get("recovery_python")
    # standalone keeps the plugin grants in config.json: an id list it
    # cannot honour whole is refused like the Hermes path, before any
    # secret, .env or config write — never silently narrowed
    standalone_projects = None
    if mcs_runtime.standalone(cfg) and getattr(args, "plugin_project_ids", None):
        literal = _project_ids_yaml(args.plugin_project_ids)
        if literal is None:
            print("init: --plugin-project-ids: 0より大きい整数のプロジェクトID を"
                  "カンマ区切りで指定してください。変更は保存していません")
            return 1
        standalone_projects = json.loads(literal)

    _init_apply_section_flags(cfg, args)

    if mcs_runtime.standalone(cfg):
        _init_standalone_grants(cfg, args, standalone_projects)

    wizard_step = 1
    if not args.yes:
        try:
            wizard_step = setup_wizard.wizard(cfg)
            setup_wizard.wizard_optional_features(cfg)
        except (KeyboardInterrupt, EOFError):
            print("\n設定を中止しました。設定ファイルやパスワードは保存していません。"
                  "同じ操作で最初からやり直せます。")
            return 130

    _init_reselect_provider(cfg, initial_config, args.set)

    # The wizard can change the selected recovery interpreter.
    why = None if cfg.get("recovery_python") == checked_recovery else runtime_inspection.configured_recovery_problem(cfg, checkout=REPO_ROOT)
    if why:
        print("初期設定: 復旧用Python " + why + "。config.jsonは保存していません")
        return 1
    import slack_channel_setup
    import slack_summary_channel
    try:
        errors, _ = slack_channel_setup.preflight_errors(cfg)
    except (OSError, ValueError) as error:
        return slack_channel_setup.report_problem(error)
    if errors:
        print("初期設定: 設定に誤りがあるため保存していません。次の項目を直してください")
        for error in errors:
            print("  " + error)
        return 1
    if any(kv.partition("=")[0].strip().split(".", 1)[0] == "drug_map"
           for kv in args.set or []):
        # Validate the final explicit pin before any setup write. Unrelated
        # init keeps its lightweight config check; reference-only maps remain
        # valid settings without acquiring production approval here.
        import drug_map
        setting = cfg["drug_map"]
        try:
            reason = ("missing_dictionary" if drug_map.load(
                setting["path"], expected_sha256=setting["sha256"]) is None else None)
        except ValueError:
            reason = "invalid_dictionary"
        if reason:
            print(f"初期設定: 薬剤辞書の設定を確認してください（詳細: {reason}）。変更は保存していません")
            return 1
    if args.yes and cfg.get("drug_map") is None:
        print("初期設定: 医薬品辞書は未設定のため薬剤名の照合は行いません。利用条件を確認してから"
              " mcs_drug.py install-bundled で辞書を作成し、init --set drug_map=... で設定してください")
    if not args.yes:
        interactive = (cfg.get("notify") or {}).get("interactive")
        if not mcs_runtime.standalone(cfg) and interactive in ("slack", "discord"):
            # The wizard already chose notify.slack.profile; asking again could only disagree.
            args.plugin_profile = (slack_channel_setup.binding_profile(cfg)
                                   if interactive == "slack" and getattr(args, "plugin_profile", None) is None
                                   else _plugin_profile(args, interactive))
    try:
        slack_channel_setup.check_profile(cfg, args)
    except ValueError as error:
        return slack_channel_setup.report_problem(error)
    if not args.yes:
        import cloud_cli
        # a missing config is published with the pending facility review (_init_save_config)
        if not setup_wizard.confirm_save(cfg, plugin_profile=getattr(args, "plugin_profile", None),
                                         key_presence=cloud_cli.pending_key_presence(HOME),
                                         new_installation=initial_config[0] == "missing"):
            print("設定を中止しました。設定ファイル・辞書・認証情報は保存していません。")
            return 130
        args._init_side_effects_started = True
        setup_wizard.wizard_drug_map(cfg, wizard_step or 1, home=HOME)
    login_id = cfg.get("mcs_login_id")

    args._init_side_effects_started = True
    try:
        secret_result = _init_store_secrets(args, login_id)
    except OSError:
        print('初期設定: 認証情報の保存結果を確認できません。config.jsonは保存していません。'
              '認証情報や辞書の現在の状態を確認してください')
        return 1
    if secret_result:
        print('初期設定: config.jsonは保存していません。認証情報や辞書の準備が済んでいる場合があります。'
              '現在の状態を確認してください')
        return 1

    pre_channel_cfg = cfg
    try:
        cfg = slack_channel_setup.run_setup(HOME, cfg, args)
    except (OSError, ValueError, TimeoutError) as error:
        return slack_channel_setup.report_problem(error)
    summary_first = slack_summary_channel.completes_connection(cfg)
    if summary_first:
        # Slack carries only まとめ配信: its channel ID completes the connection, so it is made before the save
        try:
            cfg = slack_summary_channel.run_setup(HOME, cfg, args)
        except (OSError, ValueError, TimeoutError) as error:
            return slack_channel_setup.report_problem(error)
    errors, _ = validate_config(cfg)
    if errors:
        print('チャンネル準備後の設定検証に失敗しました。設定は保存せず、作成結果の記録を保持しています。')
        return 1

    for d in (os.path.join(HOME, "data"),
              os.path.join(HOME, "data", "cmd"),
              os.path.join(HOME, "chrome-profile")):
        # PHI/session stores: owner-only even when the dir pre-existed
        os.makedirs(d, mode=0o700, exist_ok=True)
        os.chmod(d, 0o700)
    try:
        slack_channel_setup.stage_config(HOME, pre_channel_cfg, cfg)
        _init_save_config(cfg, initial_config, args)
        if slack_channel_setup.required(pre_channel_cfg):
            slack_channel_setup.applied(HOME, pre_channel_cfg, cfg)
        if summary_first:
            slack_summary_channel.applied(HOME, cfg)
    except config_backup.BackupUncertain as error:
        if error.parent_unchanged:
            candidate = os.path.join(os.path.dirname(CONF_PATH) or '.', error.backup_name)
            print('初期設定: config.jsonまたは退避の保存結果を確認できません。'
                  f'退避先の候補 {candidate} と現在の設定を確認してください。'
                  '認証情報や辞書の準備が済んでいる場合があります。')
        else:
            print('初期設定: config.jsonまたは退避の保存結果を確認できません。'
                  '設定フォルダーの保存場所が変わった可能性があります。元のフォルダーと'
                  '現在の設定を確認してください。認証情報や辞書の準備が済んでいる場合があります。')
        return 1
    except config_edit.ConfigConflict:
        print('初期設定: 別の設定保存と競合したか、設定が変更されたためconfig.jsonは保存していません。'
              '認証情報や辞書の準備が済んでいる場合があります。現在の状態を確認して再実行してください')
        return 1
    except (OSError, ValueError, RecursionError):
        print('初期設定: config.jsonまたは退避の保存結果を確認できません。'
              '認証情報や辞書の準備が済んでいる場合があります。現在の状態を確認してください')
        return 1
    args._config_saved = True
    print(f"設定ファイルを保存しました: {CONF_PATH}")
    api_key_result = 0
    if _init_store_api_keys():
        api_key_result = 1
        print('初期設定: 設定は保存済みですが、APIキーの保存を確認できていません。'
              '上の表示を確認し、mcs setup api-keys で続けてください。')
    elif not args.yes:
        import api_key_setup
        if api_key_setup.is_terminal():
            api_key_result = api_key_setup.run(HOME)
            if api_key_result:
                print('初期設定: 設定は保存済みですが、APIキーの確認は完了していません。mcs setup api-keys で続けられます。')
                if api_key_result == 130:
                    return 130
    if not args.yes:
        print("続いて通知サービスへの接続を設定します。"
              "\nアプリの認証情報と操作を許可する人・場所のIDを用意してください。"
              "\n入力中のパスワードは表示されません。Ctrl+C で中止すると、保存済みの設定は残ります。")
    integration_ok = _apply_plugin_integration(cfg, args)

    if cfg.get("runtime_mode") == "standalone":
        integration_ok = integration_ok and _init_standalone_connectors(cfg, args, integration_ok)
        if not integration_ok:
            print("初期設定: 独立接続の設定を完了できませんでした。"
                  "設定や先に入力した認証情報は保存済みの場合があります。現在の状態を確認してください。")
            return 1
    # an interactive transport needs the supervised gateway — on a
    # first install `services` ran BEFORE init could configure
    # interactive, so sync just the gateway here rather than leaving
    # a manual `services` rerun as the last step
    ntf = cfg.get("notify")
    gateway_result = 0
    if isinstance(ntf, dict) and ntf.get("interactive") in ("slack", "discord", "lineworks") \
            and not validate_notify(ntf):
        # Every card worker needs the runner's route flags before gateway startup.
        import notify_spool
        try:
            notify_spool.ensure_dirs(os.path.join(HOME, "data"))
            notify_spool.publish_flags(cfg, os.path.join(HOME, "data"))
        except (OSError, ValueError):
            print("設定は保存しましたが、通知先の準備を完了できませんでした。"
                  "通知サービスの起動・同期へは進んでいません。保存先の権限と空き容量を確認し、mcs setupを再実行してください。")
            return 1
    if integration_ok and slack_channel_setup.required(cfg):
        try:
            slack_channel_setup.finish_runtime(HOME, cfg, args)
        except (OSError, ValueError) as error:
            return slack_channel_setup.report_problem(error)
    if cfg.get("runtime_mode") != "standalone" and isinstance(ntf, dict) \
            and ntf.get("interactive") in ("discord", "slack"):
        exe = mcs_util.hermes_exe(cfg)
        if runtime_inspection.executable_available(exe):
            gateway_result = service_management.sync_gateway(cfg, exe, lambda m: print(f'  {m}'), dry=False)
    # まとめ配信's channel comes last: its failure never holds the patient/system setup above.
    summary_result = (_finish_summary_channel(args)
                      if integration_ok and slack_summary_channel.requested(cfg) else 0)
    if mcs_runtime.mode(cfg) != mode_before:
        # config alone does not switch runtimes: the interpreter, the
        # schedule and the Slack/Discord connection belong to install.sh
        print(f"初期設定: 実行方法を{mcs_runtime.mode(cfg)}に変更しました。"
              f"`./install.sh --mode {mcs_runtime.mode(cfg)}`で実行環境を導入し、"
              "定期処理を移行してください（docs/guides/STANDALONE.md）")
    check_result = cmd_check(args)
    if not integration_ok:
        if cfg.get("runtime_mode") == "standalone":
            print("初期設定: 独立接続の認証情報を保存できませんでした。接続設定を確認し、mcs setupを再実行してください")
        else:
            print("初期設定: Hermes連携の設定をすべて"
                  "保存できませんでした。使用するプロファイルとHermesコマンドを確認してinitを再実行してください")
        return 1
    result = 1 if gateway_result or api_key_result or summary_result else check_result
    if result:
        print("設定は保存しましたが、利用開始に必要な確認が残っています。"
              "上に表示された項目を確認してください。"
              "\nmcs doctor で残っている確認項目を調べ、mcs setup で初期設定を再開してください。"
              "更新が中断した場合に限り、mcs recover で復旧を確認してください。")
    else:
        print("初期設定と動作条件の確認が完了しました。"
              "\n次は専用ChromeでMCSへログインします。ログインを確認できるまで、定期収集はMCSへ接続できません。")
        if not args.yes:
            _offer_browser_sign_in()
            _offer_account_flow(cfg)
            from mcs_config import feature_enabled
            # the CSDC guidance is optional; its registration stays a separate consent
            if feature_enabled(cfg, "csdc"):
                setup_wizard.offer_sdc_enrollment(cfg)
    return result


def _offer_browser_sign_in() -> None:
    """After a completed init, offer the sign-in step that collection still needs."""
    if sys.platform != "darwin" or not sys.stdin.isatty():
        print("  ログインのコマンド: mcs setup browser")
        return
    print("\n  1) 続けて専用Chromeを開き、MCSへログインする（推奨）\n  2) 後で行う（mcs setup browser）")
    try:
        answer = input("  選択 [1・推奨 / 2]: ").strip()
    except (EOFError, KeyboardInterrupt):
        answer = "2"
    if answer in ("", "1"):
        cmd_browser(None)
    else:
        print("  後で行う場合のコマンド: mcs setup browser")


def cmd_browser(_args) -> int:
    """Open the dedicated Chrome and confirm the user's own MCS sign-in."""
    import browser_setup
    return browser_setup.run()


def cmd_accounts(args) -> int:
    """Guide the MCS / administrator / staff account setup branches."""
    cfg = mcs_util.load_config_checked(missing_ok=True)
    if cfg is None:
        print("アカウント初期設定: config.json を読み取れないため進めません。mcs_setup.py check で確認してください")
        return 1
    import remote_access_setup

    def remote():
        return remote_access_setup.command(
            argparse.Namespace(port=None, route_settings=None, off=False), services=cmd_services)

    def enroll(*, first_admin, staff_id):
        return remote_access_setup.enroll_command(
            argparse.Namespace(first_admin=first_admin, staff_id=staff_id))

    import account_setup
    args.reload_config = lambda: mcs_util.load_config_checked(missing_ok=True) or {}
    return account_setup.run(args, cfg=cfg, home=HOME,
                             browser=lambda: cmd_browser(None), remote=remote, enroll=enroll)


def _offer_account_flow(cfg: dict) -> None:
    """Show which account path the completed configuration takes."""
    import account_setup
    for line in account_setup.overview(cfg):
        print(line)
    if account_setup.branch(cfg or {}) == "local-staff":
        print("  職員アカウントは常駐画面の公開後すぐに登録できます。MCSの閲覧は初回収集のsnapshot後に使えます。"
              "\n  コマンド: mcs setup accounts --local-staff")
    else:
        print("  確認・やり直しのコマンド: mcs setup accounts --mcs-only")


def cmd_slack_channels(args):
    """Complete the same channel provisioning flow after an authorized update."""
    from types import SimpleNamespace
    import slack_channel_setup
    if getattr(args, 'discard_hold', False):
        return _discard_slack_hold(args)
    try:
        cfg, initial = _init_config_snapshot()
        if not slack_channel_setup.required(cfg):
            return _finish_summary_channel(args)   # a summary channel needs only the Slack connection
        if slack_channel_setup.creation_unneeded(cfg, slack_channel_setup.read(HOME)):
            print('既存の通知先を保持しました。チャンネルの新規作成はありません。')
            return _finish_summary_channel(args)
        if slack_channel_setup.plan(cfg) is None:
            return _finish_summary_channel(args)
        args = SimpleNamespace(yes=True, plugin_profile=(cfg.get('notify') or {}).get('slack', {}).get('profile'),
                               plugin_user_ids=None, plugin_chat_ids=None, plugin_role_ids=None,
                               plugin_project_ids=None)
        candidate = slack_channel_setup.run_setup(HOME, cfg, args)
        if validate_config(candidate)[0]:
            raise ValueError('slack_setup_unverified')
        slack_channel_setup.stage_config(HOME, cfg, candidate)
        _init_save_config(candidate, initial, args, origin='setup_slack_channels')
        slack_channel_setup.applied(HOME, cfg, candidate)
        slack_channel_setup.finish_runtime(HOME, candidate, args)
    except (OSError, ValueError, TimeoutError) as error:
        return slack_channel_setup.report_problem(error)
    return _finish_summary_channel(args)


def _finish_summary_channel(args) -> int:
    """Create a requested まとめ配信 Slack channel, then save its ID as the summary destination."""
    import config_edit
    import slack_channel_setup
    import slack_summary_channel
    try:
        cfg, initial = _init_config_snapshot()
        if not slack_summary_channel.requested(cfg):
            return 0
        candidate = slack_summary_channel.run_setup(HOME, cfg)
        if validate_config(candidate)[0]:
            raise ValueError('slack_setup_unverified')
        _init_save_config(candidate, initial, args, origin='setup_slack_channels')
        slack_summary_channel.applied(HOME, candidate)
    except config_edit.ConfigConflict:
        print('まとめ配信のSlackチャンネル: 別の設定保存と競合したため、送り先を保存していません。'
              'mcs setup slack-channels で続けてください。')
        return 1
    except (OSError, ValueError, TimeoutError, RecursionError) as error:
        return slack_channel_setup.report_problem(error)
    print(f'まとめ配信のSlackチャンネル #{slack_summary_channel.NAME} を用意し、送り先に設定しました。')
    return 0


def _discard_slack_hold(args) -> int:
    """Human-confirmed exit from a blocked/unknown channel setup intent (IA-033)."""
    import uuid
    import mcs_requests
    import slack_channel_setup
    if not args.confirm_human or not mcs_util.valid_text(args.reason, 2000) or not args.request_id:
        print('--discard-hold には --request-id（保留中の準備記録の request_id）、--confirm-human、--reason が必要です')
        return 1
    req = {'version': 1, 'cmd': 'ops.slack_setup_discard', 'command_id': args.command_id or str(uuid.uuid4()),
           'actor': args.actor, 'human_confirmed': True, 'project_id': None,
           'reason': args.reason, 'request_id': args.request_id}
    error = mcs_requests.validate(req)
    if error:
        print('Slackチャンネル準備: 指定を確認してください（' + error + '）')
        return 1
    try:
        receipt = mcs_requests.apply_local_operation(req)
    except (OSError, ValueError) as error:
        return slack_channel_setup.report_problem(error)
    if receipt is None:
        print('Slackチャンネル準備: ほかの保存処理が終わってから再試行してください')
        return 3
    print(json.dumps({k: receipt.get(k) for k in ('command_id', 'outcome', 'error', 'slack_setup_discarded')},
                     ensure_ascii=False))
    if receipt['outcome'] == 'applied':
        print('保留中の準備記録を退避しました（data/slack-channel-setup.discarded-<request_id>.json）。'
              'Slack で同名のチャンネルが作られていないか確認し、作られている場合はその ID を通知先に設定してから、'
              'mcs setup slack-channels を実行してください。')
    return 0 if receipt['outcome'] == 'applied' else 1


def cmd_fact_source(args) -> int:
    """Set semantic.fact_source with an evidence gate for ``canonical``."""
    return setup_fact_source.cmd_fact_source(args, conf_path=CONF_PATH)


def cmd_jev_value(args) -> int:
    """Run the Jev incremental-value evaluation and write the evidence report."""
    return setup_fact_source.cmd_jev_value(args, home=HOME)


def _root_permission_errors() -> list[str]:
    """Show in check what the protected send paths refuse at send time (IA-035)."""
    errors = []
    for directory in (Path(HOME).resolve(), Path(HOME).resolve() / "data"):
        try:
            info = directory.stat()
        except OSError:
            continue
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            errors.append(f"{directory} にほかの利用者の書込み権限があるか所有者が違うため、"
                          "Slackへの送信など保護された処理が送信前に止まります — "
                          f"`chmod go-w {directory}`")
    return errors


def cmd_check(args) -> int:
    try:
        cfg = _diagnostic_config()
    except mcs_util.ProviderSettingsUnreadable as error:
        if isinstance(error, _DiagnosticConfigUnreadable):
            print("設定確認: 要修正（設定ファイルを読み取れないか、形式が不正です。"
                  "設定を保持して確認してください）")
        else:
            print("設定確認: 要修正（提供元設定を確認できません。設定を保持して確認してください）")
        return 1
    # blocker priority: what every scheduled job runs on, then the
    # config itself, then machine probes, then deployment drift
    e0, w0 = service_runtime_gate.check_runtime(cfg, paths=_service_paths())
    e1, w1 = validate_config(cfg)
    e2, w2 = check_environment(cfg)
    e3, w3 = service_management.script_drift(paths=_service_paths()) if cfg.get("runtime_mode", "hermes") in ("hermes", "standalone") else ([], [])
    errors = e0 + e1 + e2 + e3 + _root_permission_errors()
    warnings = (w0 + w1 + w2 + w3 + setup_check_warnings._queue_warnings(cfg, home=HOME)
                + setup_check_warnings._journal_warnings(home=HOME)
                + setup_check_warnings._slack_channel_warnings(cfg, home=HOME)
                + setup_check_warnings.bcp_warnings())
    progress_warning = setup_check_warnings._install_progress_warning(home=HOME)
    if progress_warning is not None:
        warnings.append(progress_warning)
    import jev_model_updates
    jev_update_notice = (jev_model_updates.cached_notice(cfg, HOME)
                         if getattr(args, "offline", False) else jev_model_updates.check(cfg, HOME))
    for notice in (environment_diagnostics.jev_notice(cfg, HOME), jev_update_notice):
        if notice is not None:
            print(f"  情報: {notice}")
    import settings_cli
    print(f"  情報: 朝の配信: {settings_cli.morning_delivery(cfg)}")
    for w in warnings:
        print(f"  注意: {w}")
    for e in errors:
        print(f"  問題: {e}")
    if errors:
        print(f"動作を妨げる問題が{len(errors)}件あります。次の順で修正してください:")
        for i, e in enumerate(errors, 1):
            m = re.search(r"`([^`]+)`", e)
            fix = m.group(1) if m else (
                "mcs_setup.py init" if e in e1 else "上記の問題の説明を確認してください")
            print(f"  {i}. {e.split(' — ')[0]}\n     対処: {fix}")
    print("設定確認: " + ("要修正" if errors else "正常")
          + f" （問題{len(errors)}件、注意{len(warnings)}件）")
    return 1 if errors else 0


def cmd_features(args) -> int:
    """Choose whether optional setup guidance follows the release default (CSDC: off now)."""
    if _config_problem():
        print("任意機能: config.json を読み取れないため変更しません。mcs_setup.py check で確認してください")
        return 1
    import config_edit
    import safe_io
    split_initial = None
    try:
        if mcs_util._provider_config_active(CONF_PATH):
            cfg, split_initial = _init_split_snapshot()
            base = None
        else:
            try:
                raw, base = config_edit._snapshot(CONF_PATH)
                cfg = config_edit._parse(raw)
            except FileNotFoundError:
                base, cfg = None, {}
            if mcs_util._provider_config_active(CONF_PATH):
                raise config_edit.ConfigConflict('config_changed')
    except (OSError, ValueError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        print("任意機能: config.json を読み取れないため変更しません。mcs_setup.py check で確認してください")
        return 1
    before = json.dumps(cfg.get("optional_features"), sort_keys=True)
    if not sys.stdin.isatty():
        print("任意機能: 端末から実行してください。設定は変更していません。")
        return 1
    try:
        setup_wizard.wizard_optional_features(cfg, interactive=True)
        if json.dumps(cfg.get("optional_features"), sort_keys=True) == before:
            print("任意機能: 変更はありません。")
            return 0
        errors, _ = validate_config(cfg)
        if errors:
            print("任意機能: 設定に誤りがあるため保存していません: " + "; ".join(errors))
            return 1
        if input("この選択を保存しますか？ 1: 保存する / 2: 保存しない [2]: ").strip() != "1":
            print("任意機能: 保存していません。")
            return 130
    except (KeyboardInterrupt, EOFError):
        print("\n任意機能: 中止しました。保存していません。")
        return 130
    publication_started = False
    try:
        body = json.dumps(cfg, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + '\n'
        if len(body.encode("utf-8")) > mcs_util.CONFIG_MAX_BYTES:
            raise ValueError("config_unreadable")
        with config_edit._edit_lock(CONF_PATH) as lock_fd:
            current_state = _locked_current_state(split_initial, base)
            current = current_state()
            if split_initial is not None:
                prepared = _init_split_changes(split_initial[1], cfg)
                publication_started = True
                _publish_split_config(current, prepared, lock_fd, origin='setup_features')
            elif base is None:
                # Publish an absent base exclusively, without replacing a concurrent creator.
                publication_started = True
                safe_io.publish_new_bytes(CONF_PATH, body.encode("utf-8"))
            else:
                def write_checked(stream):
                    stream.write(body)
                    current_state()
                publication_started = True
                safe_io.atomic_write(CONF_PATH, write_checked, 0o600,
                                     tmp_prefix=".svc.", makedirs=False)
    except config_edit.ConfigConflict:
        print("任意機能: 別の設定保存と競合したか、質問の間に config.json が変更されたため"
              "保存していません。もう一度実行してください。")
        return 1
    except (OSError, ValueError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        if publication_started:
            print("任意機能: 保存結果を確認できません。端末で mcs setup features を開き、"
                  "表示される現在の選択を確認してください。")
        else:
            print("任意機能: 設定または保存用ロックを確認できないため保存していません。"
                  "問題を確認してから再実行してください。")
        return 1
    print("任意機能の選択を保存しました。登録・同意・送信はこの操作では行っていません。")
    return 0


def cmd_backup(args) -> int:
    """Create the owner-approved encrypted-backup policy and app connection interactively."""
    args._config_saved = False
    args._config_publication_started = False
    if not sys.stdin.isatty():
        print("暗号化外部バックアップ: 端末から実行してください。policyとconfigは変更していません。")
        return 1
    import backup_setup
    import config_edit
    try:
        cfg, initial = _init_config_snapshot()
    except (OSError, ValueError, RecursionError, mcs_util.ProviderSettingsUnreadable, config_edit.ConfigConflict):
        print("暗号化外部バックアップ: config.jsonを信頼して読み取れないため開始できません。mcs setup checkで確認してください。")
        return 1
    try:
        plan = backup_setup.collect_backup_plan()
        if plan is None:
            return 1
        candidate = deepcopy(cfg)
        candidate["backup"] = plan.config
        errors, _ = validate_config(candidate)
        if errors:
            print("暗号化外部バックアップ: 設定契約を満たさないため保存していません: " + "; ".join(errors))
            return 1
        policy = backup_setup.write_backup_policy(plan)
        _init_save_config(candidate, initial, args, origin='setup_backup')
    except backup_setup.BackupSetupAbort as error:
        print(f"暗号化外部バックアップ: 中止しました。{error}")
        return 130
    except backup_setup.BackupSetupError as error:
        print(f"暗号化外部バックアップ: {error}")
        return 1
    except config_edit.ConfigConflict:
        print("暗号化外部バックアップ: 別の設定保存と競合したためconfigは保存していません。policyファイルだけが残っている場合があります。")
        return 1
    except (OSError, ValueError, TypeError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        if getattr(args, "_config_publication_started", False):
            print("暗号化外部バックアップ: configの保存結果を確認できません。端末で mcs setup backup を再実行する前に現在の設定を確認してください。")
        else:
            print("暗号化外部バックアップ: 保存に失敗しました。問題を確認して再実行してください。")
        return 1
    print("暗号化外部バックアップのpolicyとconfig.json.backupを保存しました。servicesで定期実行へ反映してください。")
    try:
        backup_setup.offer_keygen(policy)
    except (backup_setup.BackupSetupAbort, backup_setup.BackupSetupError) as error:
        print(f"鍵生成: {error}")
        return 1
    return 0


def cmd_doctor(args) -> int:
    """Local read-only diagnostics; explicit probes return only safe counts."""
    return setup_doctor.cmd_doctor(args, home=HOME, agents_dir=AGENTS_DIR, checkout=REPO_ROOT,
                                   service_paths=_service_paths, read_config=_diagnostic_config,
                                   validate=validate_config)


# ---- scheduled services (launchd + hermes cron) -----------------------
# Automates the manual steps in deployment/launchagents/README.md:
# render the placeholder templates, load the launchd agents, register
# the hermes cron jobs. Idempotent — already-loaded agents and existing
# cron names are skipped.

HERMES_HOME = os.path.expanduser("~/.hermes")
HERMES_PY = os.path.join(HERMES_HOME, "hermes-agent", "venv", "bin",
                         "python")
SCRIPTS_DIR = os.path.join(HERMES_HOME, "scripts")
AGENTS_DIR = os.path.expanduser("~/Library/LaunchAgents")
REPO_ROOT = REPO

# RESIDENT = KeepAlive drainers the updater quiesces/restarts itself;
# WATCHER = WatchPaths/StartInterval jobs — verified loaded, never keep-alive.
# local.mcs-health repeats the hermes cron health watch (CRON_JOBS, shared
# with standalone) so alerts still go out when hermes cron itself stalls
# (one long cron job blocks the rest); health_watch.py's flock and dedup
# state make the pair safe.
# install.sh-owned labels that must never enter MCS ownership (S5).
MANIFEST_PATH = os.path.join(HOME, "data", "service_manifest.json")
# the PATH every cron wrapper exports (deployment/scripts/*.sh) — launchd
# and hermes cron never see the login shell's PATH
LAUNCHD_PATH = os.pathsep.join([os.path.expanduser("~/.local/bin"),
                                "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
RECOVERY_DIR = os.path.expanduser("~/.mcs-recovery")
# whichever is loaded serves :8080 (see llamacpp_restart_if_idle.sh)
# = mcs_standalone.service.HEALTH_*: the standalone host's external watcher


class _SetupParser(JapaneseArgumentParser):
    """設定コマンド共通の、日本語のヘルプと引数エラー。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, add_help=False, **kwargs)
        self._positionals.title = "コマンド・必須の指定"
        self._optionals.title = "オプション"
        self.add_argument("-h", "--help", action="help", help="使い方を表示して終了します（変更しません）")

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, f"指定内容に誤りがあります。--helpでコマンドと入力形式を確認してください。詳細: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    ap = _SetupParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser(
        "init", help='質問に答えて初期設定を保存します（推奨 / 詳細、パスワードは非表示入力）',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='質問なしでの実行例（bash/zshの端末で実行）:\n  read -r -s MCS_SETUP_PASSWORD\n  export MCS_SETUP_PASSWORD\n  python3 mcs/ops/mcs_setup.py init --yes --login-id you@example.com --notify-target slack:C0CHANNELID --set self_posts=true\n  unset MCS_SETUP_PASSWORD\n最初のreadコマンドでMCSパスワードを非表示入力し、Enterを押してください。パスワードをコマンドへ直接書かず、環境変数MCS_SETUP_PASSWORDで渡します。実行後はunsetで削除します。\n--setの値はJSONです。壊れたconfig.jsonは通常停止します。--yesでは元のファイルをconfig.json.corrupt-<日時>へコピーします。1 MiB超・読取不能・FIFO・複数ハードリンクがある通常ファイルは退避せず停止します。コピーや保存に失敗した場合は表示された案内に従って状態を確認してください。親フォルダーは本人所有で、modeで本人以外の書き込みが許可されない必要があります。シンボリックリンクではmodeで本人以外のアクセスも許可しません。ACLは別途確認してください。')
    p.add_argument("--login-id", help="MCSのログインID")
    p.add_argument("--runtime-mode", choices=("hermes", "standalone"),
                   help='実行方法を指定します（省略すると現在の設定を保持）')
    p.add_argument("--recovery-python",
                   help='復旧専用Pythonの絶対パス（更新対象フォルダの外にあるもの）')
    p.add_argument("--notify-target",
                   help='通知先（例: slack:C0CHANNELID、discord:1234）')
    p.add_argument("--set", action="append", metavar="KEY=JSON",
                   help='設定キーとJSON値を指定します（繰り返し可能）。例: --set self_posts=true。文字列値には引用符が必要です')
    p.add_argument("--semantic-mode", choices=["auto", "off", "shadow", "assist", "enforce"],
                   help="意味解析: auto=ローカルで実行しJevキーがあれば外部確認、off=無効、shadow=比較、assist=支援、enforce=反映（Jev使用時は本文を外部送信）")
    p.add_argument("--project-ids", type=int, nargs="*", help="意味解析の対象プロジェクトID（空白区切り）")
    p.add_argument("--signals-notify", action=argparse.BooleanOptionalAction, help="アラートを通知します（--no-signals-notifyで無効）")
    p.add_argument("--self-org", dest="self_orgs", action="append",
                   metavar="NAME",
                   help='自施設名を手動指定します（通常はMCSから取得。複数はカンマ区切りまたは繰り返し指定）')
    p.add_argument("--self-professions", metavar="A,B",
                   help='自職種を手動指定します（通常はMCSから取得。複数はカンマ区切り）')
    p.add_argument("--plugin-profile", metavar="NAME",
                   help='Slack/Discordに接続するHermesの設定名（プロファイル）。省略すると既定の設定へ保存')
    p.add_argument("--plugin-user-ids", metavar="A,B",
                   help='通知カードを操作できるユーザーのID（複数はカンマ区切り）')
    p.add_argument("--plugin-role-ids", metavar="A,B",
                   help='通知カードの操作を許可するDiscordロールのID（Discordのみ）')
    p.add_argument("--plugin-chat-ids", metavar="A,B",
                   help='/mcsコマンドを受け付けるDiscordチャンネルID。Slackは通知先チャンネルに固定')
    p.add_argument("--plugin-project-ids", metavar="A,B",
                   help='閲覧・操作を許可するMCSプロジェクトID（複数はカンマ区切り）')
    p.add_argument("--yes", action="store_true",
                   help='質問せず、指定値と既存設定で実行します。壊れた設定は対応する場合に退避')
    p.set_defaults(fn=cmd_init)
    p = sub.add_parser("api-keys", help='外部解析や通知先の認証情報を非表示入力で設定します')
    def api_keys(_args):
        import credential_setup_menu
        try:
            cfg, original = _credential_config_snapshot()
            def current():
                try:
                    return _credential_config_snapshot()[1] == original
                except (OSError, ValueError, RecursionError):
                    return False
            def matches(snapshot, path, raw, stamp):
                identity = snapshot[0]
                return (os.path.abspath(path) == os.path.abspath(CONF_PATH) and snapshot[4] == raw
                        and tuple(identity[i] for i in (0, 1, 2, 5, 6, 7)) == stamp[0]
                        and hashlib.sha256(raw).digest() == stamp[1])
            def admission(path, raw, stamp):
                import config_edit
                _, snapshot = _credential_config_snapshot()
                if snapshot != original or not matches(snapshot, path, raw, stamp):
                    raise config_edit.ConfigConflict('config_changed')
            def on_saved(path, raw, stamp):
                nonlocal original
                _, snapshot = _credential_config_snapshot()
                if snapshot[1:4] != original[1:4] or not matches(snapshot, path, raw, stamp):
                    raise ValueError('config_save_unverified')
                original = snapshot
            return credential_setup_menu.run(HOME, cfg, current=current, admission=admission, on_saved=on_saved)
        except (OSError, ValueError, RecursionError):
            print('設定を読み取れないため、認証情報の設定を開始できません。設定を確認してください。')
            return 1
    p.set_defaults(fn=api_keys)
    p = sub.add_parser("fact-source",
                       help='解析結果の採用方法を設定します（legacy=従来、shadow=比較、canonical=検証済み結果）')
    p.add_argument("fact_source",
                   choices=["legacy", "shadow", "canonical"])
    p.add_argument("--gate-evidence",
                   help='人が正解を付けた評価の合格証拠JSON（canonicalへの変更に必須）')
    p.add_argument("--confirm-human", action="store_true", help="人が評価証拠を確認したことを明示します")
    p.add_argument("--reason", choices=["reviewed_sealed_holdout"], help="承認理由（未使用の評価データによる検証結果を確認済み）")
    p.set_defaults(fn=cmd_fact_source)
    p = sub.add_parser("jev-value",
                       help='Jevによる追加解析の効果を評価し、証拠レポートをJSONで保存します')
    p.add_argument("--cases", required=True,
                   help='評価用の完全合成ケースJSON（既存のextract_cases等から変更せず選択。実データは禁止）')
    p.add_argument("--out", required=True, help='評価レポートの保存先')
    p.add_argument("--deadline", type=float, default=120.0,
                   help='評価の制限時間（秒）')
    p.set_defaults(fn=cmd_jev_value)
    p = sub.add_parser("services",
                       help='選択した実行方法の常駐・定期処理を設定します（再実行可能）')
    p.add_argument("--dry-run", action="store_true",
                   help='変更予定だけを表示します（設定やサービスは変更しません）')
    p.set_defaults(fn=cmd_services, yes=True)
    p = sub.add_parser("slack-channels", help='Slackの患者情報先を保持して運用ログ先を準備します')
    p.add_argument("--discard-hold", action="store_true",
                   help='作成結果が不明・保留の準備記録を、人の確認と記録を伴って退避します（記録は削除しません）')
    p.add_argument("--request-id", help='退避する準備記録の request_id（data/slack-channel-setup.json の値）')
    p.add_argument("--confirm-human", action="store_true")
    p.add_argument("--reason")
    p.add_argument("--actor", default="local-human")
    p.add_argument("--command-id", help='同じ操作を再試行する場合の承認記録UUID')
    p.set_defaults(fn=cmd_slack_channels, yes=True)
    p = sub.add_parser("features", help='任意機能のセットアップ案内を表示するかを選びます（CSDCは現在既定で省略）')
    p.set_defaults(fn=cmd_features, yes=False)
    p = sub.add_parser("backup", help='暗号化外部バックアップのpolicyと定期実行設定を対話で作ります')
    p.set_defaults(fn=cmd_backup, yes=False)
    p = sub.add_parser("browser", help='専用Chromeを開き、本人がMCSへログインしたことを確認します')
    p.set_defaults(fn=cmd_browser, yes=True)
    p = sub.add_parser("accounts", help='MCSアカウント・管理者アカウント・スタッフアカウントの初期設定を案内します')
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--mcs-only", dest="account_mode", action="store_const", const="mcs-only",
                      help='Slackなどの通知だけの構成として、MCSアカウントだけを設定します')
    mode.add_argument("--local-staff", dest="account_mode", action="store_const", const="local-staff",
                      help='ローカル常駐画面の管理者・スタッフアカウントも設定します')
    p.add_argument("--staff-id", type=int, help='ログインリンクを発行する登録済み職員ID')
    p.add_argument("--skip-mcs", action="store_true", help='MCSアカウントの確認を省略します')
    p.set_defaults(fn=cmd_accounts, yes=False)
    p = sub.add_parser("check", help='必要な設定と動作条件を確認し、問題と対処方法を表示します')
    p.add_argument("--offline", action="store_true", help='外部サービスへ新しく問い合わせず、保存済みの結果だけで確認します')
    p.set_defaults(fn=cmd_check, yes=True)
    p = sub.add_parser("postinstall", help='初期設定後の動作確認を繰り返し、問題時はAIエージェント向け修正依頼を作ります')
    p.add_argument("--duration", type=float, default=600.0, help='確認を続ける最長時間（秒、既定600）')
    p.add_argument("--interval", type=float, default=60.0, help='確認の間隔（秒、既定60）')
    p.add_argument("--stable", type=int, default=2, help='正常終了に必要な連続正常回数（既定2）')
    p.add_argument("--once", action="store_true", help='1回だけ確認します')
    def postinstall(args):
        import postinstall_watch
        return postinstall_watch.run(home=HOME, repo=REPO_ROOT, duration=args.duration,
                                     interval=args.interval, stable=args.stable, once=args.once)
    p.set_defaults(fn=postinstall, yes=True)
    p = sub.add_parser("doctor", help='状態を読取り専用で診断します。未確認は正常扱いしません。設定の修正方法はcheckで確認')
    p.add_argument("--json", action="store_true", help='診断結果を機械処理用のJSONで表示します')
    p.add_argument("--share", action="store_true", help='設定値・患者件数を除いた共有用JSONを表示します。送信はしません')
    p.add_argument("--probe", action="append", choices=("llm", "services", "data"),
                   help='追加で確認する範囲（llm=AI、services=常駐処理、data=保存データ）。複数指定可能')
    p.set_defaults(fn=cmd_doctor, yes=True)
    import cloud_cli
    cloud_cli.add_parsers(sub)
    import config_edit
    config_edit.add_parsers(sub)
    import jev_model_setup
    jev_model_setup.add_parser(sub)
    import remote_access_setup
    remote_access_setup.add_parser(sub, cmd_services)
    return ap


def subcommands() -> frozenset[str]:
    """Return every subcommand name the setup parser registers."""
    action = next(a for a in build_parser()._actions
                  if isinstance(a, argparse._SubParsersAction))
    return frozenset(action.choices)


def main(argv: list[str] | None = None) -> int:
    if sys.version_info < (3, 14):
        print("設定ツールにはPython 3.14以上が必要です。install.shで導入したPythonを使ってください", file=sys.stderr)
        return 1
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (KeyboardInterrupt, EOFError):
        if args.cmd != "init":
            raise
        if getattr(args, "_config_saved", False):
            print("\n設定を中止しました。途中まで保存した設定は残っています。"
                  "初期設定をもう一度実行すると、保存済みの設定を保持して進められます。")
        elif getattr(args, "_config_publication_started", False):
            print("\n設定を中止しました。config.jsonの保存結果を確認できません。"
                  "認証情報や辞書の準備が済んでいる場合があります。現在の状態を確認してください。")
        elif getattr(args, "_init_side_effects_started", False):
            print("\n設定を中止しました。今回の変更は設定ファイルに保存していません。"
                  "認証情報や辞書の準備が済んでいる場合があります。現在の状態を確認してください。")
        else:
            print("\n設定を中止しました。今回の変更は設定ファイルに保存していません。"
                  "同じ操作で設定をやり直せます。")
        return 130


def _service_paths():
    return service_management.default_paths(root=HOME, checkout=REPO_ROOT,
        hermes_python=HERMES_PY, hermes_scripts_dir=SCRIPTS_DIR, agents_dir=AGENTS_DIR,
        recovery_dir=RECOVERY_DIR, manifest_path=MANIFEST_PATH, launchd_path=LAUNCHD_PATH)


def runtime_gate_errors(cfg, *, repair_recovery=False, update_repo=None, allow_runtime_migration=False):
    """Compatibility gate used by an older updater during runtime migration."""
    return service_runtime_gate.runtime_gate_errors(cfg, paths=_service_paths(),
        repair_recovery=repair_recovery, update_repo=update_repo,
        allow_runtime_migration=allow_runtime_migration)


def cmd_services(args):
    cfg = mcs_util.load_config_checked(missing_ok=True)
    if cfg is None:
        print("設定を読み取れないため、サービスは変更していません。設定を確認してください。")
        return 1
    dry = getattr(args, "dry_run", False)
    def note(message):
        print(("  [変更予定のみ] " if dry else "  ") + message)
    result = service_management.apply_services(cfg, paths=_service_paths(), dry_run=dry, note=note)
    if result.message is not None:
        print(result.message)
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())

"""Inspect and apply owned services while preserving verified partial membership and restart debt."""
from __future__ import annotations
import safe_io

from contextlib import suppress
from dataclasses import dataclass
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time

import lifecycle_io
import mcs_runtime
import mcs_util
import runtime_inspection
import service_contract as contract
import owned_process
import run_log_install
from mcs_config import remote_access, validate_notify
import scheduled_jobs
import service_launchd
import service_runtime_gate
import service_standalone
# The updater (mcs/ops/update/) and older updaters call these by their original names here.
from service_launchd import agent_reconcile, launchd_bootstrap  # noqa: F401
from service_runtime_gate import recovery_repair_pending, runtime_gate_errors, selected_python  # noqa: F401


@dataclass(frozen=True)
class ServicePaths:
    root: str
    checkout: str
    hermes_python: str
    hermes_runtime_home: str
    hermes_scripts_dir: str
    agents_dir: str
    recovery_dir: str
    manifest_path: str
    systemd_dir: str
    launchd_path: str
    platform: str
    uid: int


@dataclass(frozen=True)
class ServiceResult:
    exit_code: int
    message: str | None = None


def default_paths(*, root, checkout, hermes_python=None, hermes_runtime_home=None,
                  hermes_scripts_dir=None, agents_dir=None, recovery_dir=None,
                  manifest_path=None, systemd_dir=None, launchd_path=None,
                  platform=None, uid=None):
    hermes_home = os.path.expanduser("~/.hermes") if hermes_runtime_home is None else hermes_runtime_home
    return ServicePaths(str(root), str(checkout),
        os.path.join(hermes_home, "hermes-agent", "venv", "bin", "python") if hermes_python is None else hermes_python,
        hermes_home, os.path.join(hermes_home, "scripts") if hermes_scripts_dir is None else hermes_scripts_dir,
        os.path.expanduser("~/Library/LaunchAgents") if agents_dir is None else agents_dir,
        os.path.expanduser("~/.mcs-recovery") if recovery_dir is None else recovery_dir,
        os.path.join(root, "data", "service_manifest.json") if manifest_path is None else manifest_path,
        os.path.expanduser("~/.config/systemd/user") if systemd_dir is None else systemd_dir,
        os.pathsep.join([os.path.expanduser("~/.local/bin"), "/usr/bin", "/bin", "/usr/sbin", "/sbin"]) if launchd_path is None else launchd_path,
        sys.platform if platform is None else platform, os.getuid() if uid is None else uid)


def service_substitutions(cfg, *, paths):
    return contract.service_substitutions(cfg, root=paths.root, checkout=paths.checkout,
        standalone_runtime_home=service_runtime_gate._runtime_home(cfg, paths), hermes_runtime_home=paths.hermes_runtime_home,
        hermes_python=paths.hermes_python, recovery_dir=paths.recovery_dir)


def hermes_cli(exe: str, profile: str, *argv: str, input_text: str | None=None, deadline=None):
    """Public hermes CLI against a named profile ("" = launch/default).
    Returns the CompletedProcess, or None when the call can't run."""
    cmd = [exe] + (['-p', profile] if profile else []) + list(argv)
    if os.environ.get('MCS_TEST_SANDBOX') == '1' and argv[:1] == ('gateway',) and argv[1:2] and (argv[1] in contract.GATEWAY_LIFECYCLE_VERBS) and (os.path.exists(exe) or shutil.which(exe)):
        return subprocess.CompletedProcess(cmd, 126, '', 'refused under MCS_TEST_SANDBOX: gateway lifecycle')
    if deadline is not None:
        return lifecycle_io.run_bounded(cmd, timeout=30, input_text=input_text, deadline=deadline)
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30, input=input_text)
    except (OSError, subprocess.TimeoutExpired):
        return None


def inspect_cron(hermes: str) -> list[dict] | None:
    """Observe one bounded Hermes listing; unknown remains different from an empty list."""
    try:
        result = subprocess.run([hermes, "cron", "list", "--all"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return contract.parse_cron_listing(result.stdout, result.returncode)


def load_manifest(*, paths: ServicePaths) -> dict:
    return mcs_util.load_config(paths.manifest_path)

def save_manifest(manifest: dict, *, paths: ServicePaths) -> None:
    service_launchd.write_service_file(paths.manifest_path, json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True))

def scripts_dir(cfg=None, *, paths: ServicePaths):
    cfg = mcs_util.load_config() if cfg is None else cfg
    return mcs_runtime.scripts_dir(cfg, root=paths.root) if cfg.get('runtime_mode') == 'standalone' else paths.hermes_scripts_dir

def rendered_scripts(subs, *, paths: ServicePaths):
    """Yield (name, rendered body) for every deployment/scripts/*.sh —
    the single rendering path for both `services` and `check`."""
    src = os.path.join(paths.checkout, 'deployment', 'scripts')
    for name in sorted(os.listdir(src)):
        if not name.endswith('.sh'):
            continue
        yield (name, contract.render_script(Path(os.path.join(src, name)).read_text(encoding='utf-8'), subs))

def script_drift(*, paths: ServicePaths) -> tuple[list[str], list[str]]:
    """Deployed cron wrappers vs what `services` would render now. A
    checkout update without a `services` rerun leaves stale wrappers
    running (2026-09 incident: the old night filter in mcs_check.sh
    turned a delayed tick into a no-op and unread polling gapped past
    the session limit) — drift is an error, absence only a warning."""
    drifted, missing = ([], [])
    directory = scripts_dir(paths=paths)
    try:
        subs = service_substitutions(mcs_util.load_config(), paths=paths)
    except run_log_install.LogInstallError as e:
        return ([service_runtime_gate.log_helper_problem(e, paths=paths) + '定期処理のファイル比較は行っていません'], [])
    except ValueError as e:
        return ([f'設定に問題があります: {e}。定期処理のファイル比較は行っていません'], [])
    for name, body in rendered_scripts(subs, paths=paths):
        try:
            cur = Path(directory, name).read_text(encoding='utf-8')
        except OSError:
            missing.append(name)
            continue
        if cur != body:
            drifted.append(name)
    errors = [f'配備済みの定期処理が配布版と異なります（{directory}）: ' + ', '.join(drifted) + ' — `mcs_setup.py services`で同期してください'] if drifted else []
    warnings = [f'定期処理が{directory}に未配備です: ' + ', '.join(missing) + ' — `mcs_setup.py services`を実行してください'] if missing else []
    return (errors, warnings)

def sync_scripts(subs, manifest, note, dry, directory=None, *, paths: ServicePaths) -> None:
    """Stage 1: cron wrapper scripts -> ~/.hermes/scripts, or ~/.mcs/scripts
    in standalone mode (atomic)."""
    directory = directory or scripts_dir(paths=paths)
    for name, body in rendered_scripts(subs, paths=paths):
        dst = os.path.join(directory, name)
        manifest['scripts'].append({'name': name, 'sha256': contract.content_digest(body)})
        cur = None
        with suppress(OSError):
            cur = Path(dst).read_text(encoding='utf-8')
        if cur == body:
            note(f'定期処理{name}: 最新の内容です')
            continue
        note(f'定期処理{name}: {dst}に保存します')
        if not dry:
            os.makedirs(directory, mode=448, exist_ok=True)
            service_launchd.write_service_file(dst, body, 493)

def desired_agents(subs, cfg, *, paths: ServicePaths) -> dict[str, str]:
    """label -> rendered plist from the repo launchagents templates. The
    standalone runtime is one supervised host whose own scheduler runs
    every job (mcs_standalone.runtime), so no per-job agent exists."""
    pdir = os.path.join(paths.checkout, 'deployment', 'launchagents')
    out = {}
    for label in contract.desired_agent_labels(cfg):
        out[label] = contract.render_agent(Path(pdir, label + '.plist').read_text(encoding='utf-8'), subs)
    return out

def _converge_agent(label, body, manifest, note, dry, *, paths: ServicePaths, stale=False) -> int:
    """Write one rendered agent and converge its loaded state; 1 when it could not be loaded.
    `stale`: the loaded job is known to run other settings than `body`, so it reloads even when the plist matches."""
    dst = os.path.join(paths.agents_dir, label + '.plist')
    try:
        cur = Path(dst).read_text(encoding='utf-8')
    except OSError:
        cur = None
    changed = cur != body
    if changed:
        note(f'常駐処理{label}: {dst}に設定を保存します')
        if not dry:
            service_launchd.write_service_file(dst, body)
    loaded = True
    if changed or stale or not service_launchd.agent_loaded(label, paths=paths):
        outcome = service_launchd.agent_reconcile(label, dst, note, dry, paths=paths)
        loaded = bool(outcome)
        if outcome is False and changed and not dry:
            # Only an unverifiable pre-state can hide a stale job: put back
            # what was on disk so the pending reload stays visible next run
            # and the job keeps its launchd registration. A refused plist
            # can never start, so it goes back too — while a post-bootstrap
            # verify flake keeps the new file: a loaded job already runs it.
            if cur is None:
                with suppress(OSError):
                    os.unlink(dst)
            else:
                service_launchd.write_service_file(dst, cur)
    else:
        note(f'常駐処理{label}: 読み込み済みです')
    manifest['agents'].append({'label': label, 'sha256': contract.content_digest(body), 'loaded': loaded})
    return 0 if loaded else 1

def sync_remote_access(subs, cfg, manifest, note, dry, *, paths: ServicePaths) -> int:
    """The resident patient workspace beside either runtime, only on a Mac `mcs setup remote` set up."""
    label = contract.REMOTE_ACCESS_LABEL
    if paths.platform != 'darwin':
        return 0
    if not remote_access(cfg):
        return retire_agents({label}, note, dry, paths=paths)
    template = Path(paths.checkout, 'deployment', 'launchagents', label + '.plist').read_text(encoding='utf-8')
    # The agent reads its settings, the route file's content and its code only at start: their digest in the
    # plist makes a change to any of them (an update, a rollback) reload it.
    settings = remote_access(cfg)
    digest = hashlib.sha256(json.dumps(settings, sort_keys=True).encode())
    if settings.get('route_settings'):
        try:
            digest.update(safe_io.read_regular_nofollow(settings['route_settings'], 1024 * 1024, ValueError))
        except (OSError, ValueError):
            pass
    _sources_digest(digest, paths.checkout, mcs_runtime.LOCAL_CHAT_SOURCE_DIRS)
    settings = digest.hexdigest()[:16]

    def runs_other_settings():
        loaded = loaded_remote_settings(paths=paths)
        return loaded is not None and loaded != settings

    # A reload handed to the waiter (the old job was still draining) leaves the plist current while the old job
    # runs on: the loaded job's own settings, not the plist, decide whether this run reloads it again.
    status = _converge_agent(label, contract.render_agent(template, subs | {'REMOTE_ACCESS': settings}), manifest,
                             note, dry, paths=paths, stale=runs_other_settings())
    if not dry and runs_other_settings():
        note(f'  常駐処理{label}: 以前の設定の処理がまだ動いています。終了後の読み込み直しを待っています'
             '（次の services でも確かめます）')
        manifest['agents'][-1]['loaded'] = False
    return status


def _sources_digest(digest, checkout, dirs) -> None:
    """Fold every file under ``dirs`` (path and content; caches and dotfiles skipped) into ``digest``."""
    for source in dirs:
        top = os.path.join(checkout, source)
        for base, subdirs, files in os.walk(top):
            subdirs[:] = sorted(d for d in subdirs if d != '__pycache__' and not d.startswith('.'))
            for name in sorted(f for f in files if not f.startswith('.')):
                path = os.path.join(base, name)
                digest.update(os.path.relpath(path, checkout).encode() + b'\0')
                try:
                    limit = 16 * 1024 * 1024
                    raw = safe_io.read_regular_nofollow(path, limit, OSError)
                    if len(raw) > limit:
                        raise OSError('source_file_too_large')
                    digest.update(raw)
                except OSError:
                    digest.update(b'\0unreadable')


def loaded_remote_settings(*, paths: ServicePaths) -> str | None:
    """The settings digest the loaded resident workspace started with; None when launchd does not say."""
    listed = lifecycle_io.run_bounded(['launchctl', 'print', f'gui/{paths.uid}/{contract.REMOTE_ACCESS_LABEL}'],
                                      timeout=10)
    if listed.returncode != 0:
        return None
    found = re.search(r'^\s*MCS_REMOTE_ACCESS_SETTINGS => (\S+)\s*$', listed.stdout or '', re.M)
    return found.group(1) if found else None

def sync_agents(subs, manifest, note, dry, cfg=None, keep=frozenset(), *, paths: ServicePaths) -> int:
    """Stage 2: launchd agents (macOS only) — converge content AND
    loaded state; retire owned-but-undesired agents from our naming
    space only, never install.sh-owned labels (S5)."""
    if paths.platform != 'darwin':
        note('macOS以外のため、launchdの常駐設定は行いません')
        return 0
    desired = desired_agents(subs, mcs_util.load_config() if cfg is None else cfg, paths=paths)
    problems = sum(_converge_agent(label, body, manifest, note, dry, paths=paths) for label, body in desired.items())
    installed = {p[:-6] for p in os.listdir(paths.agents_dir) if p.endswith('.plist')} if os.path.isdir(paths.agents_dir) else set()
    return problems + retire_agents({label for label in installed if contract.owns_agent(label)} - set(desired) - set(keep), note, dry, paths=paths)

def retire_agents(labels, note, dry, *, paths: ServicePaths) -> int:
    """Bootout + remove installed MCS-owned agents in `labels`."""
    if paths.platform.startswith('linux') and contract.STANDALONE_LABEL in labels:
        path = service_standalone.standalone_service_path(paths=paths)
        if not os.path.exists(path):
            return service_standalone.retire_standalone_health(note, dry, paths=paths)
        note('独立動作の常駐処理: 自動起動を無効にして停止します')
        if dry:
            return service_standalone.retire_standalone_health(note, dry, paths=paths)
        if lifecycle_io.run_bounded(['systemctl', '--user', 'disable', '--now', contract.STANDALONE_UNIT]).returncode:
            return 1
        state = lifecycle_io.run_bounded(['systemctl', '--user', 'is-active', '--quiet', contract.STANDALONE_UNIT])
        if state.returncode not in (3, 4):
            note('独立動作の常駐処理: 停止を確認できないため、設定ファイルを保持します')
            return 1
        try:
            os.unlink(path)
        except OSError:
            return 1
        return int(lifecycle_io.run_bounded(['systemctl', '--user', 'daemon-reload']).returncode != 0) + service_standalone.retire_standalone_health(note, dry, paths=paths)
    if paths.platform != 'darwin' or not os.path.isdir(paths.agents_dir):
        return 0
    problems = 0
    uid = paths.uid
    for label in sorted(labels):
        path = os.path.join(paths.agents_dir, label + '.plist')
        if not contract.owns_agent(label) or not os.path.exists(path):
            continue
        note(f'常駐処理{label}: 現在の設定では不要なため、停止して設定を削除します')
        if not dry:
            lifecycle_io.run_bounded(['launchctl', 'bootout', f'gui/{uid}/{label}'])
            if not service_launchd.agent_absent(label, paths=paths):
                note(f'  常駐処理{label}: 稼働中または停止を確認できないため、設定ファイルを保持します')
                problems += 1
                continue
            try:
                os.unlink(path)
            except OSError:
                problems += 1
    return problems

def verify_cron_after(hermes, created, owned_scripts, desired_scripts,
                      manifest, note, jobs=None):
    after = inspect_cron(hermes)
    outcome = contract.confirm_cron(created, owned_scripts, desired_scripts,
        manifest["cron"], after, scheduled_jobs.CRON_JOBS if jobs is None else jobs)
    if outcome["unverifiable"]:
        note("定期処理: 変更後の状態を確認できないか、同じ処理が重複・不足しています。servicesを再実行してください")
    if outcome["surviving_scripts"]:
        note("定期処理: 削除後も不要な処理が残っています（" + ", ".join(outcome["surviving_scripts"]) + ")")
    if outcome["persist_ownership"]:
        manifest["cron"] = outcome["cron"]
    return outcome["problems"], outcome["persist_ownership"]


def sync_cron(prev, hermes, manifest, note, dry, jobs=None):
    """Execute a pure one-observation cron plan and publish only proved ownership."""
    jobs = scheduled_jobs.CRON_JOBS if jobs is None else jobs
    plan = contract.plan_cron(prev, jobs, inspect_cron(hermes))
    if plan["unverifiable"]:
        note("定期処理: 登録一覧を読み取れないため、登録内容は変更していません")
        return 1, False
    if plan["duplicates"]:
        note("定期処理: 同じ処理が重複しています。処理IDを手動で確認・整理してください "
             f"({', '.join(plan['duplicates'])}）。続いてservicesを再実行してください")
        return 1, False
    problems, mutated, created = 0, False, []
    for action in plan["actions"]:
        kind, entry, script = action["kind"], action["entry"], action["script"]
        if kind == "remove":
            note(f"定期処理'{entry.get('name', script)}': 現在の設定では不要なため、削除します（ID: {entry['id']}）")
            mutated = True
            if not dry:
                result = lifecycle_io.run_bounded([hermes, "cron", "remove", entry["id"]])
                if result.returncode != 0:
                    note(f"  削除に失敗しました。処理の一覧を確認してください: {(result.stderr or result.stdout).strip()}")
                    problems += 1
            continue
        name, schedule = action["name"], action["schedule"]
        if kind == "collision":
            note(f"定期処理'{name}': 同名の処理がありますが、実行ファイルが{script}ではないか読み取れません。追加していません。`hermes cron list --all`で確認して修正してください")
            problems += 1
            continue
        if kind == "create":
            note(f"定期処理'{name}': 登録します（実行間隔 {schedule} → {script}）")
            mutated = True
            if not dry:
                result = lifecycle_io.run_bounded([hermes, "cron", "create", schedule, "--name", name,
                                                 "--script", script, "--no-agent", "--deliver", "local"])
                if result.returncode != 0:
                    note(f"  登録に失敗しました。処理の一覧を確認してください: {(result.stderr or result.stdout).strip()}")
                    problems += 1
                    continue
                created.append(script)
            manifest["cron"].append({"name": name, "schedule": schedule, "script": script})
            continue
        if kind == "edit":
            note(f"定期処理'{name}': 実行間隔を変更します {action['current_schedule']} -> {schedule}")
            mutated = True
            if not dry:
                result = lifecycle_io.run_bounded([hermes, "cron", "edit", entry["id"], "--schedule", schedule])
                if result.returncode != 0:
                    note(f"  変更に失敗しました。処理の一覧を確認してください: {(result.stderr or result.stdout).strip()}")
                    problems += 1
        else:
            note(f"定期処理'{name}': 登録済みです")
        if entry.get("state") not in (None, "active"):
            # Never resumed automatically: an operator may have stopped it on purpose.
            note(f"  注意: 定期処理'{name}'はHermes側で停止中（{entry['state']}）のため実行されません。"
                 f"意図した停止でなければ`hermes cron list --all`で確認し、再開してください（ID: {entry['id']}）")
        manifest["cron"].append({"name": name, "schedule": schedule, "script": script, "id": entry["id"]})
    persist = False
    if mutated and not dry:
        extra, persist = verify_cron_after(hermes, created, plan["owned_scripts"], plan["desired_scripts"],
                                           manifest, note, jobs)
        problems += extra
    return problems, persist


def sync_gateway(cfg, hermes, note, dry) -> int:
    """Stage 4: hermes gateway — needed for either interactive
    transport (Discord interactions / Slack socket mode); `gateway
    install` creates the launchd service hermes owns."""
    ntf = cfg.get('notify') if isinstance(cfg, dict) else None
    if cfg.get('runtime_mode') == 'standalone' or not (isinstance(ntf, dict) and ntf.get('interactive') in ('discord', 'slack')):
        return 0
    r = hermes_cli(hermes, '', 'gateway', 'status')
    up = bool(r and r.returncode == 0 and ('supervised' in (r.stdout or '')))
    if up:
        note('接続サービス: 常駐管理されています')
        return 0
    if dry:
        note('接続サービス: 常駐設定を導入して起動します')
        return 0
    for sub in ('install', 'start'):
        r = hermes_cli(hermes, '', 'gateway', sub)
        if not (r and r.returncode == 0):
            detail = (r.stderr or r.stdout).strip() if r else 'no response'
            note(f'接続サービスの{sub}操作に失敗しました。稼働状態を確認してください: {detail}')
            return 1
    note('接続サービス: 常駐設定の導入と起動が完了しました')
    return 0


def _known_cron_scripts() -> set:
    """Cron wrapper names MCS owns (read at call time); mcs_recover is not cron."""
    return {script for _, _, script in scheduled_jobs.CRON_JOBS} | {'mcs_offsite.sh'}


def retire_previous_runtime(prev, desired_mode, note, dry, *, paths: ServicePaths):
    """Stop only the previous manifest's owned jobs before switching runtimes."""
    if not prev or prev.get('runtime_mode', 'hermes') == desired_mode:
        return 0
    if prev.get('runtime_mode') == 'standalone':
        return 0
    labels = {row.get('label') for row in prev.get('agents', []) if isinstance(row, dict)} & set(contract.AGENT_LABELS)
    scripts = {row.get('script') for row in prev.get('cron', []) if isinstance(row, dict)} & _known_cron_scripts()
    if dry:
        note('以前のHermes経由のMCS処理を停止します: ' + ', '.join(sorted(labels | scripts)))
        return 0
    # Observe the cron side before stopping anything: an unknown listing must
    # leave the previous runtime whole, not half retired with nothing started.
    if scripts:
        exe = mcs_util.hermes_exe(mcs_util.load_config())
        entries = inspect_cron(exe)
        if entries is None:
            note('以前のHermes定期処理の状態を確認できないため、以前の処理を停止せず、新しい処理も起動していません')
            return 1
    for label in sorted(labels):
        lifecycle_io.run_bounded(['launchctl', 'bootout', f'gui/{paths.uid}/{label}'])
        if not service_launchd.agent_absent(label, paths=paths):
            note(f'以前の常駐処理{label}: 停止を確認できないため、新しい処理は起動していません')
            return 1
        with suppress(FileNotFoundError):
            os.unlink(os.path.join(paths.agents_dir, label + '.plist'))
    if scripts:
        for entry in entries:
            if entry.get('script') in scripts:
                if lifecycle_io.run_bounded([exe, 'cron', 'remove', entry['id']]).returncode:
                    return 1
        after = inspect_cron(exe)
        if after is None or any((row.get('script') in scripts for row in after)):
            return 1
    return 0


def record_llm_slots(manifest, note, *, paths: ServicePaths) -> None:
    """Stage 5 (T19): record the selected/rollback backend slot counts
    and the checked-in plist's -np so drift between the deployed width
    and the code-side selection is visible in the snapshot."""
    try:
        import local_llm
        plist_np = None
        src = os.path.join(paths.checkout, 'deployment', 'launchagents', 'ai.mcs.llamaserver.plist')
        m = re.search('<string>-np</string><string>(\\d+)</string>', Path(src).read_text(encoding='utf-8'))
        plist_np = int(m.group(1)) if m else None
        manifest['llm_slots'] = {'selected': local_llm.SLOT_COUNT, 'rollback': local_llm.ROLLBACK_SLOT_COUNT, 'plist_np': plist_np, 'consistent': plist_np == local_llm.SLOT_COUNT}
        if plist_np != local_llm.SLOT_COUNT:
            note(f'注意: AIの常駐設定の同時処理枠（-np={plist_np}）が、選択した{local_llm.SLOT_COUNT}枠と一致しません。測定して選んだ設定に合わせてください')
    except Exception as e:
        note(f'AIの同時処理枠を管理記録へ保存できません（{type(e).__name__}: {e}）')

def apply_services(cfg, *, paths: ServicePaths, dry_run=False, note):
    dry = dry_run
    message = None
    try:
        selected_mode = mcs_runtime.mode(cfg)
    except ValueError:
        message = '常駐設定: 実行方法が不正です。hermesかstandaloneを指定してください。変更していません'
        return ServiceResult(1, message)
    try:
        subs = service_substitutions(cfg, paths=paths)
        if not dry:
            subs['RUN_LOG_HELPER'] = run_log_install.helper_path(
                paths.root, paths.recovery_dir, require_installed=True)
    except run_log_install.LogInstallError:
        return ServiceResult(1, '常駐設定: ログ処理プログラムの配置を確認できません。'
            '既存の常駐設定は変更していません。導入時の省略オプションを維持して'
            'install.shを実行し、ログ処理プログラムの準備を完了してください')
    except ValueError as e:
        message = f'常駐設定: 設定に問題があります。修正して再実行してください: {e}。変更していません'
        return ServiceResult(1, message)
    problems = 0
    persist_partial = False
    prev = load_manifest(paths=paths)
    manifest = {'v': 1, 'at': time.time(), 'runtime_mode': selected_mode, 'python': subs['PYTHON'], 'scripts': [], 'agents': [], 'cron': []}
    why = service_runtime_gate.standalone_py_problem(cfg, paths=paths) if selected_mode == 'standalone' else service_runtime_gate.hermes_py_problem(paths=paths)
    if why:
        message = f'常駐設定: {why}。設定ファイルは作成していません。' + service_runtime_gate.install_fix('手順2で独立動作のPython環境を再構築' if selected_mode == 'standalone' else '手順2でHermesのPython環境を再構築', paths=paths) + '。続いてservicesを再実行してください'
        return ServiceResult(1, message)
    runtime_errors = service_runtime_gate.runtime_gate_errors(cfg, repair_recovery=True, paths=paths)
    if runtime_errors:
        message = '常駐設定: 実行環境に問題があります。導入時のPythonと復旧監視の設定を確認してください。詳細: ' + '; '.join(runtime_errors) + '。変更していません'
        return ServiceResult(1, message)
    if service_runtime_gate.sync_recovery(cfg, note, dry, paths=paths):
        return ServiceResult(1, message)
    if selected_mode == 'standalone' and not prev and os.path.lexists(paths.manifest_path):
        # An existing but unreadable record may list Hermes cron jobs this switch
        # must retire; stop for a human instead of leaving both runtimes (IA-047).
        return ServiceResult(1, '常駐設定: 管理記録を読み取れないため、以前の定期処理を確実に止められません。'
                             '変更していません。管理記録（' + paths.manifest_path + '）を確認し、担当者に相談してください')
    if retire_previous_runtime(prev, selected_mode, note, dry, paths=paths):
        return ServiceResult(1, message)
    if selected_mode == 'standalone' and retire_agents(set(contract.AGENT_LABELS) - {contract.HEALTH_LABEL}, note, dry, paths=paths):
        # Hermes-only agents never belong to the host; a missing or stale manifest
        # must not leave them running beside it.
        return ServiceResult(1, message)
    sync_scripts(subs, manifest, note, dry, paths=paths)
    if selected_mode == 'standalone':
        problems += service_standalone.sync_standalone_service(manifest, note, dry, paths=paths)
        if not problems:
            problems += service_standalone.sync_standalone_health(manifest, note, dry, paths=paths)
        problems += sync_remote_access(subs, cfg, manifest, note, dry, paths=paths)
        record_llm_slots(manifest, note, paths=paths)
        if not dry and (not problems):
            try:
                save_manifest(manifest, paths=paths)
            except OSError:
                note('独立動作の管理記録を保存できません。保存先の権限と空き容量を確認してください')
                problems += 1
        return ServiceResult(1 if problems else 0, message)
    hermes = mcs_util.hermes_exe(cfg)
    cron_labels = frozenset((contract.cron_label(script) for _, _, script in scheduled_jobs.configured_cron_jobs(cfg)))
    problems += sync_agents(subs, manifest, note, dry, cfg, cron_labels | {contract.STANDALONE_LABEL, contract.REMOTE_ACCESS_LABEL}, paths=paths)
    problems += sync_remote_access(subs, cfg, manifest, note, dry, paths=paths)
    flags_failed = False
    if not dry and isinstance(cfg.get('notify'), dict) and (not validate_notify(cfg['notify'])):
        try:
            import notify_spool
            notify_spool.ensure_dirs(os.path.join(paths.root, 'data'))
            notify_spool.publish_flags(cfg, os.path.join(paths.root, 'data'))
        except Exception as e:
            note(f'通知設定を保存できません（{type(e).__name__}: {e}）。servicesを再実行してください')
            flags_failed = True
    if not runtime_inspection.executable_available(hermes):
        note(f'定期処理: Hermesコマンドが見つからないため設定を見送りました（{hermes}）')
        problems += 1
    else:
        cron_problems, persist_partial = sync_cron(prev, hermes, manifest, note, dry, jobs=scheduled_jobs.configured_cron_jobs(cfg))
        problems += cron_problems
        retire_problems = 0
        if not cron_problems:
            retire_problems = retire_agents(cron_labels | {contract.STANDALONE_LABEL}, note, dry, paths=paths)
            problems += retire_problems
        switching = prev.get('runtime_mode') == 'standalone' or prev.get('gateway_restart_pending') is True
        blocked = bool(cron_problems or retire_problems)
        if not switching or not blocked:
            problems += sync_gateway(cfg, hermes, note, dry)
        restarted = False
        if switching and (not blocked) and flags_failed:
            note('接続サービス: 通知設定の保存が完了するまで再起動を保留します')
        elif switching and (not blocked):
            note('接続サービス: 独立動作からHermes経由に戻したため再起動します')
            if not dry:
                r = hermes_cli(hermes, '', 'gateway', 'restart')
                restarted = bool(r and r.returncode == 0)
                if not restarted:
                    note('  接続サービスの再起動に失敗しました。`hermes gateway restart`で再実行してください')
                    problems += 1
        if switching and (not restarted):
            manifest['gateway_restart_pending'] = True
    record_llm_slots(manifest, note, paths=paths)
    if not dry and (not problems or persist_partial):
        try:
            save_manifest(manifest, paths=paths)
            note(f'管理記録の保存先: {paths.manifest_path}')
        except OSError as e:
            note(f'管理記録を保存できません。保存先の権限と空き容量を確認してください: {e}')
            problems += 1
    return ServiceResult(1 if problems or flags_failed else 0, message)


def retire_to_snapshot(desired: dict, *, cfg, paths: ServicePaths) -> list[str]:
    """Delete owned-but-undesired cron jobs + agents. Recreation is
    left to `services` (old code re-renders content)."""
    problems = []
    if cfg.get('runtime_mode') == 'standalone':
        return []
    if cfg.get('runtime_mode', 'hermes') != 'hermes':
        return ['runtime_mode_unverifiable']
    desired = {} if desired is None else desired
    if not isinstance(desired, dict):
        return ['service_snapshot_invalid']
    for section, key in (('cron', 'script'), ('agents', 'label')):
        rows = desired.get(section, [])
        if not isinstance(rows, list) or any((not isinstance(row, dict) or (row.get(key) is not None and (not isinstance(row[key], str))) for row in rows)):
            return ['service_snapshot_invalid']
    hermes = mcs_util.hermes_exe(cfg)
    desired_cron = {d.get('script') or '': d for d in desired.get('cron', [])}
    known_scripts = _known_cron_scripts()
    current = {}
    try:
        fd = os.open(paths.manifest_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with safe_io.fdopen_owned(fd, 'rb') as manifest:
            st = os.fstat(manifest.fileno())
            if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and (stat.S_IMODE(st.st_mode) == 384) and (st.st_size <= 262144):
                current = json.loads(manifest.read(262145))
    except (OSError, ValueError, RecursionError):
        pass
    evidence = list(desired_cron.values())
    if isinstance(current, dict) and isinstance(current.get('cron'), list):
        evidence += current['cron']
    desired_paths = {os.path.normpath(os.path.join(paths.hermes_scripts_dir, script)) for script in desired_cron if script}
    if runtime_inspection.executable_available(hermes):
        try:
            entries = inspect_cron(hermes)
            if entries is None:
                problems.append('cron_list_unverifiable')
            for entry in entries or []:
                jid = entry['id']
                script = (entry.get('script') or '').strip()
                actual = os.path.normpath(os.path.join(paths.hermes_scripts_dir, script))
                owned = any((isinstance(row, dict) and row.get('id') == jid and isinstance(row.get('script'), str) and row['script'] and (actual == os.path.normpath(os.path.join(paths.hermes_scripts_dir, row['script']))) for row in evidence))
                owned |= os.path.isabs(script) and os.path.basename(script) in known_scripts and (actual == os.path.join(paths.hermes_scripts_dir, os.path.basename(script)))
                if script and owned and (actual not in desired_paths):
                    rr = owned_process.run_owned([hermes, 'cron', 'remove', jid], timeout=30, environment=dict(os.environ))
                    if rr.returncode != 0:
                        problems.append(f'cron_remove_failed:{script}')
        except (OSError, subprocess.TimeoutExpired):
            problems.append('cron_list_unverifiable')
    else:
        problems.append('cron_list_unverifiable')
    desired_agents = {a.get('label') for a in desired.get('agents', [])}
    current_agents = set(contract.desired_agent_labels(cfg))
    for path in glob.glob(os.path.join(paths.agents_dir, '*.plist')):
        label = os.path.basename(path)[:-6]
        if not contract.owns_agent(label):
            continue
        if label not in desired_agents and label not in current_agents:
            lifecycle_io.run_bounded(['launchctl', 'bootout', f'gui/{paths.uid}/{label}'], timeout=10)
            stopped = lifecycle_io.run_bounded(['launchctl', 'print', f'gui/{paths.uid}/{label}'], timeout=10)
            if getattr(stopped, 'returncode', None) != 113:
                problems.append(f'agent_retirement_unverifiable:{label}')
                continue
            with suppress(OSError):
                os.unlink(path)
    return problems



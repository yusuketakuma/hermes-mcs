"""選択中と配備済みの実行環境・復旧監視の安全確認と修復、定期処理の実行環境の診断。"""
from __future__ import annotations

from contextlib import suppress
import fcntl
from html import escape as xml_escape
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import stat
import time
from typing import TYPE_CHECKING

import lifecycle_io
import mcs_runtime
import mcs_util
import runtime_inspection
import run_log_install
import safe_io
import scheduled_jobs
import service_contract as contract
import service_launchd
import service_standalone
from mcs_config import recovery_python_problem

if TYPE_CHECKING:
    from service_management import ServicePaths


def _runtime_home(cfg, paths):
    return mcs_runtime.runtime_home(cfg, root=paths.root) if cfg.get("runtime_mode") == "standalone" else paths.hermes_runtime_home


def recovery_owned(*, paths: ServicePaths) -> bool:
    """Existing private tool, repo pointer and exact command prove ownership."""
    try:
        root = Path(paths.recovery_dir)
        st = root.lstat()
        if root.resolve() != root or not stat.S_ISDIR(st.st_mode) or st.st_uid != paths.uid or (stat.S_IMODE(st.st_mode) != 448):
            return False
        contents = {}
        for name, path, mode in (('tool', root / 'mcs_recover.py', 448), ('pointer', root / 'repo_path', 384), ('plist', Path(paths.agents_dir, f'{contract.RECOVERY_LABEL}.plist'), 384)):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with safe_io.fdopen_owned(fd, 'rb') as stream:
                st = os.fstat(stream.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_uid != paths.uid or stat.S_IMODE(st.st_mode) != mode or (st.st_size > 1048576):
                    return False
                contents[name] = stream.read(1048577)
        if Path(contents['pointer'].decode().strip()).resolve() != Path(paths.checkout).resolve():
            return False
        plist = plistlib.loads(contents['plist'])
        if not isinstance(plist, dict):
            return False
        argv = plist.get('ProgramArguments')
        if (plist.get('Label') != contract.RECOVERY_LABEL or not isinstance(argv, list)
                or runtime_inspection.recovery_executable(plist) is None):
            return False
        if len(argv) == 3:
            return argv[1:] == [str(root / 'mcs_recover.py'), '--if-stale']
        # The parser checks the complete wrapper shape and Python identity.
        # Ownership additionally binds its data, tool and verified private helper.
        return (len(argv) == 10 and argv[1] == '-I'
                and argv[5] == str(Path(paths.root, 'data'))
                and argv[8] == str(root / 'mcs_recover.py')
                and argv[2] == run_log_install.verify_installed_helper(
                    paths.root, paths.recovery_dir, argv[2]))
    except (OSError, ValueError, TypeError, RuntimeError):
        return False


def runtime_gate_errors(cfg, *, repair_recovery=False, update_repo=None, allow_runtime_migration=False, paths: ServicePaths, deadline=None) -> list[str]:
    """Refuse mutations on unsafe selected or explicitly deployed runtimes."""
    errors = []
    probe_args = {} if deadline is None else {"deadline": deadline}
    try:
        contract.service_config_substitutions(cfg)
        python = selected_python(cfg, paths=paths)
    except ValueError as e:
        errors.append(f'config: {e}')
    else:
        why = mcs_runtime.runtime_problem(runtime_inspection.probe_python(python, **probe_args), allow_runtime_migration=allow_runtime_migration)
        if why:
            errors.append('selected_runtime: ' + why)
    explicit = 'recovery_python' in cfg
    desired = runtime_inspection.recovery_python(cfg)
    desired_problem = None
    if explicit:
        desired_problem = recovery_python_problem(desired, update_repo, checkout=paths.checkout) or mcs_runtime.runtime_problem(runtime_inspection.probe_python(desired, **probe_args), recovery=True)
        if desired_problem:
            errors.append('desired_recovery_runtime: ' + desired_problem)
    if os.path.lexists(os.path.join(paths.agents_dir, f'{contract.RECOVERY_LABEL}.plist')):
        why = mcs_runtime.runtime_problem(runtime_inspection.recovery_runtime(os.path.join(paths.agents_dir, f'{contract.RECOVERY_LABEL}.plist'), checkout=paths.checkout, **probe_args), recovery=True)
        try:
            actual = runtime_inspection.recovery_executable(runtime_inspection.read_recovery_plist(
                os.path.join(paths.agents_dir, f'{contract.RECOVERY_LABEL}.plist')))
        except (OSError, ValueError, TypeError):
            actual = None
        if actual is not None:
            why = recovery_python_problem(actual, update_repo, checkout=paths.checkout) or why
        repair = repair_recovery and explicit and (actual != desired) and (not desired_problem) and recovery_owned(paths=paths)
        if explicit and actual != desired and (not repair):
            errors.append('recovery_runtime: desired/deployed selection drift')
        if why and (not repair):
            errors.append('recovery_runtime: ' + why)
    return errors


def recovery_repair_pending(cfg, *, paths: ServicePaths) -> bool:
    """An explicit selection differs from the deployed watchdog command."""
    path = os.path.join(paths.agents_dir, f'{contract.RECOVERY_LABEL}.plist')
    if 'recovery_python' not in cfg or not os.path.lexists(path):
        return False
    try:
        return runtime_inspection.recovery_executable(runtime_inspection.read_recovery_plist(path)) != runtime_inspection.recovery_python(cfg)
    except (OSError, ValueError, TypeError):
        return True


def update_parent_holds_locks(data: Path) -> bool:
    """True only in the update's post-merge child: the parent apply keeps
    update.lock and run.lock, and spawned it with the journal's sha as
    handshake token (mcs_update._UPDATE_PM_ENV)."""
    token = os.environ.get('_MCS_UPDATE_PM')
    try:
        applying = safe_io.read_json_nofollow(data / 'update_state.json', 16 * 1024 * 1024).get('applying')
    except (OSError, ValueError, AttributeError):
        return False
    return bool(token) and isinstance(applying, dict) and (applying.get('sha') == token)


def sync_recovery(cfg, note, dry, *, paths: ServicePaths) -> int:
    """Change only an owned, quiescent installed watchdog; never enable a missing one."""
    path = Path(paths.agents_dir, f'{contract.RECOVERY_LABEL}.plist')
    if 'recovery_python' not in cfg or not os.path.lexists(path):
        return 0
    desired = runtime_inspection.recovery_python(cfg)
    actual = runtime_inspection.recovery_executable(runtime_inspection.read_recovery_plist(path))
    if actual == desired:
        return 0
    if paths.platform != 'darwin' or not recovery_owned(paths=paths):
        note('復旧監視: 所有者またはOSを確認できないため、置き換えていません')
        return 1
    try:
        text = Path(paths.checkout, 'deployment/launchagents', f'{contract.RECOVERY_LABEL}.plist').read_text()
        body = scheduled_jobs.render_template(text, {key: xml_escape(value, quote=False) for key, value in {'RECOVERY_PYTHON': desired, 'RECOVERY': paths.recovery_dir, 'DATA': str(Path(paths.root, 'data')), 'RUN_LOG_HELPER': run_log_install.helper_path(paths.root, paths.recovery_dir, checkout=paths.checkout)}.items()})
        if runtime_inspection.recovery_executable(plistlib.loads(body.encode())) != desired:
            note('復旧監視: 設定のひな形と使用するPythonが一致しないため、置き換えていません')
            return 1
    except (OSError, ValueError, TypeError):
        note('復旧監視: 設定のひな形を確認できないため、置き換えていません')
        return 1
    uid = paths.uid
    target = f'gui/{uid}/{contract.RECOVERY_LABEL}'
    current = lifecycle_io.run_bounded(['launchctl', 'print', target], timeout=10)
    loaded = current.returncode == 0
    if loaded and (re.search('^\\s*pid\\s*=', current.stdout or '', re.M) or not re.search('^\\s*state = (?:not running|waiting)\\s*$', current.stdout or '', re.M)) or (not loaded and current.returncode != 113):
        note('復旧監視: 実行中または状態不明のため、置き換えていません')
        return 1
    note('復旧監視: 停止中の既存監視で、使用するPythonの設定変更を検出しました')
    if dry:
        return 0
    data = Path(paths.root, 'data')
    try:
        st = data.lstat()
    except OSError:
        note('復旧監視: 排他制御用の保存先がないため、置き換えていません')
        return 1
    if data.resolve() != data or not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or (stat.S_IMODE(st.st_mode) != 448):
        note('復旧監視: 排他制御用の保存先の安全性を確認できないため、置き換えていません')
        return 1
    fds = []
    parent_held = update_parent_holds_locks(data)
    try:
        borrowed = os.environ.get('MCS_INSTALL_UPDATE_LOCK_FD')
        if borrowed is not None:
            from release_apply_owner import _verify_inherited_lock
            if not borrowed.isascii() or not borrowed.isdecimal() or int(borrowed) < 3:
                raise ValueError('installer_lock_unverified')
            _verify_inherited_lock(int(borrowed), data / 'update.lock')
        for name in ('update.lock', 'run.lock'):
            if name == 'update.lock' and borrowed is not None:
                continue
            fd = os.open(data / name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 384)
            fds.append(fd)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != uid:
                note('復旧監視: 排他制御ファイルの所有者が不明のため、置き換えていません')
                return 1
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if not parent_held:
                    raise
        if loaded:
            if lifecycle_io.run_bounded(['launchctl', 'bootout', target]).returncode != 0:
                return 1
            if lifecycle_io.run_bounded(['launchctl', 'print', target], timeout=10).returncode != 113:
                note('復旧監視: 停止を確認できないため、常駐設定は変更していません')
                return 1
        service_launchd.write_service_file(str(path), body, 384)
        if loaded and lifecycle_io.run_bounded(['launchctl', 'bootstrap', f'gui/{uid}', str(path)]).returncode != 0:
            note('復旧監視: 新しい常駐設定を保存しましたが起動に失敗しました。別のPythonへの自動切り替えは行いません')
            return 1
        if loaded and lifecycle_io.run_bounded(['launchctl', 'print', target], timeout=10).returncode != 0:
            note('復旧監視: 新しい監視の起動を確認できません。別のPythonへの自動切り替えは行いません')
            return 1
        return 0
    except (OSError, ValueError, OverflowError):
        note('復旧監視: 他の処理が使用中か、操作に失敗したため、置き換えていません')
        return 1
    finally:
        for fd in reversed(fds):
            os.close(fd)


def selected_python(cfg, *, paths: ServicePaths):
    return contract.selected_python(cfg, standalone_runtime_home=_runtime_home(cfg, paths), hermes_python=paths.hermes_python)


def hermes_py_problem(*, paths: ServicePaths) -> str | None:
    """None when HERMES_PY is an executable Python >= 3.14."""
    return runtime_inspection.python_problem(paths.hermes_python)


def log_helper_problem(error, *, paths: ServicePaths) -> str:
    """A diagnostic line for an unverifiable private log helper (fixed code only)."""
    return (f'ログ処理プログラムの配置を確認できません（{error.code}）。'
            + install_fix('導入時の省略オプションを維持してログ処理プログラムを準備', paths=paths) + '。')


def install_fix(stage: str, *, paths: ServicePaths) -> str:
    return f"`{os.path.join(paths.checkout, 'install.sh')}`を再実行してください（{stage}）"


def standalone_py_problem(cfg: dict, *, paths: ServicePaths) -> str | None:
    return runtime_inspection.python_problem(mcs_runtime.python_executable(cfg, root=paths.root))


def check_runtime(cfg: dict, *, paths: ServicePaths) -> tuple[list[str], list[str]]:
    """What the scheduled jobs run on: the services interpreter, hermes
    as launchd resolves it, the update-recovery watchdog and the
    llama-server agent."""
    errors, warnings = ([], [])
    try:
        mcs_runtime.mode(cfg)
    except ValueError:
        return (errors, warnings)
    standalone = cfg.get('runtime_mode') == 'standalone'
    why = standalone_py_problem(cfg, paths=paths) if standalone else hermes_py_problem(paths=paths)
    if why:
        errors.append(f'{why} — 定期処理・常駐処理を開始できません。' + install_fix('手順2で独立動作のPython環境を再構築' if standalone else '手順2でHermesのPython環境を再構築', paths=paths) + '、続いて`mcs_setup.py services`を実行してください')
    exe = mcs_util.hermes_exe(cfg) if not standalone else ''
    if not standalone and runtime_inspection.executable_available(exe) and (not runtime_inspection.executable_available(mcs_util.hermes_exe(cfg, paths.launchd_path))):
        errors.append(f'この操作環境ではHermes（{exe}）を使えますが、常駐処理の検索先（{paths.launchd_path}）では見つからず、定期処理から通知できません。`ln -s {shlex.quote(exe)} ~/.local/bin/hermes`またはinit --set hermes_bin=...で指定してください')
    if standalone:
        path = service_standalone.standalone_service_path(paths=paths)
        if not os.path.exists(path):
            warnings.append('独立動作の常駐設定が未導入です。`mcs_setup.py services`を実行してください。個別の起動方法: 常駐管理ツールから`python -m mcs_standalone run`を起動してください')
        else:
            loaded = service_standalone.standalone_loaded(paths=paths)
            if loaded is None:
                warnings.append('独立動作の常駐処理の読み込み状態を確認できません（launchctl が応答しません）。時間を置いて`mcs_setup.py check`で再確認してください')
            elif not loaded:
                errors.append('独立動作の常駐処理は導入済みですが読み込まれていません。`mcs_setup.py services`を実行してください')
            else:
                try:
                    from mcs_standalone.service import render
                    _, desired = render(paths.root, platform=paths.platform, recovery_dir=paths.recovery_dir)
                    if Path(path).read_text(encoding='utf-8') != desired:
                        errors.append('独立動作の常駐設定が現在のプログラムと一致しません。`mcs_setup.py services`を実行してください')
                except run_log_install.LogInstallError as e:
                    errors.append(log_helper_problem(e, paths=paths))
                except (OSError, ValueError):
                    errors.append('独立動作の常駐設定を確認できません')
        if os.path.exists(path):
            e, w = check_standalone_health(paths=paths)
            errors += e
            warnings += w
    if paths.platform != 'darwin':
        return (errors, warnings)
    uid = paths.uid
    if lifecycle_io.run_bounded(['launchctl', 'print', f'gui/{uid}'], timeout=10).returncode != 0:
        return (errors, warnings)
    tool = os.path.join(paths.recovery_dir, 'mcs_recover.py')
    plist = os.path.join(paths.agents_dir, f'{contract.RECOVERY_LABEL}.plist')
    fix = install_fix('手順6で復旧ツールと定期監視を導入', paths=paths)
    try:
        deployed = safe_io.read_regular_nofollow(tool, 16 * 1024 * 1024, ValueError)
        if len(deployed) > 16 * 1024 * 1024:
            raise ValueError('recovery_tool_too_large')
    except (OSError, ValueError):
        deployed = None
    if deployed is None or not os.path.exists(plist):
        warnings.append(f'更新の復旧監視（{contract.RECOVERY_LABEL}）が未導入です。更新が中断しても自動復旧できません。' + fix)
    else:
        why = mcs_runtime.runtime_problem(runtime_inspection.recovery_runtime(os.path.join(paths.agents_dir, f'{contract.RECOVERY_LABEL}.plist'), checkout=paths.checkout), recovery=True)
        if why:
            errors.append(f'復旧監視: {why}。復元時のデータ保存を安全に行えるか確認できません。' + fix)
        with suppress(OSError):
            if deployed != Path(paths.checkout, 'deployment', 'recovery', 'mcs_recover.py').read_bytes():
                warnings.append(f'復旧ツール{tool}が配布版と異なります。' + fix)
        try:
            raw = safe_io.read_regular_nofollow(Path(paths.recovery_dir, 'repo_path'), 65536, ValueError)
            if len(raw) > 65536:
                raise ValueError('recovery_pointer_too_large')
            recorded = raw.decode('utf-8').strip()
        except (OSError, ValueError):
            recorded = paths.root
        if os.path.realpath(recorded) != os.path.realpath(paths.checkout):
            warnings.append(f'復旧監視の対象は{recorded}です。この導入先{paths.checkout}とは異なります。' + fix)
        recovery_loaded = service_launchd.agent_loaded(contract.RECOVERY_LABEL, paths=paths)
        if recovery_loaded is None:
            warnings.append(f'復旧監視{contract.RECOVERY_LABEL}の読み込み状態を確認できません（launchctl が応答しません）。`launchctl print gui/{uid}/{contract.RECOVERY_LABEL}`で確認してください')
        elif not recovery_loaded:
            errors.append(f'復旧監視{contract.RECOVERY_LABEL}は導入済みですが読み込まれていません。起動方法: `launchctl bootstrap gui/{uid} {plist}`')
        held = recovery_hold(paths.root)
        if held:
            warnings.append(f'復旧監視は保留中です（{held}）。中断した更新があっても自動では復旧しません。'
                            '設定と保留記録を削除せず、`mcs_update.py status`と更新ガイド（UPGRADE_AGENT.md）§7を確認してください')
    llama_states = {lb: service_launchd.agent_loaded(lb, paths=paths) for lb in contract.LLAMA_LABELS}
    if not any(llama_states.values()):
        installed = [lb for lb in contract.LLAMA_LABELS if os.path.exists(os.path.join(paths.agents_dir, f'{lb}.plist'))]
        if None in llama_states.values():
            warnings.append(f'ローカルAIの常駐処理の読み込み状態を確認できません（launchctl が応答しません）。`launchctl print gui/{uid}/<label>`で確認してください')
        elif installed:
            lp = os.path.join(paths.agents_dir, f'{installed[0]}.plist')
            errors.append(f'ローカルAIの常駐処理{installed[0]}は導入済みですが読み込まれておらず、AIは停止しています。起動方法: `launchctl bootstrap gui/{uid} {lp}`')
        else:
            warnings.append('ローカルAIの常駐設定がありません（' + ' / '.join(contract.LLAMA_LABELS) + '）。local_llm.urlの接続先で独自に管理している場合は問題ありません。それ以外は' + install_fix('手順4', paths=paths))
    return (errors, warnings)


def recovery_hold(root: str) -> str | None:
    """The watchdog's fixed hold token from recovery_report.json; never its detail."""
    try:
        raw = safe_io.read_regular_nofollow(os.path.join(root, 'data', 'recovery_report.json'), 65536, ValueError)
        report = json.loads(raw) if len(raw) <= 65536 else None
    except (OSError, ValueError, RecursionError):
        return None
    result = report.get('result') if isinstance(report, dict) and report.get('held') is True else None
    return result if isinstance(result, str) and re.fullmatch(r'[a-z_]{1,64}', result) else None


def check_standalone_health(*, paths: ServicePaths) -> tuple[list[str], list[str]]:
    """doctor: the external health watch is installed, current and loaded,
    and the host's own status shows no crash loop or stalled work."""
    errors, warnings = ([], [])
    try:
        from mcs_standalone.service import render_health
        bodies = render_health(paths.root, platform=paths.platform, recovery_dir=paths.recovery_dir)
    except run_log_install.LogInstallError as e:
        return ([log_helper_problem(e, paths=paths)], warnings)
    except ValueError:
        return (errors, warnings)
    installed = True
    for name, body in bodies:
        try:
            current = Path(service_standalone.health_unit_path(name, paths=paths)).read_text(encoding='utf-8')
        except OSError:
            current = None
        if current is None:
            installed = False
        elif current != body:
            errors.append('独立動作の稼働監視が現在の配布版と異なります — `mcs_setup.py services`を実行してください')
            break
    if not installed:
        warnings.append('独立動作の稼働監視が未導入です。本体が停止しても警報が出ません。`mcs_setup.py services`を実行してください')
    else:
        health_loaded = service_standalone.standalone_health_loaded(paths=paths)
        if health_loaded is None:
            warnings.append('独立動作の稼働監視の読み込み状態を確認できません（launchctl が応答しません）。時間を置いて`mcs_setup.py check`で再確認してください')
        elif not health_loaded:
            errors.append('独立動作の稼働監視は導入済みですが、読み込まれていません — `mcs_setup.py services`を実行してください')
    try:
        import health_watch
        _, reasons, details = health_watch.standalone_host_reasons(paths.root, time.time(), mcs_util.load_config())
    except Exception as exc:
        warnings.append(f'独立動作の状態を読み取れません（{type(exc).__name__}）')
        return (errors, warnings)
    for code in reasons:
        extra = details.get(code)
        warnings.append(f'独立動作に確認が必要です（診断コード: {code}）' + (f' ({extra})' if extra else '') + ' — see `python -m mcs_standalone status` and data/mcs.log')
    return (errors, warnings)

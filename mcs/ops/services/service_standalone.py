"""独立動作（standalone）の常駐処理と稼働監視の配置先・読み込み状態・導入と停止。"""
from __future__ import annotations

import os
from pathlib import Path
import time
from typing import TYPE_CHECKING

import lifecycle_io
import service_contract as contract
import service_launchd
import writer_lock

if TYPE_CHECKING:
    from service_management import ServicePaths


def standalone_service_path(*, paths: ServicePaths):
    if paths.platform == 'darwin':
        return os.path.join(paths.agents_dir, contract.STANDALONE_LABEL + '.plist')
    return os.path.join(paths.systemd_dir, contract.STANDALONE_UNIT)


def health_unit_path(name, *, paths: ServicePaths):
    """Where the standalone health watch file `name` lives (plist or unit)."""
    if paths.platform == 'darwin':
        return os.path.join(paths.agents_dir, name)
    return os.path.join(os.path.dirname(standalone_service_path(paths=paths)), name)


def standalone_health_loaded(*, paths: ServicePaths):
    if paths.platform == 'darwin':
        return service_launchd.agent_loaded(contract.HEALTH_LABEL, paths=paths)
    if paths.platform.startswith('linux'):
        return lifecycle_io.run_bounded(['systemctl', '--user', 'is-active', '--quiet', contract.HEALTH_TIMER]).returncode == 0
    return False


def retire_standalone_health(note, dry, *, paths: ServicePaths) -> int:
    """Linux: disable and remove the standalone health timer (launchd's
    plist is retired like any other owned agent)."""
    health_paths = [path for path in (health_unit_path(name, paths=paths) for name in contract.HEALTH_UNITS) if os.path.exists(path)]
    if not health_paths:
        return 0
    note('独立動作の稼働監視: 自動起動を無効にして停止します')
    if dry:
        return 0
    if lifecycle_io.run_bounded(['systemctl', '--user', 'disable', '--now', contract.HEALTH_TIMER]).returncode:
        return 1
    for path in health_paths:
        try:
            os.unlink(path)
        except OSError:
            return 1
    return int(lifecycle_io.run_bounded(['systemctl', '--user', 'daemon-reload']).returncode != 0)


def sync_standalone_health(manifest, note, dry, *, paths: ServicePaths) -> int:
    """Install the health watch next to the host, never inside it: a dead,
    wedged or crash-looping host must still raise an alert."""
    from mcs_standalone.service import render_health
    changed = False
    bodies = render_health(paths.root, platform=paths.platform, recovery_dir=paths.recovery_dir)
    for name, body in bodies:
        path = health_unit_path(name, paths=paths)
        try:
            current = Path(path).read_text(encoding='utf-8')
        except OSError:
            current = None
        if current != body:
            changed = True
            note(f'独立動作の稼働監視: {path}に設定を保存します')
            if not dry:
                service_launchd.write_service_file(path, body, 384)
    loaded = standalone_health_loaded(paths=paths)
    if not changed and loaded:
        note('独立動作の稼働監視: 読み込み済みです')
    elif not dry:
        if paths.platform == 'darwin':
            if not service_launchd.agent_reconcile(contract.HEALTH_LABEL, health_unit_path(bodies[0][0], paths=paths), note, False, paths=paths):
                return 1
        else:
            if changed and lifecycle_io.run_bounded(['systemctl', '--user', 'daemon-reload']).returncode:
                return 1
            if lifecycle_io.run_bounded(['systemctl', '--user', 'enable', contract.HEALTH_TIMER]).returncode or lifecycle_io.run_bounded(['systemctl', '--user', 'restart', contract.HEALTH_TIMER]).returncode:
                note('独立動作の稼働監視: 有効化に失敗しました。常駐設定を確認してください')
                return 1
        if not standalone_health_loaded(paths=paths):
            note('独立動作の稼働監視: 起動を確認できません。常駐設定を確認してください')
            return 1
    else:
        note('独立動作の稼働監視: 起動します')
    for name, body in bodies:
        manifest['agents'].append({'label': contract.HEALTH_LABEL if paths.platform == 'darwin' else name, 'sha256': contract.content_digest(body), 'loaded': not dry})
    return 0


def standalone_loaded(*, paths: ServicePaths):
    if paths.platform == 'darwin':
        return service_launchd.agent_loaded(contract.STANDALONE_LABEL, paths=paths)
    if paths.platform.startswith('linux'):
        return lifecycle_io.run_bounded(['systemctl', '--user', 'is-active', '--quiet', contract.STANDALONE_UNIT]).returncode == 0
    return False


def sync_standalone_service(manifest, note, dry, *, paths: ServicePaths):
    """Install one supervised host; its scheduler owns every MCS job."""
    from mcs_standalone.service import render, request_restart
    if paths.platform != 'darwin' and (not paths.platform.startswith('linux')):
        note('独立動作の常駐設定にはlaunchdかsystemdが必要です。このOSでは別の常駐管理ツールを使ってください')
        return 1
    _, body = render(paths.root, platform=paths.platform, recovery_dir=paths.recovery_dir)
    path = standalone_service_path(paths=paths)
    try:
        current = Path(path).read_text(encoding='utf-8')
    except OSError:
        current = None
    changed = current != body
    running = standalone_loaded(paths=paths)
    note(f"独立動作の常駐処理: {('設定を更新します' if changed else '最新の設定です')} {path}")
    if not dry:
        if changed:
            service_launchd.write_service_file(path, body, 384)
        if paths.platform.startswith('linux') and changed:
            if lifecycle_io.run_bounded(['systemctl', '--user', 'daemon-reload']).returncode:
                return 1
        reload = paths.platform == 'darwin' and running and changed and (current is not None)
        if running and (not reload) and os.path.lexists(os.path.join(paths.root, 'data', writer_lock.UPDATE_MARKER_NAME)):
            # The host cannot restart while the updater (often its own child) runs, and an
            # early request blocks the drainers the updater verifies; it restarts after bookkeeping.
            note('独立動作の常駐処理: 更新処理中のため、再起動は更新の完了後に行います')
        elif running and (not reload):
            try:
                request_restart(paths.root)
            except (OSError, ValueError):
                start = ['launchctl', 'kickstart', f'gui/{paths.uid}/{contract.STANDALONE_LABEL}'] if paths.platform == 'darwin' else ['systemctl', '--user', 'start', contract.STANDALONE_UNIT]
                if lifecycle_io.run_bounded(start).returncode:
                    note('独立動作の起動に失敗しました。既存のサービス設定は保持しています')
                    return 1
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    try:
                        request_restart(paths.root)
                        break
                    except (OSError, ValueError):
                        time.sleep(0.2)
                else:
                    note('独立動作の再起動要求に失敗しました。既存のサービス設定は保持しています')
                    return 1
        elif paths.platform == 'darwin':
            if not service_launchd.agent_reconcile(contract.STANDALONE_LABEL, path, note, False, paths=paths):
                return 1
        elif lifecycle_io.run_bounded(['systemctl', '--user', 'enable', '--now', contract.STANDALONE_UNIT]).returncode:
            return 1
        if not standalone_loaded(paths=paths):
            note('独立動作の起動を確認できません。常駐処理の状態を確認してください')
            return 1
    manifest['agents'].append({'label': contract.STANDALONE_LABEL if paths.platform == 'darwin' else contract.STANDALONE_UNIT, 'sha256': contract.content_digest(body), 'loaded': not dry})
    manifest['scheduler'] = 'standalone'
    return 0

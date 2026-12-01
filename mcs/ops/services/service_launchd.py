"""launchd の常駐処理の読み込み確認・停止確認・再読込・起動と、常駐設定ファイルの原子的な保存。"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from typing import TYPE_CHECKING

import lifecycle_io
import run_log_install
import safe_io
import update_launch

if TYPE_CHECKING:
    from service_management import ServicePaths


def write_service_file(path: str, body: str, mode: int | None=None) -> None:
    """tmp -> fsync -> chmod -> os.replace -> dir fsync — a mid-write
    crash never leaves a truncated script/plist behind, and the file
    never exists at the destination with the wrong mode (S: atomic
    render)."""
    safe_io.atomic_write(path, lambda f: f.write(body), mode, tmp_prefix='.svc.')


def agent_loaded(label: str, *, paths: ServicePaths, deadline=None) -> bool | None:
    """Whether launchd has `label` loaded; None when the probe timed out or
    could not start (124/127) — unknown is falsy but never proof of a stop."""
    uid = paths.uid
    r = lifecycle_io.run_bounded(['launchctl', 'print', f'gui/{uid}/{label}'], **({} if deadline is None else {'deadline': deadline}))
    if r.returncode in (124, 127):
        return None
    return r.returncode == 0


def agent_absent(label: str, *, paths: ServicePaths) -> bool:
    """After a bootout: True only once launchd reports `label` not found (113).
    A job still listed (0) may be draining, so it is polled for STOP_POLLS x 0.5 s;
    any other probe failure is not proof that a booted-out agent stopped."""
    for _ in range(STOP_POLLS):
        rc = lifecycle_io.run_bounded(['launchctl', 'print', f'gui/{paths.uid}/{label}'], timeout=10).returncode
        if rc != 0:
            return rc == 113
        time.sleep(0.5)
    return False


# Deferred reload: launchd can still be tearing the job down (the standalone host
# drains for minutes) after bootout returns, so wait for "not found" (113) before a
# bootstrap that would otherwise fail against the dying job. 750 x 5 s outlasts the
# host's ExitTimeOut (3660 s).
AWAIT_RELOAD_SCRIPT = ('i=0; while launchctl print "$2" >/dev/null 2>&1 || [ $? -ne 113 ]; do '
                       'i=$((i+1)); [ "$i" -ge 750 ] && exit 1; sleep 5; done; '
                       'i=0; until launchctl bootstrap "$3" "$4"; do '
                       'i=$((i+1)); [ "$i" -ge 3 ] && exit 1; sleep 1; done')


RELOAD_SCRIPT = 'while kill -0 "$1" 2>/dev/null; do sleep 5; done; launchctl bootout "$2"; ' + AWAIT_RELOAD_SCRIPT


STOP_POLLS = 60   # x0.5 s after bootout before a stop counts as unconfirmed


def _defer_reload(script: str, label: str, dst: str, *, paths: ServicePaths) -> None:
    """Hand the reload of `label` to a detached waiter that outlives this run."""
    uid = paths.uid
    env = update_launch.without_job_identity(os.environ)
    waiter = os.environ.get('MCS_JOB_PID') or str(os.getpid())
    helper = run_log_install.helper_path(paths.root, paths.recovery_dir, require_installed=True)
    subprocess.Popen([sys.executable, '-I', helper, 'exec', '--data-dir', os.path.join(paths.root, 'data'), '--', '/bin/sh', '-c', script, 'mcs-reload', waiter, f'gui/{uid}/{label}', f'gui/{uid}', dst], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, close_fds=True, start_new_session=True)


def agent_reconcile(label: str, dst: str, note, dry: bool, *, paths: ServicePaths) -> bool | None:
    """Bootout+bootstrap when the plist changed; bootstrap when absent.
    Converges loaded state to rendered content (R6).

    Returns True when the job converges to the plist on disk. None only
    when bootstrap exited 0 but the post-check could not answer: the job
    may already run the new settings, so the plist stays. False means the
    new settings definitely do not run — the pre-check could not answer
    (a loaded job would still run the old settings) or launchd refused
    the plist — and the caller restores the previous file."""
    uid = paths.uid
    if os.environ.get('XPC_SERVICE_NAME') == label:
        note(f'常駐処理{label}: この設定処理の終了後に読み込み直します')
        if not dry:
            _defer_reload(RELOAD_SCRIPT, label, dst, paths=paths)
        return True
    loaded = agent_loaded(label, paths=paths)
    if loaded is None:
        # A probe that timed out or could not start is "unknown", never proof
        # of absence: bootstrap over a loaded job fails to apply the new plist,
        # yet a late `print` answering 0 would still record it as loaded.
        note(f'常駐処理{label}: 読み込み状態を確認できないため、起動・再読込は行いません')
        return False
    if loaded:
        note(f'常駐処理{label}: 設定が変わったため読み込み直します')
        if not dry:
            lifecycle_io.run_bounded(['launchctl', 'bootout', f'gui/{uid}/{label}'])
            if not agent_absent(label, paths=paths):
                # A print answering 0 for the dying job is not a new load, and a later
                # run sees the written plist as current: the reload must not wait for one.
                note(f'  常駐処理{label}: 以前の処理が終了処理中のため、終了後に自動で読み込み直します')
                _defer_reload(AWAIT_RELOAD_SCRIPT, label, dst, paths=paths)
                return True
    else:
        note(f'常駐処理{label}: 起動します')
    if dry:
        return True
    err = launchd_bootstrap(label, dst, lifecycle_io.run_bounded)
    if err is None:
        return True
    note(f'  起動に失敗しました。常駐処理の状態を確認してください: {err}')
    if err == BOOTSTRAP_UNVERIFIED:
        return None
    return False


# launchd_bootstrap's failure detail when bootstrap exited 0 but the
# post-check could not answer — the job may already run the new settings,
# so callers keep the new plist instead of restoring the previous one.
BOOTSTRAP_UNVERIFIED = "bootstrap exited 0 but the label is not loaded"


def launchd_bootstrap(label: str, plist: str, run) -> str | None:
    """Bootstrap a LaunchAgent and verify it is loaded — the canonical
    success criterion for mcs_setup/mcs_update (mcs_recover.py and
    install.sh keep standalone copies of the same semantics).

    launchd may still be tearing down a just-booted-out job and answer
    any nonzero code (typically "5: Input/output error") — any failure
    is retried up to 3 times, 1s apart. An exit 0 is not proof: success
    is only a `launchctl print` of the label answering 0 afterwards (a
    late load after failed attempts also counts). `run(argv)` returns an
    object with .returncode/.stderr (text). Returns None on success, else a
    failure detail."""
    uid = os.getuid()
    err = ""
    for _ in range(3):
        r = run(["launchctl", "bootstrap", f"gui/{uid}", plist])
        if r.returncode == 0:
            err = ""
            break
        err = (r.stderr or "").strip()
        time.sleep(1)
    if run(["launchctl", "print", f"gui/{uid}/{label}"]).returncode == 0:
        return None
    return err or BOOTSTRAP_UNVERIFIED

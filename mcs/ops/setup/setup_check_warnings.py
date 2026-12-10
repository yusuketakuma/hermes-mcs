"""設定確認（check）が表示する待機処理・配送記録・導入途中の注意を、読取り専用で集める。"""
from __future__ import annotations

from contextlib import closing
import math
import os
from pathlib import Path
import shlex
import sqlite3
import time

from safe_io import read_json_nofollow


def _semantic_queue_warnings(db, sem: dict, now: float):
    """Yield stalled-job warnings for enabled, due work in the selected projects."""
    projects = sem.get("project_ids", [])
    if projects == []:
        return
    scope, params = "", []
    if isinstance(projects, list):
        scope = " AND project_id IN (" + ",".join("?" for _ in projects) + ")"
        params = projects
    enabled_kinds = (("extract_qc", sem.get("extract_qc") == "annotate"),
                     ("semantic", sem.get("mode", "off") != "off"))
    for kind, enabled in enabled_kinds:
        if not enabled:
            continue
        row = db.execute(
            "SELECT COUNT(*), MIN(MAX(updated_at,next_try)) FROM fetch_jobs "
            "WHERE kind=? AND state='pending' AND next_try<=?" + scope,
            (kind, now, *params)).fetchone()
        if not (row and row[0]):
            continue
        pending, oldest = row
        done_24h = db.execute(
            "SELECT COUNT(*) FROM fetch_jobs WHERE kind=? "
            "AND state='done' AND updated_at>?" + scope,
            (kind, now - 86400, *params)).fetchone()[0]
        age_d = (now - oldest) / 86400 if oldest else 0
        try:
            latest_run = db.execute(
                "SELECT MAX(created_at) FROM artifacts WHERE kind='semantic_drain_run'"
            ).fetchone()[0]
        except sqlite3.Error:
            latest_run = None
        if latest_run:
            observed = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(latest_run))
            observer = shlex.quote(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                "semantic_observe.py"))
            progress = (f"最終実行記録は{observed}、直近24時間の完了は{done_24h}件です。"
                        f"詳細は python3 {observer} で確認してください")
        else:
            progress = ("semantic_drain_run の実行記録がなく、進捗を確認できません。"
                        "drain の進捗は extract_drain*.log ではなく実行記録に保存されます")
        if done_24h == 0 and age_d >= 1:
            yield (f"{kind}: 待機{pending}件、"
                   f"{age_d:.1f}日間進捗がありません。{progress}")
        elif age_d > 3:
            yield (f"{kind}: 待機{pending}件、実行可能な処理の最長待ち時間は"
                   f"{age_d:.1f}日です。{progress}")


def _extract_queue_warnings(db, cfg):
    """Distinguish admitted extraction work from raw pending sources, without proving readiness."""
    import extract_llm
    import upgrade_scope
    scope = upgrade_scope.resolve(cfg)
    if scope.error:
        yield "AI解析の更新対象を確認できません。解析設定を確認してください"
        return
    scope_sql = upgrade_scope.selection_sql(scope, "llm")
    # Both counts share one SQL snapshot and the same raw pending population.
    # The selection fragment changes only upgrade work, never source readiness.
    raw, admitted = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(CASE WHEN 1" + scope_sql
        + " THEN 1 ELSE 0 END),0) FROM messages m WHERE " + extract_llm.pending_pred(db)
    ).fetchone()
    excluded = raw - admitted
    if excluded:
        yield (f"AI解析の未完了は{raw}件です（更新対象の待機{admitted}件・"
               f"更新対象外の過去世代{excluded}件）。"
               "更新対象外でも解析済みにはならず、患者コンテキストの準備判定は変わりません")
    if admitted > 500:
        yield (f"AI解析の待機は{admitted}件です。"
               "解析処理（ai.mcs.extract-drainer*）は実行可能な新しい投稿から処理します。"
               "待機件数と最近の進捗を確認してください")


def _fact_pipeline_warnings(db, sem: dict):
    """Yield missing-output warnings for the configured shadow/canonical stages."""
    fact_source = sem.get("fact_source", "legacy")
    if sem.get("mode", "off") == "off" or fact_source == "legacy":
        return
    # Shadow produces v2 documents; canonical must also publish projections.
    llm_done, v2, canon = db.execute(
        "SELECT COUNT(*) FILTER (WHERE kind='extract_llm'),"
        " COUNT(*) FILTER (WHERE kind='semantic_facts_v2'),"
        " COUNT(*) FILTER (WHERE kind='canonical_projection')"
        " FROM artifacts WHERE kind IN ('extract_llm',"
        " 'semantic_facts_v2','canonical_projection')"
    ).fetchone()
    if llm_done > 50 and v2 == 0:
        yield ("比較用の意味解析結果がありません。"
               f"{llm_done}件のAI解析結果に対してsemantic_facts_v2は0件です。"
               "意味解析の実行が"
               "確認できません。意味解析の待機列と実行間隔を確認してください")
    if fact_source == "canonical" and v2 > 0 and canon == 0:
        yield ("検証済み解析結果を採用する設定ですが、canonical_projection"
               "の生成結果が0件です。公開条件を満たしていない可能性があります。"
               "v4_diagnostic / semantic_auditで確認してください")


def _queue_warnings(cfg: dict | None = None, *, home) -> list[str]:
    """Read queue health without creating a ledger or mutating its contents.

    Missing ledgers are silent. Read failures retain earlier findings and
    append an unreadable warning; every opened connection is closed.
    """
    out = []
    db_path = os.path.join(home, "data", "ledger.db")
    if not os.path.exists(db_path):
        return out
    try:
        size = os.path.getsize(db_path)
        if size >= 1024 ** 3:
            out.append("保存台帳が1GBを超えています。バックアップ容量と処理時間が増えているため、"
                       "artifact retentionの適用状況と data/backups の容量を確認してください")
        with closing(sqlite3.connect(
                Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            now = time.time()
            from semantic_policy import runtime_config
            sem = runtime_config(cfg or {}, root=home)[0]
            out.extend(_semantic_queue_warnings(db, sem, now))
            out.extend(_extract_queue_warnings(db, cfg))
            out.extend(_fact_pipeline_warnings(db, sem))
            from upgrade_scope import doctor_warnings
            out.extend(doctor_warnings(db, cfg))
    except Exception as e:
        out.append(f"待機処理の状態を読み取れません（{type(e).__name__}）")
    return out


def _slack_channel_warnings(cfg: dict | None = None, *, home) -> list[str]:
    """Read the adapter's opaque Slack channel-kind snapshot; never query Slack."""
    if not isinstance(cfg, dict):
        return []
    import chat_destination
    import summary_schedule
    expected, patient_bearing = set(), set()
    for value, bearing in ((cfg.get("notify_target"), True),
                           (cfg.get("notify_system_target"), False),
                           (summary_schedule.configured_target(cfg), True)):
        key = chat_destination.target_identity(value)
        if key is not None and key[0] == "slack":
            expected.add(key[1])
            if bearing:
                patient_bearing.add(key[1])
    for key in chat_destination.route_identities(cfg.get("notify")):
        if key is not None and key[0] == "slack":
            expected.add(key[1])
            patient_bearing.add(key[1])
    if not expected:
        return []
    path = os.path.join(home, "data", "slack_state", "channel_kinds.json")
    try:
        record = read_json_nofollow(path, 65536)
    except FileNotFoundError:
        record = None
    except (OSError, ValueError, RecursionError):
        return ["Slackの送り先チャンネル種別の記録を読み取れません。種別を確認できていないため、問題なしとは判断できません"]
    channels = record.get("channels") if isinstance(record, dict) else None
    if not isinstance(channels, dict):
        channels = {}
    out = []
    for channel in sorted(expected):
        entry = channels.get(channel)
        kind = entry.get("kind") if isinstance(entry, dict) else None
        if kind == "private" or kind == "dm":
            continue
        target = f"Slackチャンネル {channel}"
        if kind == "public":
            if channel in patient_bearing:
                out.append(f"{target} は公開チャンネルで、患者情報を送っています。非公開チャンネルへ移してください")
            else:
                out.append(f"{target} は公開チャンネルです。非公開チャンネルへ移してください")
        elif kind == "external_shared":
            out.append(f"{target} は外部共有チャンネルのため送信を保留中です。Slack Connect / 外部共有を解除し、gateway を再起動してください")
        elif kind == "unverified":
            out.append(f"{target} の種別を確認できていません（Slackへの照会に失敗）。問題なしとは判断できません。gateway の再起動後に再確認してください")
        else:
            out.append(f"{target} の種別はまだ記録されていません（gateway が未起動か旧版）。問題なしとは判断できません。gateway の起動後に再確認してください")
    return out


def _journal_warnings(*, home) -> list[str]:
    """Name delivery journals with a torn or unparsable line (read-only).

    Such a file keeps every send of its worker held (fail closed); recovery
    is the manual procedure in hermes_plugin/README.md, never automatic."""
    import notify_journal
    import notify_spool
    try:
        tainted = notify_journal.tainted_journal_files(
            notify_spool.notify_dirs(os.path.join(home, "data")),
            deadline=time.monotonic() + 2)
    except (OSError, ValueError) as e:
        return [f"配送記録（journal）を確認できません（{type(e).__name__}）"]
    if not tainted:
        return []
    return ["配送記録（journal）に途中で切れた行または読めない行があり、該当する送信を保留しています: "
            + ", ".join(os.path.relpath(path, home) for path in tainted)
            + "。hermes_plugin/README.md の復旧手順（ファイルの複製保存と人による照合）に従ってください"]


_INSTALL_PROGRESS_STAGE_JA = {
    "brew": "基本ソフトの準備（Homebrew）",
    "runtime": "実行環境",
    "plugin": "操作カード用プラグイン",
    "log_helper": "実行ログの配置",
    "llm": "ローカルAI（llama-server）",
    "services": "常駐サービス",
    "recovery": "復旧ツールと監視",
    "options": "導入設定の記録",
}


_INSTALL_PROGRESS_LIMIT = 4096
_INSTALL_PROGRESS_INVOCATIONS = {"install", "update"}


def _install_progress_unreadable():
    return "導入の途中経過の記録を確認できませんでした。install.sh の状態を確認してください"


def _install_progress_warning(*, home):
    """Last installer stage if its run stopped before completion.

    The journal cannot prove whether its run is still alive, so the
    warning states only recorded facts and leaves the wait/resume
    decision to the operator — never a time-based interruption claim.
    """
    path = os.path.join(home, "data", "install_progress.json")
    try:
        progress = read_json_nofollow(path, _INSTALL_PROGRESS_LIMIT)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        return _install_progress_unreadable()
    if (not isinstance(progress, dict)
            or type(progress.get("version")) is not int
            or progress.get("version") != 1):
        return _install_progress_unreadable()
    status = progress.get("status")
    stage = progress.get("stage")
    invocation = progress.get("invocation")
    run_id = progress.get("run_id")
    updated = progress.get("updated_at")
    if not all(isinstance(value, str) for value in (status, stage, invocation)):
        return _install_progress_unreadable()
    consistent = ((status == "running" and stage in _INSTALL_PROGRESS_STAGE_JA)
                  or (status == "complete" and stage == "done"))
    if (not consistent
            or invocation not in _INSTALL_PROGRESS_INVOCATIONS
            or not isinstance(run_id, str) or not run_id
            or isinstance(updated, bool)
            or not isinstance(updated, (int, float))
            or (isinstance(updated, float) and not math.isfinite(updated))):
        return _install_progress_unreadable()
    if status != "running":
        return None
    label = _INSTALL_PROGRESS_STAGE_JA.get(stage, "途中の段階")
    if invocation == "update":
        return (f"更新処理の導入記録が{label}の段階で残っています。完了は記録されていません。"
                "実行中の場合は終了を待ち、mcs recover で状態を確認してください")
    return (f"導入の記録が{label}の段階で残っています。完了は記録されていません。"
            "実行中の場合は完了を待ち、終了していれば install.sh を同じ引数で再実行すると途中から再開します")


def _run_readonly(argv, timeout=5):
    """Read-only platform probe: absolute path, no shell, bounded — None when unreadable."""
    import subprocess
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    return r.stdout


def bcp_warnings() -> list[str]:
    """macOS の端末 BCP 設定（FileVault・停電後の自動起動・スリープ）を読取りだけで点検する。

    設定は変えない。オフ・不明は要確認として案内する。Linux など macOS 以外では
    対象外の1行を返す。"""
    import sys
    if sys.platform != "darwin":
        return ["端末の BCP 設定（FileVault・自動起動・スリープ）の点検は macOS のみが対象です"]
    out = []
    fv = _run_readonly(["/usr/bin/fdesetup", "status"])
    if fv is None:
        out.append("要確認: FileVault の状態を読み取れません。`fdesetup status` で確認してください"
                   "（FileVault を入れると自動ログインは両立しません）")
    elif "on" in fv.lower() and "off" not in fv.lower():
        pass
    else:
        out.append("要確認: FileVault がオフです。端末紛失時に患者情報を守るため暗号化を検討してください"
                   "（FileVault を入れると自動ログインは両立しません。停電後の自動再開との兼ね合いは"
                   "システム運用編 7.1 を確認してください）")
    pm = _run_readonly(["/usr/bin/pmset", "-g"])
    if pm is None:
        out.append("要確認: 電源設定（pmset）を読み取れません。停電後の自動起動とスリープを"
                    "システム設定で確認してください")
    else:
        vals = {}
        for line in pm.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                vals[parts[0]] = parts[1]
        if vals.get("autorestart") != "1":
            out.append("要確認: 停電後の自動起動（autorestart）がオフまたは不明です。停電からの"
                       "再開に必要ならシステム設定で入れてください")
        try:
            sleep_v = int(vals.get("sleep", "-1"))
        except ValueError:
            sleep_v = -1
        if sleep_v != 0:
            out.append("要確認: スリープが無効でない（または不明な）ため、スリープ中は収集と通知が"
                       "止まります。常時稼働なら `pmset -a sleep 0` 相当の設定を検討してください")
    return out

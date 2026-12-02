"""失敗ジョブの理由と対策を確認し、人の確認後に再試行を予約します。"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid

from cli_args import JapaneseArgumentParser
import cloud_cli
import job_diagnostics
import locked_command
import mcs_requests
import mcs_util


def _config():
    from mcs_config import validate_config
    cfg = mcs_util.load_config_checked()
    if cfg is None or validate_config(cfg)[0]:
        raise ValueError("config_invalid")
    return cfg


def main(argv=None):
    """失敗理由の確認と、診断状態を照合する再試行を行います。"""
    parser = JapaneseArgumentParser(prog="mcs jobs", description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    failed = commands.add_parser("failed", help="失敗理由と対策を表示（変更しない）")
    failed.add_argument("--job-id", type=int)
    failed.add_argument("--limit", type=int, default=50)
    retry = commands.add_parser("retry", help="対策を確認したジョブの再試行を予約")
    retry.add_argument("--job-id", type=int, required=True)
    retry.add_argument("--diagnosis-hash", required=True)
    retry.add_argument("--expected-payload-hash", required=True)
    retry.add_argument("--remediation", required=True,
                       choices=("permission", "scope", "source", "budget", "quality", "model", "jev", "investigate"))
    retry.add_argument("--additional-attempts", type=int, choices=(1, 2, 3))
    retry.add_argument("--confirm-human", action="store_true")
    retry.add_argument("--reason", help="調査結果と実施した対策（本文や秘密値を含めない）")
    retry.add_argument("--command-id", help="同じ操作の再確認時には同じUUIDを使用")
    retry.add_argument("--actor", default="local-operator")
    retirable = commands.add_parser("retirable", help="退役できる古い未実行semanticジョブを表示（変更しない）")
    retirable.add_argument("--min-age-days", type=int, default=30)
    retirable.add_argument("--limit", type=int, default=50)
    retire = commands.add_parser("retire", help="古い未実行semanticジョブの退役を予約")
    retire.add_argument("--job-id", type=int, required=True)
    retire.add_argument("--expected-payload-hash", required=True)
    retire.add_argument("--min-age-days", type=int, default=30)
    retire.add_argument("--confirm-human", action="store_true")
    retire.add_argument("--reason", help="退役が必要と判断した理由（本文や秘密値を含めない）")
    retire.add_argument("--command-id", help="同じ操作の再確認時には同じUUIDを使用")
    retire.add_argument("--actor", default="local-operator")
    args = parser.parse_args(argv)
    try:
        if args.action in ("retry", "retire"):
            # Reject unconfirmed or malformed input before opening even a reader.
            req = {"version": 1, "cmd": "ops.retry" if args.action == "retry" else "ops.semantic_retire",
                   "command_id": args.command_id or str(uuid.uuid4()),
                   "actor": args.actor, "human_confirmed": args.confirm_human, "project_id": 1,
                   "job_id": args.job_id, "expected_payload_hash": args.expected_payload_hash,
                   "reason": args.reason}
            if args.action == "retry":
                req.update(diagnosis_hash=args.diagnosis_hash, remediation=args.remediation)
                if args.additional_attempts is not None:
                    req["additional_attempts"] = args.additional_attempts
            else:
                req["min_age_days"] = args.min_age_days
            if mcs_requests.validate(req):
                print("操作には有効な確認情報、--confirm-human、--reason が必要です。")
                return 1
        cfg = _config()
        with cloud_cli._reader() as (db, _deadline):
            if args.action == "failed":
                report = ({"jobs": [job_diagnostics.diagnose_job(db, cfg, args.job_id)], "truncated": False}
                          if args.job_id is not None else job_diagnostics.list_failed(db, cfg, args.limit))
                # Internal project IDs are only needed for the receipt writer.
                for job in report["jobs"]:
                    job.pop("project_id", None)
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return 0
            if args.action == "retirable":
                if not 1 <= args.min_age_days <= 3650 or not 1 <= args.limit <= 200:
                    raise ValueError("retirable_bounds_invalid")
                cutoff = time.time() - args.min_age_days * 86400
                kinds = ("semantic_assess", "semantic_facts", "semantic_facts_v2", "semantic_facts_audit",
                         "semantic_facts_repair", "canonical_projection", "semantic_source_manifest",
                         "semantic_summary", "semantic_audit", "semantic_candidate", "semantic_repair",
                         "semantic_summary_format_repair")
                marks = ",".join("?" for _ in kinds)
                query = (
                    "SELECT job_id,project_id,payload,created_at FROM main.fetch_jobs WHERE kind='semantic' "
                    "AND state='pending' AND attempts=0 AND created_at=updated_at AND created_at<=? "
                    "AND json_valid(main.fetch_jobs.payload) "
                    f"AND NOT EXISTS (SELECT 1 FROM json_each(main.fetch_jobs.payload,'$.targets') target "
                    f"JOIN main.artifacts artifact ON artifact.project_id=main.fetch_jobs.project_id "
                    f"AND artifact.message_id=target.value WHERE artifact.kind IN ({marks})) "
                    "ORDER BY created_at,job_id LIMIT ? OFFSET ?")
                jobs = []
                offset = 0
                chunk = max(100, args.limit + 1)
                while len(jobs) <= args.limit:
                    rows = db.execute(query, (cutoff, *kinds, chunk, offset)).fetchall()
                    if not rows:
                        break
                    offset += len(rows)
                    for row in rows:
                        try:
                            payload = mcs_util.strict_json(row["payload"])
                            if not isinstance(payload, dict):
                                raise ValueError
                            digest = mcs_util.payload_hash(payload)
                        except (TypeError, ValueError, RecursionError, OverflowError):
                            continue
                        targets = payload.get("targets")
                        if not isinstance(targets, list) or not targets or any(type(mid) is not int or mid <= 0 for mid in targets):
                            continue
                        jobs.append({"job_id": row["job_id"], "expected_payload_hash": digest,
                                     "age_days": int((time.time() - row["created_at"]) // 86400)})
                    if len(rows) < chunk:
                        break
                truncated = len(jobs) > args.limit
                print(json.dumps({"jobs": jobs[:args.limit], "truncated": truncated,
                                  "min_age_days": args.min_age_days}, ensure_ascii=False, indent=2))
                return 0
            row = db.execute("SELECT project_id FROM main.fetch_jobs WHERE job_id=?", (args.job_id,)).fetchone()
            if row is None:
                raise ValueError("job_not_found")
            req["project_id"] = row[0]
        if mcs_requests.validate(req):
            raise ValueError("job_invalid")
        # Reload under the writer lock: a changed scope must invalidate the diagnosis.
        receipt = locked_command.apply_locked(req, under_lock=lambda: {"cfg": _config()})
        if receipt is None:
            print("ほかの保存処理が終わってから再実行してください。")
            return 3
        print(json.dumps({key: receipt.get(key) for key in ("command_id", "outcome", "error", "control")},
                         ensure_ascii=False))
        return 0 if receipt["outcome"] == "applied" else 1
    except (OSError, ValueError, sqlite3.Error):
        print("ジョブの状態を確認できません。設定・保存記録を確認してください。本文や認証情報は表示していません。")
        return 1

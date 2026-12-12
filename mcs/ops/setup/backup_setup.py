"""Interactive owner setup for the existing encrypted external-backup contract."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re

import backup_evidence
import cloud_s3
import safe_io


class BackupSetupAbort(Exception):
    """The owner chose not to continue before any backup setting was written."""


class BackupSetupError(Exception):
    """A policy or directory failed the existing backup inspection."""


@dataclass(frozen=True, slots=True)
class BackupSetupPlan:
    """Explicit owner answers, with no retention, deletion or timing defaults."""

    policy_path: str
    policy_document: dict
    config: dict


_AWS_KEY_ID = re.compile(r"(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA)[A-Z0-9]{16}")


def _ask(prompt, label: str) -> str:
    value = prompt(label).strip()
    if not value:
        raise BackupSetupAbort(f"{label}が未入力です")
    return value


def _ask_int(prompt, label: str) -> int:
    value = _ask(prompt, label)
    try:
        number = int(value, 10)
    except ValueError:
        raise BackupSetupError(f"{label}は1以上の整数で入力してください") from None
    if number < 1 or str(number) != value:
        raise BackupSetupError(f"{label}は1以上の整数で入力してください")
    return number


def _ask_confirmed(prompt, label: str) -> bool:
    value = _ask(prompt, label + "（確認した場合だけ はい と入力）: ")
    if value not in ("はい", "yes"):
        raise BackupSetupAbort(f"{label}を確認できないため保存しません")
    return True


def _canonical_private_directory(raw: str, label: str) -> tuple[Path, object]:
    path = Path(raw)
    try:
        backup_evidence.require_private_directory(path)
    except (OSError, backup_evidence.BackupError):
        raise BackupSetupError(
            f"{label}は既存・本人所有・権限0700・symlinkを経由しないcanonicalな絶対パスにしてください。"
            "既存ディレクトリの権限はsetupでは変更しません") from None
    return path, path.stat()


def _cloud_document(prompt, printout) -> dict:
    """Collect owner-explicit cloud transport metadata, never credential values."""
    endpoint = _ask(prompt, "クラウドのS3互換endpoint（https://ホスト[:port]。path・queryなし）: ")
    try:
        cloud_s3.validate_endpoint(endpoint)
    except backup_evidence.BackupError:
        raise BackupSetupError("endpointはpath・query・認証情報を含まないHTTPS URLにしてください") from None
    bucket = _ask(prompt, "クラウドのbucket名: ")
    region = _ask(prompt, "クラウドの国内region（施設の契約で確認した値）: ")
    jurisdiction = _ask(prompt, "保存先の法域 region_jurisdiction（日本国内を確認して jp と入力）: ")
    if jurisdiction != "jp":
        raise BackupSetupError("region_jurisdictionはjpだけを明示できます")
    url_style = _ask(prompt, "S3のURL形式 url_style（path または virtual）: ")
    if url_style not in ("path", "virtual"):
        raise BackupSetupError("url_styleはpathまたはvirtualにしてください")
    env_names = []
    for label in (
        "write専用access keyを入れる.env変数名",
        "write専用secret keyを入れる.env変数名",
        "read専用access keyを入れる.env変数名",
        "read専用secret keyを入れる.env変数名",
    ):
        name = _ask(prompt, label + "（大文字・数字・_。値そのものは入力しない）: ")
        if (re.fullmatch(r"[A-Z][A-Z0-9_]{2,127}", name) is None
                or "_" not in name or _AWS_KEY_ID.fullmatch(name)):
            # The rejected text may be a pasted secret, so it is never echoed back.
            raise BackupSetupError(
                "入力したのは環境変数の「名前」として使えません。.envに登録する変数の名前"
                "（大文字・数字・_で、_を含む）を入力してください。access keyやsecret keyの値は入力しないでください")
        env_names.append(name)
    if len(set(env_names)) != 4:
        raise BackupSetupError("write専用とread専用の4つの変数名はすべて別にしてください")
    timeout_seconds = _ask_int(prompt, "クラウド応答のtimeout_seconds（1〜30）: ")
    if timeout_seconds > 30:
        raise BackupSetupError("timeout_secondsは1〜30にしてください")
    require_lock = _ask_confirmed(prompt, "Object LockのCOMPLIANCE保持は必須です。この条件で続けますか？")
    min_retention = _ask_int(prompt, "Object Lockに要求する最小残存秒数 min_retention_seconds: ")
    printout("クラウド認証情報の値はsetupに入力せず、policyにも保存しません。"
             "write専用とread専用を分けて、0600の.envへ登録してください。")
    document = {
        "endpoint": endpoint,
        "bucket": bucket,
        "region": region,
        "region_jurisdiction": jurisdiction,
        "url_style": url_style,
        "write_access_key_env": env_names[0],
        "write_secret_key_env": env_names[1],
        "read_access_key_env": env_names[2],
        "read_secret_key_env": env_names[3],
        "timeout_seconds": timeout_seconds,
        "require_object_lock": require_lock,
        "min_retention_seconds": min_retention,
    }
    try:
        cloud_s3.validate_cloud_policy(backup_evidence.CloudPolicy(**document))
    except backup_evidence.BackupError:
        raise BackupSetupError(
            "クラウドの項目（bucket名・region・変数名・保持秒数など）が既存の検査を通りません。"
            "bucket名は小文字・数字・.・-、regionは国内の値にしてください。policyは保存していません") from None
    return document


def collect_backup_plan(*, prompt=None, printout=None) -> BackupSetupPlan:
    """Collect explicit owner answers and inspect the backup directories.

    Cloud upload is an optional second copy of the locally created encrypted
    bundle. The setup never collects or writes cloud credential values.
    """
    prompt = prompt or input
    printout = printout or print
    printout("暗号化外部バックアップの設定です。実データの保存先・保持・削除・鍵保管は所有者が決めます。")
    printout("クラウド保存は、ローカル媒体へ作った暗号化bundleを複写する第二の保存先です。クラウドだけの構成はありません。")
    destination_kind = _ask(prompt, "保存構成を選んでください。1: 外付けSSDなどのローカル媒体のみ / 2: ローカル媒体とクラウド [1/2]: ")
    if destination_kind not in ("1", "2"):
        raise BackupSetupAbort("保存構成を選ばなかったため保存しません")
    include_cloud = destination_kind == "2"

    destination_raw = _ask(prompt, "暗号化バックアップの保存先ディレクトリ（既存・権限0700の絶対パス）: ")
    destination, destination_stat = _canonical_private_directory(destination_raw, "保存先ディレクトリ")
    scratch_raw = _ask(prompt, "平文の作業用scratchディレクトリ（既存・権限0700の絶対パス）: ")
    scratch, _ = _canonical_private_directory(scratch_raw, "scratchディレクトリ")
    policy_path_raw = _ask(prompt, "新しく作るpolicy JSONのパス（親ディレクトリは既存・権限0700）: ")
    policy_path = Path(policy_path_raw)
    try:
        backup_evidence.require_private_directory(policy_path.parent)
    except (OSError, backup_evidence.BackupError):
        raise BackupSetupError("policy JSONの親ディレクトリは既存・本人所有・権限0700のcanonicalな絶対パスにしてください") from None
    if not policy_path.is_absolute() or policy_path.resolve() != policy_path:
        raise BackupSetupError("policy JSONはsymlinkを経由しないcanonicalな絶対パスにしてください")
    if policy_path.exists() or policy_path.is_symlink():
        raise BackupSetupError("policy JSONは新しいファイルを指定してください。既存ファイルは上書きしません")

    policy_id = _ask(prompt, "policy_id（患者情報を含まない英数字・_・-）: ")
    key_custody = _ask_confirmed(prompt, "鍵の端末外での保管方法と回復責任を決めましたか？")
    allow_openssl = _ask_confirmed(prompt, "macOS同梱の固定OpenSSLを使うことを承認しますか？")
    max_snapshots = _ask_int(prompt, "保存するbundle数の容量上限 max_snapshots（自動削除ではありません）: ")
    deletion = _ask(prompt, "削除方針 deletion（手動削除だけを確認して manual と入力）: ")
    if deletion != "manual":
        raise BackupSetupError("deletionはmanualだけを明示できます。自動削除は実装しません")
    max_rpo_seconds = _ask_int(prompt, "最後の正常収集から許容する最大秒数 max_rpo_seconds: ")
    max_snapshot_bytes = _ask_int(prompt, "元DBと復号DBに許可する最大バイト数 max_snapshot_bytes: ")

    snapshot_kind = _ask(prompt, "backup元を選んでください。1: 日次backupディレクトリ / 2: 固定の静的DBファイル [1/2]: ")
    if snapshot_kind == "1":
        snapshot_dir = _ask(prompt, "日次backupディレクトリ（既存・権限0700の絶対パス）: ")
        _canonical_private_directory(snapshot_dir, "日次backupディレクトリ")
        source = {"snapshot_dir": snapshot_dir}
    elif snapshot_kind == "2":
        snapshot = _ask(prompt, "固定の静的DBファイル（絶対パス）: ")
        if not Path(snapshot).is_absolute():
            raise BackupSetupError("固定の静的DBファイルは絶対パスで入力してください")
        source = {"snapshot": snapshot}
    else:
        raise BackupSetupAbort("backup元を選ばなかったため保存しません")

    schedule = _ask(prompt, "定期実行のcron式 schedule（例 15 3 * * *。時刻は所有者が決めます）: ")
    verify_interval_s = _ask_int(prompt, "verify証拠に許す経過秒数 verify_interval_s: ")
    drill_interval_s = _ask_int(prompt, "drill証拠に許す経過秒数 drill_interval_s: ")

    document = {
        "destination": str(destination),
        "destination_device": destination_stat.st_dev,
        "destination_inode": destination_stat.st_ino,
        "scratch_dir": str(scratch),
        "policy_id": policy_id,
        "key_custody_confirmed": key_custody,
        "allow_os_openssl": allow_openssl,
        "max_snapshots": max_snapshots,
        "deletion": deletion,
        "max_rpo_seconds": max_rpo_seconds,
        "max_snapshot_bytes": max_snapshot_bytes,
    }
    if include_cloud:
        document["cloud"] = _cloud_document(prompt, printout)
    config = {
        "enabled": True,
        "policy": str(policy_path),
        **source,
        "schedule": schedule,
        "verify_interval_s": verify_interval_s,
        "drill_interval_s": drill_interval_s,
    }
    return BackupSetupPlan(str(policy_path), document, config)


def _policy_from_document(document: dict) -> backup_evidence.BackupPolicy:
    try:
        document = dict(document)
        cloud = document.get("cloud")
        if cloud is not None:
            if not isinstance(cloud, dict):
                raise backup_evidence.BackupError("backup_cloud_policy_required")
            document["cloud"] = backup_evidence.CloudPolicy(**cloud)
        return backup_evidence.BackupPolicy(**document)
    except TypeError:
        raise BackupSetupError("policyの項目が既存契約に合いません") from None


def write_backup_policy(plan: BackupSetupPlan) -> backup_evidence.BackupPolicy:
    """Write a new private policy only after the same inspection the backup CLI uses."""
    try:
        policy = _policy_from_document(plan.policy_document)
        policy.validate()
    except (OSError, backup_evidence.BackupError) as error:
        raise BackupSetupError("保存先・scratch・device/inode pinが既存の検査を通りません。policyは保存していません") from error
    raw = json.dumps({**plan.policy_document, "scheduled": True},
                     ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False).encode("utf-8") + b"\n"
    try:
        safe_io.publish_new_bytes(plan.policy_path, raw)
        loaded, scheduled = backup_evidence.load_policy(plan.policy_path, require_scheduled=True)
        if scheduled is not True or loaded is None:
            raise backup_evidence.BackupError("backup_policy_required")
        loaded.validate()
    except (OSError, backup_evidence.BackupError, ValueError, RecursionError) as error:
        raise BackupSetupError("policy JSONを私有ファイルとして保存・再検証できませんでした") from error
    if any(getattr(loaded, key) != getattr(policy, key) for key in asdict(policy)):
        raise BackupSetupError("保存したpolicyの読戻しが入力と一致しません")
    return loaded


def offer_keygen(policy: backup_evidence.BackupPolicy, *, prompt=None, printout=None, keygen=None) -> bool:
    """Optionally run the existing interactive keygen and print only the terminal escrow copy."""
    prompt = prompt or input
    printout = printout or print
    answer = prompt("暗号化鍵を今この端末で生成しますか？生成する場合だけ はい と入力: ").strip()
    if answer not in ("はい", "yes"):
        printout("鍵の生成は行いませんでした。policyとconfigの保存とは別に、後で既存の mcs_backup.py keygen を使えます。")
        return False
    state_dir = prompt("鍵とbackup証拠のstateディレクトリ（既存・権限0700の絶対パス）: ").strip()
    reason = prompt("鍵生成の理由（非機密の短い説明。escrow記録に残ります）: ").strip()
    if not reason:
        raise BackupSetupAbort("鍵生成の理由がないため生成しません")
    try:
        backup_evidence.open_records(state_dir, policy)
    except (OSError, backup_evidence.BackupError) as error:
        raise BackupSetupError("stateディレクトリが既存の私有性・分離の検査を通りません。鍵は生成していません") from error
    if keygen is None:
        import mcs_backup
        keygen = mcs_backup.keygen
    try:
        result = keygen(state_dir, show_escrow=True, confirm_human=True, reason=reason)
    except (OSError, backup_evidence.BackupError) as error:
        raise BackupSetupError("既存のkeygen手順を完了できませんでした。鍵は使えるとみなさず状態を確認してください") from error
    printout("暗号化鍵を生成しました。次の16進文字列を今この端末で紙に控え、端末やクラウドへ保存しないでください:")
    printout(result["escrow_key_hex"])
    printout("紙の控えから鍵を取り出すescrow訓練を、実データだけに頼る前に実施してください。")
    return True

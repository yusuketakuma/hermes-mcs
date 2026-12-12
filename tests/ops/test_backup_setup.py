"""Fully synthetic interactive setup tests for the encrypted-backup owner contract."""
import json
import os
from pathlib import Path

import pytest

import backup_evidence
import backup_setup
from backup_config import validate_backup_config


def _private(path: Path) -> Path:
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def _answers(tmp_path, *, destination=None, snapshot_dir=None):
    destination = destination or _private(tmp_path / "external")
    scratch = _private(tmp_path / "scratch")
    state = _private(tmp_path / "state")
    policy = tmp_path / "state" / "policy.json"
    snapshot_dir = snapshot_dir or _private(tmp_path / "snapshots")
    values = iter([
        "1", str(destination), str(scratch), str(policy), "synthetic-policy",
        "はい", "はい", "3", "manual", "3600", "1048576", "1", str(snapshot_dir),
        "15 3 * * *", "7200", "86400",
    ])
    return values, policy, destination, scratch, state


def test_collect_and_write_policy_uses_existing_contract_with_synthetic_directories(tmp_path):
    values, policy_path, destination, scratch, _ = _answers(tmp_path)
    plan = backup_setup.collect_backup_plan(prompt=lambda _label: next(values), printout=lambda *_args: None)
    assert validate_backup_config(plan.config) is None
    policy = backup_setup.write_backup_policy(plan)
    loaded, scheduled = backup_evidence.load_policy(policy_path, require_scheduled=True)
    assert scheduled is True
    assert loaded == policy
    assert os.stat(policy_path).st_mode & 0o777 == 0o600
    assert policy.destination == str(destination)
    assert policy.destination_device == destination.stat().st_dev
    assert policy.destination_inode == destination.stat().st_ino
    assert policy.scratch_dir == str(scratch)
    assert policy.deletion == "manual"
    assert "periodic_drill" not in json.loads(policy_path.read_text())


def test_first_run_custody_question_is_a_responsibility_not_a_completed_copy(tmp_path):
    values, *_ = _answers(tmp_path)
    labels = []
    backup_setup.collect_backup_plan(prompt=lambda label: labels.append(label) or next(values),
                                     printout=lambda *_args: None)
    custody = next(label for label in labels if "回復責任" in label)
    assert "保管方法" in custody and "控えた" not in custody


def _cloud_values():
    return [
        "https://s3.ap-northeast-1.amazonaws.com", "synthetic-backup-bucket",
        "ap-northeast-1", "jp", "path",
        "SYNTHETIC_WRITE_ACCESS_KEY", "SYNTHETIC_WRITE_SECRET_KEY",
        "SYNTHETIC_READ_ACCESS_KEY", "SYNTHETIC_READ_SECRET_KEY",
        "10", "はい", "3024000",
    ]


def test_cloud_destination_adds_policy_metadata_without_credential_values(tmp_path):
    values, policy_path, *_ = _answers(tmp_path)
    values = list(values)
    values[0] = "2"
    values.extend(_cloud_values())
    printed = []
    answers = iter(values)
    plan = backup_setup.collect_backup_plan(prompt=lambda _label: next(answers), printout=printed.append)
    policy = backup_setup.write_backup_policy(plan)
    assert policy.cloud is not None
    assert policy.cloud.endpoint == "https://s3.ap-northeast-1.amazonaws.com"
    assert policy.cloud.write_access_key_env == "SYNTHETIC_WRITE_ACCESS_KEY"
    document = json.loads(policy_path.read_text())
    assert document["cloud"]["require_object_lock"] is True
    assert "SECRET_VALUE" not in policy_path.read_text()
    assert any("認証情報の値はsetupに入力せず" in line for line in printed)


def test_cloud_endpoint_and_credential_names_are_owner_validated(tmp_path):
    values, policy_path, *_ = _answers(tmp_path)
    values = list(values)
    values[0] = "2"
    cloud = _cloud_values()
    cloud[0] = "http://cloud.example"
    values.extend(cloud)
    answers = iter(values)
    with pytest.raises(backup_setup.BackupSetupError, match="HTTPS"):
        backup_setup.collect_backup_plan(prompt=lambda _label: next(answers), printout=lambda *_args: None)
    assert not policy_path.exists()

    values, policy_path, *_ = _answers(tmp_path)
    values = list(values)
    values[0] = "2"
    cloud = _cloud_values()
    cloud[7] = cloud[5]
    values.extend(cloud)
    answers = iter(values)
    with pytest.raises(backup_setup.BackupSetupError, match="4つの変数名"):
        backup_setup.collect_backup_plan(prompt=lambda _label: next(answers), printout=lambda *_args: None)
    assert not policy_path.exists()


def test_wrong_permissions_symlink_and_pin_mismatch_do_not_save_policy(tmp_path):
    bad_destination = _private(tmp_path / "external")
    bad_destination.chmod(0o755)
    values, policy_path, *_ = _answers(tmp_path, destination=bad_destination)
    with pytest.raises(backup_setup.BackupSetupError, match="権限0700"):
        backup_setup.collect_backup_plan(prompt=lambda _label: next(values), printout=lambda *_args: None)
    assert not policy_path.exists()

    real = _private(tmp_path / "real-external")
    link = tmp_path / "linked-external"
    link.symlink_to(real, target_is_directory=True)
    values, policy_path, *_ = _answers(tmp_path, destination=Path(link))
    with pytest.raises(backup_setup.BackupSetupError, match="symlink"):
        backup_setup.collect_backup_plan(prompt=lambda _label: next(values), printout=lambda *_args: None)
    assert not policy_path.exists()

    values, policy_path, *_ = _answers(tmp_path, destination=_private(tmp_path / "good-external"))
    plan = backup_setup.collect_backup_plan(prompt=lambda _label: next(values), printout=lambda *_args: None)
    broken = backup_setup.BackupSetupPlan(
        plan.policy_path, {**plan.policy_document, "destination_inode": plan.policy_document["destination_inode"] + 1},
        plan.config)
    with pytest.raises(backup_setup.BackupSetupError, match="device/inode"):
        backup_setup.write_backup_policy(broken)
    assert not Path(plan.policy_path).exists()


def test_retention_and_deletion_require_explicit_owner_values(tmp_path):
    values, *_ = _answers(tmp_path)
    prompts = iter(values)

    def prompt(label):
        value = next(prompts)
        if "max_snapshots" in label:
            return ""
        return value

    with pytest.raises(backup_setup.BackupSetupAbort):
        backup_setup.collect_backup_plan(prompt=prompt, printout=lambda *_args: None)

    values, *_ = _answers(tmp_path)
    prompts = iter(values)

    def prompt_deletion(label):
        value = next(prompts)
        if "deletion" in label:
            return "automatic"
        return value

    with pytest.raises(backup_setup.BackupSetupError, match="manual"):
        backup_setup.collect_backup_plan(prompt=prompt_deletion, printout=lambda *_args: None)


def test_cmd_backup_saves_policy_and_existing_config_without_keygen(tmp_path, monkeypatch, capsys):
    import builtins
    from types import SimpleNamespace

    import mcs_setup
    import setup_config_snapshot

    tmp_path.chmod(0o700)
    config_path = tmp_path / "config.json"
    original = {"mcs_login_id": "synthetic", "mcs_account_user_id": 77, "notify_target": "local"}
    config_path.write_text(json.dumps(original))
    config_path.chmod(0o600)
    monkeypatch.setattr(mcs_setup, "CONF_PATH", str(config_path))
    monkeypatch.setattr(setup_config_snapshot, "CONF_PATH", str(config_path))
    monkeypatch.setattr(mcs_setup.sys.stdin, "isatty", lambda: True)
    values, policy_path, *_ = _answers(tmp_path)
    values = iter(list(values) + ["no"])
    monkeypatch.setattr(builtins, "input", lambda _label: next(values))

    assert mcs_setup.cmd_backup(SimpleNamespace()) == 0
    saved = json.loads(config_path.read_text())
    assert saved["backup"]["enabled"] is True
    assert saved["backup"]["policy"] == str(policy_path)
    assert saved["backup"]["schedule"] == "15 3 * * *"
    assert saved["mcs_login_id"] == "synthetic"
    assert policy_path.exists()
    assert "暗号化外部バックアップのpolicyとconfig.json.backupを保存しました" in capsys.readouterr().out


def test_keygen_offer_uses_existing_keygen_only_after_private_state_check(tmp_path):
    values, _, _, scratch, state = _answers(tmp_path)
    plan = backup_setup.collect_backup_plan(prompt=lambda _label: next(values), printout=lambda *_args: None)
    policy = backup_setup.write_backup_policy(plan)
    prompts = iter(["はい", str(state), "合成のescrow確認"])
    printed = []
    calls = []

    def keygen(state_dir, *, show_escrow, confirm_human, reason):
        calls.append((state_dir, show_escrow, confirm_human, reason))
        return {"escrow_key_hex": "a" * 64}

    assert backup_setup.offer_keygen(policy, prompt=lambda _label: next(prompts), printout=printed.append, keygen=keygen) is True
    assert calls == [(str(state), True, True, "合成のescrow確認")]
    assert "a" * 64 in printed
    assert any("escrow訓練" in line for line in printed)
    assert str(scratch) != str(state)


def test_fixed_snapshot_remains_available_for_same_day_pair_layout(tmp_path):
    values, policy_path, *_ = _answers(tmp_path)
    values = list(values)
    fixed_source = str(tmp_path / "backups" / "ledger-20261207.db")
    values[11] = "2"
    values[12] = fixed_source
    answers = iter(values)
    plan = backup_setup.collect_backup_plan(prompt=lambda _label: next(answers),
                                            printout=lambda *_args: None)
    assert plan.config["snapshot"] == fixed_source
    assert "snapshot_dir" not in plan.config
    assert not policy_path.exists()


def _collect_cloud(tmp_path, mutate):
    values, policy_path, *_ = _answers(tmp_path)
    values = list(values)
    values[0] = "2"
    cloud = _cloud_values()
    mutate(cloud)
    values.extend(cloud)
    answers = iter(values)
    labels = []

    def prompt(label):
        labels.append(label)
        return next(answers)

    return policy_path, prompt, labels


@pytest.mark.parametrize("index,value,message", [
    (0, "https://cloud.example/path", "HTTPS"),
    (0, "https://cloud.example?x=1", "HTTPS"),
    (0, "https://user:pw@cloud.example", "HTTPS"),
    (3, "us", "jp"),
    (4, "bucket", "path"),
    (9, "31", "1〜30"),
])
def test_cloud_endpoint_jurisdiction_style_and_timeout_are_rejected(tmp_path, index, value, message):
    def mutate(cloud):
        cloud[index] = value

    policy_path, prompt, _ = _collect_cloud(tmp_path, mutate)
    with pytest.raises(backup_setup.BackupSetupError, match=message):
        backup_setup.collect_backup_plan(prompt=prompt, printout=lambda *_args: None)
    assert not policy_path.exists()


@pytest.mark.parametrize("secret", ["AKIAIOSFODNN7EXAMPLE", "ASIAIOSFODNN7EXAMPLE", "NOUNDERSCOREHERE"])
def test_credential_value_shaped_names_are_rejected_without_echo(tmp_path, secret):
    def mutate(cloud):
        cloud[5] = secret

    policy_path, prompt, _ = _collect_cloud(tmp_path, mutate)
    with pytest.raises(backup_setup.BackupSetupError, match="名前") as raised:
        backup_setup.collect_backup_plan(prompt=prompt, printout=lambda *_args: None)
    assert secret not in str(raised.value)
    assert not policy_path.exists()


def test_cloud_field_errors_are_reported_at_collection_and_not_as_pin_errors(tmp_path):
    def mutate(cloud):
        cloud[1] = "Bad_Bucket"

    policy_path, prompt, _ = _collect_cloud(tmp_path, mutate)
    with pytest.raises(backup_setup.BackupSetupError, match="クラウドの項目") as raised:
        backup_setup.collect_backup_plan(prompt=prompt, printout=lambda *_args: None)
    assert "device/inode" not in str(raised.value)
    assert not policy_path.exists()


def test_object_lock_prompt_states_the_requirement_and_policy_is_private(tmp_path):
    policy_path, prompt, labels = _collect_cloud(tmp_path, lambda cloud: None)
    plan = backup_setup.collect_backup_plan(prompt=prompt, printout=lambda *_args: None)
    lock = next(label for label in labels if "Object Lock" in label and "必須" in label)
    assert "必須にしますか" not in lock
    backup_setup.write_backup_policy(plan)
    assert os.stat(policy_path).st_mode & 0o777 == 0o600

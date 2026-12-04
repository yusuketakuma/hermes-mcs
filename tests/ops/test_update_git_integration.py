"""Offline real-Git integration boundaries for update apply, rollback and recovery."""
import json
import os
import shlex
import stat
import subprocess
import time
from pathlib import Path

import pytest

import mcs_update
import mcs_util
import service_contract
import service_management
import update_apply
import update_discovery
from mcs_update_testkit import _apply_env as _apply_env, prepared_run_log as prepared_run_log, updater as updater
from ops_testkit import _git, _make_repo, in_process_post_merge, patch_lifecycle_lookup


def _patch_repo(monkeypatch, repo):
    patch_lifecycle_lookup(monkeypatch, mcs_update, "REPO", str(repo))


def _stub_recovery_services(monkeypatch):
    monkeypatch.setattr(service_contract, "RESIDENT_LABELS", ())
    monkeypatch.setattr(service_contract, "WATCHER_LABELS", ())
    patch_lifecycle_lookup(monkeypatch, mcs_update, "_enqueue_notice", lambda *a, **k: True)
    patch_lifecycle_lookup(monkeypatch, mcs_update, "restart_agents", lambda *a, **k: [])
    patch_lifecycle_lookup(monkeypatch, mcs_update, "restart_services", lambda *a, **k: None)
    patch_lifecycle_lookup(monkeypatch, mcs_update, "_services_reconcile", lambda: None)
    patch_lifecycle_lookup(monkeypatch, mcs_update, "_postcheck", lambda *a: [])
    monkeypatch.setattr(service_management, "retire_to_snapshot", lambda *a, **k: [])
    monkeypatch.setattr(mcs_util, "load_config", lambda: {"runtime_mode": "hermes"})


def test_apply_fast_forward_real_git_applies_file_mode_and_deletion(updater, prepared_run_log, tmp_path, monkeypatch):
    repo = _apply_env(updater, monkeypatch)
    monkeypatch.setattr(updater, "_run_post_merge", in_process_post_merge(updater, monkeypatch))
    monkeypatch.setattr(update_apply, "_run_post_merge", updater._run_post_merge)
    work = tmp_path / "remote-work"
    (work / "f.txt").unlink()
    tool = work / "tool.sh"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "file mode and deletion")
    _git(work, "tag", "v1.2.0")
    _git(work, "push", "-q", str(tmp_path / "remote.git"), "main", "v1.2.0")
    sha = _git(work, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.setattr(update_discovery, "remote_tag_sha", lambda tag, **_kwargs: sha)

    assert updater.apply("v1.2.0", sha, "cid-real-git-merge") == 0

    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == sha
    assert not (repo / "f.txt").exists()
    assert (repo / "tool.sh").stat().st_mode & stat.S_IXUSR
    assert _git(repo, "ls-files", "-s", "tool.sh").stdout.startswith("100755")


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_apply_refuses_a_hidden_tracked_modification_before_merge(
        updater, prepared_run_log, tmp_path, monkeypatch, flag):
    repo = _apply_env(updater, monkeypatch)
    monkeypatch.setattr(updater, "_run_post_merge", in_process_post_merge(updater, monkeypatch))
    monkeypatch.setattr(update_apply, "_run_post_merge", updater._run_post_merge)
    work = tmp_path / "remote-work"
    (work / "other.txt").write_text("target-only change\n")
    _git(work, "add", "other.txt")
    _git(work, "commit", "-qm", "target without f.txt change")
    _git(work, "tag", "v1.2.0")
    _git(work, "push", "-q", str(tmp_path / "remote.git"), "main", "v1.2.0")
    sha = _git(work, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.setattr(update_discovery, "remote_tag_sha", lambda tag, **_kwargs: sha)
    before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "f.txt").write_text("manual hidden edit")
    _git(repo, "update-index", flag, "f.txt")
    assert not _git(repo, "status", "--porcelain", "-uno").stdout

    assert updater.apply("v1.2.0", sha, "cid-hidden-index") == 1

    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == before
    assert (repo / "f.txt").read_text() == "manual hidden edit"
    state = updater.journal_store.load_state(updater.STATE_PATH)
    assert "tree_dirty" in state["attempts"]["v1.2.0"]["detail"]


def _type_transition_repo(tmp_path):
    repo, _ = _make_repo(tmp_path)
    link = repo / "linked-tool"
    link.symlink_to("f.txt")
    script = repo / "tool.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o644)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "previous file types")
    prev = _git(repo, "rev-parse", "HEAD").stdout.strip()
    link.unlink()
    script.chmod(0o755)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "target file types")
    target = _git(repo, "rev-parse", "HEAD").stdout.strip()
    return repo, prev, target


def test_rollback_reset_real_git_restores_symlink_and_executable_bit(updater, tmp_path, monkeypatch):
    repo, prev, target = _type_transition_repo(tmp_path)
    _patch_repo(monkeypatch, repo)
    _stub_recovery_services(monkeypatch)
    patch_lifecycle_lookup(monkeypatch, mcs_update, "_rollback_layout_error", lambda entry: None)

    updater._rollback_tree({"sha": target, "prev_sha": prev})

    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == prev
    assert (repo / "linked-tool").is_symlink()
    assert os.readlink(repo / "linked-tool") == "f.txt"
    assert not (repo / "tool.sh").stat().st_mode & stat.S_IXUSR
    assert _git(repo, "ls-files", "-s", "tool.sh").stdout.startswith("100644")


def test_rollback_reset_real_git_refuses_a_nonfile_at_a_tracked_path(updater, tmp_path, monkeypatch):
    repo, prev, target = _type_transition_repo(tmp_path)
    _patch_repo(monkeypatch, repo)
    _stub_recovery_services(monkeypatch)
    patch_lifecycle_lookup(monkeypatch, mcs_update, "_rollback_layout_error", lambda entry: None)
    path = repo / "tool.sh"
    path.unlink()
    os.mkfifo(path)
    before = _git(repo, "rev-parse", "HEAD").stdout.strip()

    with pytest.raises(mcs_update.UpdateError, match="content provenance unknown"):
        updater._rollback_tree({"sha": target, "prev_sha": prev})

    assert stat.S_ISFIFO(path.lstat().st_mode)
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == before


def _mixed_target_recovery_repo(updater, tmp_path, monkeypatch):
    repo, _ = _make_repo(tmp_path)
    _patch_repo(monkeypatch, repo)
    _stub_recovery_services(monkeypatch)
    prev = _git(repo, "rev-parse", "v1.0.0").stdout.strip()
    target = _git(repo, "rev-parse", "v1.1.0^{commit}").stdout.strip()
    _git(repo, "checkout", "-q", "--detach", target)
    # A mixed but known tree: the worktree has the previous blob while the index has the target blob.
    (repo / "f.txt").write_text("one")
    state = updater.journal_store.default_state()
    state["applying"] = {"tag": "v1.1.0", "sha": target, "prev_sha": prev,
                         "at": time.time() - 4000}
    state["stages"] = [{"stage": "merge", "at": time.time() - 3000}]
    updater.journal_store.save_state(updater.STATE_PATH, state)
    return repo, prev, target


def test_recovery_removes_a_stale_git_lock_before_real_reset(updater, tmp_path, monkeypatch):
    repo, _prev, target = _mixed_target_recovery_repo(updater, tmp_path, monkeypatch)
    lock = repo / ".git" / "index.lock"
    lock.write_text("")
    old = time.time() - updater.GIT_LOCK_MIN_AGE_S - 60
    os.utime(lock, (old, old))

    assert updater.recover_interrupted() == 0

    assert not lock.exists()
    assert (repo / "f.txt").read_text() == "two"
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == target
    assert updater.journal_store.load_state(updater.STATE_PATH)["applying"] is None


def test_recovery_keeps_a_fresh_git_lock_and_reports_the_failed_reset(updater, tmp_path, monkeypatch):
    repo, _prev, target = _mixed_target_recovery_repo(updater, tmp_path, monkeypatch)
    lock = repo / ".git" / "index.lock"
    lock.write_text("")
    before = (repo / "f.txt").read_bytes()

    assert updater.recover_interrupted() == 1

    assert lock.exists()
    assert (repo / "f.txt").read_bytes() == before
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == target
    assert updater.journal_store.load_state(updater.STATE_PATH)["applying"]["sha"] == target
    report = json.loads(Path(updater.REPORT_PATH).read_text())
    assert report["result"] == "escalate"
    assert report["detail"].startswith("git unverifiable: git_failed: reset")


def _checkout_with_two_heads(path):
    path.mkdir(parents=True)
    git = ["git", "-C", str(path), "-c", "user.email=f@example.invalid", "-c", "user.name=F"]
    subprocess.run(git[:3] + ["init", "-q"], check=True)
    heads = []
    for n in range(2):
        (path / "f").write_text(str(n))
        subprocess.run(git + ["add", "f"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", f"fictional {n}"], check=True)
        heads.append(subprocess.run(git[:3] + ["rev-parse", "HEAD"], check=True,
                                    capture_output=True, text=True).stdout.strip())
    return heads


def test_runtime_restore_checkout_uses_fixed_git_binary_and_isolated_environment(
        updater, tmp_path, monkeypatch):
    checkout = tmp_path / "hermes-agent"
    old_head, new_head = _checkout_with_two_heads(checkout)
    _git(checkout, "checkout", "-q", "--detach", new_head)
    marker = tmp_path / "untrusted-git-ran"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "git"
    fake.write_text("#!/bin/sh\nprintf invoked > " + shlex.quote(str(marker)) + "\nexit 77\n")
    fake.chmod(0o700)
    monkeypatch.setenv("PATH", str(fake_bin) + os.pathsep + "/usr/bin" + os.pathsep + "/bin")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "foreign.git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "foreign"))

    updater._restore_runtime({"runtime_migration": {
        "checkout": str(checkout), "checkout_head": old_head, "checkout_target": new_head,
        "venv": str(tmp_path / "venv"), "backup_path": str(tmp_path / "venv.pre-python314")}})

    assert not marker.exists()
    clean_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    head = subprocess.run(["/usr/bin/git", "-C", str(checkout), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True, env=clean_env).stdout.strip()
    assert head == old_head

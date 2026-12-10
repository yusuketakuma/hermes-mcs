"""Compatibility of the split provider-settings facade with v1.4.2 grep probes."""
import subprocess
from pathlib import Path

import provider_settings
import provider_settings_model


ROOT = Path(__file__).resolve().parents[2]
OLD_PROBE = ["git", "grep", "-q", "-E", "-e", "^SINGLE_FILE_AUTHORITY_VERSION = 3$",
             "HEAD", "--", "mcs/core/provider_settings.py"]


def test_facade_authority_version_matches_model():
    assert provider_settings.SINGLE_FILE_AUTHORITY_VERSION == 3
    assert (provider_settings.SINGLE_FILE_AUTHORITY_VERSION
            == provider_settings_model.SINGLE_FILE_AUTHORITY_VERSION)


def test_v142_update_and_recovery_probe_accepts_split_facade(tmp_path):
    repo = tmp_path / "repo"
    source = repo / "mcs/core/provider_settings.py"
    source.parent.mkdir(parents=True)
    source.write_bytes((ROOT / "mcs/core/provider_settings.py").read_bytes())
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "mcs/core/provider_settings.py"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=synthetic", "-c", "user.email=synthetic@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "synthetic provider facade"],
                   cwd=repo, check=True)
    assert subprocess.run(OLD_PROBE, cwd=repo).returncode == 0

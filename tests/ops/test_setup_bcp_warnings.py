"""bcp_warnings: macOS の BCP 設定を読取りだけで点検する。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "mcs", "ops", "setup"))

import setup_check_warnings  # noqa: E402


def _stub(monkeypatch, platform, fv=None, pm=None):
    monkeypatch.setattr(sys, "platform", platform)

    def fake_run(argv, timeout=5):
        if argv[0] == "/usr/bin/fdesetup":
            return fv
        if argv[0] == "/usr/bin/pmset":
            return pm
        return None
    monkeypatch.setattr(setup_check_warnings, "_run_readonly", fake_run)


PM_OK = " autorestart 1\n sleep 0\n displaysleep 10\n"
PM_NOAUTORESTART = " autorestart 0\n sleep 0\n"
PM_SLEEP_ON = " autorestart 1\n sleep 10\n"


def test_all_on_is_quiet(monkeypatch):
    _stub(monkeypatch, "darwin", fv="FileVault is On.\n", pm=PM_OK)
    assert setup_check_warnings.bcp_warnings() == []


def test_filevault_off(monkeypatch):
    _stub(monkeypatch, "darwin", fv="FileVault is Off.\n", pm=PM_OK)
    out = setup_check_warnings.bcp_warnings()
    assert len(out) == 1 and "FileVault がオフ" in out[0] and "要確認" in out[0]
    assert "自動ログイン" in out[0]


def test_unreadable_is_unknown(monkeypatch):
    _stub(monkeypatch, "darwin", fv=None, pm=None)
    out = setup_check_warnings.bcp_warnings()
    assert any("FileVault の状態を読み取れません" in w for w in out)
    assert any("電源設定" in w for w in out)


def test_autorestart_off_and_sleep_on(monkeypatch):
    _stub(monkeypatch, "darwin", fv="FileVault is On.\n", pm=PM_NOAUTORESTART)
    out = setup_check_warnings.bcp_warnings()
    assert any("停電後の自動起動" in w for w in out)
    _stub(monkeypatch, "darwin", fv="FileVault is On.\n", pm=PM_SLEEP_ON)
    out = setup_check_warnings.bcp_warnings()
    assert any("スリープ" in w for w in out)


def test_linux_is_out_of_scope(monkeypatch):
    _stub(monkeypatch, "linux", fv=None, pm=None)
    out = setup_check_warnings.bcp_warnings()
    assert len(out) == 1 and "macOS のみが対象" in out[0]


def test_run_readonly_never_raises(monkeypatch):
    def boom(*a, **k):
        raise OSError("x")
    monkeypatch.setattr("subprocess.run", boom)
    assert setup_check_warnings._run_readonly(["/usr/bin/fdesetup", "status"]) is None

"""Guided account setup branches for legacy chat and resident staff workspaces."""
from types import SimpleNamespace

import pytest

import account_setup
import homecare_catalog
import homecare_store

HOST = "mac-mini.example-tailnet.ts.net"


def _args(**extra):
    return SimpleNamespace(**({"account_mode": None, "skip_mcs": True, "staff_id": None} | extra))


def _run(args, cfg, home, events, answers=()):
    """Drive the interactive path; an unscripted prompt takes the Enter default."""
    lines, pending = [], list(answers)

    def ask(prompt):
        events.append(("ask", prompt.split("（")[0].split(" [")[0]))
        answer = pending.pop(0) if pending else ""
        if isinstance(answer, BaseException):
            raise answer
        return answer

    return (account_setup.run(args, cfg=cfg, home=home,
                              browser=lambda: events.append("browser") or 0,
                              remote=lambda: events.append("remote") or 0,
                              enroll=lambda **kw: events.append(kw) or 0,
                              ask=ask, out=lines.append), lines)


def _actions(events):
    return [event for event in events if not (isinstance(event, tuple) and event[0] == "ask")]


def _ledger(home):
    path = homecare_store.default_path(home)
    homecare_store.connect(path, homecare_catalog.registry(("pharmacy",)).modules).close()
    return path


def test_branch_defaults_to_mcs_only_for_legacy_chat_and_to_staff_for_tailscale():
    assert account_setup.branch({}) == "mcs-only"
    assert account_setup.branch({"install_args": ["--with-tailscale"]}) == "local-staff"
    assert account_setup.branch({"remote_access": {"tailnet_host": HOST}}) == "local-staff"
    assert account_setup.branch({"install_args": ["--with-tailscale"]}, "mcs-only") == "mcs-only"


def test_mcs_only_branch_never_creates_local_staff_accounts(tmp_path):
    events = []
    result, lines = _run(_args(), {}, tmp_path, events)
    assert result == 0 and events == []
    assert "管理者・スタッフアカウントの登録は省略" in "".join(lines)


def test_local_branch_issues_the_first_admin_enrollment_when_the_register_is_empty(tmp_path):
    _ledger(tmp_path)
    events = []
    cfg = {"remote_access": {"tailnet_host": HOST}}
    result, lines = _run(_args(account_mode="local-staff"), cfg, tmp_path, events)
    assert result == 0
    assert _actions(events) == ["remote", {"first_admin": True, "staff_id": None}]
    assert "最初の管理者" in "".join(lines)


def test_local_branch_issues_a_staff_link_for_a_registered_staff_id(tmp_path):
    path = _ledger(tmp_path)
    db = homecare_store.connect(path, homecare_catalog.registry(("pharmacy",)).modules)
    db.execute("INSERT INTO staff(name,admin,active,version,created_at,updated_at) VALUES('管理者',1,1,1,0,0)")
    db.close()
    events = []
    cfg = {"remote_access": {"tailnet_host": HOST}}
    result, lines = _run(_args(account_mode="local-staff", staff_id=1), cfg, tmp_path, events)
    assert result == 0
    assert _actions(events) == ["remote", {"first_admin": False, "staff_id": 1}]
    assert "30分以内・1回だけ" in "".join(lines)


def test_declining_the_mcs_login_never_opens_the_browser(tmp_path):
    events = []
    result, lines = _run(_args(skip_mcs=False), {}, tmp_path, events, ["n"])
    assert result == 1 and _actions(events) == []
    assert "mcs setup browser" in "".join(lines)


def test_mcs_login_is_judged_on_the_configuration_saved_by_the_browser_step(tmp_path):
    events = []
    reloaded = {"mcs_account_user_id": 7}
    args = _args(skip_mcs=False, reload_config=lambda: reloaded)
    result, lines = _run(args, {}, tmp_path, events)
    assert result == 0 and _actions(events) == ["browser"]
    args = _args(skip_mcs=False, reload_config=lambda: {})
    result, lines = _run(args, {}, tmp_path, [])
    assert result == 1 and "登録されていません" in "".join(lines)


def test_declining_the_remote_check_stops_before_publishing(tmp_path):
    events = []
    cfg = {"remote_access": {"tailnet_host": HOST}}
    result, lines = _run(_args(account_mode="local-staff"), cfg, tmp_path, events, ["n"])
    assert result == 1 and _actions(events) == []
    assert "mcs setup remote" in "".join(lines)


def _one_staff(home):
    path = _ledger(home)
    db = homecare_store.connect(path, homecare_catalog.registry(("pharmacy",)).modules)
    db.execute("INSERT INTO staff(name,admin,active,version,created_at,updated_at) VALUES('管理者',1,1,1,0,0)")
    db.close()


def test_typed_staff_id_issues_that_staff_link(tmp_path):
    _one_staff(tmp_path)
    events = []
    cfg = {"remote_access": {"tailnet_host": HOST}}
    result, _ = _run(_args(account_mode="local-staff"), cfg, tmp_path, events, ["", "1"])
    assert result == 0 and _actions(events) == ["remote", {"first_admin": False, "staff_id": 1}]


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt(), EOFError()])
def test_interrupted_staff_id_prompt_issues_nothing(tmp_path, interrupt):
    _one_staff(tmp_path)
    events = []
    cfg = {"remote_access": {"tailnet_host": HOST}}
    result, lines = _run(_args(account_mode="local-staff"), cfg, tmp_path, events, ["", interrupt])
    assert result == 0 and _actions(events) == ["remote"]
    assert "remote-enroll --staff-id" in "".join(lines)

def test_incomplete_mcs_confirmation_is_not_hidden_by_a_successful_staff_step(tmp_path):
    _ledger(tmp_path)
    events = []
    cfg = {"remote_access": {"tailnet_host": HOST}}
    result, lines = _run(_args(account_mode="local-staff", skip_mcs=False), cfg, tmp_path, events, ["n"])
    assert result == 1
    assert _actions(events) == ["remote", {"first_admin": True, "staff_id": None}]



def test_stamp_actor_guidance_is_explicit_until_both_settings_are_true():
    text = account_setup.stamp_actor_guidance({"metadata_shadow": True})
    assert "metadata_shadow=true" in text and "metadata_actors=true" in text
    assert "無期限保持" in text
    assert account_setup.stamp_actor_guidance(
        {"metadata_shadow": True, "metadata_actors": True}) is None

"""Remote access: a Mac other devices reach saves its tailnet name, publishes with `tailscale serve` and runs resident."""
import argparse
import json
from pathlib import Path
import plistlib
import shutil
import socket
import tempfile
import threading
from types import SimpleNamespace

import pytest

import mcs_config
import mcs_local_chat
import remote_access_setup as remote
import service_contract
import service_launchd

REPO = Path(__file__).resolve().parents[2]
HOST = "mac-mini.example-tailnet.ts.net"


def test_remote_help_names_the_workspace_and_its_recommendation(capsys):
    parser = argparse.ArgumentParser()
    remote.add_parser(parser.add_subparsers(), services=None)
    with pytest.raises(SystemExit) as result:
        parser.parse_args(["remote", "--help"])
    assert result.value.code == 0
    help_text = "".join(capsys.readouterr().out.split())
    assert "MCS訪問薬剤管理" in help_text and "現時点では利用を推奨していません。" in help_text


@pytest.mark.parametrize("value, ok", [
    ({}, True),
    ({"tailnet_host": HOST}, True),
    ({"tailnet_host": HOST, "port": 8770, "route_settings": "/private/route.json"}, True),
    ({"tailnet_host": "mac-mini.local"}, False),
    ({"tailnet_host": HOST, "port": 80}, False),
    ({"tailnet_host": HOST, "route_settings": "route.json"}, False),
    ({"tailnet_host": HOST, "funnel": True}, False),
    ([], False),
])
def test_remote_access_settings_are_checked(value, ok):
    errors, _ = mcs_config.validate_config({"mcs_login_id": "x", "notify_target": "y", "remote_access": value})
    assert (not any(e.startswith("remote_access") for e in errors)) is ok
    assert mcs_config.remote_access({"remote_access": value}) == (value if ok and value else None)


def test_doctor_expects_the_resident_agent_only_on_a_mac_set_up_for_other_devices():
    for mode in ("standalone", "hermes"):
        base = {"runtime_mode": mode, "sdc": {"enabled": False}}
        assert service_contract.REMOTE_ACCESS_LABEL not in service_contract.diagnosed_agent_labels(base)
        assert service_contract.REMOTE_ACCESS_LABEL not in service_contract.diagnosed_agent_labels(base | {"remote_access": {}})
        configured = base | {"remote_access": {"tailnet_host": HOST}}
        assert service_contract.REMOTE_ACCESS_LABEL in service_contract.diagnosed_agent_labels(configured)
    assert service_contract.owns_agent(service_contract.REMOTE_ACCESS_LABEL)

    import environment_diagnostics
    standalone = {"runtime_mode": "standalone", "sdc": {"enabled": False}}
    assert environment_diagnostics.launch_agents_to_check(standalone) == []
    assert environment_diagnostics.launch_agents_to_check(standalone | {"remote_access": {"tailnet_host": HOST}}) == [
        service_contract.REMOTE_ACCESS_LABEL]


@pytest.mark.parametrize("mode", ["standalone", "hermes"])
def test_services_install_and_retire_the_resident_agent_beside_either_runtime(mode, tmp_path, monkeypatch):
    import service_management

    agents = tmp_path / "agents"
    agents.mkdir()
    paths = SimpleNamespace(platform="darwin", agents_dir=str(agents), checkout=str(REPO), uid=501)
    converged = []
    monkeypatch.setattr(service_launchd, "agent_loaded", lambda label, *, paths: False)
    monkeypatch.setattr(service_launchd, "agent_reconcile",
                        lambda label, dst, note, dry, *, paths: converged.append(label) or True)
    # The loaded job runs whatever the plist on disk says: these cases move both together.
    monkeypatch.setattr(service_management, "loaded_remote_settings",
                        lambda *, paths: (agents / "ai.mcs.local-chat.plist").exists() and plistlib.loads(
                            (agents / "ai.mcs.local-chat.plist").read_bytes())["EnvironmentVariables"][
                            "MCS_REMOTE_ACCESS_SETTINGS"] or None)
    retired = []
    monkeypatch.setattr(service_management, "retire_agents",
                        lambda labels, note, dry, *, paths: retired.append(set(labels)) or 0)
    subs = {"PYTHON": "/venv/python3", "REPO": str(REPO), "DATA": str(tmp_path / "data"), "RUN_LOG_HELPER": "/h.py"}
    manifest = {"agents": []}
    cfg = {"runtime_mode": mode, "remote_access": {"tailnet_host": HOST}}
    assert service_management.sync_remote_access(subs, cfg, manifest, lambda _m: None, False, paths=paths) == 0
    assert (agents / "ai.mcs.local-chat.plist").exists() and converged == ["ai.mcs.local-chat"]
    assert manifest["agents"][0]["label"] == "ai.mcs.local-chat" and manifest["agents"][0]["loaded"] is True
    # The agent reads its settings only at start, so a changed port reloads it; unchanged settings do not.
    monkeypatch.setattr(service_launchd, "agent_loaded", lambda label, *, paths: True)
    assert service_management.sync_remote_access(subs, cfg, manifest, lambda _m: None, False, paths=paths) == 0
    assert converged == ["ai.mcs.local-chat"]
    moved = {"runtime_mode": mode, "remote_access": {"tailnet_host": HOST, "port": 9000}}
    assert service_management.sync_remote_access(subs, moved, manifest, lambda _m: None, False, paths=paths) == 0
    assert converged == ["ai.mcs.local-chat"] * 2
    # Editing the route file in place reloads it too: the agent reads the file only at start.
    route = tmp_path / "route.json"
    route.write_text('{"depart_time": "09:00"}')
    routed = {"runtime_mode": mode, "remote_access": {"tailnet_host": HOST, "route_settings": str(route)}}
    assert service_management.sync_remote_access(subs, routed, manifest, lambda _m: None, False, paths=paths) == 0
    route.write_text('{"depart_time": "10:00"}')
    assert service_management.sync_remote_access(subs, routed, manifest, lambda _m: None, False, paths=paths) == 0
    assert converged == ["ai.mcs.local-chat"] * 4
    assert service_management.sync_remote_access(subs, {"runtime_mode": mode, "remote_access": {}}, manifest,
                                                 lambda _m: None, False, paths=paths) == 0
    assert retired == [{"ai.mcs.local-chat"}]


def test_a_symlinked_route_settings_file_does_not_reload_the_resident_agent(tmp_path, monkeypatch):
    import service_management

    agents = tmp_path / "agents"
    agents.mkdir()
    paths = SimpleNamespace(platform="darwin", agents_dir=str(agents), checkout=str(REPO), uid=501)
    converged = []
    monkeypatch.setattr(service_launchd, "agent_loaded", lambda label, *, paths: True)
    monkeypatch.setattr(service_launchd, "agent_reconcile",
                        lambda label, dst, note, dry, *, paths: converged.append(label) or True)
    monkeypatch.setattr(service_management, "loaded_remote_settings",
                        lambda *, paths: (agents / "ai.mcs.local-chat.plist").exists() and plistlib.loads(
                            (agents / "ai.mcs.local-chat.plist").read_bytes())["EnvironmentVariables"][
                            "MCS_REMOTE_ACCESS_SETTINGS"] or None)
    target = tmp_path / "route-target.json"
    target.write_text('{"depart_time": "09:00"}')
    link = tmp_path / "route-link.json"
    link.symlink_to(target)
    subs = {"PYTHON": "/venv/python3", "REPO": str(REPO), "DATA": str(tmp_path / "data"), "RUN_LOG_HELPER": "/h.py"}
    manifest = {"agents": []}
    cfg = {"runtime_mode": "hermes",
           "remote_access": {"tailnet_host": HOST, "route_settings": str(link)}}
    assert service_management.sync_remote_access(subs, cfg, manifest, lambda _m: None, False, paths=paths) == 0
    target.write_text('{"depart_time": "10:00"}')
    assert service_management.sync_remote_access(subs, cfg, manifest, lambda _m: None, False, paths=paths) == 0
    assert converged == ["ai.mcs.local-chat"]


def test_a_code_change_under_the_loaded_sources_reloads_the_resident_agent(tmp_path, monkeypatch):
    import service_management

    # An update or rollback changes the code the running workspace imported at start, settings unchanged.
    checkout = tmp_path / "checkout"
    (checkout / "deployment/launchagents").mkdir(parents=True)
    shutil.copy(REPO / "deployment/launchagents" / f"{service_contract.REMOTE_ACCESS_LABEL}.plist",
                checkout / "deployment/launchagents")
    module = checkout / "mcs/ops/mcs_local_chat.py"
    module.parent.mkdir(parents=True)
    module.write_text("VERSION = 1\n")
    (checkout / "mcs/ops/__pycache__").mkdir()
    agents = tmp_path / "agents"
    agents.mkdir()
    paths = SimpleNamespace(platform="darwin", agents_dir=str(agents), checkout=str(checkout), uid=501)
    converged = []
    monkeypatch.setattr(service_launchd, "agent_loaded", lambda label, *, paths: True)
    monkeypatch.setattr(service_launchd, "agent_reconcile",
                        lambda label, dst, note, dry, *, paths: converged.append(label) or True)
    monkeypatch.setattr(service_management, "loaded_remote_settings",
                        lambda *, paths: (agents / "ai.mcs.local-chat.plist").exists() and plistlib.loads(
                            (agents / "ai.mcs.local-chat.plist").read_bytes())["EnvironmentVariables"][
                            "MCS_REMOTE_ACCESS_SETTINGS"] or None)
    subs = {"PYTHON": "/venv/python3", "REPO": str(checkout), "DATA": str(tmp_path / "data"), "RUN_LOG_HELPER": "/h.py"}
    cfg = {"runtime_mode": "hermes", "remote_access": {"tailnet_host": HOST}}

    def sync():
        assert service_management.sync_remote_access(subs, cfg, {"agents": []}, lambda _m: None, False,
                                                     paths=paths) == 0

    sync()
    assert converged == ["ai.mcs.local-chat"]
    # Bytecode caches the process writes itself are not a code change.
    (checkout / "mcs/ops/__pycache__/mcs_local_chat.cpython-314.pyc").write_bytes(b"cache")
    sync()
    assert converged == ["ai.mcs.local-chat"]
    module.write_text("VERSION = 2\n")
    sync()
    assert converged == ["ai.mcs.local-chat"] * 2
    (checkout / "mcs/views/local_chat").mkdir(parents=True)
    (checkout / "mcs/views/local_chat/homecare.js").write_text("// new route\n")
    sync()
    assert converged == ["ai.mcs.local-chat"] * 3


def test_a_symlinked_source_file_does_not_rehash_or_follow_its_target(tmp_path, monkeypatch):
    import service_management

    checkout = tmp_path / "checkout"
    (checkout / "deployment/launchagents").mkdir(parents=True)
    shutil.copy(REPO / "deployment/launchagents" / f"{service_contract.REMOTE_ACCESS_LABEL}.plist",
                checkout / "deployment/launchagents")
    module_dir = checkout / "mcs/ops"
    module_dir.mkdir(parents=True)
    outside = tmp_path / "outside.py"
    outside.write_text("VERSION = 1\n")
    (module_dir / "mcs_local_chat.py").symlink_to(outside)
    agents = tmp_path / "agents"
    agents.mkdir()
    paths = SimpleNamespace(platform="darwin", agents_dir=str(agents), checkout=str(checkout), uid=501)
    converged = []
    monkeypatch.setattr(service_launchd, "agent_loaded", lambda label, *, paths: True)
    monkeypatch.setattr(service_launchd, "agent_reconcile",
                        lambda label, dst, note, dry, *, paths: converged.append(label) or True)
    monkeypatch.setattr(service_management, "loaded_remote_settings",
                        lambda *, paths: (agents / "ai.mcs.local-chat.plist").exists() and plistlib.loads(
                            (agents / "ai.mcs.local-chat.plist").read_bytes())["EnvironmentVariables"][
                            "MCS_REMOTE_ACCESS_SETTINGS"] or None)
    subs = {"PYTHON": "/venv/python3", "REPO": str(checkout), "DATA": str(tmp_path / "data"), "RUN_LOG_HELPER": "/h.py"}
    cfg = {"runtime_mode": "hermes", "remote_access": {"tailnet_host": HOST}}

    def sync():
        assert service_management.sync_remote_access(subs, cfg, {"agents": []}, lambda _m: None, False,
                                                     paths=paths) == 0

    sync()
    outside.write_text("VERSION = 2\n")
    sync()
    assert converged == ["ai.mcs.local-chat"]


def test_a_reload_left_to_the_waiter_stays_pending_until_the_loaded_job_runs_the_saved_settings(tmp_path, monkeypatch):
    import service_management

    agents = tmp_path / "agents"
    agents.mkdir()
    paths = SimpleNamespace(platform="darwin", agents_dir=str(agents), checkout=str(REPO), uid=501)
    subs = {"PYTHON": "/venv/python3", "REPO": str(REPO), "DATA": str(tmp_path / "data"), "RUN_LOG_HELPER": "/h.py"}
    reloads, notes = [], []
    # The old job is still draining: launchd lists it with the settings it started with, and the reload is
    # handed to a waiter that may time out.
    monkeypatch.setattr(service_launchd, "agent_loaded", lambda label, *, paths: True)
    monkeypatch.setattr(service_management, "loaded_remote_settings", lambda *, paths: "0ld5e771n95")
    monkeypatch.setattr(service_launchd, "agent_reconcile",
                        lambda label, dst, note, dry, *, paths: reloads.append(label) or True)
    cfg = {"runtime_mode": "hermes", "remote_access": {"tailnet_host": HOST, "port": 9000}}
    for _ in range(2):
        manifest = {"agents": []}
        assert service_management.sync_remote_access(subs, cfg, manifest, notes.append, False, paths=paths) == 0
        assert manifest["agents"][-1]["loaded"] is False
    # The second run's plist is already current, yet it reloads again because the loaded job is not.
    assert reloads == ["ai.mcs.local-chat"] * 2
    assert sum("読み込み直しを待っています" in note for note in notes) == 2
    # Unknown (launchctl did not say) is not a mismatch: nothing reloads without a reason.
    monkeypatch.setattr(service_management, "loaded_remote_settings", lambda *, paths: None)
    manifest = {"agents": []}
    assert service_management.sync_remote_access(subs, cfg, manifest, notes.append, False, paths=paths) == 0
    assert reloads == ["ai.mcs.local-chat"] * 2 and manifest["agents"][-1]["loaded"] is True


def test_the_loaded_settings_are_read_from_the_launchd_environment(monkeypatch):
    import service_management

    listing = ("gui/501/ai.mcs.local-chat = {\n\tstate = running\n\tenvironment = {\n"
               "\t\tMCS_REMOTE_ACCESS_SETTINGS => 0123456789abcdef\n\t\tXPC_SERVICE_NAME => ai.mcs.local-chat\n\t}\n}\n")
    answers = iter([SimpleNamespace(returncode=0, stdout=listing), SimpleNamespace(returncode=113, stdout=""),
                    SimpleNamespace(returncode=0, stdout="state = running\n")])
    calls = []
    monkeypatch.setattr(service_management.lifecycle_io, "run_bounded",
                        lambda argv, **kw: calls.append(argv) or next(answers))
    paths = SimpleNamespace(uid=501)
    assert service_management.loaded_remote_settings(paths=paths) == "0123456789abcdef"
    assert calls[0] == ["launchctl", "print", "gui/501/ai.mcs.local-chat"]
    assert service_management.loaded_remote_settings(paths=paths) is None
    assert service_management.loaded_remote_settings(paths=paths) is None


def test_the_agent_template_takes_every_setting_from_the_config():
    text = (REPO / "deployment/launchagents" / f"{service_contract.REMOTE_ACCESS_LABEL}.plist").read_text()
    rendered = service_contract.render_agent(text, {"PYTHON": "/venv/python3", "REPO": "/repo", "DATA": "/root/data",
                                                    "RUN_LOG_HELPER": "/root/helper.py", "REMOTE_ACCESS": "0123"})
    agent = plistlib.loads(rendered.encode())
    assert agent["Label"] == service_contract.REMOTE_ACCESS_LABEL and agent["KeepAlive"] is True
    assert agent["ProgramArguments"][-3:] == ["/venv/python3", "/repo/mcs/ops/mcs_local_chat.py", "--resident"]
    assert agent["EnvironmentVariables"] == {"MCS_REMOTE_ACCESS_SETTINGS": "0123"} and "__" not in rendered


def test_resident_arguments_come_from_the_saved_settings(tmp_path):
    with pytest.raises(ValueError):
        mcs_local_chat.resident_argv({"remote_access": {}}, tmp_path)
    argv = mcs_local_chat.resident_argv({"remote_access": {"tailnet_host": HOST}}, tmp_path)
    assert argv == ["--snapshot", str(tmp_path / "data/snapshots/ledger-snapshot.db"), "--all-patients",
                    "--homecare-db", str(tmp_path / "data/homecare.db"), "--socket",
                    str(tmp_path / "data/local-chat.sock"), "--tailnet-host", HOST,
                    "--access-log-dir", str(tmp_path / "data"),
                    "--cmd-int", str(tmp_path / "data/cmd_int"),
                    "--command-inbox", str(tmp_path / "data/cmd"),
                    "--live-ledger", str(tmp_path / "data/ledger.db"),
                    "--homecare-module", "pharmacy"]  # no homecare.modules setting: pharmacy only, as before
    routed = mcs_local_chat.resident_argv(
        {"remote_access": {"tailnet_host": HOST, "port": 9000, "route_settings": "/private/route.json"}}, tmp_path)
    assert "--port" not in routed and routed[-2:] == ["--route-settings", "/private/route.json"]


def test_resident_without_settings_starts_nothing(monkeypatch):
    import mcs_util
    monkeypatch.setattr(mcs_util, "load_config_checked", lambda *a, **k: {})
    monkeypatch.setattr(mcs_local_chat, "ChatServer", lambda *a, **k: pytest.fail("no server without settings"))
    with pytest.raises(SystemExit) as stopped:
        mcs_local_chat.main(["--resident"])
    assert "mcs setup remote" in str(stopped.value.code)


@pytest.fixture
def tailnet(monkeypatch):
    import config_edit
    import mcs_util

    state = SimpleNamespace(calls=[], saved=[], services=0, cfg={}, busy=set(), serve_rc=0, status={
        "BackendState": "Running", "Self": {"DNSName": HOST.upper() + "."}})

    def run(cli, *argv):
        state.calls.append(list(argv))
        if argv[:1] == ("status",):
            return SimpleNamespace(returncode=0, stdout=json.dumps(state.status))
        if argv[:2] == ("serve", "status"):
            return SimpleNamespace(returncode=0, stdout=json.dumps(state.serve_status))
        rc = state.serve_rc if "serve" in argv else 0
        if rc == 0 and argv[:2] == ("serve", "--bg") and len(argv) >= 3:
            # the real CLI adds or removes the publication it was told about
            if argv[-1] == "off":
                state.present.discard(argv[2])
            elif len(argv) == 3:
                state.present.add(argv[2])
        return SimpleNamespace(returncode=rc, stdout="")

    monkeypatch.setattr(remote, "tailscale_cli", lambda: "/stub/tailscale")
    monkeypatch.setattr(remote, "_run", run)
    monkeypatch.setattr(remote, "workspace_socket", lambda: Path("/private/local-chat.sock"))
    state.present = set()
    state.serve_status = {}
    state.real_has_publication = remote.has_publication
    monkeypatch.setattr(remote, "has_publication", lambda cli, host, target: target in state.present)
    state.answering = True
    monkeypatch.setattr(remote, "workspace_answers", lambda socket_path, host: state.answering)
    monkeypatch.setattr(remote, "POLL_S", 0)
    monkeypatch.setattr(mcs_util, "load_config_checked", lambda *a, **k: state.cfg)
    def apply(changes, *, origin):
        assert origin == "remote_access"
        state.saved.append(changes)
        return {}, []
    monkeypatch.setattr(config_edit, "apply", apply)

    def services(args):
        state.services += 1
        return 0

    state.run = lambda **options: remote.command(
        SimpleNamespace(**({"port": None, "route_settings": None, "off": False} | options)), services=services)
    return state


def test_setup_saves_the_name_publishes_to_the_tailnet_only_and_registers_the_agent(tailnet, capsys):
    assert tailnet.run() == 0
    assert tailnet.saved == [{"remote_access.tailnet_host": HOST, "remote_access.port": None}]
    assert ["serve", "--bg", "unix:/private/local-chat.sock"] in tailnet.calls
    assert not any("funnel" in call for call in tailnet.calls)
    assert tailnet.services == 1
    out = capsys.readouterr().out
    assert f"https://{HOST}/" in out and "mcs setup remote-enroll --first-admin" in out
    assert "mcs setup remote-enroll --staff-id <職員ID>" in out
    assert "最初に開いた人のログインが最初の職員になります" not in out


def test_an_existing_exact_publication_is_not_republished(tailnet, monkeypatch):
    monkeypatch.setattr(remote, "has_publication", tailnet.real_has_publication)
    tailnet.serve_status = {"Web": {HOST + ":443": {"Handlers": {
        "/": {"Proxy": "unix:/private/local-chat.sock"}}}}}
    assert tailnet.run() == 0
    assert not any(call[:2] == ["serve", "--bg"] for call in tailnet.calls)


def test_setup_stops_before_saving_until_tailscale_is_signed_in(tailnet, capsys):
    tailnet.status = {"BackendState": "NeedsLogin"}
    assert tailnet.run() == 1
    assert tailnet.saved == [] and tailnet.services == 0
    assert "サインイン" in capsys.readouterr().out
    tailnet.status = {"BackendState": "Running", "Self": {"DNSName": "100.64.0.1"}}
    assert tailnet.run() == 1 and tailnet.saved == []


def test_setup_needs_tailscale(tailnet, monkeypatch, capsys):
    monkeypatch.setattr(remote, "tailscale_cli", lambda: None)
    assert tailnet.run() == 1 and tailnet.calls == [] and "--with-tailscale" in capsys.readouterr().out


def test_route_settings_must_be_private(tailnet, tmp_path):
    settings = tmp_path / "route.json"
    settings.write_text("{}")
    settings.chmod(0o644)
    assert tailnet.run(route_settings=str(settings)) == 1 and tailnet.saved == []
    settings.chmod(0o600)
    assert tailnet.run(route_settings=str(settings)) == 1 and tailnet.saved == []  # the server would refuse it
    settings.write_text(json.dumps({"openrouteservice_key": "synthetic-key-0000", "origin_address": "合成市1-1"}))
    assert tailnet.run(route_settings=str(settings)) == 0
    assert tailnet.saved[-1]["remote_access.route_settings"] == str(settings.resolve())


def test_off_clears_the_settings_retires_the_agent_and_turns_off_only_own_publications(tailnet):
    tailnet.cfg = {"remote_access": {"tailnet_host": HOST, "port": 8770}}
    tailnet.present = {"unix:/private/local-chat.sock", "http://127.0.0.1:8770"}
    assert tailnet.run(off=True) == 0
    assert tailnet.saved == [{"remote_access.tailnet_host": None, "remote_access.port": None}]
    assert tailnet.services == 1
    assert ["serve", "--bg", "unix:/private/local-chat.sock", "off"] in tailnet.calls
    assert ["serve", "--bg", "http://127.0.0.1:8770", "off"] in tailnet.calls
    assert not any("reset" in call for call in tailnet.calls)


def test_setup_rejects_the_removed_tcp_port_option(tailnet, capsys):
    assert tailnet.run(port=9000) == 1 and tailnet.saved == [] and not any(c[:1] == ["serve"] for c in tailnet.calls)
    assert "Unix socket" in capsys.readouterr().out


def test_setup_publishes_only_a_socket_this_workspace_answers_on(tailnet, capsys):
    tailnet.answering = False
    assert tailnet.run() == 1 and tailnet.services == 1
    assert not any(c[:1] == ["serve"] for c in tailnet.calls)
    out = capsys.readouterr().out
    assert "local-chat.sock で応答していることを確認できなかった" in out and "tailscale serve --bg unix:" not in out
    tailnet.answering = True
    assert tailnet.run() == 0 and ["serve", "--bg", "unix:/private/local-chat.sock"] in tailnet.calls


def test_unix_socket_admits_the_probe_but_not_a_direct_clients_tailscale_header(tmp_path, monkeypatch):
    import homecare_catalog
    import homecare_store

    tmp_path.chmod(0o700)
    ledger = tmp_path / "homecare.db"
    registry = homecare_catalog.registry(["pharmacy"])
    homecare_store.connect(ledger, registry.modules).close()
    import mcs_test_guard
    original_connect = next(value for module, name, value in mcs_test_guard._ORIGINALS
                            if module is socket.socket and name == "connect")
    monkeypatch.setattr(socket.socket, "connect", original_connect)
    socket_dir = Path(tempfile.mkdtemp(prefix="mcs-chat-", dir="/tmp"))
    socket_dir.chmod(0o700)
    socket_path = socket_dir / "s.sock"
    try:
        server = mcs_local_chat.ChatServer("unused", None, homecare=ledger, tailnet_host=HOST,
                                           access_log_dir=tmp_path, socket_path=socket_path)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            probe = remote.workspace_answers(socket_path, HOST)
            direct = remote.UnixHTTPConnection(socket_path, timeout=2)
            try:
                direct.request("GET", "/api/session", headers={
                    "Host": HOST, mcs_local_chat.IDENTITY: "attacker@example.invalid"})
                answer = direct.getresponse()
                direct_status, direct_body = answer.status, answer.read()
            finally:
                direct.close()
            assert probe is True
            assert (direct_status, direct_body) == (403, b"")
        finally:
            server.shutdown()
            thread.join(5)
            server.server_close()
        assert not socket_path.exists()
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_a_foreign_file_at_the_socket_path_is_not_replaced(tmp_path):
    import homecare_catalog
    import homecare_store

    tmp_path.chmod(0o700)
    ledger = tmp_path / "homecare.db"
    homecare_store.connect(ledger, homecare_catalog.registry(["pharmacy"]).modules).close()
    socket_path = tmp_path / "local-chat.sock"
    socket_path.write_text("foreign")
    with pytest.raises(ValueError, match="resident_socket_path_in_use"):
        mcs_local_chat.ChatServer("unused", None, homecare=ledger, tailnet_host=HOST,
                                  access_log_dir=tmp_path, socket_path=socket_path)
    assert socket_path.read_text() == "foreign"


def resident_answer(server, headers, path):
    from email.message import Message

    handler = mcs_local_chat.ChatHandler.__new__(mcs_local_chat.ChatHandler)
    handler.server, handler.path, handler.headers = server, path, Message()
    for name, value in headers.items():
        handler.headers[name] = value
    sent = []
    handler._send = lambda *args: sent.append(args)
    handler.do_GET()
    return sent[0][0], (sent[0][1:] or (b"",))[0]


def test_only_the_resident_workspace_of_this_name_passes_the_probe(tmp_path):
    import homecare_catalog
    import homecare_store

    registry = homecare_catalog.registry(["pharmacy"])
    homecare_store.connect(tmp_path / "homecare.db", registry.modules).close()
    server = SimpleNamespace(server_port=8770, token="unused", csrf="unused", snapshot="unused", allowed=None,
                             homecare=tmp_path / "homecare.db", homecare_registry=registry, route_settings=None,
                             tailnet_host=HOST)
    assert remote.is_workspace(*resident_answer(server, remote.probe_headers(HOST), remote.PROBE_PATH))
    # A workspace still running with an earlier name answers, but not as the one just saved.
    server.tailnet_host = "old-mac.example-tailnet.ts.net"
    assert not remote.is_workspace(*resident_answer(server, remote.probe_headers(HOST), remote.PROBE_PATH))
    assert not remote.is_workspace(200, b"<html>another program</html>")


def test_the_probe_asks_this_mac_only_and_treats_no_answer_as_not_the_workspace():
    import http.client

    opened = []

    class Connection:
        def __init__(self, socket_path, timeout):
            opened.append(socket_path)
            self.answer = SimpleNamespace(status=403, read=lambda limit: mcs_local_chat.UNREGISTERED[:limit])

        def request(self, method, path, headers):
            opened.append((method, path, headers))

        def getresponse(self):
            return self.answer

        def close(self):
            opened.append("closed")

    assert remote.workspace_answers("/private/local-chat.sock", HOST, connection=Connection)
    assert opened == ["/private/local-chat.sock", ("GET", remote.PROBE_PATH, remote.probe_headers(HOST)), "closed"]

    class Refused(Connection):
        def request(self, *args, **kwargs):
            raise ConnectionRefusedError

    class Garbled(Connection):
        def getresponse(self):
            raise http.client.BadStatusLine("x")

    assert not remote.workspace_answers("/private/local-chat.sock", HOST, connection=Refused)
    assert not remote.workspace_answers("/private/local-chat.sock", HOST, connection=Garbled)


def test_the_workspace_starts_before_the_port_is_published(tailnet, monkeypatch):
    order, run = [], remote._run
    monkeypatch.setattr(remote, "_run", lambda cli, *argv: order.append(argv[0]) or run(cli, *argv))
    args = SimpleNamespace(port=None, route_settings=None, off=False)
    assert remote.command(args, services=lambda _args: order.append("services") or 0) == 0
    assert order == ["status", "services", "serve"]
    # A workspace that cannot start is never published.
    order.clear()
    assert remote.command(args, services=lambda _args: order.append("services") or 1) == 1
    assert order == ["status", "services"]


def test_a_kept_route_file_is_checked_before_the_workspace_restarts(tailnet, tmp_path):
    tailnet.cfg = {"remote_access": {"tailnet_host": HOST, "port": 8770, "route_settings": str(tmp_path / "moved.json")}}
    assert tailnet.run() == 1 and tailnet.saved == [] and tailnet.services == 0


def test_a_refused_publication_fails_closed_without_reintroducing_tcp(tailnet, monkeypatch, capsys):
    monkeypatch.setattr(remote, "root_controlled", lambda path: path)
    tailnet.serve_rc = 1
    assert tailnet.run() == 1
    assert tailnet.saved[0] == {"remote_access.tailnet_host": HOST, "remote_access.port": None}
    assert tailnet.services == 1
    out = capsys.readouterr().out
    assert "sudo /stub/tailscale serve --bg unix:/private/local-chat.sock" in out
    assert "http://127.0.0.1" not in out


def test_a_refused_publication_is_never_retried_as_root(monkeypatch):
    # The tailscale command comes from PATH or a user-replaceable app bundle: retrying it under sudo
    # would hand root to whatever this user's processes put there.
    calls = []
    monkeypatch.setattr(remote, "_run", lambda cli, *argv: calls.append((cli, *argv)) or SimpleNamespace(returncode=1))
    assert remote._serve("/opt/homebrew/bin/tailscale", "unix:/private/local-chat.sock") is False
    assert remote._serve("/opt/homebrew/bin/tailscale", "unix:/private/local-chat.sock", off=True) is False
    assert calls == [("/opt/homebrew/bin/tailscale", "serve", "--bg", "unix:/private/local-chat.sock"),
                     ("/opt/homebrew/bin/tailscale", "serve", "--bg", "unix:/private/local-chat.sock", "off")]


def test_the_manual_command_names_the_found_cli_and_keeps_each_word_whole(monkeypatch):
    # The app-only install has no `tailscale` on PATH, and a workspace path may hold a blank.
    monkeypatch.setattr(remote, "root_controlled", lambda path: path)
    app, target = remote.APP_CLI, remote.serve_target("/Users/x/My MCS/data/local-chat.sock")
    assert remote.manual_serve_command(app, target) == (
        "sudo /Applications/Tailscale.app/Contents/MacOS/Tailscale serve --bg "
        "'unix:/Users/x/My MCS/data/local-chat.sock'")
    assert remote.manual_serve_command(app, "unix:/private/local-chat.sock", off=True).endswith(
        " serve --bg unix:/private/local-chat.sock off")
    # Nothing found is nothing checked: no bare name for sudo to look up.
    assert remote.manual_serve_command(None, "unix:/private/local-chat.sock") is None
    assert "見つからない" in remote.manual_serve_caution(None)


def test_only_a_command_in_roots_own_tree_is_root_controlled(tmp_path, monkeypatch):
    real = tmp_path / "root-tree" / "tailscale"
    real.parent.mkdir()
    real.write_text("#!/bin/sh\n")
    link = tmp_path / "bin-tailscale"
    link.symlink_to(real)
    resolved = remote.os.path.realpath(real)
    # Not root's own tree: the file or a directory above it can be swapped without root.
    monkeypatch.setattr(remote.os, "stat", lambda node: SimpleNamespace(st_uid=501, st_mode=0o100755))
    assert remote.root_controlled(str(real)) is None
    assert str(real) in remote.manual_serve_caution(str(real))
    assert remote.manual_serve_command(str(real), "unix:/private/local-chat.sock") is None
    monkeypatch.setattr(remote.os, "stat", lambda node: SimpleNamespace(st_uid=0, st_mode=0o40775))
    assert remote.root_controlled(str(real)) is None  # a group-writable directory, like /Applications
    monkeypatch.setattr(remote.os, "stat", lambda node: SimpleNamespace(st_uid=0, st_mode=0o40755))
    assert remote.root_controlled(str(real)) == resolved
    # A link that someone else could re-point is never the path that runs: the line names what was checked.
    assert remote.manual_serve_command(str(link), "unix:/private/local-chat.sock").startswith(f"sudo {resolved} serve ")
    assert remote.root_controlled(str(tmp_path / "absent")) is None


def test_a_command_others_can_replace_is_never_offered_for_root(tailnet, monkeypatch, capsys):
    # Owner decision 2026-12-02: the steps stay, but a command someone other than root could swap gets
    # the caution alone, on a refused publication and on a stop that did not take.
    monkeypatch.setattr(remote, "root_controlled", lambda path: None)
    tailnet.serve_rc = 1
    assert tailnet.run() == 1
    out = capsys.readouterr().out
    assert "sudo" not in out and "/stub/tailscale" in out and "管理者権限で実行するコマンドは表示しません" in out
    assert "「手で起動する」" in out
    tailnet.cfg = {"remote_access": {"tailnet_host": HOST, "port": 8770}}
    tailnet.present = {"unix:/private/local-chat.sock"}
    assert tailnet.run(off=True) == 1
    out = capsys.readouterr().out
    assert "sudo" not in out and "管理者権限で実行するコマンドは表示しません" in out
    # The stop is sent to the stop steps, never to the section that publishes.
    assert "「公開を手で止める」" in out and "「手で起動する」" not in out
    monkeypatch.setattr(remote, "root_controlled", lambda path: path)
    assert tailnet.run(off=True) == 1
    out = capsys.readouterr().out
    assert "`sudo /stub/tailscale serve --bg unix:/private/local-chat.sock off`" in out
    assert "表示しません" not in out


def test_off_fails_closed_when_the_handler_survives_a_successful_cli_off(tailnet, monkeypatch):
    import remote_access_setup as remote_mod
    tailnet.cfg = {"remote_access": {"tailnet_host": HOST, "port": 8770}}
    tailnet.present = {"unix:/private/local-chat.sock"}
    # the CLI claims success yet the publication never disappears from the status
    monkeypatch.setattr(remote_mod, "has_publication", lambda cli, host, target: True)
    assert tailnet.run(off=True) == 1
    assert tailnet.saved == []


def test_remote_enroll_issues_a_first_admin_link_once(tmp_path, monkeypatch, capsys):
    import homecare_catalog
    import homecare_store
    import mcs_util
    ledger = tmp_path / "data" / "homecare.db"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    homecare_store.connect(ledger, homecare_catalog.registry(("pharmacy",)).modules).close()
    monkeypatch.setattr(homecare_store, "default_path", lambda root: ledger)
    monkeypatch.setattr(mcs_util, "load_config_checked", lambda *a, **k: {"remote_access": {"tailnet_host": HOST}})
    args = SimpleNamespace(first_admin=True, staff_id=None)
    assert remote.enroll_command(args) == 0
    out = capsys.readouterr().out
    assert "/enroll?t=" in out
    # once staff exists the first-admin link is refused
    db = homecare_store.connect(ledger, homecare_catalog.registry(("pharmacy",)).modules)
    db.execute("INSERT INTO staff(name,tailscale_login,admin,active,version,created_at,updated_at)"
               " VALUES('合成','admin@example.invalid',1,1,1,0,0)")
    db.commit()
    db.close()
    assert remote.enroll_command(args) == 1
    # a staff enrollment needs the registered login
    assert remote.enroll_command(SimpleNamespace(first_admin=False, staff_id=1)) == 0
    db = homecare_store.connect(ledger, homecare_catalog.registry(("pharmacy",)).modules)
    db.execute("UPDATE staff SET tailscale_login=NULL WHERE staff_id=1")
    db.commit()
    db.close()
    assert remote.enroll_command(SimpleNamespace(first_admin=False, staff_id=1)) == 1


def test_off_without_a_saved_name_checks_this_macs_publications(tailnet, monkeypatch):
    tailnet.cfg = {}
    tailnet.present = {"unix:/private/local-chat.sock"}
    hosts = []
    monkeypatch.setattr(remote, "has_publication",
                        lambda cli, host, target: hosts.append(host) or target in tailnet.present)
    assert tailnet.run(off=True) == 0
    assert ["serve", "--bg", "unix:/private/local-chat.sock", "off"] in tailnet.calls
    assert set(hosts) == {HOST}
    # Not signed in and no saved name: nothing proves the publication is gone.
    tailnet.present = {"unix:/private/local-chat.sock"}
    tailnet.status = {"BackendState": "Stopped"}
    assert tailnet.run(off=True) == 1 and tailnet.present == {"unix:/private/local-chat.sock"}


def test_remote_enroll_reports_an_unreadable_ledger(tmp_path, monkeypatch, capsys):
    import homecare_store
    ledger = tmp_path / "data" / "homecare.db"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_bytes(b"synthetic, not a database" * 64)
    monkeypatch.setattr(homecare_store, "default_path", lambda root: ledger)
    assert remote.enroll_command(SimpleNamespace(first_admin=True, staff_id=None)) == 1
    assert "台帳を開けませんでした" in capsys.readouterr().out

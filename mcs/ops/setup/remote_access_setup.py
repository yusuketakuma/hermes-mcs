"""Set up this Mac so other devices can reach the patient workspace over the tailnet.

It saves the Tailscale name, publishes the workspace to the tailnet and runs it resident."""
from __future__ import annotations

import http.client
import json
import sqlite3
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import time

from mcs_config import REMOTE_ACCESS_PORT, TAILNET_HOST, remote_access

# The App Store and standalone app both ship the command inside the bundle; Homebrew's formula puts it on PATH.
APP_CLI = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
TIMEOUT_S = 30
# How long a just-(re)started workspace may take to answer before it is not published.
POLL_S, POLLS = 0.5, 40
# A path no page uses: the resident workspace answers it with its fixed unregistered-login refusal.
# The answer carries no clinical data and is also the only route owner-local probes may reach.
PROBE_PATH = "/mcs-setup-probe"
PROBE_LOGIN = "mcs-setup-probe"


def tailscale_cli():
    found = shutil.which("tailscale")
    if found:
        return found
    return APP_CLI if os.access(APP_CLI, os.X_OK) else None


def _run(cli, *argv):
    """The local tailscale command only; it talks to this Mac's own Tailscale service, never to MCS."""
    try:
        return subprocess.run([cli, *argv], capture_output=True, text=True, timeout=TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return None


def this_mac(cli):
    """This Mac's tailnet name when Tailscale is signed in and running, else the reason it is not usable."""
    done = _run(cli, "status", "--json")
    if done is None or done.returncode not in (0, 1):
        return None, "Tailscale の状態を読み取れませんでした。Tailscale アプリが起動しているか確認してください。"
    try:
        status = json.loads(done.stdout)
    except ValueError:
        return None, "Tailscale の状態を読み取れませんでした。Tailscale を最新版に更新してから再実行してください。"
    if not isinstance(status, dict) or status.get("BackendState") != "Running":
        return None, "Tailscale にサインインしていません。Tailscale アプリを開いてサインインしてから再実行してください。"
    name = (status.get("Self") or {}).get("DNSName") if isinstance(status.get("Self"), dict) else None
    host = name.rstrip(".").lower() if isinstance(name, str) else ""
    if not TAILNET_HOST.match(host):
        return None, ("この Mac の Tailscale の名前（*.ts.net）を確認できません。Tailscale の管理画面で"
                      "MagicDNS と HTTPS 証明書を有効にしてから再実行してください。")
    return host, None


def _route_settings(path):
    if path is None:
        return None, None
    path = Path(path).expanduser().resolve()
    try:
        info = path.stat()
    except OSError:
        return None, f"訪問ルートの設定ファイルが見つかりません: {path}"
    if info.st_mode & 0o077:
        return None, f"訪問ルートの設定ファイルは所有者だけが読めるようにしてください（chmod 600 {path}）"
    import homecare_route
    try:
        # The same check the resident server makes at start, so a bad file never stops the whole workspace.
        homecare_route.RouteSettings(path)
    except (OSError, SystemExit) as exc:
        return None, f"訪問ルートの設定ファイルを使えません: {exc}"
    return str(path), None


class UnixHTTPConnection(http.client.HTTPConnection):
    """A plain HTTP client over the workspace's Unix socket; never a proxy or redirect."""

    def __init__(self, path, timeout=2):
        super().__init__("localhost", timeout=timeout)
        self.unix_path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.unix_path)


def probe_headers(host):
    return {"Host": host}


def is_workspace(status, body):
    from mcs_local_chat import UNREGISTERED
    return status == 403 and body == UNREGISTERED


def workspace_answers(socket_path, host, *, connection=UnixHTTPConnection):
    """Whether ``socket_path`` is the resident workspace for ``host``."""
    probe = connection(socket_path, timeout=2)
    try:
        probe.request("GET", PROBE_PATH, headers=probe_headers(host))
        answer = probe.getresponse()
        from mcs_local_chat import UNREGISTERED
        return is_workspace(answer.status, answer.read(len(UNREGISTERED) + 1))
    except (OSError, http.client.HTTPException):
        return False
    finally:
        probe.close()


def _workspace_listening(socket_path, host):
    for attempt in range(POLLS):
        if workspace_answers(socket_path, host):
            return True
        if attempt + 1 < POLLS:
            time.sleep(POLL_S)
    return False


def workspace_socket():
    import mcs_local_chat
    import mcs_util
    return mcs_local_chat.resident_socket_path(mcs_util.HOME)


def serve_target(socket_path):
    return f"unix:{socket_path}"


def legacy_tcp_target(port):
    return f"http://127.0.0.1:{port}"


def has_publication(cli, host, target):
    """Whether the root HTTPS handler is exactly ``target``; None when serve status is unreadable."""
    done = _run(cli, "serve", "status", "--json")
    if done is None or done.returncode != 0:
        return None
    try:
        status = json.loads(done.stdout)
        handler = status.get("Web", {}).get(f"{host}:443", {}).get("Handlers", {}).get("/", {})
    except (AttributeError, TypeError, ValueError):
        return None
    return handler.get("Proxy") == target


def _serve_argv(target, off=False):
    return ["serve", "--bg", target] + (["off"] if off else [])


def _serve(cli, target, off=False):
    # Never retried under sudo: the command is found through PATH or a user-replaceable app bundle, so
    # running it as root would let any process of this user become root.  When tailscaled needs more
    # privilege to open the socket, the caller prints `manual_serve_command` instead, when there is one.
    done = _run(cli, *_serve_argv(target, off))
    return done is not None and done.returncode == 0


def root_controlled(path):
    """Where ``path`` really is, when only root can replace it: the resolved file and every directory above
    it belong to root and are closed to group and other writers.  None otherwise, and when unknown."""
    try:
        real = node = os.path.realpath(path, strict=True)
        while True:
            found = os.stat(node)
            if found.st_uid != 0 or found.st_mode & 0o022:
                return None
            parent = os.path.dirname(node)
            if parent == node:
                return real
            node = parent
    except OSError:
        return None


def manual_serve_command(cli, target, off=False):
    """The line a person runs as root when publishing needs more privilege, every word quoted for the shell.
    The command is named by its resolved location, so the path that was checked is the path that runs.
    None when someone other than root could replace that command, or none was found: no line to run as
    root is offered then, and the caller prints `manual_serve_caution` in its place."""
    real = cli and root_controlled(cli)
    return shlex.join(["sudo", real, *_serve_argv(target, off)]) if real else None


def manual_serve_caution(cli, off=False):
    """Why no line to run as root is printed for ``cli``, and which section of the guide has the manual steps."""
    steps = f"docs/guides/LOCAL_CHAT.md の「{'公開を手で止める' if off else '手で起動する'}」の手順を参照してください。"
    if cli is None:
        return f"tailscale コマンドが見つからないため、実行するコマンドは表示しません。Tailscale を入れ直して再実行するか、{steps}"
    return (f"この tailscale（{cli}）は管理者以外の操作でも置き換えられる場所にあるため、管理者権限で実行するコマンドは表示しません。"
            f"Tailscale が公式の配布物であることを確かめたうえで、{steps}")


def _save(config_edit, changes):
    try:
        _, errors = config_edit.apply(changes, origin="remote_access")
    except (config_edit.ConfigConflict, OSError, ValueError):
        return False
    return not errors


def command(args, *, services) -> int:
    import config_edit
    import mcs_util

    cfg = mcs_util.load_config_checked(missing_ok=True)
    if cfg is None:
        print("設定を読み取れないため変更していません。mcs_setup.py check で確認してください。")
        return 1
    current = remote_access(cfg) or {}
    socket_path = workspace_socket()
    cli = tailscale_cli()
    if args.off:
        # Stop the publications BEFORE erasing the config: the host and port are
        # the only evidence of what was published, so a failed stop must keep them
        # for the retry instead of clearing the record and reporting success.
        unpublished = True
        if cli is not None:
            targets = [serve_target(socket_path)]
            # v1.3.2 and earlier published a loopback TCP port.  Turn off only exact targets this feature used;
            # never `serve reset`, which would delete unrelated publications.  `target off` alone does not compare
            # the target in current Tailscale versions, so verify the root proxy before removing it.
            for port in sorted({current.get("port", REMOTE_ACCESS_PORT), REMOTE_ACCESS_PORT}):
                targets.append(legacy_tcp_target(port))
            # Without a saved name this Mac's current tailnet name is checked: a
            # publication left behind is only counted stopped once the status
            # shows it gone, and an unknown name proves nothing.
            host = current.get("tailnet_host") or this_mac(cli)[0]
            for target in targets:
                present = has_publication(cli, host, target) if host else None
                if present is None:
                    unpublished = False
                elif present:
                    if not _serve(cli, target, off=True):
                        unpublished = False
                    else:
                        # `off` returning success is the CLI's word, not proof:
                        # the stop is only counted once the status no longer
                        # shows the handler, and an unreadable status fails
                        # closed rather than reporting success unverified.
                        if has_publication(cli, host, target) is not False:
                            unpublished = False
        else:
            unpublished = False
        if not unpublished:
            line = manual_serve_command(cli, serve_target(socket_path), off=True)
            print("tailnet への公開を自動で止められませんでした。設定は保持しました。`tailscale serve status` で公開先を確かめ、"
                  + (f"`{line}` と旧版の TCP 公開" if line else "この機能の Unix socket の公開と旧版の TCP 公開")
                  + "を個別に off にしてから再実行してください。`tailscale serve reset` は無関係の公開も消えるため使わないでください。"
                  + ("" if line else manual_serve_caution(cli, off=True)))
            return 1
        changes = {f"remote_access.{key}": None for key in current}
        if changes:
            try:
                _, errors = config_edit.apply(changes, origin="remote_access")
            except (config_edit.ConfigConflict, OSError, ValueError):
                errors = ["config"]
            if errors:
                print("公開は止めましたが設定を保存できませんでした。mcs_setup.py check で確認してください。")
                return 1
        print("遠隔接続をやめました。常駐サーバーを止めます。")
        return services(args)
    print("MCS 訪問薬剤管理は現時点では利用を推奨していません。")
    if args.port is not None:
        print("--port は使えません。なりすまし防止のため、常駐サーバーは TCP ではなく所有者だけの Unix socket で待ち受けます。")
        return 1
    if cli is None:
        print("Tailscale が見つかりません。install.sh --with-tailscale で導入するか、"
              "https://tailscale.com/download から Tailscale を入れてから再実行してください。")
        return 1
    host, problem = this_mac(cli)
    if problem:
        print(problem)
        return 1
    # A kept file is checked too: the restarted workspace reads it again and would not start without it.
    route, problem = _route_settings(args.route_settings or current.get("route_settings"))
    if problem:
        print(problem)
        return 1
    changes = {"remote_access.tailnet_host": host, "remote_access.port": None}
    if route is not None:
        changes["remote_access.route_settings"] = route
    if not _save(config_edit, changes):
        print("設定を保存できなかったため、遠隔接続は設定していません。mcs_setup.py check で確認してください。")
        return 1
    # The workspace starts listening before the socket is published, so the tailnet only ever reaches it.
    status = services(args)
    if status != 0:
        return status
    # launchd listing the agent is not proof that it listens. Publish only after this workspace answers the probe.
    if not _workspace_listening(socket_path, host):
        print(f"常駐サーバーが {socket_path} で応答していることを確認できなかったため、tailnet には公開していません。"
              "mcs_setup.py check で常駐サービスの状態を確かめ、少し待ってから mcs setup remote をもう一度実行してください。")
        return 1
    # Retire exact v1.3.2 TCP publications before exposing the Unix socket.  Absent handlers are left alone,
    # and a root handler pointing anywhere else is not ours to remove.
    for port in sorted({current.get("port", REMOTE_ACCESS_PORT), REMOTE_ACCESS_PORT}):
        legacy = legacy_tcp_target(port)
        present = has_publication(cli, host, legacy)
        if present is None or present and not _serve(cli, legacy, off=True):
            print("旧版の TCP 公開を確実に止められなかったため、tailnet には公開していません。"
                  "`tailscale serve status` で公開先を確かめ、MCS の公開だけを個別に off にしてください。")
            return 1
    # `serve` publishes to this tailnet only. `funnel` would publish to the internet and is never used.
    target = serve_target(socket_path)
    # Re-running setup for account enrollment must not need the privilege to
    # publish again when the exact handler is already in place.
    if has_publication(cli, host, target) is not True and not _serve(cli, target):
        line = manual_serve_command(cli, target)
        print("tailnet への公開を設定できませんでした。Tailscale の管理画面で HTTPS 証明書を有効にし、"
              + (f"Unix socket の公開に必要な権限で `{line}` を自分で実行してから、" if line
                 else "Unix socket を管理者権限で公開してから、")
              + "`mcs setup remote` をもう一度実行してください。" + ("" if line else manual_serve_caution(cli)))
        return 1
    print(f"遠隔接続を設定しました。同じ tailnet の端末から https://{host}/ を開けます。")
    print("職員の登録にはリンクが必要です。最初の1人はこの Mac で `mcs setup remote-enroll --first-admin` を実行し、"
          "表示された URL を最初に使う端末で開いてください。")
    print("登録済みの職員がいる場合は、職員の画面で Tailscale のログイン名を登録し、"
          "管理者が `mcs setup remote-enroll --staff-id <職員ID>` でリンクを発行してください。")
    return 0


def enroll_command(args) -> int:
    """Issue a single-use enrollment link for the resident screen's staff sessions."""
    import homecare_catalog
    import homecare_sessions
    import homecare_store
    import mcs_util

    ledger = homecare_store.default_path(mcs_util.HOME)
    if not ledger.exists():
        print("訪問記録の台帳がまだありません。先に mcs setup remote で常駐画面を設定してください。")
        return 1
    cfg = mcs_util.load_config_checked(missing_ok=True)
    if cfg is None:
        print("config.json を読めないため、有効にするモジュールが分かりません。mcs_setup.py check で確認してください。")
        return 1
    try:
        modules = homecare_catalog.configured(cfg)
    except ValueError:
        print(homecare_catalog.refusal(cfg))
        return 1
    db = None
    try:
        db = homecare_store.connect(ledger, homecare_catalog.registry(modules).modules)
        try:
            if args.first_admin:
                token = homecare_sessions.issue_enrollment(db, first_admin=True)
            else:
                token = homecare_sessions.issue_enrollment(db, staff_id=args.staff_id)
        except ValueError as exc:
            problem = {"enrollment_not_first": "職員がすでに登録されているため、初回管理者の登録リンクは発行できません。",
                       "enrollment_staff_invalid": "その職員IDは登録されている有効な職員ではありません。",
                       "enrollment_login_unset": "その職員にはTailscaleのログイン名が未登録です。職員の画面でログイン名を登録してから発行してください。"}
            print(problem.get(str(exc), "登録リンクを発行できませんでした。"))
            return 1
    except (OSError, sqlite3.Error, RuntimeError):
        # RuntimeError: homecare_store refuses a file that is not its ledger.
        print("台帳を開けませんでした。mcs_setup.py check で確認してください。")
        return 1
    finally:
        if db is not None:
            db.close()
    host = (remote_access(cfg) or {}).get("tailnet_host")
    print("登録リンクを発行しました。30分以内・1回だけ使えます。トークンは再表示できません。")
    if host:
        print(f"URL: https://{host}/enroll?t={token}")
    print(f"トークン: {token}")
    return 0


def add_parser(sub, services) -> None:
    description = "MCS 訪問薬剤管理を同じ tailnet の端末から使えるようにします。現時点では利用を推奨していません。"
    p = sub.add_parser("remote", help=description, description=description)
    p.add_argument("--port", type=int, help="旧版のTCP待受番号。v1.3.3以降は指定できません")
    p.add_argument("--route-settings", help="訪問ルートの設定ファイル（所有者だけが読めるJSON）")
    p.add_argument("--off", action="store_true", help="遠隔接続をやめ、常駐サーバーを止めます")
    p.set_defaults(fn=lambda args: command(args, services=services))
    e = sub.add_parser("remote-enroll",
                       help="常駐画面で職員が使う登録リンク（単回・30分）を発行します")
    group = e.add_mutually_exclusive_group(required=True)
    group.add_argument("--first-admin", action="store_true",
                       help="職員がまだいない台帳で最初の管理者を登録するリンクを発行します")
    group.add_argument("--staff-id", type=int, help="登録済み職員へログイン用のリンクを発行します")
    e.set_defaults(fn=enroll_command)

"""Guide the separate MCS, administrator and staff account setup paths."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import mcs_account
from mcs_config import remote_access


def local_staff_path(cfg: dict) -> bool:
    """Whether this installation chose the resident staff workspace path."""
    args = cfg.get("install_args") if isinstance(cfg, dict) else None
    return remote_access(cfg) is not None or isinstance(args, list) and "--with-tailscale" in args


def branch(cfg: dict, requested: str | None = None) -> str:
    if requested in ("mcs-only", "local-staff"):
        return requested
    return "local-staff" if local_staff_path(cfg) else "mcs-only"


def stamp_actor_guidance(cfg: dict) -> str | None:
    """Exact opt-in guidance when reaction actors are not fully enabled."""
    cfg = cfg if isinstance(cfg, dict) else {}
    if cfg.get("metadata_shadow") is True and cfg.get("metadata_actors") is True:
        return None
    return ("スタンプを押した人の氏名・所属・職種は無期限保持されます。利用する場合だけ "
            "`mcs setup init --set metadata_shadow=true --set metadata_actors=true` で明示的に有効化してください。")


def flow_lines(mode: str) -> list[str]:
    if mode == "local-staff":
        return ["MCSアカウント（薬局共有）を専用Chromeで束縛する",
                "管理者アカウントを最初の職員として登録リンクで登録する",
                "管理者が薬局スタッフを登録し、スタッフごとにログイン用リンクを発行する"]
    return ["MCSアカウント（薬局共有）を専用Chromeで束縛する",
            "Slack・Discord・LINE WORKSだけの構成では管理者・スタッフのローカルアカウントは作らない"]


def overview(cfg: dict, mode: str | None = None) -> list[str]:
    """The account path this configuration takes, as printed after init and by `mcs setup accounts`."""
    lines = ["\nアカウント初期設定の分岐:"]
    lines += [f"  {index}. {line}" for index, line in enumerate(flow_lines(mode or branch(cfg or {})), 1)]
    guidance = stamp_actor_guidance(cfg)
    if guidance is not None:
        lines.append("  " + guidance)
    return lines


def staff_count(path) -> int | None:
    """Number of registered staff, or None before the ledger exists."""
    path = Path(path)
    if not path.exists():
        return None
    probe = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return int(probe.execute("SELECT count(*) FROM staff").fetchone()[0])
    finally:
        probe.close()


def _confirm(ask, prompt: str, default: bool = True) -> bool:
    try:
        answer = ask(prompt + (" [Y/n]: " if default else " [y/N]: ")).strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    if not answer:
        return default
    return answer in ("y", "yes", "1", "はい")


def run(args, *, cfg: dict, home, browser, remote, enroll, ask=input, out=print) -> int:
    """Run the guided account setup. Side effects stay in the injected existing commands."""
    import homecare_store

    mode = branch(cfg or {}, getattr(args, "account_mode", None))
    for line in overview(cfg, mode):
        out(line)
    result = 0
    mcs_result = 0
    if not getattr(args, "skip_mcs", False):
        if mcs_account.account_user_id(cfg or {}) is not None:
            out("MCSアカウントは設定済みです。必要な場合は mcs setup browser でログイン中アカウントを再確認できます。")
        elif _confirm(ask, "続けて専用Chromeを開き、薬局共有のMCSアカウントでログインしますか？"):
            mcs_result = browser()
            if mcs_result:
                out("MCSアカウントの確認が完了していません。後で `mcs setup accounts` を再実行できます。")
                return mcs_result
            reload_cfg = getattr(args, "reload_config", None)
            if reload_cfg is not None:
                cfg = reload_cfg()
            if mcs_account.account_user_id(cfg or {}) is None:
                out("専用Chromeのログインは確認できましたが、薬局共有のMCSアカウントは登録されていません。"
                    "ログイン中アカウントを確認して `mcs setup browser` をやり直してください。")
                mcs_result = 1
        else:
            out("MCSアカウントは未確認です。後で `mcs setup browser` を実行してください。")
            mcs_result = 1
    if mode == "mcs-only":
        out("この構成のアカウント初期設定はMCSアカウントだけです。管理者・スタッフアカウントの登録は省略します。")
        return mcs_result

    current = cfg or {}
    out("職員が開けることを確認するため、常駐画面の公開と応答を先に確認します。")
    if not _confirm(ask, "続けて `mcs setup remote` で公開を確認しますか？"):
        out("後で `mcs setup remote` を実行し、正常に公開できてから `mcs setup accounts --local-staff` を再実行してください。")
        return 1
    result = remote()
    if result:
        out("常駐画面の公開設定が完了していません。常駐画面の状態を `mcs setup check` で確認し、`mcs setup accounts --local-staff` を再実行してください。")
        return result or mcs_result
    reload_cfg = getattr(args, "reload_config", None)
    current = reload_cfg() if reload_cfg is not None else current
    if remote_access(current) is None:
        out("公開設定を確認できませんでした。`mcs setup remote` の結果を確認してください。")
        return 1

    ledger = homecare_store.default_path(home)
    try:
        count = staff_count(ledger)
    except (OSError, sqlite3.Error):
        out("職員台帳を読み取れませんでした。`mcs setup check` で確認してください。")
        return 1
    if count is None:
        out("職員台帳はまだありません。常駐画面の設定後に `mcs setup accounts --local-staff` を再実行してください。")
        return 1
    if count == 0:
        out("管理者アカウントは未登録です。最初に使う端末で開く登録リンクを発行します。")
        if _confirm(ask, "最初の管理者の登録リンクを発行しますか？"):
            result = enroll(first_admin=True, staff_id=None)
            if result == 0:
                out("表示されたURLを最初の管理者の端末で開き、名前を登録してください。"
                    "登録後、管理者がスタッフを画面へ登録します。")
            return result or mcs_result
        out("管理者の登録を後回しにしました。")
        return 1

    out(f"職員は{count}人登録されています。スタッフの追加は管理者画面で行います。")
    staff_id = getattr(args, "staff_id", None)
    if staff_id is None:
        try:
            raw = ask("ログインリンクを発行する職員ID（空欄=発行しない）: ").strip()
        except (EOFError, KeyboardInterrupt):
            raw = ""
        staff_id = int(raw) if raw.isdecimal() else None
    if staff_id is not None:
        result = enroll(first_admin=False, staff_id=staff_id)
        if result == 0:
            out("表示されたURLを対象スタッフの端末で開いてください。30分以内・1回だけ使えます。")
        return result or mcs_result
    out("スタッフのリンクは、職員がTailscaleログイン名を登録した後に `mcs setup remote-enroll --staff-id <職員ID>` で発行できます。")
    return result or mcs_result

"""Validate shared MCS configuration without importing a CLI or probing services."""
from __future__ import annotations

import os
from pathlib import Path
import re

from backup_config import validate_backup_config as _backup_config
import bounded_http
import chat_destination
import health_heartbeat
import install_options_contract
from mcs_util import REPO
from stats_math import finite_number
import summary_schedule

# ---- typesafe config rules ------------------------------------------
# name -> (required, check) — check(v) -> error string | None
def _positive_int(value):
    return None if type(value) is int and 0 < value < 2**63 \
        else "正の整数（MCSユーザーID）を指定してください"


def _nonempty_str(v):
    return None if isinstance(v, str) and v.strip() else "空でない文字列を指定してください"


def _bool(v):
    return None if type(v) is bool else "true（有効）かfalse（無効）を指定してください"


def _int_range(lo, hi):
    def f(v):
        if type(v) is not int or not (lo <= v <= hi):
            return f"{lo}から{hi}までの整数を指定してください"
        return None
    return f


def positive_number_problem(v):
    return (None if type(v) in (int, float) and 0 < v <= 1e9
            else "0より大きく10億以下の数値を指定してください")


def project_scope(value):
    """Normalize an explicit patient scope; null means all and [] means none."""
    if value is None:
        return None
    if not isinstance(value, list) or any(type(p) is not int or p <= 0 for p in value):
        raise ValueError("project_ids_invalid")
    return sorted(set(value))


def _bot_profile(v):
    ok = isinstance(v, str) and re.fullmatch(r"[a-z0-9_-]+", v)
    return None if ok else "半角英小文字・数字・ハイフン・アンダースコアだけで指定してください"


def _dict(v):
    return None if isinstance(v, dict) else "JSONオブジェクト（キーと値の組）を指定してください"


def _auto_recovery(v):
    if not isinstance(v, dict):
        return "JSONオブジェクト（キーと値の組）を指定してください"
    if set(v) - {"enabled", "max_attempts", "window_s"}:
        return "enabled・max_attempts・window_sだけを指定してください"
    enabled = v.get("enabled", True)
    attempts = v.get("max_attempts", 3)
    window = v.get("window_s", 86400)
    if type(enabled) is not bool:
        return "enabledはtrue（有効）かfalse（無効）を指定してください"
    if type(attempts) is not int or not 1 <= attempts <= 10:
        return "max_attemptsは1から10までの整数を指定してください"
    if type(window) is not int or not 3600 <= window <= 7 * 86400:
        return "window_sは3600から604800までの整数を指定してください"
    return None


def _install_args(value):
    return None if install_options_contract.valid(value) else "導入時の省略項目を確認してください"


def _drug_map_config(value):
    import drug_map
    problem = drug_map.config_error(value)
    return f"薬剤辞書の設定を確認してください（詳細: {problem}）" if problem else None


# Optional setup guidance: the code default applies until a release flips it,
# while an explicit true/false in optional_features always wins over that flip.
# The value only decides whether the guidance is shown; it never registers,
# consents, sends or starts anything.
OPTIONAL_FEATURE_DEFAULTS = {"csdc": False}


def _optional_features(value):
    if not isinstance(value, dict):
        return "JSONオブジェクト（キーと値の組）を指定してください"
    bad = sorted(k for k, v in value.items() if k in OPTIONAL_FEATURE_DEFAULTS and type(v) is not bool)
    return f"{bad[0]}: true（案内を表示）かfalse（案内を省略）を指定してください" if bad else None


def feature_enabled(cfg, name: str) -> bool:
    """The explicit optional_features choice, else this release's default."""
    if name not in OPTIONAL_FEATURE_DEFAULTS:
        return False                                # a feature this release does not implement
    value = cfg.get("optional_features") if isinstance(cfg, dict) else None
    choice = value.get(name) if isinstance(value, dict) else None
    return choice if type(choice) is bool else OPTIONAL_FEATURE_DEFAULTS[name]


def _stamps_config(value):
    from stamp_contract import config_error
    problem = config_error(value)
    return f"MCSスタンプの設定を確認してください（{problem}）" if problem else None


def _attachment_ocr_config(value):
    from attachment_ocr import config_error
    problem = config_error({"attachment_ocr": value})
    return f"添付OCRの設定を確認してください（{problem}）" if problem else None


def recovery_python_problem(path, update_repo=None, *, checkout=REPO):
    """An independent runtime cannot live in either mutable checkout."""
    if not isinstance(path, str) or not os.path.isabs(path):
        return "Python実行ファイルの絶対パスを指定してください"
    try:
        for root in (checkout, update_repo):
            if root is not None and Path(path).resolve().is_relative_to(Path(root).resolve()):
                return "復旧用Pythonは更新対象フォルダーの外に置いてください"
    except (OSError, RuntimeError):
        return "復旧用Pythonの保存場所を確認できません"
    return None


_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
TAILNET_HOST = re.compile(rf"^{_LABEL}(?:\.{_LABEL})*\.ts\.net$")
REMOTE_ACCESS_PORT = 8770


def remote_access(cfg):
    """The saved resident-workspace settings, or None when this Mac is not set up for other devices."""
    value = cfg.get("remote_access") if isinstance(cfg, dict) else None
    return value if isinstance(value, dict) and value and remote_access_problem(value) is None else None


def remote_access_problem(v):
    """``remote_access``: the resident patient workspace published to this Mac's tailnet with `tailscale serve`;
    an empty object means it is off."""
    if not isinstance(v, dict) or set(v) - {"tailnet_host", "port", "route_settings"}:
        return "tailnet_host・port・route_settingsだけを持つJSONオブジェクトを指定してください"
    if not v:
        return None
    if not isinstance(v.get("tailnet_host"), str) or not TAILNET_HOST.match(v["tailnet_host"]):
        return "tailnet_host: このMacのTailscaleの名前（例: mac-mini.example.ts.net）を指定してください"
    if "port" in v and not (type(v["port"]) is int and 1024 <= v["port"] <= 65535):
        return "port: 1024から65535までの整数を指定してください"
    if "route_settings" in v and not (isinstance(v["route_settings"], str) and os.path.isabs(v["route_settings"])):
        return "route_settings: 訪問ルートの設定ファイルの絶対パスを指定してください"
    return None


_homecare_module_validator = None


def register_homecare_module_validator(validator):
    """Register the feature layer's module-list validator without the core importing that layer."""
    global _homecare_module_validator
    _homecare_module_validator = validator


def _homecare_config(v):
    """The enabled home-care module list; available names are checked by the catalog when it is loaded."""
    if not isinstance(v, dict) or set(v) - {"modules"}:
        return "modulesだけを持つJSONオブジェクトを指定してください"
    names = v.get("modules", ["pharmacy"])
    if not isinstance(names, list) or not names or any(not isinstance(name, str) or not name for name in names):
        return "modules: 有効にするモジュール名の文字列の並びを指定してください"
    if len(set(names)) != len(names):
        return "modules: 同じモジュールを重ねて指定しないでください"
    return _homecare_module_validator(names) if _homecare_module_validator else None


def _urgency_escalation(v):
    """Reuse notify_urgent.settings(): on/shadow with a policy it would
    silently drop (no explicit room_cooldown_min, bad type) is an error."""
    if not isinstance(v, dict):
        return "JSONオブジェクト（キーと値の組）を指定してください"
    mode = v.get("mode", "off")
    if mode not in ("off", "on", "shadow"):
        return 'mode: "off"（無効）、"on"（有効）、"shadow"（比較のみ）から選んでください'
    if mode == "off":
        return None
    import notify_urgent
    if notify_urgent.settings({"urgency_escalation": v}) is None:
        return ("通知条件が不足しています。sourceは\"llm\"とし、room_cooldown_minを"
                "指定してください。after_min/repeat_min/request_after_min/room_cooldown_minは"
                "正の数、max_repeats/max_per_dayは0以上の整数で指定してください")
    return None


CONFIG_RULES = {
    "install_args":          (False, _install_args),
    "runtime_mode":          (False, lambda v: None if v in ("hermes", "standalone")
                             else '"hermes"（Hermes経由）か"standalone"（独立動作）を選んでください'),
    "recovery_python":       (False, recovery_python_problem),
    "mcs_login_id":          (True,  _nonempty_str),
    "mcs_account_user_id":   (False, _positive_int),
    "notify_target":         (True,  _nonempty_str),
    "notify_bot_profile":    (False, _bot_profile),
    "notify_system_target":  (False, _nonempty_str),
    "hermes_bin":            (False, _nonempty_str),
    "discover_archived":     (False, _bool),
    "deep_history":          (False, _bool),
    "trickle_pages":         (False, _int_range(1, 40)),
    "notify_max_age_h":      (False, positive_number_problem),
    "notify_all_replies":    (False, _bool),
    "job_budget_seconds":    (False, positive_number_problem),
    "self_posts":            (False, _bool),
    "metadata_shadow":       (False, _bool),
    "metadata_refresh_publish": (False, _bool),
    "metadata_actors":       (False, _bool),
    "stamps":                (False, _stamps_config),
    "attachment_ocr":        (False, _attachment_ocr_config),
    "optional_features":     (False, _optional_features),
    "sdc":                   (False, _dict),
    "clinical_metadata":     (False, _bool),
    "drug_info_watch":       (False, _bool),
    "notify":                (False, _dict),
    "signals":               (False, _dict),
    "semantic":              (False, _dict),
    "cloud_llm":             (False, _dict),
    "extract":               (False, _dict),
    "update":                (False, _dict),
    "local_llm":             (False, _dict),
    "health":                (False, _dict),
    "daily_digest":          (False, _dict),
    "periodic_summary":      (False, _dict),
    "followup_items":        (False, lambda v: None if isinstance(v, dict) and set(v) <= {"retention_days"}
                             and (type(v.get("retention_days", 1)) is int and v.get("retention_days", 1) > 0)
                             else "retention_days に1以上の整数だけを指定してください"),
    "drug_map":              (False, _drug_map_config),
    "backup":                (False, _backup_config),
    "urgency_escalation":    (False, _urgency_escalation),
    "watchdog_grace_s":      (False, lambda v: None if type(v) is int and 0 <= v <= 3600
                             else "0から3600までの整数を指定してください"),
    "auto_recovery":         (False, _auto_recovery),
    "remote_access":         (False, remote_access_problem),
    "homecare":              (False, _homecare_config),
}


def validate_standalone(cfg: dict) -> list[str]:
    """runtime_mode=standalone: the grants Hermes plugin settings carry
    (allowed users, projects, Discord chats/roles) live in notify.<t>,
    and Slack/Discord targets must name a concrete channel."""
    if cfg.get("runtime_mode") != "standalone":
        return []
    errors = []
    for key in ("notify_target", "notify_system_target"):
        target = cfg.get(key)
        if not isinstance(target, str):
            continue
        if target in ("local", "off"):  # Existing placeholders for an installation without external notifications.
            continue
        transport, _, channel = target.strip().partition(":")
        if transport not in ("discord", "slack", "lineworks"):
            errors.append(f"{key}: 独立動作の通知先はdiscord:、slack:、"
                          "lineworks:のいずれかで指定してください")
        elif transport == "discord" and not channel.isdecimal():
            errors.append(f"{key}: 独立動作ではdiscord:<チャンネルID>を指定してください")
        elif transport == "slack" and not re.fullmatch(r"[CGD][A-Z0-9]{8,}", channel):
            errors.append(f"{key}: 独立動作ではslack:<C/G/Dで始まる会話ID>を指定してください "
                          "（スレッド・ユーザー宛ての指定はHermes経由のみ対応）")
    return errors


def _validate_llm(ll: dict) -> list[str]:
    """local_llm subkeys — url must stay an unauthenticated loopback
    http endpoint (mirrors bounded_http.loopback_endpoint_allowed):
    message bodies are PHI and must not leave the machine."""
    errors = []
    for key in ("url", "model"):
        if key in ll and (not isinstance(ll[key], str)
                          or not ll[key].strip()):
            errors.append(f"local_llm.{key}: 空でない文字列を指定してください")
    if "admission" in ll and type(ll["admission"]) is not bool:
        errors.append("local_llm.admission: true（有効）かfalse（無効）を指定してください")
    guard = ll.get("disk_guard_mb")
    if "disk_guard_mb" in ll and (not finite_number(guard) or guard < 0):
        errors.append("local_llm.disk_guard_mb: 0以上の数（MB）を指定してください。0で無効です")
    url = ll.get("url")
    if isinstance(url, str) and url.strip():
        try:
            allowed = bounded_http.loopback_endpoint_allowed(url)
        except Exception:
            allowed = False
        if not allowed:
            errors.append(
                "local_llm.url: この端末内のhttp://接続先を指定してください "
                "（127.0.0.1/localhost/::1）。認証情報や#以降の指定は使えません。"
                "投稿本文を端末の外へ送信しないための制限です")
    return errors


# = notify_cmds.SCOPE_MAX: the runner rejects, and the plugin truncates to,
# a static project scope longer than this
PROJECT_SCOPE_MAX = 1000


def _project_scope_errors(transport: str, scope: dict) -> list[str]:
    """project_ids_auto must be a bool; project_ids a list of positive
    int64 ids, empty only when project_ids_auto is true."""
    errors = []
    automatic = scope.get("project_ids_auto", False)
    if type(automatic) is not bool:
        errors.append(f"notify.{transport}.project_ids_auto: true（有効）かfalse（無効）を指定してください")
    projects = scope.get("project_ids", [])
    if not (isinstance(projects, list)
            and all(type(v) is int and 0 < v < 2**63 for v in projects)
            and (projects or automatic is True)):
        errors.append(f"notify.{transport}.project_ids: 0より大きい整数のリスト、またはproject_ids_auto=trueを指定してください")
    return errors


# Objects whose keys are data (an ID mapped to a value), not setting names; validate_notify checks their shape.
DATA_KEYED_OBJECTS = frozenset({"notify.lineworks.user_names", "notify.route_epochs"})


def validate_notify(ntf: dict) -> list[str]:
    """Subkey checks for the notify block — mirrors notify_cards'
    contracts: interactive is a closed enum, discord delivery scope is
    all-or-nothing, and scope is required when cards are on."""
    errors = []
    if "interactive" in ntf \
            and ntf["interactive"] not in ("discord", "slack", "lineworks", "off"):
        errors.append('notify.interactive: "discord"、'
                      '"slack"、"lineworks"、"off"（無効）から選んでください')
    if "card_thread" in ntf and type(ntf["card_thread"]) is not bool:
        errors.append("notify.card_thread: true（有効）かfalse（無効）を指定してください")
    if "reply_cards" in ntf and type(ntf["reply_cards"]) is not bool:
        errors.append("notify.reply_cards: true（有効）かfalse（無効）を指定してください")
    if "card_local_link" in ntf and type(ntf["card_local_link"]) is not bool:
        errors.append("notify.card_local_link: true（有効）かfalse（無効）を指定してください")
    if "preview_privacy" in ntf and ntf["preview_privacy"] not in ("full", "initial", "minimal"):
        errors.append('notify.preview_privacy: "full"（氏名を表示・既定）、'
                      '"initial"（氏名の1文字目だけ）、"minimal"（患者情報なし）から選んでください')
    for key in ("route_epoch", "card_thread_archive_min"):
        if key in ntf:
            err = _int_range(1, 10 ** 9)(ntf[key])
            if err:
                errors.append(f"notify.{key}: {err}")
    if "route_epochs" in ntf:
        epochs = ntf["route_epochs"]
        if not isinstance(epochs, dict):
            errors.append("notify.route_epochs: 経路名をキーにしたJSONオブジェクトを指定してください")
        else:
            known = {"default"}
            entries = ntf.get("routes", [])
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict) and isinstance(entry.get("route_id"), str):
                        route_id = entry["route_id"].strip()
                        if route_id and len(route_id) <= 100 and not any(ord(char) < 32 for char in entry["route_id"]):
                            known.add(route_id)
            for route_id, epoch in epochs.items():
                valid_name = isinstance(route_id, str) and bool(route_id.strip()) \
                    and len(route_id.strip()) <= 100 and not any(ord(char) < 32 for char in route_id)
                if not valid_name or route_id != route_id.strip():
                    errors.append("notify.route_epochs: 経路名は前後に空白のない100字以内の空でない文字列を指定してください")
                elif route_id == "default":
                    errors.append("notify.route_epochs.default: defaultの世代はnotify.route_epochで指定してください")
                elif route_id.strip() not in known:
                    errors.append(f"notify.route_epochs.{route_id}: 設定にある経路名を指定してください")
                if type(epoch) is not int or not 1 <= epoch <= 10 ** 9:
                    errors.append(f"notify.route_epochs.{route_id}: 1以上10億以下の整数を指定してください")
    if "batch" in ntf:
        batch = ntf["batch"]
        if not isinstance(batch, dict):
            errors.append("notify.batch: JSONオブジェクト（キーと値の組）を指定してください")
        else:
            extra = sorted(set(batch) - {"enabled", "window_minutes", "night_start_hour", "night_end_hour", "grouping"})
            if extra:
                errors.append(f"notify.batch: 使えない項目があります（{', '.join(extra)}）")
            if "enabled" in batch and type(batch["enabled"]) is not bool:
                errors.append("notify.batch.enabled: true（有効）かfalse（無効）を指定してください")
            if "grouping" in batch and batch["grouping"] not in ("patient", "facility", "unit"):
                errors.append('notify.batch.grouping: "patient"（患者ごと・既定）、'
                              '"facility"（施設ごと）、"unit"（ユニットごと）から選んでください')
            if "window_minutes" in batch:
                err = _int_range(15, 720)(batch["window_minutes"])
                if err:
                    errors.append(f"notify.batch.window_minutes: {err}")
            for key in ("night_start_hour", "night_end_hour"):
                if key in batch:
                    err = _int_range(0, 23)(batch[key])
                    if err:
                        errors.append(f"notify.batch.{key}: {err}")
    if "assignment" in ntf:
        assignment = ntf["assignment"]
        if not isinstance(assignment, dict):
            errors.append("notify.assignment: JSONオブジェクト（キーと値の組）を指定してください")
        else:
            extra = sorted(set(assignment) - {"enabled", "shared", "routes"})
            if extra:
                errors.append(f"notify.assignment: 使えない項目があります（{', '.join(extra)}）")
            if "enabled" in assignment and type(assignment["enabled"]) is not bool:
                errors.append("notify.assignment.enabled: true（有効）かfalse（無効）を指定してください")
            if "shared" in assignment and assignment["shared"] not in ("keep", "replace"):
                errors.append("notify.assignment.shared: keep（共有経路にも残す）かreplace（担当経路だけ）を指定してください")
            if "routes" in assignment:
                amap = assignment["routes"]
                if not isinstance(amap, dict):
                    errors.append("notify.assignment.routes: 担当者IDをキー・経路名を値にしたJSONオブジェクトを指定してください")
                else:
                    known = set()
                    entries = ntf.get("routes", [])
                    if isinstance(entries, list):
                        known = {e.get("route_id") for e in entries
                             if isinstance(e, dict) and isinstance(e.get("route_id"), str)}
                    known.add("default")
                    for actor_key, route_id in amap.items():
                        if not isinstance(actor_key, str) or not actor_key.startswith(("slack:", "discord:", "lineworks:")):
                            errors.append("notify.assignment.routes: キーは slack:/discord:/lineworks: で始まる利用者IDを指定してください")
                            continue
                        if not isinstance(route_id, str) or route_id.strip() not in known:
                            errors.append(f"notify.assignment.routes: 経路名 {route_id!r} はnotify.routesにある経路名を指定してください")
    if "operator" in ntf:
        err = _nonempty_str(ntf["operator"])
        if err:
            errors.append(f"notify.operator: {err}")
    for transport, tenant in (("discord", "guild_id"),
                              ("slack", "team_id"),
                              ("lineworks", "team_id")):
        d = ntf.get(transport)
        if d is None:
            if ntf.get("interactive") == transport:
                errors.append(f'notify.{transport}: 通知カードの接続設定が必要です。'
                              f'現在の接続先は"{transport}"です')
        elif not isinstance(d, dict):
            errors.append(f"notify.{transport}: JSONオブジェクト（キーと値の組）を指定してください")
        else:
            errors.extend(
                f"notify.{transport}.{k}: 空でない文字列を指定してください"
                for k in ("profile", "application_id", tenant,
                          "channel_id")
                if not isinstance(d.get(k), str) or not d[k].strip())
            # delivery_scope() rejects a slack block carrying
            # guild_id outright — flag it at config time too
            if transport in ("slack", "lineworks") and "guild_id" in d:
                errors.append(f"notify.{transport}.guild_id: この項目は使えません "
                              f"（{transport}ではteam_idを指定してください）")
            if transport == "lineworks":
                for key in ("application_id", "team_id"):
                    v = d.get(key)
                    if not (isinstance(v, str) and re.fullmatch(r"[1-9][0-9]{0,18}", v)
                            and 0 < int(v) < 2**63):
                        errors.append(f"notify.lineworks.{key}: 0より大きい整数を文字列で指定してください")
                for key in ("channel_id", "profile"):
                    v = d.get(key)
                    pattern = r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}" if key == "channel_id" else r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
                    if not isinstance(v, str) or not re.fullmatch(pattern, v):
                        errors.append(f"notify.lineworks.{key}: IDの形式を確認してください")
                users = d.get("allowed_user_ids")
                if not (isinstance(users, list) and users
                        and all(isinstance(v, str) and re.fullmatch(
                            r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}", v) for v in users)):
                    errors.append("notify.lineworks.allowed_user_ids: IDを1件以上のリストで指定してください")
                names = d.get("user_names", {})
                if not (isinstance(names, dict) and all(
                        isinstance(k, str) and re.fullmatch(r"[A-Za-z0-9._@-]{1,128}", k)
                        and isinstance(v, str) and 0 < len(v.strip()) <= 40
                        for k, v in names.items())):
                    errors.append("notify.lineworks.user_names: {userId: 表示名(40字以内)}の形式で指定してください")
                errors.extend(_project_scope_errors("lineworks", d))
    if "routes" in ntf:
        entries = ntf["routes"]
        if not isinstance(entries, list):
            errors.append("notify.routes: 通知経路のリストを指定してください")
        else:
            seen = set()
            default = chat_destination.default_identity(ntf)
            destinations = {default: "default"} if default is not None else {}
            for index, entry in enumerate(entries):
                prefix = f"notify.routes[{index}]"
                if not isinstance(entry, dict):
                    errors.append(f"{prefix}: JSONオブジェクト（キーと値の組）を指定してください")
                    continue
                route_id = entry.get("route_id")
                if not isinstance(route_id, str) or not route_id.strip() or len(route_id.strip()) > 100 \
                        or route_id != route_id.strip() or any(ord(char) < 32 for char in route_id):
                    errors.append(f"{prefix}.route_id: 前後に空白のない100字以内の空でない文字列を指定してください")
                else:
                    normalized = route_id.strip()
                    if normalized == "default" or normalized in seen:
                        errors.append(f"{prefix}.route_id: 既存のdefaultと重ならない一意な名前を指定してください")
                    seen.add(normalized)
                transport = entry.get("transport")
                tenant = ({"discord": "guild_id", "slack": "team_id", "lineworks": "team_id"}.get(transport)
                          if isinstance(transport, str) else None)
                if tenant is None:
                    errors.append(f'{prefix}.transport: "discord"、"slack"、"lineworks"から選んでください')
                    continue
                required = ("profile", "application_id", tenant, "channel_id")
                allowed = {"route_id", "transport", *required}
                extra = sorted(set(entry) - allowed
                               - ({"guild_id"} if transport in ("slack", "lineworks") else set()))
                if extra:
                    errors.append(f"{prefix}: 使えない項目があります（{', '.join(extra)}）")
                errors.extend(
                    f"{prefix}.{key}: 空でない文字列を指定してください"
                    for key in required
                    if not isinstance(entry.get(key), str) or not entry[key].strip())
                if transport in ("slack", "lineworks") and "guild_id" in entry:
                    errors.append(f"{prefix}.guild_id: この項目は使えません（{transport}ではteam_idを指定してください）")
                # Same transport and channel is the same destination, whatever profile or app reaches it.
                destination = chat_destination.identity(transport, entry.get("channel_id"))
                if destination is not None:
                    if destination in destinations:
                        errors.append(f"{prefix}: 同じ宛先の経路は1件だけにしてください"
                                      f"（{destinations[destination]} と同じチャンネルです）")
                    else:
                        destinations[destination] = route_id.strip() if isinstance(route_id, str) else str(index)
    return errors


def _validate_update(upd: dict) -> list[str]:
    """Subkey checks for the update block — the self-updater's policy.
    mode is a killswitch/opt-in gate; auto_delay_h==0 means 'apply as
    soon as detected' (explicit opt-in, default is delayed)."""
    errors = []
    if "mode" in upd and upd["mode"] not in ("off", "notify", "auto"):
        errors.append('update.mode: "off"（無効）、"notify"（通知のみ）、"auto"（自動更新）から選んでください')
    if "auto_delay_h" in upd:
        v = upd["auto_delay_h"]
        if type(v) not in (int, float) or not 0 <= v <= 1e9:
            errors.append("update.auto_delay_h: 0以上10億以下の数値を指定してください")
    if "include_prerelease" in upd \
            and type(upd["include_prerelease"]) is not bool:
        errors.append("update.include_prerelease: true（有効）かfalse（無効）を指定してください")
    return errors


def _validate_health(h: dict) -> list[str]:
    """Subkey checks for the health block consumed by health_watch:
    tick_interval_s is the producer's check cadence, max_missed_runs
    the missed-tick grace window before staleness is declared (the
    schedule settings require an int in [0,100]). heartbeat_url is
    validated here but never copied into the error text."""
    errors = []
    if "tick_interval_s" in h:
        v = h["tick_interval_s"]
        if type(v) not in (int, float) or not 0 < v <= 86400:
            errors.append("health.tick_interval_s: "
                          "0より大きく86400以下の数値を指定してください")
    if "max_missed_runs" in h:
        err = _int_range(0, 100)(h["max_missed_runs"])
        if err:
            errors.append(f"health.max_missed_runs: {err}")
    if "attachment_ocr_retained_warn_days" in h:
        # Same bounds health_policy.ocr_retained_warn_days accepts.
        err = _int_range(1, 3650)(h["attachment_ocr_retained_warn_days"])
        if err:
            errors.append(f"health.attachment_ocr_retained_warn_days: {err}")
    if "heartbeat_url" in h and h["heartbeat_url"] is not None:
        problem = health_heartbeat.heartbeat_url_problem(h["heartbeat_url"])
        if problem:
            errors.append(
                "health.heartbeat_url: 2048バイト以内のASCIIのhttps URLを指定してください"
                "（127.0.0.1・localhost・::1へのhttpのみ例外的に可）。"
                "前後の空白・URL埋込みの認証情報・#以降は使えません。"
                "省略またはnullなら送信しません"
                f"（問題: {problem}）")
    return errors


def validate_config(cfg: dict) -> tuple[list[str], list[str]]:
    """(errors, warnings) for config.json — typesafe required
    conditions. Unknown keys warn (forward-compat) but never fail."""
    errors, warnings = [], []
    if not isinstance(cfg, dict):
        return ["config.jsonはJSONオブジェクト（キーと値の組）で保存してください"], []
    warnings.extend(f"未対応の設定項目: {key}（この版では使いません）"
                    for key in sorted(set(cfg) - set(CONFIG_RULES)))
    for key, (required, check) in CONFIG_RULES.items():
        if key not in cfg:
            if required:
                errors.append(f"必須の設定項目がありません: {key}")
            continue
        err = check(cfg[key])
        if err:
            errors.append(f"{key}: {err}")
    features = cfg.get("optional_features")
    if isinstance(features, dict):
        # a later release's feature name survives a rollback as a warning only
        warnings.extend(f"未対応の任意機能: optional_features.{key}（この版では使いません）"
                        for key in sorted(set(features) - set(OPTIONAL_FEATURE_DEFAULTS)))
    sig = cfg.get("signals")
    ext = cfg.get("extract")
    if isinstance(ext, dict) and "prefilter" in ext and type(ext["prefilter"]) is not bool:
        errors.append("extract.prefilter: true（有効）かfalse（無効）を指定してください")
    if isinstance(ext, dict) and "patient_state_context" in ext and type(ext["patient_state_context"]) is not bool:
        errors.append("extract.patient_state_context: true（有効）かfalse（無効）を指定してください")
    context_key = ("patient_context" if "patient_context" in ext else "patient_context_nightly") \
        if isinstance(ext, dict) else None
    if context_key is not None and context_key in ext:
        context_settings = ext[context_key]
        prefix = f"extract.{context_key}"
        if not isinstance(context_settings, dict):
            errors.append(f"{prefix}: JSONオブジェクト（キーと値の組）を指定してください")
        else:
            if set(context_settings) - {"enabled", "publication"}:
                errors.append(f"{prefix}: enabledとpublication以外の設定項目は使えません")
            for key in ("enabled", "publication"):
                if key in context_settings and type(context_settings[key]) is not bool:
                    errors.append(f"{prefix}.{key}: true（有効）かfalse（無効）を指定してください")
    import mcs_account
    problem = mcs_account.config_problem(cfg)
    if problem == "mcs_account_user_id_conflict":
        errors.append("mcs_account_user_id: stamps.account_user_idと異なる値です。"
                      "正本のmcs_account_user_idに一本化してください（不一致では収集とスタンプ送信を止めます）")
    warning = mcs_account.binding_warning(cfg)
    if warning == "mcs_account_user_id_legacy_alias":
        warnings.append("stamps.account_user_id: 後方互換の設定です。正本のmcs_account_user_idへ移してください")
    elif warning == "mcs_account_user_id_duplicate":
        warnings.append("stamps.account_user_id: mcs_account_user_idと重複しています。stamps側を消してください")
    elif warning == "mcs_account_user_id_unbound":
        warnings.append("mcs_account_user_id: 未設定です。薬局共有のMCSアカウントでログインし、"
                        "ユーザーIDを設定してください（現行の移行期間中は収集を止めませんが、スタンプ送信には必要です）")
    stamps_cfg = cfg.get("stamps")
    if isinstance(stamps_cfg, dict) and stamps_cfg.get("enabled") is True \
            and mcs_account.account_user_id(cfg) is None and problem is None:
        errors.append("stamps: 送信にはmcs_account_user_id（薬局共有MCSアカウントのユーザーID）が必要です")
    if isinstance(stamps_cfg, dict) and isinstance(stamps_cfg.get("operator"), str) \
            and "operators" not in stamps_cfg:
        warnings.append("stamps.operator: 後方互換の設定です。複数操作者に対応した stamps.operators（配列）へ移してください")
    from upgrade_scope import config_problems as upgrade_scope_problems
    scope_errors, scope_warnings = upgrade_scope_problems(cfg)
    errors.extend(scope_errors)
    warnings.extend(scope_warnings)
    if isinstance(sig, dict) and "notify" in sig and type(sig["notify"]) is not bool:
        errors.append("signals.notify: true（有効）かfalse（無効）を指定してください")
    ntf = cfg.get("notify") if isinstance(cfg.get("notify"), dict) else {}
    if isinstance(sig, dict) and sig.get("notify") is True \
            and ntf.get("interactive", "off") == "off":
        # alerts are delivered as cards only: with cards off every alert
        # is held and nothing says so
        errors.append('signals.notify: アラートは通知カードで届くため、notify.interactiveを'
                      '"slack"、"discord"、"lineworks"のいずれかに設定してください')
    esc = cfg.get("urgency_escalation")
    if isinstance(esc, dict) and esc.get("mode") == "on" \
            and ntf.get("interactive") != "lineworks" and (
            ntf.get("card_thread") is not True
            or ntf.get("interactive") not in ("slack", "discord")):
        # Slack/Discord post the re-check notice only in the source
        # thread, which needs card threads; LINE WORKS posts it in the
        # room itself; anywhere else it waits out its hold and is dropped
        errors.append('urgency_escalation.mode "on": 再確認通知にはnotify.interactiveを"lineworks"にするか、'
                      'notify.card_threadをtrue、notify.interactiveを"slack"か"discord"に設定してください')
    if isinstance(sig, dict):
        for key in ("self_organizations", "self_professions",
                    "request_targets", "med_exclude_names"):
            if key in sig:
                v = sig[key]
                if not (isinstance(v, list)
                        and all(isinstance(x, str) and x.strip()
                                for x in v)):
                    errors.append(f"signals.{key}: 空でない文字列を並べたリストを指定してください")
        for key in ("digest", "self_reaction_response"):
            if key in sig and type(sig[key]) is not bool:
                errors.append(f"signals.{key}: true（有効）かfalse（無効）を指定してください")
        if "digest_interval_h" in sig:
            err = positive_number_problem(sig["digest_interval_h"])
            if err:
                errors.append(f"signals.digest_interval_h: {err}")
        if "tiers" in sig and not isinstance(sig["tiers"], dict):
            errors.append("signals.tiers: JSONオブジェクト（キーと値の組）を指定してください")
    dd = cfg.get("daily_digest")
    if isinstance(dd, dict):
        if "enabled" in dd and type(dd["enabled"]) is not bool:
            errors.append("daily_digest.enabled: true（有効）かfalse（無効）を指定してください")
        if "hour_jst" in dd:
            err = _int_range(0, 23)(dd["hour_jst"])
            if err:
                errors.append(f"daily_digest.hour_jst: {err}")
        if "include_names" in dd and type(dd["include_names"]) is not bool:
            errors.append("daily_digest.include_names: true（有効）かfalse（無効）を指定してください")
        if "homecare_notices" in dd and type(dd["homecare_notices"]) is not bool:
            errors.append("daily_digest.homecare_notices: true（有効）かfalse（無効）を指定してください")
        if "scope" in dd:
            import notify_digest
            flt = (notify_digest.parse_scope(dd["scope"])
                   if isinstance(dd["scope"], str) and len(dd["scope"]) <= 200
                   else "文字列で指定してください")
            if isinstance(flt, str) or flt["mine"]:
                errors.append("daily_digest.scope: 通知する範囲の指定を確認してください。" + (
                    flt if isinstance(flt, str) else
                    "mineは操作したユーザーの指定が必要です。station:/project:/days:を使ってください"))
    if isinstance(cfg.get("periodic_summary"), dict):
        errors.extend(summary_schedule.config_problems(cfg["periodic_summary"]))
        # "slack:new" asks for a channel of its own, so only a real ID can collide
        summary_target = cfg["periodic_summary"].get("target")
        if (isinstance(summary_target, str) and summary_target != "slack:new"
                and summary_schedule.shares_patient_destination(cfg, summary_target)):
            errors.append("periodic_summary.target: 患者ごとの通知先・カードのチャンネル・通知経路（notify.routes）・"
                          "運用通知先とは別の専用チャンネルを指定してください")
    if isinstance(cfg.get("notify"), dict):
        errors.extend(validate_notify(cfg["notify"]))
        # a scope block for the transport that is NOT active is stale —
        # keep it as a warning so a discord->slack switch leaves a
        # visible note instead of a silently ignored config
        act = cfg["notify"].get("interactive")
        # standalone sends every target through its own scope block; LINE WORKS
        # text delivery uses the independent adapter in both runtimes.
        used = {t.split(":", 1)[0] for t in (
            cfg.get("notify_target"), cfg.get("notify_system_target"))
            if isinstance(t, str) and (cfg.get("runtime_mode") == "standalone"
                                       or t.startswith("lineworks:"))}
        for other in ("discord", "slack", "lineworks"):
            if other != act and other not in used and isinstance(cfg["notify"].get(other),
                                           dict):
                warnings.append(
                    f"notify.{other}: 接続設定がありますが、現在の通知先は"
                    f"{act!r}です。切り替えるまでこの設定は使いません")
        for transport in ("discord", "slack", "lineworks"):
            scope = cfg["notify"].get(transport)
            projects = scope.get("project_ids") if isinstance(scope, dict) else None
            if isinstance(projects, list) and len(projects) > PROJECT_SCOPE_MAX \
                    and scope.get("project_ids_auto") is not True:
                warnings.append(
                    f"notify.{transport}.project_ids: {len(projects)}件は"
                    f"カード・要約の上限{PROJECT_SCOPE_MAX}件を超えています。"
                    "IDの小さい順に集計します。project_ids_auto=trueの利用を検討してください")
    if isinstance(cfg.get("local_llm"), dict):
        errors.extend(_validate_llm(cfg["local_llm"]))
    if isinstance(cfg.get("semantic"), dict):
        try:
            from semantic_policy import semantic_config
            errors.extend(f"semantic: 意味解析の設定を確認してください（詳細: {error}）"
                          for error in semantic_config(cfg)[1])
        except Exception as e:  # validator itself must not crash check
            errors.append(f"semantic: 設定の検証に失敗しました（{type(e).__name__}）")
    if isinstance(cfg.get("cloud_llm"), dict):
        from cloud_policy import cloud_config
        errors.extend(cloud_config(cfg)[1])
    if isinstance(cfg.get("update"), dict):
        errors.extend(_validate_update(cfg["update"]))
    if isinstance(cfg.get("health"), dict):
        errors.extend(_validate_health(cfg["health"]))
    lineworks_scope = ntf.get("lineworks")
    lineworks_target = any(
        isinstance(cfg.get(key), str) and cfg[key].strip().startswith("lineworks:")
        for key in ("notify_target", "notify_system_target"))
    if lineworks_target and not isinstance(lineworks_scope, dict):
        errors.append("notify.lineworks: LINE WORKS送信には接続設定が必要です")
    if isinstance(lineworks_scope, dict) and isinstance(lineworks_scope.get("channel_id"), str):
        expected = "lineworks:" + lineworks_scope["channel_id"]
        for key in ("notify_target", "notify_system_target"):
            target = cfg.get(key)
            if isinstance(target, str) and target.strip().startswith("lineworks:") \
                    and target.strip() != expected:
                errors.append(
                    f"{key}: LINE WORKSの送信先はnotify.lineworks.channel_idと同じトークルームを指定してください")
    if cfg.get("runtime_mode") == "standalone":
        errors.extend(validate_standalone(cfg))
        errors.extend(validate_standalone_scope(cfg))
    return errors, warnings


def validate_standalone_scope(cfg: dict) -> list[str]:
    """Require explicit actor and project scopes for independent connectors."""
    errors = []
    ntf = cfg.get("notify") if isinstance(cfg.get("notify"), dict) else {}
    targets = [cfg.get("notify_target"), cfg.get("notify_system_target")]
    active = {ntf.get("interactive")} if isinstance(ntf.get("interactive"), str) else set()
    active |= {
        value.split(":", 1)[0] for value in targets if isinstance(value, str)}
    for transport in ("slack", "discord"):
        if transport not in active:
            continue
        scope = ntf.get(transport)
        if not isinstance(scope, dict):
            errors.append(f"notify.{transport}: 独立動作では操作を許可する範囲を明示してください")
            continue
        users = scope.get("allowed_user_ids")
        if not (isinstance(users, list) and users and all(
                isinstance(uid, str) and uid.strip() for uid in users)):
            errors.append(f"notify.{transport}.allowed_user_ids: IDを1件以上のリストで指定してください")
        errors.extend(_project_scope_errors(transport, scope))
        if transport == "discord" and "allowed_chat_ids" in scope:
            chats = scope["allowed_chat_ids"]
            try:
                valid_chats = isinstance(chats, list) and chats and all(
                    isinstance(chat, str) and chat.isdecimal() and int(chat) > 0 for chat in chats)
            except ValueError:
                valid_chats = False
            if not valid_chats:
                errors.append("notify.discord.allowed_chat_ids: チャンネルIDを1件以上のリストで指定してください")
        if transport == "discord" and "allowed_role_ids" in scope:
            roles = scope["allowed_role_ids"]
            if not (isinstance(roles, list) and all(isinstance(role, str)
                    and role.strip() and role != scope.get("guild_id") for role in roles)):
                errors.append("notify.discord.allowed_role_ids: IDをリストで指定してください。@everyoneは許可できません")
    return errors


def transport_enabled(cfg, transport):
    """Whether this transport needs its own connection settings: its cards are on, or a standalone
    text destination (patient, system or まとめ配信) uses it."""
    targets = (cfg.get("notify_target"), cfg.get("notify_system_target"), summary_schedule.configured_target(cfg))
    return (cfg.get("notify") or {}).get("interactive") == transport or (
        cfg.get("runtime_mode") == "standalone" and any(
            isinstance(target, str) and target.startswith(transport + ":") for target in targets))

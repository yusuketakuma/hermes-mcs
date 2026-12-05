#!/bin/sh
# MCS の導入に必要なソフトを、次の6段階で準備します。
#   1. 基本ソフト（Homebrew・Python・Google Chrome など）
#   2. 実行環境（Hermes 経由、または MCS 単独）
#   3. Hermes の Slack／Discord 操作カード用プラグイン（MCS 単独では不要）
#   4. この Mac で動かす AI（llama-server と Mac の性能に合わせたモデル）
#   5. 定期収集などの常駐サービス
#   6. 更新に失敗したときの復旧ツールと独立した監視
#
# 使い方: ./install.sh [オプション] [HERMES_HOME]
# HERMES_HOME: Hermes の保存先（指定時は Hermes 接続。省略時 ~/.hermes）
#
# 最初は --preflight で準備状況を確認してください。
#   --preflight, --check-only  変更せずに確認。問題と対処を表示します。
#                             導入できない問題があると終了コード1になります。
#   --dry-run                 変更せず、事前確認と導入予定を表示します。
#   --mode hermes             Hermes を通じて接続します。
#   --mode standalone         Hermes を使わず MCS 単独で接続します（新規導入の推奨）。
#                             専用の Python 環境と公式接続 SDK を導入します。
#                             省略時は既存の設定を優先します。
#   --recovery-python PATH    復旧に使う独立した Python の絶対パス。
#                             更新対象フォルダの外にある既存のものを指定します。
#   --force-repo              既存の導入先をこのフォルダへ切り替えます。
#                             プラグイン・復旧ツール・サービスの参照先が変わります。
#   --with-yomitoku           非商用OCR専用 Python 3.13 環境とモデルを導入。
#                             OCRの利用開始は attachment_ocr の別途設定が必要です。
#   --with-tailscale          Mac mini 以外の端末（スマホなど）から患者画面を使う場合に
#                             Tailscale を導入。サインイン後に mcs setup accounts --local-staff で公開と職員アカウントを設定します。
#   --without-yomitoku        以前選んだOCR導入の引継ぎをやめます。導入済みのソフトは削除しません。
#   --without-tailscale       以前選んだTailscale導入の引継ぎをやめます。公開停止は mcs setup remote --off、
#                             導入済みのソフトは削除しません。
#   --no-brew                 基本ソフトの導入を省略（導入済みの場合）。
#   --no-llm                  段階4（ローカル AI のモデルと常駐サーバー）を省略。
#                             llama.cpp 本体は段階1で導入されます。別途 OpenAI 互換
#                             サーバーを 127.0.0.1:8080 で動かしてください。
#   --no-plugin               Hermes の操作カード用プラグインの導入を省略。
#                             Hermes の Slack／Discord 連携には必要です。
#                             MCS 単独接続では使用しません。
#   --no-services             定期収集などの常駐サービスの登録を省略。
#   --no-recovery             復旧ツールと更新監視の導入を省略。
#                             ログ処理プログラムの配置と旧ログの取込みは省略しません。
#   -h, --help                この説明を表示します。
#
# ローカルAIでは、導入済みの対応 Qwen を維持します。未導入時はメモリと
# チップに合わせて Qwen を選びます。MCS_LOCAL_MODEL で qwen3.5-9b・
# qwen3.8-27b・qwen3.6-35b-a3b・qwen4-35b-a3b-iq3xxs・
# qwen4-35b-a3b-iq4xs・qwen4-35b-a3b-q4kxl・qwen4-35b-a3b-q6k・
# qwen4-35b-a3b-q8kxl・qwen3.5-122b-a10b・qwen3.5-397b-a17b を明示指定できます。
#
# 通常のユーザーで実行してください（sudo は使いません）。
# 導入済みのものは確認して維持します。途中で止まった場合は表示された
# 案内に従ってください。保留記録がある場合は設定と記録を保持し、担当者に確認してください。
# 失敗した段階で停止し、その後の段階は実行しません。取得途中のファイルは再開に利用します。
# 最後に mcs setup を案内します。ログイン情報や通知先は、そこで
# 説明を読みながら入力します。パスワード・トークンは画面に表示しません。
set -eu
# files this script creates are the owner's only; existing modes are kept
umask 077
runnable_py() {  # <preferred interpreter>; first of it and python3 that actually starts
    for _rp in "$1" "$(command -v python3 || true)"; do
        if [ -n "$_rp" ] && [ -x "$_rp" ] && "$_rp" -c '' >/dev/null 2>&1; then
            printf '%s\n' "$_rp"; return 0
        fi
    done
    return 1
}

usage() {
    # Keep the complete Japanese prerequisites and option explanations above.
    awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"
    printf '\n通常はオプションなしで実行し、画面の番号を選んでください。\n'
    printf 'ソフトの準備後は、初期設定へ続けて進むか後で設定するか選べます。\n'
    printf 'AIエージェントに導入させる場合は、リポジトリURLを読み込ませたセッションを正常動作確認まで維持してください。\n'
}

# EOF is cancellation, never acceptance of a recommended action.
choose() {
    while :; do
        printf '%s' "$1"
        _answer=""
        if ! read -r _answer; then
            printf '\n入力を終了したため、ここで中止しました。\n'
            return 130
        fi
        case "$_answer" in
            ""|1) _answer=1; return ;;
            2) return ;;
            0) printf '中止しました。\n'; return 130 ;;
            *) printf '1 または 2 を入力してください。中止は 0 です。\n' ;;
        esac
    done
}

MODE=install
RUNTIME_MODE=standalone
RUNTIME_EXPLICIT=0
RECOVERY_OPTION=""
RECOVERY_PYTHON=""
SKIP_BREW=0; SKIP_LLM=0; SKIP_PLUGIN=0; SKIP_SERVICES=0; SKIP_RECOVERY=0
WITH_YOMITOKU=0
WITH_TAILSCALE=0
WITHOUT_YOMITOKU=0
WITHOUT_TAILSCALE=0
FORCE_REPO=0
ARG_HOME=""
while [ $# -gt 0 ]; do
    case "$1" in
        --mode)       [ $# -ge 2 ] || { printf '%s\n' '--mode の後に hermes または standalone を指定してください' >&2; exit 2; }
                      RUNTIME_MODE="$2"; RUNTIME_EXPLICIT=1; shift
                      case "$RUNTIME_MODE" in hermes|standalone) ;; *) printf '%s\n' '--mode は hermes または standalone を指定してください' >&2; exit 2 ;; esac ;;
        --with-yomitoku) WITH_YOMITOKU=1 ;;
        --with-tailscale) WITH_TAILSCALE=1 ;;
        --without-yomitoku) WITHOUT_YOMITOKU=1 ;;
        --without-tailscale) WITHOUT_TAILSCALE=1 ;;
        --no-brew)     SKIP_BREW=1 ;;
        --recovery-python) if [ $# -lt 2 ] || [ -z "$2" ]; then printf '%s\n' '--recovery-python の後に Python の絶対パスを指定してください' >&2; exit 2; fi
                      RECOVERY_OPTION="$2"; shift ;;
        --no-llm)      SKIP_LLM=1 ;;
        --no-plugin)   SKIP_PLUGIN=1 ;;
        --no-services) SKIP_SERVICES=1 ;;
        --no-recovery) SKIP_RECOVERY=1 ;;
        --force-repo)  FORCE_REPO=1 ;;
        --preflight|--check-only) MODE=preflight ;;
        --dry-run)     MODE=dry-run ;;
        -h|--help)     usage; exit 0 ;;
        -*) printf '未対応のオプションです: %s\n' "$1" >&2; usage >&2; exit 2 ;;
        *)  if [ -z "$ARG_HOME" ]; then ARG_HOME="$1"
            else printf '余分な引数があります: %s\n' "$1" >&2; exit 2; fi ;;
    esac
    shift
done

say()  { printf '\n=== %s ===\n' "$1"; }
ok()   { printf '  完了: %s\n' "$*"; }
skip() { printf '  省略: %s\n' "$*"; }
warn() { printf '  注意: %s\n' "$*" >&2; }
die()  { printf 'エラー: %s\n' "$*" >&2; exit 1; }
SUMMARY=""
sum()  { SUMMARY="$SUMMARY  $*
"; }

[ "$WITH_YOMITOKU" -eq 0 ] || [ "$WITHOUT_YOMITOKU" -eq 0 ] || { printf '%s\n' '--with-yomitoku と --without-yomitoku は同時に指定できません' >&2; exit 2; }
[ "$WITH_TAILSCALE" -eq 0 ] || [ "$WITHOUT_TAILSCALE" -eq 0 ] || { printf '%s\n' '--with-tailscale と --without-tailscale は同時に指定できません' >&2; exit 2; }

# lexical absolute path without trailing slash; an existing directory is
# cleaned of ./.. via cd (logical — ~/.hermes may itself be a symlink)
abspath() {
    case "$1" in /*) _p="$1" ;; *) _p="$PWD/$1" ;; esac
    if [ -d "$_p" ]; then _p="$(CDPATH='' cd -- "$_p" && pwd)"; fi
    while [ "${#_p}" -gt 1 ] && [ "${_p%/}" != "$_p" ]; do _p="${_p%/}"; done
    printf '%s\n' "$_p"
}
# data/ that holds only a first install's hold (and the update lock) is still a
# fresh install for choosing the runtime; fresh-resume verifies it exactly later.
# A first-install claim record predates data/, so data/ beside it is part of
# the same first install even before the marker exists; the claim lock
# re-validates the record before any write.
_data_is_fresh_hold() {
    [ ! -L "$MCS_ROOT/data" ] || return 1
    _hold_claimed=0
    if [ -f "$MCS_ROOT/.install-claim.json" ] && [ ! -L "$MCS_ROOT/.install-claim.json" ]; then
        _hold_claimed=1
    elif [ ! -f "$MCS_ROOT/data/.provider-bootstrap-fresh.json" ]; then
        return 1
    fi
    for _entry in "$MCS_ROOT/data"/* "$MCS_ROOT/data"/.[!.]* "$MCS_ROOT/data"/..?*; do
        case "${_entry##*/}" in
            update.lock|.provider-bootstrap-fresh.json) ;;
            .provider-bootstrap-fresh.json.tmp) [ "$_hold_claimed" -eq 1 ] || return 1 ;;
            *) [ -e "$_entry" ] || [ -L "$_entry" ] || continue; return 1 ;;
        esac
    done
}
# physical path of an existing file or directory (symlinks resolved)
physpath() {
    if [ -d "$1" ]; then (CDPATH='' cd -- "$1" && pwd -P)
    else
        _d="$(CDPATH='' cd -- "$(dirname -- "$1")" && pwd -P)" || return 1
        printf '%s/%s\n' "$_d" "$(basename -- "$1")"
    fi
}
# physical path a symlink points at (one level, relative targets allowed)
link_target() {
    _t="$(readlink "$1")" || return 1
    case "$_t" in /*) ;; *) _t="$(dirname -- "$1")/$_t" ;; esac
    [ -e "$_t" ] || return 1
    physpath "$_t"
}

# A relative HERMES_HOME names the invocation directory, before an install
# may change into a pinned ~/.mcs link target.
if [ -n "$ARG_HOME" ]; then ARG_HOME="$(abspath "$ARG_HOME")"; fi

REPO="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)"
# Read-only bootstrap modes do not require checkout companions.
INSTALL_RUNTIME_STAGE="$REPO/deployment/install/runtime.sh"
INSTALL_RUNTIME_SHA256="32c1eb46ecbed216c5c87133e5f2fdb621a7fb8a0f52d162dc0ec0f9599c2024"
_install_stage_private_dir=""
# shellcheck disable=SC2317,SC2329  # Invoked by EXIT after the sourced stage exits.
_install_stage_cleanup() {
    if [ -n "$_install_stage_private_dir" ]; then
        rm -rf -- "$_install_stage_private_dir"
    fi
}
if [ "$MODE" = install ]; then
    if [ ! -f "$INSTALL_RUNTIME_STAGE" ] || [ -L "$INSTALL_RUNTIME_STAGE" ]; then
        die "導入処理の補助ファイルがありません。完全な配布版から再実行してください"
    fi
    trap '_install_stage_cleanup' EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    _install_stage_private_dir="$(mktemp -d "${TMPDIR:-/tmp}/mcs-install-runtime.XXXXXXXX")" \
        || die "導入処理を固定する私有フォルダーを作成できません"
    INSTALL_RUNTIME_FIXED="$_install_stage_private_dir/runtime.sh"
    cp "$INSTALL_RUNTIME_STAGE" "$INSTALL_RUNTIME_FIXED" \
        || die "導入処理の補助ファイルを固定できません"
    chmod 400 "$INSTALL_RUNTIME_FIXED" || die "導入処理の私有コピーを保護できません"
    if command -v shasum >/dev/null 2>&1; then
        _stage_hash="$(shasum -a 256 "$INSTALL_RUNTIME_FIXED" | awk '{print $1}')"
    elif command -v sha256sum >/dev/null 2>&1; then
        _stage_hash="$(sha256sum "$INSTALL_RUNTIME_FIXED" | awk '{print $1}')"
    else
        die "導入処理の世代を検証できません。shasum または sha256sum が必要です"
    fi
    [ "$_stage_hash" = "$INSTALL_RUNTIME_SHA256" ] \
        || die "導入処理の世代が一致しません。既存設定を変更せず停止しました"
fi
# END verified installer runtime stage

if [ "${MCS_ROOT+x}" = x ]; then
    [ -n "$MCS_ROOT" ] || die "MCS_ROOT が空です。unset MCS_ROOT を実行してから導入してください（データの保存先は ~/.mcs）"
    case "$MCS_ROOT" in
        \~/*) _mcs_root="$HOME/${MCS_ROOT#\~/}" ;;
        *) _mcs_root="$MCS_ROOT" ;;
    esac
    _mcs_root="$(abspath "$_mcs_root")"
    # Match the runtime's lexical normalization before resolving symlinks.
    _mcs_root="$(awk 'BEGIN {
        n = split(ARGV[1], parts, "/"); top = 0
        for (i = 1; i <= n; i++) {
            if (parts[i] == "" || parts[i] == ".") continue
            if (parts[i] == "..") { if (top > 0) top--; continue }
            stack[++top] = parts[i]
        }
        out = ""; for (i = 1; i <= top; i++) out = out "/" stack[i]
        print (out == "" ? "/" : out)
    }' "$_mcs_root")"
    _mcs_default="$(physpath "$HOME/.mcs")"
    _mcs_root="$(physpath "$_mcs_root" 2>/dev/null)" \
        || die "この MCS_ROOT は導入に使えません。unset MCS_ROOT を実行してください（データの保存先は ~/.mcs）"
    [ "$_mcs_root" = "$_mcs_default" ] \
        || die "この MCS_ROOT は導入に使えません。unset MCS_ROOT を実行してください（データの保存先は ~/.mcs）"
fi
MCS_ROOT="$(abspath "$HOME")/.mcs"
export MCS_ROOT

# Keep this lock through software preparation and the optional setup child.
# macOS lockf and Linux flock operate on the inherited descriptor, so no
# Python installation is needed on a fresh machine.
if [ "$MODE" = install ]; then
    [ "$(id -u)" -ne 0 ] || die "install.sh は root や sudo で実行しないでください。通常のユーザーで再実行してください"
    _lock_uid="$(/usr/bin/id -u)" || die "実行ユーザーを確認できません"
    [ "$_lock_uid" -ne 0 ] || die "install.sh は root や sudo で実行しないでください。通常のユーザーで再実行してください"
    _lock_data="$MCS_ROOT/data"
    _lock_file="$_lock_data/update.lock"
    if [ -n "${MCS_UPDATE_REINSTALL:-}" ]; then
        _install_lock_fd="${MCS_UPDATE_LOCK_FD:-}"
        case "$_install_lock_fd" in ''|*[!0-9]*) die "更新の排他制御を確認できません。更新ツールから再導入してください" ;; esac
    elif [ -n "${MCS_UPDATE_LOCK_FD:-}" ]; then
        die "更新の排他制御が不明です。担当者に確認してください"
    fi
    _directory_info() {
        stat -Lc '%u %a' "$1" 2>/dev/null || stat -Lf '%u %Lp' "$1" 2>/dev/null
    }
    _lock_info() {
        stat -c '%d %i %u %a %h' "$1" 2>/dev/null || stat -f '%d %i %u %Lp %l' "$1" 2>/dev/null
    }
    _held_info() {
        stat -Lc '%d %i %u %a %h' "/dev/fd/$1" 2>/dev/null || stat -f '%d %i %u %Lp %l' <&"$1" 2>/dev/null
    }
    _safe_dir() {
        [ -d "$1" ] || return 1
        _info="$(_directory_info "$1")" || return 1
        IFS=' ' read -r _dir_owner _dir_mode <<EOF
$_info
EOF
        [ "$_info" = "$_dir_owner $_dir_mode" ] && [ "$_dir_owner" = "$_lock_uid" ] || return 1
        case "$_dir_mode" in ''|*[!0-7]*) return 1 ;; esac
        [ $((0$_dir_mode & 022)) -eq 0 ]
    }
    _unsafe_dir() {
        die "$1 の所有者または書き込み権限を確認できません。所有者が本人ではないか、本人以外に書き込みを許可している可能性があります。設定の改変を防ぐため中止しました。所有者と権限を管理者に確認してください。既存設定は保持しています"
    }
    _check_install_dirs() {
        _safe_dir "$HOME" || _unsafe_dir "ホーム"
        if [ -e "$MCS_ROOT" ] || [ -L "$MCS_ROOT" ]; then
            _safe_dir "$MCS_ROOT" || _unsafe_dir "設定フォルダー"
        fi
        if [ -e "$_lock_data" ] || [ -L "$_lock_data" ]; then
            _safe_dir "$_lock_data" || _unsafe_dir "データフォルダー"
        fi
    }
    # Pin a private root symlink before any fresh data or lock is created.
    # Physical cwd prevents a later replacement of the alias from redirecting
    # the installer's writes; keep its identity for later conflict checks.
    _root_alias=""
    _root_alias_info=""
    _root_alias_text=""
    _verify_root_alias() {
        [ -n "$_root_alias" ] || return 0
        [ -L "$_root_alias" ] && [ "$(_lock_info "$_root_alias")" = "$_root_alias_info" ] \
            && [ "$(readlink "$_root_alias")" = "$_root_alias_text" ] \
            && [ "$(_lock_info "$_root_alias/.")" = "$(_lock_info .)" ]
    }
    _safe_dir "$HOME" || _unsafe_dir "ホーム"
    if [ -L "$MCS_ROOT" ]; then
        _root_alias="$MCS_ROOT"
        _root_alias_info="$(_lock_info "$_root_alias")" || _unsafe_dir "設定フォルダー"
        IFS=' ' read -r _alias_dev _alias_ino _alias_owner _alias_mode _alias_links <<EOF
$_root_alias_info
EOF
        [ "$_alias_owner" = "$_lock_uid" ] || _unsafe_dir "設定フォルダー"
        _root_alias_text="$(readlink "$_root_alias")" || _unsafe_dir "設定フォルダー"
        cd -P "$_root_alias" || _unsafe_dir "設定フォルダー"
        _safe_dir . || _unsafe_dir "設定フォルダー"
        _verify_root_alias || die "設定フォルダーのリンクが変更されました。記録を保持してください"
        MCS_ROOT="$(pwd -P)" || _unsafe_dir "設定フォルダー"
        # Only a missing config is created under the target's parent (the same
        # case runtime.sh checks); an existing install keeps its parent as is.
        if [ ! -e "$MCS_ROOT/config.json" ] && [ ! -L "$MCS_ROOT/config.json" ]; then
            _safe_dir "$(dirname -- "$MCS_ROOT")" || _unsafe_dir "設定フォルダーのリンク先の親フォルダー"
        fi
        export MCS_ROOT
    fi
    _lock_data="$MCS_ROOT/data"
    _lock_file="$_lock_data/update.lock"
    _claim_record="$MCS_ROOT/.install-claim.json"
    _install_lock_held=0
    _claim_lock_fd=""
    _fresh_data_info=""
    # The first-install evidence is a single record written outside data/
    # before data/ exists. Because data/ was absent when the record was
    # written, any data/ found alongside the record is part of the same first
    # install — never a legacy install. The record is removed once the marker
    # inside data/ is confirmed; after that the marker itself is the evidence.
    # Checking, publishing and removing the record happen only under the
    # claim lock, so no run acts on a state another run has changed.
    _claim_record_text_for() {
        _ct_root_info="$(_lock_info "$MCS_ROOT")" || die "初回導入の確保記録を確認できません"
        IFS=' ' read -r _ct_dev _ct_ino _ct_uid _ct_mode _ct_links <<EOF
$_ct_root_info
EOF
        if ! { [ "$_ct_root_info" = "$_ct_dev $_ct_ino $_ct_uid $_ct_mode $_ct_links" ]; }; then
            die "初回導入の確保記録を確認できません"
        fi
        for _number in "$_ct_dev" "$_ct_ino" "$_ct_uid" "$_ct_mode" "$_ct_links"; do
            case "$_number" in ''|*[!0-9]*) die "初回導入の確保記録を確認できません" ;; esac
        done
        [ "$_ct_uid" = "$_lock_uid" ] || die "初回導入の確保記録を確認できません"
        _claim_record_text="$(printf '{"version":1,"root":[%s,%s,%s,%s]}' \
            "$_ct_dev" "$_ct_ino" "$_ct_uid" "$((0$_ct_mode))")"
    }
    # A present record is trusted only when it is a regular file owned by this
    # user whose stored root identity still matches the live root. Records are
    # published complete by a rename, so an interrupted run never leaves an
    # empty or partial record; one found anyway (for example after a power
    # loss) is kept and the install stops.
    _validate_claim_record() {
        if [ -L "$_claim_record" ] || [ ! -f "$_claim_record" ]; then
            die "初回導入の確保記録を確認できません。記録を保持して担当者に確認してください"
        fi
        _cr_info="$(_lock_info "$_claim_record")" || die "初回導入の確保記録を確認できません"
        IFS=' ' read -r _cr_dev _cr_ino _cr_uid _cr_mode _cr_links <<EOF
$_cr_info
EOF
        if ! { [ "$_cr_info" = "$_cr_dev $_cr_ino $_cr_uid $_cr_mode $_cr_links" ] \
            && [ "$_cr_uid" = "$_lock_uid" ] && [ "$_cr_mode" = 600 ] && [ "$_cr_links" = 1 ]; }; then
            die "初回導入の確保記録を確認できません。記録を保持して担当者に確認してください"
        fi
        _claim_record_text_for
        if ! printf '%s\n' "$_claim_record_text" | cmp -s - "$_claim_record"; then
            die "初回導入の確保記録を確認できません。記録を保持して担当者に確認してください"
        fi
    }
    # The record outranks any state of data/: it was written while data/ was
    # absent, so a present data/ belongs to the same interrupted first install
    # and can never be a legacy install. Sets _claim_found from the live state.
    _read_claim_state() {
        _claim_found=0
        if [ -e "$_claim_record" ] || [ -L "$_claim_record" ]; then
            if [ -e "$MCS_ROOT/config.json" ] || [ -L "$MCS_ROOT/config.json" ]; then
                die "初回導入の確保記録と設定ファイルが両方あります。記録を保持して担当者に確認してください"
            fi
            _validate_claim_record
            _claim_found=1
        fi
    }
    _fresh_marker_text_for() {
        _fmt_root_info="$(_lock_info "$MCS_ROOT")" || die "初回導入の保存先を確認できません"
        _fmt_data_info="$(_lock_info "$1")" || die "初回導入の保存先を確認できません"
        IFS=' ' read -r _fr_dev _fr_ino _fr_uid _fr_mode _fr_links <<EOF
$_fmt_root_info
EOF
        IFS=' ' read -r _fd_dev _fd_ino _fd_uid _fd_mode _fd_links <<EOF
$_fmt_data_info
EOF
        if ! { [ "$_fmt_root_info" = "$_fr_dev $_fr_ino $_fr_uid $_fr_mode $_fr_links" ] \
            && [ "$_fmt_data_info" = "$_fd_dev $_fd_ino $_fd_uid $_fd_mode $_fd_links" ]; }; then
            die "初回導入の保存先を確認できません"
        fi
        for _number in "$_fr_dev" "$_fr_ino" "$_fr_uid" "$_fr_mode" "$_fr_links" "$_fd_dev" "$_fd_ino" "$_fd_uid" "$_fd_mode" "$_fd_links"; do
            case "$_number" in ''|*[!0-9]*) die "初回導入の保存先を確認できません" ;; esac
        done
        if ! { [ "$_fr_uid" = "$_lock_uid" ] && [ "$_fd_uid" = "$_lock_uid" ] && [ "$_fd_mode" = 700 ]; }; then
            die "初回導入の保存先を確認できません"
        fi
        _fresh_data_info="$_fmt_data_info"
        _fresh_marker_text="$(printf '{"version":1,"root":[%s,%s,%s,%s],"data":[%s,%s,%s,%s],"config":null}' \
            "$_fr_dev" "$_fr_ino" "$_fr_uid" "$((0$_fr_mode))" \
            "$_fd_dev" "$_fd_ino" "$_fd_uid" "$((0$_fd_mode))")"
    }
    # Take an exclusive lock on an open descriptor without waiting.
    _lock_fd_nowait() {
        if command -v lockf >/dev/null 2>&1; then
            # Only EX_TEMPFAIL means the lock is held. A lockf without descriptor
            # support (macOS 13-14, EX_USAGE) falls back to the same flock the
            # reinstall branch takes on the inherited descriptor.
            _lock_status=0
            lockf -s -t 0 "$1" || _lock_status=$?
            case "$_lock_status" in
                0) ;;
                75) die "別の導入または更新が進行中です。完了後に再実行してください" ;;
                *)
                    _flock_py="$(runnable_py "$MCS_ROOT/venv/bin/python3")" \
                        || die "排他制御（lockf）を実行できず（終了コード ${_lock_status}）、代わりに使う Python も起動しません。変更は行っていません。担当者に確認してください"
                    _lock_status=0
                    "$_flock_py" -I -c '
# mcs-installer-flock-fallback
import fcntl, sys
try: fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError: raise SystemExit(75) from None
except (OSError, ValueError, OverflowError): raise SystemExit(1) from None
' "$1" || _lock_status=$?
                    case "$_lock_status" in
                        0) ;;
                        75) die "別の導入または更新が進行中です。完了後に再実行してください" ;;
                        *) die "排他制御を実行できません（lockf と Python の flock のどちらも使えません）。変更は行っていません。担当者に確認してください" ;;
                    esac ;;
            esac
        elif command -v flock >/dev/null 2>&1; then
            flock -n "$1" || die "別の導入または更新が進行中です。完了後に再実行してください"
        else
            die "排他制御を行う lockf または flock が必要です。導入してから再実行してください"
        fi
    }
    # The claim lock is a kernel lock on the settings folder itself: it exists
    # before data/, writes nothing, and the kernel drops it when its holder
    # exits or crashes, so it never goes stale. It is held from the claim
    # decision until the record is consumed and closed before any software
    # preparation or long-lived child starts. Its descriptor avoids the
    # updater's inherited run lock, as the install lock below does. It only
    # excludes concurrent installs on the same folder: the held descriptor is
    # not compared with the path, and the identity the record and marker carry
    # is read from the current path, so a swapped folder is not detected here.
    _claim_lock_take() {
        if [ "${MCS_UPDATE_RUN_LOCK_FD:-}" = 7 ]; then
            exec 6<"$MCS_ROOT" || die "設定フォルダーを開けません"
            _claim_lock_fd=6
        else
            exec 7<"$MCS_ROOT" || die "設定フォルダーを開けません"
            _claim_lock_fd=7
        fi
        _lock_fd_nowait "$_claim_lock_fd"
    }
    _claim_lock_release() {
        case "$_claim_lock_fd" in
            6) exec 6<&- ;;
            7) exec 7<&- ;;
        esac
        _claim_lock_fd=""
    }
    acquire_install_lock() {
    [ "$_install_lock_held" -eq 0 ] || return 0
    _check_install_dirs
    _verify_root_alias || die "設定フォルダーのリンクが変更されました。記録を保持してください"
    if [ ! -e "$MCS_ROOT" ] && [ ! -L "$MCS_ROOT" ]; then
        [ -z "${MCS_UPDATE_REINSTALL:-}" ] || die "更新の設定フォルダーを確認できません"
        mkdir -m 700 "$MCS_ROOT" || die "設定フォルダーを作成できません"
    fi
    _safe_dir "$MCS_ROOT" || _unsafe_dir "設定フォルダー"
    # The updater already holds update.lock with data/ present, which no claim
    # can be published beside, so a reinstall needs no claim lock.
    [ -n "${MCS_UPDATE_REINSTALL:-}" ] || _claim_lock_take
    # The read-only checks judged this install from the state seen when they
    # began. If another run has since published or consumed a record or
    # created data/, stop before any write so the rerun judges afresh.
    _now_claim=0
    if [ -e "$_claim_record" ] || [ -L "$_claim_record" ]; then _now_claim=1; fi
    _now_data=0
    if [ -e "$_lock_data" ] || [ -L "$_lock_data" ]; then _now_data=1; fi
    if [ "$_now_claim" -ne "$_seen_claim" ] || [ "$_now_data" -ne "$_seen_data" ]; then
        die "導入の確認中に別の導入が先に進みました。記録を保持して中止しました。同じコマンドを再実行してください"
    fi
    _read_claim_state
    _claiming="$_claim_found"
    if [ "$_claiming" -eq 0 ] && [ "$_now_data" -eq 0 ]; then
        [ -z "${MCS_UPDATE_REINSTALL:-}" ] || die "更新のデータフォルダーを確認できません"
        if [ "${CONFIG_ABSENT:-0}" -ne 1 ]; then
            mkdir -m 700 "$_lock_data" || die "データフォルダーを作成できません"
        else
            # First install: data/ and the record are absent under the claim
            # lock, so this run alone writes the evidence. It is published
            # complete by a rename in the same folder; a crash before the
            # rename leaves only the private temporary file, which the next
            # claim under the lock replaces.
            if [ -e "$MCS_ROOT/config.json" ] || [ -L "$MCS_ROOT/config.json" ]; then
                die "導入前の確認中に設定が作成されました。設定を保持して中止したため、内容を確認して再実行してください"
            fi
            _claim_record_text_for
            rm -f "$_claim_record.tmp" \
                || die "初回導入の確保記録を保存できません。データを保持してください"
            (set -C; printf '%s\n' "$_claim_record_text" > "$_claim_record.tmp") \
                || die "初回導入の確保記録を保存できません。データを保持してください"
            mv -f "$_claim_record.tmp" "$_claim_record" \
                || die "初回導入の確保記録を保存できません。データを保持してください"
            _claiming=1
        fi
    fi
    if [ "$_claiming" -eq 1 ]; then
        # The record proves data/ was absent when the first install started,
        # so a present data/ is part of the same install and is never merged
        # into or treated as legacy. Creating it here is idempotent.
        if [ ! -e "$_lock_data" ] && [ ! -L "$_lock_data" ]; then
            mkdir -m 700 "$_lock_data" || die "データフォルダーを作成できません"
        fi
        _safe_dir "$_lock_data" || _unsafe_dir "データフォルダー"
    else
        _safe_dir "$_lock_data" || _unsafe_dir "データフォルダー"
    fi
    if [ -n "${MCS_UPDATE_REINSTALL:-}" ]; then
        _lock_py="$(runnable_py "$MCS_ROOT/venv/bin/python3")" \
            || die "更新の排他制御を確認する Python を実行できません（venv の Python と python3 のどちらも起動しません）"
        "$_lock_py" -I -c '
# mcs-installer-inherited-lock
import fcntl, os, stat, sys
try:
    fd = int(sys.argv[1]); path = sys.argv[2]
    if fd < 3: raise ValueError
    probe = os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        held, actual = os.fstat(fd), os.fstat(probe)
        if (not stat.S_ISREG(held.st_mode) or held.st_uid != os.getuid() or held.st_nlink != 1
                or stat.S_IMODE(held.st_mode) != 0o600
                or (held.st_dev, held.st_ino) != (actual.st_dev, actual.st_ino)):
            raise ValueError
        try: fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError: pass
        else: raise ValueError
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = os.stat(path, follow_symlinks=False)
        if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino): raise ValueError
    finally: os.close(probe)
except (OSError, ValueError, OverflowError): raise SystemExit(1) from None
' "$_install_lock_fd" "$_lock_file" || die "更新の排他制御を確認できません。記録を保持して担当者に確認してください"
    else
        if [ -e "$_lock_file" ] || [ -L "$_lock_file" ]; then
            if [ ! -f "$_lock_file" ] || [ -L "$_lock_file" ]; then
                die "排他制御ファイルを確認できません"
            fi
        fi
        if [ "${MCS_UPDATE_RUN_LOCK_FD:-}" = 9 ]; then
            exec 8>>"$_lock_file" || die "排他制御ファイルを開けません"
            _install_lock_fd=8
        else
            exec 9>>"$_lock_file" || die "排他制御ファイルを開けません"
            _install_lock_fd=9
        fi
        _lock_stat="$(_lock_info "$_lock_file")" || die "排他制御ファイルを確認できません"
        _fd_stat="$(_held_info "$_install_lock_fd")" || die "排他制御ファイルを確認できません"
        [ "$_lock_stat" = "$_fd_stat" ] || die "排他制御ファイルが変更されました。担当者に確認してください"
        IFS=' ' read -r _lock_dev _lock_inode _lock_owner _lock_mode _lock_links <<EOF
$_lock_stat
EOF
        if ! { [ "$_lock_stat" = "$_lock_dev $_lock_inode $_lock_owner $_lock_mode $_lock_links" ] \
            && [ "$_lock_owner" = "$_lock_uid" ] && [ "$_lock_mode" = 600 ] && [ "$_lock_links" = 1 ]; }; then
            die "排他制御ファイルの所有者または権限を確認できません"
        fi
        _lock_fd_nowait "$_install_lock_fd"
        [ "$(_lock_info "$_lock_file")" = "$(_held_info "$_install_lock_fd")" ] \
            || die "排他制御ファイルが変更されました。担当者に確認してください"
    fi
    # Writers that take only update.lock (the updater) are not excluded by the
    # claim lock, so the record is read once more under update.lock; when the
    # live state disagrees, stop before any write so the rerun judges afresh.
    _read_claim_state
    [ "$_claim_found" -eq "$_claiming" ] \
        || die "導入の確認中に別の導入が先に進みました。記録を保持して中止しました。同じコマンドを再実行してください"
    if [ "$_claiming" -eq 1 ]; then
        _fresh_marker_text_for "$_lock_data"
        # A crashed earlier attempt can leave its tmp behind; it stays inside
        # the private data directory and is replaced atomically.
        rm -f "$_lock_data/.provider-bootstrap-fresh.json.tmp" \
            || die "初回導入の記録を保存できません。データを保持してください"
        (set -C; printf '%s\n' "$_fresh_marker_text" > "$_lock_data/.provider-bootstrap-fresh.json.tmp") \
            || die "初回導入の記録を保存できません。データを保持してください"
        mv -f "$_lock_data/.provider-bootstrap-fresh.json.tmp" "$_lock_data/.provider-bootstrap-fresh.json" \
            || die "初回導入の記録を保存できません。データを保持してください"
        # APFS counts entries in a directory's link count, so the identity
        # comparison token is captured only after every claim file exists.
        # The marker itself anchors only dev/inode/uid/mode and stays valid.
        _fresh_data_info="$(_lock_info "$_lock_data")" || die "初回導入の保存先を確認できません"
        # The marker inside data/ is now the evidence of the interrupted first
        # install; the pre-acquisition record has exactly this one deletion point.
        rm -f "$_claim_record" \
            || die "初回導入の確保記録を削除できません。記録を保持して担当者に確認してください"
        _fresh_claimed=1
    fi
    [ -z "$_claim_lock_fd" ] || _claim_lock_release
    _verify_root_alias || die "設定フォルダーのリンクが変更されました。記録を保持してください"
    MCS_INSTALL_UPDATE_LOCK_FD="$_install_lock_fd"
    export MCS_INSTALL_UPDATE_LOCK_FD
    _install_lock_held=1
    }
    # The view the read-only checks start from; acquire_install_lock writes
    # only while the live claim record and data/ still match it.
    _seen_claim=0
    if [ -e "$_claim_record" ] || [ -L "$_claim_record" ]; then _seen_claim=1; fi
    _seen_data=0
    if [ -e "$_lock_data" ] || [ -L "$_lock_data" ]; then _seen_data=1; fi
    _check_install_dirs
    # Check interrupted provider migrations before creating or opening a lock.
    if [ -e "$_lock_data/.provider-settings-pending.json" ] || [ -L "$_lock_data/.provider-settings-pending.json" ] \
        || [ -e "$_lock_data/.provider-settings-authority.json" ] || [ -L "$_lock_data/.provider-settings-authority.json" ] \
        || [ -e "$_lock_data/provider_settings" ] || [ -L "$_lock_data/provider_settings" ]; then
        _provider_py="$(runnable_py "$MCS_ROOT/venv/bin/python3")" \
            || die "提供元設定の確認に使う Python を実行できません（venv の Python と python3 のどちらも起動しません）。変更は行っていません"
        "$_provider_py" -B "$REPO/mcs/ops/install_options.py" provider-check "$MCS_ROOT/config.json" "$_lock_data/install_options.json" - \
            || die "提供元設定を確認できないため変更せず中止しました"
    fi
    # Existing installs and updater children must respect the held lock before
    # reading settings. A fresh install creates its lock only after the guards.
    if [ -e "$_lock_file" ] || [ -L "$_lock_file" ] || [ -n "${MCS_UPDATE_REINSTALL:-}" ]; then
        acquire_install_lock
    fi
fi
if [ "$RUNTIME_EXPLICIT" -eq 0 ] && [ -n "$ARG_HOME" ]; then RUNTIME_MODE=hermes; fi
CONFIG_ABSENT=0
CONFIG_EMPTY=0
CONFIG_CONFIGURED=0
RESUME_UNCONFIGURED=0
CONFIG_BASE=""
if [ -e "$MCS_ROOT/config.json" ] || [ -L "$MCS_ROOT/config.json" ]; then
    MODE_PY="$(runnable_py "$MCS_ROOT/venv/bin/python3")" \
        || die "既存設定の接続方法を確認する Python を実行できません（venv の Python と python3 のどちらも起動しません）。Python を導入または修復して再実行してください"
    read_install_config() {
    "$MODE_PY" - "$MCS_ROOT/config.json" "$RUNTIME_EXPLICIT" "$RUNTIME_MODE" <<'PYMODE'
import json
import hashlib
import math
import os
import stat
import sys
# Keep in sync with mcs_util.CONFIG_MAX_BYTES; this runs before the MCS venv exists.
config_max_bytes = 1024 * 1024
# Match mcs_util.strict_json before the runtime and flat imports are available.
def pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError
        result[key] = value
    return result

def constant(_):
    raise ValueError

def number(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError
    return result

try:
    fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > config_max_bytes:
            raise ValueError
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(config_max_bytes + 1)
        if len(raw) > config_max_bytes:
            raise ValueError
        cfg = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs,
                         parse_constant=constant, parse_float=number)
        ident = lambda s: (s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        if ident(info) != ident(os.fstat(fd)) or ident(info) != ident(os.stat(sys.argv[1], follow_symlinks=False)):
            raise ValueError
    finally:
        os.close(fd)
    if not isinstance(cfg, dict):
        raise ValueError
    mode = sys.argv[3] if sys.argv[2] == "1" else cfg.get("runtime_mode", "hermes")
    if mode not in ("hermes", "standalone"):
        raise ValueError
    token = ":".join(str(n) for n in ident(info)) + ":" + hashlib.sha256(raw).hexdigest()
    configured = all(isinstance(cfg.get(k), str) and bool(cfg[k].strip())
                     for k in ("mcs_login_id", "notify_target"))
    state = "empty" if not cfg else ("configured" if configured else "existing")
    print(mode + ":" + state + ":" + token)
except (OSError, ValueError, AttributeError, TypeError, RecursionError):
    raise SystemExit(1) from None
PYMODE
    }
    MODE_STATUS="$(read_install_config)" || die "config.json を読み取れないため接続方法を決定できません。設定ファイルを修復してください（--mode は読み取れる設定の接続方法だけを上書きします）"
    RUNTIME_MODE="${MODE_STATUS%%:*}"
    MODE_DETAIL="${MODE_STATUS#*:}"
    CONFIG_BASE="${MODE_DETAIL#*:}"
    case "${MODE_DETAIL%%:*}" in
        empty) CONFIG_EMPTY=1 ;;
        configured) CONFIG_CONFIGURED=1 ;;
    esac
    case "$RUNTIME_MODE" in hermes|standalone) ;; *) die "接続方法を読み取れません。--mode hermes または --mode standalone を指定してください" ;; esac
else
    CONFIG_ABSENT=1
    if [ "$RUNTIME_EXPLICIT" -eq 0 ] && { [ -e "$MCS_ROOT/data" ] || [ -L "$MCS_ROOT/data" ]; } \
            && ! _data_is_fresh_hold; then
        RUNTIME_MODE=hermes
    fi
fi
# Only a checked bootstrap authority can authorize a later initial choice.
_bootstrap_runtime_token=""
if [ "$MODE" = install ] && [ "$CONFIG_ABSENT" -eq 0 ] \
        && { [ -e "$MCS_ROOT/data/.provider-settings-authority.json" ] || [ -L "$MCS_ROOT/data/.provider-settings-authority.json" ]; }; then
    _bootstrap_inspect=$("$MODE_PY" -B "$REPO/mcs/ops/install_options.py" bootstrap-runtime-inspect \
        "$MCS_ROOT/config.json" "$MCS_ROOT/data/install_options.json" "$CONFIG_BASE") \
        || die "初回設定を確認できません。設定と記録を保持してください"
    case "$_bootstrap_inspect" in
        none) ;;
        bootstrap:*) _bootstrap_runtime_token="$_bootstrap_inspect" ;;
        *) die "初回設定を確認できません。設定と記録を保持してください" ;;
    esac
fi
# Only a fresh install without saved authority may acquire a new default.
if [ "$RUNTIME_EXPLICIT" -eq 0 ] && { { [ "$CONFIG_ABSENT" -eq 1 ] \
        && { { [ ! -e "$MCS_ROOT/data" ] && [ ! -L "$MCS_ROOT/data" ]; } || _data_is_fresh_hold; }; } || { [ "$CONFIG_EMPTY" -eq 1 ] \
        && [ ! -e "$MCS_ROOT/data/.provider-settings-authority.json" ] \
        && [ ! -L "$MCS_ROOT/data/.provider-settings-authority.json" ] \
        && [ ! -e "$MCS_ROOT/data/install_options.json" ] \
        && [ ! -L "$MCS_ROOT/data/install_options.json" ]; }; }; then
    if [ -z "$ARG_HOME" ]; then
        RUNTIME_MODE=standalone
        RUNTIME_EXPLICIT=1
        [ "$CONFIG_ABSENT" -eq 1 ] || RESUME_UNCONFIGURED=1
    fi
    _choose_runtime=1
else
    _choose_runtime=0
fi
if [ "$MODE" = install ] && [ -t 0 ] && [ -t 1 ] && [ -z "$ARG_HOME" ] \
        && { [ "$_choose_runtime" -eq 1 ] || { [ "$RUNTIME_EXPLICIT" -eq 0 ] && [ -n "$_bootstrap_runtime_token" ]; }; }; then
    printf '%s\n' "MCS の導入を始めます。番号を入力して Enter キーで進みます。" \
        "Slack / Discord との連携方式を選んでください。" \
        "  1) わからないので推奨を使う — MCS 単独で使う（Hermes Agent を導入しない）" \
        "  2) Hermes Agent と連携する" \
        "LINE WORKS を使う場合も、通知先は後の初期設定で選べます。"
    choose '選択 [1・推奨 / 2 / 0・中止]: '
    case "$_answer" in
        1) RUNTIME_MODE=standalone ;;
        2) RUNTIME_MODE=hermes ;;
    esac
    RUNTIME_EXPLICIT=1
    [ "$CONFIG_ABSENT" -eq 1 ] || RESUME_UNCONFIGURED=1
fi
DEFAULT_HERMES_HOME="$(abspath "$HOME")/.hermes"
ENV_HERMES_HOME="${HERMES_HOME:-}"
if [ -n "$ARG_HOME" ]; then HERMES_HOME="$(abspath "$ARG_HOME")"
else HERMES_HOME="$DEFAULT_HERMES_HOME"; fi
if [ -n "$ENV_HERMES_HOME" ] \
        && [ "$(abspath "$ENV_HERMES_HOME")" != "$HERMES_HOME" ]; then
    warn "環境変数 HERMES_HOME=$ENV_HERMES_HOME は使用しません。導入先は $HERMES_HOME です（別の保存先は引数で指定してください）"
fi
# every hermes command below must act on the home being installed
export HERMES_HOME
RUNTIME_HOME="$HERMES_HOME"
if [ "$RUNTIME_MODE" = standalone ]; then
    [ -z "$ARG_HOME" ] || die "MCS 単独接続では HERMES_HOME を指定できません。保存先の引数を外してください"
    RUNTIME_HOME="$MCS_ROOT"
    SKIP_PLUGIN=1
fi

HERMES_DIR="$HERMES_HOME/hermes-agent"
HERMES_REPO="https://github.com/yusuketakuma/hermes-agent.git"
# Pinned: MCS companion based on upstream v0.22.2.
# Native context/attestation and async pre-dispatch contracts remain required.
HERMES_PIN="2c08ca7ade8f867d07e4bff6581be54405b0c9d0"
# Pins validated by earlier MCS releases; only these move to
# HERMES_PIN, and only during an updater-proven runtime migration.
HERMES_PREVIOUS_PINS="b7758d8555931846f4b8f798d4ea9715f65077ca f36c1da0016ce14c9c531cb9514ab4b0b667240d 6f35b1ed84536f7e7fd2f605f7779dd051cce05f fd50a275e2616118c48fe07e7e1c878782b15ccd 1e8fbfe6b41399a46e232f6cde5618cfdfa2729a 16390dc80d248b7b49554c0cde52caf22e1fc3d8"
CLONE_MARK="$HERMES_HOME/.hermes-agent.install-in-progress"
VENV="$HERMES_DIR/venv"
if [ "$RUNTIME_MODE" = standalone ]; then VENV="$RUNTIME_HOME/venv"; fi
VENV_PY="$VENV/bin/python"
if [ "$RUNTIME_MODE" = standalone ]; then VENV_PY="$VENV/bin/python3"; fi
VENV_HERMES="$VENV/bin/hermes"
PIP_MARK="$VENV/.mcs-pip-incomplete"
VENV_INSTALL_MARK="$HERMES_HOME/.hermes-agent.venv-install-in-progress"
HERMES_BIN_DIR="$HOME/.local/bin"
SHIM="$HERMES_BIN_DIR/hermes"
MCS_SHIM="$HERMES_BIN_DIR/mcs"
PLUGIN_LINK="$HERMES_HOME/plugins/mcs-discord-commands"
LLM_MODELS_URL="http://127.0.0.1:8080/v1/models"
MODEL_DIR="$RUNTIME_HOME/models"
# The local model floor is Qwen3.5-9B. Larger unified-memory Macs use
# newer or larger Qwen weights, but every profile stays pinned to a fixed
# Hugging Face revision and LFS sha256: a floating main could swap the
# bytes that read PHI bodies. MODEL_SPECS lines are
# filename|pinned-url|sha256|bytes; split GGUFs keep one line per shard.
# Echo the profile key for a first-file basename, without checking any file.
profile_key_for_first_file() {
    case "$1" in
        Qwen3.5-397B-A17B-Q4_K_M-00001-of-00006.gguf) printf '%s\n' qwen3.5-397b-a17b ;;
        Qwen3.5-122B-A10B-Q4_K_M-00001-of-00003.gguf) printf '%s\n' qwen3.5-122b-a10b ;;
        Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf) printf '%s\n' qwen4-35b-a3b-q8kxl ;;
        Qwen4-35B-A3B-UD-Q6_K-00001-of-00002.gguf) printf '%s\n' qwen4-35b-a3b-q6k ;;
        Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf) printf '%s\n' qwen4-35b-a3b-q4kxl ;;
        Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf) printf '%s\n' qwen4-35b-a3b-iq4xs ;;
        Qwen4-35B-A3B-UD-IQ3_XXS-00001-of-00002.gguf) printf '%s\n' qwen4-35b-a3b-iq3xxs ;;
        Qwen3.6-35B-A3B-UD-Q4_K_M.gguf) printf '%s\n' qwen3.6-35b-a3b ;;
        Qwen3.8-27B-UD-Q4_K_M.gguf) printf '%s\n' qwen3.8-27b ;;
        Qwen3.5-9B-Q4_K_M.gguf) printf '%s\n' qwen3.5-9b ;;
    esac
    return 0
}
# Echo the profile key when every file of the set named by its first
# file exists; nothing otherwise. Split models count only when all shards are present.
complete_model_set_for() {
    _cmsf_key="$(profile_key_for_first_file "$1")"
    [ -n "$_cmsf_key" ] || return 0
    case "$_cmsf_key" in
        qwen3.5-397b-a17b)
            [ -f "$MODEL_DIR/$1" ] \
                && [ -f "$MODEL_DIR/Qwen3.5-397B-A17B-Q4_K_M-00002-of-00006.gguf" ] \
                && [ -f "$MODEL_DIR/Qwen3.5-397B-A17B-Q4_K_M-00003-of-00006.gguf" ] \
                && [ -f "$MODEL_DIR/Qwen3.5-397B-A17B-Q4_K_M-00004-of-00006.gguf" ] \
                && [ -f "$MODEL_DIR/Qwen3.5-397B-A17B-Q4_K_M-00005-of-00006.gguf" ] \
                && [ -f "$MODEL_DIR/Qwen3.5-397B-A17B-Q4_K_M-00006-of-00006.gguf" ] \
                || return 0 ;;
        qwen3.5-122b-a10b)
            [ -f "$MODEL_DIR/$1" ] \
                && [ -f "$MODEL_DIR/Qwen3.5-122B-A10B-Q4_K_M-00002-of-00003.gguf" ] \
                && [ -f "$MODEL_DIR/Qwen3.5-122B-A10B-Q4_K_M-00003-of-00003.gguf" ] \
                || return 0 ;;
        qwen4-35b-a3b-*)
            _cmsf_second="$(printf '%s' "$1" | sed 's/00001-of-00002/00002-of-00002/')"
            [ -f "$MODEL_DIR/$1" ] && [ -f "$MODEL_DIR/$_cmsf_second" ] || return 0 ;;
        *)
            [ -f "$MODEL_DIR/$1" ] || return 0 ;;
    esac
    printf '%s\n' "$_cmsf_key"
}
select_model_profile() {
    _smp_request="$(printf '%s' "${MCS_LOCAL_MODEL:-auto}" | tr '[:upper:]' '[:lower:]')"
    if [ "$_smp_request" = auto ]; then
        # An install already carrying a supported Qwen GGUF keeps it. The model
        # the existing launch agent names wins over a larger cached file set,
        # even while its shards are still incomplete: the download logic resumes
        # them. Without an active agent the largest complete set is kept.
        # The hardware ladder below only chooses the first model for a machine.
        _smp_pick=""
        _smp_active="$(sed -n 's|.*<string>-m</string><string>\([^<]*\)</string>.*|\1|p' "$LLAMA_PLIST" 2>/dev/null | awk 'NR == 1' | sed -e 's|&quot;|"|g' -e 's|&apos;|'"'"'|g' -e 's|&lt;|<|g' -e 's|&gt;|>|g' -e 's|&amp;|\&|g')"
        # Only a model inside this mode's MODEL_DIR counts: after a mode switch
        # the old agent still names the previous home, whose bytes are elsewhere.
        if [ -n "$_smp_active" ] && [ "${_smp_active%/*}" = "$MODEL_DIR" ]; then
            _smp_pick="$(profile_key_for_first_file "${_smp_active##*/}")"
        fi
        if [ -z "$_smp_pick" ]; then
            for _smp_first in \
                    Qwen3.5-397B-A17B-Q4_K_M-00001-of-00006.gguf \
                    Qwen3.5-122B-A10B-Q4_K_M-00001-of-00003.gguf \
                    Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf \
                    Qwen4-35B-A3B-UD-Q6_K-00001-of-00002.gguf \
                    Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf \
                    Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf \
                    Qwen4-35B-A3B-UD-IQ3_XXS-00001-of-00002.gguf \
                    Qwen3.6-35B-A3B-UD-Q4_K_M.gguf \
                    Qwen3.8-27B-UD-Q4_K_M.gguf \
                    Qwen3.5-9B-Q4_K_M.gguf; do
                _smp_pick="$(complete_model_set_for "$_smp_first")"
                [ -n "$_smp_pick" ] && break
            done
        fi
        if [ -n "$_smp_pick" ]; then
            _smp_request="$_smp_pick"
        fi
    fi
    if [ "$_smp_request" = auto ]; then
        _smp_mem_bytes="$(sysctl -n hw.memsize 2>/dev/null || printf '0')"
        case "$_smp_mem_bytes" in ''|*[!0-9]*) _smp_mem_bytes=0 ;; esac
        _smp_mem_gib=$((_smp_mem_bytes / 1024 / 1024 / 1024))
        _smp_chip="$(sysctl -n machdep.cpu.brand_string 2>/dev/null || :)"
        _smp_request=qwen3.5-9b
        # Qwen4's engram is read from SSD. The Qwen4 quant steps use the
        # model-memory headroom for distribution fidelity; the 122B/397B
        # tiers begin only with enough headroom for their 4-bit weights.
        if [ "$_smp_mem_gib" -ge 512 ]; then
            case "$_smp_chip" in
                *Ultra*) _smp_request=qwen3.5-397b-a17b ;;
                *Max*) _smp_request=qwen3.5-122b-a10b ;;
                *) _smp_request=qwen4-35b-a3b-q8kxl ;;
            esac
        elif [ "$_smp_mem_gib" -ge 128 ]; then
            case "$_smp_chip" in
                *Max*|*Ultra*) _smp_request=qwen3.5-122b-a10b ;;
                *) _smp_request=qwen4-35b-a3b-q8kxl ;;
            esac
        elif [ "$_smp_mem_gib" -ge 64 ]; then
            _smp_request=qwen4-35b-a3b-q8kxl
        elif [ "$_smp_mem_gib" -ge 48 ]; then
            _smp_request=qwen4-35b-a3b-q6k
        elif [ "$_smp_mem_gib" -ge 36 ]; then
            _smp_request=qwen4-35b-a3b-q4kxl
        elif [ "$_smp_mem_gib" -ge 32 ]; then
            _smp_request=qwen4-35b-a3b-iq4xs
        elif [ "$_smp_mem_gib" -ge 24 ]; then
            _smp_request=qwen4-35b-a3b-iq3xxs
        fi
    fi
    MODEL_PROFILE=""
    case "$_smp_request" in
        qwen3.5-9b|9b)
            MODEL_PROFILE=qwen3.5-9b
            MODEL_NAME="Qwen3.5-9B"
            MODEL_SIZE_TEXT="約 5.7 GB"
            MODEL_SPECS='Qwen3.5-9B-Q4_K_M.gguf|https://huggingface.co/unsloth/Qwen3.5-9B-GGUF/resolve/3885219b6810b007914f3a7950a8d1b469d598a5/Qwen3.5-9B-Q4_K_M.gguf|03b74727a860a56338e042c4420bb3f04b2fec5734175f4cb9fa853daf52b7e8|5680522464'
            ;;
        qwen3.8-27b|27b)
            MODEL_PROFILE=qwen3.8-27b
            MODEL_NAME="Qwen3.8-27B"
            MODEL_SIZE_TEXT="約 16.6 GB"
            MODEL_SPECS='Qwen3.8-27B-UD-Q4_K_M.gguf|https://huggingface.co/unsloth/Qwen3.8-27B-GGUF/resolve/4af51b3542f775b0a8e4b310bfb3f17e01c306c9/Qwen3.8-27B-UD-Q4_K_M.gguf|1bce504dfecd84153666928a41d8a66706f0158d3a317bc5196b72819d7dc529|16564259744'
            ;;
        qwen3.6-35b-a3b|35b-a3b)
            MODEL_PROFILE=qwen3.6-35b-a3b
            MODEL_NAME="Qwen3.6-35B-A3B"
            MODEL_SIZE_TEXT="約 22.1 GB"
            MODEL_SPECS='Qwen3.6-35B-A3B-UD-Q4_K_M.gguf|https://huggingface.co/unsloth/Qwen3.6-35B-A3B-GGUF/resolve/a483e9e6cbd595906af30beda3187c2663a1118c/Qwen3.6-35B-A3B-UD-Q4_K_M.gguf|ac0e2c1189e055faa36eff361580e79c5bd6f8e76bffb4ce547f167d53e31a61|22134528992'
            ;;
        qwen4-35b-a3b-iq3xxs)
            MODEL_PROFILE=qwen4-35b-a3b-iq3xxs
            MODEL_NAME="Qwen4-35B-A3B-UD-IQ3_XXS"
            MODEL_SIZE_TEXT="約 28.7 GB"
            MODEL_SPECS='Qwen4-35B-A3B-UD-IQ3_XXS-00001-of-00002.gguf|https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/85a51187d937d87d799be9a10fa30732ee31432c/UD-IQ3_XXS/Qwen4-35B-A3B-UD-IQ3_XXS-00001-of-00002.gguf|5dd9d1b30830d9573649aa1d2d2e5a6533e2f6c8eba27bd6e042c6a2adb50ecb|17214963808
Qwen4-35B-A3B-UD-IQ3_XXS-00002-of-00002.gguf|https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/85a51187d937d87d799be9a10fa30732ee31432c/UD-IQ3_XXS/Qwen4-35B-A3B-UD-IQ3_XXS-00002-of-00002.gguf|419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4|11520258240'
            ;;
        qwen4-35b-a3b-iq4xs|qwen4-35b-a3b|qwen4)
            MODEL_PROFILE=qwen4-35b-a3b-iq4xs
            MODEL_NAME="Qwen4-35B-A3B-UD-IQ4_XS"
            MODEL_SIZE_TEXT="約 32.0 GB"
            MODEL_SPECS='Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf|https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/85a51187d937d87d799be9a10fa30732ee31432c/UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf|513d029c8c267ee07c9d6742dd9958629bb73d4046604524ce3a6734b813120c|20516282464
Qwen4-35B-A3B-UD-IQ4_XS-00002-of-00002.gguf|https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/85a51187d937d87d799be9a10fa30732ee31432c/UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00002-of-00002.gguf|419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4|11520258240'
            ;;
        qwen4-35b-a3b-q4kxl)
            MODEL_PROFILE=qwen4-35b-a3b-q4kxl
            MODEL_NAME="Qwen4-35B-A3B-UD-Q4_K_XL"
            MODEL_SIZE_TEXT="約 36.2 GB"
            MODEL_SPECS='Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf|https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/85a51187d937d87d799be9a10fa30732ee31432c/UD-Q4_K_XL/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf|c70ce391c1a6bb464837e52c5c5648292cb48b7ab38fb01b2238ed0676b97cb8|24719106144
Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf|https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/85a51187d937d87d799be9a10fa30732ee31432c/UD-Q4_K_XL/Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf|419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4|11520258240'
            ;;
        qwen4-35b-a3b-q6k)
            MODEL_PROFILE=qwen4-35b-a3b-q6k
            MODEL_NAME="Qwen4-35B-A3B-UD-Q6_K"
            MODEL_SIZE_TEXT="約 50.9 GB"
            MODEL_SPECS='Qwen4-35B-A3B-UD-Q6_K-00001-of-00002.gguf|https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/85a51187d937d87d799be9a10fa30732ee31432c/UD-Q6_K/Qwen4-35B-A3B-UD-Q6_K-00001-of-00002.gguf|51a62faf719e54096d462a20aa7cb8061213bc5a875c6ba59697461ad3cf52f4|29186981984
Qwen4-35B-A3B-UD-Q6_K-00002-of-00002.gguf|https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/85a51187d937d87d799be9a10fa30732ee31432c/UD-Q6_K/Qwen4-35B-A3B-UD-Q6_K-00002-of-00002.gguf|537fac733dd303202d4d13e517fd27eb0726b4e6452a45ae6540fa5db067ba0e|21760487616'
            ;;
        qwen4-35b-a3b-q8kxl)
            MODEL_PROFILE=qwen4-35b-a3b-q8kxl
            MODEL_NAME="Qwen4-35B-A3B-UD-Q8_K_XL"
            MODEL_SIZE_TEXT="約 62.3 GB"
            MODEL_SPECS='Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf|https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/85a51187d937d87d799be9a10fa30732ee31432c/UD-Q8_K_XL/Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf|fd55f4db710a8b485d1cbc9fdf251e3e66291c23b97c7215cd97f327687fa9c7|40530169952
Qwen4-35B-A3B-UD-Q8_K_XL-00002-of-00002.gguf|https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/85a51187d937d87d799be9a10fa30732ee31432c/UD-Q8_K_XL/Qwen4-35B-A3B-UD-Q8_K_XL-00002-of-00002.gguf|537fac733dd303202d4d13e517fd27eb0726b4e6452a45ae6540fa5db067ba0e|21760487616'
            ;;
        qwen3.5-122b-a10b|122b-a10b)
            MODEL_PROFILE=qwen3.5-122b-a10b
            MODEL_NAME="Qwen3.5-122B-A10B"
            MODEL_SIZE_TEXT="約 76.5 GB"
            MODEL_SPECS='Qwen3.5-122B-A10B-Q4_K_M-00001-of-00003.gguf|https://huggingface.co/unsloth/Qwen3.5-122B-A10B-GGUF/resolve/51eab4d59d53f573fb9206cb3ce613f1d0aa392b/Q4_K_M/Qwen3.5-122B-A10B-Q4_K_M-00001-of-00003.gguf|467c9bd92ea518539cf75bf5a5fbfbd35e9a0b40d766ccaa67bf120e12041df3|10943552
Qwen3.5-122B-A10B-Q4_K_M-00002-of-00003.gguf|https://huggingface.co/unsloth/Qwen3.5-122B-A10B-GGUF/resolve/51eab4d59d53f573fb9206cb3ce613f1d0aa392b/Q4_K_M/Qwen3.5-122B-A10B-Q4_K_M-00002-of-00003.gguf|90db14846413aebdac365b57206441437cac5f7e5037d94b325f0167f902e6e7|49968146912
Qwen3.5-122B-A10B-Q4_K_M-00003-of-00003.gguf|https://huggingface.co/unsloth/Qwen3.5-122B-A10B-GGUF/resolve/51eab4d59d53f573fb9206cb3ce613f1d0aa392b/Q4_K_M/Qwen3.5-122B-A10B-Q4_K_M-00003-of-00003.gguf|e3c24b8ebec070bb4f69ea0aca25a16531da7440cd515529953e046882901f97|26557874144'
            ;;
        qwen3.5-397b-a17b|397b-a17b)
            MODEL_PROFILE=qwen3.5-397b-a17b
            MODEL_NAME="Qwen3.5-397B-A17B"
            MODEL_SIZE_TEXT="約 244.1 GB"
            MODEL_SPECS='Qwen3.5-397B-A17B-Q4_K_M-00001-of-00006.gguf|https://huggingface.co/unsloth/Qwen3.5-397B-A17B-GGUF/resolve/da33c16fa4440f831149fcf53b98a22bc07785e5/Q4_K_M/Qwen3.5-397B-A17B-Q4_K_M-00001-of-00006.gguf|63c290c9be83e1b4dd41833d81bd933afd535d65657579b9f92f5c3f76e0218d|10943552
Qwen3.5-397B-A17B-Q4_K_M-00002-of-00006.gguf|https://huggingface.co/unsloth/Qwen3.5-397B-A17B-GGUF/resolve/da33c16fa4440f831149fcf53b98a22bc07785e5/Q4_K_M/Qwen3.5-397B-A17B-Q4_K_M-00002-of-00006.gguf|dc94995a3605f3130700e96df51ee56cf93bd9340fe891918403450556453ed7|49136153056
Qwen3.5-397B-A17B-Q4_K_M-00003-of-00006.gguf|https://huggingface.co/unsloth/Qwen3.5-397B-A17B-GGUF/resolve/da33c16fa4440f831149fcf53b98a22bc07785e5/Q4_K_M/Qwen3.5-397B-A17B-Q4_K_M-00003-of-00006.gguf|2952dadb60137f413d5f70f6ca3c06007e24198e712c882a094432f58f76c230|49735103552
Qwen3.5-397B-A17B-Q4_K_M-00004-of-00006.gguf|https://huggingface.co/unsloth/Qwen3.5-397B-A17B-GGUF/resolve/da33c16fa4440f831149fcf53b98a22bc07785e5/Q4_K_M/Qwen3.5-397B-A17B-Q4_K_M-00004-of-00006.gguf|c7b99959e8fb78c8cfc9b71f3da07a2b4a6d39bf377dfa226f0a7b730c8cf3ba|49914377024
Qwen3.5-397B-A17B-Q4_K_M-00005-of-00006.gguf|https://huggingface.co/unsloth/Qwen3.5-397B-A17B-GGUF/resolve/da33c16fa4440f831149fcf53b98a22bc07785e5/Q4_K_M/Qwen3.5-397B-A17B-Q4_K_M-00005-of-00006.gguf|eeea4540f7289ab3baad2b3f2b4b6798e70a1802b9b4b269799a1f04d75b0af0|49654346688
Qwen3.5-397B-A17B-Q4_K_M-00006-of-00006.gguf|https://huggingface.co/unsloth/Qwen3.5-397B-A17B-GGUF/resolve/da33c16fa4440f831149fcf53b98a22bc07785e5/Q4_K_M/Qwen3.5-397B-A17B-Q4_K_M-00006-of-00006.gguf|d3bf93bb9fe007910ae9c0fd130d7776d7c6149635c9e7f158312308beb9b754|45642707040'
            ;;
        *)
            die "MCS_LOCAL_MODEL の指定が不正です: ${MCS_LOCAL_MODEL}（auto・qwen3.5-9b・qwen3.8-27b・qwen3.6-35b-a3b・qwen4-35b-a3b-iq3xxs・qwen4-35b-a3b-iq4xs・qwen4-35b-a3b-q4kxl・qwen4-35b-a3b-q6k・qwen4-35b-a3b-q8kxl・qwen3.5-122b-a10b・qwen3.5-397b-a17b）"
            ;;
    esac
    _first_spec="$(printf '%s\n' "$MODEL_SPECS" | sed -n '1p')"
    MODEL_FILE="$MODEL_DIR/${_first_spec%%|*}"
    _spec_rest="${_first_spec#*|}"
    MODEL_URL="${_spec_rest%%|*}"
}
model_files_present() {
    _mfp_missing=0
    while IFS='|' read -r _mfp_file _mfp_url _mfp_sha _mfp_size; do
        [ -n "$_mfp_file" ] || continue
        [ -f "$MODEL_DIR/$_mfp_file" ] || _mfp_missing=1
    done <<EOF_MODEL_SPECS
$MODEL_SPECS
EOF_MODEL_SPECS
    [ "$_mfp_missing" -eq 0 ]
}
# Bytes still missing across every file of the selected set: present files cost
# nothing, a .part only its remainder. Used by preflight and the runtime stage.
model_missing_bytes() {
    _mmb_total=0
    while IFS='|' read -r _mmb_file _mmb_url _mmb_sha _mmb_size; do
        [ -n "$_mmb_file" ] || continue
        [ ! -f "$MODEL_DIR/$_mmb_file" ] || continue
        _mmb_have=0
        if [ -f "$MODEL_DIR/$_mmb_file.part" ] && [ ! -L "$MODEL_DIR/$_mmb_file.part" ]; then
            _mmb_have="$(wc -c < "$MODEL_DIR/$_mmb_file.part" | tr -d ' ')"
            case "$_mmb_have" in ''|*[!0-9]*) _mmb_have=0 ;; esac
        fi
        _mmb_rem=$((_mmb_size - _mmb_have))
        [ "$_mmb_rem" -gt 0 ] || _mmb_rem=0
        _mmb_total=$((_mmb_total + _mmb_rem))
    done <<EOF_MODEL_SPECS
$MODEL_SPECS
EOF_MODEL_SPECS
    printf '%s\n' "$_mmb_total"
}
# Stage 4 never downloads the bundled model when Hermes owns the AI agent or
# another OpenAI-compatible server already owns port 8080. Preflight budgets
# and probes follow that same decision.
llm_reused_without_model_fetch() {
    [ "$SKIP_LLM" -eq 0 ] && [ "$OS" = Darwin ] || return 1
    if [ -f "$HERMES_LLAMA_PLIST" ]; then return 0; fi
    if llm_serving && [ ! -f "$LLAMA_PLIST" ] && ! loaded ai.mcs.llamaserver; then return 0; fi
    return 1
}
AGENTS_DIR="$HOME/Library/LaunchAgents"
LLAMA_PLIST="$AGENTS_DIR/ai.mcs.llamaserver.plist"
HERMES_LLAMA_PLIST="$AGENTS_DIR/ai.hermes.llamacpp.plist"
select_model_profile
# The pin is overridable only for tests and explicit verification runs.
MODEL_SHA256_OVERRIDE=""
if [ -n "${MCS_MODEL_SHA256:-}" ]; then
  if [ "${MCS_ALLOW_MODEL_SHA_OVERRIDE:-}" = 1 ]; then
    MODEL_SHA256_OVERRIDE="$MCS_MODEL_SHA256"
    warn "MCS_MODEL_SHA256 の指定値でモデルを照合します（固定 sha256 を使いません）"
  else
    warn "MCS_MODEL_SHA256 は MCS_ALLOW_MODEL_SHA_OVERRIDE=1 がないため無視し、固定 sha256 で照合します"
  fi
fi
MCS_DATA="$MCS_ROOT/data"
RECOVERY_DIR="$HOME/.mcs-recovery"
WATCH_PLIST="$AGENTS_DIR/org.mcs.recovery.plist"
RECOVERY_TEMPLATE="$REPO/deployment/launchagents/org.mcs.recovery.plist"
SETUP="$REPO/mcs/ops/mcs_setup.py"
# shellcheck disable=SC2016  # printed for the user, never run here
BREW_INSTALL='/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
OS="$(uname -s)"
IS_ROOT=0; [ "$(id -u)" -ne 0 ] || IS_ROOT=1

# Quote data for the generated shell shim and XML/sed replacements.
shell_quote() {
    printf "'"
    printf '%s' "$1" | sed "s/'/'\\\\''/g"
    printf "'"
}
xml_sed() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' \
        -e 's/>/\&gt;/g' -e 's/[\\&|]/\\&/g'
}
# <interpreter> <min minor> <max minor, exclusive> — Python 3.x in range
py_ok() {
    case "$1" in
        */*) [ -x "$1" ] || return 1 ;;
        *)   command -v "$1" >/dev/null 2>&1 || return 1 ;;
    esac
    "$1" -c "import sys; sys.exit(0 if (3, $2) <= sys.version_info[:2] < (3, $3) else 1)" \
        >/dev/null 2>&1
}

# Qwen4 support landed in llama.cpp 1.1.1; 1.1.0 and 1.1.0-dev builds can
# load neither its tokenizer nor the embedded MTP contract reliably.
llama_qwen4_ready() {
    _lqr_versions="$("$1" --version 2>/dev/null | sed -n 's/^version: \([0-9][0-9]*\)\.\([0-9][0-9]*\)\.\([0-9][0-9]*\).*/\1 \2 \3/p' | sed -n '1p')"
    [ -n "$_lqr_versions" ] || return 1
    # shellcheck disable=SC2086  # intentional word splitting of "major minor patch" into positional parameters.
    set -- $_lqr_versions
    [ "$1" -gt 1 ] || { [ "$1" -eq 1 ] && { [ "$2" -gt 1 ] || { [ "$2" -eq 1 ] && [ "$3" -ge 1 ]; }; }; }
}

model_profile_is_qwen4() {
    case "$1" in qwen4-35b-a3b|qwen4-35b-a3b-*) return 0 ;; esac
    return 1
}
# the app bundle (Homebrew cask, App Store or tailscale.com) or Homebrew's command-line formula;
# MCS_TAILSCALE_APP lets the tests point the bundle probe away from the host's own app
TAILSCALE_APP="${MCS_TAILSCALE_APP:-/Applications/Tailscale.app}"
tailscale_installed() {
    [ -x "$TAILSCALE_APP/Contents/MacOS/Tailscale" ] || command -v tailscale >/dev/null 2>&1
}
# hermes-agent requires >=3.14,<3.15 — prefer an explicitly versioned
# interpreter over a possibly-too-new python3
find_py() {
    for _c in python3.14 python3; do
        if py_ok "$_c" 14 15; then command -v "$_c"; return 0; fi
    done
    return 1
}

llm_serving() {
    _probe_py="${MCS_PY:-}"
    if [ -z "$_probe_py" ]; then _probe_py="$(command -v python3 || true)"; fi
    [ -n "$_probe_py" ] || return 1
    curl -sf --noproxy "*" --max-filesize 1048576 -m 3 "$LLM_MODELS_URL" 2>/dev/null | "$_probe_py" -c '
# mcs-model-list-probe
import json, sys
try:
    value = json.load(sys.stdin)
    rows = value.get("data") if isinstance(value, dict) else None
    valid = isinstance(rows, list) and any(
        isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"].strip()
        for row in rows)
except (ValueError, RecursionError):
    valid = False
raise SystemExit(0 if valid else 1)
' 2>/dev/null
}

# Verify the inherited run.lock and journaled path, including resumed installs.
migration_path() {
    _mb_py="${PYBIN:-$(find_py || true)}"
    [ -n "$_mb_py" ] || return 1
    "$_mb_py" -I -c '
# mcs-runtime-migration-lock
import fcntl, os, re, stat, sys
try:
    number = os.environ.get("MCS_UPDATE_RUN_LOCK_FD", "")
    if not number.isdecimal() or int(number) < 3:
        raise ValueError
    fd = int(number)
    lock = os.lstat(sys.argv[2])
    held = os.fstat(fd)
    if (not stat.S_ISREG(lock.st_mode) or not stat.S_ISREG(held.st_mode)
            or lock.st_uid != os.getuid() or held.st_uid != os.getuid()
            or (lock.st_dev, lock.st_ino) != (held.st_dev, held.st_ino)):
        raise ValueError
    backup = os.environ.get("MCS_UPDATE_RUNTIME_BACKUP", "")
    if (not os.path.isabs(backup)
            or not re.fullmatch(re.escape(sys.argv[1]) + r"\.pre-python314(?:\.[1-9][0-9]*)?", backup)):
        raise ValueError
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print(backup)
except (OSError, ValueError, OverflowError):
    raise SystemExit(1) from None
' "$VENV" "$MCS_DATA/run.lock"
}

# Moving the old venv always requires an unused backup; never replace one.
migration_backup() {
    _mb_backup="$(migration_path)" || return 1
    [ ! -e "$_mb_backup" ] && [ ! -L "$_mb_backup" ] || return 1
    printf '%s\n' "$_mb_backup"
}

# [project].requires-python of the Hermes checkout, judged by the Python 3.14
# that builds the venv (the same script mcs_update's preflight runs).
hermes_admits_314() {
    _ha_py="${PYBIN:-$(find_py || true)}"
    [ -n "$_ha_py" ] || return 1
    "$_ha_py" -I "$REPO/mcs/ops/requires_python_admits.py" "$HERMES_DIR/pyproject.toml"
}

# Established installs never rebuild a runtime here; a runtime that cannot
# start at all keeps its environment and records for the person in charge.
venv_unusable_hint() {
    printf '%s' "実行環境の Python が起動しない場合は、$(shell_quote "$VENV") や記録を手で移動・削除せずそのまま保持し、担当者に復旧を依頼してください"
}

preserve_old_venv() {
    if [ ! -e "$VENV" ] && [ ! -L "$VENV" ]; then return; fi
    if [ -n "${MCS_UPDATE_RUN_LOCK_FD:-}" ] || [ -n "${MCS_UPDATE_RUNTIME_BACKUP:-}" ]; then
        _prior_venv="$(migration_backup)" \
            || die "実行環境の移行ロックまたはバックアップが不正です。既存の Python 環境は保持しました"
    else
        # A scheduled tick can start after a process check; established installs
        # require the updater's inherited run.lock for runtime migration.
        if [ -e "$MCS_DATA/ledger.db" ] || [ -e "$MCS_DATA/service_manifest.json" ]; then
            die "導入済み MCS の Python 移行には更新ツールが必要です。既存環境は保持しました。動作する旧版の Python からの移行はリリースの更新手順に従ってください。$(venv_unusable_hint)"
        fi
        _runtime_processes="$(ps -axo command=)" \
            || die "実行環境の停止を確認できません。既存の Python 環境は保持しました"
        # Homebrew's framework Python re-execs Python.app, so a venv script
        # shows up as an argument rather than argv[0]; match the whole line.
        if printf '%s\n' "$_runtime_processes" | MCS_VENV_PREFIX="$VENV/" awk '
            index($0, ENVIRON["MCS_VENV_PREFIX"]) > 0 { busy=1 }
            END { exit !busy }'; then
            die "既存環境は稼働中です。Gateway または独立接続サービスを通常の停止手順で止めてから再実行してください。既存環境は保持しました"
        fi
        unset _runtime_processes
        _prior_venv="$VENV.pre-python314"
        _prior_n=0
        while [ -e "$_prior_venv" ] || [ -L "$_prior_venv" ]; do
            _prior_n=$((_prior_n + 1))
            _prior_venv="$VENV.pre-python314.$_prior_n"
        done
    fi
    mv "$VENV" "$_prior_venv" || die "旧実行環境を退避できません。再構築は行っていません"
    ok "旧実行環境の退避先: $_prior_venv"
}

recovery_dir_loose() {  # own real directory, not 0700, but no group/other write: safe to tighten
    [ -d "$RECOVERY_DIR" ] && [ ! -L "$RECOVERY_DIR" ] || return 1
    [ -n "$(find "$RECOVERY_DIR" -prune -user "$(id -u)" -print)" ] || return 1
    [ -z "$(find "$RECOVERY_DIR" -prune \( -perm -0020 -o -perm -0002 \) -print)" ] || return 1
    [ -n "$(find "$RECOVERY_DIR" -prune ! -perm 0700 -print)" ]
}
recovery_runtime_ok() {  # <probe host Python> [allow_loose_dir: 0|1]; never substitutes the template's executable
    "$1" -I -B -c '
import hashlib, os, plistlib, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1] + "/mcs")
import _mcs_path
import lifecycle_io
import service_contract
import mcs_config
import mcs_runtime
import runtime_inspection
import run_log_install
from scheduled_jobs import render_template
try:
    cfg = lifecycle_io.read_owner_config(sys.argv[3])
except ValueError as exc:
    raise SystemExit("復旧設定を読み取れません: " + str(exc)) from None
if sys.argv[4]:
    cfg["recovery_python"] = sys.argv[4]
if sys.argv[5] == "1" and "recovery_python" not in cfg:
    sys.exit(0)
desired = runtime_inspection.recovery_python(cfg)
problem = mcs_config.recovery_python_problem(desired, sys.argv[1])
if problem:
    raise SystemExit("復旧用 Python に問題があります: " + problem)
if "recovery_python" in cfg and os.path.lexists(
        Path(sys.argv[6], service_contract.RECOVERY_LABEL + ".plist")):
    deployed = runtime_inspection.recovery_executable(runtime_inspection.read_recovery_plist(
        Path(sys.argv[6], service_contract.RECOVERY_LABEL + ".plist")))
    if deployed != desired:
        raise SystemExit("復旧用 Python の設定と稼働設定が一致しません。処理が動いていないことを確認し、mcs setup init --yes --recovery-python <使う Python の絶対パス> を実行してから mcs setup services で修復してください")
from html import escape
text = Path(sys.argv[2]).read_text()
if sys.argv[8] == "1":
    source = run_log_install.source_snapshot(sys.argv[1])
    if source is None:
        raise SystemExit("復旧サービスのテンプレートに問題があります: run_log_source_unavailable")
    root_key = run_log_install._root(Path(sys.argv[3]).parent)
    rec_key = run_log_install._canonical_leaf(sys.argv[7])
    helper = os.path.join(rec_key, run_log_install._pointer(root_key)[:-5] + "-" + hashlib.sha256(source).hexdigest() + ".py")
else:
    helper = run_log_install.helper_path(Path(sys.argv[3]).parent, sys.argv[7], checkout=sys.argv[1])
rendered = render_template(text, {"RECOVERY_PYTHON":escape(desired, quote=False),
    "RUN_LOG_HELPER":escape(helper, quote=False), "RECOVERY":escape(sys.argv[7], quote=False),
    "DATA":escape(str(Path(sys.argv[3]).parent / "data"), quote=False)})
actual = runtime_inspection.recovery_executable(plistlib.loads(rendered.encode()))
problem = mcs_config.recovery_python_problem(actual, sys.argv[1])
if problem:
    raise SystemExit("復旧サービスのテンプレートに問題があります: " + problem)
if "recovery_python" in cfg and actual != desired:
    raise SystemExit("復旧サービスのテンプレートが指定した Python と一致しません")
facts = runtime_inspection.probe_python(actual) if actual is not None else None
problem = mcs_runtime.runtime_problem(facts, recovery=True)
if problem:
    print("復旧用 Python に問題があります: " + problem, file=sys.stderr)
    sys.exit(1)
print(desired)
' "$REPO" "$RECOVERY_TEMPLATE" "$MCS_ROOT/config.json" "$RECOVERY_OPTION" "$SKIP_RECOVERY" "$AGENTS_DIR" "$RECOVERY_DIR" "${2:-0}"
}
loaded() { launchctl print "gui/$(id -u)/$1" >/dev/null 2>&1; }
# launchd may still be tearing down a just-booted-out job ("5: Input/
# output error") — retry briefly; success is the label being loaded, not
# a zero exit (same semantics as service_management.launchd_bootstrap).
bootstrap_agent() {  # <label> <plist>
    _n=0
    while [ "$_n" -lt 3 ]; do
        launchctl bootstrap "gui/$(id -u)" "$2" && break
        _n=$((_n + 1))
        sleep 1
    done
    loaded "$1"
}
# <tmp> <dst>: publish tmp over dst (rename) only when the content
# differs; returns 0 when dst changed
publish() {
    if [ -f "$2" ] && cmp -s "$1" "$2"; then
        rm -f "$1" || die "一時ファイル $1 を削除できません。アクセス権を確認して install.sh を再実行してください"
        return 1
    fi
    # Called in an if: POSIX shells disable errexit throughout this function.
    mv -f "$1" "$2" || die "$2 を配置できません。アクセス権と空き容量を確認して install.sh を再実行してください"
}
# the checkout an existing install points at, when it is not $REPO
# (a recorded checkout that no longer exists is not a conflict)
repo_conflict() {
    if [ -f "$RECOVERY_DIR/repo_path" ]; then
        _r="$(sed -n 1p "$RECOVERY_DIR/repo_path")"
        if [ -d "$_r" ] && [ "$(physpath "$_r")" != "$REPO" ]; then
            printf '%s\n' "$_r"; return 0
        fi
    fi
    if [ "$RUNTIME_MODE" = hermes ] && [ -L "$PLUGIN_LINK" ] && _t="$(link_target "$PLUGIN_LINK")" \
            && [ "$_t" != "$REPO/hermes_plugin" ]; then
        dirname -- "$_t"
    fi
}
# the recovery tool is wanted: --recovery-python given, or macOS without --no-recovery
recovery_wanted() {
    [ -n "$RECOVERY_OPTION" ] || { [ "$OS" = Darwin ] && [ "$SKIP_RECOVERY" -eq 0 ]; }
}
# resident services are registered but cannot use a custom HERMES_HOME
custom_home_blocks_services() {
    [ "$RUNTIME_MODE" = hermes ] && [ "$HERMES_HOME" != "$DEFAULT_HERMES_HOME" ] && [ "$SKIP_SERVICES" -eq 0 ]
}
# why ~/.local/bin/mcs blocks the launcher step: "foreign" (not an MCS
# lifecycle launcher), "other" (another checkout's launcher) or nothing
mcs_shim_conflict() {
    [ -e "$MCS_SHIM" ] || [ -L "$MCS_SHIM" ] || return 0
    if ! { [ -f "$MCS_SHIM" ] && [ ! -L "$MCS_SHIM" ] \
        && grep -qx '# MCS lifecycle launcher' "$MCS_SHIM"; }; then
        printf 'foreign\n'
    elif ! grep -qF "$(shell_quote "$REPO/mcs/ops/mcs_cli.py")" "$MCS_SHIM"; then
        printf 'other\n'
    fi
}

# ------------------------------------------------------------ preflight
PF_NG=0; PF_WARN=0
pf_ok()   { printf '  正常  %s\n' "$1"; }
pf_info() { printf '  --    %s\n' "$1"; }
pf_warn() {
    printf '  注意  %s\n' "$1"; PF_WARN=$((PF_WARN + 1))
    if [ -n "${2:-}" ]; then printf '        対処: %s\n' "$2"; fi
}
pf_ng() {
    printf '  要対処  %s\n        対処: %s\n' "$1" "$2"; PF_NG=$((PF_NG + 1))
}
pf_net() {  # <label> <url> <needed: 1 = blocker when unreachable>
    # In install mode an unneeded destination is never probed: a model that is
    # already present or externally owned must not cause any network access.
    if [ "$3" -ne 1 ] && [ "$MODE" = install ]; then return 0; fi
    # The preflight probes the same way the download itself connects: curl honors
    # the proxy environment here because the model fetch in runtime.sh does too.
    # Probe with a one-byte GET rather than HEAD: filtering proxies may refuse
    # HEAD while the ranged GET used by the actual model download still works.
    if curl -sSf --max-redirs 0 -m 10 -r 0-0 -o /dev/null "$2" >/dev/null 2>&1; then
        pf_ok "通信: $1 に接続できました"
    elif [ "$3" -eq 1 ]; then
        pf_ng "通信: $1 に接続できません" "ネットワーク・プロキシ設定を確認して接続を再確認: curl -sSf -m 10 -r 0-0 -o /dev/null $2"
    else
        pf_warn "通信: $1 に接続できません（今回は不要です）"
    fi
}

preflight() {
    say "事前確認（設定やファイルは変更しません）"
    pf_info "接続方法: ${RUNTIME_MODE}（--mode hermes または --mode standalone で変更）"
    if [ "$IS_ROOT" -eq 1 ]; then
        pf_ng "管理者 root で実行されています" "sudo を使わず、通常のユーザーで再実行してください"
    else
        pf_ok "通常のユーザーで実行されています"
    fi
    if [ "$OS" = Darwin ]; then
        _v="$(sw_vers -productVersion 2>/dev/null || echo unknown)"
        case "${_v%%.*}" in
            ''|*[!0-9]*) pf_warn "macOS の版を確認できません（${_v}）" ;;
            *) if [ "${_v%%.*}" -ge 13 ]; then pf_ok "macOS $_v"
               else pf_ng "macOS $_v は古すぎます（Homebrew／llama.cpp は13以降が必要）" "システム設定 → 一般 → ソフトウェアアップデートで macOS を更新してください"; fi ;;
        esac
        _arch="$(uname -m)"
        if [ "$_arch" = arm64 ]; then pf_ok "CPU: ${_arch}（Apple シリコン）"
        else pf_warn "CPU: $_arch — ローカル AI の Metal 高速化が使えず、処理に時間がかかります" ""; fi
        if xcode-select -p >/dev/null 2>&1; then pf_ok "Xcode Command Line Tools"
        else pf_ng "Xcode Command Line Tools が未導入です" "xcode-select --install"; fi
    else
        pf_warn "macOS ではありません（${OS}）。段階4の AI 常駐設定と段階6の復旧監視を省略します" ""
    fi

    if [ "$SKIP_BREW" -eq 1 ]; then pf_info "Homebrew の導入を省略します（--no-brew）"
    elif command -v brew >/dev/null 2>&1; then pf_ok "Homebrew: $(command -v brew)"
    else pf_ng "Homebrew が未導入です（導入済みならPATHに反映されていません）" "$BREW_INSTALL   （導入済みなら、インストーラの Next steps に表示された shellenv コマンドを実行してください）"
    fi
    _brew_fills=0
    if [ "$SKIP_BREW" -eq 0 ] && command -v brew >/dev/null 2>&1; then _brew_fills=1; fi
    if [ "$RUNTIME_MODE" = hermes ] && [ "$SKIP_BREW" -eq 1 ] && ! command -v uv >/dev/null 2>&1; then
        pf_ng "uv が未導入です（Hermes の導入に uv が必要です）" "brew install uv"
    fi
    if [ "$WITH_YOMITOKU" -eq 1 ] && [ "$_brew_fills" -eq 0 ] && ! command -v uv >/dev/null 2>&1; then
        pf_ng "uv が未導入です（追加OCRの導入に必要です）" "brew install uv"
    fi
    if [ "$WITH_TAILSCALE" -eq 0 ]; then :
    elif [ "$OS" != Darwin ]; then pf_warn "macOS ではないため Tailscale は導入しません。別途導入してください" ""
    elif tailscale_installed; then pf_ok "Tailscale: 導入済みです"
    elif [ "$_brew_fills" -eq 1 ]; then pf_info "Tailscale は未導入です。段階1で導入します"
    else pf_ng "Tailscale が未導入です（他の端末から使うために必要です）" "brew install --cask tailscale-app   （または https://tailscale.com/download）"
    fi
    if _py="$(find_py)"; then pf_ok "Python 3.14: $_py"
    elif [ "$_brew_fills" -eq 1 ]; then pf_info "Python 3.14 は未導入です。段階1で python@3.14 を導入します"
    else pf_ng "実行できる Python 3.14 が見つかりません" "brew install python@3.14"; fi
    if model_profile_is_qwen4 "$MODEL_PROFILE" && [ "$SKIP_LLM" -eq 0 ] && [ "$OS" = Darwin ]; then
        _pf_llama_bin="$(command -v llama-server || true)"
        if [ -z "$_pf_llama_bin" ] && command -v brew >/dev/null 2>&1; then
            _pf_llama_bin="$(brew --prefix 2>/dev/null)/bin/llama-server"
        fi
        if [ -n "$_pf_llama_bin" ] && [ -x "$_pf_llama_bin" ] && llama_qwen4_ready "$_pf_llama_bin"; then
            pf_ok "llama.cpp: Qwen4 に対応する 1.1.1 以降です"
        elif [ "$_brew_fills" -eq 1 ]; then
            pf_info "llama.cpp は段階1で導入・更新し、段階4で Qwen4 対応版（1.1.1以降）を確認します"
        else
            pf_ng "Qwen4 には llama.cpp 1.1.1 以降が必要です" "brew upgrade llama.cpp で更新してから再実行してください"
        fi
    fi
    _pf_loose_rec=0
    if recovery_wanted && recovery_dir_loose; then
        _pf_loose_rec=1
        # v1.0.3-v1.0.6 created it 0755; install tightens it after confirmation and lock
        pf_warn "${RECOVERY_DIR} の権限が 700 ではありません。導入時に 700 へ直します" ""
    fi
    if recovery_wanted; then
        if [ -n "$_py" ] && RECOVERY_PYTHON="$(recovery_runtime_ok "$_py" "$_pf_loose_rec")"; then
            pf_ok "復旧用 Python: 3.14以降で SQLite の安全条件を満たしています"
        elif [ -z "$_py" ] && [ -z "$RECOVERY_OPTION" ] && [ "$_brew_fills" -eq 1 ]; then
            # same as the install path: stage 6 re-verifies after stage 1 adds Python
            pf_warn "python@3.14 の導入後、段階6で復旧用 Python を確認します" ""
        else
            pf_ng "復旧サービスのテンプレートに問題があります: Python の安全条件を満たさないか、確認できません" \
                "安全条件を満たす独立した既存 Python を --recovery-python で指定してください。自動で別の Python を選択・導入することはありません"
        fi
    fi
    _need_clone=0
    if [ "$RUNTIME_MODE" = hermes ] && { [ -f "$CLONE_MARK" ] || [ ! -e "$HERMES_DIR" ]; }; then _need_clone=1; fi
    if command -v git >/dev/null 2>&1; then pf_ok "git: $(command -v git)"
    elif [ "$_brew_fills" -eq 1 ]; then pf_info "git は未導入です。段階1で導入します"
    elif [ "$_need_clone" -eq 1 ] || [ "$WITH_YOMITOKU" -eq 1 ]; then pf_ng "git が未導入です" "xcode-select --install   （または brew install git）"
    fi

    # Binary KiB end to end: present files cost nothing and a .part only its
    # remainder, so a resumed or partial model is not charged twice.
    _need_kb=$((6 * 1024 * 1024))
    _llm_reused=0
    if llm_reused_without_model_fetch; then _llm_reused=1; fi
    if [ "$SKIP_LLM" -eq 0 ] && [ -z "$MODEL_SHA256_OVERRIDE" ] && [ "$_llm_reused" -eq 0 ]; then
        # With a checksum override the runtime budgets per file instead of the
        # whole set (test/verification path); mirror that here.
        _need_kb=$((_need_kb + ($(model_missing_bytes) + 1023) / 1024))
    fi
    _need_gb=$(((_need_kb + 1048575) / 1048576))
    _free_kb="$(df -Pk "$HOME" 2>/dev/null | awk 'NR==2 {print $4}')"
    case "$_free_kb" in
        ''|*[!0-9]*) pf_warn "ディスク: $HOME の空き容量を確認できません" "" ;;
        *) if [ "$_free_kb" -ge "$_need_kb" ]; then
               pf_ok "ディスク: 空き $((_free_kb / 1024 / 1024)) GB（必要容量は約 $_need_gb GB）"
           else
               pf_ng "ディスク: $HOME の空きは $((_free_kb / 1024 / 1024)) GB です（必要容量は約 $_need_gb GB、モデルは${MODEL_SIZE_TEXT}）" "空き容量を増やして再実行してください"
           fi ;;
    esac
    pf_net github.com https://github.com "$_need_clone"
    _need_hf=0
    if [ "$SKIP_LLM" -eq 0 ] && [ "$OS" = Darwin ] && [ "$_llm_reused" -eq 0 ] && ! model_files_present; then _need_hf=1; fi
    pf_net huggingface.co "$MODEL_URL" "$_need_hf"

    _venv_established=0
    if [ -e "$MCS_DATA/ledger.db" ] || [ -e "$MCS_DATA/service_manifest.json" ]; then _venv_established=1; fi
    if [ -n "${MCS_UPDATE_RUN_LOCK_FD:-}" ] || [ -n "${MCS_UPDATE_RUNTIME_BACKUP:-}" ] || [ -n "${MCS_UPDATE_REINSTALL:-}" ]; then
        # The updater's approved Python migration rebuilds the environment in
        # stage 2 under its own strict checks; blocking it here would wedge it.
        _venv_established=0
    fi
    if [ "$RUNTIME_MODE" = standalone ]; then
        pf_info "MCS 単独接続の実行環境: ${VENV}（Hermes は不要です）"
        if { [ -e "$VENV" ] || [ -L "$VENV" ]; } && ! py_ok "$VENV_PY" 14 15 && [ "$_venv_established" -eq 1 ]; then
            pf_ng "導入済みの実行環境で Python 3.14 を使用できません（段階2では作り直しません）" \
                "動作する旧版の Python はリリースの更新手順で移行してください。$(venv_unusable_hint)"
        fi
        _need_pypi=1
        if py_ok "$VENV_PY" 14 15 && cmp -s "$REPO/deployment/requirements-standalone.txt" "$VENV/.mcs-connector-requirements" 2>/dev/null \
                && cmp -s "$REPO/deployment/requirements-standalone.lock" "$VENV/.mcs-connector-requirements.lock" 2>/dev/null; then
            _need_pypi=0
        fi
        pf_net pypi.org https://pypi.org "$_need_pypi"
    else
    if command -v hermes >/dev/null 2>&1; then pf_info "Hermes コマンド: $(command -v hermes)"
    else pf_info "Hermes コマンドは未導入です。段階2で $SHIM を作成します"; fi
    if [ -f "$CLONE_MARK" ]; then
        pf_info "$HERMES_DIR の取得が途中で止まっています。段階2でやり直します"
    elif [ -e "$HERMES_DIR/.git" ]; then
        if ! _h="$(git -C "$HERMES_DIR" rev-parse HEAD 2>/dev/null)"; then
            pf_ng "$HERMES_DIR の現在の版（HEAD）を読み取れません" "mv $(shell_quote "$HERMES_DIR") $(shell_quote "$HERMES_DIR.bak")   # 段階2で再取得します"
        elif [ "$_h" = "$HERMES_PIN" ]; then pf_ok "Hermes は検証済みの固定版です"
        else pf_warn "Hermes は $_h です。検証済み固定版 $HERMES_PIN と異なります（現状を保持します）" "版の変更はリリースの更新手順（更新ツール）で行ってください。手作業で checkout すると依存関係が更新されません"; fi
    elif [ -e "$HERMES_DIR" ]; then
        if [ -d "$HERMES_DIR" ] && [ ! -L "$HERMES_DIR" ] && [ -z "$(ls -A "$HERMES_DIR" 2>/dev/null)" ]; then
            pf_info "$HERMES_DIR は空です。段階2で固定版を取得します"
        else
            pf_ng "$HERMES_DIR は存在しますが Git で取得したフォルダではありません" "mv $(shell_quote "$HERMES_DIR") $(shell_quote "$HERMES_DIR.bak")"
        fi
    else pf_info "Hermes は未取得です。段階2で $HERMES_PIN を取得します"; fi
    if py_ok "$VENV_PY" 14 15; then pf_ok "Hermes 用 Python: $VENV_PY"
    elif { [ -e "$VENV" ] || [ -L "$VENV" ]; } && [ "$_venv_established" -eq 1 ]; then
        pf_ng "導入済みの Hermes 用 Python 3.14 を使用できません（段階2では作り直しません）" \
            "動作する旧版の Python はリリースの更新手順で移行してください。$(venv_unusable_hint)"
    elif [ -e "$VENV" ]; then pf_info "Hermes 用 Python 3.14 が使用できません。段階2で環境を再作成します"
    else pf_info "Hermes 用 Python 環境は未作成です。段階2で作成します"; fi
    fi

    if [ -f "$REPO/.git" ]; then
        pf_warn "Git の作業用フォルダ（${REPO}）から実行しています。サービスとプラグインはこの場所を参照するため、削除すると動かなくなります" "恒久的に使うメインのフォルダから install.sh を実行してください"
    fi
    _c="$(repo_conflict)"
    if [ -n "$_c" ] && [ "$FORCE_REPO" -eq 0 ]; then
        pf_ng "既存の導入先は別のフォルダです: $_c" "$(shell_quote "$_c/install.sh") を実行してください。$REPO へ切り替える場合は --force-repo を指定します"
    elif [ -n "$_c" ]; then
        pf_warn "--force-repo: 導入先を $_c から $REPO へ切り替えます" ""
    fi
    case "$(mcs_shim_conflict)" in
        foreign) pf_ng "$MCS_SHIM は MCS の起動コマンドではありません" "mv $(shell_quote "$MCS_SHIM") $(shell_quote "$MCS_SHIM.bak")   # 自動では上書きしません" ;;
        other) if [ "$FORCE_REPO" -eq 0 ]; then
                   pf_ng "$MCS_SHIM は別のフォルダを参照しています" "$REPO へ切り替える場合は --force-repo を指定して再実行してください"
               else pf_warn "--force-repo: $MCS_SHIM の参照先を $REPO へ切り替えます" ""; fi ;;
    esac
    if custom_home_blocks_services; then
        pf_ng "常駐サービスは独自の HERMES_HOME（${HERMES_HOME}）に対応していません" "既定の ~/.hermes を使うか、--no-services でサービス登録を省略してください"
    fi
    if [ -e "$MCS_ROOT/.install-options-migration.pending" ] || [ -L "$MCS_ROOT/.install-options-migration.pending" ]; then
        pf_ng "導入設定の移行結果を確認できません" "保留記録と設定を保持し、担当者に確認してください"
    fi

    if [ "$OS" = Darwin ]; then
        if [ -x "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" ]; then pf_ok "Google Chrome は導入済みです"
        elif [ "$_brew_fills" -eq 1 ]; then pf_info "Google Chrome は未導入です。段階1で導入します"
        else pf_warn "Google Chrome が未導入です（MCS ログインに必要）" "brew install --cask google-chrome"; fi
    fi
    if llm_serving; then
        pf_ok "ポート8080: OpenAI 互換サーバーの応答を確認しました"
    elif command -v lsof >/dev/null 2>&1 && lsof -nP -iTCP:8080 -sTCP:LISTEN >/dev/null 2>&1; then
        # Our own llama-server holds the port while it loads the model — a
        # rerun in that window must not mistake it for a foreign process. The
        # proof is the launch command referencing this install's model path:
        # a foreign llama-server never does, and stays a hard error.
        _port_pid="$(lsof -nP -iTCP:8080 -sTCP:LISTEN -t 2>/dev/null | head -1)"
        _port_cmd="$(ps -p "${_port_pid:-0}" -o command= 2>/dev/null)"
        case "$_port_cmd" in
        *llama-server*"$MODEL_DIR"*)
            pf_warn "ポート8080: MCS の AI サーバーが起動中です（モデル読込み完了を段階4で確認します）" "" ;;
        *)
            if [ "$SKIP_LLM" -eq 1 ]; then
                pf_warn "ポート8080は使用中ですが /v1/models の応答がありません" ""
            else
                pf_ng "ポート8080が AI サーバー以外の処理に使用されています" "lsof -nP -iTCP:8080 -sTCP:LISTEN   # 使用中の処理を確認して停止するか --no-llm を指定してください"
            fi ;;
        esac
    elif [ "$SKIP_LLM" -eq 1 ]; then
        pf_warn "ポート8080の応答がありません。--no-llm の場合はご自身のサーバーを 127.0.0.1:8080 で起動してください" ""
    else pf_ok "ポート8080は使用できます（段階4で AI サーバーを起動します）"; fi

    printf '\n事前確認: 導入を妨げる問題 %s件、注意 %s件\n' "$PF_NG" "$PF_WARN"
}

plan_line() { printf '  %s %s\n' "$1" "$2"; }
state() { if [ -e "$1" ] || [ -L "$1" ]; then printf '既存'; else printf '新規'; fi; }
dry_run_plan() {
    say "導入予定（--dry-run: 以下の処理は実行しません）"
    plan_line "起動コマンド" "$HOME/.local/bin/mcs → 選択した実行環境 + $REPO/mcs/ops/mcs_cli.py"
    if [ "$SKIP_BREW" -eq 1 ]; then plan_line "1/6 基本ソフト" "省略（--no-brew）"
    else plan_line "1/6 基本ソフト" "git・python@3.14・uv・llama.cpp・Google Chrome の未導入分を Homebrew で導入"; fi
    if [ "$RUNTIME_MODE" = standalone ]; then
        plan_line "2/6 独立接続" "専用 Python 環境 $VENV と deployment/requirements-standalone.txt の公式 SDK を導入（runtime_mode=standalone）"
    else
    plan_line "2/6 Hermes" "ソース $HERMES_DIR [$(state "$HERMES_DIR")] @ $HERMES_PIN （既存の取得済みソースは保持）"
    plan_line "" "Python 環境 $VENV [$(state "$VENV_PY")] + uv pip install -e hermes-agent[messaging]（Hermes ディレクトリで実行）"
    plan_line "" "起動コマンド $SHIM [$(state "$SHIM")] （MCS 以外の既存ファイルは保持）"
    fi
    if [ "$RUNTIME_MODE" = standalone ]; then plan_line "3/6 プラグイン" "MCS 単独接続では使用しません"
    elif [ "$SKIP_PLUGIN" -eq 1 ]; then plan_line "3/6 プラグイン" "省略（--no-plugin。LINE WORKS では不要）"
    else plan_line "3/6 プラグイン" "リンク $PLUGIN_LINK [$(state "$PLUGIN_LINK")] -> $REPO/hermes_plugin; hermes plugins enable mcs-discord-commands"; fi
    plan_line "実行ログ" "ログ処理プログラムを $RECOVERY_DIR に配置し、既存の実行ログを取り込む（--no-recovery・--no-services・--no-llm でも実行）"
    if [ "$SKIP_LLM" -eq 1 ] || [ "$OS" != Darwin ]; then plan_line "4/6 ローカルAI" "省略"
    else
        # mirror stage 4's order: a hermes-managed agent or a foreign
        # server on :8080 is kept — no second llama-server is planned
        if [ -f "$HERMES_LLAMA_PLIST" ]; then
            plan_line "4/6 ローカルAI" "Hermes 管理の $HERMES_LLAMA_PLIST を保持（起動状態を確認。モデル取得・サーバー重複起動はしません）"
        elif llm_serving \
                && [ ! -f "$LLAMA_PLIST" ] && ! loaded ai.mcs.llamaserver; then
            plan_line "4/6 ローカルAI" "ポート8080の既存サーバーを保持（追加導入なし）"
        else
            if model_files_present; then
                plan_line "4/6 ローカルAI" "AI モデル $MODEL_FILE [$(state "$MODEL_FILE")] （${MODEL_NAME}・全ファイル導入済み）"
            else
                _dr_missing_gb=$(( ($(model_missing_bytes) + 999999999) / 1000000000 ))
                plan_line "4/6 ローカルAI" "AI モデル $MODEL_FILE [未取得] （${MODEL_NAME}・残り約 ${_dr_missing_gb} GBを取得）"
            fi
            plan_line "" "起動設定 $LLAMA_PLIST [$(state "$LLAMA_PLIST")]; launchctl bootstrap ai.mcs.llamaserver 未起動の場合に起動"
        fi
    fi
    if [ "$SKIP_SERVICES" -eq 1 ]; then plan_line "5/6 常駐サービス" "省略（--no-services）"
    else
        plan_line "5/6 常駐サービス" "mkdir $MCS_DATA{,/cmd,/cmd_int} （本人のみアクセス可: 700）"
        plan_line "" "$VENV_PY $SETUP services （選択した接続方法の常駐管理）"
    fi
    if [ "$SKIP_RECOVERY" -eq 1 ]; then plan_line "6/6 復旧" "省略（--no-recovery）"
    else
        plan_line "6/6 復旧" "$RECOVERY_DIR/mcs_recover.py [$(state "$RECOVERY_DIR/mcs_recover.py")], repo_path = $REPO"
        plan_line "" "起動設定 $WATCH_PLIST [$(state "$WATCH_PLIST")]; 変更があるか未起動の場合だけ org.mcs.recovery を起動・再起動"
    fi
    if [ "$WITH_YOMITOKU" -eq 1 ]; then
        _yomitoku_ver="$(sed -n 's/^ENGINE_VERSION = "\([^"]*\)".*/\1/p' "$REPO/mcs/extract/ocr_model_contract.py" | head -1)"
        plan_line "追加OCR" "$MCS_ROOT/ocr-venv に Python 3.13・Yomitoku ${_yomitoku_ver:-未検出}・CPUモデルを導入（非商用向け、利用開始は別途設定）"
    fi
    if [ "$WITH_TAILSCALE" -eq 1 ]; then
        plan_line "遠隔接続" "Tailscale アプリを導入（brew --cask tailscale-app。導入済みなら維持）。サインイン後に mcs setup remote で tailnet への公開と常駐を設定"
    fi
    plan_line "省略項目の保存" "$MCS_ROOT/config.json （更新計画の install_args に表示。旧記録は保持）"
}

if [ "$MODE" != install ]; then
    preflight
    if [ "$MODE" = dry-run ]; then dry_run_plan; fi
    [ "$PF_NG" -eq 0 ] || exit 1
    exit 0
fi

require_added_tools() {  # what --no-brew leaves to the operator for the added software
    if [ "$WITH_YOMITOKU" -eq 1 ] && [ "$SKIP_BREW" -eq 1 ]; then
        command -v uv >/dev/null 2>&1 || die "追加OCRの導入には uv が必要です。導入してから再実行してください"
        command -v git >/dev/null 2>&1 || die "追加OCRの導入には git が必要です。導入してから再実行してください"
    fi
    if [ "$WITH_TAILSCALE" -eq 1 ] && [ "$SKIP_BREW" -eq 1 ] && [ "$OS" = Darwin ] && ! tailscale_installed; then
        die "--no-brew では Tailscale を導入しません。https://tailscale.com/download から導入してから再実行してください"
    fi
}
require_added_tools

# ---------------------------------------------------------- guards
[ "$IS_ROOT" -eq 0 ] || die "install.sh は root や sudo で実行しないでください。自分のホームへ導入するため、通常のユーザーで再実行してください"
# mcs_setup services renders cron wrappers/plists against ~/.hermes (its
# HERMES_PY and scripts dir are fixed there) — a custom HERMES_HOME would
# install services pointing at an interpreter that does not exist
if custom_home_blocks_services; then
    printf '%s\n' "常駐サービスは独自の HERMES_HOME（${HERMES_HOME}）に対応していません。" \
        "既定の ~/.hermes を使うか、--no-services を指定してサービスを手動登録してください" >&2
    exit 2
fi
CONFLICT="$(repo_conflict)"
if [ -n "$CONFLICT" ]; then
    [ "$FORCE_REPO" -eq 1 ] || die "この Mac は別フォルダ（${CONFLICT}）から導入されています。その場所の install.sh を実行してください。プラグイン・復旧・サービスを $REPO へ切り替える場合は --force-repo を指定します"
    warn "--force-repo: 導入先を $CONFLICT から $REPO へ切り替えます"
fi
case "$(mcs_shim_conflict)" in
    foreign) die "$MCS_SHIM は MCS の起動コマンドではないため変更しません。別の場所へ退避して再実行してください" ;;
    other) [ "$FORCE_REPO" -eq 1 ] || die "$MCS_SHIM は別のフォルダを参照しています。切り替える場合は --force-repo を指定してください" ;;
esac
if [ -f "$REPO/.git" ]; then
    warn "Git の作業用フォルダ（${REPO}）から実行しています。ここを削除するとサービスとプラグインが動かなくなります。恒久的なメインのフォルダを使ってください"
fi

_pre_loose_rec=0
if recovery_wanted && recovery_dir_loose; then _pre_loose_rec=1; fi
if recovery_wanted; then
    if _probe_host="$(find_py)"; then
        RECOVERY_PYTHON="$(recovery_runtime_ok "$_probe_host" "$_pre_loose_rec")" \
            || die "指定した復旧用 Python の安全性が確認できないか、稼働設定と一致しません。変更は行っていません"
    elif [ -n "$RECOVERY_OPTION" ]; then
        die "--recovery-python は導入前に Python 3.14 で検証します。brew install python@3.14 などで導入して再実行してください。変更は行っていません"
    else
        # A fresh Mac gets Python from stage 1; stage 6 checks the recovery runtime then.
        warn "Python 3.14 は未導入です。復旧用 Python は段階6で確認します"
    fi
fi

preflight
if [ "$PF_NG" -ne 0 ]; then
    printf 'エラー: 事前確認で導入を妨げる問題が %s 件見つかりました。上の対処を解消してから再実行してください。設定やファイルは変更していません。\n' "$PF_NG" >&2
    exit 1
fi

if [ -t 0 ] && [ -t 1 ]; then
    printf '\nこれから行うこと\n'
    printf '  必要なソフト、通知連携、この Mac で動く AI、自動実行、復旧ツールを準備します。\n'
    printf '  指定した省略オプションは維持します。連携方式: %s\n' "$RUNTIME_MODE"
    printf '  初回はインターネット接続が必要です。\n'
    if [ "$SKIP_LLM" -eq 0 ] && [ "$OS" = Darwin ] && ! model_files_present \
            && ! llm_reused_without_model_fetch; then
        printf '  AI の取得は%sで時間がかかります。\n' "$MODEL_SIZE_TEXT"
    fi
    printf '  準備後に、MCS のログイン情報と通知先を画面に沿って設定します。\n'
    printf '  1) この内容で導入する（推奨）\n  2) 今は中止する\n'
    choose '選択 [1・推奨 / 2 / 0・中止]: '
    [ "$_answer" = 1 ] || { printf '導入を中止しました。\n'; exit 130; }
fi

_refuse_prior_fresh_state() {
    # Refuse known prior state before writing the hold. The clone itself is
    # permitted; these paths indicate prior runtime credentials or data.
    for _prior in .env chrome-profile token_cache.json backups exports mcs-exports .install-options-migration.pending; do
        if [ -e "$MCS_ROOT/$_prior" ] || [ -L "$MCS_ROOT/$_prior" ]; then
            die "以前の設定またはデータがあるため初回導入できません。更新・復旧の手順を確認してください"
        fi
    done
    for _prior in "$MCS_ROOT"/.env.* "$MCS_ROOT"/.env-*; do
        case "$_prior" in "$MCS_ROOT/.env.example"|"$MCS_ROOT/.env.template") continue ;; esac
        if [ -e "$_prior" ] || [ -L "$_prior" ]; then
            die "以前の設定があるため初回導入できません。更新・復旧の手順を確認してください"
        fi
    done
    return 0
}

# All read-only guards have passed. Hold the lock before any software or
# settings change; creating the lock alone is not an existing opt-out record.
_prechecks_locked="$_install_lock_held"
acquire_install_lock
if [ "$_prechecks_locked" -eq 0 ]; then
    if [ "$CONFIG_ABSENT" -eq 1 ]; then
        if [ -e "$MCS_ROOT/config.json" ] || [ -L "$MCS_ROOT/config.json" ]; then
            die "導入前の確認中に設定が作成されました。設定を保持して中止したため、内容を確認して再実行してください"
        fi
    else
        _current_mode="$(read_install_config)" \
            || die "導入前の確認中に設定を読み取れなくなりました。設定を保持して中止しました"
        [ "${_current_mode#*:}" = "$MODE_DETAIL" ] \
            || die "導入前の確認中に設定が変更されました。設定を保持して中止したため、内容を確認して再実行してください"
    fi
fi
_fresh_marker="$MCS_DATA/.provider-bootstrap-fresh.json"
_fresh_authorized=0
_legacy_uninitialized=0
_fresh_resumed=0
[ -n "${_fresh_claimed:-}" ] || _fresh_claimed=0
if [ -e "$_fresh_marker" ] || [ -L "$_fresh_marker" ]; then
    # A first install stopped before it saved any settings (network, Homebrew
    # or Ctrl-C during software preparation) resumes as the same fresh install.
    # Prior settings that fresh-resume would reject are named first, so a
    # rerun shows the same reason as the run that was refused.
    _resume_py="${MODE_PY:-}"
    [ -n "$_resume_py" ] || _resume_py="$(find_py || command -v python3 || true)"
    if [ "$_fresh_claimed" -eq 1 ]; then
        # The claim in this run wrote and verified the marker before the atomic
        # rename while holding the lock; the strict content check below
        # re-verifies it before any mutation.
        _fresh_resumed=0
    elif [ -z "$_resume_py" ]; then
        die "初回導入の続きを確かめる Python がありません。brew install python@3.14 を実行してから、同じコマンドを再実行してください"
    elif [ "$CONFIG_ABSENT" -eq 1 ] && [ -z "$_fresh_data_info" ] \
            && _refuse_prior_fresh_state \
            && "$_resume_py" -B "$REPO/mcs/ops/install_options.py" fresh-resume "$MCS_ROOT/config.json" \
                "$MCS_DATA/install_options.json" - "$MCS_INSTALL_UPDATE_LOCK_FD"; then
        _fresh_data_info="$(_lock_info "$MCS_DATA")" || die "初回導入の保存先を確認できません"
        _fresh_resumed=1
        printf '前回の初回導入は設定の保存前に止まっていました。同じ初回導入として再開します。\n'
    else
        die "初回導入が中断された記録があります。設定と記録を保持し、担当者に確認してください"
    fi
fi
_fresh_complete="$MCS_DATA/.provider-bootstrap-complete.json"
if [ -e "$_fresh_complete" ] || [ -L "$_fresh_complete" ]; then
    _complete_py="${MODE_PY:-}"
    [ -n "$_complete_py" ] || _complete_py="$(command -v python3 || true)"
    [ -n "$_complete_py" ] || die "初回導入の完了記録を確認できません。記録を保持してください"
    "$_complete_py" -B "$REPO/mcs/ops/install_options.py" fresh-complete "$MCS_ROOT/config.json" \
        "$MCS_DATA/install_options.json" - "$MCS_INSTALL_UPDATE_LOCK_FD" \
        || die "初回導入の完了を確認できません。設定と記録を保持してください"
fi
_split_runtime_token=""
if [ -n "$_bootstrap_runtime_token" ] && { [ "$RUNTIME_EXPLICIT" -eq 1 ] || [ -n "$RECOVERY_OPTION" ]; }; then
    _bootstrap_result=$("$MODE_PY" -B "$REPO/mcs/ops/install_options.py" bootstrap-runtime-apply \
        "$MCS_ROOT/config.json" "$MCS_DATA/install_options.json" "$_bootstrap_runtime_token" \
        "$RUNTIME_EXPLICIT" "$RUNTIME_MODE" "$RECOVERY_OPTION") \
        || die "初回設定が変更されたため停止しました。設定と記録を保持してください"
    IFS=' ' read -r CONFIG_BASE _split_runtime_token <<EOF
$_bootstrap_result
EOF
    [ "$_bootstrap_result" = "$CONFIG_BASE $_split_runtime_token" ] || die "初回設定の結果を確認できません"
    case "$_split_runtime_token" in split:*) ;; *) die "初回設定の結果を確認できません" ;; esac
elif [ "$CONFIG_ABSENT" -eq 0 ] && { [ "$RUNTIME_EXPLICIT" -eq 1 ] || [ -n "$RECOVERY_OPTION" ]; }; then
    _guard_py="${MODE_PY:-}"
    [ -n "$_guard_py" ] || _guard_py="$(command -v python3 || true)"
    [ -n "$_guard_py" ] || die "設定の変更可否を確認できません。既存設定を保持してください"
    _runtime_decision=$("$_guard_py" -B "$REPO/mcs/ops/install_options.py" runtime-edit-decision "$MCS_ROOT/config.json" \
        "$MCS_DATA/install_options.json" - "$CONFIG_BASE" "$RUNTIME_EXPLICIT" "$RUNTIME_MODE" "$RECOVERY_OPTION") \
        || die "提供元設定のある環境では接続方法をここで変更できません。設定を保持してください"
    case "$_runtime_decision" in
        legacy) ;;
        split:*) _split_runtime_token="$_runtime_decision" ;;
        *) die "設定の変更可否を確認できません。既存設定を保持してください" ;;
    esac
fi
verify_split_runtime() {
    [ -n "$_split_runtime_token" ] || return 0
    "$MCS_PY" -B "$REPO/mcs/ops/install_options.py" runtime-noop-verify "$MCS_ROOT/config.json" \
        "$MCS_DATA/install_options.json" "$_split_runtime_token" "$CONFIG_BASE" "$RUNTIME_EXPLICIT" "$RUNTIME_MODE" "$RECOVERY_OPTION" \
        || die "提供元設定が変更されたため停止しました。設定と記録を保持して確認してください"
}
_verify_root_alias || die "設定フォルダーのリンクが変更されました。記録を保持してください"
if [ -n "$_fresh_data_info" ] && [ "$CONFIG_ABSENT" -eq 1 ]; then
    _refuse_prior_fresh_state
    # A marker written by this run's claim is byte-compared against the live
    # anchors. A resumed marker instead keeps the structural validation that
    # fresh-resume already applied, since older writers may order keys or use
    # whitespace differently while carrying the same meaning.
    if [ "$_fresh_claimed" -eq 1 ]; then
        _fresh_marker_text_for "$MCS_DATA"
        if [ -L "$_fresh_marker" ] || [ ! -f "$_fresh_marker" ] \
                || ! printf '%s\n' "$_fresh_marker_text" | cmp -s - "$_fresh_marker"; then
            die "初回導入の記録を確認できません。データを保持してください"
        fi
    fi
    _fresh_authorized=1
elif [ "$CONFIG_ABSENT" -eq 1 ]; then
    _legacy_py="${MODE_PY:-}"
    [ -n "$_legacy_py" ] || _legacy_py="$(command -v python3 || true)"
    [ -n "$_legacy_py" ] || die "既存データの確認に Python が必要です。記録を保持してください"
    "$_legacy_py" -B "$REPO/mcs/ops/install_options.py" require-uninitialized-legacy "$MCS_ROOT/config.json" \
        "$MCS_DATA/install_options.json" - "$MCS_INSTALL_UPDATE_LOCK_FD" \
        || die "既存データの設定状態を確認できません。記録を保持してください"
    _legacy_uninitialized=1
fi

# Inspect the opt-out record before software, service or config changes.
# The empty state needs no Python until the runtime has been installed.
set --
[ "$SKIP_BREW" -eq 0 ] || set -- "$@" --no-brew
[ "$SKIP_LLM" -eq 0 ] || set -- "$@" --no-llm
[ "$SKIP_PLUGIN" -eq 0 ] || set -- "$@" --no-plugin
[ "$SKIP_RECOVERY" -eq 0 ] || set -- "$@" --no-recovery
[ "$WITH_YOMITOKU" -eq 0 ] || set -- "$@" --with-yomitoku
[ "$WITH_TAILSCALE" -eq 0 ] || set -- "$@" --with-tailscale
OPTIONS_BASE=empty
OPTIONS_ACTION=inspect
[ -z "${MCS_UPDATE_REINSTALL:-}" ] || OPTIONS_ACTION=inspect-update
if { [ -e "$MCS_ROOT/config.json" ] || [ -L "$MCS_ROOT/config.json" ] || [ -e "$MCS_DATA/install_options.json" ] || [ -L "$MCS_DATA/install_options.json" ] || [ -e "$MCS_ROOT/.install-options-migration.pending" ] || [ -L "$MCS_ROOT/.install-options-migration.pending" ] || [ -e "$MCS_DATA/.provider-settings-pending.json" ] || [ -L "$MCS_DATA/.provider-settings-pending.json" ] || [ -e "$MCS_DATA/.provider-settings-authority.json" ] || [ -L "$MCS_DATA/.provider-settings-authority.json" ] || [ -e "$MCS_DATA/provider_settings" ] || [ -L "$MCS_DATA/provider_settings" ]; }; then
    OPTIONS_PY="${MODE_PY:-}"
    [ -n "$OPTIONS_PY" ] || OPTIONS_PY="$(command -v python3 || true)"
    [ -n "$OPTIONS_PY" ] || die "以前の導入設定の確認には Python が必要です。変更は行っていません"
    # Added software (OCR, Tailscale) chosen once stays chosen on later runs that omit it.
    _added_previous=$("$OPTIONS_PY" -I - "$REPO/mcs" "$MCS_ROOT/config.json" "$MCS_DATA/install_options.json" <<'PYADDED'
import sys
sys.path.insert(0, sys.argv[1])
import _mcs_path
import install_options
install_options.inspect(sys.argv[2], sys.argv[3])
chosen = install_options.selection(sys.argv[2], sys.argv[3]) or []
print(*(int(option in chosen) for option in ('--with-yomitoku', '--with-tailscale')))
PYADDED
    ) || die "以前の追加ソフトの導入設定を確認できません。変更は行っていません"
    _ocr_previous="${_added_previous%% *}"
    _tailscale_previous="${_added_previous##* }"
    if [ "$_ocr_previous" = 1 ] && [ "$WITH_YOMITOKU" -eq 0 ] && [ "$WITHOUT_YOMITOKU" -eq 0 ]; then
        WITH_YOMITOKU=1
        set -- "$@" --with-yomitoku
    fi
    if [ "$_tailscale_previous" = 1 ] && [ "$WITH_TAILSCALE" -eq 0 ] && [ "$WITHOUT_TAILSCALE" -eq 0 ]; then
        WITH_TAILSCALE=1
        set -- "$@" --with-tailscale
    fi
    OPTIONS_BASE="$("$OPTIONS_PY" "$REPO/mcs/ops/install_options.py" "$OPTIONS_ACTION" "$MCS_ROOT/config.json" "$MCS_DATA/install_options.json" - "$@")" \
        || die "導入設定を変更せず中止しました。旧記録と設定を確認してください"
fi
if [ -n "${MCS_UPDATE_REINSTALL:-}" ] && [ -n "${MCS_UPDATE_OPTIONS_BASE:-}" ]; then
    case "$OPTIONS_BASE" in migrate:*|skip:*) _options_current="${OPTIONS_BASE#*:}" ;; *) _options_current="$OPTIONS_BASE" ;; esac
    [ "$_options_current" = "$MCS_UPDATE_OPTIONS_BASE" ] \
        || die "導入設定が変更されたため再導入を開始しません。現在の設定を確認してください"
fi
require_added_tools

if recovery_wanted && recovery_dir_loose; then
    # Tighten only after confirmation, the install lock and all read-only guards.
    chmod 700 "$RECOVERY_DIR" || die "${RECOVERY_DIR} の権限を 700 に直せません。chmod 700 ${RECOVERY_DIR} を実行してから再実行してください"
fi

# Per-run id ties the stage journal to this invocation; a stale journal from
# an older interrupted run is never reported as this run's stage.
INSTALL_PROGRESS_RUN="$$-$(date +%s 2>/dev/null || echo 0)"
_install_progress_fields() {  # validated "<status> <stage> <invocation> <run_id>" or nothing
    _ipf="$MCS_DATA/install_progress.json"
    [ -f "$_ipf" ] && [ ! -L "$_ipf" ] || return 1
    # bounded read of a regular file only; sed sees at most 4 KiB
    _ipf_line="$(dd if="$_ipf" bs=4096 count=1 2>/dev/null \
        | sed -n 's/.*"version":1,.*"status":"\([^"]*\)".*"stage":"\([^"]*\)".*"invocation":"\([^"]*\)".*"run_id":"\([^"]*\)".*/\1 \2 \3 \4/p' \
        | head -1)"
    [ -n "$_ipf_line" ] || return 1
    _ipf_status="${_ipf_line%% *}"
    _ipf_rest="${_ipf_line#"$_ipf_status" }"
    _ipf_stage="${_ipf_rest%% *}"
    _ipf_rest2="${_ipf_rest#"$_ipf_stage" }"
    _ipf_inv="${_ipf_rest2%% *}"
    _ipf_run="${_ipf_rest2##* }"
    case "$_ipf_status" in running|complete) ;; *) return 1 ;; esac
    case "$_ipf_stage" in \
        brew|runtime|plugin|log_helper|llm|services|recovery|options|done) ;; *) return 1 ;; esac
    case "$_ipf_inv" in install|update) ;; *) return 1 ;; esac
    [ -n "$_ipf_run" ] || return 1
    if [ "$_ipf_stage" = "done" ] && [ "$_ipf_status" != complete ]; then return 1; fi
    if [ "$_ipf_status" = complete ] && [ "$_ipf_stage" != "done" ]; then return 1; fi
    printf '%s %s %s %s\n' "$_ipf_status" "$_ipf_stage" "$_ipf_inv" "$_ipf_run"
}
_install_stage_label() {  # <stage-id>; fixed display names, never file text
    case "$1" in
        brew)        printf '%s' '【1/6】基本ソフトの準備（Homebrew）' ;;
        runtime)     if [ "$RUNTIME_MODE" = standalone ]; then
                         printf '%s' '【2/6】MCS 単独接続の実行環境'
                     else printf '%s' '【2/6】Hermes の実行環境'; fi ;;
        plugin)      printf '%s' '【3/6】Slack／Discord の操作カード用プラグイン' ;;
        log_helper)  printf '%s' '実行ログの配置' ;;
        llm)         printf '%s' '【4/6】この Mac で動かす AI（llama-server、ポート8080）' ;;
        services)    printf '【5/6】定期収集などの常駐サービス（%s）' "$RUNTIME_MODE" ;;
        recovery)    printf '%s' '【6/6】更新失敗に備える復旧ツールと監視' ;;
        options)     printf '%s' '導入設定の記録' ;;
        *)           printf '%s' '途中の段階' ;;
    esac
}
# fields: "<status> <stage> <invocation> <run_id>"; none contain spaces
_ip_fields="$(_install_progress_fields || true)"
_ip_status="${_ip_fields%% *}"
_ip_rest="${_ip_fields#"$_ip_status" }"
_ip_stage="${_ip_rest%% *}"
_ip_rest2="${_ip_rest#"$_ip_stage" }"
_ip_inv="${_ip_rest2%% *}"
_ip_run="${_ip_rest2##* }"
if [ "$_ip_status" = running ] && [ "$_ip_run" != "$INSTALL_PROGRESS_RUN" ]; then
    if [ "$_ip_inv" = update ]; then
        printf '前回の更新処理の導入記録が%sの段階で残っています。完了は記録されていません。まず mcs recover で状態を確認し、指示に従ってください。\n' \
            "$(_install_stage_label "$_ip_stage")"
    else
        printf '前回の導入記録が%sの段階で残っています。完了は記録されていません。実行中の場合は完了を待ち、終了していれば同じコマンドを再実行すると途中から再開します。\n' \
            "$(_install_stage_label "$_ip_stage")"
    fi
fi

# every non-zero exit from here on is a stopped install, not a usage error
# _ip_cur_* is this run's last stage marker (runtime.sh), journal-independent.
trap 'if [ "$?" -ne 0 ]; then
    if { [ -e "$MCS_DATA/.provider-bootstrap-fresh.json" ] || [ -L "$MCS_DATA/.provider-bootstrap-fresh.json" ]; } \
            && [ ! -e "$MCS_ROOT/config.json" ] && [ ! -L "$MCS_ROOT/config.json" ] \
            && [ ! -e "$MCS_DATA/.provider-settings-pending.json" ] && [ ! -L "$MCS_DATA/.provider-settings-pending.json" ]; then
        printf "%s\n" "エラー: 初回導入を中断しました。設定はまだ保存していません。表示された原因を解消し、同じコマンドを再実行すると初回導入を再開します。" >&2
        command -v python3.14 >/dev/null 2>&1 || command -v python3 >/dev/null 2>&1 \
            || printf "%s\n" "再実行の前に brew install python@3.14 を実行してください。" >&2
    elif [ -e "$MCS_DATA/.provider-bootstrap-fresh.json" ] || [ -L "$MCS_DATA/.provider-bootstrap-fresh.json" ] \
            || [ -e "$MCS_DATA/.provider-settings-pending.json" ] || [ -L "$MCS_DATA/.provider-settings-pending.json" ]; then
        printf "%s\n" "エラー: 導入は保留中です。設定と記録を保持し、担当者に確認してください。" >&2
    elif [ "${_ip_cur_status:-}" = running ]; then
        if [ "${_ip_inv:-install}" = update ]; then
            printf "エラー: 更新処理の導入記録が%sの段階で残り、完了は記録されていません。更新記録に基づき mcs recover で復旧を確認してください。\n" \
                "$(_install_stage_label "${_ip_cur_stage:-}")" >&2
        else
            printf "エラー: 導入を中断しました。失敗した段階の原因を確認してください。%sの段階で止まっていました。同じコマンドを再実行すると途中から再開します。\n" \
                "$(_install_stage_label "${_ip_cur_stage:-}")" >&2
        fi
    else
        printf "%s\n" "エラー: 導入を中断しました。失敗した段階の原因を確認してください。" >&2
    fi
fi
_install_stage_cleanup' EXIT

# shellcheck source=deployment/install/runtime.sh
. "$INSTALL_RUNTIME_FIXED"

"""Guide setup answers and dictionary consent before the caller saves configuration."""
from __future__ import annotations

import copy
import re

from mcs_config import positive_number_problem, transport_enabled
from summary_schedule import configured_target as _summary_target

# Item = (dotted key, kind, default, description, gate).
#   kind: req | opt | bool | int | num | reqnum | csv | intlist | choice:a,b,...
#   req* kinds loop until a value is given; everything else accepts an
#   empty answer meaning "keep current, else the shown default".
#   gate(cfg) hides keys whose feature is off — discord.* only exists
#   when interactive delivery is on, digest knobs only when signals
#   notify, semantic details only when a mode is enabled.
# Every on/off item also has a FEATURE_NOTES entry: the one-line explanation
# shown above its question.
UNSET = object()
BACK = object()

def _discord_on(cfg):
    return transport_enabled(cfg, "discord")


def _slack_on(cfg):
    return transport_enabled(cfg, "slack")


def _slack_connect_on(cfg):
    """Slack connection identity is also needed for text-only targets:
    channel provisioning binds team/application/profile even when cards
    stay off. Card-only fields keep the narrower _slack_on gate."""
    targets = (cfg.get("notify_target"), _summary_target(cfg))
    return _slack_on(cfg) or any(isinstance(t, str) and t.startswith("slack:") for t in targets)


def _lineworks_on(cfg):
    # LINE WORKS text delivery uses the independent adapter in both runtimes,
    # so a text-only target needs the same connection scope as cards.
    return transport_enabled(cfg, "lineworks") or any(
        isinstance(t, str) and t.strip().startswith("lineworks:")
        for t in (cfg.get("notify_target"), cfg.get("notify_system_target"), _summary_target(cfg)))


def _cards_on(cfg):
    return (cfg.get("notify") or {}).get("interactive") \
        in ("discord", "slack", "lineworks")


def _signals_on(cfg):
    return (cfg.get("signals") or {}).get("notify") is True


def _digest_on(cfg):
    return (cfg.get("daily_digest") or {}).get("enabled") is True


def _summary_on(cfg):
    return (cfg.get("periodic_summary") or {}).get("enabled") is True


def _semantic_on(cfg):
    m = (cfg.get("semantic") or {}).get("mode", "auto")
    return m != "off"


def _reply_cards_apply(cfg):
    # Slack always uses reply cards and LINE WORKS has no thread to hold one.
    return _discord_on(cfg) and get_key(cfg, "notify.card_thread") is True


def _stamp_operators_set(cfg):
    """Sending needs cards and an operator; without them the choice could not take effect."""
    from stamp_contract import operator_set
    return _cards_on(cfg) and bool(operator_set(cfg.get("stamps")))


def _ocr_on(cfg):
    return get_key(cfg, "attachment_ocr.enabled") is True


def _patient_context_on(cfg):
    return get_key(cfg, stored_key(cfg, "extract.patient_context.enabled")) is not False


def _update_consent_managed():
    """The release owner state governs automatic apply here, the same check the update command makes."""
    import release_auto_status
    from runtime_entry import control_root
    return release_auto_status.legacy_auto_blocked_at(str(control_root()))


def _installed_ocr():
    """The OCR command the installer's --with-yomitoku puts in the MCS folder, when it is there."""
    import os
    from mcs_util import HOME
    path = os.path.join(HOME, "ocr-venv", "bin", "yomitoku")
    return path if os.path.isfile(path) else None


OCR_EXECUTABLE = _installed_ocr()


def _urgency_on(cfg):
    return get_key(cfg, "urgency_escalation.mode") in ("on", "shadow")


WIZARD = [
    ("使い方とMCSのアカウント", [
        ("runtime_mode", "choice:hermes,standalone", "hermes",
         "どの方法で使いますか？ hermes=Hermesと連携 / standalone=MCSだけで動かす", None),
        ("mcs_login_id", "req", None,
         "MCS のログインID", None),
    ]),
    ("通知の形式を選ぶ", [
        ("notify.interactive", "choice:off,slack,discord,lineworks", "off",
         "どの形式で通知しますか？ slack/discord/lineworks=ボタン付き通知 / off=文章のみ", None),
    ]),
    ("通知の送り先", [
        ("notify_target", "opt", None,
         "患者情報の送り先（Slack新規作成は slack:new。カード利用時の新規作成は空欄。"
         "例: slack:<チャンネルID>、discord:<チャンネルID>、lineworks:<トークルームID>）", None),
        ("notify_system_target", "opt", None,
         "エラーや動作状況の通知先（Slackカード利用時は空欄で専用チャンネルを作成）", None),
    ]),
    ("まとめ配信（決めた時刻ごとの新着まとめ）", [
        ("periodic_summary.enabled", "bool", False,
         "新着を決めた時刻ごとに1通にまとめる「まとめ配信」を使いますか？"
         "（患者ごとの通知とは別に、薬局に関係する内容・入院・ご逝去の連絡を患者名と要約つきで並べ、"
         "それ以外は件数だけ伝えます。時刻は毎日8〜20時に60分おきで、設定の periodic_summary.schedule で変えられます）", None),
        ("periodic_summary.target", "opt", None,
         "まとめ配信の専用の送り先（Slack は slack:new で専用チャンネル #mcs-matome を自動で作成。"
         "Discord・LINE WORKS はチャンネル「MCSまとめ配信」を作り、"
         "discord:<チャンネルID>・lineworks:<トークルームID> の形で指定。作成済みなら slack:<チャンネルID>。"
         "空欄=チャットへは送らず記録だけ残す）", _summary_on),
        ("periodic_summary.morning_brief", "bool", True,
         "朝の最初のまとめ配信に、要対応と本日訪問の注意点を同梱しますか？（いいえ=朝も新着だけ）", _summary_on),
        ("periodic_summary.morning_brief_suppress_digest", "bool", True,
         "朝のまとめ配信に同梱できた日は、単独の朝のまとめ通知を控えますか？（いいえ=両方を送信）", _summary_on),
    ]),
    ("LINE WORKSの接続先と操作できる人", [
        ("notify.lineworks.profile", "req", "default",
         "このLINE WORKS接続を区別する名前（通常はdefault）", _lineworks_on),
        ("notify.lineworks.application_id", "req", None,
         "LINE WORKS Bot ID", _lineworks_on),
        ("notify.lineworks.team_id", "req", None,
         "LINE WORKS ドメインID", _lineworks_on),
        ("notify.lineworks.channel_id", "req", None,
         "配信先トークルームのチャンネルID", _lineworks_on),
        ("notify.lineworks.allowed_user_ids", "reqcsv", None,
         "操作を許可するユーザーID・カンマ区切り（必須）", _lineworks_on),
        ("notify.lineworks.project_ids", "reqintlist", None,
         "配信・操作を許可するMCSプロジェクトID・カンマ区切り（必須）", _lineworks_on),
        ("notify.lineworks.project_ids_auto", "bool", False,
         "公開済みscope snapshotからプロジェクトを解決（通常はオフ）", _lineworks_on),
    ]),
    ("Slackの接続先と操作できる人", [
        ("notify.slack.profile", "req", None,
         "この接続先を区別する名前（プロファイル名。例: mcs）", _slack_connect_on),
        ("notify.slack.application_id", "req", None,
         "Slack アプリID", _slack_connect_on),
        ("notify.slack.team_id", "req", None,
         "Slack ワークスペース（team）ID", _slack_connect_on),
        ("notify.slack.channel_id", "opt", None,
         "カードの投稿先チャンネルID（カードを使わないときは、患者情報かまとめ配信の送り先のチャンネルID。"
         "新規作成は空欄）", _slack_connect_on),
        ("notify.slack.allowed_user_ids", "reqcsv", None,
         "操作を許可するSlackユーザーID・カンマ区切り（作成したチャンネルへ招待）", _slack_connect_on),
        ("notify.slack.project_ids_auto", "bool", False,
         "公開済みscope snapshotからプロジェクトを解決", lambda cfg: cfg.get("runtime_mode") == "standalone" and _slack_on(cfg)),
        ("notify.slack.project_ids", "intlist", [],
         "閲覧・操作を許可するMCSプロジェクトID・カンマ区切り（自動解決がオフなら必須）", lambda cfg: cfg.get("runtime_mode") == "standalone" and _slack_on(cfg)),
    ]),
    ("Discordの接続先と操作できる人", [
        ("notify.discord.profile", "req", None,
         "この接続先を区別する名前（プロファイル名。例: mcs）", _discord_on),
        ("notify.discord.application_id", "req", None,
         "Discord アプリケーションID", _discord_on),
        ("notify.discord.guild_id", "req", None,
         "Discord サーバーID", _discord_on),
        ("notify.discord.channel_id", "req", None,
         "カードの投稿先チャンネルID", _discord_on),
        ("notify.discord.allowed_user_ids", "reqcsv", None,
         "操作を許可するDiscordユーザーID・カンマ区切り", lambda cfg: cfg.get("runtime_mode") == "standalone" and _discord_on(cfg)),
        ("notify.discord.allowed_role_ids", "csv", None,
         "操作を許可するDiscordロールID（@everyone不可・空欄可）", lambda cfg: cfg.get("runtime_mode") == "standalone" and _discord_on(cfg)),
        ("notify.discord.project_ids_auto", "bool", False,
         "公開済みscope snapshotからプロジェクトを解決", lambda cfg: cfg.get("runtime_mode") == "standalone" and _discord_on(cfg)),
        ("notify.discord.project_ids", "intlist", [],
         "閲覧・操作を許可するMCSプロジェクトID・カンマ区切り（自動解決がオフなら必須）", lambda cfg: cfg.get("runtime_mode") == "standalone" and _discord_on(cfg)),
        ("notify.operator", "opt", None,
         "運用者の Discord ユーザーID（空欄可）", _discord_on),
    ]),
    ("通知のまとめ方と対象期間", [
        ("notify.card_thread", "bool", True,
         "同じ患者の通知を1つのスレッドにまとめますか？", lambda cfg: _slack_on(cfg) or _discord_on(cfg)),
        ("notify.reply_cards", "bool", True,
         "後から届いた返信を1件ずつ別のカードで表示しますか？", _reply_cards_apply),
        ("notify.card_thread_archive_min", "int", 10080,
         "スレッドをアーカイブするまでの時間（分。10080分=7日）", lambda cfg: _slack_on(cfg) or _discord_on(cfg)),
        ("notify.preview_privacy", "choice:full,initial,minimal", "full",
         "ロック画面などの通知プレビューに出す患者情報（full=氏名、initial=氏名の1文字目だけ、minimal=患者情報なし）", _cards_on),
        ("notify.route_epoch", "int", 1,
         "通知先の変更を区別する番号（通常はそのまま。通知先を変更する場合のみ1増やす）", _cards_on),
        ("notify_bot_profile", "opt", None,
         "通知に使うHermesの設定名（複数の接続設定がある場合のみ入力）", lambda cfg: cfg.get("runtime_mode") != "standalone"),
        ("notify_max_age_h", "num", None,
         "何時間前までの投稿を通知しますか？（空欄=制限なし。期間内に新しく取り込んだ投稿は既読でも通知）", None),
        ("notify_all_replies", "bool", False,
         "新着の返信を既読でも通知しますか？（上の通知期間を適用。初回の履歴は対象外）", None),
        ("hermes_bin", "opt", None,
         "hermes コマンドのパス（空欄=自動検出）", lambda cfg: cfg.get("runtime_mode") != "standalone"),
    ]),
    ("朝のまとめ通知", [
        ("daily_digest.enabled", "bool", False,
         "朝に1日分のまとめを通知先へ送りますか？（件数とID。患者名は次の項目で選びます）", None),
        ("daily_digest.hour_jst", "int", 8,
         "日次ダイジェストを送る時刻（JST・0-23時）", _digest_on),
        ("daily_digest.include_names", "bool", False,
         "日次ダイジェストの一覧に患者名を添える（送信先は notify_target）",
         _digest_on),
        ("daily_digest.scope", "opt", None,
         "日次ダイジェストの対象患者（例: station:○○ / project:1,2 / days:3。空欄=全患者）",
         _digest_on),
        ("daily_digest.compact_with_periodic", "bool", True,
         "まとめ配信を使う日は、日次サマリーから新着の重複を省いて1行でつなぎますか？（いいえ=従来どおり両方を表示）",
         _digest_on),
        ("daily_digest.skip_when_quiet", "bool", True,
         "要対応も新着もない静かな朝は、日次サマリーを送らず省略しますか？（いいえ=毎朝送信）",
         _digest_on),
    ]),
    ("通知カードからのMCS操作", [
        ("stamps.enabled", "bool", True,
         "通知カードからMCSへスタンプを送れるようにしますか？",
         _stamp_operators_set),
    ]),
    ("取り込む投稿と履歴", [
        ("self_posts", "bool", False,
         "自分がMCSに投稿した内容も取り込んで通知しますか？（未読一覧には自分の投稿が含まれない"
         "ため、最新の投稿を別途確認します）", None),
        ("metadata_shadow", "bool", False,
         "未読保持の実証・運用合意後のみスタンプを再取得（shadow・反応値は非公開）",
         None),
        ("metadata_refresh_publish", "bool", False,
         "shadow再取得の成功結果を表示用の観測へ反映（未読保持と照合の確認後のみ）",
         None),
        ("metadata_actors", "bool", False,
         "スタンプを押した人の氏名・所属・職種を取得してスレッドに表示（無期限保持）",
         None),
        ("clinical_metadata", "bool", False,
         "deep runで登録薬剤・検査項目・観測値をGET取得（既読化操作は行わない）",
         None),
        ("deep_history", "bool", True,
         "初回に過去の投稿もすべて取り込みますか？（件数によって時間がかかります）", None),
        ("discover_archived", "bool", False,
         "MCSでアーカイブ済みの患者も取り込みますか？", None),
        ("trickle_pages", "int", 3,
         "1回の実行で履歴を遡るページ数（1-40）", None),
        ("job_budget_seconds", "num", None,
         "内部処理の時間予算・秒（空欄=既定）", None),
    ]),
    ("このMacで動くAI（通常はEnterで進めます）", [
        ("local_llm.url", "opt", None,
         "AIの接続先URL（通常は空欄。既定は http://127.0.0.1:8080/v1/chat/completions。指定する場合は /v1/chat/completions まで入力してください。外部URLは指定できません）",
         None),
        ("local_llm.model", "opt", None,
         "AIモデル名（通常は空欄。導入時はMacの性能に合わせたQwenが選ばれます。別のモデルを導入した場合のみ指定）", None),
    ]),
    ("添付資料と患者のまとめ", [
        ("attachment_ocr.enabled", "bool", False,
         "添付の画像・PDFから文字を読み取りますか？（追加OCRの導入が必要）", None),
        ("attachment_ocr.executable", "req", OCR_EXECUTABLE,
         "OCRの実行ファイルの絶対パス（標準の導入先は MCS のフォルダーの ocr-venv/bin/yomitoku）", _ocr_on),
        ("extract.patient_context.enabled", "bool", True,
         "患者ごとのまとめ（患者コンテキスト）を作りますか？", None),
        ("extract.patient_context.publication", "bool", True,
         "作成した患者コンテキストを閲覧できるようにしますか？", _patient_context_on),
        ("extract.patient_state_context", "bool", False,
         "以前の報告を新しい投稿の読み取りの参考に使いますか？（効果は確認中）", None),
    ]),
    ("確認が必要な内容の通知", [
        ("signals.notify", "bool", False,
         "確認が必要な内容の候補を通知カードに表示しますか？",
         lambda cfg: _cards_on(cfg) or _signals_on(cfg)),
        ("signals.digest", "bool", False,
         "複数候補をダイジェストにまとめて送る", _signals_on),
        ("signals.digest_interval_h", "num", None,
         "ダイジェストの間隔・時間（空欄=既定）", _signals_on),
        ("signals.self_reaction_response", "bool", False,
         "自分の承知・完了スタンプが付いた依頼を未応答の候補から外しますか？", None),
        ("urgency_escalation.mode", "choice:off,shadow,on", "off",
         "緊急度が高い投稿の再確認通知を使いますか？", None),
        ("urgency_escalation.room_cooldown_min", "reqnum", None,
         "同じ送り先へ再確認通知を続けて送らない時間（分）", _urgency_on),
        ("signals.self_organizations", "csv", None,
         "自施設名・カンマ区切り（空欄=MCSプロフィールから自動検出）",
         None),
        ("signals.self_professions", "csv", None,
         "自職種・カンマ区切り（同上）", None),
        ("signals.request_targets", "csv", None,
         "依頼先として数える宛名（空欄可）", None),
        ("signals.med_exclude_names", "csv", None,
         "薬剤判定から除外する語・カンマ区切り（空欄可）", None),
    ]),
    ("更新と保守", [
        ("update.mode", "choice:off,notify,auto", "off",
         "新しい版が出たときの扱いを選んでください", None),
        ("auto_recovery.enabled", "bool", True,
         "止まった処理や通知の自動復旧を使いますか？", None),
        ("drug_info_watch", "bool", True,
         "公開されている薬情報の更新を定期的に確認しますか？", None),
    ]),
    ("外部サービスによる追加解析", [
        ("semantic.mode", "choice:auto,off,shadow,assist,enforce", "auto",
         "auto=意味解析をこのMacのAIで実行し、Jevのキーがあれば外部Jevでも確認します。"
         "off=使わない / shadow=比較用 / assist=解析結果を使用 / enforce=承認済みの通知判断に使用", None),
        ("semantic.project_ids", "intlist", None,
         "対象プロジェクトID・カンマ区切り（autoで未指定なら全対象、手動有効化時は必須）",
         _semantic_on),
        ("semantic.extract_qc", "choice:off,annotate", "off",
         "抽出結果への Jev 監査注記", _semantic_on),
        ("semantic.daily_request_budget", "int", None,
         "Jev要求の1日上限（再試行込み、空欄=auto時10000・手動mode時0、最大10000、0=送信停止）", _semantic_on),
    ]),
]


# on/off item -> (short name, what the feature does): the explanation is shown above
# the question, and the name in the per-section list before saving.
FEATURES = {
    "notify.lineworks.project_ids_auto": ("LINE WORKSの対象の自動解決",
        "配信・操作を許可する患者グループを、公開済みの対象範囲の記録から自動で決めます。オフでは上で入力したIDだけを使います。"),
    "notify.slack.project_ids_auto": ("Slackの対象の自動解決",
        "閲覧・操作を許可する患者グループを、公開済みの対象範囲の記録から自動で決めます。オフでは次の項目でIDを指定します。"),
    "notify.discord.project_ids_auto": ("Discordの対象の自動解決",
        "閲覧・操作を許可する患者グループを、公開済みの対象範囲の記録から自動で決めます。オフでは次の項目でIDを指定します。"),
    "notify.card_thread": ("患者ごとのスレッド",
        "患者ごとにスレッドを作り、投稿の本文と添付をその中にまとめます。オフでは通知がチャンネルに直接並びます。"),
    "notify.reply_cards": ("返信ごとのカード（Discord）",
        "Discordで、後から届いた返信を1件ずつ別のカードにして元の投稿のスレッドに表示します。オフでは1枚のカードにまとめます。"),
    "notify_all_replies": ("既読の返信も通知",
        "MCSですでに既読の返信も、新しく取り込んだときに通知します。"
        "オフでも、通知する期間（何時間前まで）を設定している場合は、期間内に新しく取り込んだ投稿を既読でも通知します。"),
    "periodic_summary.enabled": ("まとめ配信",
        "決めた時刻ごとに新着を1通にまとめ、専用の送り先へ配信します。薬局に関係する内容・入院・ご逝去の連絡は患者名と要約を含みます。"),
    "periodic_summary.morning_brief": ("朝のまとめ配信への同梱",
        "朝の最初のまとめ配信に、要対応と本日訪問の注意点を同梱します。オフでは朝も新着だけを配信します。"),
    "periodic_summary.morning_brief_suppress_digest": ("単独の朝のまとめ通知を控える",
        "朝のまとめ配信に同梱できた日は、単独の朝のまとめ通知を送りません。オフでは両方を送ります。"),
    "daily_digest.enabled": ("朝のまとめ通知",
        "毎朝1回、1日分の動きを件数とIDの一覧にして通知先へ送ります。"),
    "daily_digest.include_names": ("朝のまとめに患者名",
        "朝のまとめの一覧に患者名を添えます。オフではIDだけを載せます。"),
    "daily_digest.compact_with_periodic": ("朝のまとめの重複整理",
        "まとめ配信を使う日は、朝のまとめから新着の重複を省き、まとめ配信への1行の案内だけを残します。オフでは従来どおり両方を表示します。"),
    "daily_digest.skip_when_quiet": ("静かな朝は送信を省略",
        "要対応も新着もない朝は、朝のまとめを送りません。オフでは内容がなくても毎朝送ります。"),
    "self_posts": ("自分の投稿の取込み",
        "自分がMCSに投稿した内容も保存と通知の対象にします。"),
    "metadata_shadow": ("スタンプの再取得",
        "投稿に付いたスタンプを定期的に取り直して保存します。保存するだけで、画面や通知には出しません。"
        "未読のまま取得できることを確かめた環境でだけオンにします。"),
    "metadata_refresh_publish": ("再取得したスタンプの表示",
        "取り直したスタンプの結果を、カードや朝のまとめの表示に反映します。スタンプの再取得がオンのときに働きます。"),
    "metadata_actors": ("スタンプを押した人の表示",
        "スタンプを押した人の氏名・所属・職種を取得してスレッドに表示します。氏名は期限を設けずに保存します。"
        "スタンプの再取得がオンのときに働きます。"),
    "clinical_metadata": ("登録薬剤・検査値の取得",
        "MCSに登録されている薬剤・検査項目・観測値を取得して保存します。既読にする操作は行いません。"),
    "deep_history": ("初回の過去投稿の取込み",
        "初回に過去の投稿をさかのぼって保存し、検索や患者ごとのまとめに使えるようにします。"),
    "discover_archived": ("アーカイブ済み患者の取込み",
        "MCSでアーカイブ済みの患者グループも収集の対象にします。"),
    "signals.notify": ("確認が必要な候補の表示",
        "返信のない依頼など、確認が必要そうな内容の候補を通知カードに表示します。カード通知を使う場合に選べます。"),
    "signals.digest": ("候補のまとめ通知",
        "候補が複数あるとき、1件ずつではなく1つの通知にまとめて送ります。"),
    "signals.self_reaction_response": ("自分のスタンプで依頼を対応済みに",
        "依頼の投稿に自分の「承知」「完了」スタンプが付いていたら、返信がなくても未応答の候補から外します。"
        "スタンプを取得できた投稿だけが対象です。"),
    "update.mode": ("新しい版の扱い",
        "新しい版が公開されたときに、何もしないか、知らせるだけか、自動で適用するかを選びます。"
        "自動更新の同意を登録済みのMacでは、自動の適用はその同意に従い、ここでは変わりません"
        "（止めるときは mcs update auto-disable）。"),
    "stamps.enabled": ("MCSへのスタンプ送信",
        "通知カードの操作でMCSの投稿へスタンプを送れるようにします。送信のたびに操作者本人の操作と承認の記録が必要です。"),
    "attachment_ocr.enabled": ("添付の文字読取り（OCR）",
        "添付された画像やPDFの文字をこのMacの中で読み取り、原資料として保存します。"),
    "extract.patient_context.enabled": ("患者コンテキストの作成",
        "患者ごとに、これまでの投稿と添付をまとめた「患者コンテキスト」をこのMacで作ります。外部AIの利用を設定している場合は、外部AIでも作成が進みます。"),
    "extract.patient_context.publication": ("患者コンテキストの表示",
        "作成した患者コンテキストを、その患者を閲覧できる人に表示します。オフでは作成だけ行い、表示しません。"),
    "extract.patient_state_context": ("以前の報告を読取りの参考に",
        "同じ患者の以前の報告を、新しい投稿を読み取るときの参考情報として渡します。読み取りは通常このMacのAIで行います。"
        "保存済み投稿の再抽出に外部AIを使う期間を設定している場合は、参考情報も本文と一緒にその外部AIへ送ります。"),
    "urgency_escalation.mode": ("緊急投稿の再確認通知",
        "緊急度が高いと判定された投稿に反応がないとき、時間をおいて再確認の通知を送ります。"
        "「記録だけ」では通知を送らずに判定の記録だけを残します。"
        "通知するには LINE WORKS のカード通知か、Slack・Discord のカード通知とスレッドが必要です。"),
    "drug_info_watch": ("薬情報の更新確認",
        "添付文書など、公開されている薬情報が更新されていないかを定期的に確認します。患者の投稿本文は送りません。"),
    "auto_recovery.enabled": ("自動復旧",
        "常駐処理の再起動や通知の修復を、安全を確認できた場合に限り自動で行います。"),
}

# The on/off features the recommended course also asks about; the detailed course asks every item.
RECOMMENDED_FEATURES = frozenset({
    "notify.reply_cards", "daily_digest.enabled", "signals.notify", "stamps.enabled",
    "update.mode"})
# Features whose recommended value is the runtime default: keeping it on an unset
# item stores nothing, so a later release that changes the default still applies.
FOLLOWS_RELEASE_DEFAULT = frozenset({
    "notify.reply_cards", "daily_digest.enabled", "signals.notify",
    "signals.self_reaction_response", "stamps.enabled", "attachment_ocr.enabled",
    "periodic_summary.enabled", "periodic_summary.morning_brief",
    "periodic_summary.morning_brief_suppress_digest",
    "daily_digest.compact_with_periodic", "daily_digest.skip_when_quiet",
    "extract.patient_context.enabled", "extract.patient_context.publication",
    "extract.patient_state_context", "urgency_escalation.mode", "update.mode",
    "auto_recovery.enabled", "drug_info_watch"})

# A block a config still keeps under its earlier name is read and written under that name, as the runtime does.
_LEGACY_BLOCKS = {"extract.patient_context": "extract.patient_context_nightly"}


def stored_key(cfg: dict, key: str) -> str:
    """The key this config keeps the item under: the earlier block name while only that block exists, else the key."""
    for block, legacy in _LEGACY_BLOCKS.items():
        if key.startswith(block + ".") and not has_key(cfg, block) and has_key(cfg, legacy):
            return legacy + key[len(block):]
    return key


def get_key(cfg: dict, dotted: str):
    cur = cfg
    for part in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def has_key(cfg: dict, dotted: str) -> bool:
    cur = cfg
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False
        cur = cur[part]
    return True


def set_key(cfg: dict, dotted: str, val):
    if dotted == "semantic.mode" and val == "auto":
        val = UNSET
    parts = dotted.split(".")
    if val is UNSET:
        chain = [cfg]
        for p in parts[:-1]:
            nxt = chain[-1].get(p)
            if not isinstance(nxt, dict):
                return
            chain.append(nxt)
        if parts[-1] not in chain[-1]:
            return
        del chain[-1][parts[-1]]
        # A block this removal leaves empty goes too: a bare notify.slack {}
        # is rejected at save, so going back must not leave one behind.
        for depth in range(len(parts) - 1, 0, -1):
            if chain[depth]:
                break
            del chain[depth - 1][parts[depth - 1]]
        return
    cur = cfg
    for p in parts[:-1]:
        nxt = cur.get(p)
        if not isinstance(nxt, dict):
            nxt = cur[p] = {}
        cur = nxt
    cur[parts[-1]] = val


# Items whose validator rule compares them with an item answered earlier: the
# later answer is judged together with those earlier ones, and the mismatch the
# validator reports under their key is shown for the later answer.
# Items whose validator reports a bad value under the block name rather than the item key.
_REPORTED_UNDER_BLOCK = {"attachment_ocr.executable", "urgency_escalation.room_cooldown_min"}
_CHECKED_WITH_EARLIER = {
    "notify.lineworks.channel_id": ("notify_target", "notify_system_target"),
    # The @everyone role id equals the server id, so a role is judged against it.
    "notify.discord.allowed_role_ids": ("notify.discord.guild_id",),
    # The re-check notice needs a place to go: card threads or LINE WORKS.
    "urgency_escalation.mode": ("notify.card_thread",),
    "urgency_escalation.room_cooldown_min": ("urgency_escalation.mode",),
    "periodic_summary.morning_brief_suppress_digest": ("periodic_summary.morning_brief",),
}


def item_problem(cfg: dict, key: str, value) -> str | None:
    """Return why this answer alone is invalid, or None when it can be accepted.

    Only the answered item is judged, on an otherwise empty config that keeps the
    runtime mode and the notification format chosen earlier (items such as
    signals.notify are valid only together with it), plus the earlier items it
    must agree with, so nothing that depends on items asked later is rejected
    here. The full validation before saving still covers the other combinations."""
    from mcs_config import validate_config
    unanswered = value is UNSET or value is None
    if key == "stamps.enabled" and value is True and has_key(cfg, key):
        # Only an explicit true needs the account id; the unset default and false are always accepted.
        import mcs_account
        if mcs_account.account_user_id(cfg) is None:
            return ("MCSアカウントのユーザーIDが未設定のため、オンを保存できません。"
                    "いいえを選ぶか、MCSへのログイン設定でユーザーIDを登録してから設定してください。")
    if key == "update.mode" and value == "auto" and value != get_key(cfg, key) and _update_consent_managed():
        return ("このMacの自動更新は、登録した同意で管理しています。ここでは自動の適用を選べません。"
                "知らせるだけにするか、mcs update の自動更新の手順で同意を確認してください。")
    if key == "notify_target" and (
            value == "slack:new"
            or unanswered and get_key(cfg, "notify.interactive") == "slack"):
        return None  # the Slack setup creates the patient channel after confirmation
    probe = {}
    if "runtime_mode" in cfg:
        probe["runtime_mode"] = cfg["runtime_mode"]
    if has_key(cfg, "notify.interactive"):
        probe["notify"] = {"interactive": get_key(cfg, "notify.interactive")}
    group, _, leaf = key.partition(".")
    if group == "notify" and leaf.split(".")[0] in ("slack", "discord"):
        # The scope checks run only for the active transport, and an empty
        # project list is valid while the scope resolves projects automatically.
        transport = leaf.split(".")[0]
        probe["notify"] = {"interactive": transport}
        if get_key(cfg, f"notify.{transport}.project_ids_auto") is True:
            probe["notify"][transport] = {"project_ids_auto": True}
    related = _CHECKED_WITH_EARLIER.get(key, ())
    for earlier in related:
        if has_key(cfg, earlier):
            set_key(probe, earlier, get_key(cfg, earlier))
    if not unanswered:
        set_key(probe, key, value)
    for error in validate_config(probe)[0]:
        if error == f"必須の設定項目がありません: {key}":
            return "必須項目です。値を入力してください。"
        if error.startswith(key + ":"):
            return error[len(key) + 1:].strip()
        if error.startswith(key + " "):   # a rule on one value, such as urgency_escalation.mode "on"
            return error
        if any(error.startswith(earlier + ":") for earlier in related):
            return error
        if key in _REPORTED_UNDER_BLOCK and error.startswith(group + ":"):
            return error[len(group) + 1:].strip()
        # The semantic validator reports every item as "semantic: ...（詳細: config: semantic_<item>_invalid）".
        if group == "semantic" and error.startswith("semantic:") and f"semantic_{leaf}_invalid" in error:
            return error[len("semantic:"):].strip()
    return None


def _fmt(v) -> str:
    if type(v) is bool:
        return "オン" if v else "オフ"
    if isinstance(v, list):
        return ",".join(str(x) for x in v)
    return str(v)


def parse_answer(kind: str, raw: str):
    """Typed answer -> (ok, value|error message)."""
    if kind in ("req", "opt"):
        return True, raw
    if kind == "bool":
        v = raw.lower()
        if v in ("y", "yes", "1", "true", "on", "はい", "オン"):
            return True, True
        if v in ("n", "no", "0", "2", "false", "off", "いいえ", "オフ"):
            return True, False
        return False, "1（はい）か 2（いいえ）で答えてください（y / n も使えます）"
    if kind == "int":
        try:
            return True, int(raw)
        except ValueError:
            return False, "整数で入力してください"
    if kind in ("num", "reqnum"):
        try:
            v = float(raw)
        except ValueError:
            return False, "数値で入力してください"
        if positive_number_problem(v) is not None:
            return False, "0より大きく10億以下の有限の数値で入力してください"
        return True, int(v) if v == int(v) else v
    if kind in ("csv", "reqcsv", "intlist", "reqintlist"):
        parts = [x.strip() for x in raw.split(",") if x.strip()]
        if kind.startswith("req") and not parts:
            return False, "1件以上の値をカンマ区切りで入力してください"
        if "intlist" in kind:
            try:
                return True, [int(x) for x in parts]
            except ValueError:
                return False, "整数をカンマ区切りで入力してください"
        return True, parts
    if kind.startswith("choice:"):
        opts = kind.split(":", 1)[1].split(",")
        if raw in {str(i) for i in range(1, len(opts) + 1)}:
            raw = opts[int(raw) - 1]
        return ((True, raw) if raw in opts
                else (False, "表示された番号、または次の値で入力: " + ", ".join(opts)))
    return True, raw


_CHOICE_LABELS = {
    "recommended": "必要な項目だけ設定する（わからない場合はこちら）",
    "detailed": "すべての設定を一つずつ確認する",
    "hermes": "Hermes と連携する（Hermes を導入済みの方）",
    "standalone": "MCS だけで動かす（Hermes が不要）",
    "notify.interactive=off": "カードを使わない（文字だけの通知）",
    "update.mode=off": "新しい版を確認しない",
    "update.mode=notify": "新しい版が出たら知らせる（適用は手動）",
    "update.mode=auto": "新しい版を自動で適用する（提供元を信頼できる場合だけ）",
    "urgency_escalation.mode=shadow": "記録だけ（通知は送らない）",
    "urgency_escalation.mode=on": "再確認の通知を送る",
    "off": "使わない", "slack": "Slack のカード通知（通知を使う場合の推奨）",
    "discord": "Discord のカード通知", "lineworks": "LINE WORKS のカード通知",
    "auto": "キーがあれば自動で追加解析を使用する",
    "assist": "外部サービスへ送信して解析結果を使用する",
    "shadow": "外部サービスへ送信して結果を記録する",
    "enforce": "外部サービスへ送信して判定に使う",
    "annotate": "外部サービスの検査結果を付ける",
    "follow": "既定に従う（版の既定が変われば追従します）",
    "show": "案内を表示する",
    "omit": "案内を省略する（今後の既定変更でも表示しません）",
}


def _choice_label(key: str, option: str) -> str:
    """The label for this item's option, else the label shared by every item."""
    return _CHOICE_LABELS.get(f"{key}={option}") or _CHOICE_LABELS.get(option, option)


# optional feature -> (what the guidance is about, where it is explained)
OPTIONAL_FEATURES = {
    "csdc": ("CSDC（状態監視・遠隔支援）のセットアップ案内", "docs/guides/SDC_SELF_MONITORING.md"),
}


def ask(key: str, kind: str, default, desc: str, cur, present=False, *, allow_back=False):
    """One wizard item. Returns the value to store, or UNSET.
    `present`: the key exists in cfg (so cur=None is an explicit null)."""
    eff = cur if cur is not None else default
    # explicit null on a required item is a valid stored value (e.g.
    # semantic.project_ids: null = all projects) — Enter keeps it
    keep_null = present and cur is None and key == "semantic.project_ids"
    marks = []
    default_label = "初期値" if key == "notify.interactive" else "推奨"
    def label(value):
        return ("はい" if value else "いいえ") if kind == "bool" and isinstance(value, bool) else _fmt(value)
    value_label = label(eff)
    if keep_null:
        marks.append("現在: null（全対象）")
    if cur is not None:
        marks.append(f"現在: {value_label}")
        if default is not None and not kind.startswith(("req", "choice:")):
            marks.append(f"{default_label}: {label(default)}")
    elif eff is not None:
        marks.append(f"{default_label}: {value_label}（Enter で選択）")
    if kind == "bool":
        marks.append("1=はい / 2=いいえ")
    elif kind.startswith("choice:"):
        print(f"\n  {desc}")
        for number, option in enumerate(kind.split(":", 1)[1].split(","), 1):
            label = _choice_label(key, option)
            suffix = "（現在の設定・Enter で保持）" if option == cur else (
                f"（{default_label}・Enter で選択）" if cur is None and option == default
                else f"（{default_label}）" if option == default else "")
            if option == cur == default:
                suffix = f"（現在の設定・{default_label}・Enter で保持）"
            print(f"    {number}. {label}{suffix}")
        marks.append("番号または設定名")
    if cur is not None and kind in ("opt", "num", "csv", "intlist"):
        marks.append("`-` で削除")
    question = "番号を選んでください" if kind.startswith("choice:") else desc
    prompt = (f"  {question}\n    設定項目: {key}"
              + (f" [{' / '.join(marks)}]" if marks else "") + ": ")
    while True:
        try:
            raw = input(prompt).strip()
            raw.encode("utf-8")
        except UnicodeError:
            print("    読み取れない文字が含まれています。もう一度入力してください。")
            continue
        if allow_back and (raw.lower() in ("b", "back") or raw == "戻る"):
            return BACK
        if raw.lower() in ("q", "quit", "中止"):
            raise KeyboardInterrupt
        if raw in ("?", "わからない"):
            if key in ("notify_target", "notify_system_target"):
                print("    Slack は投稿先チャンネルを開き、チャンネル名 → 詳細の最下部でIDを確認します。"
                      "\n    slack: に続けてそのIDを入力します（入力形式の例: slack:C0123456789）。"
                      "\n    新しいSlackチャンネルを患者情報の送り先に作る場合は slack:new と入力します。"
                      "\n    Discord / LINE WORKS は担当者に通知先のIDを確認してください。"
                      "\n    手順: docs/guides/EASY_SETUP.md、詳しいIDの調べ方: docs/guides/INSTALLATION.md")
            if kind.startswith("req") and eff is None:
                print("    この項目は施設ごとに異なるため、自動で決められません。"
                      "管理者に確認してください。q で保存せず中止できます。")
                continue
            print("    Enter で現在の設定を保持します。未設定なら表示された推奨設定を使います。")
            continue
        if not raw:
            if keep_null:
                return None
            if kind.startswith("req") and eff is None:
                print("    必須項目です — 値を入力してください。わからない場合は ?、中止は q。")
                continue
            return eff if eff is not None else UNSET
        if raw == "-" and cur is not None and not kind.startswith("req"):
            return UNSET
        ok, val = parse_answer(kind, raw)
        if ok:
            return val
        print(f"    {val}")


def wizard(cfg: dict):
    """Walk every config key in sections — Enter accepts the shown
    current/default value, so a beginner can step through safely.
    Recommended setup skips advanced items while retaining existing values.
    Items whose feature is off are skipped via their gate. ``b`` backs up
    one answered item and restores the config as it was before that answer."""
    print("\nMCS の設定を順番にご案内します。番号を入力して Enter を押してください。"
          "\n空欄で Enter を押すと、現在の設定を保持します。未設定なら推奨設定を使います。"
          "\n1つ前の項目へ戻るときは b、説明は ?、中止は q または Ctrl+C です。"
          "\n必須のIDは施設の管理者に確認してください。"
          "\n総数はここで入力する設定項目の質問部分だけの段階数です。通知形式などを変えると増減します。"
          "\nこの後にも追加機能の選択、保存前の確認、必要に応じた辞書・接続設定、診断があります。")
    detailed = ask("setup_detail", "choice:recommended,detailed", "recommended",
                    "設定の進め方", None) == "detailed"
    basic = {"mcs_login_id", "notify_target", "notify_system_target",
             "notify.interactive", "self_posts", "deep_history",
             "notify.card_thread", "signals.digest"} | RECOMMENDED_FEATURES
    # A standalone secondary transport also needs a channel for system notices.
    # Enabling patient cards later gives that same setting a different purpose.
    previous_system_key = None
    previous_system = cfg.get("notify_system_target")
    if isinstance(previous_system, str) and previous_system != cfg.get("notify_target"):
        transport, _, channel = previous_system.partition(":")
        if transport in ("slack", "discord") and channel and get_key(cfg, "notify.interactive") != transport:
            key = f"notify.{transport}.channel_id"
            if get_key(cfg, key) == channel:
                previous_system_key = key
                basic.add(key)
    if not detailed and cfg.get("runtime_mode") in ("hermes", "standalone"):
        # the installer already built this runtime; switching it here alone
        # would leave the jobs and connections on the other one
        print(f"\n  実行方法: {_CHOICE_LABELS[cfg['runtime_mode']]}（導入時に選択済み）"
              "\n  変更する場合は、導入コマンドを --mode を付けて実行し直します。")
    else:
        basic.add("runtime_mode")
    sections = [(title, [item for item in items if detailed or item[0] in basic
                        or item[1].startswith("req")
                        or item[0].endswith(("project_ids", "project_ids_auto", "allowed_role_ids"))])
                for title, items in WIZARD]
    entries = [(title, item) for title, items in sections for item in items]

    def visible(item):
        return item[4] is None or item[4](cfg)

    last_title = None
    history = []
    index = 0
    while index < len(entries):
        title, (key, kind, default, desc, when) = entries[index]
        if when is not None and not when(cfg):
            index += 1
            continue
        if title != last_title:
            visited = {entries[pos][0] for pos, *_ in history}
            step = len(visited | {title})
            total = len(visited | {section for section, item in entries[index:] if visible(item)})
            print(f"\n【手順 {step}】{title}（現在の選択では全{total}段階）")
            if not detailed:
                print("  質問しない設定は現在の値を保持し、未設定ならその版の既定に従います。")
            last_title = title
        if key == "semantic.project_ids" and get_key(cfg, "semantic.mode") in ("shadow", "assist", "enforce"):
            kind = "reqintlist"
        stored = stored_key(cfg, key)
        old_present = has_key(cfg, stored)
        old_value = copy.deepcopy(get_key(cfg, stored))
        current, present = old_value, old_present
        if key == previous_system_key and key == f"notify.{get_key(cfg, 'notify.interactive')}.channel_id":
            current, present = None, False
        if key in ("notify.slack.channel_id", "notify.discord.channel_id") and current is None:
            transport = key.split(".")[1]
            patient_target = cfg.get("notify_target")
            targets = [patient_target]
            if get_key(cfg, "notify.interactive") != transport and patient_target not in (None, "", "slack:new"):
                targets.append(cfg.get("notify_system_target"))
            for target in targets:
                if isinstance(target, str) and target.startswith(transport + ":"):
                    channel = target.partition(":")[2]
                    if ((transport == "slack" and re.fullmatch(r"[CGD][A-Z0-9]+", channel))
                            or (transport == "discord" and channel.isdecimal()
                                and any(c != "0" for c in channel))):
                        default = channel
                        break
        if key in FEATURES:
            print(f"\n  ［{FEATURES[key][0]}］{FEATURES[key][1]}")
        while True:
            answer = ask(stored, kind, default, desc, current, present, allow_back=True)
            if answer is BACK:
                if not history:
                    print("    これ以上前の項目はありません。")
                    continue
                # Restore the whole earlier structure in place: undoing only the
                # answered key would also drop a block that was already empty
                # before it, which changes which block the runtime reads.
                index, before = history.pop()
                cfg.clear()
                cfg.update(before)
                break
            if key in ("notify.slack.project_ids", "notify.discord.project_ids") \
                    and cfg.get("runtime_mode") == "standalone":
                transport = key.split(".")[1]
                automatic = get_key(cfg, f"notify.{transport}.project_ids_auto") is True
                if not automatic and (answer is UNSET or answer == []):
                    print("    自動解決がオフのため、1件以上のプロジェクトIDを入力してください。")
                    continue
            problem = item_problem(cfg, stored, answer)
            if problem:
                print(f"    {problem}")
                continue
            history.append((index, copy.deepcopy(cfg)))
            if key in FOLLOWS_RELEASE_DEFAULT and not old_present and answer == default:
                answer = UNSET
            set_key(cfg, stored, answer)
            index += 1
            break
    return len({entries[pos][0] for pos, *_ in history}) + 1

def wizard_optional_features(cfg: dict, *, interactive: bool | None = None) -> None:
    """Choose per optional feature whether its setup guidance follows the release default.

    Only the guidance choice is stored; registration, consent, keys and sending
    stay with their own steps. Choosing the default removes the explicit key so a
    later release that changes the default applies. Without a terminal the current
    choice is only shown and nothing is written."""
    import sys
    from mcs_config import OPTIONAL_FEATURE_DEFAULTS
    if interactive is None:
        interactive = sys.stdin.isatty()
    current_all = cfg.get("optional_features")
    for name, (label, guide) in OPTIONAL_FEATURES.items():
        current = current_all.get(name) if isinstance(current_all, dict) else None
        current = current if type(current) is bool else None
        default = "表示" if OPTIONAL_FEATURE_DEFAULTS[name] else "省略"
        state = {None: "既定に従う", True: "案内を表示する", False: "案内を省略する"}[current]
        print(f"\n【任意機能】{label}（説明: {guide}）"
              f"\n  この版の既定: 案内を{default}。現在の選択: {state}。"
              "ここで選ぶのは案内の表示だけで、登録・同意・送信は行いません。")
        if not interactive:
            print("  変更する場合は端末で mcs setup features（PATH未設定なら ~/.local/bin/mcs setup features）を実行してください。")
            continue
        choice = ask(f"optional_features.{name}", "choice:follow,show,omit", "follow",
                     label, {None: None, True: "show", False: "omit"}[current])
        values = cfg.get("optional_features")
        values = dict(values) if isinstance(values, dict) else {}
        if choice == "show":
            values[name] = True
        elif choice == "omit":
            values[name] = False
        else:
            values.pop(name, None)
        if values:
            cfg["optional_features"] = values
        else:
            cfg.pop("optional_features", None)


def offer_sdc_enrollment(cfg: dict) -> None:
    """Offer optional monitoring only after core setup has saved its configuration."""
    from pathlib import Path
    from adapters.sdc.protocol import endpoint
    from adapters.sdc import provision
    from adapters.sdc.storage import Store
    import sdc_cli

    settings = cfg.get('sdc', {})
    root = settings.get('state_root') if isinstance(settings, dict) else None
    try:
        with Store(root) as store:
            if provision.monitor_endpoint(store) is not None:
                from time import time
                if not provision.status(store, now_ms=int(time() * 1000))['registration_started']:
                    print('状態監視の配布は保存済みですが、登録は保留しています。本体設定は保存済みです。'
                          '同じ --state-root と --import-provision FILE でConsoleの内容を再確認し、'
                          '--confirm-human・--reason を指定して再承認した後、同じ操作内で登録へ進んでください。'
                          '顧客の登録は --customer も指定します。')
                    return
            endpoint(store.read('endpoint.json'))
            selected = store.root
            kind = 'customer' if store.customer else ('self' if store.read('credential', {}) or store.read('state.json', {}) else 'new')
    except (OSError, ValueError, TypeError):
        print('任意の状態監視は未設定です。信頼済みの送信先が未配置か確認できません。'
              '本体設定は保存済みです。新規導入は導入担当が mcs connect --prepare-provision-root で専用領域を準備し、'
              '認証済みConsoleから受け取ったmonitor配布を --import-provision で確認・保存した後に登録できます。'
              '各操作には同じ --state-root を指定し、保存には --confirm-human と --reason が必要です。既存領域や復元元は作り直しません。')
        return
    print('任意の状態監視: 版とプロセス状態だけを中央へ送ります。患者情報・投稿本文は送りません。'
          '登録コードと管理者の承認が必要です。登録時に送信内容を別途確認します。')
    try:
        argv = ['connect', '--state-root', str(Path(selected))]
        if kind == 'new':
            choice = input('状態監視をどの用途で登録しますか？ 1: 顧客として登録（Keychain保存） / 2: 自社検証として登録 / 3: 今は登録しない [3]: ').strip()
            if choice == '1':
                kind = 'customer'
            elif choice != '2':
                return
        elif input('現在の登録用途を保持して状態監視の登録へ進みますか？ 1: 進む / 2: 今はしない [2]: ').strip() != '1':
            return
        if kind == 'customer':
            # A menu choice is not the credential-change confirmation; the operator gives it explicitly.
            import shlex
            print('本体設定は保存済みです。顧客の状態監視の登録は保留しています（Keychainへの保存は本人の明示確認が必要です）。'
                  '次の操作で登録を再開してください。登録コードは実行時に入力します: '
                  'mcs connect --customer --state-root ' + shlex.quote(str(Path(selected)))
                  + " --confirm-human --reason '<秘密を含まない半角の理由>'")
            return
        result = sdc_cli.main(argv)
    except (EOFError, KeyboardInterrupt):
        result = 1
    if result:
        print('状態監視の登録は未完了です。同意記録と本体設定は保持します。mcs connect で再開できます。')


def _stamps_waiting(cfg):
    """Why stamp sending, switched on, still sends nothing; None once stamp_write would send."""
    import mcs_account
    import stamp_write
    if stamp_write.enabled(cfg):
        return None
    if mcs_account.account_user_id(cfg) is None:
        return "MCSアカウントのユーザーIDを設定するまで送信しません"
    return "今の通知先の操作者を設定するまで送信しません"


# A feature that is on in the settings but waits for another condition: what it still waits for, or None.
_TAKES_EFFECT_WHEN = {"stamps.enabled": _stamps_waiting}


def feature_summary(cfg: dict) -> list[str]:
    """One line per wizard section: each on/off feature that applies, its value and the recommended one."""
    def shown(key, kind, value):
        if value is None:
            return "未設定（その版の既定）"
        if kind.startswith("choice:"):
            return _choice_label(key, value)
        return "オン" if value is True else "オフ" if value is False else _fmt(value)

    lines = []
    for title, items in WIZARD:
        parts = []
        for key, kind, default, _desc, when in items:
            if key not in FEATURES or when is not None and not when(cfg):
                continue
            stored = stored_key(cfg, key)
            value = get_key(cfg, stored) if has_key(cfg, stored) else (
                default if key in FOLLOWS_RELEASE_DEFAULT else None)
            waiting = (_TAKES_EFFECT_WHEN[key](cfg)
                       if key in _TAKES_EFFECT_WHEN and value is True else None)
            parts.append(f"{FEATURES[key][0]}: {shown(key, kind, value)}"
                         + (f"（{waiting}）" if waiting else "")
                         + f"（推奨: {shown(key, kind, default)}）")
        if parts:
            lines.append(f"  ［{title}］" + " / ".join(parts))
    return lines


def confirm_save(cfg: dict, *, plugin_profile, key_presence=None, new_installation=False) -> bool:
    """Show the selected destinations and writes; require an explicit answer before saving.

    ``new_installation``: this save publishes the first config, which also
    writes the pending facility review record (setup_config_snapshot), so the
    preview applies that pending review instead of today's missing record."""
    import external_transfer
    import stamp_write
    import local_llm
    import semantic_policy
    from semantic_policy import semantic_config
    import cloud_policy
    import cloud_profile_contract
    import provider_registry

    def shown(value):
        if value is None or value == "":
            return "未設定"
        return re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(value))[:300]

    ntf = cfg.get("notify") or {}
    mode = cfg.get("runtime_mode", "hermes")
    interactive = ntf.get("interactive", "off")
    scope = ntf.get(interactive) or {}
    digest = cfg.get("daily_digest") or {}
    def transfer_status():
        state = external_transfer.status()
        return external_transfer.PENDING if new_installation and state["state"] == "not_required" else state
    jev_key = (semantic_policy.runtime_key_present(cfg, None) if key_presence is None
               else key_presence.get("jev") is True)
    semantic, _ = semantic_config(cfg, key_present=jev_key, transfer_status=transfer_status)
    jev_held = semantic_policy.review_held(cfg.get("semantic"), jev_key, transfer_status)
    if key_presence is None:
        from mcs_util import private_env_problem
        key_presence = {name: private_env_problem(module.KEY_ENV) is None
                        for name, module in provider_registry.PROVIDER_MODULES.items()}
    # The runtime's own choice (keys and facility review), so the preview names where data goes.
    cloud, _, cloud_held = cloud_policy.select_settings(
        cfg, lambda name: key_presence.get(name) is True, transfer_status)
    provider = cloud["provider"]
    cloud_key = key_presence.get(provider) is True
    print("\n【保存前の確認】設定した送り先と、この後に保存する内容を確認してください。"
          "\n  ここで中止すると、今回の設定・認証情報・辞書は保存しません。")
    import notify_sender
    system_target = notify_sender.target(cfg, 'run_failed')
    print(f"  実行方法: {shown(mode)}"
          f"\n  通常通知先: {shown(cfg.get('notify_target'))}"
          f"\n  動作状況・エラー通知先: {shown(system_target) if system_target else 'なし'}")
    if mode == "hermes":
        print("  通知送信に使うHermes設定名: "
              + shown(cfg.get("notify_bot_profile") or "未指定（実行環境の既定を使用）"))
    print("  通知する情報: 患者名・施設、投稿者・日時、要約・投稿本文・送信対象の添付。"
          "通知先の参加者が閲覧できるため、送り先を確認してください。")
    if interactive in ("slack", "discord", "lineworks"):
        print(f"  ボタン付き通知: {shown(interactive)} / 接続設定名 {shown(scope.get('profile'))}"
              f" / チャンネルID {shown(scope.get('channel_id'))}")
    else:
        print("  ボタン付き通知: 使いません（文章のみの通知）")
    if digest.get("enabled") is True:
        print("  朝のまとめ通知: 有効 / 一覧の患者名: "
              + ("表示する" if digest.get("include_names") is True else "表示しない"))
    else:
        print("  朝のまとめ通知: 無効")
    print("  機能のオン・オフ（ジャンル別。かっこ内は推奨）:")
    for line in feature_summary(cfg):
        print("  " + line)
    summary = cfg.get("periodic_summary") or {}
    if summary.get("enabled") is True:
        print("  まとめ配信: 有効（患者名と要約を含みます） / 専用の送り先: "
              + ("Slackに専用チャンネル #mcs-matome を作成" if summary.get("target") == "slack:new"
                 else shown(summary.get("target") or "なし（記録だけ残す）")))
    else:
        print("  まとめ配信: 無効")
    endpoint, _model = local_llm.resolve(cfg)
    print("  通常の要約・抽出: このMacのAIで処理します。接続先: "
          + shown(endpoint))
    scope_policy, _ = semantic_policy.jev_scope_policy(cfg)
    project_scope = "全対象" if scope_policy["project_ids"] is None else shown(scope_policy["project_ids"])
    features = ("mode", "summary_mode", "loop_mode", "extract_qc")
    local_judge = semantic["judge"] == "local"
    active_features = (semantic["summary_mode"] != "off" or semantic["loop_mode"] != "off"
                       or semantic["extract_qc"] != "off")
    active_mode = semantic["mode"] != "off"
    if semantic_policy.primary_verdicts_consumed(semantic):
        print(f"  意味解析: 対象プロジェクト {project_scope} の投稿本文をこのMacのAIで解析します。")
    if local_judge and active_mode and active_features:
        print(f"  ローカルJev形式追加解析: 対象プロジェクト {project_scope} の投稿本文を、"
              "機能ごとの許可条件がそろった場合にこのMacのAIで評価します。TypeSafeへは送りません。")
    elif local_judge:
        print("  ローカルJev形式追加解析: 無効（有効なmodeと機能が必要です）")
    elif jev_held:
        print("  外部Jev追加解析: 無効。" + external_transfer.hold_message("Jev", transfer_status()))
    elif active_mode and active_features and semantic["daily_request_budget"] > 0 and not jev_key:
        print("  外部Jev追加解析: 未導入（Jevへの送信は行いません。意味解析はこのMacで継続します）")
    elif (active_mode and active_features and semantic["daily_request_budget"] > 0):
        print(f"  外部Jev追加解析: 対象プロジェクト {project_scope} の投稿本文を、"
              "機能ごとの許可条件がそろった場合にJev APIへ送ります。患者名を含む本文は匿名化しません。")
    else:
        print("  外部Jev追加解析: 無効（有効な機能と送信予算が必要です）")
    print("  意味解析判定器: " + shown(semantic["judge"]) + " / Jev設定: "
          + ", ".join(f"{key}={shown(semantic[key])}" for key in features)
          + f" / 1日の外部Jev要求上限 {semantic['daily_request_budget']} / 対象 {project_scope}")
    print(f"  AI利用先: {cloud['provider']} / モデル {cloud['model']} / API別上限 {cloud['provider_budgets']}")
    if provider in provider_registry.CLOUD_PROVIDERS:
        for label, route, purpose in (("患者コンテキスト", "patient_context", "patient_context"),
                                      ("同じ患者コンテキストの品質修復", "patient_context", "quality_repair")):
            selection, profile_errors = cloud_profile_contract.profile_for_settings(cfg, cloud, route=route, purpose=purpose)
            if profile_errors:
                print(f"  {label}: 設定を確認できません")
            else:
                print(f"  {label}: {selection['model']} / 推論 {selection['effort']}")
    cloud_scope = "全対象" if cloud["project_ids"] is None else shown(cloud["project_ids"])
    if cloud["mode"] in ("on", "shadow") and cloud_key:
        print(f"  外部AI追加処理: {cloud['mode']} / 対象 {cloud_scope}。患者コンテキストの作成・更新と同じコンテキストの品質修復で、"
              f"患者名を含む投稿本文・参考文脈を匿名化せず選択した{provider_registry.display_name(provider)}のAPIへ送信します。通常のAPI保持条件が適用されます。"
              "キー登録だけではZDRやHIPAAに関する契約は確認できません。保持条件と契約を利用者側で確認してください。"
              "詳細: docs/guides/CLOUD_LLM.md")
    elif cloud_held:
        print(f"  外部AI追加処理: {cloud['mode']}。"
              + external_transfer.hold_message(provider_registry.display_name(
                                                   cloud_held, provider_registry.display_name(provider_registry.DEFAULT_PROVIDER)),
                                               transfer_status()))
    else:
        print(f"  外部AI追加処理: {cloud['mode']} / キー未登録・off・dry_runの場合は外部送信しません。")
    open_windows = [f"{label} {cloud[key]} まで" for label, key, window in (
        ("保存済み投稿の再抽出", "reextract_backlog_until", cloud_policy.reextract_backlog_window),
        ("意味解析の滞留分", "semantic_backlog_until", cloud_policy.semantic_backlog_window)) if window(cfg)]
    if open_windows:
        print("  OpenAI・Anthropicへの個別の投稿・意味解析の送信: " + "、".join(open_windows)
              + "、上記の費用上限の範囲で行います。添付OCRの新規送信は行いません。"
              "過去の課金済み回答や送信結果不明の回復・保留は維持します。")
    else:
        print("  OpenAI・Anthropicへの個別の投稿・添付OCR・意味解析の新規送信は行いません。"
              "過去の課金済み回答や送信結果不明の回復・保留は維持します。")
    daily_cap, monthly_cap = ("上限なし" if cloud[key] is None else f"{cloud[key]:g} USD"
                              for key in ("daily_cost_limit_usd", "monthly_cost_limit_usd"))
    print(f"  外部AI合計費用上限: 1日 {daily_cap} / 1か月 {monthly_cap}（両方の上限を適用）")
    print("  公開薬情報の照会: 同梱公開マスターで照合した薬品名・一般疾患名・公式URLを"
          "このMacのTinyFishゲートウェイへ送ります。トークンがない場合は照会を止め、ほかへは送りません。患者本文は送りません。"
          "\n  定期的な薬情報更新確認: "
          + ("無効" if cfg.get("drug_info_watch") is False else "有効（強制再取得できるTinyFish経路のみ）"))
    print("  MCSの既読: 定期収集には、取得完了と取得時刻を確認した対象を既読にする経路があります。"
          "\n  MCSスタンプ送信: "
          + ("設定上は利用可能。操作者の個別操作と承認記録を経て送信します。"
             if stamp_write.enabled(cfg) else "現在の設定では無効。"))
    print("  保存する操作: config.json、入力・環境で渡されたMCSパスワードのKeychainと本人用.env、"
          "渡された追加解析キーの.env保存。辞書は続く専用手順で選択・承認後に作成します。")
    if mode == "hermes" and interactive in ("slack", "discord"):
        profile = "未確定（接続設定を確認してください）" if plugin_profile is None else plugin_profile or "既定"
        print(f"  Hermesへの接続設定・認証情報の保存先: {shown(profile)}"
              "。利用条件がそろった場合は通知gateway設定も反映します。")
    elif mode == "standalone":
        print("  独立接続: Slack・Discord・LINE WORKSの認証情報と接続設定は、利用する接続について本人用の保存先へ保存します。")
    print("  保存後に接続設定を中断した場合、保存済みの内容は残り、同じ手順で再開できます。"
          "\n  この確認は個別のスタンプ操作の承認や、別サービスへの登録同意を作成しません。"
          "\n  空欄のまま進むと中止します。保存する場合だけ「はい」または1を選んでください。")
    return ask("setup.save", "bool", False, "表示した送り先と保存内容で続ける", None) is True


def wizard_drug_map(cfg: dict, step: int, *, home) -> None:
    """Offer the bundled official medicine master as the matching dictionary
    (default: yes). Every operator input is shown and taken only from a real
    answer; EOF/Ctrl+C abort init like any other item. An existing `drug_map`
    pin is never touched, and a held or failed conversion leaves cfg as is."""
    if cfg.get("drug_map") is not None:
        return
    from datetime import date
    from types import SimpleNamespace
    import mcs_drug
    try:
        manifest, _ = mcs_drug.load_bundled_master(mcs_drug.BUNDLE)
    except (ValueError, OSError):
        print(f"\n【手順 {step}】医薬品辞書\n  同梱の公式医薬品マスターを読めないため、辞書の設定は省略します。")
        return
    print(f"\n【手順 {step}】医薬品辞書（同梱の公式医薬品マスターで薬剤名を照合）"
          f"\n  同梱の公式医薬品マスター（版 {manifest['edition']}）から私有辞書を作成し、"
          "投稿に書かれた薬剤名を辞書と照合して候補を表示します。"
          "\n  利用条件の確認と採用の承認は運用者の入力として記録します。自動では埋めません。"
          f"\n  利用条件: {manifest['terms']['url']}")
    if not ask("drug_map.bundled", "bool", True,
                "同梱の公式医薬品マスターで薬剤名を照合する", None):
        print("  辞書は設定しません。後から mcs_drug.py install-bundled と init --set drug_map=... で設定できます。")
        return
    today = date.today()
    while True:
        checked = ask("drug_map.terms_checked_on", "req", today.isoformat(),
                       "利用条件を確認した日（YYYY-MM-DD・Enter で今日）", None)
        try:
            if date.fromisoformat(checked) <= today:
                break
        except ValueError:
            pass
        print("    YYYY-MM-DD 形式で、今日以前の日付を入力してください")
    print("  採用方針（install-bundled と同じ）: 変更区分 0/3/5 の行だけを候補にし、抹消 1・廃止 9 と"
          "\n    収載日・変更日が今日より後の行は除外します。終了日 0・廃止日 99999999 は期限なしです。"
          "\n    辞書は薬剤名の照合候補を示すだけで、成分や治療上の同等性は確定しません。")
    confirmed = ask("drug_map.confirmed_by", "req", cfg.get("mcs_login_id"),
                     "利用条件と採用方針を確認した人（氏名またはID・表示の値は Enter で採用）", None)
    approve = ask("drug_map.approve", "bool", True,
                   f"辞書の照合を有効にする（承認者として「{confirmed}」を記録。いいえなら参照のみで照合しない）",
                   None)
    args = SimpleNamespace(terms_checked_on=checked, confirmed_by=confirmed,
                           approved_by=confirmed if approve else None, terms_record=None)
    try:
        out = mcs_drug.install_bundled(args, directory=mcs_drug.BUNDLE, home=home)
    except (ValueError, OSError) as error:
        print(f"  辞書を作成できませんでした（{error}）。照合は有効になっていません。"
              "\n  設定は変更せず続行します。原因を確認してから mcs_drug.py install-bundled で再作成してください。")
        return
    if out["path"] is None:
        print(f"  辞書の作成を保留しました（{out['held']}）。照合は有効になっていません。"
              "\n  設定は変更せず続行します。保留理由を解消してから mcs_drug.py install-bundled で再作成してください。")
        return
    cfg["drug_map"] = {"path": out["path"], "sha256": out["sha256"]}
    print(f"  辞書を{'作成' if out['state'] == 'written' else '再利用'}しました: {out['path']}（{out['entries']}件）"
          + ("。照合は設定を保存した後の定期処理で有効になります。" if approve
             else "。承認者なしのため参照のみで、照合は行いません。"))

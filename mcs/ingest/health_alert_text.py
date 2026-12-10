"""health_watch の判定結果を職員向けの日本語の警報文（影響・原因と対処・照会コード）に組み立てる。

Wording only: the verdict, its reasons and every validated observation come
from health_watch; this module reads that report and never changes it.
Alert content stays status codes/counters only — never patient data.
"""
from collections import Counter
from datetime import datetime
import sys

from health_policy import CARD_STALL_S
from mcs_queries import JST
from stats_math import finite_number
from health_watch import (CONFIG_BLOCKED, STREAK_ALERT, _BACKUP_FAILURE_JA, _DELIVERY_UNVERIFIED,
                          _RECORDED_DELIVERY_JA, _WORKER_OBSERVATION_JA, _count, _delivery_snapshot,
                          _hours, _part_breakdown)


_STATUS_JA = {"degraded": "一部に異常があります", "failed": "収集が失敗しました",
              "stale": "状態の記録が更新されていません", "missing": "状態の記録がありません",
              "corrupt": "状態の記録が壊れています"}
_SEVERE = frozenset({"failed", "stale", "missing", "corrupt"})
_CHECK = "python3 mcs/ops/mcs_setup.py check"
_DOCTOR = "python3 mcs/ops/mcs_setup.py doctor"
_CLOUD_RESUME = ("python3 mcs/ops/mcs_setup.py cloud-llm resume "
                 "--confirm-human --reason '確認理由'")
_ACKNOWLEDGE = "python3 mcs/ops/mcs_compliance.py acknowledge --services"
_COMPLIANCE_GUIDE = "docs/guides/COMPLIANCE.md"
_COLLECTION_LOG = "data/mcs.log"  # MCS-owned producers share the run_log sink in both modes.
_STANDALONE_STATUS = "python -m mcs_standalone status"
_STANDALONE_RESTART = ("hostを再起動（macOS: launchctl kickstart -k gui/$(id -u)/ai.mcs.standalone、"
                       "Linux: systemctl --user restart mcs-standalone.service）")

_REASON_JA = {
    "recovery_postcheck_failed": "復旧ツールが適用済みと記録した更新の事後検証に失敗しています。mcs_update.py status で状態を確認してください",
    "run_lock_starved": ("収集が実行ロックを繰り返し取得できていません", "収集と同時に実行中の台帳処理を確認してください"),
    'attachment_ocr_acknowledged_gap': ('過去のOCR警報は受付済みですが、本文は未回収です',
        '原本の確認状況は未確認です。必要な情報は元の添付で確認してください'),
    'attachment_ocr_policy_excluded': ('表構造を検証できない添付を設定に従ってOCR採用対象から除外しています',
        '原本内容は未評価です。元の投稿から確認してください。初期の再試行は継続し、上限到達後は入力・方針・版の変更か明示操作で再評価します'),
    'attachment_ocr_ack_unverified': ('OCR警報の受付記録を現在の原資料と照合できません',
        '次回の処理後も続く場合は診断結果と照会コードを開発元へ連絡してください'),
    'attachment_ocr_ack_reconfirm_required': ('OCR警報の受付記録が現在の原資料と一致しません。受付のやり直しが必要です',
        '「通知の復旧手順」の「OCR警報の運用受付と本文未回収」に従い、対象を一覧で確認してから受付をやり直してください'),
    'attachment_ocr_ack_recheck_incomplete': ('OCR警報の受付記録の照合が完了しませんでした',
        '次回確認します。続く場合は診断結果と照会コードを開発元へ連絡してください'),

    "attachment_ocr_config_unavailable": ("添付の文字起こし設定を確認できません", "設定の読込み状態を確認してください"),
    "attachment_ocr_config_invalid": ("添付の文字起こし設定に不備があります", "attachment_ocrの設定を確認してください"),
    "attachment_ocr_status_missing": ("添付の文字起こしの実行記録がありません", "OCRの実行経路と設定を確認してください"),
    "attachment_ocr_status_corrupt": ("添付の文字起こしの実行記録を読み取れません", "OCRの状態ファイルと私有権限を確認してください"),
    "attachment_ocr_status_stale": ("添付の文字起こしの実行記録が更新されていません", "OCRの実行経路と直近の実行結果を確認してください"),
    "attachment_ocr_processing_failed": ("添付の文字起こしで処理失敗を記録しました", "OCRの設定・実行環境と直近の実行結果を確認してください"),
    "attachment_ocr_local_inference_deferred": ("添付の文字起こし後のローカル解析が保留されています", "ローカルLLMの稼働状態と処理枠を確認してください。文字起こしの失敗を示すものではありません"),
    "attachment_ocr_accounting_deferred": ("添付のクラウド会計の復旧が保留されています", "課金証拠と復旧記録を確認してください。ローカル解析は継続できます。結果不明の送信は再送しません"),
    "attachment_ocr_memory_deferred": ("添付OCRに必要なメモリーの余裕を確認できません", "メモリーの使用状況を確認してください。余裕を確認できるまでOCRは保留します"),
    "attachment_ocr_queue_unverified": ("添付の文字起こしの未解消エラーを全件確認できていません", "OCRの状態記録と処理待ちの範囲を確認してください"),
    "attachment_ocr_processing_deferred": ("添付の文字起こしの保存・公開が保留されています", "次回のOCR実行結果と更新の保留状態を確認してください"),
    "attachment_ocr_original_retained": ("文字起こしの結果が無いまま長く残っている添付の原本があります",
                                         "OCRの設定・実行環境と直近の実行結果を確認してください"),
    "attachment_ocr_original_refetch_failing": ("文字起こしの前に削除した添付の原本を再取得できない状態が続いています",
                                                "再取得は続けます。MCSの画面で添付が開けるかと、ネットワークとディスクの状態を確認してください"),
    "attachment_ocr_original_retained_unverified": ("文字起こしの結果が無いまま長く残っている添付の原本を確認できませんでした",
                                                    "次回の確認を待ってください。続く場合は台帳の状態と負荷、添付の件数を確認してください"),
    "worker_start_unverified": ("通知workerの起動を確認できません",
                                "slack_profile / profile と対象gatewayの worker_started を確認"),
    "worker_start_failed": ("通知workerの起動に失敗しました",
                            "gatewayのworker_start_failed記録を確認してください"),
    "route_flags_unready": ("通知workerの配送条件が整っていません",
                            "通知設定と公開された配送条件を確認し、対象gatewayの起動記録を確認してください"),
    "worker_restart_required": ("通知workerのコード版が更新前です",
                                "対象の全profile gatewayを再起動し worker_started を確認"),
    "profile_mismatch": ("通知workerの担当profileが一致しません",
                         "通知設定のprofileとgatewayの所有profileを一致させて再起動"),
    "owner_unverified": ("通知workerの所有profileを確認できません",
                         "固定Hermes版とprofile設定を確認。所有不明のworkerは起動しません"),
    "application_mismatch": ("DiscordのBotと通知設定が一致しません",
                             "Bot IDとapplication_idを確認"),
    "standalone_owned": ("独立動作が配送を担当しています",
                         "runtime_mode と通知設定のどちらが配送を担当するか確認"),
    "restore_delivery_held": ("復元後の通知を保留しています",
                              "復元は収集再開までです。配送先照合と個別承認なしに通知を再開しません"),
    "run_failed": ("収集の実行が失敗しました",
                   f"{_COLLECTION_LOG} の末尾を確認。続く場合は {_CHECK}"),
    "session_expired": ("MCSのログインが切れ、自動の再ログインも失敗しました",
                        "MCSに手動でログインし直す（docs/guides/INSTALLATION.md の session_expired）"),
    "stage_errors": ("収集または収集後の処理でエラーがありました",
                     f"次回の収集で再試行されます。続く場合は {_COLLECTION_LOG} を確認"),
    "code_changed": ("収集中にコードが更新されました", "対処不要。次回の収集で続行します"),
    "run_deadline_exceeded": ("収集と収集後の処理を含む実行全体が制限時間を超えました",
                              "続く場合は収集ログの段階別の所要時間とディスク・llama-server・ネットワークの負荷を確認"),
    "ledger_relation_violations": ("保存データの整合性に問題があります",
                                   f"{_CHECK} を実行し、修復手順に従う"),
    "backup_not_verified": ("バックアップの完了を確認できません",
                            "バックアップの設定と保存先の空き容量を確認"),
    "collection_incomplete": ("一部の患者の記録を取得できていません",
                              "次回以降に再取得されます。続く場合はMCSの画面と閲覧権限を確認"),
    "notification_failed": ("通知の送信に失敗しました",
                            "通知先の設定と Hermes gateway（独立接続なら ai.mcs.standalone）の稼働を確認"),
    "notification_deferred": ("通知を先送りしました", f"{_DOCTOR} で先送り理由を確認。送信条件が整うまで保留されます"),
    "notification_parked": ("通知が待機中です", "次回の収集で再確認されます"),
    "notification_held": ("通知が保留されています",
                          f"{_DOCTOR} で保留理由を確認"),
    "notification_pending": ("送信待ちの通知があります",
                             f"{_DOCTOR} で待ちの理由と通知先・gateway の稼働を確認"),
    "notification_delivery_waiting": ("古い通知が待機し、直近の配送進捗を確認できません",
                                      "通知先・配送記録と通知workerの稼働状況を確認してください"),
    "notification_delivery_outcome_unconfirmed": ("通知の送信結果を確認できません",
        "配送記録と通知先を照合してください。結果が不明な通知は自動で再送しません"),
    "notification_delivery_unverified": ("現在の通知配送状況を確認できません",
        "通知先と配送記録、監視の状態を確認してください"),
    "notification_parts_incomplete": ("本文・添付などの送信完了を確認できません",
                                      "配送記録と通知先を照合。送信結果が不明な部品は自動で再送しません"),
    "notification_parts_unavailable": ("本文・添付などの送信完了の件数を測定できていません",
                                       "次回の収集で再確認します。続く場合は収集ログを確認"),
    "notification_cards_unavailable": ("通知カードの配送状況を確認できません",
                                       "次回の収集で再確認します。続く場合は収集ログを確認"),
    "notification_pending_unavailable": ("通知の送信待ち件数を確認できません",
                                         "次回の収集で再確認します。続く場合は収集ログを確認"),
    "notification_journal_incomplete": ("通知の配送記録を読み取れません",
                                        "配送の証拠が欠けている間は新規送信が止まります。setup check が該当するファイルを列挙します。復旧は hermes_plugin/README.md の手順（ファイルの複製保存と人による照合）に従ってください"),
    "notification_journal_unavailable": ("通知の配送記録を最後まで読めていません",
                                         "次回の収集で再確認します。続く場合は配送記録の容量と収集ログを確認"),
    "disk_low": ("ディスクの空き容量が不足しています", "不要なファイルを削除するか保存先を広げる"),
    "card_delivery_stalled": ("カードの配送が30分以上止まっています",
                              "slack_profile / profile と worker_started の記録を確認。設定が正しくworkerが停止している場合は hermes gateway restart"),
    "extract_backlog_stalled": ("要約の抽出が6時間以上止まっています",
                                "llama-server と extract-drainer の稼働を確認（launchctl list | grep mcs）"),
    "semantic_backlog_stalled": ("意味チェックが6時間以上止まっています",
                                 f"extract-drainer の稼働と {_COLLECTION_LOG} の jev_error を確認"),
    "local_llm_down": ("ローカルLLMに1時間以上つながらず、要約の抽出が止まっています",
                       "llama-server の稼働を確認（再起動後は自動で再開します）"),
    "llm_endpoint_down": ("ローカルLLMの失敗が続き、要約の抽出が6時間以上進んでいません",
                          f"llama-server の稼働と {_COLLECTION_LOG} を確認"),
    "backup_deferred_deadline": ("収集の制限時間内に日次バックアップを取れず、1日以上更新されていません",
                                 f"DBの大きさと収集の所要時間を確認。続く場合は {_CHECK}"),
    "backup_local_overdue": ("日次ローカルバックアップが2日以上更新されていません",
                             f"{_COLLECTION_LOG} の backup のエラーと空き容量を確認。"
                             "手元の世代は mcs/ops/mcs_local_backup.py list --verify で確認"),
    "stall_check_failed": ("停滞の有無を今回の監視で確認できませんでした",
                           "次回の収集で再判定します。続く場合は data/health.json の stall_check を確認"),
    "semantic_jev_payment_required": ("TypeSafe Jev が支払い未了（HTTP 402）を返しています",
                                      "TypeSafe の契約・残高を確認。解消まで意味チェックは待機します。要約通知は遅れる場合があります"),
    "semantic_jev_no_api_key": ("TypeSafe Jev のAPIキーが設定されていません",
                                "TYPESAFE_API_KEY を .env に設定"),
    "semantic_jev_budget_exceeded": ("TypeSafe Jev の1日の利用上限に達しました",
                                     "翌日に自動で再開します。上限は semantic.daily_request_budget"),
    "semantic_jev_auth_error": ("TypeSafe Jev の認証に失敗しました",
                                "TYPESAFE_API_KEY の値と有効期限を確認"),
    "semantic_jev_provider_not_approved": ("施設の確認記録にJevが含まれていないため、Jevへの送信を止めています",
                                           f"施設で確認したうえで {_ACKNOWLEDGE} にjevを含めて記録。"
                                           f"Jevを使わない場合は semantic.mode を off にする（{_COMPLIANCE_GUIDE}）"),
    "access_log_unwritable": ("閲覧・操作記録（アクセスログ）を書き込めないため、患者情報を含む閲覧の回答（/mcs・サマリー）を返していません",
                              "data/access_log の所有者と権限（MCSを動かすユーザーだけ、フォルダ700・ファイル600）と空き容量を確認。"
                              "書き込めるようになると次の閲覧から自動で再開し、その閲覧の記録が書けた時点でこの警報も消えます"
                              f"（直しただけでは消えません。{_COMPLIANCE_GUIDE}）"),
    "heartbeat_failed": ("外部死活監視への合図を送れませんでした",
                         "監視サービスの稼働とネットワーク、health.heartbeat_url の設定を確認。URLはログやチャットへ貼らない"),
    "external_transfer_unreadable": ("施設の外部AI確認記録（external_transfer.json）を読み取れない、または見つからないため、"
                                     "外部AIとJevへの送信をすべて止めています",
                                     "記録は削除しないでください。"
                                     "MCSを動かすユーザーが所有する権限0600の通常ファイルに戻し、確認待ちの内容にしてから"
                                     f"{_ACKNOWLEDGE} で確認を記録し直す（{_COMPLIANCE_GUIDE}）"),
    CONFIG_BLOCKED: ("設定を確認できず、自動復旧を止めています",
                     f"{_CHECK} で設定の状態を確認。設定の変更が途中で止まっている場合は設定を保持したまま管理者へ連絡"),
    "unread_collection_unknown": ("未読収集の状況が記録されていません",
                                  f"次回の収集を待ち、続く場合は {_COLLECTION_LOG} を確認"),
    "standalone_host_down": ("独立接続のhostが動いていません",
                             f"{_STANDALONE_STATUS} と {_COLLECTION_LOG} を確認し、{_STANDALONE_RESTART}"),
    "standalone_child_failing": ("hostの子プロセスが異常終了を繰り返しています",
                                 f"{_COLLECTION_LOG} の末尾と {_STANDALONE_STATUS} の exits を確認"),
    "standalone_connector_down": ("Slack/Discordとの接続が回復していません",
                                  f"{_COLLECTION_LOG} の connector_ended と認証情報・ネットワークを確認"
                                  "（収集と抽出は継続し、接続は自動で再試行します）"),
    "standalone_update_stuck": ("更新処理が終わらず、収集と抽出が止まっています",
                                f"{_COLLECTION_LOG} と python3 mcs/ops/mcs_update.py status を確認し、"
                                "必要なら python3 mcs/ops/mcs_update.py recover"),
    "standalone_check_stalled": ("hostの未読収集が成功していません",
                                 f"{_COLLECTION_LOG} を確認。続く場合は {_CHECK}"),
    "standalone_clock_unverified": ("hostの時計を確認できていません",
                                    f"{_STANDALONE_STATUS} の時刻と host の時計・時刻同期を確認"),
}
# attachment_ocr_local_inference_deferred: the writer record or the re-check
# right after an admission-time deferral (fixed codes from
# attachment_inference_deferral) and the next step; 'unclassified' keeps the
# generic guidance. writer_refused covers every writer refusal code (update
# marker, run lock contention, source generation, ...), so its text stays neutral.
_OCR_LOCAL_DEFER_JA = {
    "writer_refused": ("書込みの確認で止まっていました",
                       f"次回実行で再開します。続く場合は {_DOCTOR} で書込みの確認結果を確認してください"),
    "disk_unknown": ("保存先の空き容量を確認できませんでした", "保存先の状態と空き容量を確認してください"),
    "disk_low": ("保存先の空き容量が下限未満でした", "保存先の空き容量を確認してください"),
    "memory_unknown": ("メモリーの余裕を確認できませんでした", "メモリーの使用状況を確認してください"),
    "memory_low": ("メモリーの余裕が下限未満でした", "メモリーの使用状況と同時に動いている処理を確認してください"),
    "inference_lock_busy": ("別のページ解析が実行中でした",
                            f"次回実行で再開します。続く場合は {_DOCTOR} で確認してください"),
    "local_stage_error": ("ローカル解析の処理で異常を記録しました",
                          f"{_DOCTOR} で直近の実行結果を確認してください"),
}
# attachment_inference_deferral's llm_* observation codes, phrased as what the
# page call recorded while it ran — never as the confirmed hold cause.
_OCR_LLM_DEFER_JA = {
    "llm_admission": "処理枠の空き待ち",
    "llm_busy": "処理枠の競合",
    "llm_checkpoint_unverified": "検証済み記録の未確認",
    "llm_circuit_open": "呼出回路の停止",
    "llm_currentness_unverified": "入力の現行性の未確認",
    "llm_deadline": "処理期限の超過",
    "llm_endpoint_down": "ローカルLLMの未到達",
    "llm_local_rebuild_proof_changed": "再構築根拠の変更",
    "llm_local_rebuild_unverified": "再構築根拠の未確認",
    "llm_not_sent": "送信前の保留",
    "llm_probe_unobserved": "形式確認の未観測",
    "llm_quality_checkpoint_unverified": "品質確認の未検証",
    "llm_repair_unavailable": "修復呼出の不可",
}
# The same codes as the confirmed cause, when the page call itself deferred with it.
_OCR_LOCAL_DEFER_JA.update({
    code: (f"ページの解析が{label}で保留されました",
           f"次回実行で再開します。続く場合は {_DOCTOR} で確認してください")
    for code, label in _OCR_LLM_DEFER_JA.items()})


def _ocr_llm_defer_text(reasons) -> str:
    """Observed call reasons as counts; '' unless the breakdown is usable."""
    if not isinstance(reasons, dict):
        return ""
    return "・".join(f"{_OCR_LLM_DEFER_JA[code]}{count}件"
                     for code, count in sorted(reasons.items())
                     if code in _OCR_LLM_DEFER_JA and type(count) is int and count > 0)


# runtime_mode=standalone: the host owns the connection and the workers,
# so the Hermes gateway / per-agent hints do not apply
_STANDALONE_ACTION = {
    "notification_failed": "通知先の設定と独立接続のhostの稼働を確認"
                           f"（{_STANDALONE_STATUS}）",
    "notification_pending": f"{_DOCTOR} で待ちの理由と {_STANDALONE_STATUS} を確認",
    "card_delivery_stalled": _STANDALONE_RESTART,
    "extract_backlog_stalled": f"llama-server の稼働と {_STANDALONE_STATUS} の extract-0・extract-2・extract-night を確認",
}
# notify.interactive=lineworks (Hermes mode): the separate LINE WORKS adapter
# delivers, so the gateway/profile hints do not apply


def _lw_restart() -> str:
    check = f"python3 -m lineworks_adapter check と {_COLLECTION_LOG} を確認"
    if sys.platform == "darwin":
        return ("launchctl kickstart -k gui/$(id -u)/ai.mcs.lineworks で独立アダプターを再起動し、" + check)
    if sys.platform.startswith("linux"):
        return ("systemctl --user restart hermes-mcs-lineworks.service で独立アダプターを再起動し、" + check)
    return ("独立アダプターを再起動してください"
            "（macOS: launchctl kickstart -k gui/$(id -u)/ai.mcs.lineworks、"
            "Linux: systemctl --user restart hermes-mcs-lineworks.service）し、" + check)


def _lineworks_actions() -> dict:
    restart = _lw_restart()
    return {
        "worker_start_unverified": "LINE WORKSアダプターの起動記録を確認。止まっていれば " + restart,
        "worker_start_failed": f"{_COLLECTION_LOG} で起動失敗を確認し、" + restart,
        "worker_restart_required": "更新後のコードで動かすため " + restart,
        "card_delivery_stalled": "LINE WORKSアダプターの稼働を確認。止まっていれば " + restart,
    }


_AREA_JA = (("run_lock", "収集の開始"), ("semantic", "意味チェック（任意機能）"), ("extract_backlog", "要約の抽出"),
            ("cloud_llm", "外部AI処理"), ("external_transfer", "外部AI処理"),
            ("provider_settings", "外部AI処理"),
            ("local_llm", "要約の抽出"), ("llm_endpoint", "要約の抽出"),
            ("notification", "通知"), ("card_delivery", "通知"),
            ("collection_incomplete", "一部患者の記録取得"), ("disk_low", "保存"),
            ("ledger", "保存データ"), ("backup", "バックアップ"), ("access_log", "閲覧・操作記録"),
            ("heartbeat", "外部死活監視"))


def _jst(ts, *, with_year: bool = False) -> str:
    if not finite_number(ts):
        return "不明"
    try:
        return datetime.fromtimestamp(ts, JST).strftime("%Y-%m-%d %H:%M" if with_year else "%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "不明"


def _semantic_stall_text(age: str, detail, recorded: bool) -> str:
    """Oldest age plus the recorded split and lock-busy share; unread parts are left out."""
    parts = [f"最古 {age}"] if age else []
    detail = detail if isinstance(detail, dict) and not recorded else {}
    user, again = detail.get("user_facing_pending"), detail.get("reprocess_pending")
    if user is not None and again is not None:
        parts.append(f"通知対象{user}件・再処理{again}件")
    turns = detail.get("resident_turns_24h")
    if turns:
        parts.append(f"直近24時間の背景処理{turns['attempts']}回のうち実行ロック待ち"
                     f"{turns['lock_busy']}回（{turns['lock_busy'] * 100 // turns['attempts']}%）")
    return f"（{'／'.join(parts)}）" if parts else ""


def _collection_known_empty(report: dict) -> bool:
    from collection_diagnostics import validated

    value = validated(report.get("collection_diagnostics"), fine=True)
    return (not report.get("observations_recorded")
            and report.get("semantic_intake_unstored") not in ("present", "unverified")
            and value is not None and value["incomplete"]["state"] == "known"
            and value["incomplete"]["projects"] == 0 and value["incomplete"]["parent_bodies"] == 0)


def _unverified_reason(report: dict, reason: str) -> bool:
    """Notification evidence that was not measured this run — an
    unmeasurable count or only a carried value — cannot assert a current
    delay or defect; a recorded measurement or any other reason can."""
    base = reason.split(":")[0]
    if base == "notification_parts_incomplete":
        return report.get('notify_parts_measurement') != 'recorded'
    return base in (_DELIVERY_UNVERIFIED, "notification_cards_unavailable",
                    "notification_pending_unavailable", "notification_parts_unavailable",
                    "notification_journal_unavailable")


def _impact(report: dict, reasons) -> str:
    """One sentence a staff member can act on: what is affected and
    whether collection itself is still running."""
    if report["status"] in _SEVERE:
        return "新しい連絡の収集と通知が止まっている可能性があります。"
    seen = {}
    for r in reasons or []:
        verified = not _unverified_reason(report, r)
        for prefix, name in _AREA_JA:
            if r.startswith(prefix):
                if prefix == "collection_incomplete" and _collection_known_empty(report):
                    name = "収集判定の確認"
                if name not in seen or (verified and not seen[name]):
                    seen[name] = verified
    areas = [n for n, v in seen.items() if v]
    unchecked = [n for n, v in seen.items() if not v]
    parts = []
    if areas:
        parts.append("・".join(areas) + "に遅れや不具合があります。")
    if unchecked:
        if _DELIVERY_UNVERIFIED in reasons:
            parts.append("通知の状態を確認できません。")
        else:
            parts.append("・".join(unchecked) + "の配送状況を今回確認できません。")
    if report.get("run_status") == "ok" and "収集の開始" not in seen:
        parts.append("収集は動いています。")
    return "".join(parts) or "稼働状況の確認が必要です。"


_WAIT_JA = {
    "notice_render_live": "お知らせの送信中",
    "notice_interactive_off": "カード表示が無効のためお知らせを保留",
    "notice_digest_unset": "要約の設定がないためお知らせを保留",
    "notice_superseded": "新しいお知らせがあるため保留",
    "notice_render_issued": "お知らせの作成待ち",
    "alert_outcome_pending": "緊急通知の送達確認待ち",
    "alert_render_live": "緊急通知の送信中",
    "alert_render_issued": "緊急通知の作成待ち",
    "signals_off_sealed": "設定によりシグナル通知を保留",
    "signals_interactive_off": "カード表示が無効のためシグナル通知を保留",
    "intent_cards_unsettled": "カードの配信完了待ち",
    "intent_cards_issued": "カードの作成待ち",
    "intent_card_delivery_unknown": "カードの配信結果が不明",
    "card_parts_pending": "前回の本文・添付の送信完了待ち",
    "card_parts_unknown": "前回の本文・添付の送信結果が不明（照合待ち）",
    "unknown": "状態を読めない記録",
    "stale": "最後の記録以降に状態が変化",
    "unrecorded": "待ちの理由が未記録",
    "initial_history_capture": "初回履歴を取得中",
    "initial_history_analysis": "初回履歴を解析中",
}
_INTERRUPT_JA = {
    "watchdog_exit": "制限時間超過で打ち切り",
    "update_preempted": "更新処理による中断",
    "run_lock_lost": "実行排他の喪失による中断",
    "host_restart": "端末の再起動",
    "unknown": "原因を特定できません",
}
_BACKUP_LOCAL_JA = {
    "missing": "日次ローカルバックアップがありません",
    "unreadable": "日次ローカルバックアップを読み取れません",
    "unverified": "日次ローカルバックアップの検証記録が現在のファイルと一致しません",
    "unknown": "日次ローカルバックアップの状態を確認できません",
}


def _wait_label(code: str) -> str:
    if code in _WAIT_JA:
        return _WAIT_JA[code]
    kind = code.split(":")[0]
    return {"hold_reason": "送信を保留", "thread_hold": "スレッドの作成待ち"}.get(kind, "待機中")


def _wait_summary(wait, recorded: bool) -> str:
    """Largest waits first, at most three, e.g. 「内訳: カードの配信結果が不明 1件」."""
    if not wait or not wait["reasons"]:
        return ""
    top = sorted(wait["reasons"].items(), key=lambda kv: (-kv[1], kv[0]))[:3]
    text = "、".join(f"{_wait_label(code)} {n}件" for code, n in top)
    head = "記録時点の内訳" if recorded else "内訳"
    return f"（{head}: {text}" + (f"、要確認 {wait['attention']}件" if wait["attention"] else "") + "）"


def _backup_local_text(local) -> str:
    if not local:
        return ""
    if local["state"] == "verified":
        age = _hours(local["newest_age_s"])
        # the age is the file's, not the check's: the existing record
        # matches the file saved then
        return (f"（日次ローカルバックアップ: {age}前の保存ファイルと検証記録が一致）" if age
                else "（日次ローカルバックアップ: 保存ファイルと検証記録が一致）")
    return f"（{_BACKUP_LOCAL_JA[local['state']]}）"


_CLOUD_REASON_JA = {
    "cloud_llm_no_api_key": ("記録時点で外部AIのAPIキーを取得できず、ローカルLLMで処理を継続していました",
                             "MCSの .env に利用先のキーを登録し、ファイル権限を0600にしてください"),
    "cloud_llm_auth_error": ("外部AIの認証に失敗し、処理を停止しました",
                            f"キーを確認し、{_CLOUD_RESUME} で再開"),
    "cloud_llm_payment_required": ("外部AIの支払い条件を確認するため、処理を停止しました",
                                  f"契約・残高を確認し、{_CLOUD_RESUME} で再開"),
    "cloud_llm_pricing_unverified": ("外部AIの料金または使用量を確認できず、処理を停止しました",
                                     f"{_DOCTOR} で料金表と使用量を確認し、問題を解消してから {_CLOUD_RESUME} で再開"),
    "cloud_llm_restore_paused": ("DBを復元したため、外部AIの新しい送信を止めています",
                                 "復元時点より後の送信と課金の記録は、復元後のDBにありません。再開すると同じ内容を"
                                 "再び送ることがあり、その分は上限の集計にも入りません。提供元の利用明細を確認してから "
                                 f"{_CLOUD_RESUME} で再開"),
    "cloud_llm_account_suspected": ("外部AIの断り方がアカウント全体の停止を示しているため、この送信先を一時停止しています",
                                    f"{_DOCTOR} で失敗の種類と範囲を確認し、契約・残高を見直す。待機期間後は自動で再開し、"
                                    f"早く再開するときは {_CLOUD_RESUME}"),
    "cloud_llm_circuit_open": ("外部AIへの要求が続けて失敗し、一時停止しています",
                               f"{_DOCTOR} で停止理由を確認し、待機期間後に再確認"),
    "cloud_llm_provider_not_approved": ("施設の確認記録に利用先の外部AIが含まれていないため、外部AIへの新しい送信を止めています",
                                        f"施設で確認したうえで {_ACKNOWLEDGE} に利用先を含めて記録。"
                                        f"外部AIを使わない場合は cloud_llm.mode を off にする（{_COMPLIANCE_GUIDE}）"),
}


def _refetch_failing_text(failing) -> str:
    """Describe pruned originals whose refetch failed by count only."""
    if not (isinstance(failing, dict) and all(type(failing.get(key)) is int and failing[key] >= 0
                                              for key in ("count", "persistent", "warn_retries"))
            and failing["count"] > 0):
        return ""
    persistent = (f"（うち{failing['persistent']}件は{failing['warn_retries']}回以上失敗）"
                  if failing["persistent"] else "")
    in_row = failing.get("failed_in_row", 0)
    in_row = (f"直近の再取得は{in_row}回続けて失敗しています。"
              if type(in_row) is int and in_row >= failing["warn_retries"] else "")
    return (f"文字起こしの前に削除した原本のうち、再取得に失敗している原本が{failing['count']}件あります"
            f"{persistent}。{in_row}同じURLでは取得できないと確定するまで、1日1件ずつ再試行を続けます。")


def _ocr_retained_text(ocr) -> str:
    """Describe originals kept for OCR past the warning age, and pruned originals whose
    refetch keeps failing, by count and oldest age only."""
    if not isinstance(ocr, dict):
        return ""
    retained = ocr.get("retained_originals")
    failing = _refetch_failing_text(ocr.get("refetch_failing"))
    if (retained == {"unverified": True}
            and ocr.get("reason") != "attachment_ocr_original_retained_unverified"):
        return "文字起こしの結果が無いまま長く残っている原本の件数は、確認できませんでした。"
    if not isinstance(retained, dict) or not all(
            type(retained.get(key)) is int and retained[key] > 0
            for key in ("count", "oldest_days", "warn_days")):
        return failing
    more = "以上" if retained.get("lower_bound") is True else ""
    return (f"文字起こしの結果が無いまま取得から{retained['warn_days']}日を超えて残っている原本が"
            f"{retained['count']}件{more}あります（最も古いものは取得から{retained['oldest_days']}日）。"
            "原本は自動では削除しません。" + failing)


def _reason_rows(report: dict, reasons) -> list[str]:
    from collection_diagnostics import stop_explanation
    if reasons is None:
        return ["・理由を特定できません（状態の記録に理由がありません）",
                f"　→ {_CHECK} で確認"]
    if not reasons:
        return ["・記録された理由はありません", "　→ 次回の収集を待つ"]
    oldest = report.get("oldest_age_s") or {}
    standalone = report.get("runtime_mode") == "standalone"
    lw_actions = ({} if standalone or report.get("notify_transport") != "lineworks"
                  else _lineworks_actions())
    rows = []
    for code in reasons:
        base = code.split(":")[0]
        meaning, action = _REASON_JA.get(base, ("原因未分類の異常があります", f"{_CHECK} で確認"))
        if base in _CLOUD_REASON_JA:
            meaning, action = _CLOUD_REASON_JA[base]
        if standalone:
            action = _STANDALONE_ACTION.get(base, action)
        else:
            action = lw_actions.get(base, action)
        if base == "run_lock_starved" and report.get("run_lock_starved"):
            evidence = report["run_lock_starved"]
            meaning += f"（{evidence['span_s'] / 60:.0f}分間に{evidence['consecutive']}回）"
        if base == 'collection_incomplete' and _collection_known_empty(report):
            meaning = "収集判定と現在の患者別の取得内訳に差があります"
            action = (f"前回の収集判定または今回の観測対象との差を{_DOCTOR} で確認。"
                      "現在の患者別の未取得は0件ですが、収集全体の完了は断定できません")
        if base == 'collection_incomplete' and report.get('semantic_intake_unstored') in ('present', 'unverified'):
            meaning = ('保存できず、未取得の可能性が残る記録があります'
                       if report['semantic_intake_unstored'] == 'present'
                       else '保存できなかった記録の状態を確認できません')
            action = ('保存先の空き容量と書込み権限を確認し、MCSの画面で内容を照合。'
                      '外部で既読化された記録は再取得できない場合があります')
            if report.get('observations_recorded'):
                meaning = '記録時点: ' + meaning
        if base == "backup_not_verified":
            cause = report.get("backup_failure_code")
            if isinstance(cause, str) and cause in _BACKUP_FAILURE_JA:
                meaning, action = _BACKUP_FAILURE_JA[cause]
        extra = ""
        if base in ("notification_pending", "notification_deferred", "notification_parked"):
            wait = report.get("notify_wait") or {}
            waits = wait.get("reasons") or {}
            if report.get("observations_recorded") or not waits or any(
                    code in waits for code in ("stale", "unknown", "unrecorded")):
                action = f"{_DOCTOR} で現在の待ち理由を確認。記録だけでは再送可否を判断できません"
            elif any("unknown" in code for code in waits):
                action = "送信先と配送記録を照合。送信結果が不明な通知は自動で再送しません"
            elif wait.get("attention") or any(
                    "hold" in code or "exhausted" in code for code in waits):
                action = f"{_DOCTOR} で保留・再試行上限の理由を確認。解除には該当する承認手順が必要です"
            else:
                action = "送信条件を次回の収集で再確認します。配送完了はまだ確認できていません"
        if base == "notification_pending":
            n = report.get("notify_pending")
            age = _hours(oldest.get("notify"))
            extra = ((f" {int(n)}件" if finite_number(n) else "") + (f"（最古 {age}）" if age else "")
                     + _wait_summary(report.get("notify_wait"), report.get("observations_recorded", False)))
        elif base == "notification_parts_incomplete":
            measurement = report.get('notify_parts_measurement')
            n = report.get('notify_active_incomplete_parts', report.get('notify_incomplete_parts'))
            if measurement == 'unknown':
                why = {'observation_limit': '観測が制限時間で打ち切られました',
                       'observation_unavailable': '観測に失敗しました'}.get(
                           report.get('notify_parts_reason'), '観測できませんでした')
                extra = f"（件数は未測定: {why}）"
                action = "次回の収集で再確認します。続く場合は収集ログを確認"
            else:
                extra = f" {n}件" if _count(n) else ""
                if n == 0:
                    # a bare zero reads as 'nothing anywhere': the scope is the
                    # tracked population, with any further records named below
                    extra = " 追跡対象0件"
                detail = _part_breakdown(report.get('notify_active_parts_breakdown', report.get('notify_parts_breakdown')), n)
                if detail is not None:
                    states, plans = detail['by_state'], detail['by_plan']
                    labels = [('結果不明', states['unknown']), ('未送信', states['not_sent']),
                              ('処理待ち', states['pending']), ('保留', states['held'])]
                    breakdown = '・'.join(f'{label}{count}' for label, count in labels if count)
                    if breakdown:
                        extra += f"（現行{plans['current']}・過去{plans['superseded']}／{breakdown}）"
                unknown = report.get('notify_unknown_part_outcomes')
                active_unknown = detail['by_state']['unknown'] if detail else 0
                if _count(unknown) and unknown > active_unknown:
                    # the global count already contains the unknown rows the
                    # breakdown shows: name the inclusion, never add them.
                    # Rows beyond the active scope are separate records.
                    extra += (f"／結果不明の全記録 {unknown}件（上記の結果不明を含む）" if active_unknown
                              else f"／別に結果不明の記録 {unknown}件")
                closed = report.get('notify_tracking_closed_parts')
                if _count(closed) and closed:
                    extra += f"／別に運用終了・未回収 {closed}件"
                if measurement == 'stale':
                    observed = report.get('notify_parts_observed_at')
                    extra += (f"（記録時点の観測値: {_jst(observed)}）"
                              if finite_number(observed) else "（記録時点の観測値）")
        elif base == "notification_parts_unavailable":
            why = {'observation_limit': '観測が制限時間で打ち切られました',
                   'observation_unavailable': '観測に失敗しました'}.get(
                       report.get('notify_parts_reason'), '観測できませんでした')
            extra = f"（件数は未測定: {why}）"
        elif base == "access_log_unwritable":
            since = report.get("access_log_since")
            extra = f"（{_jst(since)} から）" if finite_number(since) else ""
        elif base in ("backup_not_verified", "backup_deferred_deadline", "backup_local_overdue"):
            extra = ("" if report.get("observations_recorded")
                     else _backup_local_text(report.get("backup_local")))
        elif base == "semantic_backlog_stalled":
            extra = _semantic_stall_text(_hours(oldest.get("semantic_jobs")),
                                         report.get("semantic_detail"),
                                         report.get("observations_recorded", False))
        elif base == "disk_low":
            free = report.get("disk_free_mb")
            extra = f"（残り {free} MB）" if finite_number(free) else "（残り 不明）"
        elif base == "attachment_ocr_local_inference_deferred":
            ocr = report.get("attachment_ocr")
            cause = ocr.get("local_deferred_primary") if isinstance(ocr, dict) else None
            if isinstance(cause, str) and cause in _OCR_LOCAL_DEFER_JA:
                observed, todo = _OCR_LOCAL_DEFER_JA[cause]
                extra = f"（直近の実行の再確認: {observed}）"
                action = f"{todo}。文字起こしの失敗を示すものではありません"
            elif isinstance(ocr, dict):
                seen = _ocr_llm_defer_text(ocr.get("local_llm_defer_reasons"))
                extra = (f"（保留の原因は未特定。処理中の観測: {seen}）" if seen
                         else "（直近の実行で保留の原因は特定できていません）")
        elif base == "attachment_ocr_processing_failed":
            ocr = report.get("attachment_ocr")
            if isinstance(ocr, dict):
                # 個別理由の説明(表の行列対応など)だけが内訳の有効性に依存する。
                if (isinstance(ocr.get("failure_reason_counts"), dict)
                        and type(ocr.get("exhausted_failed")) is int):
                    failed_counts = ocr["failure_reason_counts"]
                    overlap = failed_counts.get("output_schema_table_overlap")
                    if type(overlap) is int and overlap > 0:
                        action = (f"観測範囲の記録のうち{overlap}件は表の行列対応を確定できず未採用です。"
                                  "元の添付を確認してください。解消しない場合は開発元へ連絡"
                                  f"（照会コードと {_DOCTOR} --share の結果を添える）。")
                        if any(type(n) is int and n > 0 for key, n in failed_counts.items()
                               if key != "output_schema_table_overlap"):
                            action += "あわせてOCRの設定・実行環境と直近の実行結果を確認してください。"
                # 未解消の件数と観測範囲は内訳に依らない上位の測定なので独立に示す。
                # 3回到達は終了ではない: 一般失敗は日次で再試行が続く。再試行の停止を
                # 証明するのは policy_rejected_exhausted だけ。残りは再試行中とは証明
                # できない(再試行予約の状態はここからは分からない)ので、観測できる
                # 事実――停止が確認されていない未解消の記録――として示す。停止分類を
                # 測れないときは 0 扱いせず、未解消の件数だけを示す。
                stopped = ocr.get("policy_rejected_exhausted")
                stopped_known = type(stopped) is int and stopped >= 0
                pending = ocr.get("pending_failed")
                pieces = []
                if type(pending) is int and pending >= 0:
                    if stopped_known and pending >= stopped:
                        active = pending - stopped
                        if active:
                            pieces.append(f"再試行の停止が確認されていない未解消の記録が{active}件")
                        if stopped:
                            pieces.append(f"再試行が止まっている記録が{stopped}件")
                    elif pending:
                        pieces.append(f"未解消の記録が{pending}件"
                                      "（再試行の停止状況は確認できていません）")
                if pieces:
                    note = "観測範囲で" + "、".join(pieces) + "あります。"
                    if "元の添付を確認してください" not in action:
                        note += "元の添付を確認してください。"
                    if not action.endswith("。"):
                        action += "。"
                    action += note
                if ocr.get("queue_status") not in (None, "known"):
                    action = action.rstrip("。") + "。キューの件数は確認できた範囲のものです。"
                # 直近の実行の失敗はキュー内訳や pending の有効性に依らず独立に示す。
                # 失敗した記録は未解消キューに残るのが普通なので、件数が未解消の
                # 記録と重複し得る集団であることを明記する。数えられないときは言わない。
                latest = ocr.get("failed")
                if type(latest) is int and latest > 0:
                    if not action.endswith("。"):
                        action += "。"
                    action += (f"直近の実行で失敗した記録が{latest}件あります"
                               "（未解消の記録に含まれ得ます）。")
        if base.startswith("attachment_ocr_"):
            note = _ocr_retained_text(report.get("attachment_ocr"))
            if note:
                action = action.rstrip("。") + "。" + note
        guide = None
        stop = (stop_explanation(report.get("run_stop"))
                if base in ("run_failed", "session_expired") and not report.get("observations_recorded")
                else None)
        if stop is not None:
            stage, label, what, todo = stop
            extra += f"（止まった処理: {stage}）"
            if base == "run_failed":
                # the stop's own category beats the generic "read the log" step
                guide = [(label, None, what, todo)]
        if base in ("stage_errors", "collection_incomplete") and not report.get("observations_recorded") \
                and not (base == 'collection_incomplete' and report.get('semantic_intake_unstored')
                         in ('present', 'unverified')) \
                and report.get("collection_diagnostics") is not None:
            from collection_diagnostics import detail_lines, guidance
            section = "errors" if base == "stage_errors" else "incomplete"
            details = detail_lines(report.get("collection_diagnostics"), section)
            extra += "（" + " / ".join(details) + "）"
            if base == "stage_errors":
                guide = guidance(report.get("collection_diagnostics"))
        if base in _CLOUD_REASON_JA:
            import provider_registry
            selection = report.get("cloud_selection")
            provider = provider_registry.display_name(selection.get("provider")) if isinstance(selection, dict) else None
            if provider is not None and type(selection.get("key_present")) is bool:
                key_status = "登録あり" if selection["key_present"] else "未登録"
                action += f"（現在の利用先: {provider}、APIキー: {key_status}）"
        if guide:
            # one fixed cause and next step per observed category, most frequent first
            rows.append(f"・{meaning}{extra}")
            for label, n, what, todo in guide:
                rows += [f"　・{label}" + (f"（{n}件）" if n is not None else "") + f": {what}",
                         f"　　→ {todo}"]
            continue
        rows += [f"・{meaning}{extra}", f"　→ {action}"]
    return rows


def _query_codes(reasons) -> str:
    """Stable inquiry codes for support: whitelisted reason bases only —
    raw codes may carry provider detail and are never echoed here."""
    codes = []
    for code in reasons or []:
        base = code.split(":")[0]
        tag = ("MCS-HLT-" + base.upper().replace("_", "-")
               if base in _REASON_JA or base in _CLOUD_REASON_JA else "MCS-HLT-UNKNOWN")
        if tag not in codes:
            codes.append(tag)
    return ",".join(codes) if codes else "MCS-HLT-UNKNOWN"


def _progress_text(delivery: dict) -> str:
    """The last delivery inside the stall window; a stalled queue read without
    error but with no delivery in that window says so instead of 不明."""
    if delivery["last_progress_at"] is None and "waiting_without_progress" in delivery["issues"]:
        return f"直近{CARD_STALL_S // 60}分なし"
    return f"{_jst(delivery['last_progress_at'], with_year=True)}（JST）"


def _delivery_observation_lines(report: dict) -> list[str]:
    snapshot = _delivery_snapshot(report.get("delivery_observation"), report.get("watched_at"))
    if snapshot is None:
        return []
    worker, delivery, restart = (snapshot[key] for key in ("worker", "delivery", "restart_request"))
    worker_label = {"started": "起動済み", "disabled": "起動していない", "unknown": "未確認"}[worker["state"]]
    worker_detail = f"起動 {_jst(worker['started_at'], with_year=True)}"
    if worker["state"] == "unknown":
        worker_detail = _WORKER_OBSERVATION_JA.get(worker["reason"], worker_detail)
    restart_label = {"requested": "要求の記録", "unknown": "結果不明", "failed": "失敗の記録",
                     "supervisor_restart_verified": "gatewayプロセス確認の記録", "unverified": "未確認"}[restart["state"]]
    queued = str(delivery["queued"]) + "件" if delivery["queued"] is not None else "不明"
    sending = str(delivery["sending"]) + "件" if delivery["sending"] is not None else "不明"
    unknown = str(delivery["unknown"]) + "件" if delivery["unknown"] is not None else "不明"
    reason = delivery.get("reason")
    if reason == "marker_present":
        note = "更新・復元中のため配送記録を読んでいません"
    elif reason is not None:
        note = "配送記録を読めません（" + {
            "database_identity": "データベースを特定できません",
            "database_busy": "データベースが応答しません",
            "schema_mismatch": "データベースの形が合いません",
            "observation_timeout": "観測が時間内に終わりません",
            "queue_unverified": "待機の記録を確認できません",
        }.get(reason, reason) + "）"
    else:
        note = None
    lines = [
        f"通知の現在の観測（{_jst(snapshot['observed_at'])} JST）: "
        f"worker {worker_label}（{worker_detail}）、待機 {queued}、"
        f"送信中 {sending}、結果不明 {unknown}",
        f"配送の時刻: 待機中通知の最古の作成 {_jst(delivery['oldest_created_at'], with_year=True)}（JST） / "
        f"直近の進捗 {_progress_text(delivery)}",
        f"再起動の記録（{_jst(restart['at'], with_year=True)} JST）: {restart_label}",
    ]
    if note is not None:
        lines.insert(1, note)
    return lines


def _alert_lines(report: dict) -> list[str]:
    """Staff-readable alert: severity and status first, then the impact,
    each reason with its next step, timestamps in JST, and the raw codes
    last on one line for operators to search."""
    lines = []
    disk_reported = False
    if report["alert"] and report["status"] != "ok":
        status = report["status"] if report["status"] in _STATUS_JA else 'unknown'
        raw_reasons = report.get("state_reasons")
        reasons = ([code if isinstance(code, str) and (code in _REASON_JA or code in _CLOUD_REASON_JA) else 'unknown'
                    for code in raw_reasons] if isinstance(raw_reasons, list) else None)
        disk_reported = "disk_low" in (reasons or [])
        glyph = "🔴" if status in _SEVERE else "🟠"
        lines.append(f"{glyph} MCS監視: {_STATUS_JA.get(status, "状態を確認できません")}")
        lines.append("影響: " + _impact(report, reasons))
        lines.append("原因と対処:")
        reason_rows = _reason_rows(report, reasons)
        shared = {line for line, count in Counter(reason_rows).items() if line.startswith("　→ ") and count > 1}
        lines.extend(line for line in reason_rows if line not in shared)
        for line in dict.fromkeys(line for line in reason_rows if line in shared):
            lines.append("共通の対処: " + line.removeprefix("　→ "))
        lines.extend(_delivery_observation_lines(report))
        recorded = report.get("recorded_delivery_reasons")
        if status == "stale" and isinstance(recorded, list):
            # a recorded incomplete code asserts measured unfinished work only
            # when the record's own measurement evidence is a real measurement;
            # writers before the separation used it for unmeasurable reads too
            unmeasured = not report.get('notify_parts_measured')
            past = list(dict.fromkeys(
                _RECORDED_DELIVERY_JA['notification_parts_unavailable']
                if code == 'notification_parts_incomplete' and unmeasured
                else _RECORDED_DELIVERY_JA[code]
                for code in recorded if isinstance(code, str) and code in _RECORDED_DELIVERY_JA))
            if past:
                lines.append(f"過去の通知記録（{_jst(report.get('health_at'), with_year=True)} JST）: " + "、".join(past))
        interrupt = report.get("last_interrupt")
        at = report.get("health_at")
        if (interrupt and not report.get("observations_recorded")
                and finite_number(at) and 0 <= at - interrupt["detected_at"] <= 86400):
            label = _INTERRUPT_JA.get(interrupt["reason"], _INTERRUPT_JA["unknown"])
            # the run's own end time is not known — only when it was found
            lines.append(f"直近の中断: {label}（{_jst(interrupt['detected_at'])} に検出）")
        streak = report.get("streak") or {}
        count, first, at = streak.get("count"), streak.get("first_at"), report.get("health_at")
        if type(count) is int and count >= STREAK_ALERT and finite_number(first) \
                and finite_number(at) and 0 <= at - first:
            # observed count and the actual elapsed time, never a nominal cadence
            lines.append(f"継続: 監視理由ごとの連続観測は最大{count}回"
                         f"（該当理由の初回 {_jst(first)}、約{round((at - first) / 60)}分継続）")
        lines.append(f"全監視項目の最終正常 {_jst(report.get('last_ok_at'))}"
                     f" / 最新記録 {_jst(report.get('health_at'))}（JST）")
        lines.append("照会コード: " + _query_codes(reasons))
        lines.append(f"コード: {status} " + (",".join(reasons) if reasons else
                                            "none" if reasons is not None else "unknown"))
    if report["disk_alert"] and report["disk_low"] and not disk_reported:
        lines.append("🟠 MCS監視: 空き容量不足")
        lines.append("影響: " + _impact(report, ["disk_low"]))
        lines.append("原因と対処:")
        lines.extend(_reason_rows(report, ["disk_low"]))
        lines.append("照会コード: " + _query_codes(["disk_low"]))
        lines.append("コード: disk_low")
    return lines

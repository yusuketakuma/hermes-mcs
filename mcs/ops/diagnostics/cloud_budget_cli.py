"""外部AIの費用上限・送信期間の表示と設定、上限の変更記録の照合を行う。"""
from __future__ import annotations

from datetime import date, datetime
import json
import math
from pathlib import Path
import re

import cloud_policy as policy
import mcs_util


def _backlog_setting_blockers(settings, route):
    """Report settings-only blockers, without claiming accounting or key availability."""
    key = "semantic_backlog_until" if route == "semantic_backlog" else "reextract_backlog_until"
    if settings[key] is None:
        return []
    window = policy.semantic_backlog_window if route == "semantic_backlog" else policy.reextract_backlog_window
    reasons = [code for code, blocked in (
        ("cloud_mode_not_on", settings["mode"] != "on"),
        ("route_missing", route not in settings["routes"]),
        ("window_ended", not window(settings)),
        ("project_scope_empty", settings["project_ids"] == [])) if blocked]
    reason = policy.setting_block_reason(settings)
    if reason:
        reasons.append(reason)
    return reasons


_BUDGET_KEYS = {"daily_usd": "daily_cost_limit_usd", "monthly_usd": "monthly_cost_limit_usd"}


def _settings_for_edit():
    import config_edit

    path = str(mcs_util.CONF_PATH)
    if mcs_util._provider_config_active(path):
        return mcs_util._load_config(path)
    raw, before = config_edit._snapshot()
    cfg = mcs_util._load_config(path)
    if (str(mcs_util.CONF_PATH) != path or mcs_util._provider_config_active(path)
            or config_edit._snapshot()[1] != before or cfg != config_edit._parse(raw)
            or str(mcs_util.CONF_PATH) != path):
        raise config_edit.ConfigConflict("config_changed")
    return cfg


def _budget_value(text):
    """A dollar amount >= 0, or none/off to remove that cap."""
    if text.strip().lower() in ("none", "off", "null"):
        return None
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise ValueError
    return value


def _time_value(text, *, end):
    """An offset-aware ISO time; a bare JST date means its start (or, for an end, its last second)."""
    if text.strip().lower() in ("none", "off", "null"):
        return None
    text = text.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        date.fromisoformat(text)
        text += "T23:59:59+09:00" if end else "T00:00:00+09:00"
    mcs_util.until_epoch(text)
    # Save the canonical form: Python 3.9 helpers in install.sh cannot read
    # 3.11-only spellings such as '.5', '+0900' or the basic format.
    return datetime.fromisoformat(text).isoformat()


_LIMIT_HISTORY_MAX = 100
# The newest saves whose records budget/providers read; older ones are not opened.
_LIMIT_AUDIT_WINDOW = 200
_LIMIT_RECORD_NOTES = {
    "legacy": "分割前の設定形式のため、上限の変更記録はありません",
    "no_record": "変更記録はまだありません（この機能より前の保存には記録がありません）",
    "unchanged": "記録をたどれる範囲の保存では上限は変わっていません",
    "not_in_recent": f"新しい{_LIMIT_AUDIT_WINDOW}件の保存の記録には上限の変更が見つかりません",
    "unavailable": "変更記録を読み取れませんでした",
}
_LIMIT_MISMATCH_NOTE = ("現在の設定は変更記録のどの保存後の状態とも一致しません。記録を残さない保存"
                        "（中断した保存の確定、この機能より前の保存など）や、読み取る範囲より前の記録が考えられます")
_LIMIT_IN_PROGRESS_NOTE = "設定の保存中のため、現在の設定と記録を照合していません"


def _previous_record(records, index, visited):
    """The record whose saved state this one started from, matched by hashes, not by time."""
    before = records[index]["authority"]["before"]
    if before is None:
        return None
    found = [other for other, record in enumerate(records)
             if other not in visited and other != index and record["authority"]["after"] == before]
    # Only an older save can be the one it started from: a later save that restored the same
    # state (a change reverted) matches by hash but came after.
    return next((other for other in found if other > index), None)


def _limit_change(record):
    before, after = record["limits"]["before"], record["limits"]["after"]
    return {"saved_at": record["saved_at"], "origin": record["origin"],
            "command_id": record["command_id"], "operation": record["operation"],
            "changes": {key: {"before": before[key], "after": after[key]} for key in record["changed"]}}


def _limit_audit(cfg, history=None):
    """The latest recorded limit change and whether the current settings match a recorded save."""
    import provider_settings

    def state(name):
        return {"state": name, "note": _LIMIT_RECORD_NOTES[name]}

    path = str(mcs_util.CONF_PATH)
    result = {"last_limit_change": state("legacy"), "limits_match_record": None}
    try:
        if not mcs_util._provider_config_active(path):
            return result
        found = provider_settings.change_records(Path(path).absolute().parent, _LIMIT_AUDIT_WINDOW)
        current = provider_settings.view_limits(cfg)
    except (OSError, ValueError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        return {"last_limit_change": state("unavailable"), "limits_match_record": None}
    records = found["records"]
    if not records:
        # every record rejected is unreadable history, not the absence of one
        result["last_limit_change"] = state("unavailable" if found["rejected_records"] else "no_record")
    else:
        # The save that produced the current settings is the one whose state equals the authority's.
        head = next((index for index, record in enumerate(records)
                     if found["current"] is not None and record["authority"]["after"] == found["current"]), None)
        if found["save_in_progress"]:
            result["limits_record_note"] = _LIMIT_IN_PROGRESS_NOTE
        else:
            compared = records[0 if head is None else head]["limits"]["after"]
            differing = sorted(key for key in current.keys() & compared.keys() if current[key] != compared[key])
            result["limits_match_record"] = head is not None and not differing
            if not result["limits_match_record"]:
                result["limits_record_note"] = _LIMIT_MISMATCH_NOTE
                if differing:
                    result["limits_differing_from_record"] = differing
        index, visited, changed = 0 if head is None else head, set(), None
        while index is not None and changed is None:
            visited.add(index)
            if records[index]["changed"]:
                changed = records[index]
            index = _previous_record(records, index, visited)
        result["last_limit_change"] = ({"state": "changed", **_limit_change(changed)} if changed is not None
                                       else state("not_in_recent" if found["more"] else "unchanged"))
    if history is not None:
        result["limit_history"] = {
            "records": [{**_limit_change(record),
                         "previous_record_found": _previous_record(records, index, {index}) is not None}
                        for index, record in enumerate(records[:history])],
            "unrecorded_saves": found["unrecorded_saves"], "rejected_records": found["rejected_records"]}
    return result


def budget_command(args):
    """Show or set cloud cost caps and the run window in config.json."""
    try:
        history = getattr(args, "history", None)
        if history is not None and (type(history) is not int or not 1 <= history <= _LIMIT_HISTORY_MAX):
            raise ValueError
        changes, defaults = {}, {}
        for option, key in _BUDGET_KEYS.items():
            text = getattr(args, option, None)
            if text is not None:
                dotted = "cloud_llm." + key
                changes[dotted] = _budget_value(text)
                if changes[dotted] is None:
                    # apply removes None changes first; restore an explicit null under
                    # the same lock so clearing a cap does not restore its default.
                    defaults[dotted] = None
        period = getattr(args, "period_usd", None)
        start = getattr(args, "window_from", None)
        if period is not None:
            amount = _budget_value(period)
            changes["cloud_llm.window_budget_usd"] = amount
            if amount is None:
                changes["cloud_llm.window_start"] = None
            elif start is not None:
                changes["cloud_llm.window_start"] = _time_value(start, end=False)
            else:
                # A new period starts now. Changing the amount of an existing period
                # keeps its start (decided under the edit lock), so counted spending stays.
                defaults["cloud_llm.window_start"] = datetime.now(policy.JST).replace(microsecond=0).isoformat()
        elif start is not None:
            # Move an existing period's start; without a period budget validation refuses the save.
            changes["cloud_llm.window_start"] = _time_value(start, end=False)
        until = getattr(args, "until", None)
        if until is not None:
            changes["cloud_llm.until"] = _time_value(until, end=True)
        reopen = getattr(args, "reextract_backlog_until", None)
        if reopen is not None:
            changes["cloud_llm.reextract_backlog_until"] = _time_value(reopen, end=True)
        reopen = getattr(args, "semantic_backlog_until", None)
        if reopen is not None:
            changes["cloud_llm.semantic_backlog_until"] = _time_value(reopen, end=True)
            if changes["cloud_llm.semantic_backlog_until"] is None:
                defaults["cloud_llm.semantic_backlog_until"] = None
    except ValueError:
        print("予算: 金額はドル単位の0以上の数値、日時は 2026-10-30 または 2026-10-30T23:59:59+09:00 の形、"
              f"解除は none、--history は1〜{_LIMIT_HISTORY_MAX}の件数で指定してください")
        return 1
    import config_edit
    try:
        cfg = _settings_for_edit()
        if not isinstance(cfg, dict):
            raise ValueError("config_unreadable")
        if changes:
            cfg, cloud_errors = config_edit.apply(changes, defaults, origin="cloud_llm_budget")
            if cloud_errors:
                print("設定に誤りがあるため予算を保存していません。mcs_setup.py check で確認してください")
                return 1
        else:
            from mcs_config import validate_config
            if validate_config(cfg)[0]:
                print("設定に誤りがあるため予算を表示していません。mcs_setup.py check で確認してください")
                return 1
    except config_edit.ConfigConflict:
        print("予算: ほかの設定保存と競合したため変更していません。設定を再確認して再試行してください")
        return 1
    except FileNotFoundError:
        print("予算: 設定ファイルがないため変更していません（先に mcs_setup.py init で設定してください）")
        return 1
    except (OSError, ValueError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        print("予算: 設定ファイルを読み取れないため変更していません。mcs_setup.py check で確認してください")
        return 1
    settings, errors = policy.cloud_config(cfg)
    if errors:
        print("設定に誤りがあるため予算を表示していません。mcs_setup.py check で確認してください")
        return 1
    blocker_settings = policy.cloud_config(cfg, key_present=True)[0]
    print(json.dumps({"daily_cost_limit_usd": settings["daily_cost_limit_usd"],
                      "monthly_cost_limit_usd": settings["monthly_cost_limit_usd"],
                      "period_budget_usd": settings["window_budget_usd"],
                      "period_start": settings["window_start"], "until": settings["until"],
                      "reextract_backlog_until": settings["reextract_backlog_until"],
                      "semantic_backlog_until": settings["semantic_backlog_until"],
                      "provider_budgets": settings["provider_budgets"],
                      "reextract_backlog_blockers": _backlog_setting_blockers(blocker_settings, "reextract"),
                      "semantic_backlog_blockers": _backlog_setting_blockers(blocker_settings, "semantic_backlog"),
                      "saved": bool(changes), **_limit_audit(cfg, history)}, ensure_ascii=False))
    return 0

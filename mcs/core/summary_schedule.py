"""まとめ配信を出す時刻の設定（曜日・休日ごとの時刻と間隔）を検証し、送る時刻を求める。

``periodic_summary.schedule`` is a list of rules. A rule names its days —
``all``, ``weekday`` (月〜金 except ``holidays``) or ``holiday`` (土日 and
``holidays``) — and either fixed ``times`` or a ``start``/``end``/
``interval_min`` range. All times are JST wall-clock minutes of the day.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import chat_destination
from mcs_util import UnreadableConfig

JST = ZoneInfo("Asia/Tokyo")

MIN_INTERVAL = 10         # minutes — collection itself runs every 10 minutes
LATE_MAX_MIN = 30         # how late a slot of the previous day may still be sent
DEFAULT_SCHEDULE = ({"days": "all", "start": "08:00", "end": "20:00", "interval_min": 60},)
DAY_KINDS = ("all", "weekday", "holiday")
_CLOCK = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TARGET = re.compile(r"slack:[CG][A-Z0-9]{8,}|discord:[0-9]{1,20}|lineworks:[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}")


def _minute(text) -> int | None:
    found = _CLOCK.fullmatch(text) if isinstance(text, str) else None
    return int(found[1]) * 60 + int(found[2]) if found else None


def _rule_minutes(rule) -> list | str:
    """One schedule rule as minutes of the day, or a Japanese problem text."""
    if not isinstance(rule, dict) or rule.get("days", "all") not in DAY_KINDS:
        return "days は all・weekday・holiday のいずれかを指定してください"
    if "times" in rule:
        times = rule["times"]
        minutes = [_minute(t) for t in times] if isinstance(times, list) else [None]
        if set(rule) - {"days", "times"} or not minutes or None in minutes:
            return "times は \"07:30\" の形の時刻を1つ以上並べてください（start・end・interval_min とは併用できません）"
        return sorted(set(minutes))
    start, end, step = _minute(rule.get("start")), _minute(rule.get("end")), rule.get("interval_min")
    if (set(rule) - {"days", "start", "end", "interval_min"} or start is None or end is None
            or start > end or type(step) is not int or not MIN_INTERVAL <= step <= 720):
        return (f"start・end は \"08:00\" の形（start は end 以前）、interval_min は "
                f"{MIN_INTERVAL}から720までの整数を指定してください")
    return list(range(start, end + 1, step))


def _holiday(text) -> date | None:
    try:
        return date.fromisoformat(text) if isinstance(text, str) and _DAY.fullmatch(text) else None
    except ValueError:
        return None


def config_problems(value) -> list[str]:
    """Problems of the ``periodic_summary`` block, worded for the operator."""
    errors = []
    if "enabled" in value and type(value["enabled"]) is not bool:
        errors.append("periodic_summary.enabled: true（有効）かfalse（無効）を指定してください")
    schedule = value.get("schedule", list(DEFAULT_SCHEDULE))
    if not isinstance(schedule, list) or not 1 <= len(schedule) <= 20:
        errors.append("periodic_summary.schedule: 1〜20件のルールを並べたリストを指定してください")
    else:
        errors.extend(f"periodic_summary.schedule[{i}]: {problem}" for i, rule in enumerate(schedule)
                      if isinstance(problem := _rule_minutes(rule), str))
    target = value.get("target")
    # "slack:new" asks setup to create the Slack channel; nothing is sent until its ID replaces it.
    if target is not None and target != "slack:new" and not (isinstance(target, str) and _TARGET.fullmatch(target)):
        errors.append("periodic_summary.target: 専用の送り先を slack:<チャンネルID>・discord:<チャンネルID>・"
                      "lineworks:<トークルームID> のいずれかの形で指定してください（Slack は slack:new で自動作成）")
    holidays = value.get("holidays", [])
    if not isinstance(holidays, list) or len(holidays) > 400 or any(_holiday(d) is None for d in holidays):
        errors.append("periodic_summary.holidays: \"2027-01-01\" の形の日付を並べたリストを指定してください")
    for key in ("morning_brief", "morning_brief_suppress_digest"):
        if key in value and type(value[key]) is not bool:
            errors.append(f"periodic_summary.{key}: true（有効）かfalse（無効）を指定してください")
    if value.get("morning_brief") is False and "morning_brief_suppress_digest" in value \
            and value.get("morning_brief_suppress_digest") is True:
        errors.append("periodic_summary.morning_brief_suppress_digest: morning_brief が false のときは true にできません")
    return errors


def patient_and_ops_targets(cfg) -> set:
    """The destination identities a summary must never share: the patient and ops text targets,
    the card channel (LINE WORKS card room included) and every ``notify.routes`` channel."""
    found = {key for key in (chat_destination.target_identity((cfg or {}).get(name))
                             for name in ("notify_target", "notify_system_target")) if key is not None}
    found.update(chat_destination.route_identities((cfg or {}).get("notify")))
    return found


def shares_patient_destination(cfg, value) -> bool:
    """Whether a summary target names a patient/ops/card/route destination, however it is spelled."""
    key = chat_destination.target_identity(value)
    return key is not None and key in patient_and_ops_targets(cfg)


def configured_target(cfg) -> str | None:
    """The destination an enabled summary names, as written: not checked, and ``slack:new`` until
    its channel exists. Setup reads it to know which connection the summary needs."""
    block = (cfg or {}).get("periodic_summary")
    value = block.get("target") if isinstance(block, dict) and block.get("enabled") is True else None
    return value if isinstance(value, str) else None


def target(cfg) -> str | None:
    """The dedicated chat destination of an enabled summary; never the patient channel."""
    value = configured_target(cfg)
    if not (value and _TARGET.fullmatch(value)) or shares_patient_destination(cfg, value):
        return None                 # a shared channel would carry patient names to the wrong readers
    return value


def turned_off(cfg) -> bool:
    """Whether the summary is off: no block, or ``enabled`` false or absent. A mistyped ``enabled``
    (not a bool) is not, so a queued summary waits for the fix instead of being dropped."""
    if isinstance(cfg, UnreadableConfig):
        return False                # a config.json that cannot be read says nothing about the summary
    block = (cfg or {}).get("periodic_summary")
    return not isinstance(block, dict) or block.get("enabled", False) is False


def settings(cfg) -> dict | None:
    """Schedule from config, or None when the summary is off or its block is invalid."""
    block = (cfg or {}).get("periodic_summary")
    if not isinstance(block, dict) or block.get("enabled") is not True or config_problems(block):
        return None
    brief = block.get("morning_brief", True)
    suppress = block.get("morning_brief_suppress_digest", brief)
    return {"rules": [(rule.get("days", "all"), _rule_minutes(rule))
                      for rule in block.get("schedule", DEFAULT_SCHEDULE)],
            "holidays": frozenset(_holiday(d) for d in block.get("holidays", [])),
            "morning_brief": brief is True,
            "morning_brief_suppress_digest": brief is True and suppress is True}


def _day_slots(s, day) -> list:
    """The day's slot minutes: weekday rules skip 土日 and listed holidays, holiday rules are the reverse."""
    kind = "holiday" if day.weekday() >= 5 or day in s["holidays"] else "weekday"
    return sorted({m for days, minutes in s["rules"] if days in ("all", kind) for m in minutes})


def _at(day, minute) -> datetime:
    return datetime(day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=JST)


def due_slot(s, now) -> datetime | None:
    """The latest slot at or before ``now``: today's, or yesterday's last one when it passed within
    ``LATE_MAX_MIN`` (a slot just before midnight); older slots are never sent late."""
    local = datetime.fromtimestamp(now, JST)
    passed = [m for m in _day_slots(s, local.date()) if m <= local.hour * 60 + local.minute]
    if passed:
        return _at(local.date(), passed[-1])
    yesterday = local.date() - timedelta(days=1)
    late = [_at(yesterday, m) for m in _day_slots(s, yesterday)]
    return late[-1] if late and local - late[-1] <= timedelta(minutes=LATE_MAX_MIN) else None


def next_slot(s, now) -> datetime | None:
    """The first slot after ``now`` within a week."""
    local = datetime.fromtimestamp(now, JST)
    for offset in range(8):
        day = local.date() + timedelta(days=offset)
        for minute in _day_slots(s, day):
            if (slot := _at(day, minute)) > local:
                return slot
    return None


def morning_slot(s, day) -> datetime | None:
    """The day's first scheduled slot before noon, where the morning brief joins."""
    minutes = [m for m in _day_slots(s, day) if m < 12 * 60]
    return _at(day, minutes[0]) if minutes else None

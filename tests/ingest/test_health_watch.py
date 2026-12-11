"""health_watch — independent supervised reader of health.json.

The watcher never trusts the producer's exit code: it re-derives the
service status from the health file's presence, parseability and
freshness. Status vocabulary: ok / degraded / failed / missing /
stale / corrupt — all distinguishable. Alert dedup: an unchanged
observation never re-alerts; recovery requires a FRESH post-failure
health write, never the watcher's own assumption.
"""
import os
import safe_io
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import health_watch
import health_alert_text
import health_policy


@pytest.fixture(autouse=True)
def no_live_disk_probe(monkeypatch):
    # These file-evidence cases cover an unavailable probe; live recovery is
    # exercised separately in test_runtime_budget_fairness.py.
    import health_report
    monkeypatch.setattr(health_report, "attachment_free_mb", lambda path=None: None)


@pytest.mark.parametrize("marker", ["pending", "authority"])
def test_provider_settings_failure_alerts_without_recovery_or_settings_change(
        tmp_path, monkeypatch, capsys, marker):
    # The same fault fails the producer, so a watcher that stops here silences both.
    import health_recovery
    import notify_sender
    tmp_path.chmod(0o700)
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"synthetic": "secret-canary", "notify_target": "slack:C12345678",
                                  "notify_system_target": "slack:C87654321",
                                  "cloud_llm": {"mode": "on"}}))
    config.chmod(0o600)
    witness = data / (".provider-settings-" + marker + ".json")
    witness.write_text('{"synthetic":"secret-canary"}')
    witness.chmod(0o600)
    before = (config.read_bytes(), witness.read_bytes())
    _health_file(tmp_path, {"overall": "failed", "at": time.time() - 10, "state_reasons": ["run_failed"]})
    sent, seen = [], []
    monkeypatch.setattr(notify_sender, "send", lambda argv, text, **kw: sent.append((argv, text)))
    monkeypatch.setattr(health_recovery, "run", lambda *a, **k: pytest.fail("recovery on unverified settings"))
    evaluate = health_watch.evaluate
    monkeypatch.setattr(health_watch, "evaluate",
                        lambda **kw: seen.append(kw["cfg"]) or evaluate(**kw))
    assert health_watch.main(["--home", str(tmp_path), "--config", str(config), "--send"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.err) == {"status": "blocked", "reason": "provider_settings_unreadable"}
    assert seen[0]["cloud_llm"] == {"mode": "off"}
    assert len(sent) == 1
    argv, text = sent[0]
    assert argv[argv.index("--to") + 1] == "slack:C87654321"
    assert "設定を確認できず、自動復旧を止めています" in text and "MCS-HLT-PROVIDER-SETTINGS-UNREADABLE" in text
    assert "secret-canary" not in captured.err + captured.out + text
    assert (config.read_bytes(), witness.read_bytes()) == before
    status = json.loads((tmp_path / health_watch.STATUS_REL).read_text())
    assert status["state_reasons"] == ["run_failed", "provider_settings_unreadable"]
    assert status["auto_recovery"] == {"enabled": False, "actions": [],
                                       "reason": "provider_settings_unreadable"}


def test_recovery_results_are_persisted_when_no_alert_is_sent(tmp_path, monkeypatch):
    import health_recovery
    import notify_auto_repair
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    config = tmp_path / "config.json"
    config.write_text("{}")
    config.chmod(0o600)
    _health_file(tmp_path, {"overall": "ok", "at": 990, "state_reasons": []})
    monkeypatch.setattr(health_recovery, "run", lambda *args: {"enabled": False, "actions": []})
    monkeypatch.setattr(notify_auto_repair, "run", lambda *args, **kwargs: {
        "enabled": True, "actions": [], "reason": "synthetic_skip"})
    assert health_watch.main(["--home", str(tmp_path), "--config", str(config), "--send"]) == 0
    status = json.loads((tmp_path / health_watch.STATUS_REL).read_text())
    assert status["auto_recovery"] == {"enabled": False, "actions": []}
    assert status["auto_repair"] == {"enabled": True, "actions": [], "reason": "synthetic_skip"}


def test_provider_settings_blip_on_healthy_producer_alerts_only_when_it_persists(tmp_path):
    reports = []
    for tick in range(health_watch.STREAK_ALERT):
        _health_file(tmp_path, {"overall": "ok", "at": 990 + 600 * tick, "state_reasons": []})
        reports.append(health_watch.evaluate(str(tmp_path), 1000 + 600 * tick, cfg={},
                                             config_blocked=True))
    assert [r["status"] for r in reports] == ["degraded"] * health_watch.STREAK_ALERT
    assert [r["alert"] for r in reports] == [False] * (health_watch.STREAK_ALERT - 1) + [True]
    # a settings read that works again ends the episode without a notice
    _health_file(tmp_path, {"overall": "ok", "at": 990 + 600 * health_watch.STREAK_ALERT,
                            "state_reasons": []})
    healed = health_watch.evaluate(str(tmp_path), 1000 + 600 * health_watch.STREAK_ALERT, cfg={})
    assert healed["status"] == "ok" and not healed["alert"]


def test_a_wedged_watcher_is_ended_so_the_next_run_can_observe(tmp_path):
    # launchd has no run timeout: a hung watcher would hold the lock forever
    # and every later run would exit 0 without observing anything.
    import signal
    import subprocess
    script = ("import sys, time, health_watch as w\n"
              "w.WATCH_TIMEOUT_S = 1\n"
              "w._load_config = lambda *a: {}\n"
              "w._watch = lambda *a, **k: time.sleep(60)\n"
              "sys.exit(w.main(['--home', sys.argv[1]]))\n")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    wedged = subprocess.run([sys.executable, "-c", script, str(tmp_path)], env=env, timeout=30)
    assert wedged.returncode == -signal.SIGALRM
    _health_file(tmp_path, {"overall": "ok", "at": 990, "state_reasons": []})
    assert health_watch.main(["--home", str(tmp_path), "--now", "1000"]) == 0
    assert json.loads((tmp_path / health_watch.STATUS_REL).read_text())["watched_at"] == 1000
    assert signal.alarm(0) == 0                    # the guard never outlives main()


def test_lock_path_must_be_a_regular_file(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    os.mkfifo(str(data / "health_watch.lock"))
    monkeypatch.setattr(health_watch, "_load_config", lambda *a: {})
    monkeypatch.setattr(health_watch, "_watch", lambda *a, **k: pytest.fail("non-regular lock observed"))
    assert health_watch.main(["--home", str(tmp_path)]) == 1


def _health_file(home, obj):
    p = Path(home) / "data" / "health.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj))
    return p


def test_missing_file_is_missing(tmp_path):
    r = health_watch.classify_health(str(tmp_path / "none.json"),
                                     now=1000.0, deadline_s=900)
    assert r["status"] == "missing"


def test_corrupt_file_is_corrupt(tmp_path):
    p = tmp_path / "health.json"
    p.write_text("{not json at all")
    r = health_watch.classify_health(str(p), now=1000.0, deadline_s=900)
    assert r["status"] == "corrupt"


def test_missing_timestamp_is_corrupt(tmp_path):
    # parses but carries no usable 'at' — cannot establish freshness
    p = _health_file(tmp_path, {"overall": "ok"})
    r = health_watch.classify_health(str(p), now=1000.0, deadline_s=900)
    assert r["status"] == "corrupt"


def test_unknown_overall_is_corrupt(tmp_path):
    p = _health_file(tmp_path, {"overall": "mystery", "at": 900})
    r = health_watch.classify_health(str(p), now=1000.0, deadline_s=900)
    assert r["status"] == "corrupt"


@pytest.mark.parametrize("at", [True, float("nan"), float("inf")])
def test_invalid_timestamp_is_corrupt(tmp_path, at):
    p = _health_file(tmp_path, {"overall": "ok", "at": at})
    assert health_watch.classify_health(
        str(p), now=1000.0, deadline_s=900)["status"] == "corrupt"


def test_unhashable_overall_is_corrupt(tmp_path):
    p = _health_file(tmp_path, {"overall": {}, "at": 990})
    assert health_watch.classify_health(
        str(p), now=1000.0, deadline_s=900)["status"] == "corrupt"


def test_stale_file_overrides_ok_body(tmp_path):
    # the file SAYS ok but it is older than the deadline — staleness
    # beats the recorded payload (a dead producer leaves a stale "ok").
    p = _health_file(tmp_path, {"overall": "ok", "at": 50, "run_id": 3})
    r = health_watch.classify_health(str(p), now=1000.0, deadline_s=900)
    assert r["status"] == "stale"
    assert r["health_at"] == 50
    assert r["overall"] == "ok"


def test_fresh_statuses_distinct(tmp_path):
    for overall, want in (("ok", "ok"), ("degraded", "degraded"),
                          ("failed", "failed")):
        p = _health_file(tmp_path, {"overall": overall, "at": 900})
        r = health_watch.classify_health(str(p), now=1000.0,
                                         deadline_s=900)
        assert r["status"] == want, overall


@pytest.mark.parametrize("code,meaning", [
    ("backup_retention_capacity", "保持上限"),
    ("backup_cipher_unavailable", "暗号化ツール"),
])
def test_known_backup_failure_reaches_operator_alert(tmp_path, capsys, code, meaning):
    _health_file(tmp_path, {"overall": "degraded", "at": 990,
                           "state_reasons": ["backup_not_verified"],
                           "backup": {"state": "degraded", "reasons": ["backup_failed"],
                                      "failure_code": code}})
    health_watch.main(["--home", str(tmp_path), "--now", "1000",
                       "--config", str(tmp_path / "none.json")])
    out = capsys.readouterr().out
    assert meaning in out
    assert "コード: degraded backup_not_verified" in out


def test_escrow_drill_overdue_reaches_health_watch_alert(tmp_path, capsys):
    _health_file(tmp_path, {"overall": "degraded", "at": 990,
                           "state_reasons": ["backup_not_verified"],
                           "backup": {"state": "degraded",
                                      "reasons": ["backup_escrow_drill_overdue"],
                                      "independent_escrow_interval_seconds": 31536000,
                                      "independent_escrow_overdue": True}})
    assert health_watch.main(["--home", str(tmp_path), "--now", "1000",
                              "--config", str(tmp_path / "none.json")]) == 0
    out = capsys.readouterr().out
    assert "バックアップの完了を確認できません" in out
    assert "コード: degraded backup_not_verified" in out


@pytest.mark.parametrize("code", [None, [], {}, True, "PRIVATE_CODE_CANARY"])
def test_unknown_backup_failure_code_is_not_relayed(tmp_path, code):
    p = _health_file(tmp_path, {"overall": "degraded", "at": 990,
                              "state_reasons": ["backup_not_verified"],
                              "backup": {"state": "degraded", "reasons": ["backup_failed"],
                                         "failure_code": code}})
    report = health_watch.classify_health(str(p), now=1000, deadline_s=900)
    text = "\n".join(health_alert_text._reason_rows(report, report["state_reasons"]))
    assert "PRIVATE_CODE_CANARY" not in text
    assert "バックアップの完了を確認できません" in text


def test_stale_backup_failure_cannot_describe_current_state(tmp_path):
    p = _health_file(tmp_path, {"overall": "degraded", "at": 50,
                              "state_reasons": ["backup_not_verified"],
                              "backup": {"state": "degraded", "reasons": ["backup_failed"],
                                         "failure_code": "backup_retention_capacity"}})
    report = health_watch.classify_health(str(p), now=1000, deadline_s=900)
    assert report["status"] == "stale"
    assert report.get("backup_failure_code") is None


@pytest.mark.parametrize("state", ["ok", "disabled", "invalid", None])
def test_non_failed_backup_block_cannot_supply_failure_cause(tmp_path, state):
    p = _health_file(tmp_path, {"overall": "degraded", "at": 990,
                              "state_reasons": ["backup_not_verified"],
                              "backup": {"state": state, "reasons": ["backup_failed"],
                                         "failure_code": "backup_retention_capacity"}})
    report = health_watch.classify_health(str(p), now=1000, deadline_s=900)
    assert report.get("backup_failure_code") is None


def test_boundary_age_is_fresh(tmp_path):
    p = _health_file(tmp_path, {"overall": "ok", "at": 100})
    r = health_watch.classify_health(str(p), now=1000.0, deadline_s=900)
    assert r["status"] == "ok"


@pytest.mark.parametrize(("at", "overshoot", "expected"), [
    (900, 0, "ok"), (900, 1, "degraded"), (50, 1, "stale"),
])
def test_run_deadline_overshoot_degrades_only_fresh_health(tmp_path, at, overshoot, expected):
    run = {"elapsed_s": 480 + overshoot, "overshoot_s": overshoot,
           "slowest_stage": "derive"}
    path = _health_file(tmp_path, {"overall": "ok", "at": at, "run": run})
    report = health_watch.classify_health(str(path), now=1000, deadline_s=900)
    assert report["status"] == expected
    assert report["run"] == run


def test_non_ok_reasons_and_last_success_reach_status_and_alert(tmp_path, capsys):
    _health_file(tmp_path, {
        "overall": "degraded", "at": 990, "last_ok_at": 400,
        "state_reasons": ["notification_held", "backup_not_verified"],
        "notify": {"held_reasons": {"send_outcome_unknown": 2},
                   "oldest_age_s": 120.5},
        "semantic_jobs": {"pending": 3, "oldest_age_s": 60},
        "extract_qc_jobs": {"pending": 0, "oldest_age_s": "bad"}})
    assert health_watch.main(["--home", str(tmp_path), "--now", "1000",
                              "--config", str(tmp_path / "none.json")]) == 0
    out = capsys.readouterr().out
    assert "コード: degraded notification_held,backup_not_verified" in out
    assert "最終正常 01-01 09:06" in out
    st = json.loads((tmp_path / "data" / "health_watch_status.json").read_text())
    assert st["held_reasons"] == {"send_outcome_unknown": 2}
    assert st["oldest_age_s"] == {"notify": 120.5, "semantic_jobs": 60,
                                  "extract_qc_jobs": None}
    # older health.json without the fields: unknown, never "no reason"
    _health_file(tmp_path, {"overall": "failed", "at": 995})
    r = health_watch.classify_health(
        str(tmp_path / "data" / "health.json"), now=1000, deadline_s=900)
    assert r["state_reasons"] is None and r["last_ok_at"] is None
    assert health_watch.main(["--home", str(tmp_path), "--now", "1001",
                              "--config", str(tmp_path / "none.json")]) == 0
    out = capsys.readouterr().out
    assert "コード: failed unknown" in out and "最終正常 不明" in out
    assert r["held_reasons"] is None
    assert r["oldest_age_s"] == {"notify": None, "semantic_jobs": None,
                                 "extract_qc_jobs": None}


@pytest.mark.parametrize("reasons,held", [
    ([1], {"ok_code": "x"}),
    ([None], {"code": None}),
    (["run_failed", 5], {"Free text": 1}),
    (["has space"], {"a\nb": 1}),
    (["run_failed\nINJECT"], {"code": True}),
])
def test_malformed_reason_fields_stay_unknown(tmp_path, capsys, reasons, held):
    _health_file(tmp_path, {"overall": "failed", "at": 995,
                            "state_reasons": reasons,
                            "notify": {"held_reasons": held}})
    assert health_watch.main(["--home", str(tmp_path), "--now", "1000",
                              "--config", str(tmp_path / "none.json")]) == 0
    assert "理由を特定できません" in capsys.readouterr().out
    st = json.loads((tmp_path / "data" / "health_watch_status.json").read_text())
    assert st["state_reasons"] is None and st["held_reasons"] is None


def test_well_formed_empty_reasons_mean_none(tmp_path):
    _health_file(tmp_path, {"overall": "failed", "at": 995,
                            "state_reasons": [],
                            "notify": {"held_reasons": {}}})
    r = health_watch.classify_health(
        str(tmp_path / "data" / "health.json"), now=1000, deadline_s=900)
    assert r["state_reasons"] == [] and r["held_reasons"] == {}


@pytest.mark.parametrize("now,printed", [(1000, ""),
                                         (5000, "理由を特定できません")])
def test_stale_never_shows_recorded_none_as_cause(tmp_path, capsys, now,
                                                  printed):
    _health_file(tmp_path, {"overall": "ok", "at": 995,
                            "state_reasons": []})
    r = health_watch.classify_health(
        str(tmp_path / "data" / "health.json"), now=now, deadline_s=900)
    if now == 5000:
        assert r["status"] == "stale" and r["state_reasons"] is None
        assert r["recorded_state_reasons"] == []
    else:
        assert r["status"] == "ok" and r["state_reasons"] == []
    # first observation of ok does not alert; seed a prior non-ok state
    (tmp_path / "data" / "health_watch.json").write_text(
        json.dumps({"last": {"status": "failed", "health_at": 1}}))
    assert health_watch.main(["--home", str(tmp_path), "--now", str(now),
                              "--config", str(tmp_path / "none.json")]) == 0
    output = capsys.readouterr().out
    assert (printed in output) if printed else output == ""


def test_out_of_range_counts_and_last_ok_stay_unknown(tmp_path):
    _health_file(tmp_path, {"overall": "failed", "at": 995,
                            "last_ok_at": -1,
                            "notify": {"held_reasons": {"x": -2}}})
    r = health_watch.classify_health(
        str(tmp_path / "data" / "health.json"), now=1000, deadline_s=900)
    assert r["last_ok_at"] is None and r["held_reasons"] is None


def test_deadline_derives_from_config_not_hardcode():
    cfg = {"health": {"tick_interval_s": 300, "max_missed_runs": 2}}
    assert health_policy.freshness_deadline(cfg) == 300 * 3
    cfg = {"health": {"tick_interval_s": 60, "max_missed_runs": 4}}
    assert health_policy.freshness_deadline(cfg) == 60 * 5
    # malformed/absent config -> documented defaults (600*3)
    assert health_policy.freshness_deadline({}) == 1800
    assert health_policy.freshness_deadline(
        {"health": {"tick_interval_s": "x", "max_missed_runs": -1}}) == 1800
    assert health_policy.freshness_deadline(
        {"health": {"tick_interval_s": float("inf"),
                    "max_missed_runs": 2}}) == 1800


@pytest.mark.parametrize("cfg", [{}, {"health": None},
                                 {"health": {"tick_interval_s": True}},
                                 {"health": {"tick_interval_s": 0}}])
def test_default_ten_minute_cadence_preserves_missed_run_window(tmp_path, cfg):
    _health_file(tmp_path, {"overall": "ok", "at": 1000})
    # Two missed ten-minute runs remain within the grace window; the
    # next expected run is the boundary, and only its absence is stale.
    for now in (1600, 2200, 2800):
        r = health_watch.evaluate(str(tmp_path), now=now, cfg=cfg)
        assert r["status"] == "ok" and not r["alert"]
        assert r["deadline_s"] == 1800
    r = health_watch.evaluate(str(tmp_path), now=2801, cfg=cfg)
    assert r["status"] == "stale" and r["alert"]


def test_default_ten_minute_cadence_deep_health_cannot_mask_stopped_unread(tmp_path):
    _health_file(tmp_path, {"overall": "ok", "at": 2800,
                            "unread_at": 1000})
    r = health_watch.evaluate(str(tmp_path), now=2800, cfg={})
    assert r["status"] == "ok" and not r["alert"]
    r = health_watch.evaluate(str(tmp_path), now=2801, cfg={})
    assert r["status"] == "stale" and r["evidence_at"] == 1000
    # A deep-only heartbeat cannot reset the unread freshness window.
    _health_file(tmp_path, {"overall": "ok", "at": 2900,
                            "unread_at": 1000})
    r = health_watch.evaluate(str(tmp_path), now=2900, cfg={})
    assert r["status"] == "stale" and not r["alert"]


def _eval(home, now):
    return health_watch.evaluate(home=str(home), now=now,
                                 cfg={"health": {"tick_interval_s": 300,
                                                 "max_missed_runs": 2}})


def _local_time(day, hour, minute):
    return time.mktime((2026, 9, day, hour, minute, 0, 0, 0, -1))






def test_first_ok_observation_does_not_alert(tmp_path):
    _health_file(tmp_path, {"overall": "ok", "at": 990})
    r = _eval(tmp_path, 1000.0)
    assert r["status"] == "ok" and not r["alert"]


def test_first_bad_observation_alerts_once(tmp_path):
    _health_file(tmp_path, {"overall": "ok", "at": 50})
    r = _eval(tmp_path, 1000.0)
    assert r["status"] == "stale" and r["alert"]
    # unchanged observation -> no second alert (no flood)
    r = _eval(tmp_path, 1060.0)
    assert r["status"] == "stale" and not r["alert"]


def test_realert_after_interval(tmp_path):
    _health_file(tmp_path, {"overall": "ok", "at": 50})
    _eval(tmp_path, 1000.0)
    r = _eval(tmp_path, 1000.0 + health_watch.REALERT_S + 1)
    assert r["status"] == "stale" and r["alert"]


def test_recovery_requires_fresh_observation(tmp_path):
    # miss two ticks -> stale; the watcher must NOT self-heal while the
    # producer is still silent, and must recover only on a NEW file.
    _health_file(tmp_path, {"overall": "ok", "at": 50})
    assert _eval(tmp_path, 1000.0)["alert"]
    assert not _eval(tmp_path, 1100.0)["alert"]
    # producer still silent -> still stale, still not ok
    assert _eval(tmp_path, 1200.0)["status"] == "stale"
    # a fresh health write after the failure -> recovery transition
    _health_file(tmp_path, {"overall": "ok", "at": 1190})
    r = _eval(tmp_path, 1250.0)
    assert r["status"] == "ok" and not r["alert"]  # recovery is observed internally
    assert not _eval(tmp_path, 1300.0)["alert"]


def test_fresh_degraded_every_tick_dedups_by_status(tmp_path):
    _health_file(tmp_path, {"overall": "degraded", "at": 990})
    assert _eval(tmp_path, 1000.0)["alert"]
    # every tick writes a new health_at; a persistent degraded state is
    # one event, not one alert per 5-minute tick
    for at in (1290, 1590, 1890):
        _health_file(tmp_path, {"overall": "degraded", "at": at})
        assert not _eval(tmp_path, at + 10.0)["alert"]
    # still re-alerted hourly while it persists
    t = 1000.0 + health_watch.REALERT_S
    _health_file(tmp_path, {"overall": "degraded", "at": t - 10})
    assert _eval(tmp_path, t)["alert"]
    # a different bad status is a transition -> immediate alert
    _health_file(tmp_path, {"overall": "failed", "at": t + 290})
    assert _eval(tmp_path, t + 300)["alert"]


def test_disk_low_alerts_on_transitions_only(tmp_path, capsys):
    def tick(at, low):
        _health_file(tmp_path, {"overall": "ok", "at": at,
                                "disk_low": low, "disk_free_mb": 900})
        return _eval(tmp_path, at + 10.0)

    assert not tick(990, False)["disk_alert"]
    r = tick(1290, True)
    assert r["disk_alert"] and r["disk_low"] and not r["alert"]
    assert not tick(1590, True)["disk_alert"]       # unchanged: silent
    # stale evidence keeps the last known value — no flap
    stale = _eval(tmp_path, 5000.0)
    assert stale["status"] == "stale" and stale["disk_low"]
    assert not stale["disk_alert"]
    r = tick(5100, False)
    assert not r["disk_alert"] and not r["disk_low"]  # recovery is silent
    assert not tick(5400, False)["disk_alert"]
    capsys.readouterr()
    _health_file(tmp_path, {"overall": "ok", "at": 5690, "disk_low": True,
                            "disk_free_mb": 800})
    health_watch.main(["--home", str(tmp_path), "--now", "5700",
                       "--config", str(tmp_path / "none.json")])
    assert "（残り 800 MB）" in capsys.readouterr().out



def test_continuous_ok_updates_stay_silent(tmp_path):
    # a fresh 'ok' file every tick must not alert — a healthy producer
    # writing on schedule is not an event
    _health_file(tmp_path, {"overall": "ok", "at": 700})
    assert not _eval(tmp_path, 1000.0)["alert"]    # first ok: silent
    _health_file(tmp_path, {"overall": "ok", "at": 990})
    assert not _eval(tmp_path, 1001.0)["alert"]    # ok -> ok: silent
    _health_file(tmp_path, {"overall": "ok", "at": 995})
    r = _eval(tmp_path, 1002.0)
    assert r["status"] == "ok" and not r["alert"]


def test_recovery_and_further_ok_are_silent(tmp_path):
    _health_file(tmp_path, {"overall": "ok", "at": 50})
    assert _eval(tmp_path, 1000.0)["alert"]        # stale alert
    _health_file(tmp_path, {"overall": "ok", "at": 1190})
    assert not _eval(tmp_path, 1250.0)["alert"]    # recovery: internal observation
    # keep writing healthy files — none of them is an event
    _health_file(tmp_path, {"overall": "ok", "at": 1290})
    assert not _eval(tmp_path, 1300.0)["alert"]
    _health_file(tmp_path, {"overall": "ok", "at": 1590})
    assert not _eval(tmp_path, 1600.0)["alert"]

def test_malformed_previous_state_does_not_stop_watcher(tmp_path):
    _health_file(tmp_path, {"overall": "degraded", "at": 990})
    state = tmp_path / "data" / "health_watch.json"
    state.write_text(json.dumps({"last": ["bad"],
                                 "alerted_at": "bad"}))
    report = _eval(tmp_path, 1000.0)
    assert report["status"] == "degraded"
    assert report["alert"]


def test_future_alert_timestamp_does_not_suppress_realert(tmp_path):
    _health_file(tmp_path, {"overall": "degraded", "at": 990})
    state = tmp_path / "data" / "health_watch.json"
    state.write_text(json.dumps({"last": {"status": "degraded",
                                          "health_at": 990},
                                 "alerted_at": 9999999999}))
    assert _eval(tmp_path, 1000.0)["alert"]


def test_status_file_is_machine_readable(tmp_path):
    _health_file(tmp_path, {"overall": "failed", "at": 990})
    _eval(tmp_path, 1000.0)
    st = json.loads((tmp_path / "data" / "health_watch_status.json")
                    .read_text())
    assert st["status"] == "failed" and st["deadline_s"] == 900
    assert "body" not in st and "text" not in st   # codes/counters only


def test_main_prints_only_on_alert(tmp_path, capsys):
    last = _local_time(27, 12, 0)
    _health_file(tmp_path, {"overall": "ok", "at": last})
    rc = health_watch.main(["--home", str(tmp_path), "--now",
                            str(_local_time(27, 12, 31))])
    assert rc == 0
    out = capsys.readouterr().out
    assert "stale" in out
    rc = health_watch.main(["--home", str(tmp_path), "--now",
                            str(_local_time(27, 12, 32))])
    assert rc == 0
    assert capsys.readouterr().out == ""     # deduped: silent


def test_main_stays_silent_on_ok_to_ok(tmp_path, capsys):
    _health_file(tmp_path, {"overall": "ok", "at": _local_time(27, 14, 55)})
    assert health_watch.main(["--home", str(tmp_path), "--now",
                              str(_local_time(27, 15, 0))]) == 0
    _health_file(tmp_path, {"overall": "ok", "at": _local_time(27, 15, 0)})
    assert health_watch.main(["--home", str(tmp_path), "--now",
                              str(_local_time(27, 15, 1))]) == 0
    assert capsys.readouterr().out == ""           # ok->ok prints nothing


def test_classify_evidence_at_follows_the_verdict(tmp_path):
    stale_unread = _health_file(tmp_path, {"overall": "ok", "at": 5000,
                                           "unread_at": 50})
    r = health_watch.classify_health(str(stale_unread), now=5000.0,
                                     deadline_s=900)
    assert r["status"] == "stale"
    assert r["evidence_at"] == 50 and r["health_at"] == 5000
    # unread newer than at: staleness is the health write, not unread
    stale_at = _health_file(tmp_path, {"overall": "ok", "at": 50,
                                       "unread_at": 800})
    r = health_watch.classify_health(str(stale_at), now=1000.0,
                                     deadline_s=900)
    assert r["status"] == "stale" and r["evidence_at"] == 50
    fresh = _health_file(tmp_path, {"overall": "degraded", "at": 990,
                                    "unread_at": 900})
    r = health_watch.classify_health(str(fresh), now=1000.0, deadline_s=900)
    assert r["status"] == "degraded" and r["evidence_at"] == 990


def test_jobs_only_refresh_does_not_realert_stale_unread(tmp_path):
    # fixed unread_at; health_at advances every 30 min like --jobs-only
    unread_at = 50.0
    t = 1000.0
    _health_file(tmp_path, {"overall": "ok", "at": t,
                            "unread_at": unread_at})
    first = _eval(tmp_path, t)
    assert first["status"] == "stale"
    assert first["alert"] is True

    _health_file(tmp_path, {"overall": "ok", "at": t + 1800,
                            "unread_at": unread_at})
    second = _eval(tmp_path, t + 1800)
    assert second["status"] == "stale"
    assert second["alert"] is False
    saved = json.loads((tmp_path / "data" / "health_watch.json").read_text())
    assert saved["last"]["evidence_at"] == unread_at
    assert saved["last"]["health_at"] == t + 1800

    _health_file(tmp_path, {"overall": "ok", "at": t + 3600,
                            "unread_at": unread_at})
    third = _eval(tmp_path, t + 3600)
    assert third["status"] == "stale"
    assert third["alert"] is False

    _health_file(tmp_path, {"overall": "ok",
                            "at": t + health_watch.REALERT_S,
                            "unread_at": unread_at})
    fourth = _eval(tmp_path, t + health_watch.REALERT_S)
    assert fourth["status"] == "stale"
    assert fourth["alert"] is True
    assert first["evidence_at"] == unread_at
    assert second["evidence_at"] == unread_at
    assert third["evidence_at"] == unread_at


def test_stale_unread_to_other_status_alerts_immediately(tmp_path):
    t = 1000.0
    _health_file(tmp_path, {"overall": "ok", "at": t, "unread_at": 50})
    assert _eval(tmp_path, t)["alert"] is True
    _health_file(tmp_path, {"overall": "failed", "at": t + 100,
                            "unread_at": t + 100})
    r = _eval(tmp_path, t + 110)
    assert r["status"] == "failed"
    assert r["alert"] is True


def test_old_state_without_evidence_at_still_dedups(tmp_path):
    _health_file(tmp_path, {"overall": "ok", "at": 50})
    state = tmp_path / "data" / "health_watch.json"
    state.write_text(json.dumps({
        "last": {"status": "stale", "health_at": 50},
        "alerted_at": 1000.0,
    }))
    r = _eval(tmp_path, 1100.0)
    assert r["status"] == "stale"
    assert r["alert"] is False


def test_non_numeric_state_timestamps_do_not_stop_watcher(tmp_path):
    _health_file(tmp_path, {"overall": "degraded", "at": 990})
    state = tmp_path / "data" / "health_watch.json"
    state.write_text(json.dumps({
        "last": {"status": "degraded", "health_at": "900",
                 "evidence_at": "nope"},
        "alerted_at": "yesterday",
    }))
    r = _eval(tmp_path, 1000.0)
    assert r["status"] == "degraded"
    assert r["alert"] is True


@pytest.mark.parametrize("raw", [b"\xff", b"[" * 10000 + b"]" * 10000],
                         ids=["invalid_utf8", "deep_json"])
def test_corrupt_bytes_do_not_stop_health_watch(tmp_path, raw):
    p = tmp_path / "health.json"
    p.write_bytes(raw)
    assert health_watch.classify_health(str(p), 1000, 900)["status"] == "corrupt"
    state = tmp_path / health_watch.STATE_REL
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_bytes(raw)
    report = health_watch.evaluate(str(tmp_path), now=1000, cfg={})
    assert report["status"] == "missing" and report["alert"]


def test_health_file_never_written_waits_one_deadline_then_alerts(tmp_path):
    # A new install: no producer output and no watcher state yet (deadline 900 s).
    first = _eval(tmp_path, 1000.0)
    assert first["status"] == "missing"
    assert first["alert"] is False and first["alert_held"] is True
    assert "delivery" not in first          # nothing is queued for sending while held
    held = _eval(tmp_path, 1899.0)
    assert held["alert"] is False and "delivery" not in held
    late = _eval(tmp_path, 1900.0)
    assert late["status"] == "missing" and late["alert"] is True
    assert late["delivery"]["outcome"] == "pending" and late["delivery"]["alert"] is True
    status = json.loads((tmp_path / health_watch.STATUS_REL).read_text())
    assert status["alert"] is True
    # The wait ends once: the same absence then follows the normal dedup.
    assert _eval(tmp_path, 1910.0)["alert"] is False


def test_first_write_wait_alerts_at_deadline_after_another_delivered_alert(tmp_path):
    assert _eval(tmp_path, 1000.0)["alert_held"] is True
    # A low-disk alert delivered during the wait stamps alerted_at (as _watch does).
    state_path = tmp_path / health_watch.STATE_REL
    state = json.loads(state_path.read_text())
    state["alerted_at"] = 1500.0
    state_path.write_text(json.dumps(state))
    late = _eval(tmp_path, 1900.0)
    assert late["status"] == "missing" and late["alert"] is True


def test_first_write_wait_holds_an_unverified_delivery_probe_on_a_slack_install(tmp_path, monkeypatch):
    # Before the first run there is no ledger to read: the probe is missing evidence, not a cause.
    cfg = {"health": {"tick_interval_s": 300, "max_missed_runs": 2},
           "notify": {"interactive": "slack", "slack": {
               "profile": "synthetic", "application_id": "A_SYNTHETIC", "team_id": "T_SYNTHETIC",
               "channel_id": "C_SYNTHETIC"}}}

    def unverified(home, cfg, now):
        return {"observed_at": now,
                "worker": {"state": "unknown", "reason": "worker_start_unverified", "started_at": None},
                "delivery": {"state": "unknown", "reason": "database_identity", "issues": [],
                             "queued": None, "sending": None, "unknown": None,
                             "oldest_created_at": None, "last_progress_at": None},
                "restart_request": {"state": "unverified", "at": None}}
    monkeypatch.setattr(health_watch, "_observe_delivery", unverified)
    first = health_watch.evaluate(str(tmp_path), now=1000.0, cfg=cfg)
    assert first["status"] == "missing" and first["state_reasons"] == ["notification_delivery_unverified"]
    assert first["alert"] is False and first["alert_held"] is True
    late = health_watch.evaluate(str(tmp_path), now=1900.0, cfg=cfg)
    assert late["alert"] is True and late["state_reasons"] == ["notification_delivery_unverified"]


def test_health_file_removed_after_first_write_alerts_at_once(tmp_path):
    p = _health_file(tmp_path, {"overall": "ok", "at": 990, "state_reasons": []})
    assert _eval(tmp_path, 1000.0)["alert"] is False
    p.unlink()
    report = _eval(tmp_path, 1010.0)
    assert report["status"] == "missing" and report["alert"] is True


def test_missing_health_file_with_prior_verdict_or_current_reason_alerts_at_once(tmp_path):
    # A watcher state from before the first-write marker already saw the file.
    upgraded = tmp_path / "upgraded"
    state = upgraded / health_watch.STATE_REL
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"last": {"status": "ok", "health_at": 900, "evidence_at": 900}}))
    assert _eval(upgraded, 1000.0)["alert"] is True
    # Another current reason is evidence of its own, not a first-run wait.
    blocked = health_watch.evaluate(str(tmp_path / "blocked"), now=1000.0, cfg={},
                                    config_blocked=True)
    assert blocked["status"] == "missing" and blocked["alert"] is True


def test_new_degraded_reason_alerts_but_flapping_reason_does_not(tmp_path):
    def tick(at, reasons):
        _health_file(tmp_path, {"overall": "degraded", "at": at,
                                "state_reasons": reasons})
        return _eval(tmp_path, at + 10.0)["alert"]
    assert not tick(390, ["notification_pending"])        # transient: held until the
    assert not tick(690, ["notification_pending"])        # third fresh observation
    assert tick(990, ["notification_pending"])
    assert not tick(1290, ["notification_pending"])
    # a new cause inside the same degraded episode is news
    assert tick(1590, ["collection_incomplete", "notification_pending"])
    # a reason that drops and returns within the episode stays silent
    assert not tick(1890, ["collection_incomplete"])
    assert not tick(2190, ["collection_incomplete", "notification_pending"])


def test_state_without_alerted_reasons_does_not_realert(tmp_path):
    _health_file(tmp_path, {"overall": "degraded", "at": 990,
                            "state_reasons": ["stage_errors"]})
    state = Path(tmp_path) / "data" / "health_watch.json"
    state.write_text(json.dumps({
        "last": {"status": "degraded", "health_at": 690,
                 "evidence_at": 690}, "alerted_at": 700.0}))
    assert not _eval(tmp_path, 1000.0)["alert"]


def test_recovery_needs_a_fresh_ok_file_and_leaves_a_bounded_record(tmp_path):
    _health_file(tmp_path, {"overall": "failed", "at": 990, "state_reasons": ["run_failed"]})
    assert _eval(tmp_path, 1000.0)["alert"]
    # the same failed file growing stale is not a recovery
    assert "recovered_from" not in _eval(tmp_path, 1000.0 + 7200)
    state_path = tmp_path / health_watch.STATE_REL
    assert "recoveries" not in json.loads(state_path.read_text())
    _health_file(tmp_path, {"overall": "ok", "at": 9000, "state_reasons": []})
    healed = _eval(tmp_path, 9010.0)
    assert healed["status"] == "ok" and not healed["alert"] and healed["recovered_from"] == "stale"
    assert json.loads(state_path.read_text())["recoveries"] == [{
        "recovered_at": 9010.0, "from": "stale", "health_at": 9000, "detected_at": 8200.0,
        "reasons": []}]
    assert "recovered_from" not in _eval(tmp_path, 9020.0)      # ok -> ok is not an event
    for cycle in range(health_watch.UNKNOWN_HISTORY + 2):
        at = 20_000 + cycle * 100
        _health_file(tmp_path, {"overall": "failed", "at": at, "state_reasons": ["run_failed"]})
        _eval(tmp_path, at + 1.0)
        _health_file(tmp_path, {"overall": "ok", "at": at + 50, "state_reasons": []})
        _eval(tmp_path, at + 51.0)
    kept = json.loads(state_path.read_text())["recoveries"]
    assert len(kept) == health_watch.UNKNOWN_HISTORY
    assert kept[-1]["from"] == "failed" and kept[-1]["reasons"] == ["run_failed"]


def test_main_delivers_alert_to_system_target(tmp_path, monkeypatch):
    import notify_sender
    sent = []
    monkeypatch.setattr(notify_sender, 'send',
                        lambda argv, text, **kw: sent.append((argv, text)))
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"notify_target": "slack:C12345678",
                               "notify_system_target": "slack:C87654321"}))
    _health_file(tmp_path, {"overall": "failed", "at": 990})
    args = ["--home", str(tmp_path), "--config", str(cfg)]
    assert health_watch.main(args + ["--now", "1000"]) == 0
    assert len(sent) == 1
    argv, text = sent[0]
    assert argv[argv.index("--to") + 1] == "slack:C87654321"
    assert "🔴 MCS監視: 収集が失敗しました" in text
    assert health_watch.main(args + ["--now", "1001"]) == 0
    assert len(sent) == 1                      # deduped: no second send


def test_alert_delivery_without_target_or_with_failing_sender_is_silent(
        tmp_path, monkeypatch):

    import notify_sender
    sent = []
    def boom(*a, **k):
        sent.append(a)
        raise notify_sender.SendFailed("sender down")
    monkeypatch.setattr(notify_sender, 'send', boom)
    import slack_channel_setup
    monkeypatch.setattr(slack_channel_setup, 'system_send_profile',
                        lambda root, cfg, target: 'synthetic-mcslog')
    assert health_watch.deliver_alert({}, "x") is False
    assert not sent
    assert health_watch.deliver_alert(
        {"notify_target": "slack:C12345678",
         "notify_system_target": "slack:C87654321"}, "x") is False
    assert len(sent) == 1
    argv = sent[0][0]
    assert argv[argv.index('--to') + 1] == 'slack:C87654321'
    assert argv[argv.index('-p') + 1] == 'synthetic-mcslog'


@pytest.mark.parametrize("disk_only", [False, True])
def test_known_unsent_alert_retries_without_waiting_for_hour(tmp_path, monkeypatch, disk_only):
    import notify_sender
    sent = []

    def send(argv, text, **kwargs):
        state = json.loads((tmp_path / health_watch.STATE_REL).read_text())
        assert state["delivery"]["outcome"] == "unknown"  # before crossing the wire
        sent.append(text)
        if len(sent) == 1:
            raise notify_sender.SendFailed("synthetic unavailable sender")

    monkeypatch.setattr(notify_sender, 'send', send)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"notify_target": "slack:C12345678",
                                 "notify_system_target": "slack:C87654321"}))
    _health_file(tmp_path, {"overall": "ok" if disk_only else "failed", "at": 990,
                            "disk_low": disk_only, "disk_free_mb": 123})
    args = ["--home", str(tmp_path), "--config", str(config)]
    for now in (1000, 1001, 1060, 1061):
        assert health_watch.main(args + ["--now", str(now)]) == 0
    assert len(sent) == 2
    state = json.loads((tmp_path / health_watch.STATE_REL).read_text())
    status = json.loads((tmp_path / health_watch.STATUS_REL).read_text())
    assert state["delivery"]["outcome"] == status["delivery"]["outcome"] == "delivered"
    assert state["alerted_at"] == 1060
    assert state.get("detected_at") == (None if disk_only else 1000)


@pytest.mark.parametrize("error", ["uncertain", "unclassified"])
def test_unknown_alert_is_held_until_a_different_verdict(tmp_path, monkeypatch, error):
    import notify_sender
    sent = []

    def send(*args, **kwargs):
        sent.append(args)
        raise (notify_sender.SendUncertain("synthetic timeout")
               if error == "uncertain" else RuntimeError("synthetic unknown"))

    monkeypatch.setattr(notify_sender, 'send', send)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"notify_target": "slack:C12345678",
                               "notify_system_target": "slack:C87654321"}))
    args = ["--home", str(tmp_path), "--config", str(cfg)]
    for now in (1000, 1060, 5000):
        _health_file(tmp_path, {"overall": "failed", "at": now - 1})
        health_watch.main(args + ["--now", str(now)])
    assert len(sent) == 1                    # hourly detection is not an unknown retry
    assert json.loads((tmp_path / health_watch.STATE_REL).read_text())["delivery"]["outcome"] == "unknown"
    _health_file(tmp_path, {"overall": "ok", "at": 5000})
    health_watch.main(args + ["--now", "5001"])
    assert len(sent) == 1                    # recovery never crosses the wire
    state = json.loads((tmp_path / health_watch.STATE_REL).read_text())
    assert len(state["unknown_deliveries"]) == 1
    assert state["unknown_deliveries"][0]["outcome"] == "unknown"
    assert "delivery" not in state
    # A later real bad episode is a new alert, not a blind retry of the old send.
    _health_file(tmp_path, {"overall": "failed", "at": 5060})
    health_watch.main(args + ["--now", "5061"])
    assert len(sent) == 2



def test_unknown_alert_realerts_after_interval(tmp_path, monkeypatch):
    import notify_sender
    sent = []

    def send(*args, **kwargs):
        sent.append(args)
        raise notify_sender.SendUncertain("synthetic timeout")

    monkeypatch.setattr(notify_sender, 'send', send)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"notify_target": "slack:C12345678",
                               "notify_system_target": "slack:C87654321"}))
    args = ["--home", str(tmp_path), "--config", str(cfg)]
    later = 1000 + health_watch.REALERT_S + 1
    for now in (1000, 1060, later, later + 60):
        _health_file(tmp_path, {"overall": "failed", "at": now - 1})
        health_watch.main(args + ["--now", str(now)])
    # A lost send must not silence a persisting incident: the periodic
    # re-alert is a new alert, and still only one per interval.
    assert len(sent) == 2
    state = json.loads((tmp_path / health_watch.STATE_REL).read_text())
    assert len(state["unknown_deliveries"]) == 1


def test_unknown_delivery_history_is_bounded(tmp_path, monkeypatch):

    import notify_sender
    def send(*args, **kwargs):
        raise notify_sender.SendUncertain("synthetic timeout")

    monkeypatch.setattr(notify_sender, 'send', send)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"notify_target": "slack:C12345678",
                               "notify_system_target": "slack:C87654321"}))
    args = ["--home", str(tmp_path), "--config", str(cfg)]
    _health_file(tmp_path, {"overall": "failed", "at": 999})
    health_watch.main(args + ["--now", "1000"])
    path = tmp_path / health_watch.STATE_REL
    state = json.loads(path.read_text())
    state["unknown_deliveries"] = [{"outcome": "unknown", "n": i} for i in range(80)]
    path.write_text(json.dumps(state))
    _health_file(tmp_path, {"overall": "ok", "at": 5000})
    health_watch.main(args + ["--now", "5001"])
    held = json.loads(path.read_text())["unknown_deliveries"]
    assert len(held) == health_watch.UNKNOWN_HISTORY
    assert held[-1]["outcome"] == "unknown" and "n" not in held[-1]   # newest kept


@pytest.mark.parametrize("size", [0, 1, 49, 50, 5000])
def test_unknown_archive_copies_only_retained_history(size):
    # Given: full iteration would copy discarded records unnecessarily.
    class SliceOnlyHistory(list):
        def __iter__(self):
            raise AssertionError("whole history must not be iterated")

    history = SliceOnlyHistory({"outcome": "unknown", "n": i} for i in range(size))
    delivery = {"outcome": "unknown", "n": 9999}
    state = {"unknown_deliveries": history}
    expected = [*history[-(health_watch.UNKNOWN_HISTORY - 1):], delivery]
    # When
    health_watch._archive_unknown(state, delivery)
    # Then
    assert state["unknown_deliveries"] == expected
    assert state["unknown_deliveries"][-1] is not delivery
    assert len(history) == size


@pytest.mark.parametrize("history", [None, {}, "invalid"])
def test_unknown_archive_accepts_non_list_history(history):
    # Given
    delivery = {"outcome": "unknown"}
    state = {"unknown_deliveries": history}
    # When
    health_watch._archive_unknown(state, delivery)
    # Then
    assert state["unknown_deliveries"] == [delivery]
    assert state["unknown_deliveries"][0] is not delivery


@pytest.mark.parametrize("outcome", ["pending", "not_sent"])
@pytest.mark.parametrize("disk_only", [False, True])
def test_healthy_recovery_supersedes_unsent_alert_without_stdout_or_send(
        tmp_path, monkeypatch, capsys, outcome, disk_only):
    calls = []
    monkeypatch.setattr(health_watch, "deliver_alert", lambda cfg, text, *, config_path=None: calls.append(text) or False)
    _health_file(tmp_path, {"overall": "ok" if disk_only else "failed", "at": 990,
                            "disk_low": disk_only})
    previous = health_watch.evaluate(str(tmp_path), 1000, cfg={})
    path = tmp_path / health_watch.STATE_REL
    state = json.loads(path.read_text())
    state["delivery"].update(outcome=outcome, attempted_at=1000)
    path.write_text(json.dumps(state))
    _health_file(tmp_path, {"overall": "ok", "at": 1060, "disk_low": False,
                            "state_reasons": ["notification_pending"]})
    assert health_watch._watch(SimpleNamespace(home=str(tmp_path), now=1061), {}) == 0
    assert calls == [] and capsys.readouterr().out == ""
    state = json.loads(path.read_text())
    status = json.loads((tmp_path / health_watch.STATUS_REL).read_text())
    assert state["delivery"]["outcome"] == "superseded"
    assert state["delivery"]["key"] == previous["delivery"]["key"]
    assert state["last"]["status"] == status["status"] == "ok"
    assert status["state_reasons"] == ["notification_pending"]
    assert not status["alert"] and not status["disk_alert"]


def test_healthy_status_cannot_be_rendered_as_legacy_alert_but_low_disk_remains():
    report = {"status": "ok", "alert": True, "disk_alert": True, "disk_low": False}
    assert health_alert_text._alert_lines(report) == []
    assert health_alert_text._alert_lines({**report, "disk_low": True, "disk_free_mb": 123}) == [
        "🟠 MCS監視: 空き容量不足",
        "影響: 保存に遅れや不具合があります。",
        "原因と対処:",
        "・ディスクの空き容量が不足しています（残り 123 MB）",
        "　→ 不要なファイルを削除するか保存先を広げる",
        "照会コード: MCS-HLT-DISK-LOW",
        "コード: disk_low"]


def test_unsent_combined_alert_retries_only_still_low_disk_after_health_recovers(
        tmp_path, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(health_watch, "deliver_alert", lambda cfg, text, *, config_path=None: calls.append(text) or True)
    _health_file(tmp_path, {"overall": "failed", "at": 990, "disk_low": True})
    health_watch.evaluate(str(tmp_path), 1000, cfg={})
    _health_file(tmp_path, {"overall": "ok", "at": 1060, "disk_low": True, "disk_free_mb": 123})
    assert health_watch._watch(SimpleNamespace(home=str(tmp_path), now=1061), {}) == 0
    assert calls == ["\n".join([
        "🟠 MCS監視: 空き容量不足",
        "影響: 保存に遅れや不具合があります。",
        "原因と対処:",
        "・ディスクの空き容量が不足しています（残り 123 MB）",
        "　→ 不要なファイルを削除するか保存先を広げる",
        "照会コード: MCS-HLT-DISK-LOW",
        "コード: disk_low"])]
    assert capsys.readouterr().out == ""


def test_unknown_combined_alert_is_not_retried_when_only_disk_recovers(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(health_watch, "deliver_alert", lambda cfg, text, *, config_path=None: calls.append(text))
    _health_file(tmp_path, {"overall": "failed", "at": 990, "disk_low": True})
    assert health_watch._watch(SimpleNamespace(home=str(tmp_path), now=1000), {}) == 0
    path = tmp_path / health_watch.STATE_REL
    witness = json.loads(path.read_text())["delivery"]
    _health_file(tmp_path, {"overall": "failed", "at": 5000, "disk_low": False})
    assert health_watch._watch(SimpleNamespace(home=str(tmp_path), now=5001), {}) == 0
    assert len(calls) == 1
    assert json.loads(path.read_text())["delivery"] == witness

def test_alert_witness_write_failure_prevents_send(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(health_watch, "deliver_alert", lambda *args, config_path=None: sent.append(args))
    real_publish = safe_io.atomic_publish_text
    state_writes = []

    def publish(path, text):
        if path == str(tmp_path / health_watch.STATE_REL):
            state_writes.append(text)
            if len(state_writes) == 2:
                raise OSError("synthetic disk full")
        real_publish(path, text)

    monkeypatch.setattr(safe_io, 'atomic_publish_text', publish)
    _health_file(tmp_path, {"overall": "failed", "at": 990})
    args = ["--home", str(tmp_path), "--config", str(tmp_path / "none.json")]
    assert health_watch.main(args + ["--now", "1000"]) == 1
    assert not sent
    assert health_watch.main(args + ["--now", "1001"]) == 0
    assert len(sent) == 1                    # provably never sent, retry remains durable


def test_unknown_delivery_is_not_resent_when_a_reason_drops(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(health_watch, "deliver_alert", lambda *args, config_path=None: calls.append(args))
    args = ["--home", str(tmp_path), "--config", str(tmp_path / "none.json")]
    for at in (390, 690, 990):         # transient reasons alert on the third observation
        _health_file(tmp_path, {"overall": "degraded", "at": at,
                                "state_reasons": ["stage_errors", "collection_incomplete"]})
        health_watch.main(args + ["--now", str(at + 10)])
    assert len(calls) == 1
    _health_file(tmp_path, {"overall": "degraded", "at": 5000,
                            "state_reasons": ["stage_errors"]})
    health_watch.main(args + ["--now", "5001"])
    assert len(calls) == 1                   # hourly detection does not resolve uncertainty


def test_watcher_crash_after_send_keeps_unknown_witness(tmp_path, monkeypatch):
    calls = []

    def send(*args, config_path=None):
        calls.append(args)
        raise KeyboardInterrupt

    monkeypatch.setattr(health_watch, "deliver_alert", send)
    _health_file(tmp_path, {"overall": "failed", "at": 990})
    args = ["--home", str(tmp_path), "--config", str(tmp_path / "none.json")]
    with pytest.raises(KeyboardInterrupt):
        health_watch.main(args + ["--now", "1000"])
    health_watch.main(args + ["--now", "1060"])
    assert len(calls) == 1


def test_delivery_result_write_failure_reports_error_and_holds_next_send(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(health_watch, "deliver_alert", lambda *args, config_path=None: calls.append(args) or True)
    real_publish = safe_io.atomic_publish_text
    writes = []

    def publish(path, text):
        if path == str(tmp_path / health_watch.STATE_REL):
            writes.append(text)
            if len(writes) == 3:
                raise OSError("synthetic unavailable result store")
        real_publish(path, text)

    monkeypatch.setattr(safe_io, 'atomic_publish_text', publish)
    _health_file(tmp_path, {"overall": "failed", "at": 990})
    args = ["--home", str(tmp_path), "--config", str(tmp_path / "none.json")]
    assert health_watch.main(args + ["--now", "1000"]) == 1
    report = json.loads((tmp_path / health_watch.STATUS_REL).read_text())
    assert report["delivery_error"] == "state_persist_failed"
    assert report["delivery"]["outcome"] == "delivered"
    assert json.loads((tmp_path / health_watch.STATE_REL).read_text())["delivery"]["outcome"] == "unknown"
    assert health_watch.main(args + ["--now", "1060"]) == 0
    assert len(calls) == 1


def test_detection_state_write_failure_still_reports_delivery_error(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(health_watch, "deliver_alert", lambda *args, config_path=None: calls.append(args))
    publish = safe_io.atomic_publish_text

    def fail_state(path, text):
        if path == str(tmp_path / health_watch.STATE_REL):
            raise PermissionError("synthetic unreadable state file")
        publish(path, text)

    monkeypatch.setattr(safe_io, 'atomic_publish_text', fail_state)
    _health_file(tmp_path, {"overall": "failed", "at": 990})
    assert health_watch.main(["--home", str(tmp_path), "--now", "1000",
                              "--config", str(tmp_path / "none.json")]) == 1
    report = json.loads((tmp_path / health_watch.STATUS_REL).read_text())
    assert report["delivery_error"] == "state_persist_failed"
    assert not calls


def test_overlapping_watchers_do_not_send_twice(tmp_path, monkeypatch):
    calls = []
    args = ["--home", str(tmp_path), "--config", str(tmp_path / "none.json")]

    def send(*unused, config_path=None):
        calls.append(True)
        health_watch.main(args + ["--now", "1001"])
        return True

    monkeypatch.setattr(health_watch, "deliver_alert", send)
    _health_file(tmp_path, {"overall": "failed", "at": 990})
    health_watch.main(args + ["--now", "1000"])
    assert calls == [True]


def test_disk_alert_never_echoes_a_non_numeric_producer_field(tmp_path, capsys):
    _health_file(tmp_path, {"overall": "ok", "at": 990, "disk_low": True,
                            "disk_free_mb": "synthetic private free text"})
    health_watch.main(["--home", str(tmp_path), "--now", "1000",
                       "--config", str(tmp_path / "none.json")])
    output = capsys.readouterr().out
    assert "synthetic private free text" not in output
    assert "残り 不明" in output


def test_alert_text_is_japanese_with_jst_times():
    lines = health_alert_text._alert_lines({
        "status": "degraded", "alert": True, "disk_alert": False, "disk_low": False,
        "state_reasons": ["stage_errors", "notification_pending"],
        "last_ok_at": 0, "health_at": 3600})
    assert lines == ["🟠 MCS監視: 一部に異常があります",
                     "影響: 通知に遅れや不具合があります。",
                     "原因と対処:",
                     "・収集または収集後の処理でエラーがありました",
                     "　→ 次回の収集で再試行されます。続く場合は data/mcs.log を確認",
                     "・送信待ちの通知があります",
                     "　→ python3 mcs/ops/mcs_setup.py doctor で現在の待ち理由を確認。記録だけでは再送可否を判断できません",
                     "全監視項目の最終正常 01-01 09:00 / 最新記録 01-01 10:00（JST）",
                     "照会コード: MCS-HLT-STAGE-ERRORS,MCS-HLT-NOTIFICATION-PENDING",
                     "コード: degraded stage_errors,notification_pending"]


def test_alert_counts_pending_notifications_and_names_a_jev_block():
    lines = health_alert_text._alert_lines({
        "status": "degraded", "alert": True, "disk_alert": False, "disk_low": False,
        "run_status": "ok", "notify_pending": 2,
        "state_reasons": ["notification_pending", "semantic_jev_payment_required"],
        "oldest_age_s": {"notify": 63514.1, "semantic_jobs": None, "extract_qc_jobs": None},
        "last_ok_at": 0, "health_at": 3600})
    assert lines[1] == "影響: 通知・意味チェック（任意機能）に遅れや不具合があります。収集は動いています。"
    assert "・送信待ちの通知があります 2件（最古 17.6時間）" in lines
    assert "・TypeSafe Jev が支払い未了（HTTP 402）を返しています" in lines
    text = "\n".join(lines)
    assert "要約通知は遅れる場合があります" in text
    assert "収集・通知には影響しません" not in text
    assert all("AI" not in ln for ln in lines)


def test_degraded_flapping_does_not_realert_until_interval(tmp_path):
    import collection_diagnostics

    def tick(now, overall, reasons):
        health = {"overall": overall, "at": now - 1, "state_reasons": reasons}
        if "stage_errors" in reasons:    # a transient-only error breakdown (time-outs)
            health["collection_diagnostics"] = {
                "observed_at": now - 1,
                "errors": collection_diagnostics.error_counts(["deadline_exceeded"]),
                "incomplete": collection_diagnostics.unknown_incomplete()}
        _health_file(tmp_path, health)
        return health_watch.evaluate(str(tmp_path), now, cfg={})["alert"]
    assert not tick(400, "degraded", ["stage_errors"])        # transient: held twice
    assert not tick(700, "degraded", ["stage_errors"])
    assert tick(1000, "degraded", ["stage_errors"])
    assert not tick(1600, "ok", [])
    assert not tick(2200, "degraded", ["stage_errors"])       # same episode: quiet
    assert tick(2800, "degraded", ["stage_errors", "disk_low"])  # new non-transient reason
    assert not tick(3400, "ok", [])
    assert tick(4000, "failed", ["run_failed"])               # severe: always
    assert not tick(4600, "ok", [])
    later = 4000 + health_watch.REALERT_S
    # after the interval a returning transient reason is a new streak again
    assert not tick(later, "degraded", ["stage_errors"])
    assert not tick(later + 600, "degraded", ["stage_errors"])
    assert tick(later + 1200, "degraded", ["stage_errors"])


def test_standalone_owned_reason_is_shown_in_japanese():
    text = "\n".join(health_alert_text._reason_rows({}, ["standalone_owned"]))
    assert "standalone_owned" not in text
    assert "独立動作が配送を担当しています" in text


@pytest.mark.parametrize("runtime_mode", [None, "hermes", "standalone"])
@pytest.mark.parametrize("reason", ["run_failed", "stage_errors", "stall_check_failed",
                                    "unread_collection_unknown"])
def test_collection_alert_points_to_wrapper_collection_log(runtime_mode, reason):
    report = {"status": "degraded", "alert": True, "disk_alert": False,
              "disk_low": False, "state_reasons": [reason], "health_at": 3600}
    if runtime_mode is not None:
        report["runtime_mode"] = runtime_mode
    text = "\n".join(health_alert_text._alert_lines(report))
    assert "data/run_check.log" not in text
    # Standalone jobs and the collection wrapper use the same canonical sink.
    assert "data/mcs_check.log" not in text
    if reason == "stall_check_failed":
        # the bounded observation record lives in health.json, not the run log
        assert "data/health.json の stall_check を確認" in text
        assert "data/mcs.log" not in text
    else:
        assert "data/mcs.log" in text


def test_standalone_check_stall_names_unified_log():
    text = "\n".join(health_alert_text._alert_lines({
        "status": "degraded", "alert": True, "disk_alert": False, "disk_low": False,
        "runtime_mode": "standalone", "state_reasons": ["standalone_check_stalled"],
        "health_at": 3600}))
    assert "data/mcs.log を確認" in text
    assert "data/run_check.log" not in text


def test_disk_only_alert_explains_problem_impact_action_and_query_code():
    report = {"status": "ok", "alert": False, "disk_alert": True, "disk_low": True,
              "disk_free_mb": 123, "run_status": "ok", "health_at": 3600}
    lines = health_alert_text._alert_lines(report)
    assert lines[0] == "🟠 MCS監視: 空き容量不足"
    assert lines[1].startswith("影響: ") and "保存" in lines[1]
    assert "・ディスクの空き容量が不足しています（残り 123 MB）" in lines
    assert "　→ 不要なファイルを削除するか保存先を広げる" in lines
    assert "照会コード: MCS-HLT-DISK-LOW" in lines
    assert lines[-1] == "コード: disk_low"


def test_query_codes_come_only_from_whitelisted_reasons():
    report = {"status": "degraded", "alert": True, "disk_alert": False, "disk_low": False,
              "state_reasons": ["disk_low", "synthetic_private_reason"], "health_at": 3600}
    text = "\n".join(health_alert_text._alert_lines(report))
    assert "照会コード: MCS-HLT-DISK-LOW,MCS-HLT-UNKNOWN" in text
    assert "synthetic_private_reason" not in text
    empty = "\n".join(health_alert_text._alert_lines(
        {"status": "degraded", "alert": True, "disk_alert": False, "disk_low": False,
         "state_reasons": [], "health_at": 3600}))
    assert "照会コード: MCS-HLT-UNKNOWN" in empty


def test_cloud_resume_and_doctor_guidance_are_complete_existing_commands():
    text = "\n".join(health_alert_text._reason_rows({}, ["cloud_llm_auth_error"]))
    assert "python3 mcs/ops/mcs_setup.py cloud-llm resume --confirm-human --reason '確認理由'" in text
    pending = "\n".join(health_alert_text._reason_rows({}, ["notification_pending"]))
    assert "python3 mcs/ops/mcs_setup.py doctor" in pending


@pytest.mark.parametrize(("platform", "present", "absent"), [
    ("darwin", "launchctl kickstart -k gui/$(id -u)/ai.mcs.lineworks", "systemctl --user restart"),
    ("linux", "systemctl --user restart hermes-mcs-lineworks.service", "launchctl kickstart"),
    ("freebsd", None, None),
])
def test_lineworks_restart_guidance_follows_the_host_os(monkeypatch, platform, present, absent):
    monkeypatch.setattr(sys, "platform", platform)
    text = "\n".join(health_alert_text._reason_rows(
        {"status": "degraded", "notify_transport": "lineworks"}, ["worker_start_failed"]))
    if present:
        assert present in text and absent not in text
    else:
        assert "ai.mcs.lineworks" in text and "hermes-mcs-lineworks.service" in text


def test_attachment_ocr_failure_guidance_uses_only_the_verified_pair():
    base = {"status": "degraded", "alert": True, "disk_alert": False, "disk_low": False,
            "state_reasons": ["attachment_ocr_processing_failed"],
            "last_ok_at": 0, "health_at": 3600}
    legacy = "\n".join(health_alert_text._reason_rows(base, ["attachment_ocr_processing_failed"]))
    assert "表の行列対応" not in legacy and "自動再試行" not in legacy
    report = {**base, "attachment_ocr": {
        "state": "failed", "reason": "attachment_ocr_processing_failed", "pending_failed": 3,
        "failure_reason_counts": {"output_schema_table_overlap": 2}, "exhausted_failed": 1}}
    text = "\n".join(health_alert_text._reason_rows(report, ["attachment_ocr_processing_failed"]))
    assert "観測範囲の記録のうち2件は表の行列対応を確定できず未採用です" in text
    assert "元の添付を確認してください" in text
    assert "照会コード" in text and "doctor --share" in text
    # the overlap classification replaces the general settings guidance
    assert "OCRの設定・実行環境" not in text
    # exhaustion is not termination: pending retry targets display as still retrying
    # without a proven-stop count the display states only the observed fact:
    # unresolved records whose stop status is unconfirmed, never "still retrying"
    assert "未解消の記録が3件（再試行の停止状況は確認できていません）" in text
    assert "再試行を続ける記録" not in text
    assert "自動再試行が上限に到達" not in text
    assert "再起動" not in text and "復元" not in text and "全件" not in text
    # other failure reasons keep the general guidance alongside the overlap note
    mixed = {**base, "attachment_ocr": {
        "failure_reason_counts": {"output_schema_table_overlap": 1, "engine_inference_failed": 2},
        "exhausted_failed": 0}}
    mixed_text = "\n".join(health_alert_text._reason_rows(mixed, ["attachment_ocr_processing_failed"]))
    assert "表の行列対応を確定できず未採用" in mixed_text
    assert "あわせてOCRの設定・実行環境と直近の実行結果を確認してください" in mixed_text
    # exhausted alone keeps the general guidance and stays unjoined to overlap
    exhausted_only = {**base, "attachment_ocr": {
        "failure_reason_counts": {"timeout": 2}, "exhausted_failed": 2,
        "pending_failed": 2, "queue_status": "known"}}
    exhausted_text = "\n".join(health_alert_text._reason_rows(
        exhausted_only, ["attachment_ocr_processing_failed"]))
    assert "OCRの設定・実行環境と直近の実行結果を確認してください" in exhausted_text
    assert "自動再試行が上限に到達" not in exhausted_text
    assert "再試行が止まっている" not in exhausted_text
    assert "再試行を続ける記録" not in exhausted_text
    assert "未解消の記録が2件" in exhausted_text
    assert "表の行列対応" not in exhausted_text
    for bad in ({"failure_reason_counts": {"output_schema_table_overlap": 1}},
                {"failure_reason_counts": {"output_schema_table_overlap": 1}, "exhausted_failed": True},
                {"failure_reason_counts": "x", "exhausted_failed": 1}):
        bad_text = "\n".join(health_alert_text._reason_rows(
            {**base, "attachment_ocr": bad}, ["attachment_ocr_processing_failed"]))
        assert "表の行列対応" not in bad_text and "自動再試行" not in bad_text
    quiet = "\n".join(health_alert_text._reason_rows(
        {**base, "attachment_ocr": {"failure_reason_counts": {"other_reason": 2},
                                    "exhausted_failed": 0}},
        ["attachment_ocr_processing_failed"]))
    assert "表の行列対応" not in quiet and "自動再試行" not in quiet
    alert = "\n".join(health_alert_text._alert_lines(report))
    assert "照会コード: MCS-HLT-ATTACHMENT-OCR-PROCESSING-FAILED" in alert


def test_attachment_ocr_latest_run_failure_displays_without_a_valid_queue_breakdown():
    """Review regression: failed=1 with no valid aggregate breakdown must still
    show the concrete latest-run count (the queue conditions must not swallow it)."""
    base = {"status": "degraded", "alert": True, "disk_alert": False, "disk_low": False,
            "state_reasons": ["attachment_ocr_processing_failed"],
            "last_ok_at": 0, "health_at": 3600}
    for broken in ({"failed": 1},
                   {"failed": 1, "failure_reason_counts": "x", "exhausted_failed": 1},
                   {"failed": 1, "failure_reason_counts": {"timeout": 1}},
                   {"failed": 1, "pending_failed": "x"}):
        text = "\n".join(health_alert_text._reason_rows(
            {**base, "attachment_ocr": broken}, ["attachment_ocr_processing_failed"]))
        assert "直近の実行で失敗した記録が1件あります（未解消の記録に含まれ得ます）" in text, broken


def test_attachment_ocr_unproven_retry_never_displays_as_still_retrying():
    """Review regression: pending_failed without policy_rejected_exhausted is not
    proof of continuing retry (a bad next_try keeps the worker idle), so the
    display must state the unresolved observation without a retry claim, and an
    unmeasurable stop classification must not be zero-filled into the active count."""
    base = {"status": "degraded", "alert": True, "disk_alert": False, "disk_low": False,
            "state_reasons": ["attachment_ocr_processing_failed"],
            "last_ok_at": 0, "health_at": 3600}
    report = {**base, "attachment_ocr": {
        "state": "failed", "reason": "attachment_ocr_processing_failed",
        "pending_failed": 1, "queue_status": "known",
        "failure_reason_counts": {"timeout": 1}, "exhausted_failed": 1}}
    text = "\n".join(health_alert_text._reason_rows(report, ["attachment_ocr_processing_failed"]))
    assert "再試行を続ける記録" not in text
    assert "再試行の停止が確認されていない" not in text
    assert "未解消の記録が1件（再試行の停止状況は確認できていません）" in text
    assert "再試行が止まっている記録が0件" not in text


@pytest.mark.parametrize('reasons', [['disk_low'], ['notification_held']])
def test_combined_disk_warning_is_explained_once_without_suppressing_it(reasons):
    report = {'status': 'degraded', 'alert': True, 'disk_alert': True, 'disk_low': True,
              'state_reasons': reasons, 'disk_free_mb': 100, 'health_at': 0}
    text = '\n'.join(health_alert_text._alert_lines(report))
    assert text.count('MCS-HLT-DISK-LOW') == 1
    assert text.count('ディスクの空き容量が不足しています') == 1
    assert '100 MB' in text


@pytest.mark.parametrize('reason', [None, False, [], {}, {'body': 'synthetic_private_reason'}])
def test_malformed_reason_values_are_unknown_instead_of_crashing_the_alert(reason):
    report = {'status': 'degraded', 'alert': True, 'disk_alert': False, 'disk_low': False,
              'state_reasons': [reason], 'health_at': 0}
    text = '\n'.join(health_alert_text._alert_lines(report))
    assert 'MCS-HLT-UNKNOWN' in text and text.endswith('コード: degraded unknown')
    assert 'synthetic_private_reason' not in text


def test_attachment_ocr_display_separates_retrying_stopped_and_latest_failure():
    """r2 control: pending 33 / stopped 13 / latest-run failed 1 displays as
    20 retrying, 13 stopped and 1 latest-run failure, each stated separately."""
    base = {"status": "degraded", "alert": True, "disk_alert": False, "disk_low": False,
            "state_reasons": ["attachment_ocr_processing_failed"],
            "last_ok_at": 0, "health_at": 3600}
    report = {**base, "attachment_ocr": {
        "state": "failed", "reason": "attachment_ocr_processing_failed",
        "pending_failed": 33, "failed": 1, "queue_status": "known",
        "failure_reason_counts": {"output_schema_table_overlap": 13, "timeout": 20},
        "exhausted_failed": 20, "policy_rejected_exhausted": 13}}
    text = "\n".join(health_alert_text._reason_rows(report, ["attachment_ocr_processing_failed"]))
    assert "再試行の停止が確認されていない未解消の記録が20件" in text
    assert "再試行を続ける記録" not in text
    assert "再試行が止まっている記録が13件" in text
    assert "直近の実行で失敗した記録が1件あります（未解消の記録に含まれ得ます）" in text
    assert "自動再試行が上限に到達" not in text
    assert "件数は確認できた範囲" not in text  # known queue needs no partial note


def test_attachment_ocr_partial_observation_states_counts_are_observed_range_only():
    base = {"status": "degraded", "alert": True, "disk_alert": False, "disk_low": False,
            "state_reasons": ["attachment_ocr_processing_failed"],
            "last_ok_at": 0, "health_at": 3600}
    report = {**base, "attachment_ocr": {
        "state": "failed", "reason": "attachment_ocr_processing_failed",
        "pending_failed": 5, "failed": 0, "queue_status": "partial",
        "failure_reason_counts": {"timeout": 5}, "exhausted_failed": 2}}
    text = "\n".join(health_alert_text._reason_rows(report, ["attachment_ocr_processing_failed"]))
    assert "未解消の記録が5件（再試行の停止状況は確認できていません）" in text
    assert "再試行を続ける記録" not in text
    assert "件数は確認できた範囲のものです" in text
    # a valid status read without any failure breakdown still shows the queue
    # counts and the partial-observation note: only per-reason explanations
    # are gated on the breakdown (review regression)
    detailless = {**base, "attachment_ocr": {
        "state": "failed", "reason": "attachment_ocr_processing_failed",
        "pending_failed": 3, "failed": 1, "queue_status": "partial"}}
    detailless_text = "\n".join(health_alert_text._reason_rows(
        detailless, ["attachment_ocr_processing_failed"]))
    assert "未解消の記録が3件（再試行の停止状況は確認できていません）" in detailless_text
    assert "件数は確認できた範囲のものです" in detailless_text
    assert "直近の実行で失敗した記録が1件あります" in detailless_text
    assert "表の行列対応" not in detailless_text
    detailless["attachment_ocr"]["pending_failed"] = 0
    empty = "\n".join(health_alert_text._reason_rows(detailless, ["attachment_ocr_processing_failed"]))
    assert "件数は確認できた範囲のものです" in empty and "直近の実行で失敗した記録が1件" in empty

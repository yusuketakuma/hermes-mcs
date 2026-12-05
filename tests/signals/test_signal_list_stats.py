"""Proof-bearing per-patient open-signal counts for the patient list."""
import mcs_signals
import signal_list_stats
from signal_detector_testkit import NOW, _dismiss, _ev, _msg, _ph_request, _policy, _req, led as led


def _open_count(db, project_id=1):
    return len([s for s in mcs_signals.current_open(db)["items"]
                if s["project_id"] == project_id])


def test_complete_evaluation_writes_proof_bound_counts(led):
    _ph_request(led.db)
    _msg(led.db, 99, pid=2)
    assert _ev(led)["errors"] == []
    complete = mcs_signals.complete_eval_at(led.db)
    rows = signal_list_stats.current_open_counts(led.db, {}, complete)
    assert rows is not None
    assert rows[1] == _open_count(led.db) > 0
    assert rows[2] == 0
    stored = led.db.execute(
        "SELECT schema_version,complete_eval_at,settings_digest FROM patient_signal_stats WHERE project_id=1"
    ).fetchone()
    assert stored[0] == signal_list_stats.SCHEMA_VERSION
    assert stored[1] == complete
    assert stored[2] == signal_list_stats.settings_digest(led.db, {})


def test_complete_evaluation_rewrites_counts_after_a_signal_resolves(led):
    _msg(led.db, 1)
    _req(led.db, "open", due="2026-09-10")
    _ev(led)
    complete = mcs_signals.complete_eval_at(led.db)
    rows = signal_list_stats.current_open_counts(led.db, {}, complete)
    assert rows is not None and rows[1] > 0

    with led.db:
        led.db.execute("UPDATE requests SET status='done' WHERE project_id=1")
    _ev(led, now=NOW + 1)
    complete = mcs_signals.complete_eval_at(led.db)
    rows = signal_list_stats.current_open_counts(led.db, {}, complete)
    assert rows is not None and rows[1] == 0


def test_lone_surrogate_in_signal_settings_does_not_rollback_evaluation(led):
    _ph_request(led.db)
    result = _ev(led, {"signals": {"med_exclude_names": ["\ud800"]}})
    assert result["errors"] == []
    assert _open_count(led.db) > 0
    complete = mcs_signals.complete_eval_at(led.db)
    assert signal_list_stats.current_open_counts(led.db, {"signals": {"med_exclude_names": ["\ud800"]}}, complete) is not None


def test_local_chat_uses_stored_counts_without_rescanning_signals(led, monkeypatch):
    import local_chat_view

    _ph_request(led.db)
    _ev(led)
    complete = mcs_signals.complete_eval_at(led.db)
    stored = signal_list_stats.current_open_counts(led.db, {}, complete)
    view = type("View", (), {"db": led.db, "meta": {"generation_id": "signal-stats-stored"}})()
    monkeypatch.setattr(local_chat_view, "_settings", lambda: ({}, "settings"))
    monkeypatch.setattr(mcs_signals, "current_open",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("live rescan")))
    counts, reason = local_chat_view._signal_counts(view)
    assert (counts, reason) == (stored, None)
    assert local_chat_view._open_signals((counts, reason), 1)["state"] == "confirmed"


def test_signal_lifecycle_write_invalidates_until_the_next_complete_evaluation(led, monkeypatch):
    import local_chat_view

    _ph_request(led.db)
    _ev(led)
    complete = mcs_signals.complete_eval_at(led.db)
    assert signal_list_stats.current_open_counts(led.db, {}, complete) is not None
    key = mcs_signals.current_open(led.db)["items"][0]["key"]
    assert _dismiss(led, key)["outcome"] == "applied"
    assert signal_list_stats.current_open_counts(led.db, {}, complete) is None

    view = type("View", (), {"db": led.db, "meta": {"generation_id": "signal-stats-invalidated"}})()
    monkeypatch.setattr(local_chat_view, "_settings", lambda: ({}, "settings"))
    counts, reason = local_chat_view._signal_counts(view)
    assert counts.get(1, 0) == 0 and reason is None


def test_policy_change_invalidates_the_settings_proof(led):
    _ph_request(led.db)
    _ev(led)
    complete = mcs_signals.complete_eval_at(led.db)
    assert signal_list_stats.current_open_counts(led.db, {}, complete) is not None
    assert _policy(led, {"req_age_days": 7})["outcome"] == "applied"
    assert signal_list_stats.current_open_counts(led.db, {}, complete) is None


def test_noop_signal_artifact_update_keeps_the_count_proof(led):
    _ph_request(led.db)
    _ev(led)
    complete = mcs_signals.complete_eval_at(led.db)
    assert signal_list_stats.current_open_counts(led.db, {}, complete) is not None
    artifact_id = led.db.execute(
        "SELECT max(artifact_id) FROM artifacts WHERE kind='signal_v1'").fetchone()[0]
    with led.db:
        led.db.execute("UPDATE artifacts SET content=content,meta=meta WHERE artifact_id=?", (artifact_id,))
    assert signal_list_stats.current_open_counts(led.db, {}, complete) is not None


def test_empty_fetched_professions_invalidate_default_profession_proof(led):
    import self_identity

    _ph_request(led.db)
    _ev(led)
    complete = mcs_signals.complete_eval_at(led.db)
    assert signal_list_stats.current_open_counts(led.db, {}, complete) is not None
    before = signal_list_stats.settings_digest(led.db, {})
    with led.db:
        assert self_identity.record_self_profile(
            led.db, {"sender_id": 44, "name": "合成 本人", "professions": [], "organizations": []})
    assert signal_list_stats.settings_digest(led.db, {}) != before
    assert signal_list_stats.current_open_counts(led.db, {}, complete) is None

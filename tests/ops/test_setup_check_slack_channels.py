"""Setup-check warnings from the Slack channel-kind snapshot."""
import json

import setup_check_warnings


def _cfg():
    return {"notify_target": "slack:C0PUBLIC00",
            "notify_system_target": "slack:C0SYSTEM00",
            "periodic_summary": {"enabled": True, "target": "slack:C0SUMMARY"},
            "notify": {"interactive": "slack",
                       "slack": {"profile": "p", "application_id": "A", "team_id": "T",
                                  "channel_id": "C0CARDS00"}}}


def _write(home, kinds):
    state = home / "data" / "slack_state"
    state.mkdir(parents=True)
    now = 1.0
    record = {"version": 1, "updated_at": now,
              "channels": {channel: {"kind": kind, "observed_at": now}
                           for channel, kind in kinds.items()}}
    (state / "channel_kinds.json").write_text(json.dumps(record))


def test_setup_warning_distinguishes_public_unverified_external_private_and_missing(tmp_path):
    cfg = _cfg()
    cfg["notify_system_target"] = "slack:C0UNVERIFIED"
    cfg["periodic_summary"]["target"] = "slack:C0EXTERNAL"
    _write(tmp_path, {"C0PUBLIC00": "public", "C0UNVERIFIED": "unverified",
                      "C0EXTERNAL": "external_shared", "C0CARDS00": "private"})
    warnings = setup_check_warnings._slack_channel_warnings(cfg, home=tmp_path)
    text = "\n".join(warnings)
    assert "公開チャンネルで、患者情報を送っています" in text
    assert "Slackへの照会に失敗" in text
    assert "外部共有チャンネルのため送信を保留中" in text
    assert "gateway を再起動" in text
    assert "C0CARDS00" not in text
    assert all("患者名" not in warning and "本文" not in warning for warning in warnings)


def test_setup_warning_missing_or_stale_record_never_means_ok(tmp_path):
    missing = setup_check_warnings._slack_channel_warnings(_cfg(), home=tmp_path)
    assert missing and "まだ記録されていません" in missing[0]
    _write(tmp_path, {"C0OLD0000": "private"})
    stale = setup_check_warnings._slack_channel_warnings(_cfg(), home=tmp_path)
    assert stale and all("まだ記録されていません" in warning for warning in stale)

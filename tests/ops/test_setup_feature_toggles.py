"""The setup wizard asks every user-facing on/off feature by section, with an explanation and the recommended value."""
import copy

import setup_wizard
from mcs_config import validate_config


def _items():
    return [(title, item) for title, items in setup_wizard.WIZARD for item in items]


def test_every_on_off_item_has_a_name_and_an_explanation():
    keys = {item[0] for _, item in _items()}
    toggles = {item[0] for _, item in _items()
               if item[1] == "bool" or item[0] in ("update.mode", "urgency_escalation.mode")}
    assert toggles <= set(setup_wizard.FEATURES) <= keys
    assert setup_wizard.FOLLOWS_RELEASE_DEFAULT <= set(setup_wizard.FEATURES)
    assert setup_wizard.RECOMMENDED_FEATURES <= set(setup_wizard.FEATURES)
    for name, note in setup_wizard.FEATURES.values():
        assert name and note.endswith("。")


def test_recommended_values_that_follow_the_release_match_the_runtime_defaults():
    import re
    from pathlib import Path
    import notify_cards
    import patient_context_refresh_state
    from health_recovery import _options
    from update_lifecycle_context import _update_mode
    defaults = {item[0]: item[2] for _, item in _items()}
    runtime = {
        # the test harness turns reply cards off, so the shipped default is read from the source
        "notify.reply_cards": re.search(r"^REPLY_CARDS_DEFAULT = (True|False)$",
                                        Path(notify_cards.__file__).read_text(), re.M)[1] == "True",
        "extract.patient_context.enabled": patient_context_refresh_state.options({})["enabled"],
        "extract.patient_context.publication": patient_context_refresh_state.options({})["publication"],
        "update.mode": _update_mode({}),
        "auto_recovery.enabled": _options({})[0],
        "drug_info_watch": True, "stamps.enabled": True,
        "daily_digest.enabled": False, "signals.notify": False, "signals.self_reaction_response": False,
        "attachment_ocr.enabled": False, "extract.patient_state_context": False,
        "periodic_summary.enabled": False,
        "urgency_escalation.mode": "off",
    }
    import notify_digest
    import summary_schedule
    digest = notify_digest.settings({"daily_digest": {"enabled": True}})
    summary = summary_schedule.settings({"periodic_summary": {"enabled": True}})
    runtime.update({
        "daily_digest.compact_with_periodic": digest["compact_with_periodic"],
        "daily_digest.skip_when_quiet": digest["skip_when_quiet"],
        "periodic_summary.morning_brief": summary["morning_brief"],
        "periodic_summary.morning_brief_suppress_digest": summary["morning_brief_suppress_digest"],
    })
    assert set(runtime) == setup_wizard.FOLLOWS_RELEASE_DEFAULT
    for key, value in runtime.items():
        assert defaults[key] == value, key


def _run(monkeypatch, cfg, answers):
    asked = []

    def answer(prompt):
        key = prompt.split("設定項目: ", 1)[1].split()[0].rstrip(":")
        asked.append(key)
        return answers.get(key, "")

    monkeypatch.setattr("builtins.input", answer)
    setup_wizard.wizard(cfg)
    return asked


def test_detailed_course_explains_each_feature_by_section_and_keeps_release_defaults(monkeypatch, capsys):
    cfg = {"runtime_mode": "standalone", "mcs_login_id": "synthetic", "notify_target": "local",
           "semantic": {"mode": "off"}, "daily_digest": {"enabled": True},
           "periodic_summary": {"enabled": True}}
    asked = _run(monkeypatch, cfg, {"setup_detail": "2", "drug_info_watch": "2", "update.mode": "2"})
    out = capsys.readouterr().out
    for title in ("添付資料と患者のまとめ", "更新と保守"):
        assert f"】{title}" in out
    assert "［薬情報の更新確認］" in out and "［患者コンテキストの作成］" in out
    assert out.index("【手順") < out.index("［添付の文字読取り（OCR）］") < out.index("［新しい版の扱い］")
    # Card-only features stay hidden while notifications are text only.
    assert "stamps.enabled" not in asked and "signals.notify" not in asked
    assert cfg["drug_info_watch"] is False and cfg["update"] == {"mode": "notify"}
    for key in ("extract.patient_context.enabled", "auto_recovery.enabled", "attachment_ocr.enabled",
                "periodic_summary.morning_brief", "periodic_summary.morning_brief_suppress_digest",
                "daily_digest.compact_with_periodic", "daily_digest.skip_when_quiet"):
        assert key in asked and not setup_wizard.has_key(cfg, key)
    assert not validate_config(cfg)[0]


def test_a_set_value_is_shown_next_to_the_recommended_one(monkeypatch):
    prompts = []
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "")
    assert setup_wizard.ask("drug_info_watch", "bool", True, "確認しますか？", False) is False
    assert "現在: いいえ / 推奨: はい" in prompts[0]


def test_a_set_choice_marks_the_recommended_option(monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    assert setup_wizard.ask("update.mode", "choice:off,notify,auto", "off", "扱い", "auto") == "auto"
    out = capsys.readouterr().out
    assert "1. 新しい版を確認しない（推奨）" in out
    assert "3. 新しい版を自動で適用する（提供元を信頼できる場合だけ）（現在の設定・Enter で保持）" in out


def test_summary_before_saving_lists_features_by_section_with_the_recommended_value():
    cfg = {"notify": {"interactive": "slack", "card_thread": True}, "mcs_account_user_id": 7,
           "stamps": {"operators": ["slack:T1:U1"]}, "drug_info_watch": False,
           "urgency_escalation": {"mode": "shadow", "room_cooldown_min": 30}}
    lines = setup_wizard.feature_summary(cfg)
    by_section = {line.split("］")[0].split("［")[1]: line for line in lines}
    assert "MCSへのスタンプ送信: オン（推奨: オン）" in by_section["通知カードからのMCS操作"]
    assert "薬情報の更新確認: オフ（推奨: オン）" in by_section["更新と保守"]
    assert "緊急投稿の再確認通知: 記録だけ（通知は送らない）（推奨: 使わない）" in by_section["確認が必要な内容の通知"]
    assert "既読の返信も通知: 未設定（その版の既定）" in by_section["通知のまとめ方と対象期間"]
    assert "返信ごとのカード（Discord）" not in "".join(lines)  # Slack always uses reply cards


def test_recheck_notice_is_refused_where_it_could_not_be_delivered():
    cfg = {"notify": {"interactive": "slack", "card_thread": False}}
    problem = setup_wizard.item_problem(cfg, "urgency_escalation.mode", "on")
    assert problem and "card_thread" in problem
    assert setup_wizard.item_problem(cfg, "urgency_escalation.mode", "shadow") is None
    cfg["notify"]["card_thread"] = True
    assert setup_wizard.item_problem(cfg, "urgency_escalation.mode", "on") is None
    cfg["urgency_escalation"] = {"mode": "on"}
    assert setup_wizard.item_problem(cfg, "urgency_escalation.room_cooldown_min", 30) is None


def test_ocr_command_must_be_an_absolute_path():
    assert setup_wizard.item_problem({}, "attachment_ocr.executable", "yomitoku")
    assert setup_wizard.item_problem({}, "attachment_ocr.executable", "/opt/ocr/bin/yomitoku") is None


def test_drug_information_check_switch_is_validated():
    base = {"mcs_login_id": "synthetic", "notify_target": "local"}
    assert "drug_info_watch: true（有効）かfalse（無効）を指定してください" in validate_config(
        {**base, "drug_info_watch": "off"})[0]
    errors, warnings = validate_config({**base, "drug_info_watch": False})
    assert not errors and not any("drug_info_watch" in w for w in warnings)


def test_stamp_sending_can_be_turned_off_before_the_account_is_set_but_not_on():
    gate = dict((item[0], item[4]) for _, item in _items())["stamps.enabled"]
    cfg = {"notify": {"interactive": "slack"}, "stamps": {"operators": ["slack:T1:U1"]}}
    assert gate(cfg)
    assert setup_wizard.item_problem(cfg, "stamps.enabled", False) is None
    assert setup_wizard.item_problem(cfg, "stamps.enabled", True) is None  # unset default: stores nothing
    cfg["stamps"]["enabled"] = False
    assert "ユーザーID" in setup_wizard.item_problem(cfg, "stamps.enabled", True)
    cfg["mcs_account_user_id"] = 7
    assert setup_wizard.item_problem(cfg, "stamps.enabled", True) is None
    cfg["notify"]["interactive"] = "off"
    assert not gate(cfg)


def test_patient_context_kept_under_its_earlier_name_is_edited_there(monkeypatch):
    cfg = {"mcs_login_id": "synthetic", "notify_target": "local", "semantic": {"mode": "off"},
           "extract": {"patient_context_nightly": {"enabled": True, "publication": False}}}
    asked = _run(monkeypatch, cfg, {"setup_detail": "2",
                                    "extract.patient_context_nightly.enabled": "2"})
    assert "extract.patient_context_nightly.enabled" in asked
    assert "extract.patient_context_nightly.publication" not in asked  # creation is now off
    assert cfg["extract"] == {"patient_context_nightly": {"enabled": False, "publication": False}}
    line = next(line for line in setup_wizard.feature_summary(cfg) if "添付資料と患者のまとめ" in line)
    assert "患者コンテキストの作成: オフ" in line
    assert not validate_config(cfg)[0]
    # Once the current name exists the runtime reads it, so the wizard edits it.
    cfg["extract"]["patient_context"] = {"enabled": True}
    assert setup_wizard.stored_key(cfg, "extract.patient_context.enabled") == "extract.patient_context.enabled"


def test_going_back_restores_the_block_that_was_answered(monkeypatch):
    cfg = {"mcs_login_id": "synthetic", "notify_target": "local", "semantic": {"mode": "off"},
           "extract": {"patient_context": {"enabled": False},
                       "patient_context_nightly": {"enabled": True, "publication": False}}}
    answers = iter(["-", "b"])
    seen = []

    def answer(prompt):
        key = prompt.split("設定項目: ", 1)[1].split()[0].rstrip(":")
        if key.startswith("extract.patient_context") and len(seen) < 2:
            seen.append(key)
            return next(answers)
        if seen == ["extract.patient_context.enabled", "extract.patient_context_nightly.publication"]:
            seen.append("restored")
            assert cfg["extract"]["patient_context"] == {"enabled": False}
            raise KeyboardInterrupt
        return "2" if key == "setup_detail" else ""

    monkeypatch.setattr("builtins.input", answer)
    try:
        setup_wizard.wizard(cfg)
    except KeyboardInterrupt:
        pass
    assert seen[-1] == "restored"
    assert cfg["extract"]["patient_context_nightly"] == {"enabled": True, "publication": False}


def test_going_back_keeps_a_block_that_was_empty_before_the_answer(monkeypatch):
    import patient_context_refresh_state
    cfg = {"mcs_login_id": "synthetic", "notify_target": "local", "semantic": {"mode": "off"},
           "extract": {"patient_context": {},
                       "patient_context_nightly": {"enabled": False, "publication": False}}}
    before = copy.deepcopy(cfg)
    held = cfg  # callers keep this reference, so the restore happens in place
    assert patient_context_refresh_state.options(cfg)["enabled"] is True
    seen = []

    def answer(prompt):
        key = prompt.split("設定項目: ", 1)[1].split()[0].rstrip(":")
        if key == "extract.patient_context.enabled":
            seen.append(key)
            if len(seen) > 1:
                raise KeyboardInterrupt  # asked again after going back
            return "2"
        if seen == ["extract.patient_context.enabled"]:
            seen.append("back")
            return "b"
        return "2" if key == "setup_detail" else ""

    monkeypatch.setattr("builtins.input", answer)
    try:
        setup_wizard.wizard(cfg)
    except KeyboardInterrupt:
        pass
    assert seen == ["extract.patient_context.enabled", "back", "extract.patient_context.enabled"]
    assert held is cfg and cfg["extract"] == before["extract"]
    assert patient_context_refresh_state.options(cfg)["enabled"] is True


def test_automatic_update_is_not_chosen_here_once_updates_use_their_own_consent(monkeypatch):
    monkeypatch.setattr(setup_wizard, "_update_consent_managed", lambda: True)
    assert "mcs update" in setup_wizard.item_problem({}, "update.mode", "auto")
    assert setup_wizard.item_problem({}, "update.mode", "notify") is None
    monkeypatch.setattr(setup_wizard, "_update_consent_managed", lambda: False)
    assert setup_wizard.item_problem({}, "update.mode", "auto") is None
    assert "auto-disable" in setup_wizard.FEATURES["update.mode"][1]


def test_update_choice_uses_the_update_command_check(monkeypatch, tmp_path):
    import runtime_entry
    from adapters.sdc import release_auto_state
    from adapters.sdc.storage import Store
    root = tmp_path / "control"
    monkeypatch.setattr(runtime_entry, "control_root", lambda *a: root)
    assert setup_wizard._update_consent_managed() is False     # never updated
    with Store(root, create=True):
        pass
    assert setup_wizard._update_consent_managed() is False     # a manual update left the folder only
    with Store(root) as store:
        store.write(release_auto_state.OWNER_NAME, {"broken": True})
    assert setup_wizard._update_consent_managed() is True      # an owner state, even unreadable, governs


def test_summary_says_when_stamp_sending_waits_for_the_account():
    cfg = {"notify": {"interactive": "slack"}, "stamps": {"operators": ["slack:T1:U1"]}}
    line = next(line for line in setup_wizard.feature_summary(cfg) if "MCSへのスタンプ送信" in line)
    assert "MCSへのスタンプ送信: オン（MCSアカウントのユーザーIDを設定するまで送信しません）（推奨: オン）" in line


def test_summary_names_the_missing_operator_when_the_account_is_set():
    cfg = {"notify": {"interactive": "slack"}, "mcs_account_user_id": 1,
           "stamps": {"operators": ["discord:2002"]}}
    line = next(line for line in setup_wizard.feature_summary(cfg) if "MCSへのスタンプ送信" in line)
    assert "（今の通知先の操作者を設定するまで送信しません）" in line and "ユーザーID" not in line
    cfg["stamps"]["operators"].append("slack:T1:U1")
    line = next(line for line in setup_wizard.feature_summary(cfg) if "MCSへのスタンプ送信" in line)
    assert "MCSへのスタンプ送信: オン（推奨: オン）" in line


def test_summary_morning_delivery_toggles_are_shown_with_their_defaults():
    cfg = {"daily_digest": {"enabled": True}, "periodic_summary": {"enabled": True}}
    lines = "\n".join(setup_wizard.feature_summary(cfg))
    assert "朝のまとめ配信への同梱: オン（推奨: オン）" in lines
    assert "単独の朝のまとめ通知を控える: オン（推奨: オン）" in lines
    assert "朝のまとめの重複整理: オン（推奨: オン）" in lines
    assert "静かな朝は送信を省略: オン（推奨: オン）" in lines


def test_digest_suppression_cannot_be_on_when_the_morning_brief_is_off():
    cfg = {"periodic_summary": {"morning_brief": False}}
    problem = setup_wizard.item_problem(cfg, "periodic_summary.morning_brief_suppress_digest", True)
    assert problem and "morning_brief が false" in problem
    assert setup_wizard.item_problem(cfg, "periodic_summary.morning_brief_suppress_digest", False) is None

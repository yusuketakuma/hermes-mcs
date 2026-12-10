"""Synthetic card footer contracts for shared local links."""

import ledger
from notify_card_footer import _footer


def test_thread_card_link_is_optional_and_carries_no_patient_values(tmp_path):
    store = ledger.Ledger(str(tmp_path / "ledger.db"))
    try:
        with store.db:
            store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state) VALUES(1,'合成 花子','complete')")
            store.db.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,message_id,priority,first_seen_at,last_seen_at,opened_at) VALUES(?,?,?,?,?,?,?,?,?)",
                             ("c" * 32, "urgent:123", "urgent", 1, 123, 3, 1.0, 1.0, 1.0))
        card = {"card_id": "card-1", "kind": "thread", "project_id": 1, "root_message_id": 123,
                "delivery_state": "active", "thread_state": "open"}
        cfg = {"remote_access": {"tailnet_host": "mac-mini.example.ts.net"},
               "notify": {"card_local_link": True}}
        footer, _toggles = _footer(store.db, card, [123], 1, stamp_details=True, cfg=cfg)
        text = "\n".join(item["text"] for item in footer)
        assert "画面で開く: https://mac-mini.example.ts.net/#item=" + "c" * 32 in text
        assert "合成 花子" not in text
        assert "#item=123" not in text
        footer, _toggles = _footer(store.db, card, [123], 1, stamp_details=True,
                                   cfg={"remote_access": cfg["remote_access"]})
        assert not any("画面で開く" in item["text"] for item in footer)
        footer, _toggles = _footer(store.db, card, [123, 124], 1, stamp_details=True, cfg=cfg)
        assert not any("画面で開く" in item["text"] for item in footer)
    finally:
        store.close()


def test_round_confirmation_appears_on_card_footer(tmp_path, monkeypatch):
    store = ledger.Ledger(str(tmp_path / "ledger.db"))
    try:
        with store.db:
            store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state) VALUES(1,'合成 花子','complete')")
            store.db.execute(
                "INSERT INTO round_confirmations(message_id,project_id,actor,state,command_id,at) "
                "VALUES(123,1,'homecare:7','confirmed','12345678-1234-4234-8234-123456789abc',100)")
        card = {"card_id": "card-1", "kind": "thread", "project_id": 1, "root_message_id": 123,
                "delivery_state": "active", "thread_state": "open"}
        import notify_homecare
        monkeypatch.setattr(notify_homecare, "read", lambda query, default=None: [(7, "合成 職員")])
        footer, _toggles = _footer(store.db, card, [123], 1, stamp_details=True, cfg={})
        text = "\n".join(item["text"] for item in footer)
        assert "画面の記録 — 確認: 合成 職員" in text
        monkeypatch.setattr(notify_homecare, "read", lambda query, default=None: [])
        footer, _toggles = _footer(store.db, card, [123], 1, stamp_details=True, cfg={})
        text = "\n".join(item["text"] for item in footer)
        assert "画面の記録 — 確認: 在宅の職員" in text
    finally:
        store.close()

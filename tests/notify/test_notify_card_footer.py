"""Synthetic card footer contracts for shared local links."""

import ledger
from notify_card_footer import _footer


def test_thread_card_link_is_optional_and_carries_no_patient_values(tmp_path):
    store = ledger.Ledger(str(tmp_path / "ledger.db"))
    try:
        with store.db:
            store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state) VALUES(1,'合成 花子','complete')")
        card = {"card_id": "card-1", "kind": "thread", "project_id": 1, "root_message_id": 123,
                "delivery_state": "active", "thread_state": "open"}
        cfg = {"remote_access": {"tailnet_host": "mac-mini.example.ts.net"},
               "notify": {"card_local_link": True}}
        footer, _toggles = _footer(store.db, card, [], 1, stamp_details=True, cfg=cfg)
        text = "\n".join(item["text"] for item in footer)
        assert "画面で開く: https://mac-mini.example.ts.net/#item=123" in text
        assert "合成 花子" not in text
        footer, _toggles = _footer(store.db, card, [], 1, stamp_details=True,
                                   cfg={"remote_access": cfg["remote_access"]})
        assert not any("画面で開く" in item["text"] for item in footer)
    finally:
        store.close()

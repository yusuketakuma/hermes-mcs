"""The direct senders accept the exact summary envelope notify_sender writes."""


def test_notify_sender_summary_envelope_is_accepted_by_all_direct_transports(tmp_path):
    from adapters.discord import standalone as discord_runtime
    from adapters.lineworks import __main__ as lineworks_main
    from adapters.slack import standalone as slack_runtime

    envelope = {"text": "## 合成まとめ\n- 完全合成の一行", "files": [], "layout": "summary"}
    content, blobs = discord_runtime._payload(tmp_path, dict(envelope))
    assert (content, blobs) == (envelope["text"], [])
    assert slack_runtime._files(str(tmp_path), dict(envelope)) == []
    drawn = lineworks_main._text_content(envelope["text"], envelope.get("layout"))
    assert drawn["type"] in {"text", "flex"}

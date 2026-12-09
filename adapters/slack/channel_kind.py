"""Slack channel-kind classification shared by setup and delivery."""
from __future__ import annotations


def _payload(value):
    data = getattr(value, "data", value)
    return data if isinstance(data, dict) else {}


def channel_ext_shared(value) -> bool:
    """Slack Connect or Enterprise Grid cross-workspace shared channel."""
    return isinstance(value, dict) and (
        value.get("is_shared") is True or value.get("is_ext_shared") is True)


async def conversation_kind(client, channel_id) -> str:
    """Classify one channel through the caller-owned client.

    Lookup failures intentionally mean ``unverified``: they never block a
    send by themselves. The native client's own timeout bounds the call.
    """
    try:
        data = _payload(await client.conversations_info(channel=channel_id))
    except Exception:
        return "unverified"
    channel = data.get("channel") if data.get("ok") is True else None
    if not isinstance(channel, dict):
        return "unverified"
    if channel_ext_shared(channel):
        return "external_shared"
    if channel.get("is_im") is True or str(channel_id).startswith("D"):
        return "dm"
    if channel.get("is_private") is True:
        return "private"
    return "public"

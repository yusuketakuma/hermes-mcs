"""Retry timing and pre-send error classification for notify_flush."""
from __future__ import annotations

import notify_sender


# Direct-sender codes (exit 75) that prove nothing was accepted AND name a
# condition that heals on its own: connectivity/DNS/timeout before any post,
# a busy local sender lock, or a platform rate limit. The standalone
# Slack/Discord sender reports every not_sent outcome (including its
# identity check failing on a network error) as delivery_not_accepted.
# Transient pre-send failures quarantine on elapsed time, not on a retry
# count: a ~45 min network outage must not park every text notification
# for manual release. Auth/config/attachment failures keep the 5-attempt cap.
TRANSIENT_HOLD_AFTER_S = 86400
PRE_SEND_MAX_ATTEMPTS = 4


_TRANSIENT_SEND_CODES = frozenset({
    "transport_unknown", "rate_limited", "sender_busy",
    "delivery_not_accepted", "http_429", "slack_identity_unreachable",
    "discord_unreachable", "lineworks_token_unavailable",
    "slack_transport_not_sent",
    "slack_configuration_changed_restart_required", "channel_external_shared"})


def _retry_backoff(attempts: int) -> int:
    return min(3600, 60 * (2 ** min(int(attempts), 6)))


def _transient_failing_for(attempts: int) -> int:
    """Lower bound of seconds spent failing after ``attempts`` failed
    tries — each retry waits at least its backoff, so the schedule sum
    never overstates the real elapsed time."""
    return sum(_retry_backoff(i) for i in range(max(0, int(attempts))))


def _transient_pre_send(exc) -> bool:
    return (isinstance(exc, notify_sender.SendFailed) and not isinstance(exc, notify_sender.SendBudget)
            and exc.code in _TRANSIENT_SEND_CODES)

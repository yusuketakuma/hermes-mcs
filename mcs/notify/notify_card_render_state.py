"""Leaf state resolution for notification card render issuance."""
from __future__ import annotations

import notify_parts
from notify_card_state import unsettled_attempt


def _replan_prior_in_flight(db, card_id, held_delivery_id) -> bool:
    """Whether an earlier render of this card can still change what the held update would
    prove: a send in flight, a delivered render whose thread, body, file or file group is
    pending or unknown, or a held part with no code that a late receipt can still settle."""
    return db.execute(
        "SELECT 1 FROM notification_renders r WHERE r.card_id=? AND r.delivery_id<>? AND "
        "(r.state IN ('sending','unknown') OR (r.state='delivered' AND EXISTS("
        "SELECT 1 FROM notification_render_parts p WHERE p.delivery_id=r.delivery_id "
        "AND p.kind IN ('thread','body_part','attachment_part','file_group') "
        "AND p.state IN ('pending','unknown'))) OR (r.state IN ('sending','unknown','delivered') "
        "AND EXISTS(SELECT 1 FROM notification_render_parts h WHERE h.delivery_id=r.delivery_id "
        "AND h.state='held' AND h.error_code IS NULL))) LIMIT 1",
        (card_id, held_delivery_id)).fetchone() is not None


def _identity_replan(db, card, latest) -> bool:
    """Whether the latest render is a Slack update held, or already cancelled for replacement,
    for an unproven attachment identity, never published nor attempted."""
    return (card["transport"] == "slack" and latest is not None and latest["op"] == "update"
            and latest["state"] in ("held", "cancelled")
            and latest["spec_published"] == 0 and latest["first_published_at"] is None
            and db.execute("SELECT 1 FROM notification_delivery_attempts WHERE delivery_id=? LIMIT 1",
                           (latest["delivery_id"],)).fetchone() is None
            and db.execute("SELECT 1 FROM notification_render_parts WHERE delivery_id=? "
                           "AND error_code='attachment_upload_identity_unverified' LIMIT 1",
                           (latest["delivery_id"],)).fetchone() is not None)


def _replan_blocked(db, card, held_delivery_id) -> bool:
    """A send or parts still in flight on the card or on the parent whose receipts it reuses."""
    history_card, inherited = notify_parts.attachment_history_card(db, card, "update")
    return any(unsettled_attempt(db, source["card_id"]) is not None
               or _replan_prior_in_flight(db, source["card_id"], held_delivery_id)
               for source in (history_card, card if inherited else None) if source is not None)


def _render_op(card) -> str | None:
    """revoke for a revoked card that still has a transport-side message;
    create when unbound; otherwise update the bound message."""
    if card["delivery_state"] == "revoked":
        if card["message_id"] is None:
            return None      # never delivered — nothing exists on
                             # the transport to delete
        return "revoke"
    if card["message_id"] is None:
        return "create"      # never bound, or unbound after a proven
    return "update"

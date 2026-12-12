"""LINE WORKS presentation choices for MCS cards and clicker-only answers.

Owns what only LINE WORKS needs: the 1000-character button-template
card and its ``↓ 続き`` split, and the plain-text dialect. Shared safety
(tokens, scope, journal, validation) stays in notify_cards/adapters.
"""
from __future__ import annotations

CARD_LIMIT = 1000          # button_template contentText ceiling
MORE = "\n↓ 続き"


def card_split(text: str) -> tuple[str, str]:
    """(card text, remainder) for the 1000-character card: cut at the
    last post divider (else line break) that leaves room for the
    ``↓ 続き`` marker, hard-cutting only a single overlong line."""
    from notify_render import SECTION_RULE
    if len(text) <= CARD_LIMIT:
        return text, ""
    room = CARD_LIMIT - len(MORE)
    rule = text.rfind("\n" + SECTION_RULE + "\n", 0, room + 1)
    if rule > room // 2:     # whole posts, unless that leaves a near-empty card
        return text[:rule] + MORE, text[rule + len(SECTION_RULE) + 2:]
    cut = text.rfind("\n", 0, room + 1)
    if cut <= 0:
        return text[:room] + MORE, text[room:]
    return text[:cut] + MORE, text[cut + 1:]


def parts_text(parts: dict) -> str:
    """Plain text with a 【】 heading — LINE WORKS renders no markup."""
    import notify_render
    return notify_render.render_text(parts, head="【{}】")


# Card behaviour (read by notify_cards). LINE WORKS posts cannot be
# edited or deleted, and its "thread" is a logical grouping in the room.
EDITABLE = False               # changed content is a new post; identical parts are reused
ALWAYS_THREAD = True
MORE_BUTTON = True             # その他の操作 opens the 1:1 menu
DRUG_ROW_NEEDS_THREAD = False
SOURCE_THREAD = False          # no native thread to bind signals to
THREAD_DRUG_ACTIONS = False
CAPTION = "preview"            # attachment caption: post preview text


def face(containers, footer, op, cfg):
    """No silent mentions on LINE WORKS: configured names go in now; an
    update is a new post, so it is marked 🔄 更新版."""
    import notify_card_footer
    import notify_scope
    names = (notify_scope.notify_cfg(cfg).get("lineworks") or {}).get("user_names")
    footer = [dict(f, text=notify_card_footer.lineworks_member_names(f["text"], names))
              if f.get("type") == "text" else f for f in footer]
    if op == "update":
        containers = mark_reposted(containers)
    return containers, footer


def overflow(parts, split_chunks) -> list:
    """[(name, chunk)] — the card text breaks at a line ending with
    ↓ 続き; the remainder rides as durable body parts, never truncated
    (adapters/lineworks/cards.validate). Buttons beyond the card's
    primary ones live behind その他の操作 in the 1:1 talk."""
    import notify_render
    rest = card_split(notify_render.display_text(parts))[1]
    return [(f"display#{i}", chunk)
            for i, chunk in enumerate(split_chunks(rest), 1)]

THREAD_HEAD_PATIENT = True     # thread posts land in the room itself


def card_link(card) -> str | None:
    return None


def owner_label(owner: str, member_names) -> str:
    """No silent mentions: configured member names replace <@id>."""
    import notify_card_footer
    return notify_card_footer.lineworks_member_names(owner, member_names)


def urgent_room_head(parts) -> dict:
    """The urgency re-check notice lands in the room, not under the
    patient's card: alert_view's patient line becomes the 【】 heading
    and the 🚨 heading drops to the next line, so nothing repeats."""
    containers = parts["containers"]
    patient_index = next(index for index, part in enumerate(containers)
                         if part.get("type") == "text" and part.get("text", "").startswith("患者: "))
    patient = containers[patient_index]
    rest = containers[1:patient_index] + containers[patient_index + 1:]
    return {**parts, "containers": [{"type": "heading", "text": patient["text"].removeprefix("患者: ")},
                                    {"type": "text", "rule": True, "text": containers[0]["text"]}, *rest]}

POST_ACTIONS = False          # one text bubble: no per-post controls
ACCENT_URGENT = True           # urgent: the heading on a red header band
# Layout 7: a post cannot be edited, so a stamp-only change waits for the
# next repost (owner decision 2026-11-16); per-post rows replace the
# footer aggregate (notify_card_identity.QUIET_STAMP_LAYOUT).
QUIET_STAMPS = True


def mark_reposted(containers) -> list:
    """③ gains 🔄 更新版 — on the change line if there is one, else as
    its own line right under the heading/context lines."""
    out = [dict(c) for c in containers]
    for c in out:
        if c.get("type") == "text" and c["text"].startswith("🆕"):
            c["text"] += " · 🔄 更新版"
            return out
    at = next((i for i, c in enumerate(out) if c.get("rule")), len(out))
    out.insert(at, {"type": "text", "text": "🔄 更新版"})
    return out


# A face carries an original only when all visible text still fits the
# conservative existing card ceiling. Overflow stays in durable body parts.
CHAT_BODY_ON_FACE = True
CHAT_STAMP_DETAILS = True
FACE_ORIGINAL_MAX = CARD_LIMIT
BLOCK_MAX = CARD_LIMIT


def face_block_count(parts, face_posts=(), *, slots=0) -> int:
    """Bound LINE WORKS face text including originals and stamp rows."""
    import notify_render
    return (len(notify_render.display_text(parts))
            + sum(len(post["original"]) + len("\n📄 原文\n")
                  + sum(len(row) + 1 for row in post["stamps"])
                  for post in face_posts))

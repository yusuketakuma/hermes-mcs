"""通知パートの添付と投稿の並び順および再利用できる既存投稿を決める。"""
from __future__ import annotations

import json
from mcs_util import positive
from mcs_util import valid_hash
from notify_scope import scope_matches,  stored_scope


def face_posts(db, card, parts, content, present, *,
               post_action_slots=0) -> tuple:
    """([face post], message ids the card face carries whole) for a
    thread card whose transport shows bodies on the card: each shown
    post's stamp rows (the same row its thread post had) and its
    original, in page order, while the original fits one folded block
    and the face stays within one message. A post that does not fit, and
    every post after it, keeps its thread post (no text is dropped).
    A transport without ``BODY_ON_FACE`` (``FACE_STAMPS`` only) gets each
    post's non-empty stamp rows and no message ids, while the face stays
    within its text budget: its thread keeps every body and stamp row."""
    import notify_render
    whole = (getattr(present, "BODY_ON_FACE", False)
             or (parts.get("chat_format_version") == 1
                 and getattr(present, "CHAT_BODY_ON_FACE", False)))
    rules = [i for i, c in enumerate(parts["containers"])
             if c.get("rule") and c.get("type") == "text"]
    posts, mids = [], set()
    for at, mid in zip(rules, content["shown"]):
        m = db.execute("SELECT sender_id,body_text,body_state FROM messages "
                       "WHERE message_id=? AND project_id=?",
                       (mid, card["project_id"])).fetchone() if positive(mid) else None
        if m is None:
            break
        if m["body_state"] == "deleted":
            if whole:
                mids.add(mid)              # the face's deletion line is the whole post
            continue
        if not whole:
            rows = [ln for ln in notify_render.thread_stamp_row(
                db, mid, m["sender_id"]).split("\n") if ln]
            if rows:
                post = {"at": at, "stamps": rows}
                if present.face_text_cost(parts, [*posts, post]) > present.FACE_TEXT_MAX:
                    break
                posts.append(post)
            continue
        original = notify_render.original_post_text(db, mid, m)
        stamp = notify_render.thread_stamp_row(db, mid, m["sender_id"])
        post = {"at": at, "stamps": [ln for ln in stamp.split("\n") if ln],
                "original": original}
        cost = getattr(present, "face_text_cost", None)
        if len(original) > present.FACE_ORIGINAL_MAX \
                or present.face_block_count(parts, [*posts, post],
                                            slots=post_action_slots) > present.BLOCK_MAX \
                or (cost is not None and present.FACE_TEXT_MAX is not None
                    and cost(parts, [*posts, post]) > present.FACE_TEXT_MAX):
            break
        posts.append(post)
        mids.add(mid)
    return posts, frozenset(mids)


def _post_group_of(name, groups):
    """Body-part chunk name -> its post group key (``m:100#2`` and
    ``m:100:header#1`` belong to ``m:100``; ``m:1000`` never matches)."""
    for key, _mids in groups:
        if name == key or name.startswith(key + "#") or name.startswith(key + ":"):
            return key
    return None


def _chat_attachment_buckets(db, manifest, att_entries, groups, face_mids,
                             cleanup_keys):
    """Shared chat-format bucket plan: each post's files lead (face posts)
    or follow (body posts) their own surface; unmapped files keep the
    tail. Returns (lead, after, tail, last_real) keyed by post group."""
    ids = [e["attachment_id"] for e in att_entries]
    ph = ",".join("?" * len(ids))
    mid_of = {r["attachment_id"]: r["message_id"] for r in db.execute(
        f"SELECT attachment_id,message_id FROM attachments "
        f"WHERE attachment_id IN ({ph})", ids)}
    mid_group = {mid: key for key, mids in groups for mid in mids}
    group_face = {key: bool(mids) and set(mids) <= face_mids
                  for key, mids in groups}
    last_real = {}
    for i, e in enumerate(manifest):
        if e.get("kind") != "body_part" or e.get("name") in cleanup_keys:
            continue
        g = _post_group_of(e.get("name"), groups)
        if g is not None:
            last_real[g] = i
    lead, after, tail = {}, {}, []
    for e in att_entries:
        g = mid_group.get(mid_of.get(e.get("attachment_id")))
        if g is None or (g not in last_real and not group_face.get(g)):
            tail.append(e)
        elif g in last_real:
            after.setdefault(g, []).append(e)
        else:
            lead.setdefault(g, []).append(e)
    return lead, after, tail, last_real


def _order_chat_attachment_parts(db, manifest, att_entries, groups, face_mids,
                                 cleanup_keys):
    """LINE WORKS chat-format order, sealed by the planner: each post's
    files are the journaled messages right after that post's own thread
    content; a post carried whole on the card face leads with its files
    in post order. Files whose source maps to no group keep the tail."""
    lead, after, tail, last_real = _chat_attachment_buckets(
        db, manifest, att_entries, groups, face_mids, cleanup_keys)
    out, led = [], False
    for i, e in enumerate(manifest):
        out.append(e)
        if not led and e.get("kind") == "thread":
            led = True
            for key, _mids in groups:
                out.extend(lead.get(key, ()))
        g = (_post_group_of(e.get("name"), groups)
             if e.get("kind") == "body_part" else None)
        if g is not None and last_real.get(g) == i:
            out.extend(after.get(g, ()))
    if not led:
        for key, _mids in groups:
            out.extend(lead.get(key, ()))
    out.extend(tail)
    for i, e in enumerate(out):
        e["index"] = i
    return out


def _order_discord_file_groups(db, manifest, att_entries, groups, face_mids,
                               cleanup_keys):
    """Discord chat-format file groups, sealed by the planner: each
    post's available files ride the surface carrying that post's
    original — face posts on the card message, body posts on their last
    body_part — as one ``file_group:<surface>`` anchor right after the
    members. Unavailable captions stay individual lines after their
    group; files whose post maps to no surface are returned unmapped
    so the caller holds the render instead of silently splitting."""
    lead, after, tail, last_real = _chat_attachment_buckets(
        db, manifest, att_entries, groups, face_mids, cleanup_keys)
    def available(e):
        return e.get("unavailable") is not True
    unmapped = [e for e in tail if available(e)]
    tail = [e for e in tail if not available(e)]
    card_members = [e for key, _m in groups for e in lead.get(key, ())
                    if available(e)]
    card_lines = [e for key, _m in groups for e in lead.get(key, ())
                  if not available(e)]
    out, led = [], False

    def emit_group(surface, members, lines):
        out.extend(members)
        if members:
            out.append({"part_id": f"file_group:{surface}",
                        "kind": "file_group", "index": 0,
                        "surface": surface,
                        "members": [m["part_id"] for m in members]})
        out.extend(lines)

    for i, e in enumerate(manifest):
        out.append(e)
        if not led and e.get("kind") == "thread":
            led = True
            emit_group("card", card_members, card_lines)
        g = (_post_group_of(e.get("name"), groups)
             if e.get("kind") == "body_part" else None)
        if g is not None and last_real.get(g) == i:
            emit_group(e["part_id"],
                       [x for x in after.get(g, ()) if available(x)],
                       [x for x in after.get(g, ()) if not available(x)])
    if not led:
        emit_group("card", card_members, card_lines)
    out.extend(tail)
    for i, e in enumerate(out):
        e["index"] = i
    return out, unmapped


def _provider_visibility(parts):
    import processing_route
    providers = processing_route.PROVIDERS
    if parts.get("provider_states_version") not in (3, 4):
        return providers
    headers = [item for item in parts.get("containers", [])
               if isinstance(item, dict) and item.get("provider_scope") == "header"]
    value = headers[0].get("visible_providers") if len(headers) == 1 else None
    if (not isinstance(value, list) or value != [key for key in providers if key in value]
            or "jev" not in value or "local" not in value):
        raise ValueError("bad_provider_states")
    return tuple(value)


def _slack_pruned_reuse(db, a, *, inherited_attachments, parent_history,
                        own_history, parent_attachment_ids):
    """Return ``a`` deliverable-by-reuse when its pruned file has a proven remote.

    Local bytes are gone but the remote identity was already delivered and
    sealed; FID reuse never reads the blob, so the file group keeps the
    member instead of disclosing 取得失敗 for a file that is on Slack.
    """
    if not a.get("unavailable"):
        return a
    part_id = f"attach:{a['attachment_id']:04d}"
    inherited_part = inherited_attachments and (
        a["attachment_id"] in parent_attachment_ids
        or part_id in parent_history[0]
        or ("part", part_id) in parent_history[4])
    history = own_history if inherited_attachments and not inherited_part \
        else parent_history
    if history is None:
        return a
    rid, sha = history[0].get(part_id, (None, None))
    if not rid:
        return a
    row = db.execute(
        "SELECT sha256,bytes,state FROM attachments WHERE attachment_id=?",
        (a["attachment_id"],)).fetchone()
    if (row is None or row["state"] != "pruned" or sha != row["sha256"]
            or not valid_hash(row["sha256"]) or type(row["bytes"]) is not int
            or row["bytes"] < 0):
        return a
    return {"attachment_id": a["attachment_id"], "name": a["name"],
            # the seal still requires a path field; the pruned blob is
            # never read — reuse verifies the remote FID instead. The
            # marker cannot resolve to a real file anywhere.
            "path": f"<pruned:{a['attachment_id']}>",
            "sha256": row["sha256"], "bytes": row["bytes"]}


def _reusable_lineworks_card(db, card, spec, parts, content, face_posts,
                             visible_providers):
    """The prior remote post that already shows this card's surface, else None.

    LINE WORKS updates reuse the delivered card when every visible field
    is unchanged, so unchanged containers/footers/actions stay one post.
    On a match the reused fields are copied into ``parts``."""
    if card["transport"] != "lineworks" or spec["op"] != "update":
        return None
    old = db.execute("SELECT spec_json FROM notification_renders WHERE card_id=? "
                     "AND state='delivered' ORDER BY render_rev DESC LIMIT 1",
                     (card["card_id"],)).fetchone()
    previous = json.loads(old[0]) if old and old[0] else None
    if not previous or "parts" not in previous:
        return None
    try:
        prior_visible = _provider_visibility(previous["parts"])
    except ValueError:
        prior_visible = None
    old_headers = [c for c in previous["parts"].get("containers", [])
                   if isinstance(c, dict) and c.get("provider_scope") == "header"]
    new_headers = [c for c in parts.get("containers", [])
                   if isinstance(c, dict) and c.get("provider_scope") == "header"]
    same_v4_header = (parts.get("provider_states_version") != 4
                      or (len(old_headers) == len(new_headers) == 1
                          and old_headers[0] == new_headers[0]))
    def strip_tokens(rows):
        return [[{k: v for k, v in b.items() if k != "token"}
                 for b in row] for row in rows]
    prior_view = db.execute("SELECT shown FROM notification_view_manifests WHERE manifest_id=?",
                            (previous["parts"]["manifest_id"],)).fetchone()
    # A versioned chat face carries originals the legacy card never
    # showed; reusing the old remote card would hide them.
    same_chat_face = (
        previous["parts"].get("chat_format_version")
        == parts.get("chat_format_version")
        and (previous["parts"].get(card["transport"]) or {}).get("face_posts")
        == (face_posts or None))
    if (prior_view and json.loads(prior_view[0]) == content["shown"]
            and previous["source_generation"] == spec["source_generation"]
            and previous["ui_revision"] == spec["ui_revision"]
            and scope_matches(previous["delivery"], stored_scope(card))
            and previous["parts"].get("provider_states_version") == parts.get("provider_states_version")
            and previous["parts"].get("processing_display_version") == parts.get("processing_display_version")
            and previous["parts"].get("processing_header_quiet") == parts.get("processing_header_quiet")
            # a changed preview_privacy must not restore the old push text
            and previous["parts"].get("preview_text") == parts.get("preview_text")
            and same_chat_face
            and same_v4_header
            and prior_visible == visible_providers
            and strip_tokens(previous["parts"]["action_rows"]) == strip_tokens(parts["action_rows"])):
        for field in ("containers", "footer", "action_rows", "preview_text"):
            if field in previous["parts"]:
                parts[field] = previous["parts"][field]
        return card["message_id"]
    return None

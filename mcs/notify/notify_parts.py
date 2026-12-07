"""Seal durable notification part plans and update their state using the caller's transaction."""
from __future__ import annotations

import hashlib
import initial_import_state
import json
import os
import re
from functools import partial

from mcs_util import canonical, positive
from mcs_util import text_sha256, valid_hash
from local_chat_vocabulary import ACQUISITION_STATES
from notify_render import SECTION_RULE, card_body_text, presenter
from notify_preview import notification_preview, preview_header, preview_privacy
from notify_card_identity import batch_message_ids, own_post
from notify_scope import active_transport, interactive_enabled, notify_cfg, scope_matches, stored_scope
from notify_part_chunks import THREAD_PART_LIMIT as THREAD_PART_LIMIT, split_body_chunks as split_body_chunks
from notify_attachment_identity import _confirmed_upload_identities as _confirmed_upload_identities, _manual_edit_receipts as _manual_edit_receipts, _part_resolution_request as _part_resolution_request, _same_thread_delivered_parts as _same_thread_delivered_parts, _sealed_attachment_identity as _sealed_attachment_identity, attachment_identity_witness as attachment_identity_witness
from notify_part_order import _order_chat_attachment_parts as _order_chat_attachment_parts, _order_discord_file_groups as _order_discord_file_groups, _provider_visibility, _reusable_lineworks_card, _slack_pruned_reuse, face_posts as face_posts

MAX_PARTS = 256
LINEWORKS_POST_UPDATES = 3
_TRUNCATED_PART = "（配送上限のため更新を保留 — 原本を参照）"
_THREAD_BODY_COLLECTED = "（この区画の内容は更新済みの本文に集約しました）"

# a body part's post key: m:<message_id>[:header]#<part>; group 1 is the message id
# transports whose late thread replies also reach the parent channel
ANNOUNCE_TRANSPORTS = ("slack", "discord")
BODY_POST_KEY = re.compile(r"m:([1-9][0-9]*)(?::header)?#[1-9][0-9]*")

def late_attachment_thread(cfg: dict) -> bool:
    """Late files join the card's own thread (or LINE WORKS room grouping)."""
    return interactive_enabled(cfg) and (
        notify_cfg(cfg).get("card_thread") is True
        or presenter(active_transport(cfg)).ALWAYS_THREAD)


def needs_wire_replan(db, card, latest) -> bool:
    """Re-plan a proven length rejection only when the sealed part exceeds today's budget."""
    present = presenter(card["transport"])
    wire_limit = getattr(present, "THREAD_PART_WIRE_LIMIT", None)
    if (wire_limit is None or latest is None or latest["state"] != "delivered"
            or not scope_matches(latest, stored_scope(card))):
        return False
    rejected = db.execute(
        "SELECT part_id,payload_sha256,bytes FROM notification_render_parts "
        "WHERE delivery_id=? AND kind='body_part' AND state='not_sent' "
        "AND error_code IN ('msg_too_long','body_part_wire_too_long')",
        (latest["delivery_id"],)).fetchall()
    if not rejected:
        return False
    try:
        chunks = json.loads(latest["spec_json"])["parts"]["thread_body_parts"]
    except (ValueError, TypeError, KeyError):
        chunks = []
    for part in rejected:
        # GC can remove old spec_json. Escaping cannot shrink the stored raw
        # UTF-8 size, so a larger raw byte count remains sufficient proof.
        if type(part["bytes"]) is int and part["bytes"] > wire_limit:
            return True
        match = re.fullmatch(r"body:([0-9]+)", part["part_id"])
        index = int(match[1]) - 1 if match else -1
        if isinstance(chunks, list) and 0 <= index < len(chunks):
            text = chunks[index]
            if (isinstance(text, str) and text_sha256(text) == part["payload_sha256"]
                    and present.thread_part_wire_size(text) > wire_limit):
                return True
    return False


def _plan_attachments(db, shown) -> list:
    """Attachment parts from the render's sealed shown-set — never the
    mutable outbox. Downloaded files are deliverable parts; terminally
    unavailable files are disclosed as unavailable items (visible
    incompleteness, not silent omission)."""
    ids = [m for m in shown if type(m) is int]
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    rows = db.execute(
        f"""SELECT a.attachment_id,a.name,a.local_path,a.bytes,a.sha256,
                   a.state,m.body_state
            FROM attachments a
            JOIN messages m ON m.message_id=a.message_id
            WHERE a.message_id IN ({ph})
              -- a file whose text followup will send or already sent it
              -- is owned by that followup; a part would post it twice.
              -- suppressed/held followups leave the file to the part.
              AND NOT EXISTS(SELECT 1 FROM notify_outbox o
                WHERE o.kind='attachment_followup' AND o.route IS NOT 'interactive'
                  AND o.state IN ('pending','failed','accepted')
                  AND json_valid(o.payload)
                  AND json_extract(o.payload,'$.attachment_id')=a.attachment_id)
            ORDER BY a.attachment_id""", ids).fetchall()
    out = []
    for a in rows:
        name = a["name"] or f"file-{a['attachment_id']}"
        if len(name) > 200:
            # keep a short extension so Discord still previews images
            ext = os.path.splitext(name)[1]
            ext = ext if len(ext) <= 16 else ""
            name = name[:199 - len(ext)] + "…" + ext
        entry = {"attachment_id": a["attachment_id"],
                 "name": name}
        if a["state"] == "pending":
            continue      # in-flight download — followup path owns it
        if a["state"] == "downloaded" and a["local_path"] \
                and a["sha256"] and a["body_state"] != "deleted":
            out.append({**entry, "path": a["local_path"],
                        "sha256": a["sha256"],
                        "bytes": a["bytes"] or 0})
        else:
            # failed/withdrawn/deleted-source — disclosed, not sent
            out.append({**entry, "unavailable": True})
    return out


def _announced_ids(db, card, *, event_ids=None, body_only=False) -> set:
    """Pending message coverage, optionally excluding file-only announcements."""
    covered = set()
    for r in db.execute(
            "SELECT event_id,coverage FROM notification_intent_cards "
            "WHERE card_id=? AND state='pending' AND (?=0 OR NOT EXISTS("
            "SELECT 1 FROM notify_outbox o WHERE o.event_id=notification_intent_cards.event_id "
            "AND o.kind='attachment_followup'))", (card["card_id"], body_only)):
        if event_ids is not None and r["event_id"] not in event_ids:
            continue
        try:
            cov = json.loads(r["coverage"] or "[]")
        except (ValueError, TypeError, RecursionError):
            continue
        if isinstance(cov, list):
            covered.update(m for m in cov if positive(m))
    return covered


def _card_open_for_updates(cfg, card) -> bool:
    """Whether this card's route still belongs to the patient's audience."""
    try:
        import notify_assignment
        return notify_assignment.card_may_update(cfg, card)
    except (ImportError, RuntimeError):
        return True


def _thread_plan_ids(db, card, shown, waiting=frozenset()) -> list:
    """Messages whose bodies a thread-bound render carries: the face's
    shown page plus every message a still-pending intent announces on
    this card. The face opens on the last page, so an intent spanning
    several pages would otherwise never post its earlier bodies (the
    in-thread card has no 📄 button to reach them)."""
    if card["kind"] != "thread" or own_post(card) is not None:
        # layout 4: the root card carries its root post, each reply its own card
        return list(shown)
    # Previously delivered named posts must also receive late actor names
    # and stale/failed state updates, even after their card page moves away.
    # Legacy unnamed posts keep the frozen compatibility path in _body_groups.
    covered = _announced_ids(db, card) | delivered_members(db, card, legacy=False)
    covered -= waiting
    if not covered - set(shown):
        return list(shown)
    covered -= initial_import_state.quiet_notification_ids(db, card["project_id"], covered - set(shown))
    wanted = (covered | {m for m in shown if positive(m)}) - waiting
    # thread order, same query shape as the card face; ids outside
    # this card's thread/project never enter the plan. A patient batch
    # spans threads, so its exact membership is the boundary instead.
    batch_ids = batch_message_ids(card)
    if batch_ids is not None:
        from notify_card_identity import batch_pairs
        pairs = batch_pairs(card, batch_ids)
        marks = ",".join("(?,?)" for _ in pairs)
        args = [v for pair in pairs for v in pair]
        return [r["message_id"] for r in db.execute(
            "SELECT message_id FROM messages WHERE (project_id,message_id) IN (VALUES " + marks + ") "
            "ORDER BY posted_at_ts, message_id", args)
            if r["message_id"] in wanted]
    return [r["message_id"] for r in db.execute(
        "SELECT message_id FROM messages WHERE (message_id=? OR "
        "parent_id=?) AND project_id=? "
        "ORDER BY message_id<>?, posted_at_ts, message_id",
        (card["root_message_id"], card["root_message_id"],
         card["project_id"], card["root_message_id"]))
        if r["message_id"] in wanted]


def _prior_remote_ids(db, card) -> tuple[dict, set, dict, set, set, dict]:
    """Return latest remote ids, attachment ids and the remote-id history.

    Updates re-plan the thread's attachments; naming the message that already
    carries an identical file lets the worker reuse it without posting a copy.
    """
    out: dict = {}
    attachment_ids = set()
    remotes = {}
    file_attachment_ids = set()
    uncertain = set()
    receipt_counts = {}
    for r in db.execute(
            """SELECT p.part_id, p.remote_id, p.payload_sha256, p.attachment_id,p.state
               FROM notification_render_parts p
               JOIN notification_renders r ON r.delivery_id=p.delivery_id
               WHERE r.card_id=?
                 AND p.kind='attachment_part'
                 AND (p.state IN ('delivered','unknown')
                      OR (p.state='pending' AND r.state IN ('sending','delivered')))
               ORDER BY r.render_rev, p.idx""", (card["card_id"],)):
        if r["state"] != "delivered" or not isinstance(r["remote_id"], str) or not r["remote_id"]:
            uncertain.add(("part", r["part_id"]))
            if type(r["attachment_id"]) is int:
                uncertain.add(("attachment", r["attachment_id"]))
            continue
        out[r["part_id"]] = (str(r["remote_id"]), r["payload_sha256"])
        receipt_counts[r["remote_id"]] = receipt_counts.get(r["remote_id"], 0) + 1
        remotes.setdefault((r["part_id"], r["payload_sha256"]), set()).add(str(r["remote_id"]))
        if type(r["attachment_id"]) is int:
            attachment_ids.add(r["attachment_id"])
            if valid_hash(r["payload_sha256"]):
                file_attachment_ids.add(r["attachment_id"])
    return out, attachment_ids, remotes, file_attachment_ids, uncertain, receipt_counts


def prior_body_posts(db, card) -> dict:
    """post key -> remote id of the newest delivered body chunk. Chunks
    from before per-reply posts carry no key; they are the ``legacy``
    group's posts by chunk index."""
    out: dict = {}
    for r in db.execute(
            """SELECT p.part_id, p.name, p.remote_id
               FROM notification_render_parts p
               JOIN notification_renders r ON r.delivery_id=p.delivery_id
               WHERE r.card_id=? AND p.kind='body_part'
                 AND p.state='delivered' AND p.remote_id IS NOT NULL
               ORDER BY r.render_rev, p.idx""", (card["card_id"],)):
        key = r["name"] or f"legacy#{int(r['part_id'].rsplit(':', 1)[1])}"
        out[key] = str(r["remote_id"])
    return out


def delivered_members(db, card, *, legacy: bool) -> set:
    """Message ids carried by this card's delivered body chunks — the
    shown set and announced coverage of every render that delivered an
    unnamed (``legacy``, pre-per-reply) or a named chunk."""
    out: set = set()
    named = "IS NULL" if legacy else "IS NOT NULL"
    complete = "" if legacy else (
        " AND NOT EXISTS(SELECT 1 FROM notification_render_parts missing "
        "WHERE missing.delivery_id=r.delivery_id AND missing.kind='body_part' "
        "AND missing.state!='delivered')")
    for r in db.execute(
            f"""SELECT DISTINCT r.delivery_id, r.spec_json, m.shown
               FROM notification_renders r
               JOIN notification_render_parts p ON p.delivery_id=r.delivery_id
               LEFT JOIN notification_view_manifests m
                 ON m.manifest_id=r.manifest_id
               WHERE r.card_id=? AND p.kind='body_part' AND p.name {named}
                 AND p.state='delivered' {complete}""", (card["card_id"],)):
        # Header/body-split plans identify each delivered post by name. The
        # shown set also includes face-only and deleted posts, so it cannot
        # prove that those posts rode an older combined thread body. Keep the
        # original membership rule for historical unsplit/legacy plans.
        prior_spec = json.loads(r["spec_json"] or "{}")
        manifest = (prior_spec.get("parts") or {}).get("manifest") or []
        names = [p.get("name") or "" for p in manifest if p.get("kind") == "body_part"]
        if not legacy and any(re.fullmatch(r"m:[1-9][0-9]*:header#1", name) for name in names):
            out.update(int(match[1]) for name in names
                       if (match := BODY_POST_KEY.fullmatch(name)))
            continue
        rows = [r["shown"]] + [c[0] for c in db.execute(
            "SELECT coverage FROM notification_intent_cards "
            "WHERE delivery_id=?", (r["delivery_id"],))]
        for raw in rows:
            try:
                ids = json.loads(raw or "[]")
            except (ValueError, TypeError, RecursionError):
                continue
            if isinstance(ids, list):
                out.update(m for m in ids if positive(m))
    return out


def _body_groups(db, card, planned, prior) -> list:
    """[(post key, message ids)] — one thread post per message, however
    many arrived in the same tick and whether or not an intent announced
    them (owner rule 2026-10-03: every write stays separate). Messages
    already delivered inside another post stay where they are: unnamed
    pre-per-reply (``legacy``) posts are frozen — never rewritten with a
    page subset nor re-posted — and a reply the earlier rule appended to
    the post before it keeps riding that post instead of re-notifying."""
    if card["kind"] != "thread":
        # one post per signal, keyed by the signal — a page move adds
        # the other page's posts instead of rewriting this page's ones
        return [(_signal_post_key(k), [k]) for k in planned]
    announced = _announced_ids(db, card) if prior else set()
    frozen = (delivered_members(db, card, legacy=True)
              if any(k.startswith("legacy#") for k in prior) else set())
    carried = delivered_members(db, card, legacy=False) if prior else set()
    owners, owner = {}, None
    for row in db.execute(
            "SELECT message_id FROM messages WHERE project_id=? AND "
            "(message_id=? OR parent_id=?) ORDER BY posted_at_ts,message_id",
            (card["project_id"], card["root_message_id"], card["root_message_id"])):
        key = f"m:{row[0]}"
        if key + "#1" in prior or key + ":header#1" in prior:
            owner = key
        elif row[0] in carried:
            owners[row[0]] = owner
    groups = []
    for mid in planned:
        if f"m:{mid}#1" in prior or f"m:{mid}:header#1" in prior or mid in announced:
            groups.append((f"m:{mid}", [mid]))
        elif mid in frozen:
            continue
        elif mid in carried:
            # A previously appended reply may page away from its owner.
            # Keep its existing post instead of opening a duplicate.
            for key, mids in groups:
                if key == owners.get(mid):
                    mids.append(mid)
                    break
        else:
            groups.append((f"m:{mid}", [mid]))
    return groups


def _signal_post_key(key) -> str:
    return "s:" + hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:16]


def _prior_body_sha(db, card) -> dict:
    """post key -> payload sha256 of the newest delivered body chunk."""
    out: dict = {}
    for r in db.execute(
            """SELECT p.name, p.payload_sha256
               FROM notification_render_parts p
               JOIN notification_renders r ON r.delivery_id=p.delivery_id
               WHERE r.card_id=? AND p.kind='body_part' AND p.name IS NOT NULL
                 AND p.state='delivered' AND p.remote_id IS NOT NULL
               ORDER BY r.render_rev, p.idx""", (card["card_id"],)):
        out[r["name"]] = r["payload_sha256"]
    return out


def _attachment_captions(db, card, attachments, cfg=None) -> dict:
    """添付の同一投稿内captionに元投稿の5項目表示を付け、取得失敗を区別する。"""
    if not attachments:
        return {}
    ids = [a["attachment_id"] for a in attachments]
    ph = ",".join("?" * len(ids))
    rows = db.execute(
        f"""SELECT a.attachment_id, a.message_id, m.posted_at, m.sender_name, m.organization, m.project_id
            FROM attachments a JOIN messages m ON m.message_id=a.message_id
            WHERE a.attachment_id IN ({ph})""", ids).fetchall()
    where = {r["attachment_id"]: r for r in rows}
    privacy = preview_privacy(cfg)
    out = {}
    for a in attachments:
        r = where.get(a["attachment_id"])
        if privacy == "minimal":
            # the caption rides the push preview; minimal names neither the
            # patient, the sender nor the file, but still says a fetch failed
            out[a["attachment_id"]] = "📎 MCS: 添付ファイル" + (
                " — " + ACQUISITION_STATES["fetch_failed"] if a.get("unavailable") else "")
            continue
        if a.get("unavailable"):
            tail = ACQUISITION_STATES["fetch_failed"]
        elif r is not None and presenter(card["transport"]).CAPTION == "header":
            tail = preview_header(db, r["project_id"], r, privacy)
        elif r is not None:
            tail = notification_preview(
                db, {"kind": "thread", "project_id": r["project_id"]},
                {"shown": [r["message_id"]]}, limit=260, cfg=cfg)
        else:
            tail = ""
        name = a["name"]
        if r is not None and not a.get("unavailable"):
            room = 300 - len(tail) - len(" / 📎 ")
            if len(name) > room:
                ext = os.path.splitext(name)[1]
                ext = ext if len(ext) <= 16 else ""
                name = name[:room - 1 - len(ext)] + "…" + ext
        text = (f"{tail} / 📎 {name}" if r is not None and not a.get("unavailable")
                else f"📎 {a['name']}" + (f" — {tail}" if tail else ""))
        out[a["attachment_id"]] = text[:300]
    return out


def attachment_history_card(db, card, op):
    """(card whose sealed attachment receipts an update reuses, inherited): a Slack reply card
    reuses its canonical parent's receipts only while the parent names the reply's native
    thread; (None, True) when that parent no longer does (its attachments stay unverified)."""
    if card["transport"] == "slack" and op in ("create", "update") and "|reply:" in card["card_key"]:
        # Reuse the canonical parent's sealed receipts, never its body plan.
        # The native thread and scope must still be the ones this reply names.
        from notify_cards import reply_thread_target
        parent = reply_thread_target(db, card)
        return (parent if parent is not None and parent["thread_id"] == card["thread_id"] else None), True
    return card, False


def _lineworks_update_budget(db, card, keyed):
    """Keep each source post to its initial chunks plus three later messages."""
    previous, sent, initial = {}, {}, {}
    candidates = dict(keyed)
    seen = set()
    limit_text = "↳ この投稿の更新上限に達しました。最新の要約・スタンプ・原文はMCSで確認してください。"
    for row in db.execute("SELECT spec_json,delivery_id FROM notification_renders "
                          "WHERE card_id=? AND state='delivered' ORDER BY render_rev",
                          (card["card_id"],)):
        # GC removes source text, but retains the sealed part identities and
        # receipts. Those receipts still consume the immutable-post budget.
        old = json.loads(row["spec_json"]).get("parts", {}) if row["spec_json"] else {}
        manifest = {p["part_id"]: p for p in old.get("manifest", [])}
        receipts = db.execute(
            "SELECT * FROM notification_render_parts WHERE delivery_id=? ORDER BY idx",
            (row["delivery_id"],)).fetchall()
        counts = {}
        for receipt in receipts:
            name = receipt["name"] or ""
            if receipt["kind"] != "body_part" or not name.startswith(("m:", "s:")):
                continue
            group = name.split("#")[0].removesuffix(":header").removesuffix(":limit")
            part = manifest.get(receipt["part_id"], {})
            identity = (name, receipt["payload_sha256"], receipt["remote_id"])
            if receipt["state"] == "delivered":
                text = candidates.get(name)
                if name.endswith(":limit#1"):
                    text = limit_text
                if part:
                    text = old["thread_body_parts"][int(receipt["part_id"].split(":")[1]) - 1]
                previous[name] = text if text is not None and text_sha256(text) == receipt["payload_sha256"] else None
            reused = (part.get("prior_remote_id") if part else
                      receipt["remote_id"] and identity in seen)
            if (not reused and (receipt["state"] in ("delivered", "unknown")
                    or receipt["error_code"] == "operator_part_resolve")):
                counts[group] = counts.get(group, 0) + 1
            if receipt["state"] == "delivered" and receipt["remote_id"]:
                seen.add(identity)
        for group, count in counts.items():
            initial.setdefault(group, count)
            sent[group] = sent.get(group, 0) + count
    groups = {}
    for name, chunk in keyed:
        group = name.split("#")[0].removesuffix(":header")
        groups.setdefault(group, []).append((name, chunk))
    out = []
    for group, chunks in groups.items():
        if group not in initial:
            out.extend(chunks)
            continue
        remaining = initial[group] + LINEWORKS_POST_UPDATES - sent[group]
        changed = sum(previous.get(name) != chunk for name, chunk in chunks)
        limit_key = group + ":limit#1"
        if limit_key in previous or changed >= remaining > 0 or (changed and remaining <= 0):
            # Keep all proven old text; the last allowed message explains the cap.
            out.extend((name, text) for name, text in previous.items()
                       if name.split("#")[0].removesuffix(":header").removesuffix(":limit") == group
                       and name != limit_key and text is not None)
            if remaining > 0 or limit_key in previous:
                out.append((limit_key, limit_text))
        else:
            out.extend(chunks)
    return out


def build_manifest(db, card, spec, content, in_thread_body, *, cfg=None,
                         face_mids=frozenset(), face_posts=(),
                         waiting=frozenset()) -> tuple[dict, str | None]:
    """Return new parts and an optional hold reason using borrowed read-only DB access.

    Inputs are unchanged. The caller owns render/part persistence and its transaction.
    The card is always
    part 0; a thread-bound render adds the thread, every body chunk and
    every covered attachment as individually journaled parts. An update
    names, per body chunk and unchanged attachment, the message that
    already carries it (``prior_remote_id``) so each stays one post.
    A post in ``face_mids`` is shown whole on the card: only its new-reply
    notice remains in the thread; earlier body chunks become collected."""
    parts = dict(spec["parts"])
    budget_hold = None
    visible_providers = _provider_visibility(parts)
    reused_card = _reusable_lineworks_card(db, card, spec, parts, content,
                                         face_posts, visible_providers)
    visible = {"containers": parts["containers"], "footer": parts["footer"],
               "action_rows": parts["action_rows"]}
    if "preview_text" in parts:
        visible["preview_text"] = parts["preview_text"]
    if "processing_display_version" in parts:
        visible["processing_display_version"] = parts["processing_display_version"]
    if "processing_header_quiet" in parts:
        visible["processing_header_quiet"] = parts["processing_header_quiet"]
    if "section_divider_version" in parts:
        visible["section_divider_version"] = parts["section_divider_version"]
    if "slack_thread_policy" in parts:
        visible["slack_thread_policy"] = parts["slack_thread_policy"]
    card_payload = canonical(visible)
    manifest = [{"part_id": "card", "kind": "card", "index": 0,
                 "sha256": hashlib.sha256(card_payload).hexdigest(),
                 "bytes": len(card_payload)}]
    if reused_card:
        manifest[0]["prior_remote_id"] = reused_card
    if not in_thread_body or spec["op"] == "revoke":
        parts["manifest"] = manifest
        return parts, None
    idx = 1
    tname = parts.get("thread_name") or card["card_key"]
    manifest.append({"part_id": "thread", "kind": "thread",
                     "index": idx, "name": tname,
                     "sha256": text_sha256(tname)})
    idx += 1
    if isinstance(cfg, dict) and not _card_open_for_updates(cfg, card):
        # frozen thread card: the face is the terminal display and no patient
        # content — new or edited — may flow to this route anymore
        planned = []
    else:
        planned = _thread_plan_ids(db, card, content["shown"], waiting)
    update = spec["op"] == "update"
    posts = prior_body_posts(db, card) if update else {}
    keyed = []                             # (post key, chunk)
    cleanup = []
    attachment_card, inherited_attachments = attachment_history_card(db, card, spec["op"])
    if attachment_card is None:
        attachment_card, inherited_attachments = card, False
        budget_hold = "attachment_upload_identity_unverified"
    verified_body, verified_attachments, attachment_identities = (
        _same_thread_delivered_parts(db, attachment_card)
        if update or inherited_attachments else ({}, {}, {}))
    if inherited_attachments:
        verified_body = _same_thread_delivered_parts(db, card)[0] if update else {}
    present = presenter(card["transport"])
    split_chunks = (partial(split_body_chunks,
                           wire_limit=present.THREAD_PART_WIRE_LIMIT,
                           wire_size=present.thread_part_wire_size)
                    if hasattr(present, "THREAD_PART_WIRE_LIMIT") else split_body_chunks)
    editable = present.EDITABLE
    # Discord may add a channel notice for a new reply.
    announce_thread = card["transport"] in ANNOUNCE_TRANSPORTS and card["kind"] == "thread"
    announced = (_announced_ids(db, card, event_ids=set(spec["delivery"]["intent_event_ids"]),
                               body_only=True)
                 if update and announce_thread else set())
    if hasattr(present, "overflow"):
        keyed.extend(present.overflow(parts, split_chunks))
    groups = _body_groups(db, card, planned, posts)
    for key, mids in groups:
        man = {"shown": json.dumps(mids, ensure_ascii=False)}
        body = card_body_text(db, card, man, max_chars=None, cfg=cfg,
                              visible_providers=visible_providers)[1]
        # lossless — no chunk dropped
        header, divider, original = body.partition("\n" + SECTION_RULE + "\n")
        header_chunks = []
        if mids and set(mids) <= face_mids:
            chunks = []                    # the card face carries this post whole
            notice = header.split("\n", 1)[0] + "\n新しい返信をカードに追加しました。"
            prior_notice = verified_body.get(key + ":header#1")
            if divider and update and (
                    any(mid in announced and mid != card["root_message_id"] for mid in mids)
                    or (prior_notice and prior_notice[1] == text_sha256(notice))):
                # Keep the existing journaled header identity: a new reply
                # broadcasts once; later renders reuse/edit that exact post.
                header_chunks = [notice]
        elif divider and card["layout"] >= 3:
            header_chunks = split_chunks(header)
            if parts.get("section_divider_version") == 1 and header_chunks:
                suffix = "\n" + SECTION_RULE
                combined = header_chunks[-1] + suffix
                if (len(combined) <= THREAD_PART_LIMIT
                        and (getattr(present, "THREAD_PART_WIRE_LIMIT", None) is None
                             or present.thread_part_wire_size(combined) <= present.THREAD_PART_WIRE_LIMIT)):
                    header_chunks[-1] = combined
                else:
                    header_chunks.append(suffix)
            chunks = split_chunks(original)
        else:
            # Existing names remain stable until a new source post is issued.
            chunks = split_chunks(body)
        keyed += [(f"{key}:header#{k}", c)
                  for k, c in enumerate(header_chunks, 1)]
        keyed += [(f"{key}#{k}", c) for k, c in enumerate(chunks, 1)]
        if editable:
            for old_key, (remote_id, sha) in verified_body.items():
                prefix, separator, number = old_key.rpartition("#")
                counts = {key: len(chunks), key + ":header": len(header_chunks)}
                if (separator and prefix in counts and number.isascii() and number.isdecimal()
                        and int(number) > counts[prefix] and sha != text_sha256(_THREAD_BODY_COLLECTED)):
                    cleanup.append((old_key, _THREAD_BODY_COLLECTED))
                    posts[old_key] = remote_id
    if not editable and update:
        keyed = _lineworks_update_budget(db, card, keyed)
    if any(not chunk.strip() for _key, chunk in keyed):
        budget_hold = "blank_part_unrepresentable"
    attachments = _plan_attachments(db, planned)
    group_cost = int(card["transport"] == "slack" and card["kind"] == "thread"
                     and any(not a.get("unavailable") for a in attachments))
    if len(keyed) + len(attachments) + group_cost > MAX_PARTS - 2:
        # Hold the render as a whole: retaining the earliest chunks silently
        # loses new replies and can overwrite already delivered content.
        budget_hold = "part_budget_exceeded"
        # LINE WORKS card text continues in display#k (cards.validate needs
        # them); only the per-post groups are withheld.
        keyed = [kc for kc in keyed if kc[0].startswith("display#")] + [
            ("truncated#1", _TRUNCATED_PART)]
        attachments = []
    if len(keyed) + len(attachments) + len(cleanup) + group_cost > MAX_PARTS - 2:
        # Keep the resource bound and withhold this whole render: never
        # report success while a proven old summary chunk remains untouched.
        budget_hold = budget_hold or "thread_cleanup_budget_exceeded"
    else:
        keyed += cleanup
    cleanup_keys = {key for key, _text in cleanup}
    parts["thread_body_parts"] = [c for _k, c in keyed]
    prior, prior_attachment_ids, prior_remotes, prior_file_attachment_ids, uncertain_attachments, receipt_counts = (
        _prior_remote_ids(db, attachment_card)
        if update or inherited_attachments else ({}, set(), {}, set(), set(), {}))
    if inherited_attachments:
        # A still-live parent plan may send later. Its pending/held parts
        # cannot be treated as absence of a previous upload.
        for pending in db.execute(
                "SELECT p.part_id,p.attachment_id FROM notification_render_parts p "
                "JOIN notification_renders r ON r.delivery_id=p.delivery_id "
                "WHERE r.card_id=? AND p.kind='attachment_part' "
                "AND r.state IN ('queued','held','sending','unknown')",
                (attachment_card["card_id"],)):
            uncertain_attachments.add(("part", pending["part_id"]))
            uncertain_attachments.add(("attachment", pending["attachment_id"]))
    same = _prior_body_sha(db, card) if update and not editable else {}
    for i, (key, chunk) in enumerate(keyed):
        entry = {"part_id": f"body:{i + 1:04d}",
                 "kind": "body_part", "index": idx, "name": key,
                 "sha256": text_sha256(chunk),
                 "bytes": len(chunk.encode("utf-8"))}
        if key in posts and (editable
                             or same.get(key) == entry["sha256"]):
            # Slack/Discord rewrite the post in place; LINE WORKS only
            # skips a byte-identical post (it cannot edit, so any other
            # change is posted anew)
            entry["prior_remote_id"] = posts[key]
            proven = verified_body.get(key)
            if key in cleanup_keys:
                entry["edit_only"] = True
            elif proven and valid_hash(proven[1]) and proven[1] != entry["sha256"]:
                # A changed post must rewrite its exact delivered target;
                # another same-text post can never stand in for it.
                entry["prior_remote_id"] = proven[0]
                entry["edit_only"] = True
        if announce_thread:
            post = BODY_POST_KEY.fullmatch(key)
            # An edit/page move can create a first thread part beside a new
            # intent. Only that intent's source posts may notify the channel.
            entry["broadcast"] = bool(post and int(post[1]) in announced
                                      and not entry.get("prior_remote_id"))
        manifest.append(entry)
        idx += 1
    parent_history = (prior, prior_attachment_ids, prior_remotes, prior_file_attachment_ids,
                      uncertain_attachments, receipt_counts, verified_attachments, attachment_identities)
    own_history = None
    parent_attachment_ids = set()
    if inherited_attachments:
        parent_attachment_ids = prior_attachment_ids | {
            value for kind, value in uncertain_attachments if kind == "attachment"}
        _, own_verified, own_identities = _same_thread_delivered_parts(db, card)
        own_history = (*_prior_remote_ids(db, card), own_verified, own_identities)
    if card["transport"] == "slack" and (update or inherited_attachments):
        # a pruned file whose remote identity is already proven stays
        # deliverable by FID reuse — the blob is never read again
        attachments = [
            _slack_pruned_reuse(db, a, inherited_attachments=inherited_attachments,
                                parent_history=parent_history, own_history=own_history,
                                parent_attachment_ids=parent_attachment_ids)
            for a in attachments]
    captions = _attachment_captions(db, card, attachments, cfg)
    att_entries = []
    for a in attachments:
        inherited_part = inherited_attachments and (
            a["attachment_id"] in parent_attachment_ids
            or f"attach:{a['attachment_id']:04d}" in parent_history[0]
            or ("part", f"attach:{a['attachment_id']:04d}") in parent_history[4])
        if inherited_attachments:
            (prior, prior_attachment_ids, prior_remotes, prior_file_attachment_ids,
             uncertain_attachments, receipt_counts, verified_attachments, attachment_identities) = (
                parent_history if inherited_part else own_history)
        entry = {"part_id": f"attach:{a['attachment_id']:04d}",
                 "kind": "attachment_part", "index": idx, **a}
        if captions.get(a["attachment_id"]):
            entry["caption"] = captions[a["attachment_id"]]
        rid, sha = prior.get(entry["part_id"], (None, None))
        if inherited_part:
            own_prior, own_ids, own_remotes, _, own_uncertain, own_counts, _, own_proofs = own_history
            own_rid, own_sha = own_prior.get(entry["part_id"], (None, None))
            child_proofs = own_proofs.get(own_rid, [])
            expected_child = (entry["part_id"], a["attachment_id"], a.get("sha256"), a.get("bytes"))
            if (("part", entry["part_id"]) in own_uncertain
                    or ("attachment", a["attachment_id"]) in own_uncertain):
                budget_hold = budget_hold or "attachment_upload_identity_unverified"
            elif own_rid or a["attachment_id"] in own_ids:
                # Parent proof cannot erase a conflicting or unverified child
                # receipt, including a second file with identical bytes.
                if (own_rid != rid or own_sha != sha or not child_proofs
                        or len(child_proofs) != own_counts.get(own_rid)
                        or own_remotes.get((entry["part_id"], own_sha)) != {rid}
                        or any(proof is None or proof[:4] != expected_child
                               or proof[5] not in ("file", "private_stage") for proof in child_proofs)):
                    budget_hold = budget_hold or "attachment_upload_identity_unverified"
        if inherited_part and a.get("unavailable") and (
                rid or ("attachment", a["attachment_id"]) in uncertain_attachments):
            budget_hold = budget_hold or "attachment_upload_identity_unverified"
        if card["transport"] == "slack" and (update or inherited_attachments) and not a.get("unavailable"):
            if (("part", entry["part_id"]) in uncertain_attachments
                    or ("attachment", a["attachment_id"]) in uncertain_attachments):
                budget_hold = budget_hold or "attachment_upload_identity_unverified"
            elif rid:
                proofs = attachment_identities.get(rid, [])
                # operator_verified is a receipt-attested upload identity: it is
                # honoured like a sealed file proof for reuse but never created
                # by the writer — only by an applied human approval.
                sealed = [proof for proof in proofs if proof is not None
                          and proof[5] in ("file", "private_stage", "operator_verified")]
                collected = [proof for proof in proofs if proof is not None and proof[5] == "collected"]
                manual_edits = [proof for proof in proofs if proof is not None
                                and proof[5] in ("operator_edit", "private_operator_edit")]
                expected = (entry["part_id"], a["attachment_id"], a.get("sha256"), a.get("bytes"))
                unavailable_only = (sha is None and proofs
                    and len(proofs) == receipt_counts.get(rid)
                    and all(proof is not None and proof[:4] == (entry["part_id"], a["attachment_id"], None, None)
                            and proof[5] == "unavailable" for proof in proofs)
                    and len({proof[4] for proof in proofs}) == 1
                    and a["attachment_id"] not in prior_file_attachment_ids
                    and not any(part_id == entry["part_id"] and valid_hash(previous_hash)
                                for part_id, previous_hash in prior_remotes))
                if unavailable_only:
                    rid = None  # the previous receipt was an unavailable-text post, not a file
                elif (not valid_hash(a.get("sha256")) or type(a.get("bytes")) is not int
                        or a["bytes"] < 0 or not (sealed or collected and manual_edits)
                        or len(proofs) != receipt_counts.get(rid)
                        or len(prior_remotes.get((entry["part_id"], sha), ())) != 1
                        or any(proof is None or proof[:4] != expected or proof[5] not in ("file", "private_stage", "collected", "operator_edit", "private_operator_edit", "operator_verified")
                               for proof in proofs)
                        or len({proof[4] for proof in proofs}) != 1 or sha != a.get("sha256")):
                    budget_hold = budget_hold or "attachment_upload_identity_unverified"
                elif any(not any(later[6] > previous[6] and later[7] for later in sealed + manual_edits)
                         for previous in collected):
                    budget_hold = budget_hold or "attachment_upload_identity_unverified"
                elif any(not any(previous[6] < edit[6] and (
                                     previous[8] or previous[5] == "collected" and any(
                                         native[7] and previous[6] < native[6] < edit[6] for native in sealed))
                                 for previous in sealed + collected)
                         for edit in manual_edits):
                    budget_hold = budget_hold or "attachment_upload_identity_unverified"
                else:
                    entry["name"] = (sealed or collected)[0][4]
                    if any(proof[5] == "operator_verified" for proof in sealed):
                        entry["operator_verified"] = True
            elif a["attachment_id"] in prior_attachment_ids:
                budget_hold = budget_hold or "attachment_upload_identity_unverified"
        if rid and a.get("unavailable") and entry.get("caption"):
            if card["transport"] != "slack":
                # its 取得失敗 line is already in the thread — never repeat it
                entry["prior_remote_id"] = rid
            else:
                proofs = attachment_identities.get(rid, [])
                unavailable_only = (sha is None and proofs
                    and len(proofs) == receipt_counts.get(rid)
                    and all(proof is not None and proof[:4] == (entry["part_id"], a["attachment_id"], None, None)
                            and proof[5] == "unavailable" for proof in proofs)
                    and len({proof[4] for proof in proofs}) == 1
                    and a["attachment_id"] not in prior_file_attachment_ids
                    and not any(part_id == entry["part_id"] and valid_hash(previous_hash)
                                for part_id, previous_hash in prior_remotes))
                def file_proof(proof):
                    return (proof is not None and proof[:2] == (entry["part_id"], a["attachment_id"])
                            and proof[5] in ("file", "private_stage", "collected",
                                             "operator_edit", "private_operator_edit", "operator_verified"))

                def unavailable_reuse(proof):
                    return (proof is not None
                            and proof[:4] == (entry["part_id"], a["attachment_id"], None, None)
                            and proof[5] == "unavailable")
                file_only = (proofs and len(proofs) == receipt_counts.get(rid)
                    and all((file_proof(proof) or unavailable_reuse(proof)) for proof in proofs)
                    and len({proof[4] for proof in proofs}) == 1
                    and len({(proof[2], proof[3]) for proof in proofs if file_proof(proof)}) == 1)
                if unavailable_only:
                    # its 取得失敗 line is already in the thread — never repeat it
                    entry["prior_remote_id"] = rid
                elif file_only:
                    # the prior remote is a file id, not the caption's message
                    # ts — seal its kind so delivery never binds it as text
                    entry["prior_remote_id"] = rid
                    entry["prior_kind"] = "file"
                else:
                    budget_hold = budget_hold or "attachment_upload_identity_unverified"
        elif rid and a.get("sha256") and sha == a["sha256"]:
            # the same bytes are already in the thread — reuse, never
            # upload a second copy on every update render
            entry["prior_remote_id"] = rid
            if inherited_part:
                entry["prior_owner_message_id"] = attachment_card["message_id"]
            proven = verified_attachments.get(entry["part_id"])
            if (update and not inherited_part and proven and proven[0] == rid and proven[1] == sha
                    and entry.get("caption") and entry["caption"] != proven[2]):
                entry["edit_only"] = True
        att_entries.append(entry)
    if (card["transport"] == "discord" and att_entries
            and spec.get("kind") == "thread"
            and spec.get("op") in ("create", "update")
            and parts.get("chat_format_version") == 1):
        # Discord chat-format file groups: each post's files ride the
        # surface carrying that post's original as one atomic upload;
        # unmapped or over-budget files hold the whole render.
        from adapters.common import spec as _spec
        manifest, unmapped = _order_discord_file_groups(
            db, manifest, att_entries, groups, face_mids, cleanup_keys)
        if unmapped:
            budget_hold = budget_hold or "attachment_surface_unmapped"
        rules = [i for i, c in enumerate(parts["containers"])
                 if c.get("rule") and c.get("type") == "text"]
        face_at = dict(zip(content["shown"], rules))
        for member in manifest:
            if member.get("kind") != "attachment_part" or member.get("unavailable"):
                continue
            source = db.execute("SELECT message_id FROM attachments WHERE attachment_id=?",
                                (member["attachment_id"],)).fetchone()
            if source and source[0] in face_mids:
                member["face_at"] = face_at.get(source[0])
            proofs = [row for row in db.execute(
                "SELECT p.remote_id,p.remote_file_id,r.* FROM notification_render_parts p "
                "JOIN notification_renders r ON r.delivery_id=p.delivery_id "
                "WHERE r.card_id=? AND r.state='delivered' AND p.state='delivered' "
                "AND p.kind='attachment_part' AND p.attachment_id=? AND p.payload_sha256=? "
                "AND p.bytes=? AND p.name=? AND p.remote_file_id IS NOT NULL",
                (card["card_id"], member["attachment_id"], member["sha256"],
                 member["bytes"], member["name"])) if scope_matches(row, stored_scope(card))]
            proven = {(row["remote_id"], row["remote_file_id"]) for row in proofs}
            if len(proven) == 1:
                member["prior_remote_id"], member["prior_remote_file_id"] = proven.pop()
            elif member.get("prior_remote_id"):
                budget_hold = budget_hold or "attachment_upload_identity_unverified"

        by_id = {e["part_id"]: e for e in manifest}
        over = False
        for e in manifest:
            if e.get("kind") != "file_group":
                continue
            members = [by_id[m] for m in e["members"]]
            if (len(members) > _spec.DISCORD_GROUP_MAX_MEMBERS
                    or any(m.get("bytes", 0) > _spec.DISCORD_GROUP_MAX_FILE_BYTES
                           for m in members)
                    or sum(m.get("bytes", 0) for m in members)
                    > _spec.DISCORD_GROUP_MAX_REQUEST_BYTES
                    - _spec.DISCORD_GROUP_REQUEST_OVERHEAD):
                over = True
            e["sha256"] = _spec.discord_file_group_sha256(
                {**spec, "parts": parts}, e["surface"], members)
        if over or len(manifest) > _spec.MAX_PARTS:
            budget_hold = budget_hold or "discord_file_group_budget"
    elif (card["transport"] == "lineworks" and att_entries
            and parts.get("chat_format_version") == 1):
        # Chat-format order is sealed here: each post's files are the
        # journaled messages right after that post's own thread content;
        # a post carried whole on the card face leads with its files.
        manifest = _order_chat_attachment_parts(
            db, manifest, att_entries, groups, face_mids, cleanup_keys)
        idx = len(manifest)
    else:
        for entry in att_entries:
            entry["index"] = idx
            manifest.append(entry)
            idx += 1
    if (card["transport"] == "slack" and card["kind"] == "thread"
            and any(e["kind"] == "attachment_part" and not e.get("unavailable")
                    for e in att_entries)):
        from adapters.common.spec import file_group_sha256
        parts["manifest"] = manifest
        manifest.append({"part_id": "file_group", "kind": "file_group", "index": idx,
                         "sha256": file_group_sha256({**spec, "parts": parts})})
        parts.setdefault("slack", {})["file_group"] = True
    parts["manifest"] = manifest
    return parts, budget_hold


def seed_parts(db, spec, now) -> None:
    """Persist the sealed plan rows in the same transaction as the
    render insert — restart-stable identities from the first write."""
    for p in spec["parts"]["manifest"]:
        # a captioned unavailable file is still delivered — as its
        # visible 📎 … — 取得失敗 line
        unavailable = p.get("unavailable") is True and not p.get("caption")
        db.execute(
            """INSERT INTO notification_render_parts(
                 delivery_id,part_id,kind,idx,payload_sha256,bytes,name,
                 attachment_id,state,error_code,updated_at,prior_remote_id)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (spec["delivery_id"], p["part_id"], p["kind"], p["index"],
             p.get("sha256"), p.get("bytes"), p.get("surface", p.get("name")),
             p.get("attachment_id"),
             "not_sent" if unavailable else "pending",
             "attachment_unavailable" if unavailable else None, now,
             p.get("prior_remote_id")))


def rollup_state(db, delivery_id) -> str:
    """none / pending / complete / incomplete — complete iff the planned
    part-id set equals the delivered part-id set."""
    rows = db.execute(
        "SELECT state FROM notification_render_parts WHERE delivery_id=?",
        (delivery_id,)).fetchall()
    if not rows:
        return "none"
    states = {r["state"] for r in rows}
    if states <= {"delivered"}:
        return "complete"
    if states <= {"pending", "delivered"}:
        return "pending"      # still could complete — nothing failed
    return "incomplete"


def update_state(db, delivery_id, now) -> str:
    state = rollup_state(db, delivery_id)
    # an unchanged rollup is bookkeeping, not delivery progress: keep
    # updated_at for real transitions so observers do not see phantom progress
    db.execute(
        "UPDATE notification_renders SET parts_state=?,updated_at=? "
        "WHERE delivery_id=? AND parts_state IS NOT ?", (state, now, delivery_id, state))
    return state

"""Slack native card calls and transport-specific journaled delivery.

Single native writes and their outcome classes live in ``wire``; the
attachment / file-group part edges live in ``delivery_files``.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import time
from collections.abc import Mapping

from adapters.common import envelopes, eventlog, journal, routes
from adapters.common.spec import post_scoped, reply_card_key, token_map
from adapters.common.worker import SendNotAdmitted, WorkspaceDeliveryWorker as _BaseWorker

from .cards import render, validate
from .channel_kind import conversation_kind
from .channel_kind_store import write_channel_kinds
from .delivery_files import SlackFileParts, _file_problem
from .emoji_text import slack_emoji_pattern
from .presentation import escape_mrkdwn, mention_ids, thread_part_blocks
from .paths import notify_dirs
from .wire import (_REPOST_ON_UPDATE, _TS, RETRY_ALLOWED, _failed, _payload,
                   call_native, single_attempt)

_log = eventlog.make_logger(__name__)
# A failed users.info (missing scope, 429, network) is retried after this
# long — same idea as registry.CAPABILITY_NEG_S; successes never expire.
NAME_NEG_S = 900
NAME_CACHE_MAX = 1024
# Match the runner's durable Slack wire budget; old sealed specs may predate it.
# Body edits pass parse="none": chat.update defaults to "client" (postMessage to
# "none"), which re-parses the text and can push an in-budget part past the limit.
BODY_WIRE_MAX = 3500
_REPLIES_MAX_PAGES = 10
_REPLIES_DEADLINE_S = 20
_BLOCK_TYPES = frozenset({"section", "divider", "actions", "context", "image", "header",
                          "input", "file", "video", "rich_text", "table", "markdown", "container"})
_METRIC_MAX_BYTES = 1024 * 1024
_METRIC_MAX_NODES = 10000
_METRIC_MAX_DEPTH = 64


def _rejection_metrics(kwargs, blocks, method, variant):
    """Measure request shape without returning request contents or identifiers."""
    text = kwargs.get("text")
    if not isinstance(text, str):
        raise ValueError("text_unavailable")
    payload = dict(kwargs)
    if blocks:
        payload["blocks"] = blocks
    stack, count, max_text, nodes, size = [(payload, 0, False, "value")], 0, 0, 0, 0
    while stack:
        item, depth, in_blocks, kind = stack.pop()
        nodes += 1
        if nodes > _METRIC_MAX_NODES or depth > _METRIC_MAX_DEPTH:
            raise ValueError("payload_too_complex")
        if isinstance(item, str):
            if len(item) > _METRIC_MAX_BYTES:
                raise ValueError("payload_too_large")
            size += len(item.encode("utf-8"))
            if size > _METRIC_MAX_BYTES:
                raise ValueError("payload_too_large")
        if isinstance(item, dict):
            if len(stack) + len(item) + nodes > _METRIC_MAX_NODES:
                raise ValueError("payload_too_complex")
            block_type = item.get("type")
            if kind == "block" and isinstance(block_type, str) and block_type in _BLOCK_TYPES:
                count += 1
            value = item.get("text")
            if in_blocks and isinstance(value, str):
                max_text = max(max_text, len(value))
            for key, value in item.items():
                if not isinstance(key, str):
                    raise ValueError("payload_key_invalid")
                if len(key) > _METRIC_MAX_BYTES:
                    raise ValueError("payload_too_large")
                size += len(key.encode("utf-8"))
                if size > _METRIC_MAX_BYTES:
                    raise ValueError("payload_too_large")
                block_list = (item is payload and key == "blocks") or (in_blocks and key == "child_blocks")
                stack.append((value, depth + 1, in_blocks or block_list,
                              "blocklist" if block_list else "value"))
        elif isinstance(item, (list, tuple)):
            if len(stack) + len(item) + nodes > _METRIC_MAX_NODES:
                raise ValueError("payload_too_complex")
            stack.extend((value, depth + 1, in_blocks, "block" if kind == "blocklist" else "value")
                         for value in item)
        elif type(item) is int and item.bit_length() > 256:
            raise ValueError("payload_number_too_large")
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(compact) > _METRIC_MAX_BYTES:
        raise ValueError("payload_too_large")
    return {"slack_method": method if method in ("post", "update") else "unknown",
            "slack_variant": variant, "text_chars": len(text), "text_bytes": len(text.encode("utf-8")),
            "blocks_present": int(bool(blocks)), "block_count": count,
            "max_block_text_chars": max_text, "compact_json_bytes": len(compact)}



class SlackCardAdapter:
    """An inert native-client adapter until explicitly bound and called."""

    def __init__(self, app, *, team_id, application_id, channel_id,
                 profile, native_adapter=None, root=None, settings=None):
        # Hermes keeps one native client per workspace; app.client is only
        # the first workspace's client when several bot tokens are connected.
        self._client = (native_adapter._get_client(channel_id, team_id=team_id)
                        if native_adapter is not None else app.client)
        self._root = root   # MCS data root: attachments must resolve under it
        self._team_id = team_id
        self._application_id = application_id
        self._channel_id = channel_id
        self._profile = profile
        self._settings = settings or {"transport": "slack", "team_id": team_id,
                                      "application_id": application_id,
                                      "channel_id": channel_id, "profile": profile}
        self._bound = False
        self._bot_id = ""
        self._bot_user_id = ""
        self._names: OrderedDict = OrderedDict()
        self._channel_kinds = {}

    async def display_name(self, uid):
        """The member's Slack display (or real) name via users.info —
        cached per worker, None when unknown. A missing users:read
        scope or any API error is cached as unknown for NAME_NEG_S
        (then re-asked), never raised."""
        hit = self._names.get(uid)
        if hit is not None and (hit[1] is None
                                or time.monotonic() < hit[1]):
            self._names.move_to_end(uid)
            return hit[0]
        name = None
        try:
            user = _payload(await self._client.users_info(user=uid)) \
                .get("user") or {}
            prof = user.get("profile") or {}
            for got in (prof.get("display_name"), prof.get("real_name"),
                        user.get("real_name")):
                if isinstance(got, str) and got.strip():
                    name = " ".join(got.split())[:80]
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        self._names[uid] = (name, None if name
                            else time.monotonic() + NAME_NEG_S)
        self._names.move_to_end(uid)
        if len(self._names) > NAME_CACHE_MAX:
            self._names.popitem(last=False)
        return name

    async def bind(self):
        """Verify the native client belongs to the intended workspace."""
        self._bound = False
        self._bot_id = self._bot_user_id = ""
        try:
            identity = _payload(await self._client.auth_test())
        except Exception:
            return False
        self._bound = identity.get("ok") is True \
            and identity.get("team_id") == self._team_id
        if self._bound:
            # authorship identity for thread-reply dedupe — a foreign
            # message with identical text can never bind a part
            bot = identity.get("bot_id")
            self._bot_id = bot if isinstance(bot, str) else ""
            user = identity.get("user_id")
            self._bot_user_id = user if self._bot_id and isinstance(user, str) else ""
        await self._classify_channels()
        return self._bound


    async def _classify_channels(self):
        """One conversations.info per route channel, cached until re-bind.

        External/cross-workspace shared channels are the only kind that
        holds sends; public and unverified are recorded for diagnostics
        but never stop delivery. Failures of any single lookup — including
        a client without conversations_info — leave that channel
        unverified and never affect bind or the other channels."""
        kinds = {}
        client = self.single_attempt()
        for channel_id in sorted(routes.channel_ids(self._settings, "slack")):
            kind = "unverified" if client is None else await conversation_kind(client, channel_id)
            kinds[channel_id] = kind
            if kind in ("public", "unverified"):
                # operator-actionable diagnostic: kind + opaque ID only.
                # record-only for now — the setup check does not read these
                # back yet (that surface is a separate work unit)
                _log("slack_route_channel_" + kind,
                     channel_id=channel_id, channel_kind=kind)
        self._channel_kinds = kinds
        try:
            write_channel_kinds(self._root, kinds)
        except OSError:
            pass

    def channel_hold(self, channel_id) -> bool:
        """Whether sends to this channel are held as externally shared."""
        return getattr(self, "_channel_kinds", {}).get(channel_id) == "external_shared"

    def authored(self, message) -> bool:
        """True only for a message this bound bot/app posted — the
        authorship gate before any reply or file may bind a part. An
        unbound adapter's empty bot_id never matches."""
        if not self._bound or not isinstance(message, Mapping):
            return False
        identities = (("bot_id", self._bot_id), ("app_id", self._application_id),
                      ("user", self._bot_user_id))
        # A file-share message may expose only its verified bot user; the
        # file's uploader is not proof that this bot shared the message.
        if any(expected and message.get(key) not in (None, expected)
               for key, expected in identities):
            return False
        return any(expected and message.get(key) == expected for key, expected in identities)

    def single_attempt(self):
        """Send-safe snapshot of the bound client — shared by the
        delivery worker and the ephemeral-reply path in actions."""
        return single_attempt(self._client)

    def _owns(self, delivery):
        return routes.owns(self._settings, "slack", delivery)

    async def verify_thread_root(self, thread_ts, channel_id=None):
        """Verify the bound bot's root before certifying a thread."""
        if not self._bound or not isinstance(thread_ts, str) or not _TS.fullmatch(thread_ts):
            return "thread_scope_mismatch"
        sender = self.single_attempt()
        if sender is None:
            return "retry_policy_unknown"
        try:
            history_call = getattr(sender, "conversations_history", None)
            if history_call is not None:
                history = _payload(await history_call(channel=channel_id or self._channel_id,
                    oldest=thread_ts, latest=thread_ts, inclusive=True, limit=1))
            else:
                history = _payload(await sender.conversations_replies(
                    channel=channel_id or self._channel_id, ts=thread_ts, limit=1))
        except asyncio.CancelledError:
            raise
        except Exception:
            return "thread_prefetch_failed"
        roots = history.get("messages")
        if (history.get("ok") is not True or not isinstance(roots, list) or not roots
                or not isinstance(roots[0], Mapping) or roots[0].get("ts") != thread_ts
                or not self.authored(roots[0])):
            return "thread_root_unverified"
        return None

    async def perform(self, spec):
        """One card send, with bounded retries only after definite rejection."""
        if not self._bound:
            return {"result": "not_sent", "error_code": "workspace_unverified"}
        delivery = spec.get("delivery") if isinstance(spec, dict) else None
        if not isinstance(delivery, dict) or not self._owns(delivery):
            return {"result": "not_sent", "error_code": "scope_mismatch"}
        # The granted revoke names a previously delivered post. Deleting
        # needs only that scope/ID, never a current source or text rendering.
        if spec.get("op") == "revoke":
            try:
                validate(spec)
            except ValueError:
                return {"result": "not_sent", "error_code": "bad_render"}
            message_id = delivery.get("message_id")
            if not isinstance(message_id, str) or not _TS.fullmatch(message_id):
                return {"result": "not_sent", "error_code": "no_target"}
            sender = single_attempt(self._client)
            if sender is None:
                return {"result": "not_sent", "error_code": "retry_policy_unknown"}
            try:
                response = await call_native(sender.chat_delete, channel=delivery["channel_id"], ts=message_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return _failed(exc, "revoke", message_id)
            data = _payload(response)
            if data.get("ok") is True or data.get("error") == "message_not_found":
                return {"result": "delivered", "message_id": message_id}
            return {"result": "unknown", "error_code": "bad_slack_response"}
        target_channel = delivery.get("channel_id") or self._settings["channel_id"]
        if isinstance(target_channel, str) and self.channel_hold(target_channel):
            # externally or cross-workspace shared — RISK_ASSESSMENT R3.
            # holds until the share is removed and a re-bind reclassifies.
            # revoke ops pass above: deleting only shrinks the exposure
            return {"result": "not_sent", "error_code": "channel_external_shared"}
        try:
            uids = sorted(mention_ids(spec))[:16]
        except (AttributeError, TypeError):
            uids = []
        names = {u: await self.display_name(u) for u in uids}
        try:
            text, blocks = render(spec, names)
        except ValueError:
            return {"result": "not_sent", "error_code": "bad_render"}
        sender = single_attempt(self._client)
        if sender is None:
            return {"result": "not_sent", "error_code": "retry_policy_unknown"}
        op = spec["op"]
        message_id = delivery.get("message_id")
        channel_id = delivery["channel_id"]
        kwargs = dict(channel=channel_id, text=text, blocks=blocks,
                      parse="none", link_names=False)
        try:
            if op == "update":
                send = sender.chat_update
                kwargs["ts"] = message_id
                if (spec['parts'].get('slack') or {}).get('file_ids'):
                    kwargs['file_ids'] = spec['parts']['slack']['file_ids']
            else:
                send = sender.chat_postMessage
                kwargs.update(unfurl_links=False, unfurl_media=False)
            if spec["parts"].get("thread_notice") is True or spec["parts"].get("source_thread") is True:
                thread_ts = delivery.get("thread_id")
                notice = spec["parts"].get("thread_notice") is True
                if ((notice and (op != "notice" or thread_ts != message_id))
                        or not isinstance(thread_ts, str) or not _TS.fullmatch(thread_ts)):
                    return {"result": "not_sent", "error_code": "thread_scope_mismatch"}
                error = await self.verify_thread_root(thread_ts, channel_id)
                if error:
                    return {"result": "not_sent", "error_code": error}
                if op != "update":
                    kwargs["thread_ts"] = thread_ts
            response = await call_native(send, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return _failed(exc, op, message_id)
        data = _payload(response)
        if data.get("ok") is not True:
            return {"result": "unknown", "error_code": "bad_slack_response"}
        ts = data.get("ts")
        if data.get("channel") != channel_id \
                or not isinstance(ts, str) or not _TS.fullmatch(ts):
            return {"result": "unknown", "error_code": "bad_slack_response"}
        if op == "update" and ts != message_id:
            return {"result": "unknown", "error_code": "message_mismatch"}
        return {"result": "delivered", "message_id": ts}



class DeliveryWorker(SlackFileParts, _BaseWorker):
    """Reuse the durable claim/journal/receipt loop with Slack-only edges."""

    transport = "slack"
    _notify_dirs = staticmethod(notify_dirs)

    def __init__(self, *, sender, settings, root, reg, worker_id, log):
        super().__init__(bot=sender, settings=settings, root=root,
                         reg=reg, worker_id=worker_id, log=log)
        self._sender = sender

    def _validate_spec(self, spec):
        validate(spec)

    def _resumable_result(self, row):
        return (row.get("phase") == "result"
                and row.get("error_code") == "channel_external_shared")

    def _terminal_dead(self, claim):
        outcome = claim.get("outcome") or {}
        return outcome.get("error_code") != "channel_external_shared"

    async def _pre_send(self, claim):
        spec = claim["spec"]
        if spec.get("op") == "revoke":
            return None              # deleting only shrinks the exposure
        delivery = spec.get("delivery") or {}
        channel = delivery.get("channel_id") or self._settings["channel_id"]
        if isinstance(channel, str) and self._sender.channel_hold(channel):
            return {"result": "not_sent", "error_code": "channel_external_shared"}
        return None

    def _scan_specs(self):
        scanned = super()._scan_specs()
        # one journal walk per spec scan, not one per held spec
        self._held_ids = {str(row.get("delivery_id"))
                          for row in journal.all_rows(self._jview.refresh())
                          if self._resumable_result(row) and not row.get("part_id")}
        return scanned

    def _held_before(self, delivery_id) -> bool:
        """Whether this worker plane already classified the render as held."""
        return str(delivery_id) in getattr(self, "_held_ids", set())

    async def _fresh_claim(self, path, spec, now):
        """A channel held at bind time is not even begun while that worker lives.

        The spec stays readable for the next bind; the runner holds its render
        after the first factual pre-HTTP receipt instead of spending resend budget.
        """
        delivery = spec.get("delivery") if isinstance(spec, dict) else None
        channel = (delivery or {}).get("channel_id") or self._settings["channel_id"]
        if isinstance(channel, str) and self._sender.channel_hold(channel) \
                and self._held_before(spec["delivery_id"]):
            return None
        return await super()._fresh_claim(path, spec, now)

    def _retry_gate(self, spec):
        """RETRY_ALLOWED for one send: the current authority, logged
        when it withholds a retry (the receipt preserves the rejection)."""
        current = super()._retry_gate(spec)
        async def allowed():
            if await current():
                return True
            self._log("retry_skipped", delivery_id=spec["delivery_id"])
            return False
        return allowed

    async def _perform(self, claim):
        token = RETRY_ALLOWED.set(self._retry_gate(claim["spec"]))
        try:
            outcome = await self._sender.perform(claim["spec"])
        finally:
            RETRY_ALLOWED.reset(token)
        message_id = outcome.get("message_id")
        if outcome.get("result") == "delivered" and message_id \
                and claim["spec"]["op"] != "revoke":
            try:
                self._reg.put_tokens({
                    token: {**context, "message_id": message_id,
                            "team_id": self._settings["team_id"]}
                    for token, context in token_map(claim["spec"]).items()
                }, durable=True)  # pins durable before the receipt publishes
            except Exception as exc:
                # The card is posted: a local pin failure must not replace
                # that fact (and its message_id) with an unknown result.
                self._log("token_pin_failed", delivery_id=claim["spec"]["delivery_id"],
                          error=type(exc).__name__)
        return outcome

    # -- durable render parts (T9) ----------------------------------------

    def _pin_active_thread(self, claim, ctx, records):
        """Pin patient answers after a delivered reply or a proven card-face thread."""
        spec = claim["spec"]
        message_id = ctx.get("card_message_id")
        root = spec["delivery"].get("thread_id") or message_id
        if (not isinstance(message_id, str) or not _TS.fullmatch(message_id)
                or not isinstance(root, str) or not _TS.fullmatch(root)):
            return
        # Both callers supply card_message_id only after a successful primary
        # result: _deliver_parts after settlement, _resume_parts from the journal.
        # Reuse that proof instead of scanning the whole journal again per card.
        face_thread = (spec.get("kind") == "thread"
                       and (root == message_id or (spec["parts"].get("source_thread") is True
                                                   and reply_card_key(spec.get("card_key"))))
                       and bool((spec["parts"].get("slack") or {}).get("face_posts"))
                       and self._ours(spec["delivery"]))
        proven = replied = False
        for part in spec["parts"].get("manifest") or []:
            face_part = face_thread and part.get("kind") == "thread"
            if part.get("kind") != "body_part" and not face_part:
                continue
            rows = records.get(envelopes.part_attempt_id(
                spec["delivery_id"], part["part_id"]), [])
            if face_part:
                rows = [next((r for r in reversed(rows) if r.get("phase") == "result"), {})]
            if any(row.get("phase") == "result"
                   and row.get("result") == "delivered"
                   and isinstance(row.get("remote_id"), str)
                   and _TS.fullmatch(row["remote_id"])
                   and (row["remote_id"] == root if face_part
                        else row["remote_id"] not in (root, message_id)) for row in rows):
                proven = True
                replied = replied or not face_part
        if not proven:
            return
        # Slack shows a threaded ephemeral only inside an active thread: a card
        # face with no reply under it gets its drug answers in the channel instead
        thread = root if replied or root != message_id else None
        pins = {}
        for token in token_map(spec):
            current = self._reg.token(token)
            if (current and current.get("action") in ("meds", "drugsearch", "summary", "search")
                    and current.get("message_id") == message_id
                    and current.get("team_id") == self._settings["team_id"]
                    and current.get("channel_id") == spec["delivery"].get("channel_id")):
                pins[token] = {key: value for key, value in current.items()
                               if key != "at"}
                pins[token]["verified_thread_id"] = thread
                pins[token]["verified_card_message_id"] = message_id
        if pins:
            self._reg.put_tokens(pins, durable=True)

    async def _drive_parts(self, claim, manifest, ctx, records):
        # Settled replies bypass _perform_part on crash-resume.
        self._pin_active_thread(claim, ctx, records)
        await super()._drive_parts(claim, manifest, ctx, records)

    async def _attempt_part(self, claim, part, ctx):
        token = RETRY_ALLOWED.set(self._retry_gate(claim["spec"]))
        try:
            await super()._attempt_part(claim, part, ctx)
        finally:
            RETRY_ALLOWED.reset(token)
        if part["kind"] in ("thread", "body_part"):
            records = await asyncio.to_thread(self._jview.refresh)
            self._pin_active_thread(claim, ctx, records)

    def _parts_drive_deferred(self, spec: dict, ctx: dict) -> bool:
        delivery = spec.get("delivery") if isinstance(spec, dict) else None
        channel = (delivery or {}).get("channel_id") or self._settings["channel_id"]
        return isinstance(channel, str) and self._sender.channel_hold(channel)

    def _part_result_deferred(self, row: dict) -> bool:
        return row.get("error_code") == "channel_external_shared"

    def _part_result_resumable(self, spec: dict, part: dict, row: dict) -> bool:
        """A pre-HTTP external-share refusal may retry after a safe re-bind."""
        if row.get("error_code") != "channel_external_shared":
            return False
        delivery = spec.get("delivery") if isinstance(spec, dict) else None
        channel = (delivery or {}).get("channel_id") or self._settings["channel_id"]
        return not (isinstance(channel, str) and self._sender.channel_hold(channel))

    async def _perform_part(self, claim: dict, part: dict,
                            ctx: dict) -> dict:
        """Use the sealed source root or the delivered card's own root for dependent parts."""
        spec = claim["spec"]
        delivery = spec.get("delivery") if isinstance(spec, dict) else None
        channel = (delivery or {}).get("channel_id") or self._settings["channel_id"]
        if isinstance(channel, str) and self._sender.channel_hold(channel):
            return {"result": "not_sent", "error_code": "channel_external_shared"}
        if part["kind"] == "thread":
            mid = spec["delivery"].get("thread_id") or ctx.get("card_message_id")
            if not mid:
                return {"result": "not_sent",
                        "error_code": "thread_root_missing"}
            error = await self._sender.verify_thread_root(mid, (spec["delivery"].get("channel_id") or self._settings["channel_id"]))
            if error:
                return {"result": "not_sent", "error_code": error}
            return {"result": "delivered", "remote_id": mid}
        if part["kind"] == "body_part":
            i = int(part["part_id"].rsplit(":", 1)[1]) - 1
            chunks = spec["parts"].get("thread_body_parts") or []
            text = chunks[i] if 0 <= i < len(chunks) else None
            if text is None:
                return {"result": "not_sent",
                        "error_code": "body_part_missing"}
            return await self._body_part(spec, text, ctx, part)
        if part["kind"] == "attachment_part":
            return await self._attachment_part(spec, part, ctx)
        if part["kind"] == "file_group":
            return await self._file_group(spec, part, ctx)
        return {"result": "not_sent", "error_code": "unsupported_part"}

    async def _body_part(self, spec: dict, text: str, ctx: dict,
                         part: dict | None = None) -> dict:
        """Post one sealed chunk inside the card's thread. The send only
        ever targets thread_ts=the bound root ts — a body part can never
        fall back to a top-level channel message."""
        thread_ts = ctx.get("thread_id")
        if not thread_ts:
            return {"result": "not_sent",
                    "error_code": "thread_root_missing"}
        # Block Kit for a header/body-split chunk; the plain ``text`` stays
        # the fallback and the remote-match/verify identity either way
        blocks = thread_part_blocks(spec, part, text) if part else None
        # Slack parses explicit mentions even without automatic name linking.
        # Use the same escaped wire text for both sends and remote verification.
        # mrkdwn=False: user-authored *bold*/_x_/~y~ stay literal text.
        text = escape_mrkdwn(text)
        if part and part.get("edit_only") is True:
            return await self._edit_only_prior(spec, part, text, ctx, blocks=blocks)
        scoped = post_scoped(spec)
        if scoped and part and part.get("prior_remote_id"):
            mid = await self._remote_match(thread_ts, text, ctx, prior=part["prior_remote_id"],
                                                  channel_id=(spec["delivery"].get("channel_id") or self._settings["channel_id"]))
            if mid is not None:
                return {"result": "delivered", "remote_id": mid}
            return await self._edit_only_prior(spec, part, text, ctx, blocks=blocks)
        if scoped and (spec["op"] == "update" or spec["delivery"].get("thread_id")) and ctx.get("history") is None:
            # Identical sibling posts are not evidence for this source post.
            ctx["history"] = await self._replies(thread_ts, (spec["delivery"].get("channel_id") or self._settings["channel_id"]))
        if not scoped and (spec["op"] == "update" or spec["delivery"].get("thread_id")):
            # writing into an existing thread — an identical reply
            # authored by this bot binds the part to its real ts
            # instead of posting a duplicate (remote-verified)
            mid = await self._remote_match(thread_ts, text, ctx,
                                                  channel_id=(spec["delivery"].get("channel_id") or self._settings["channel_id"]))
            if mid is not None:
                return {"result": "delivered", "remote_id": mid}
            # the chunk's text changed since it was first posted (the
            # extraction arrived, a reply joined): rewrite that reply so
            # the thread keeps one post per chunk
            edited = await self._rewrite_prior(
                thread_ts, (part or {}).get("prior_remote_id"), text, ctx, blocks=blocks,
                channel_id=(spec["delivery"].get("channel_id") or self._settings["channel_id"]))
            if edited is not None:
                return edited
        if len(text.encode("utf-8")) > BODY_WIRE_MAX:
            return {"result": "not_sent", "error_code": "body_part_wire_too_long"}
        sender = self._sender.single_attempt()
        if sender is None:
            return {"result": "not_sent",
                    "error_code": "retry_policy_unknown"}
        try:
            response = await self._blocks_call(
                sender.chat_postMessage, blocks, _metric_method="post",
                channel=(spec["delivery"].get("channel_id") or self._settings["channel_id"]),
                thread_ts=thread_ts, text=text, link_names=False,
                mrkdwn=False, unfurl_links=False, unfurl_media=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return _failed(exc, "body_part", thread_ts)
        data = _payload(response)
        ts = data.get("ts")
        if data.get("ok") is not True \
                or data.get("channel") != (spec["delivery"].get("channel_id") or self._settings["channel_id"]) \
                or not isinstance(ts, str) or not _TS.fullmatch(ts):
            return {"result": "unknown",
                    "error_code": "bad_slack_response"}
        return {"result": "delivered", "remote_id": ts}

    async def _blocks_call(self, fn, blocks, *, _metric_method="unknown", **kwargs):
        """One Slack write carrying ``blocks`` beside the plain text.
        A confirmed ``invalid_blocks`` rejection can resend the same text
        without blocks only while the original send authority remains valid."""
        async def observed_call(selected_blocks, variant):
            async def observed_native(**native_kwargs):
                try:
                    response = await fn(**native_kwargs)
                except Exception as exc:
                    self._observe_length_rejection(exc, kwargs, selected_blocks, _metric_method, variant, failed=True)
                    raise
                self._observe_length_rejection(response, kwargs, selected_blocks, _metric_method, variant)
                return response

            return await call_native(observed_native, **({"blocks": selected_blocks} if selected_blocks else {}),
                                     **kwargs)

        if not blocks:
            return await observed_call(None, "plain")
        try:
            return await observed_call(blocks, "blocks")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            response = getattr(exc, "response", None)
            data, status = _payload(response), getattr(response, "status_code", None)
            if (data.get("error") != "invalid_blocks" or data.get("ok") is not False
                    or type(status) is not int or not (status == 200 or 400 <= status < 500)):
                raise
            try:
                allowed = RETRY_ALLOWED.get()
                permitted = allowed is not None and await allowed() is True
            except asyncio.CancelledError:
                raise
            except Exception:
                permitted = False
            if not permitted:
                raise
            self._log("blocks_rejected", reason="slack_container_unsupported")
            return await observed_call(None, "fallback")

    def _observe_length_rejection(self, result, kwargs, blocks, method, variant, *, failed=False):
        try:
            response = getattr(result, "response", None) if failed else result
            status, data = getattr(response, "status_code", None), _payload(response)
            if (data.get("ok") is False and data.get("error") == "msg_too_long"
                    and type(status) is int and (status == 200 or 400 <= status < 500)):
                self._log("slack_msg_too_long", **_rejection_metrics(kwargs, blocks, method, variant))
        except Exception:
            pass  # Diagnostics must never change the delivery outcome.

    async def _edit_only_prior(self, spec, part, text, ctx, *, attachment=False, blocks=None):
        """Edit one exact owned reply; no text dedupe, upload or fresh-post fallback."""
        missing_is_settled = not post_scoped(spec)
        thread_ts, prior = ctx.get("thread_id"), part.get("prior_remote_id")
        if (spec.get("op") != "update" or not isinstance(thread_ts, str) or thread_ts != spec["delivery"].get("thread_id")
                or not self._sender._owns(spec["delivery"])
                or not isinstance(prior, str) or prior in ctx["consumed"]):
            self._log("edit_preflight_held", reason="edit_scope_unverified")
            return {"result": "unknown", "error_code": "edit_target_unverified",
                    "preflight_reason": "edit_scope_unverified"}
        if ctx.get("history") is None:
            try:
                ctx["history"] = await self._replies(thread_ts, (spec["delivery"].get("channel_id") or self._settings["channel_id"]))
            except (asyncio.CancelledError, SendNotAdmitted):
                raise
            except Exception:
                self._log("edit_preflight_held", reason="edit_history_unverified")
                return {"result": "unknown", "error_code": "edit_history_unverified",
                        "preflight_reason": "edit_history_unverified"}
        targets = []
        reason = "edit_reference_missing"
        sender = self._sender.single_attempt()
        file_info_checked, file_info = False, None
        info_problem = "edit_file_info_unverified"
        for message in ctx["history"]:
            if message.get("ts") == thread_ts:
                continue
            files = [file for file in message.get("files") or []
                     if isinstance(file, dict) and file.get("id") == prior] if attachment else []
            if (attachment and not files) or (not attachment and message.get("ts") != prior):
                continue
            if message.get("thread_ts", thread_ts) != thread_ts:
                reason = "edit_thread_mismatch"
                continue
            if not self._sender.authored(message):
                reason = "edit_author_unverified"
                continue
            if attachment:
                for file in files:
                    problem = _file_problem(file, part)
                    if problem and file.get("sha256") not in (None, part.get("sha256")):
                        reason = "edit_file_hash_mismatch"
                        continue
                    if problem and callable(getattr(sender, "files_info", None)):
                        if not file_info_checked:
                            file_info_checked = True
                            try:
                                data = _payload(await sender.files_info(file=prior, limit=1))
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                data = _payload(getattr(exc, "response", None))
                            if data.get("error") in ("missing_scope", "no_permission", "access_denied"):
                                info_problem = "edit_file_info_permission"
                            candidate = data.get("file")
                            if (data.get("ok") is True and isinstance(candidate, Mapping)
                                    and candidate.get("id") == prior):
                                file_info = candidate
                        refreshed = _file_problem(file_info, part) if file_info is not None else info_problem
                        if refreshed is None:
                            self._log("edit_file_metadata_refreshed", reason=problem)
                        problem = refreshed
                    if problem is None:
                        targets.append(message)
                        break
                    reason = problem
            else:
                targets.append(message)
        if len(targets) != 1 or sender is None:
            self._log("edit_preflight_held", reason=("edit_native_client_unverified" if sender is None
                      else "edit_target_ambiguous" if len(targets) > 1 else reason), rows=len(targets))
            return {"result": "unknown", "error_code": "edit_target_unverified",
                    "preflight_reason": ("edit_native_client_unverified" if sender is None
                                         else "edit_target_ambiguous" if len(targets) > 1 else reason)}
        target = targets[0]
        ts = target.get("ts")
        if not isinstance(ts, str) or not _TS.fullmatch(ts):
            self._log("edit_preflight_held", reason="edit_timestamp_unverified")
            return {"result": "unknown", "error_code": "edit_target_unverified",
                    "preflight_reason": "edit_timestamp_unverified"}
        if len(text.encode("utf-8")) > BODY_WIRE_MAX:
            return {"result": "not_sent", "error_code": "body_part_wire_too_long"}
        try:
            response = await self._blocks_call(
                sender.chat_update, blocks, _metric_method="update", channel=(spec["delivery"].get("channel_id") or self._settings["channel_id"]),
                ts=ts, text=text, parse="none", link_names=False, mrkdwn=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if (getattr(getattr(exc, "response", None), "status_code", None) in (404, 410)
                    or _payload(getattr(exc, "response", None)).get("error") == "message_not_found"):
                return ({"result": "delivered", "remote_id": prior} if missing_is_settled else
                        {"result": "unknown", "error_code": "edit_target_unverified",
                         "preflight_reason": "edit_target_missing"})
            return _failed(exc, "body_part", thread_ts)
        data = _payload(response)
        if data.get("ok") is False and data.get("error") == "message_not_found":
            return ({"result": "delivered", "remote_id": prior} if missing_is_settled else
                    {"result": "unknown", "error_code": "edit_target_unverified",
                     "preflight_reason": "edit_target_missing"})
        if (data.get("ok") is not True or data.get("ts") != ts
                or data.get("channel") not in (None, (spec["delivery"].get("channel_id") or self._settings["channel_id"]))):
            return {"result": "unknown", "error_code": "bad_slack_response"}
        ctx["consumed"].add(prior)
        outcome = {"result": "delivered", "remote_id": prior}
        if attachment:
            outcome["attachment_origin"] = "edit"
        return outcome

    async def _rewrite_prior(self, thread_ts: str, prior, text: str,
                             ctx: dict, blocks=None, channel_id=None):
        """chat.update this bot's earlier reply of the same chunk and
        return the delivered outcome, or None so the caller posts fresh
        exactly as before (no prior, target gone, foreign or already
        bound, or a rejection in the explicit repost whitelist). Only a reply
        provably authored by this bot/app in this thread is rewritten.
        The single-attempt sender guards the update; a crash after it
        is re-bound by ``_remote_match``. Any other
        failure is unknown and is never followed by a second post."""
        if not isinstance(prior, str) or not _TS.fullmatch(prior) \
                or prior == thread_ts or prior in ctx["consumed"]:
            return None
        if ctx.get("history") is None:
            ctx["history"] = await self._replies(thread_ts, channel_id)
        target = next((m for m in ctx["history"]
                       if m.get("ts") == prior), None)
        if target is None:
            return None
        if target.get("thread_ts", thread_ts) != thread_ts:
            raise RuntimeError("reply_history_unverified")
        sender = self._sender.single_attempt()
        if not self._sender.authored(target) or sender is None:
            return None
        if len(text.encode("utf-8")) > BODY_WIRE_MAX:
            return {"result": "not_sent", "error_code": "body_part_wire_too_long"}
        try:
            response = await self._blocks_call(
                sender.chat_update, blocks, _metric_method="update",
                channel=channel_id, ts=prior, text=text,
                parse="none", link_names=False, mrkdwn=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            out = _failed(exc, "body_part", thread_ts)
            # only a target that can no longer be edited is re-posted;
            # a rate limit or any other rejection stays not_sent for the
            # next render — posting afresh would leave a duplicate reply
            if out["result"] == "not_sent" \
                    and out["error_code"] in _REPOST_ON_UPDATE:
                return None
            return out
        data = _payload(response)
        if data.get("ok") is not True or data.get("ts") != prior:
            return {"result": "unknown", "error_code": "bad_slack_response"}
        ctx["consumed"].add(prior)
        return {"result": "delivered", "remote_id": prior}


    async def _remote_match(self, thread_ts: str, text: str, ctx: dict, *, prior=None, channel_id=None):
        """Bounded replies scan — a content match binds the part to the
        real reply ts (remote-verified delivery); a miss means send.
        Only replies provably authored by this bot/app may bind: a
        foreign message with identical text is unrelated and can never
        impersonate a part. Each ts binds at most once, so identical
        chunks dedupe one-for-one instead of collapsing."""
        if ctx.get("history") is None:
            ctx["history"] = await self._replies(thread_ts, channel_id)
        candidates = []
        for m in ctx["history"]:
            mid = m.get("ts")
            if not isinstance(mid, str) or mid == thread_ts \
                    or mid in ctx["consumed"] \
                    or m.get("thread_ts", thread_ts) != thread_ts \
                    or (prior is not None and mid != prior):
                continue
            if not self._sender.authored(m):
                continue                # not ours — never binds a part
            if m.get("text") == text:
                ctx["consumed"].add(mid)
                return mid
            if isinstance(m.get("text"), str):
                candidates.append(m)
        pattern = slack_emoji_pattern(text) if candidates else None
        if pattern is not None:
            for m in candidates:
                if pattern.fullmatch(m["text"]):
                    ctx["consumed"].add(m["ts"])
                    return m["ts"]
        return None

    async def _replies(self, thread_ts: str, channel_id: str):
        """Bounded complete conversations.replies history through the send-safe client.

        Unverified or incomplete history must not authorize a fresh post: the
        journaled part stays unknown instead of duplicating a reply."""
        sender = self._sender.single_attempt()
        if sender is None:
            raise RuntimeError("reply_history_unverified")
        deadline = time.monotonic() + _REPLIES_DEADLINE_S
        cursor, messages, seen = None, [], set()
        for _page in range(_REPLIES_MAX_PAGES):
            if time.monotonic() >= deadline:
                raise RuntimeError("reply_history_incomplete")
            request = {"channel": channel_id, "ts": thread_ts, "limit": 200}
            if cursor:
                request["cursor"] = cursor
            data = _payload(await sender.conversations_replies(**request))
            if time.monotonic() >= deadline:
                raise RuntimeError("reply_history_incomplete")
            msgs = data.get("messages")
            if data.get("ok") is not True or not isinstance(msgs, list) \
                    or not all(isinstance(m, dict) for m in msgs):
                raise RuntimeError("reply_history_unverified")
            metadata = data.get("response_metadata", {})
            if not isinstance(metadata, dict):
                raise RuntimeError("reply_history_unverified")
            next_cursor = metadata.get("next_cursor")
            if next_cursor is not None and not isinstance(next_cursor, str):
                raise RuntimeError("reply_history_unverified")
            if data.get("has_more") and not next_cursor:
                raise RuntimeError("reply_history_incomplete")
            stamps = [message.get("ts") for message in msgs if isinstance(message.get("ts"), str)]
            if len(stamps) != len(set(stamps)) or any(stamp in seen for stamp in stamps):
                raise RuntimeError("reply_history_incomplete")
            seen.update(stamps)
            messages.extend(msgs)
            if not next_cursor:
                return messages
            if next_cursor == cursor:
                raise RuntimeError("reply_history_incomplete")
            cursor = next_cursor
        raise RuntimeError("reply_history_incomplete")

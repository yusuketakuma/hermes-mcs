"""Slack 配信 worker の添付 part（アップロード・file group・既存ファイル照合）を担う mixin。

``DeliveryWorker`` が継承する。封印済みファイルの同一性確認と、二重アップロードを
起こさない結果分類を本体の本文 part と同じ規則で行う。
"""
from __future__ import annotations

import asyncio

from adapters.common.paths import read_verified_attachment
from adapters.common.spec import post_scoped
from adapters.common.worker import SendNotAdmitted

from .presentation import escape_mrkdwn
from .wire import _failed, _payload, call_native


def _upload_file_id(data) -> str | None:
    """The uploaded file's remote identity — ok:true only proves the
    call returned, not that our file landed with a verifiable id."""
    for key in ("files", "file"):
        v = data.get(key)
        if isinstance(v, list):
            v = v[0] if v else None
        if isinstance(v, dict):
            fid = v.get("id")
            if isinstance(fid, str) and fid:
                return fid
    fid = data.get("id")
    return fid if isinstance(fid, str) and fid else None


def _slack_reencodes(file) -> bool:
    """Hosted media is re-encoded by Slack on ingest, so the stored object's
    byte count can never equal the sealed upload size. Identity still rests
    on the exact file id, owner and immutable hosted flags the caller checks."""
    mime = file.get("mimetype")
    return isinstance(mime, str) and mime.startswith(("image/", "video/", "audio/"))


def _file_problem(file, part):
    if file.get("name") != part.get("name"):
        return "edit_file_name_mismatch"
    size = file.get("size")
    if type(size) is not int or (size != part.get("bytes") and not _slack_reencodes(file)):
        return "edit_file_size_mismatch"
    if file.get("sha256") == part.get("sha256"):
        return None
    if file.get("sha256") is not None:
        return "edit_file_hash_mismatch"
    if file.get("mode") != "hosted":
        return "edit_file_mode_unverified"
    if file.get("is_external") is not False:
        return "edit_file_external_unverified"
    if file.get("editable") is not False:
        return "edit_file_editability_unverified"
    return None


class SlackFileParts:
    """Attachment, file-group and remote file-identity edges of the Slack worker."""

    async def _attachment_part(self, spec: dict, part: dict,
                               ctx: dict) -> dict:
        """Upload one sealed file inside the card's thread. The upload
        only ever targets thread_ts=the bound root ts on the bound
        workspace client — no top-level fallback, no second bot. When
        the SDK lacks the upload edge the part stays explicitly
        not_sent(sdk_capability_missing): visible incompleteness,
        never a faked completion."""
        if part.get("edit_only") is True:
            group_fid = (spec["parts"].get("slack") or {}).get("file_group") \
                and isinstance(part.get("prior_remote_id"), str) and part.get("unavailable") is not True
            if group_fid:
                # receipt-bound private FID — verify it still exists and
                # matches the sealed identity before the group attaches it.
                return await self._verify_private_fid(spec, part, ctx)
            return await self._edit_only_prior(spec, part, escape_mrkdwn(part["caption"]), ctx,
                                               attachment=not part.get("unavailable"))
        scoped = post_scoped(spec)
        if part.get("unavailable"):
            # no file to send — its caption ("📎 name — 取得失敗") is the
            # visible line, posted and deduped like a body chunk
            if not part.get("caption"):
                return {"result": "not_sent",
                        "error_code": "attachment_unavailable"}
            if part.get("prior_remote_id"):
                if part.get("prior_kind") == "file":
                    # the bound prior is an uploaded file id — already
                    # remote, and the unavailable caption has no editable
                    # message target; never a second caption post
                    return {"result": "delivered",
                            "remote_id": str(part["prior_remote_id"])}
                if scoped:
                    return await self._body_part(spec, part["caption"], ctx, part)
                # already posted — never a second caption post
                return {"result": "delivered",
                        "remote_id": str(part["prior_remote_id"])}
            return await self._body_part(spec, part["caption"], ctx, part)
        thread_ts = ctx.get("thread_id")
        group_mode = bool((spec["parts"].get("slack") or {}).get("file_group"))
        if not thread_ts and not group_mode:
            return {"result": "not_sent",
                    "error_code": "thread_root_missing"}
        sender = self._sender.single_attempt()
        if sender is None:
            return {"result": "not_sent",
                    "error_code": "retry_policy_unknown"}
        upload = getattr(sender, "files_upload_v2", None)
        if upload is None:
            return {"result": "not_sent",
                    "error_code": "sdk_capability_missing"}
        if (not group_mode and scoped and not part.get("prior_remote_id")
                and (spec["op"] == "update" or spec["delivery"].get("thread_id"))
                and ctx.get("history") is None):
            # File identity alone cannot bind a different source post.
            ctx["history"] = await self._replies(thread_ts, (spec["delivery"].get("channel_id") or self._settings["channel_id"]))
        if group_mode and part.get("prior_remote_id"):
            return await self._verify_private_fid(spec, part, ctx)
        if thread_ts and ((not scoped and (spec["op"] == "update" or spec["delivery"].get("thread_id"))) \
                or (scoped and part.get("prior_remote_id"))):
            # an identical file already remote in this thread binds the
            # part to its real file id (remote-verified) — post-seal
            # corruption locally cannot fake a match either way
            rid = await self._file_remote_match(thread_ts, part, ctx, prior_only=scoped,
                                                    channel_id=(spec["delivery"].get("channel_id") or self._settings["channel_id"]))
            if rid is not None:
                return {"result": "delivered", "remote_id": rid,
                        "attachment_origin": "remote_match"}
        if part.get("prior_remote_id"):
            # A failed identity check must not re-upload a previously sent file.
            return {"result": "unknown", "error_code": "file_target_unverified"}
        blob = await asyncio.to_thread(
            read_verified_attachment, part.get("path"), part, self._root)
        if blob is None:
            return {"result": "not_sent",
                    "error_code": "attachment_mismatch"}
        name = part.get("name") or "file"
        extra = {}
        if part.get("caption"):
            # the file's visible line: 📎 name — patient/post
            extra["initial_comment"] = escape_mrkdwn(part["caption"])
        try:
            if (spec["parts"].get("slack") or {}).get("file_group"):
                # private stage: upload binds no channel/thread — the group
                # update below attaches the FID to the card itself.
                response = await call_native(
                    upload, retry=False, file=blob, filename=name, title=name)
            else:
                response = await call_native(
                    upload, retry=False,
                    channel=(spec["delivery"].get("channel_id") or self._settings["channel_id"]),
                    thread_ts=thread_ts, file=blob,
                    filename=name, title=name, **extra)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # files_upload_v2 is composite: its completion may reject after
            # creating a private FID. Never authorize a second upload —
            # unless the very first request was refused before HTTP.
            failed = _failed(exc, "attachment_part", thread_ts)
            if not isinstance(exc, SendNotAdmitted) or getattr(sender, "_mcs_wired", False):
                failed["result"] = "unknown"
            return failed
        data = _payload(response)
        fid = _upload_file_id(data)
        if data.get("ok") is not True or not fid:
            return {"result": "unknown",
                    "error_code": "bad_slack_response"}
        return {"result": "delivered", "remote_id": fid,
                "attachment_origin": "upload"}

    async def _verify_private_fid(self, spec: dict, part: dict, ctx: dict) -> dict:
        """files.info-proof that a privately uploaded FID is still ours and
        still the sealed file. Anything unverifiable stays unknown — a
        reused part is never re-uploaded or blindly trusted."""
        prior = str(part["prior_remote_id"])
        if (not self._sender._owns(spec.get("delivery", {}))
                or part not in spec.get("parts", {}).get("manifest", [])):
            self._log("edit_preflight_held", reason="edit_scope_unverified")
            return {"result": "unknown", "error_code": "file_target_unverified"}
        sender = self._sender.single_attempt()
        info = getattr(sender, "files_info", None) if sender is not None else None
        if info is None:
            self._log("edit_preflight_held", reason="edit_native_client_unverified")
            return {"result": "unknown", "error_code": "sdk_capability_missing"}
        try:
            data = _payload(await call_native(info, file=prior, limit=1))
        except (asyncio.CancelledError, SendNotAdmitted):
            raise
        except Exception:
            self._log("edit_preflight_held", reason="file_info_unverified")
            return {"result": "unknown", "error_code": "edit_target_unverified"}
        file_obj = data.get("file") if isinstance(data, dict) else None
        if data.get("ok") is not True or not isinstance(file_obj, dict):
            self._log("edit_preflight_held", reason="file_info_unverified")
            return {"result": "unknown", "error_code": "edit_target_unverified"}
        reason = ("edit_reference_missing" if file_obj.get("id") != prior
                  else "edit_author_unverified" if part.get("operator_verified") is not True and (
                      not self._sender._bot_user_id or file_obj.get("user") != self._sender._bot_user_id)
                  else _file_problem(file_obj, part))
        if reason:
            self._log("edit_preflight_held", reason=reason)
            return {"result": "unknown", "error_code": "edit_file_unverified"}
        return {"result": "delivered", "remote_id": prior,
                "attachment_origin": "edit"}

    async def _file_group(self, spec: dict, part: dict, ctx: dict) -> dict:
        """One chat.update(file_ids) attaching every staged FID to the card.

        The group receipt means the card now lists those files; a stage's own
        receipt only means the private upload succeeded — the two are never
        conflated. A missing response leaves this part unknown, never resent."""
        update = getattr(self._sender.single_attempt(), "chat_update", None)
        if update is None:
            return {"result": "not_sent", "error_code": "sdk_capability_missing"}
        ts = ctx.get("card_message_id") or spec["delivery"].get("message_id")
        if not isinstance(ts, str) or not ts:
            return {"result": "not_sent", "error_code": "card_target_missing"}
        manifest = spec["parts"]["manifest"]
        stages = [p for p in manifest if p.get("kind") == "attachment_part"
                  and p.get("unavailable") is not True]
        if not stages or stages[-1].get("part_id") == "file_group":
            return {"result": "not_sent", "error_code": "file_group_missing"}
        remotes = ctx.get("part_remotes") or {}
        fids = []
        for stage in stages:
            fid = remotes.get(stage["part_id"])
            if not isinstance(fid, str) or not fid:
                return {"result": "not_sent", "error_code": "stage_receipt_missing"}
            fids.append(fid)
        if len(set(fids)) != len(fids):
            return {"result": "not_sent", "error_code": "file_group_duplicate"}
        try:
            response = await call_native(update, channel=(spec["delivery"].get("channel_id") or self._settings["channel_id"]),
                                         ts=ts, file_ids=fids)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return _failed(exc, "file_group", ts)
        data = _payload(response)
        if (data.get("ok") is not True or data.get("ts") != ts
                or data.get("channel") != (spec["delivery"].get("channel_id") or self._settings["channel_id"])):
            return {"result": "unknown", "error_code": "bad_slack_response"}
        return {"result": "delivered", "remote_id": ts}

    async def _file_remote_match(self, thread_ts: str, part: dict,
                                 ctx: dict, *, prior_only=False, channel_id=None):
        """Find an owned file by name and integer size, matching the sealed size when supplied.

        The sealed hash must match the remote hash, unless the remote hash is absent
        and the exact prior file is hosted, nonexternal, and noneditable. Each file
        ID binds at most once; other users' files cannot satisfy a part.
        """
        if ctx.get("history") is None:
            ctx["history"] = await self._replies(thread_ts, channel_id)
        name = part.get("name") or "file"
        want_sha = part.get("sha256")
        for m in ctx["history"]:
            mid = m.get("ts")
            if (not isinstance(mid, str) or mid == thread_ts
                    or m.get("thread_ts", thread_ts) != thread_ts):
                continue
            if not self._sender.authored(m):
                continue                # not ours — never binds a part
            for f in m.get("files") or []:
                if not isinstance(f, dict):
                    continue
                fid = f.get("id")
                if not isinstance(fid, str) or not fid \
                        or fid in ctx["consumed"]:
                    continue
                if prior_only and fid != part.get("prior_remote_id"):
                    continue
                if f.get("name") != name:
                    continue
                if type(f.get("size")) is not int or (part.get("bytes") is not None
                        and f.get("size") != part["bytes"]):
                    continue
                rsha = f.get("sha256")
                # Without a remote hash, bind only this bot's exact prior
                # hosted, immutable file with the matching name and size.
                proven_prior = (rsha is None and fid == part.get("prior_remote_id")
                                and f.get("mode") == "hosted"
                                and f.get("is_external") is False
                                and f.get("editable") is False)
                if not want_sha or (rsha != want_sha and not proven_prior):
                    continue
                ctx["consumed"].add(fid)
                return fid
        return None

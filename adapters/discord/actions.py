"""Interaction dispatch — the single ``on_interaction`` listener.

Every MCS component answers through this listener; view/modal objects
carry no business logic (plan §5). Custom-ID namespaces:

- ``mcs:a:<token32>``  card action button (toggle/view/nav/modal-open)
- ``mcs:menu``         card 他の操作 select — the chosen value is the
  token, dispatched exactly like an ``mcs:a:<token>`` click
- ``mcs:m:<modal_id>`` modal submission (opaque id -> pending_modals)
- ``mcs:c:<confirm_id>[:cancel]`` preview confirmation

First-response rules (§6.3): modal-opening clicks answer with
``send_modal`` — never a defer first; other component clicks take a
type-6 defer; modal submits are their own interaction and may defer.
All filesystem I/O runs off the event loop through actual-lifetime-owned native workers.
"""
from __future__ import annotations

import asyncio
import functools
import time
from typing import Any

from adapters.common import projects
from adapters.common.spec import MAX_BUTTONS, MAX_TASK_BUTTONS
from adapters.common import commands, confirm, envelopes, paths, registry, forms, routes, text
from .cards import ACTION_PREFIX, MENU_ID, _button_items, no_pings, thread_drug_view
from . import views

MODAL_PREFIX = "mcs:m:"
CONFIRM_PREFIX = "mcs:c:"

RESULT_POLL_S = 0.5
RESULT_WAIT_S = 20.0          # interactive ops budget (plan §7: p95<=6s)
MODAL_OPEN_WAIT_S = 1.5       # send_modal initial-response ceiling ~3s
HUMAN_WAIT_S = 25.0           # human command drains can queue behind tick


def _task_view(items: list):
    """Classic component view carrying each task's transition buttons —
    every token was minted by the runner inside the tasks result, so
    dispatch is identical to a card button."""
    import discord

    view = discord.ui.View(timeout=None)
    count = 0
    for t in items:
        for to, tr in (t.get("transitions") or {}).items():
            if count >= MAX_TASK_BUTTONS:
                return view
            style = (discord.ButtonStyle.success if to == "done"
                     else discord.ButtonStyle.primary)
            view.add_item(discord.ui.Button(
                style=style,
                label=f"{tr['label']} #{t['request_id']}",
                custom_id=f"{ACTION_PREFIX}{tr['token']}"))
            count += 1
    return view if count else None


def _answer_view(tasks, result: dict, index: int):
    """Task controls or first-chunk private medication navigation."""
    if tasks:
        return _task_view(tasks)
    if index == 0 and result.get("navigation"):
        return thread_drug_view({"parts": {"action_rows": [result["navigation"]]}}, private=True)
    return None


def context_layout(result: dict, allowed):
    """A private patient-context answer as one Components V2 card
    (views.context_texts), or None to keep the text answer."""
    texts = views.context_texts(result, allowed)
    if texts is None:
        return None
    import discord

    def separator():
        return discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small)

    children = []
    for content in texts:
        if children:
            children.append(separator())
        children.append(discord.ui.TextDisplay(content))
    buttons, _ = _button_items({"parts": {"action_rows": [views.navigation(result)]}},
                               views.NAVIGATION)
    if buttons:
        children.append(separator())
    for i in range(0, len(buttons), MAX_BUTTONS):
        row = discord.ui.ActionRow()
        for button in buttons[i:i + MAX_BUTTONS]:
            row.add_item(button)
        children.append(row)
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(*children))
    # dispatch runs through the bot-wide on_interaction listener (cards.message_payload)
    view.stop()
    return view


def _authorizing_channel(interaction) -> tuple[str, str | None]:
    """(scope channel_id, thread_id). A click arriving from inside a
    card's companion thread reports the thread's id — the thread
    inherits its parent channel's authorization and the card is bound
    to the parent, so the parent is the scope; the thread id is kept
    for the audit trail."""
    parent_id = getattr(getattr(interaction, "channel", None),
                        "parent_id", None)
    if parent_id is not None:
        return str(parent_id), str(interaction.channel_id)
    return str(interaction.channel_id), None


def _origin(interaction, profile: str | None) -> dict:
    """Native origin from the interaction object — never from a payload
    the user could have written. A click inside a card's companion
    thread is normalized to the parent channel the card is bound to."""
    channel_id, thread_id = _authorizing_channel(interaction)
    origin = {"application_id": str(interaction.application_id),
              "channel_id": channel_id,
              "message_id": str(interaction.message.id)
              if getattr(interaction, "message", None) is not None
              else ""}
    if thread_id is not None:
        origin["thread_id"] = thread_id
    if getattr(interaction, "guild_id", None):
        origin["guild_id"] = str(interaction.guild_id)
    if profile:
        origin["profile"] = profile
    return origin


def _actor(interaction) -> str:
    return f"discord:{interaction.user.id}"


def _role_ids(interaction) -> set[str]:
    """Guild role ids of the clicking member (empty outside a guild).
    discord.py lists the @everyone role (id == guild id) first — it is
    never a grant, so a misconfigured guild id cannot allow everyone.
    Roles come from the member cache; a member whose roles are not
    cached has none here and fails closed (user allowlist only)."""
    everyone = str(getattr(interaction, "guild_id", None))
    return {str(getattr(r, "id", r))
            for r in getattr(interaction.user, "roles", None) or []} \
        - {everyone}


def _display_name(interaction) -> str:
    user = interaction.user
    name = getattr(user, "display_name", None) or getattr(user, "name", "")
    return name.strip() if isinstance(name, str) else ""


def _same_origin(pinned: dict, current: dict,
                 strict_message: bool = False) -> bool:
    """Re-auth at every stage: the interaction must still come from the
    same application/channel/guild as the click that started the flow —
    and for a modal submit, the same card message."""
    keys = ["application_id", "channel_id", "guild_id", "profile"]
    if strict_message:
        keys.append("message_id")
    return all((pinned.get(k) or None) == (current.get(k) or None) for k in keys)


class Actions:
    async def _publish_taken_confirm(self, confirm_id, payload):
        await commands.publish_taken_confirm(self._reg, self._offload, self._dirs["cmd_int"],
                                             confirm_id, payload)

    async def _offload(self, handler, *args, **kwargs):
        return await commands.run_native(
            handler, *args, admission=self._native_admission, **kwargs)

    def __init__(self, *, bot: Any, settings: dict, root: str,
                 reg: registry.Registry, log, native_admission=None) -> None:
        self._native_admission = native_admission
        self._bot = bot
        self._settings = settings
        self._root = root
        self._dirs = paths.notify_dirs(root)
        self._reg = reg
        self._log = log

    # -- authorization --------------------------------------------------

    def _authorized(self, interaction,
                    project_ids: list | None = None) -> str | None:
        """MCS authorization — deliberately NOT the adapter's
        _component_check_auth (that ORs global allow-all / pairing and
        can't guarantee MCS's own restriction)."""
        s = self._settings
        users = s.get("allowed_user_ids") or set()
        chats = {str(c) for c in s.get("allowed_chat_ids") or set()}
        uid = str(interaction.user.id)
        cid, _ = _authorizing_channel(interaction)
        if uid not in {str(u) for u in users} \
                and not self._allowed_roles(_role_ids(interaction)):
            return "user_not_allowed"
        if not chats or (cid not in chats and str(interaction.channel_id) not in chats):
            return "chat_not_allowed"
        if project_ids is not None:
            if not project_ids:
                return "project_not_allowed"
            for pid in project_ids:
                if not projects.project_allowed(s, pid):
                    return "project_not_allowed"
        return None

    def _allowed_roles(self, role_ids) -> set[str]:
        """The clicker's roles that allowed_role_ids authorizes — a
        member holding any of them passes the user gate; every other
        check (channel, project) still applies."""
        allowed = {str(r) for r in self._settings.get("allowed_role_ids")
                   or ()}
        return allowed & {str(r) for r in role_ids or ()}

    async def _interactive(self, channel_id=None) -> bool:
        """The runner flags still route interactive cards to Discord
        (as Slack ``_interactive`` and LINE WORKS ``_allowed``)."""
        flags = await self._offload(paths.read_flags, self._root)
        scope = self._settings
        epoch = self._settings.get("route_epoch")
        if channel_id in routes.channel_ids(self._settings, "discord"):
            scope = {**self._settings, "channel_id": channel_id}
            epoch = routes.epoch_for_channel(self._settings, channel_id)
        return paths.route_open(flags, "discord", epoch,
                                check_epoch=epoch is not None,
                                default_transport="discord", scope=scope)

    def _deny_reason(self, interaction, denial: str) -> None:
        """The user only sees 「権限がありません。」— the reason stays
        diagnosable in the journal."""
        self._log("interaction_denied", reason=denial)

    def _result_log(self, interaction, action: str, result: dict | None,
                    **fields) -> None:
        """Every confirmed interaction outcome lands in the journal —
        denials alone are not an audit trail."""
        self._log("interaction_result", action=action,
                  outcome=(result or {}).get("outcome") or "timeout",
                  error=(result or {}).get("error"), **fields)

    # -- result polling --------------------------------------------------

    async def _wait_result(self, command_id: str,
                           timeout: float, *, request_id=None) -> dict | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = await self._offload(
                paths.read_result, self._dirs["cmd_results"], command_id)
            if result is not None and (request_id is None
                                       or result.get("request_id") == request_id):
                return result
            await asyncio.sleep(RESULT_POLL_S)
        return None

    async def _dispatch_notification(self, interaction, env):
        """Publish a notification command and wait for the runner's
        result — (result, True) when published, (None, False) when the
        OSError followup was already sent and the caller must stop."""
        try:
            await self._offload(envelopes.publish_command,
                                    self._dirs["cmd_int"], env)
        except OSError:
            await self._followup(
                interaction,
                "送信に失敗しました。もう一度操作してください。")
            return None, False
        cid = env["request_id"]
        return (await self._wait_result(cid, RESULT_WAIT_S,
                                        request_id=cid), True)

    # -- listener --------------------------------------------------------

    async def on_interaction(self, interaction) -> None:
        """Registered via bot.add_listener — must only respond to MCS
        namespaces and stay silent on everything else."""
        try:
            data = getattr(interaction, "data", None) or {}
            custom_id = data.get("custom_id")
            if not isinstance(custom_id, str):
                return
            if custom_id.startswith(ACTION_PREFIX):
                await self._on_action(interaction,
                                      custom_id[len(ACTION_PREFIX):])
            elif custom_id == MENU_ID:
                values = data.get("values")
                if isinstance(values, list) and len(values) == 1 \
                        and isinstance(values[0], str):
                    await self._on_action(interaction, values[0])
            elif custom_id.startswith(MODAL_PREFIX):
                await self._on_modal(interaction,
                                     custom_id[len(MODAL_PREFIX):])
            elif custom_id.startswith(CONFIRM_PREFIX):
                await self._on_confirm(interaction,
                                       custom_id[len(CONFIRM_PREFIX):])
            return
        except commands.NativeAdmissionClosed:
            await self._ephemeral(interaction, commands.NATIVE_ADMISSION_CLOSED_TEXT)
        except Exception as e:
            self._log("interaction_error", error=type(e).__name__)

    # -- component actions ------------------------------------------------

    async def _on_action(self, interaction, token: str) -> None:
        actor = _actor(interaction)
        profile = self._settings.get("profile")
        origin = _origin(interaction, profile)
        ctx = self._reg.token(token)
        if ctx is None:
            # token context lost/expired — an authorized click on a real
            # card message may still be worth a self-heal: refresh is
            # bound to the native origin, and the runner re-issues the
            # render (with fresh tokens) only when the origin resolves
            # to a live card. An unauthorized click earns no refresh.
            denial = self._authorized(interaction)
            if denial is not None:
                self._deny_reason(interaction, denial)
                await self._ephemeral(interaction, "権限がありません。")
                return
            try:
                await self._offload(
                    envelopes.publish_command, self._dirs["cmd_int"],
                    envelopes.refresh(actor, origin))
                self._result_log(interaction, "refresh",
                                 {"outcome": "refresh_published"})
            except OSError:
                self._result_log(interaction, "refresh",
                                 {"outcome": "refresh_publish_failed"})
                await self._ephemeral(
                    interaction,
                    "送信に失敗しました。もう一度操作してください。")
                return
            await self._ephemeral(
                interaction,
                "この操作は無効化されています。カードを更新しますので、"
                "しばらくしてから最新の表示でやり直してください。")
            return
        if ctx.get("ephemeral") is True and ctx.get("actor") != actor:
            await self._ephemeral(interaction, "表示した本人のみ操作できます。")
            return
        action = ctx.get("action")

        pids = projects.context_projects(ctx)
        denial = self._authorized(interaction, pids)
        if denial:
            self._deny_reason(interaction, denial)
            await self._ephemeral(interaction, "権限がありません。")
            return

        if action in forms.MODAL_ACTIONS:
            await self._open_modal(interaction, token, action, actor,
                                   origin, ctx)
            return

        # everything else: type-6 defer, then the notification command
        await interaction.response.defer()
        env = envelopes.notification(
            token, actor, origin,
            projects.view_inputs(self._settings, action,
                                 _display_name(interaction)))
        result, published = await self._dispatch_notification(
            interaction, env)
        if not published:
            return
        self._result_log(interaction, action, result)
        if result is None:
            await self._park_followup(interaction, env["request_id"],
                                      actor, origin, pids)
            return
        answer = text.view_answer(result, self._allowed_pid)
        if answer is not None:
            await self._send_answer(interaction, answer, result)
        elif result.get("outcome") != "applied" or result.get("modal"):
            await self._followup(interaction, text.ja(result))
        # else: silent ack — the card re-renders through the pipeline

    async def _open_modal(self, interaction, token: str, action: str,
                          actor: str, origin: dict, ctx: dict) -> None:
        """Modal-open clicks answer with send_modal — no defer, and the
        initial response must land inside Discord's ~3s. The token is
        applied first (plan flow) within a short window; a definite
        rejection never opens the modal, while a slow drain still opens
        it and re-validates at submit."""
        env = envelopes.notification(token, actor, origin)
        try:
            await self._offload(envelopes.publish_command,
                                    self._dirs["cmd_int"], env)
        except OSError:
            await self._ephemeral(
                interaction,
                "送信に失敗しました。もう一度操作してください。")
            return
        result = await self._wait_result(
            env["request_id"], MODAL_OPEN_WAIT_S,
            request_id=env["request_id"])
        if result is not None and not (
                result.get("outcome") == "applied"
                and result.get("modal")):
            self._result_log(interaction, action, result)
            await self._ephemeral(interaction, text.ja(result))
            return
        form = (result or {}).get("form")
        if action == "stamp" and not isinstance(form, dict):
            # the stamp target list comes only from the runner — never open blind
            await self._ephemeral(interaction, text.STAMP_FORM_PENDING)
            return
        modal_id = registry.new_modal_id()
        modal = self._build_modal(
            action, modal_id, form, _display_name(interaction))
        if modal is None:
            await self._ephemeral(interaction,
                                  "このカードではその操作を実行できません。")
            return
        self._reg.put_modal(modal_id, {
            "token": token, "action": action, "actor": actor,
            "origin": origin, "context": ctx.get("context") or {},
            "params": (result or {}).get("params") or {},
            **({"form": form} if action == "stamp" else {})})
        try:
            await interaction.response.send_modal(modal)
            self._result_log(interaction, action,
                             {"outcome": "modal_opened"})
        except Exception as e:
            # the ~3s initial-response window can expire while the
            # preflight drain ran — a dead modal entry must not stay
            # claimable, and the click still deserves an answer via
            # the 15-minute followup token
            self._reg.drop_modal(modal_id)
            self._result_log(interaction, action,
                             {"outcome": "modal_send_failed",
                              "error": type(e).__name__})
            await self._followup(
                interaction,
                "応答が期限切れになりました。もう一度操作してください。")

    async def _park_followup(self, interaction, request_id: str, actor: str,
                             origin: dict, pids: list) -> None:
        """A view answer that outlived the wait window — the sweep
        delivers it while the interaction token lives."""
        self._reg.put_followup(request_id, {
            "application_id": str(interaction.application_id),
            "token": interaction.token,
            "kind": "action", "request_id": request_id,
            "actor": actor, "origin": origin, "project_ids": pids,
            "roles": sorted(self._allowed_roles(_role_ids(interaction)))})
        await self._followup(interaction,
                             "処理を受け付けました。結果は反映後に表示されます。")

    # -- modal ------------------------------------------------------------

    def _build_modal(self, action: str, modal_id: str,
                     form: dict | None = None, clicker: str = ""):
        """The shared modal definition (forms.modal_fields) as a Discord
        modal — a select rides a Label (discord.py >= 2.6)."""
        import discord

        fields = forms.modal_fields(action, form, clicker)
        if not fields:
            return None
        modal = discord.ui.Modal(title=forms.MODAL_TITLES[action],
                                 custom_id=f"{MODAL_PREFIX}{modal_id}")
        for f in fields:
            if f.get("options"):
                select = discord.ui.Select(
                    custom_id=f["id"], required=f["required"],
                    min_values=1 if f["required"] else 0, max_values=1,
                    options=[discord.SelectOption(
                        label=lab, value=val, default=val == f["default"])
                        for val, lab in f["options"]])
                modal.add_item(discord.ui.Label(text=f["label"],
                                                component=select))
                continue
            kw = {"default": f["default"]} if f.get("default") else {}
            modal.add_item(discord.ui.TextInput(
                label=f["label"], custom_id=f["id"],
                style=(discord.TextStyle.paragraph if f.get("multiline")
                       else discord.TextStyle.short),
                max_length=f["max"], required=f["required"], **kw))
        return modal

    async def _on_modal(self, interaction, modal_id: str) -> None:
        pending = self._reg.modal(modal_id)
        if pending is None:
            await self._ephemeral(
                interaction,
                "この入力フォームは期限切れです。もう一度操作してください。")
            return
        actor = _actor(interaction)
        if pending["actor"] != actor:
            await self._ephemeral(interaction,
                                  "操作した本人のみ送信できます。")
            return
        denial = self._authorized(
            interaction,
            projects.context_projects({"project_id": pending.get("context", {}).get("project_id"),
                               "context": pending.get("context")}))
        if denial:
            self._deny_reason(interaction, denial)
            await self._ephemeral(interaction, "権限がありません。")
            return
        profile = self._settings.get("profile")
        if not _same_origin(pending["origin"],
                            _origin(interaction, profile),
                            strict_message=True):
            await self._ephemeral(
                interaction,
                "フォームを開いたカードと送信元が一致しません。")
            return
        await interaction.response.defer(ephemeral=True)
        if pending["action"] in forms.VIEW_FORMS:
            await self._search(interaction, modal_id, pending)
            return

        # the token authorizes the modal flow — apply it now so the
        # runner's stored params, not our cache, drive the preview
        env = envelopes.notification(
            pending["token"], actor, pending["origin"])
        # keep the modal — a resubmit replays the same command_id
        result, published = await self._dispatch_notification(
            interaction, env)
        if not published:
            return
        if result is None:
            # the drain may still be running — keep the modal so a
            # resubmit replays the same command idempotently
            await self._followup(interaction, text.ja(result))
            return
        self._reg.drop_modal(modal_id)   # a definitive answer consumed it
        self._result_log(interaction, pending["action"], result)
        if result.get("outcome") != "applied" \
                or not result.get("modal"):
            await self._followup(interaction, text.ja(result))
            return
        params = dict(pending.get("params") or {})
        params.update(result.get("params") or {})
        if pending["action"] == "dismiss" and not params.get("signal_key"):
            # a token minted without the key pins the card's first signal
            params["signal_key"] = next(
                iter(pending["context"].get("signals") or {}), "")
        preview = envelopes.human_payload(
            pending["action"], actor, pending["context"], params,
            self._modal_fields(interaction), form=pending.get("form"))
        if isinstance(preview, str):
            await self._followup(interaction, preview)   # error text
            return
        confirm_id = registry.new_confirm_id()
        self._reg.put_confirm(confirm_id, {
            "actor": actor, "origin": pending["origin"],
            "payload": preview})
        await self._send_preview(interaction, pending["action"],
                                 preview, confirm_id,
                                 (pending.get("context") or {}).get("target"),
                                 form=pending.get("form"))

    async def _search(self, interaction, modal_id: str,
                      pending: dict) -> None:
        """🔎/💊/📊 submit: the keyword or scope rides the same card token as
        a view click — no preview/confirm, the runner answers."""
        fields = self._modal_fields(interaction)
        if pending["action"] == "digest":
            inputs = {**(projects.view_inputs(self._settings, "digest", "")
                         or {}),
                      **forms.digest_inputs(fields, _display_name(interaction))}
        else:
            query = forms.search_query(fields, action=pending["action"])
            if query is None:
                await self._followup(interaction, text.SEARCH_EMPTY)
                return
            inputs = {"query": query}
        env = envelopes.notification(pending["token"], pending["actor"],
                                     pending["origin"], inputs)
        result, published = await self._dispatch_notification(
            interaction, env)
        if not published:
            return
        self._reg.drop_modal(modal_id)
        if result is None:
            # a slow drain still owes the hits, as for other view clicks
            ctx = pending.get("context") or {}
            await self._park_followup(
                interaction, env["request_id"], pending["actor"],
                pending["origin"], projects.context_projects(
                    {"project_id": ctx.get("project_id"), "context": ctx}))
            return
        self._result_log(interaction, pending["action"], result)
        answer = text.view_answer(result, self._allowed_pid)
        if answer is not None:
            await self._send_answer(interaction, answer, result)
        else:
            await self._followup(interaction, text.ja(result))

    def _modal_fields(self, interaction) -> dict:
        """discord.py exposes submitted values via interaction.data — a
        text input sits in an action row (``components``), a select in
        a Label (``component``, chosen ``values``)."""
        out = {}
        data = getattr(interaction, "data", None) or {}
        for row in data.get("components") or []:
            comps = list(row.get("components") or [])
            if isinstance(row.get("component"), dict):
                comps.append(row["component"])
            for comp in comps:
                cid = comp.get("custom_id") or ""
                if comp.get("value") is not None:
                    out[cid] = comp["value"]
                elif isinstance(comp.get("values"), list):
                    out[cid] = (comp["values"] or [""])[0]
        return out

    async def _send_preview(self, interaction, action: str,
                            payload: dict, confirm_id: str, target: str | None = None,
                            form: dict | None = None) -> None:
        import discord

        view = discord.ui.View(timeout=None)
        for label, suffix in confirm.CHOICES:
            view.add_item(discord.ui.Button(
                style=discord.ButtonStyle.secondary if suffix else discord.ButtonStyle.success,
                label=label, custom_id=f"{CONFIRM_PREFIX}{confirm_id}{suffix}"))
        chunks = text.split_body(text.preview_text(action, payload, True, target=target, form=form), max_chunks=None)
        for index, chunk in enumerate(chunks):
            # A hard-wrapped continuation can begin with a new Markdown block marker.
            shown = text.escape_md(chunk) if index else chunk
            if not await self._followup(interaction, shown,
                                        view=view if index == len(chunks) - 1 else None):
                break  # do not offer confirmation after a failed preview part

    # -- confirm ------------------------------------------------------------

    async def _on_confirm(self, interaction, rest: str) -> None:
        confirm_id, _, suffix = rest.partition(":")
        if rest not in (confirm_id, f"{confirm_id}:cancel"):
            await self._ephemeral(interaction, "この操作は無効です。")
            return
        pending = self._reg.confirm(confirm_id)
        if pending is None:
            await self._ephemeral(
                interaction,
                "この確認は期限切れです。もう一度操作してください。")
            return
        actor = _actor(interaction)
        if pending["actor"] != actor:
            await self._ephemeral(interaction,
                                  "確認した本人のみ確定できます。")
            return
        # the actor must stay authorized for either button; project scope
        # gates only 確定 — a 取消 drops the actor's own preview and
        # queues nothing, so a project that left scope stays cancellable
        denial = self._authorized(interaction)
        if denial:
            self._deny_reason(interaction, denial)
            await self._ephemeral(interaction, "権限がありません。")
            return
        scope_denial = self._authorized(
            interaction, [pending["payload"].get("project_id")])
        profile = self._settings.get("profile")
        if not _same_origin(pending["origin"],
                            _origin(interaction, profile)):
            await self._ephemeral(
                interaction,
                "確認を開始した場所と送信元が一致しません。")
            return
        if suffix != "cancel" and scope_denial is None \
                and not await self._interactive(str(interaction.channel_id)):
            scope_denial = "interactive_off"
        # decided before the publish await: a racing cancel sees in_flight
        taken = self._reg.take_confirm(confirm_id, suffix == "cancel",
                                       allowed=scope_denial is None)
        if taken == "gone":           # expired since the lookup above
            await self._ephemeral(
                interaction,
                "この確認は期限切れです。もう一度操作してください。")
            return
        if taken == "denied":
            self._deny_reason(interaction, scope_denial)
            await self._ephemeral(interaction, text.ERR_JA["interactive_off"]
                                  if scope_denial == "interactive_off"
                                  else "権限がありません。")
            return
        if taken == "busy":
            # a 確定 is queueing this command right now — neither a
            # cancel nor a second confirm may claim a different outcome
            await self._ephemeral(
                interaction, "この確認は処理中です。結果をお待ちください。")
            return
        if taken == "cancelled":
            self._result_log(interaction,
                             pending["payload"].get("cmd"),
                             {"outcome": "cancelled"})
            await self._ephemeral(interaction, "取り消しました。")
            return
        try:
            await interaction.response.defer(ephemeral=True)
        except BaseException:
            self._reg.end_confirm(confirm_id)    # nothing was queued
            raise
        payload = pending["payload"]
        cid = payload["command_id"]
        # before the publish: a publish error after the file landed still
        # owes the receipt (same order as LINE WORKS)
        self._reg.put_followup(cid, {
            "application_id": str(interaction.application_id),
            "token": interaction.token, "kind": "human",
            "project_id": payload.get("project_id"), "actor": actor,
            "origin": pending["origin"],
            "project_ids": [payload.get("project_id")],
            "roles": sorted(self._allowed_roles(_role_ids(interaction)))})
        # consumed only after the command file is durably queued; a
        # failure that queued nothing keeps the confirm live for a retry
        if not await confirm.publish_confirmed(
                self._reg, confirm_id,
                lambda: self._publish_taken_confirm(confirm_id, payload),
                lambda: self._offload(envelopes.command_queued,
                                          self._dirs["cmd_int"], cid),
                on_queued=lambda: self._followup(
                    interaction,
                    "受付結果を確認できませんでした。結果の通知をお待ちください。"),
                on_failed=lambda: self._followup(
                    interaction,
                    "送信に失敗しました。もう一度確定してください。")):
            return
        self._result_log(interaction, payload.get("cmd"),
                         {"outcome": "confirmed"},
                         command_id=cid)
        await self._followup(
            interaction,
            text.RECEIPT_TEXT)
        result = await self._wait_result(cid, HUMAN_WAIT_S)
        if result is None or text.followup_waiting(result):
            return                        # supervisor sweeps followups
        if not self._reg.drop_followup(cid):
            return                        # the sweep already delivered it
        self._result_log(interaction, payload.get("cmd"), result)
        await self._followup(interaction, text.ja(result))

    # -- pending followup sweep (called by the supervisor) ---------------

    def _followup_authorized(self, record: dict) -> bool:
        origin = record.get("origin")
        pids = record.get("project_ids")
        s = self._settings
        users = {f"discord:{u}" for u in s.get("allowed_user_ids") or []}
        # a role-authorized clicker's roles were recorded at click time;
        # the CURRENT allowed_role_ids must still cover one of them
        if ((record.get("actor") not in users
             and not self._allowed_roles(record.get("roles")))
                or not isinstance(origin, dict)
                or not isinstance(pids, list) or not pids
                or record.get("application_id") != s.get("application_id")):
            return False
        if not _same_origin(origin, s):
            return False
        chats = {str(c) for c in s.get("allowed_chat_ids") or []}
        return (origin.get("channel_id") in chats
                and all(projects.project_allowed(s, pid) for pid in pids))

    async def _actor_still_allowed(self, record: dict) -> bool:
        """A role-authorized actor must hold an allowed role NOW, not
        only at click time: the member is fetched again through the host
        client. An unknown member or role set fails closed, as for an
        interaction (_role_ids)."""
        users = {f"discord:{u}" for u in self._settings.get("allowed_user_ids") or []}
        if record.get("actor") in users:
            return True
        try:
            gid = int(record["origin"]["guild_id"])
            uid = int(str(record["actor"]).removeprefix("discord:"))
            guild = self._bot.get_guild(gid)
            # never the member cache: without the privileged members
            # intent it does not see a role removal
            member = await guild.fetch_member(uid)
            roles = {str(r.id) for r in member.roles} - {str(gid)}
        except asyncio.CancelledError:
            raise
        except Exception:
            return False
        return bool(self._allowed_roles(roles))

    async def sweep_followups(self) -> None:
        """Report results that outlived the first wait window — while
        the interaction token still lives (~14 min)."""
        import discord
        for cid, rec in list(self._reg.followups().items()):
            if self._reg.followup(cid) is None:
                continue                         # expired — dropped
            if not self._followup_authorized(rec):
                self._reg.drop_followup(cid)
                self._log("followup_dropped", reason="unauthorized")
                continue
            result = await self._offload(
                paths.read_result, self._dirs["cmd_results"], cid)
            if result is None or (rec.get("request_id") is not None
                                  and result.get("request_id") != rec["request_id"]) \
                    or text.followup_waiting(result):
                continue
            # membership is looked up once the answer is ready to send,
            # not on every sweep tick while the result is pending
            if not await self._actor_still_allowed(rec):
                self._reg.drop_followup(cid)
                self._log("followup_dropped", reason="role_check")
                continue
            if not self._reg.drop_followup(cid):
                continue                 # the inline wait delivered it
            try:
                hook = discord.Webhook.partial(
                    int(rec["application_id"]), rec["token"],
                    client=self._bot)
                # Webhook.partial hardcodes type=incoming, but this token
                # is an interaction token — the endpoint is really an
                # application webhook, and ephemeral sends are refused
                # (ValueError) unless the local type reflects that
                hook.type = discord.WebhookType.application
                send = functools.partial(hook.send,
                                         allowed_mentions=no_pings())
                answer = text.view_answer(result, self._allowed_pid)
                if answer is None:
                    await send(text.ja(result), ephemeral=True)
                    continue
                # a view answer that outlived the wait window still owes
                # its text (generic text.ja would only say 反映しました),
                # and private control tokens must land before their buttons
                await self._register_tokens(result)
                layout = context_layout(result, self._allowed_pid)
                if layout is not None:
                    try:
                        await send(view=layout, ephemeral=True)
                        continue
                    except Exception as e:
                        # the text answer below still reaches the clicker
                        self._log("followup_failed", error=type(e).__name__)
                for index, (msg, tasks) in enumerate(answer):
                    # an all-done list has no buttons: _task_view → None,
                    # and an explicit view=None is a TypeError
                    view = _answer_view(tasks, result, index)
                    await send(msg, ephemeral=True, **(
                        {"view": view} if view is not None else {}))
            except Exception as e:
                self._log("followup_failed", error=type(e).__name__)

    # -- response helpers --------------------------------------------------

    async def _register_tokens(self, result: dict) -> None:
        """Register runner-issued private-control tokens before their buttons."""
        token_ctx = result.get("token_ctx") or {}
        if token_ctx:
            # the answer of already-admitted work: tokens land even while closing
            await commands.run_native(self._reg.put_tokens, token_ctx,
                                      admission=self._native_admission, admitted=True)

    async def _send_answer(self, interaction, answer: list,
                           result: dict) -> None:
        """A view answer (text.view_answer) as ephemeral followups — a
        patient context as one Components V2 card when it fits. Text
        stays ephemeral (unlike a file attachment, whose CDN URL is
        reachable by link alone); private task/medication controls ride their text."""
        await self._register_tokens(result)
        layout = context_layout(result, self._allowed_pid)
        if layout is not None:
            try:
                # Components V2 carries no content: the patient context as one card
                await interaction.followup.send(view=layout, ephemeral=True,
                                                allowed_mentions=no_pings())
                return
            except Exception as e:
                # a rejected layout still owes the clicker the text answer
                self._log("followup_failed", error=type(e).__name__)
        for index, (msg, tasks) in enumerate(answer):
            await self._followup(interaction, msg,
                                 view=_answer_view(tasks, result, index))

    def _allowed_pid(self, project_id) -> bool:
        return projects.project_allowed(self._settings, project_id)

    async def _ephemeral(self, interaction, text: str) -> None:
        try:
            if not text:
                if not interaction.response.is_done():
                    await interaction.response.defer()
                return
            if interaction.response.is_done():
                await interaction.followup.send(
                    text, ephemeral=True, allowed_mentions=no_pings())
            else:
                await interaction.response.send_message(
                    text, ephemeral=True, allowed_mentions=no_pings())
        except Exception as e:
            self._log("respond_failed", error=type(e).__name__)

    async def _followup(self, interaction, text: str,
                        view=None) -> bool:
        if not text and view is None:
            return True
        try:
            # discord.py validates `view is not MISSING`, so a plain
            # None would TypeError — only pass a real view through
            kwargs = {"ephemeral": True, "allowed_mentions": no_pings()}
            if view is not None:
                kwargs["view"] = view
            await interaction.followup.send(text, **kwargs)
            return True
        except Exception as e:
            self._log("followup_failed", error=type(e).__name__)
            return False

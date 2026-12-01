"""Discord Components V2 rendering for validated card specs.

The transport-neutral contract — schema, budgets, and token context —
lives in ``adapters.common.spec`` (``validate``/``token_map``); this module
is only the LayoutView mapping plus SDK-edge file upload. The native
request retry guard belongs to delivery. The discord import stays inside
functions: registration and the /mcs command surface must work in an
environment without the SDK.
"""
from __future__ import annotations

from typing import BinaryIO

from adapters.common.spec import MAX_BUTTONS, MAX_COMPONENTS, MAX_TEXT, MAX_TOTAL_TEXT
from adapters.common.spec import discord_file_name
from adapters.common.card_controls import (MENU_LABEL, QUICK_ACTIONS, STAMP_PICKER_LABEL,
                                           plan_controls, stamp_label)
from adapters.common.text import escape_md, notification_preview

# accent bar colour per card kind — the visible card edge; a missing
# kind (notice op) leaves the container unaccented
_ACCENTS = {"thread": 0x5865F2, "signal": 0xF0A233, "digest": 0xF0A233}
# parts["discord"]["accent"]: 🚨 red, else the layout-6 card state
_STATE_ACCENTS = {"urgent": 0xED4245, "assigned": 0xFEE75C, "acked": 0x80848E}


def _accent(spec):
    own = spec["parts"].get("discord") or {}
    return _STATE_ACCENTS.get(own.get("accent")) or _ACCENTS.get(spec.get("kind"))

ACTION_PREFIX = "mcs:a:"          # card button custom_id = prefix + token
MENU_ID = "mcs:menu"              # the 操作 select — value = token
_POST_BUTTONS_MAX = 5                   # one action row of per-post 💊 buttons
_MENU_MAX = 25                    # options per select



class _HeaderLine(str):
    """An escaped compact provider-header line marked by _zones() so
    face() can attach the Jev thumbnail only to genuine header lines;
    identical body text stays plain."""
    __slots__ = ("jev_state", "display_version")

    def __new__(cls, text, jev_state, display_version=None):
        line = str.__new__(cls, text)
        line.jev_state = jev_state
        line.display_version = display_version
        return line


def _text_chunks(lines, limit=MAX_TEXT):
    """Pack rendered lines into TextDisplay-sized chunks — a Container
    caps at 10 children and each display at ``limit`` chars, so a zone
    is merged and split rather than emitted per container."""
    chunks, cur = [], ""
    for ln in lines:
        while len(ln) > limit:                   # single oversized line
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(ln[:limit])
            ln = ln[limit:]
        if cur and len(cur) + 1 + len(ln) > limit:
            chunks.append(cur)
            cur = ln
        else:
            cur = ln if not cur else cur + "\n" + ln
    if cur:
        chunks.append(cur)
    return chunks


_CONTAINER_MAX = 10               # children of one Container
_EMBED_MAX = 4096                 # embed description
_ZONE_RULE = "─" * 12


def _zones(spec: dict, esc, *, face=False) -> tuple:
    """Card face as text zones: a container with ``rule`` and the footer
    each start a new zone (a Separator is drawn between zones). With
    ``face``, a post's stamp rows (parts["discord"]["face_posts"]) close
    the zone its post line opened, as subtext under its summary."""
    zones, cur, rows = [], [], []
    own = spec["parts"].get("discord") or {}
    actions = {a["at"]: a["button"] for a in own.get("post_actions") or []}
    stamps = {p["at"]: p["stamps"] for p in own.get("face_posts") or []} if face else {}
    # chat-format originals are the post's body, not decoration: every
    # fallback level keeps them (only stamp rows are droppable).
    files = {}
    for member in _surface_files(spec, "card"):
        files.setdefault(member["face_at"], []).append(member)
    originals = {p["at"]: p["original"] for p in own.get("face_posts") or []
                 if p.get("original")}
    for index, c in enumerate(spec["parts"]["containers"]):
        t = c["type"]
        if t == "meta":
            continue                       # correlation — not displayed
        if spec["parts"].get("processing_display_version") in (1, 2, 3, 4) and c.get("provider_scope") == "header":
            from processing_route import compact_header, compact_header_parts, quiet_header
            quiet = quiet_header(spec["parts"])
            display_version = spec["parts"].get("processing_display_version")
            ordered = compact_header_parts(c, quiet, display_version)[1]
            text = compact_header(c, quiet, display_version)
            if not text:
                continue                 # a quiet header without its own prefix
            c = {**c, "text": text,
                 "header_jev": c["provider_states"].get("jev") if "jev" in ordered else None}
        if c.get("rule") and cur:
            zones.append(cur + rows)
            cur = []
        if c.get("rule"):
            rows = [f"-# {esc(ln)}" for row in stamps.get(index, ())
                    for ln in row.splitlines()]
            original = originals.get(index)
            if original:
                rows.append("-# 原文")
                rows.extend(f"> {esc(ln)}" for ln in original.splitlines())
            if index in files:
                rows.append({"files": files[index]})
        if index in actions:
            # (subtext line, button): a Section with the post's 💊 accessory
            cur.append(("-# " + esc(c["text"]).replace("\n", " "), actions[index]))
            continue
        if spec.get("kind") == "thread" and c.get("rule") and t == "text":
            # a post's time/sender line is subtext above its summary
            cur.extend(f"-# {esc(ln)}" for ln in c["text"].splitlines())
            continue
        if t == "heading":
            cur.append(f"## {esc(c['text'])}")
        elif t == "field":
            cur.append(f"**{esc(c['name'])}**: {esc(c['value'])}")
        elif t == "quote":
            # '>>>' swallows to the end of the TextDisplay — merged
            # lines must use the per-line '>' form
            cur.extend(f"> {esc(ln)}" for ln in c["text"].splitlines())
        else:
            text = esc(c["text"])
            jev_state = c.get("header_jev")
            line = (_HeaderLine(text, jev_state, spec["parts"].get("processing_display_version"))
                    if jev_state is not None else text)
            cur.append(line)
    if cur:
        zones.append(cur + rows)
    # every footer line gets the subtext prefix — one footer item may
    # hold several lines (the open-task list)
    footer = [f"-# {esc(ln)}"
              for c in spec["parts"].get("footer") or []
              if c.get("type") == "text"
              for ln in c["text"].splitlines()]
    return zones, footer


def _zone_text(zone) -> list:
    """A zone's lines with each post-action (line, button) pair reduced to its line."""
    return [ln if isinstance(ln, (str, dict)) else ln[0] for ln in zone]


def _button_items(spec, primary_actions=()):
    """Buttons for ``primary_actions`` and links, every other operation in the menu.

    Cards pass QUICK_ACTIONS, so 確認する・担当する are buttons as on Slack and
    the rest sit in the menu; the companion-thread drug view passes its own
    button set."""
    import discord
    controls = plan_controls(spec["parts"])
    primary, links, menu = [], [], []
    # A full link row leaves the stamp form reachable in the menu.
    operations = ((*controls.quick, *controls.menu) if len(controls.links) < MAX_BUTTONS
                  else controls.operations)
    for button in (*operations, *controls.links):
        if spec["parts"].get("thread_drug_actions") is True \
                and button.get("id") in {"meds", "drugsearch"}:
            continue
        if button.get("ui") == "link":
            links.append(discord.ui.Button(style=discord.ButtonStyle.link,
                                            label=button["label"], url=button["url"]))
        elif button.get("id") in primary_actions:
            primary.append(discord.ui.Button(
                style=getattr(discord.ButtonStyle, button.get("style", "secondary")),
                label=button["label"], custom_id=f"{ACTION_PREFIX}{button['token']}"))
        else:
            menu.append(discord.SelectOption(label=button["label"], value=button["token"]))
    return primary + links, menu


def _card_buttons(spec):
    """(one row: 確認する・担当する, 別の投稿, links; menu options). The quick
    buttons return to the menu when the row would exceed its five buttons."""
    _, other = _stamp_rows(spec)
    other = [other] if other else []
    buttons, menu = _button_items(spec, QUICK_ACTIONS)   # quick buttons lead
    quick = len(plan_controls(spec["parts"]).quick)
    if len(buttons) + len(other) > MAX_BUTTONS:
        buttons, menu = _button_items(spec)
        quick = 0
    return buttons[:quick] + other + buttons[quick:], menu


def _stamp_rows(spec):
    """(stamp row, 別の投稿 button or None): emoji only, the own stamp marked ✓ as on Slack."""
    import discord
    controls = plan_controls(spec["parts"])
    form = controls.stamp_picker if len(controls.links) < MAX_BUTTONS else None
    row = [discord.ui.Button(
        style=discord.ButtonStyle.secondary,
        label=stamp_label(b),
        custom_id=f"{ACTION_PREFIX}{b['token']}") for b in controls.stamps]
    other = discord.ui.Button(style=discord.ButtonStyle.secondary, label=STAMP_PICKER_LABEL,
                              custom_id=f"{ACTION_PREFIX}{form['token']}") if form else None
    return row, other


def thread_drug_view(spec, *, private=False):
    """Runner-issued medication actions on the first companion-thread body."""
    import discord
    drug_actions = {"meds", "drugsearch", "summary", "search"}
    if private:
        drug_actions |= {"summary", "search", "report", "body"}
    rows = [[button for row in spec["parts"].get("action_rows") or []
             for button in row if button.get("id") in drug_actions]]
    buttons, _ = _button_items({"parts": {"action_rows": rows}}, drug_actions)
    if not buttons:
        return None
    view = discord.ui.View(timeout=None)
    for button in buttons:
        view.add_item(button)
    view.stop()
    return view


def message_payload(spec, *, components_v2=False):
    """New cards carry preview content; existing V2 messages retain their valid format.
    A chat-format spec always renders Components V2 — its face originals
    have no legacy-embed representation."""
    import discord
    if components_v2 or spec["parts"].get("chat_format_version") == 1:
        view = build_view(spec)
        # MCS dispatches via the bot-wide on_interaction listener, not
        # native View callbacks. Keep the wire components but prevent
        # discord.py from retaining one persistent View for every card.
        view.stop()
        return {"view": view}
    def describe(with_stamps):
        zones, footer = _zones(spec, escape_md, face=with_stamps)
        posts = [ln for zone in zones for ln in zone if not isinstance(ln, str)]
        zones = [_zone_text(zone) for zone in zones]
        separator = ("\n" + _ZONE_RULE + "\n"
                     if spec["parts"].get("section_divider_version") == 1 else "\n\n")
        groups = ["\n".join(zone) for zone in zones]
        if footer:
            groups.append("\n".join(footer))
        return posts, separator.join(groups).strip() or "—"

    # the legacy embed has no sections: a post action's line stays text
    # and its 💊 becomes a button in a row of its own, labelled with the
    # post's time when more than one post has one. Face stamp rows are
    # the first thing to go over budget (the thread still has them).
    posts, face = describe(True)
    if len(face) > _EMBED_MAX:
        posts, face = describe(False)
    if len(face) > _EMBED_MAX:
        raise ValueError("discord_embed_budget")
    view = discord.ui.View(timeout=None)
    # the Slack order: 操作を選ぶ…, the stamp row, 別の投稿 + MCSで開く, then per-post 💊
    links, menu = _card_buttons(spec)
    if menu:
        view.add_item(discord.ui.Select(
            custom_id=MENU_ID, placeholder=MENU_LABEL,
            min_values=1, max_values=1, options=menu[:_MENU_MAX], row=0))
    stamps, _ = _stamp_rows(spec)
    for button in stamps:
        button.row = 1
        view.add_item(button)
    for button in links:
        button.row = 2
        view.add_item(button)
    for line, button in posts[:_POST_BUTTONS_MAX]:
        # "-# MM-DD HH:MM sender…" -> "💊 MM-DD HH:MM"
        stamp = " ".join(line.removeprefix("-# ").split(" ")[:2])
        view.add_item(discord.ui.Button(
            style=discord.ButtonStyle.secondary,
            label=button["label"] if len(posts) == 1 else f"💊 {stamp}"[:80],
            custom_id=f"{ACTION_PREFIX}{button['token']}", row=3))
    payload = {"content": escape_md(notification_preview(spec["parts"])),
               "embed": discord.Embed(description=face, colour=_accent(spec))}
    if links or menu or posts or stamps:
        view.stop()
        payload["view"] = view
    return payload


def build_view(spec: dict):
    """spec -> discord.ui.LayoutView. Called only after validate().
    Face: text zones split by Separators, a Separator, then the 操作を選ぶ…
    select, the stamp row and one row with 別の投稿 + MCSで開く."""
    import discord  # SDK required only inside the handler boundary

    zones, footer = _zones(spec, escape_md)
    face_zones, _ = _zones(spec, escape_md, face=True)

    def separator():
        return discord.ui.Separator(
            visible=True, spacing=discord.SeparatorSpacing.small)

    links, menu = _card_buttons(spec)
    stamps, _ = _stamp_rows(spec)
    rows = []
    # the Slack order: 操作を選ぶ…, the stamp row, then 確認する・担当する,
    # 別の投稿 + MCSで開く
    if menu:
        select_row = discord.ui.ActionRow()
        select_row.add_item(discord.ui.Select(
            custom_id=MENU_ID, placeholder=MENU_LABEL,
            min_values=1, max_values=1, options=menu[:_MENU_MAX]))
        rows.append(select_row)
    for group in (stamps, links):
        row = discord.ui.ActionRow()
        for button in group:
            row.add_item(button)
        if row.children:
            rows.append(row)

    def face(groups):
        from processing_route import STATE_LABELS, compact_marks
        from adapters.common.provider_assets import PROVIDER_ASSETS
        try:
            thumbnail = discord.ui.Thumbnail
        except AttributeError:
            thumbnail = None
        jev_url = next((url for key, _name, url in PROVIDER_ASSETS
                        if key == "jev"), None) if thumbnail else None
        out = []
        for lines in groups:
            if out:
                out.append(separator())
            run = []
            for line in lines + [None]:
                if isinstance(line, _HeaderLine):
                    marks = compact_marks(getattr(line, "display_version", None))
                    if jev_url and line.jev_state in marks:
                        out.extend(discord.ui.TextDisplay(chunk)
                                   for chunk in _text_chunks(run))
                        run = []
                        out.append(discord.ui.Section(
                            discord.ui.TextDisplay(str(line)),
                            accessory=thumbnail(
                                jev_url,
                                description=f"Jev {STATE_LABELS[line.jev_state]}")))
                        continue
                    line = str(line)  # no thumbnail support — keep the text
                if isinstance(line, str):
                    run.append(line)
                    continue
                out.extend(discord.ui.TextDisplay(chunk)
                           for chunk in _text_chunks(run))
                run = []
                if isinstance(line, dict):
                    out.extend(_file_components(line["files"]))
                elif line is not None:
                    text, button = line
                    out.append(discord.ui.Section(
                        discord.ui.TextDisplay(text),
                        accessory=discord.ui.Button(
                            style=discord.ButtonStyle.secondary,
                            label=button["label"],
                            custom_id=f"{ACTION_PREFIX}{button['token']}")))
        return out

    def layout(groups):
        children = face(groups)
        if footer:
            if children:
                children.append(separator())
            children.extend(discord.ui.TextDisplay(chunk)
                            for chunk in _text_chunks(footer))
        if rows:
            if children:
                children.append(separator())
            children.extend(rows)
        return children

    has_files = bool(_surface_files(spec, "card"))

    def too_big(children):
        # the Container, its children (a Section also counts its text
        # and accessory) and every row's items count
        nested = sum(2 for c in children if getattr(c, "accessory", None) is not None)
        containers = (len(children) + _CONTAINER_MAX - 1) // _CONTAINER_MAX if has_files else 1
        return ((not has_files and len(children) > _CONTAINER_MAX)
                or containers + len(children) + nested + sum(
                    len(r.children) for r in rows) > MAX_COMPONENTS)

    def text_len(children):
        return sum(len(getattr(t, "content", None) or "")
                   for c in children for t in (c, *getattr(c, "children", ())))

    # first fit wins: face stamp rows outlast the rule zones but go before
    # the post buttons (the thread still has the rows); the last level is
    # used as is. The new divider format also text-checks the merged zones.
    def one(groups):
        merged = []
        for zone in groups:
            if merged and spec["parts"].get("section_divider_version") == 1:
                merged.append(_ZONE_RULE)
            merged.extend(zone)
        return [merged]
    levels = [(face_zones, True), (one(face_zones), True)] if face_zones != zones else []
    # Too many rule zones: merge them, retaining text dividers in the new
    # format. If needed, post buttons fall back to the 💊 menu entry.
    levels += [(zones, False), (one(zones), False), ([_zone_text(one(zones)[0])], False)]
    for groups, checked in levels:
        children = layout(groups)
        if not (too_big(children) or (checked or has_files or spec["parts"].get("section_divider_version") == 1)
                and text_len(children) > MAX_TOTAL_TEXT):
            break
    else:
        if has_files:
            raise ValueError("discord_file_group_budget")
        if spec["parts"].get("section_divider_version") == 1:
            raise ValueError("discord_section_budget")
    if not children:
        children.append(discord.ui.TextDisplay("—"))
    view = discord.ui.LayoutView(timeout=None)
    width = _CONTAINER_MAX if has_files else len(children)
    for start in range(0, len(children), width):
        view.add_item(discord.ui.Container(*children[start:start + width],
                                          accent_color=_accent(spec)))
    return view


def _surface_files(spec, surface):
    manifest = spec["parts"].get("manifest") or []
    group = next((p for p in manifest if p.get("kind") == "file_group"
                  and p.get("surface") == surface), None)
    if group is None:
        return []
    by_id = {p["part_id"]: p for p in manifest}
    return [by_id[pid] for pid in group["members"]]


def _file_components(members):
    import discord
    out, images = [], []
    for member in [*members, None]:
        if member is not None and spoiler_attachment(member["name"]):
            images.append(discord.MediaGalleryItem(
                "attachment://" + discord_file_name(member),
                description=member["name"], spoiler=True))
            continue
        if images:
            out.append(discord.ui.MediaGallery(*images))
            images = []
        if member is not None:
            out.append(discord.ui.File(
                "attachment://" + discord_file_name(member),
                spoiler=member["name"].startswith("SPOILER_")))
    return out


def thread_body_view(spec, part, body, *, controls=None):
    """Render an escaped body and its sealed files in one Components V2 message."""
    import discord
    children = [discord.ui.TextDisplay(chunk) for chunk in _text_chunks([body])]
    children.extend(_file_components(_surface_files(spec, part["part_id"])))
    buttons = list(getattr(controls, "children", ())) if controls is not None else []
    for start in range(0, len(buttons), MAX_BUTTONS):
        row = discord.ui.ActionRow()
        for button in buttons[start:start + MAX_BUTTONS]:
            row.add_item(button)
        children.append(row)
    containers = (len(children) + _CONTAINER_MAX - 1) // _CONTAINER_MAX
    if (containers + len(children) + len(buttons) > MAX_COMPONENTS
            or sum(len(getattr(c, "content", "")) for c in children) > MAX_TOTAL_TEXT):
        raise ValueError("discord_file_group_budget")
    view = discord.ui.LayoutView(timeout=None)
    for start in range(0, len(children), _CONTAINER_MAX):
        view.add_item(discord.ui.Container(*children[start:start + _CONTAINER_MAX],
                                          accent_color=_accent(spec)))
    view.stop()
    return view


def no_pings():
    """allowed_mentions for every card-side send/edit: footer names are
    <@id> mentions that must render as names and never notify anyone
    (nor may message text ever reach @everyone/roles)."""
    import discord  # SDK required only inside the handler boundary
    return discord.AllowedMentions.none()


_IMAGE_SUFFIX = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".bmp")


def spoiler_attachment(name: str) -> bool:
    """Images (care photos, documents shot by phone) upload as spoilers:
    the thread shows the caption and the file name, the picture only on
    tap. Discord stores them as ``SPOILER_<name>``."""
    return str(name or "").lower().endswith(_IMAGE_SUFFIX)


def attachment_file(blob: bytes, member):
    """Build a native file from bytes already checked by the attachment reader."""
    import discord
    from io import BytesIO
    return discord.File(BytesIO(blob), filename=discord_file_name(member))


async def send_attachment(target, path: str | BinaryIO, name: str,
                          content: str | None = None):
    """File upload for a durable attachment part — kept here so
    delivery.py stays SDK-free (only cards/actions may import
    discord.py, and only inside functions). ``content`` is the file's
    visible caption line, sent in the same message."""
    import discord  # SDK required only inside the handler boundary
    kwargs = {"content": content} if content else {}
    return await target.send(
        file=discord.File(path, filename=name,
                          **({"spoiler": True} if spoiler_attachment(name) else {})),
        allowed_mentions=discord.AllowedMentions.none(), **kwargs)

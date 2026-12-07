"""カード操作の私的表示・検索・文脈ページ送りの応答を組み立てる。"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import sys
import notify_scope
import notify_action_context as action_context
import notify_action_tokens as tokens
from mcs_util import canonical, positive
from mcs_util import loads_dict, safe_error_code
from notify_render import parts_text
from notify_views import CONTEXT_SECTIONS
from notify_drug_views import drug_search_available, drug_search_view, meds_view
from notify_task_views import SEARCH_SCOPE_UNAVAILABLE, SOURCE_SCOPE_UNAVAILABLE, my_tasks_view, patient_search_view, unacked_view
from notify_patient_summary import patient_summary_text


LIVE_RESULT_S = 3600


def _act_view(db, base, card, action, inputs, now, cfg=None,
              params=None, *, measurement=None) -> dict:
    """🧾 / 📋 / 🗂 / 🔎 / 📊 / 💊 — live clicker-scoped views (notify_views,
    notify_digest), recomputed per click; stored receipts drop their
    text. The 💊 target post comes from the token's render-time params,
    never from user input."""
    if inputs.get("projects"):
        # echo the counting scope: a delayed answer whose scope the
        # adapter has since narrowed must not deliver these totals
        base = {**base, "projects": inputs["projects"]}
    if action == "digest":
        if not inputs.get("query"):
            # the click opens the scope modal; its submit carries input
            return {**base, "outcome": "applied", "action": action,
                    "modal": True, "params": {}}
        import notify_digest
        got = notify_digest.view(db, cfg or {}, inputs["query"],
                                 name=inputs.get("name"),
                                 allowed=inputs.get("projects"), now=now, actor=base.get("actor"))
        if "error" in got:
            return {**base, "outcome": "applied", "action": "digest",
                    "text": got["error"]}
        return {**base, "outcome": "applied", "action": "digest",
                "parts": got["parts"],
                "text": parts_text(got["parts"],
                                   card["transport"])}
    if action == "summary":
        from patient_context_refresh import options

        def legacy():
            title, text = patient_summary_text(db, card["project_id"], cfg=cfg)
            return {**base, "outcome": "applied", "action": "summary",
                    "title": title, "body": text}
        if not all(options(cfg).values()):
            return legacy()
        opened = False
        try:
            db.execute("SAVEPOINT patient_context")
            opened = True
            result = _context_navigation(db, base, card, params or {}, cfg, now, legacy, measurement=measurement)
        except Exception as error:  # a broken context refresh view must never hide the existing summary
            if opened:
                db.execute("ROLLBACK TO patient_context")
            result = legacy()
            result["body"] = ("患者の記録まとめを読み込めなかったため、基本のまとめを表示しています。"
                              "もう一度、元のカードから開いてください。\n\n" + result["body"])
            # Run-log event with fixed fields only (never message text, project or patient ids). It is
            # best-effort and written after the fallback exists, so a broken stderr cannot hide the summary.
            section = (params or {}).get("section")
            with contextlib.suppress(OSError, ValueError):
                print(json.dumps({"event": "patient_context_view_fallback", "error": safe_error_code(error),
                                  "section": section if type(section) is str and section in CONTEXT_SECTIONS else None}),
                      file=sys.stderr)
        if opened:
            db.execute("RELEASE patient_context")
        return result
    if action == "search":
        return _patient_search(db, base, card, inputs, params or {}, cfg, now)
    if action == "drugsearch" and not inputs.get("query"):
        # the click opens the keyword modal; its submit carries input
        return {**base, "outcome": "applied", "action": action,
                "modal": True, "params": {}}
    if action == "mytasks":
        view = my_tasks_view(db, inputs.get("name"), now,
                             inputs.get("projects"))
    elif action == "unacked":
        view = unacked_view(
            db, card["transport"], now, inputs.get("projects"),
            member_names=(notify_scope.notify_cfg(cfg).get("lineworks") or {}).get(
                "user_names"))
    elif action == "meds":
        params = params or {}
        mid, page = params.get("message_id"), params.get("page", 0)
        if not positive(mid) or type(page) is not int or page < 0:
            return {**base, "outcome": "rejected", "error": "action_not_applicable"}
        context = action_context.render_context(db, card)
        posts = list(action_context.meds_messages(db, card, context))
        if mid not in posts:
            return {**base, "outcome": "rejected", "error": "action_not_applicable"}
        selected = posts.index(mid)
        # the ⚠ hint only when ⚠ pins this very post (it may pin another)
        ref = context.get("extract_ref") or {}
        report_refs = []
        mid_project = db.execute("SELECT project_id FROM messages WHERE message_id=?", (mid,)).fetchone()
        view = meds_view(db, mid_project[0] if mid_project else card["project_id"], mid,
                         can_report=ref.get("message_id") == mid,
                         can_search=drug_search_available(db), page=page, cfg=cfg, report_refs=report_refs)
        if len(posts) > 1:
            view["head"].insert(0, f"薬剤記載のある投稿 {selected + 1}/{len(posts)}（新しい順）")
        navigation, token_ctx = [], {}
        if (notify_scope.interactive_enabled(cfg)
                and card["transport"] == notify_scope.active_transport(cfg)):
            _attachment_report_buttons(db, base, card, now, navigation, token_ctx, report_refs)

        def navigate(label, target, target_page=0):
            _private_button(db, base, card, now, navigation, token_ctx, "meds", label,
                            {"message_id": target, "page": target_page})

        if selected > 0:
            navigate("新しい投稿", posts[selected - 1])
        if selected + 1 < len(posts):
            navigate("古い投稿", posts[selected + 1])
        if view["page"] > 0:
            navigate("前の5件", mid, view["page"] - 1)
        if view["page"] + 1 < view["pages"]:
            navigate("次の5件", mid, view["page"] + 1)
        return {**base, "outcome": "applied", "action": "list", "list": view,
                "navigation": navigation, "token_ctx": token_ctx}
    elif action == "drugsearch":
        view = drug_search_view(db, cfg or {}, card["project_id"],
                                inputs["query"])
    else:
        raise ValueError("unknown_view_action")
    return {**base, "outcome": "applied", "action": "list", "list": view}


def _patient_search(db, base, card, inputs, params, cfg, now):
    import patient_search
    from notify_card_identity import inline_text, project_display_name, posted_time_label, room_url
    allowed = {'ephemeral', 'actor', 'origin_thread_id', 'query', 'cursor', 'source_ref', 'source_page'}
    if (set(params) - allowed or not positive(card['project_id'])
            or 'source_ref' in params and 'cursor' in params
            or 'source_page' in params and 'source_ref' not in params
            or inputs and set(inputs) != {'query'}):
        return {**base, 'outcome': 'rejected', 'error': 'action_not_applicable'}
    navigation, token_ctx = [], {}
    query = inputs.get('query', params.get('query'))
    if 'source_ref' in params:
        page = params.get('source_page', 0)
        if inputs or type(page) is not int or page < 0:
            return {**base, 'outcome': 'rejected', 'error': 'action_not_applicable'}
        try:
            source, missing = patient_search.read_source(db, card['project_id'], params['source_ref'], cfg=cfg), None
        except ValueError as exc:
            source, missing = None, str(exc)
        if missing == 'patient_scope_unavailable':
            return {**base, 'outcome': 'applied', 'action': 'body', 'title': '原資料を表示していません',
                    'body': SOURCE_SCOPE_UNAVAILABLE}
        _private_button(db, base, card, now, navigation, token_ctx, 'search', '検索結果に戻る',
                        {'query': query} if query else {})
        if source is None:
            return {**base, 'outcome': 'applied', 'action': 'body', 'title': '原資料の再確認',
                    'body': '原資料が更新されたか、現在の閲覧範囲では確認できません。検索し直してください。',
                    'navigation': navigation, 'token_ctx': token_ctx}
        total = max(1, (len(source['body_text']) + patient_search.SOURCE_PAGE_CHARS - 1)
                    // patient_search.SOURCE_PAGE_CHARS)
        if page >= total:
            return {**base, 'outcome': 'rejected', 'error': 'action_not_applicable'}
        for label, target in (('前の範囲', page - 1), ('次の範囲', page + 1)):
            if 0 <= target < total:
                _private_button(db, base, card, now, navigation, token_ctx, 'search', label,
                    {'query': query, 'source_ref': params['source_ref'], 'source_page': target})
        label = (f"投稿#{source['message_id']}" if source['source'] == 'chat' else
                 f"投稿#{source['parent_message_id']}の添付OCR {source['page']}ページ")
        name = inline_text(project_display_name(db, card['project_id']), 30)
        label += (f" — {'添付元 ' if source['source'] != 'chat' else ''}"
                  f"{posted_time_label(source.get('posted_at'))} "
                  f"{inline_text(source.get('profession'), 20) or '職種不明'}")
        title = f'👤 {name} — {label}' + (f'（{page + 1}/{total}）' if total > 1 else '')
        start = page * patient_search.SOURCE_PAGE_CHARS
        availability = ('\n原本ファイルはローカル未保存です。保存済みOCR本文を表示しています。'
                        if source.get('original_available') is False else '')
        return {**base, 'outcome': 'applied', 'action': 'body', 'title': title,
                'body': source['body_text'][start:start + patient_search.SOURCE_PAGE_CHARS]
                        + availability + (f'\n\nMCS: {link}' if (link := room_url(db, card['project_id'])) else ''),
                'navigation': navigation, 'token_ctx': token_ctx}
    if not query:
        return {**base, 'outcome': 'applied', 'action': 'search', 'modal': True,
                'params': {}, 'form': {'patient_label': inline_text(project_display_name(db, card['project_id']), 60)}}
    try:
        view = patient_search_view(db, card['project_id'], query, cfg=cfg, cursor=params.get('cursor'))
    except ValueError as exc:
        if str(exc) == 'patient_scope_unavailable':
            return {**base, 'outcome': 'applied', 'action': 'body', 'title': '原資料を検索していません',
                    'body': SEARCH_SCOPE_UNAVAILABLE}
        return {**base, 'outcome': 'applied', 'action': 'body', 'title': '検索条件を確認してください',
                'body': '検索語を入力してください。絞込みは 資料:投稿 または 資料:添付、'
                        '開始:YYYY-MM-DD、終了:YYYY-MM-DD、分類:服薬管理 などを指定できます。'}
    for number, item in enumerate(view['items'], 1):
        _private_button(db, base, card, now, navigation, token_ctx, 'search', f'{number} 原資料を開く',
                        {'query': query, 'source_ref': item.pop('source_ref')})
    if view['next_cursor'] is not None:
        _private_button(db, base, card, now, navigation, token_ctx, 'search', '続きを検索',
                        {'query': query, 'cursor': view['next_cursor']})
    _private_button(db, base, card, now, navigation, token_ctx, 'search', '🔎 条件を変える', {})
    _private_button(db, base, card, now, navigation, token_ctx, 'summary', '👤 患者情報', {})
    return {**base, 'outcome': 'applied', 'action': 'list', 'list': view,
            'navigation': navigation, 'token_ctx': token_ctx}


def _attachment_report_buttons(db, base, card, now, navigation, token_ctx, refs):
    """Use the same source pin for medication and original-page report entry points."""
    for ref in refs:
        pin = {key: ref[key] for key in ("message_id", "artifact_id", "source_key")}
        _private_button(db, base, card, now, navigation, token_ctx, "report",
                        f"添付#{ref['attachment_id']}・{ref['page']}ページの誤りを報告", {"extract_ref": pin})
        token_ctx[navigation[-1]["token"]]["context"] = {
            "project_id": card["project_id"], "extract_ref": pin,
            "target": f"親投稿 #{ref['message_id']} · 添付 #{ref['attachment_id']} · {ref['page']}ページ"}


def _private_button(db, base, card, now, navigation, token_ctx, action, label, params, *, need=None):
    """One clicker-only button of a private view; the token pins actor and card."""
    token = tokens.mint(db, card["card_id"], action, {
        **params, "ephemeral": True, "actor": base["actor"],
        "origin_thread_id": (base.get("origin") or {}).get("thread_id")}, need or {}, now)
    navigation.append({"id": action, "ui": "button", "label": label,
                       "style": "secondary", "token": token})
    token_ctx[token] = {"action": action, "card_key": card["card_key"],
        "kind": card["kind"], "project_id": card["project_id"],
        "channel_id": card["channel_id"], "team_id": card["team_id"],
        "message_id": card["message_id"], "actor": base["actor"], "ephemeral": True,
        **({"measurement_view": True} if params.get("section") == "measurements" else {})}


def _context_navigation(db, base, card, params, cfg, now, legacy, *, measurement=None):
    from notify_views import CONTEXT_ROLES, patient_context_list
    section, role, page = params.get("section", "background"), params.get("role", ""), params.get("page", 0)
    history = params.get("intervention_history", False)
    cursor = params.get("intervention_cursor")
    measurement_cursor = params.get("measurement_cursor")
    if (type(params.get("first_view", False)) is not bool or not isinstance(section, str) or section not in CONTEXT_SECTIONS
            or section == "measurements" and card["transport"] != "slack"
            or not isinstance(role, str) or role not in CONTEXT_ROLES
            or type(page) is not int or not 0 <= page <= 100000
            or type(history) is not bool or history and section != "previsit"
            or cursor is not None and (not history or not isinstance(cursor, dict))
            or measurement_cursor is not None and (section != "measurements" or not isinstance(measurement_cursor, dict))):
        return {**base, "outcome": "rejected", "error": "action_not_applicable"}
    identity = hashlib.sha256(canonical([base["actor"], card["transport"],
        card["channel_id"], card["team_id"]])).hexdigest()
    kind = "patient_context_view_checkpoint_v1"
    row = db.execute("SELECT artifact_id,content FROM artifacts WHERE kind=? AND project_id=? "
        "AND json_extract(meta,'$.viewer')=? ORDER BY artifact_id DESC LIMIT 1",
        (kind, card["project_id"], identity)).fetchone()
    saved = (loads_dict(row["content"]) or {}) if row else {}
    # A prompt resend of the last opening (same command, within the live window) keeps
    # that opening's baseline instead of advancing it: the receipt's processed_at is the
    # command's first use, so it cannot tell a later re-opening's resend apart.
    if ("since" not in params and saved.get("command_id") == base.get("command_id")
            and type(saved.get("at")) in (int, float) and 0 <= now - saved["at"] <= LIVE_RESULT_S
            and type(saved.get("since")) in (int, float)):
        params = {**params, "since": saved["since"], "first_view": saved.get("first_view") is True,
                  "_replay": True}
    if "since" in params:
        since, first_view = params["since"], params.get("first_view", False)
    elif "at" in saved:
        since, first_view = saved["at"], False
    else:
        # no earlier opening by this viewer: compare against the last 7 days, not nothing
        import patient_context_view
        since, first_view = patient_context_view.first_changes_baseline(now), True
    if type(since) not in (int, float) or not math.isfinite(since) or since < 0:
        return {**base, "outcome": "rejected", "error": "action_not_applicable"}
    if since == 0 and not first_view:
        # tokens and receipts from before the 7-day baseline carry since=0: read them as a first opening
        import patient_context_view
        since, first_view = patient_context_view.first_changes_baseline(now), True
    navigation, token_ctx = [], {}
    if "section" not in params:
        # The card's 🧾 keeps showing the existing summary; the context refresh views open from it.
        result = legacy()
        for target in ("background", "changes", "previsit", "replies", "discrepancies"):
            _private_button(db, base, card, now, navigation, token_ctx, "summary",
                            CONTEXT_SECTIONS[target], {"section": target, "page": 0, "role": "", "since": since, "first_view": first_view})
        _context_checkpoint(db, card, identity, row, params, now, since, base.get("command_id"), first_view)
        return {**result, "context_since": since, "context_first_view": first_view, "navigation": navigation, "token_ctx": token_ctx}
    try:
        view = patient_context_list(db, card["project_id"], section, cfg=cfg,
                                   since=since, now=now, role=role, page=page, first_view=first_view,
                                   **({"measurement": measurement} if section == "measurements" else {}),
                                   **({"intervention_history": True, "intervention_cursor": cursor}
                                      if history else {}))
    except ValueError as error:
        if history and str(error) in ("invalid_intervention_cursor", "intervention_cursor_source_changed",
                                      "intervention_cursor_revision_unavailable"):
            return {**base, "outcome": "rejected", "error": "intervention_cursor_changed"}
        raise

    def navigate(label, target=section, target_page=0, target_role=role, action="summary",
                 target_history=False, target_cursor=None, target_measurement_cursor=None):
        if action == 'search':
            _private_button(db, base, card, now, navigation, token_ctx, action, label, {})
            return
        _private_button(db, base, card, now, navigation, token_ctx, action, label,
                        {"section": target, "page": target_page, "role": target_role, "since": since,
                         "first_view": first_view,
                         **({"intervention_history": True, "intervention_cursor": target_cursor}
                            if target_history else {}),
                         **({"measurement_cursor": target_measurement_cursor}
                            if target_measurement_cursor is not None else {})})

    sections = [name for name in CONTEXT_SECTIONS if name != "measurements" or card["transport"] == "slack"]
    index = sections.index(section)
    for offset, arrow in ((-1, "← "), (1, "→ ")):
        target = sections[(index + offset) % len(sections)]
        navigate(arrow + CONTEXT_SECTIONS[target], target)
    if section == "background":
        roles = list(CONTEXT_ROLES)
        target = roles[(roles.index(role) + 1) % len(roles)]
        navigate("表示順: " + CONTEXT_ROLES[target], target_role=target)
    elif not (section == "previsit"
              and not history
              and view["page"] > 0 and view["page"] + 1 < view["pages"]):
        navigate("原文を検索", action="search")
    if view["page"]:
        navigate("前の8件", target_page=view["page"] - 1, target_history=history, target_cursor=cursor)
    if view["page"] + 1 < view["pages"]:
        navigate("次の8件", target_page=view["page"] + 1, target_history=history, target_cursor=cursor)
    if section == "previsit":
        if not history:
            navigate("介入の履歴を見る", target_history=True)
        elif (view["page"] + 1 == view["pages"]
              and view.get("intervention_next_cursor") is not None):
            navigate("さらに古い投稿を確認", target_history=True,
                     target_cursor=view["intervention_next_cursor"])
    if section == "measurements" and isinstance(measurement, dict) and measurement.get("next_cursor") is not None:
        navigate("次の記載を確認", target_measurement_cursor=measurement["next_cursor"])
    _context_checkpoint(db, card, identity, row, params, now)
    return {**base, "outcome": "applied", "action": "list", "list": view,
            "context_since": since, "context_first_view": first_view,
            "navigation": navigation, "token_ctx": token_ctx,
            **({"measurement_view": True} if section == "measurements" else {})}


def _context_checkpoint(db, card, identity, row, params, now, since=None, command_id=None, first_view=False):
    # Record viewing time only, never clinical acknowledgement. Tokens retain
    # the prior checkpoint throughout this private navigation session; the
    # opening's own baseline and command let a prompt resend reuse it.
    if params.get("ephemeral") or params.get("_replay"):
        return
    content = json.dumps({"at": now, **({"since": since, "command_id": command_id,
                                                    **({"first_view": True} if first_view else {})}
                                        if command_id and since is not None else {})})
    if row:
        db.execute("UPDATE artifacts SET content=? WHERE artifact_id=?", (content, row["artifact_id"]))
    else:
        db.execute("INSERT INTO artifacts(kind,project_id,content,meta,created_at) VALUES(?,?,?,?,?)",
                   ("patient_context_view_checkpoint_v1", card["project_id"], content,
                    json.dumps({"viewer": identity}), now))

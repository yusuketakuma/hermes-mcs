"""Apply card commands and private-view checkpoints atomically before publishing resulting renders."""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import sys
from pathlib import Path
import sqlite3
import time
import uuid

import notify_cards as cards
import notify_scope
import notify_spool
import notify_action_context as action_context
import notify_action_tokens as tokens
from mcs_util import canonical, payload_hash, positive
from mcs_util import loads_dict, safe_error_code
from notify_render import (anchor_keys, card_body_text, card_content, own_post,
                           parts_text, source_fingerprint)
from notify_scope import card_row, latest_signals, scope_matches
from notify_views import CONTEXT_SECTIONS
from notify_drug_views import drug_search_available, drug_search_view, meds_view
from notify_task_views import SEARCH_SCOPE_UNAVAILABLE, SOURCE_SCOPE_UNAVAILABLE, my_tasks_view, patient_search_view, unacked_view
from notify_patient_summary import patient_summary_text

# Live source text/prefill/navigation is never copied into durable receipts.
LIVE_RESULT_KEYS = frozenset({"body", "form", "list", "parts", "text",
                              "tasks", "token_ctx", "navigation"})

LIVE_RESULT_S = 3600

TASK_VIEW_LIMIT = 12          # 12 rows x <=2 buttons fit the 25-button ceiling


def _prepare_measurement(db, req, cfg, now):
    """Read the requested measurement page without holding the notification writer."""
    row = db.execute("SELECT card_id,action,params,expires_at FROM notification_action_tokens WHERE token=?",
                     (req.get("token"),)).fetchone()
    params = loads_dict(row["params"]) if row is not None else None
    if (row is None or row["action"] != "summary" or not isinstance(params, dict)
            or params.get("section") != "measurements"):
        return None
    card = card_row(db, row["card_id"])
    if (row["expires_at"] <= now or card is None or card["delivery_state"] == "revoked"
            or not positive(card.get("project_id")) or not scope_matches(card, req.get("origin"))
            or params.get("ephemeral") is not True or params.get("actor") != req.get("actor")):
        return None
    empty = {"project_id": card["project_id"], "outcome": "unknown", "reason": "measurement_unavailable",
             "items": [], "next_cursor": None, "source_complete": False, "relations": "not_assessed"}
    reader = None
    try:
        source = db.execute("PRAGMA database_list").fetchone()[2]
        if not source:
            return {"page": empty, "reader": None, "version": None}
        path = Path(source).resolve()
        stat = path.stat()
        identity = (stat.st_dev, stat.st_ino)
        reader = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)
        reader.row_factory = sqlite3.Row
        deadline = time.monotonic() + 2.0
        reader.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        version = reader.execute("PRAGMA data_version").fetchone()[0]
        reader.execute("BEGIN")
        reader.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        import measurement_reader

        def checkpoint():
            if time.monotonic() >= deadline:
                raise TimeoutError("measurement_deadline")

        page = measurement_reader.read_live_page(reader, card["project_id"], cfg=cfg,
                                                 cursor=params.get("measurement_cursor"), checkpoint=checkpoint,
                                                 now=now)
        checkpoint()
        stat = path.stat()
        if (stat.st_dev, stat.st_ino) != identity:
            raise ValueError("measurement_database_changed")
        reader.rollback()
        reader.set_progress_handler(None, 0)
        return {"page": page, "reader": reader, "version": version,
                "path": path, "identity": identity}
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError, RecursionError):
        if reader is not None:
            reader.close()
        return {"page": empty, "reader": None, "version": None}


def apply_notification(ledger, req, cfg, now=None) -> dict:
    """op='notification': a card action (page/ack/assign/defer). The
    token binds action+params+generations; the plugin's verified actor
    and the card's bound native scope are both re-checked here.

    Borrow the connection, own its transaction, and publish renders after commit.
    """
    db = cards.connection(ledger)
    now = time.time() if now is None else now
    command_id = req["command_id"]
    digest = payload_hash({k: v for k, v in req.items() if k not in ("request_id", "clicked_at")})
    specs = []
    prepared = _prepare_measurement(db, req, cfg, now)
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if prepared and prepared["reader"] is not None:
                try:
                    stat = prepared["path"].stat()
                    unchanged = ((stat.st_dev, stat.st_ino) == prepared["identity"]
                                 and prepared["reader"].execute("PRAGMA data_version").fetchone()[0]
                                 == prepared["version"])
                except (OSError, sqlite3.Error):
                    unchanged = False
                if not unchanged:
                    prepared["page"] = {**prepared["page"], "outcome": "unknown", "reason": "source_changed",
                                        "items": [], "next_cursor": None}
            old = db.execute(
                "SELECT payload_hash,receipt_json FROM command_receipts "
                "WHERE command_id=?", (command_id,)).fetchone()
            stored = None
            if old:
                stored = json.loads(old["receipt_json"])
                if old["payload_hash"] != digest:
                    return {"outcome": "rejected", "error": "command_id_conflict"}
            # Idempotent writes retain their original result, but authorization
            # and view responses are checked against live state on every click.
            receipt = _apply_notification_tx(db, req, cfg, now, specs, replay=stored,
                                             measurement=prepared["page"] if prepared else None)
            if old is None:
                # 📄 is view-only and every click recomputes the text live
                # (replay skips "body"), so the durable audit row keeps the
                # outcome but never a copy of the source text — a copy would
                # outlive the source's deletion. The caller's result still
                # carries the body for this one delivery.
                # the 📝 form's prefill/staff list is the same kind of live
                # view data — recomputed per click, never persisted
                kept = {k: v for k, v in receipt.items()
                        if k not in LIVE_RESULT_KEYS}
                db.execute(
                    "INSERT INTO command_receipts VALUES(?,?,?,?,?,?,?)",
                    (command_id, digest, receipt.get("project_id"),
                     None, receipt["outcome"], canonical(kept).decode(), now))
            cards.mark_snapshot_dirty(db)
    finally:
        if prepared and prepared["reader"] is not None:
            prepared["reader"].close()
    notify_spool.publish_committed(ledger, db, specs, now)
    return receipt


def _apply_notification_tx(db, req, cfg, now, specs, replay=None, measurement=None) -> dict:
    actor, token, origin = req["actor"], req["token"], req.get("origin")
    base = {"kind": "notification", "command_id": req["command_id"],
            "actor": actor, "origin": origin, "processed_at": now}
    tok = db.execute(
        "SELECT * FROM notification_action_tokens WHERE token=?",
        (token,)).fetchone()
    if tok is None:
        return {**base, "outcome": "rejected", "error": "unknown_token"}
    if tok["expires_at"] <= now:
        return {**base, "outcome": "rejected", "error": "token_expired"}
    card = card_row(db, tok["card_id"])
    if card is None:
        return {**base, "outcome": "rejected", "error": "card_missing"}
    base.update(card_id=card["card_id"], card_key=card["card_key"],
                project_id=card["project_id"],
                projects=[card["project_id"]] if card["project_id"]
                else _digest_projects(db, card))
    if not scope_matches(card, origin):
        return {**base, "outcome": "rejected", "error": "scope_mismatch"}
    action = tok["action"]
    try:
        tok_params = json.loads(tok["params"] or "{}")
    except (json.JSONDecodeError, TypeError):
        tok_params = {}
    if action in ("meds", "summary", "search", "report", "body") and tok_params.get("ephemeral"):
        if tok_params.get("actor") != actor:
            return {**base, "outcome": "rejected", "error": "actor_mismatch"}
        if card["transport"] == "discord" and (
                tok_params.get("origin_thread_id") != origin.get("thread_id")
                or (tok_params.get("origin_thread_id") is not None
                    and tok_params["origin_thread_id"] != card["thread_id"])):
            return {**base, "outcome": "rejected", "error": "origin_mismatch"}
    # Read-only patient views may start on a proven companion-thread
    # body post. A thread ID alone is not proof that this card rendered it.
    thread_drug_view = (
        card["transport"] == "discord" and action in ("meds", "drugsearch", "summary", "search")
        and card["thread_id"] is not None
        and card["thread_id"] == origin.get("thread_id")
        and db.execute(
            "SELECT 1 FROM notification_render_parts p "
            "JOIN notification_renders r USING(delivery_id) "
            "WHERE r.card_id=? AND p.kind='body_part' AND p.state='delivered' "
            "AND p.remote_id=? LIMIT 1",
            (card["card_id"], origin.get("message_id"))).fetchone() is not None)
    if card["message_id"] \
            and card["message_id"] != (origin or {}).get("message_id") \
            and not tok_params.get("ephemeral") and not thread_drug_view:
        # a delivered card's buttons live on its bound message — a token
        # arriving with another message's origin is being replayed in a
        # context that never rendered this card. Tokens minted for an
        # ephemeral surface (the 📋 task list's transition buttons)
        # declare "ephemeral": their binding is the token itself plus
        # the channel/project scope checked above, not the followup
        # message that carried the click.
        return {**base, "outcome": "rejected", "error": "origin_mismatch"}
    if action in tokens.WRITE_ACTIONS and (
            not notify_scope.interactive_enabled(cfg) or card["transport"] != notify_scope.active_transport(cfg)):
        return {**base, "outcome": "rejected", "error": "interactive_off"}
    if card["delivery_state"] == "revoked":
        return {**base, "outcome": "rejected", "error": "card_revoked"}
    if action in tokens.WRITE_ACTIONS - {"stamp", "stamp_press"} and (
            (tok["need_source_gen"] is not None
             and tok["need_source_gen"] != card["source_generation"])
            or (card["source_fp"] is not None
                and source_fingerprint(db, card) != card["source_fp"])):
        return {**base, "outcome": "rejected", "error": "stale_source",
                "hint": "refresh"}
    if replay is not None and action not in tokens.LIVE_VIEWS:
        return replay
    if action in ("prev", "next"):
        return _act_page(db, base, card, tok, tok_params, cfg, now, specs)
    if action == "body":
        return _act_body(db, base, card, tok, cfg=cfg, params=tok_params, now=now)
    if action in ("summary", "mytasks", "unacked", "search", "digest",
                  "meds", "drugsearch"):
        # A 🧾 click carries no input, so the same user's later clicks on one
        # card reuse its command_id: only a prompt resend is a replay.
        if (action == "summary" and replay is not None and "context_since" in replay
                and now - (replay.get("processed_at") or 0) <= LIVE_RESULT_S):
            tok_params = {**tok_params, "since": replay["context_since"],
                          "first_view": replay.get("context_first_view") is True, "_replay": True}
        return _act_view(db, base, card, action, req.get("input") or {}, now,
                         cfg, tok_params, measurement=measurement)
    if action == "tasks":
        # live view — requests anchored to the thread's messages, plus a
        # fresh transition token per reachable status minted in the same
        # tx so the plugin can answer with an actionable ephemeral list
        items, token_ctx = _thread_tasks(db, card, tok, now)
        return {**base, "outcome": "applied", "action": "tasks",
                "tasks": items, "token_ctx": token_ctx}
    if action == "task_status":
        return _act_task_status(db, base, card, tok, tok_params, cfg,
                                now, specs)
    if action == "ack":
        return _act_ack(db, base, req, card, tok, cfg, now, specs)
    if action == "assign":
        return _act_assign(db, base, card, tok, actor, cfg, now, specs)
    if action == "defer":
        # 保留 was retired — a button on an already-posted card answers
        # and refreshes that card to the current button set
        cards.issue_render(db, card["card_id"], cfg, now, specs, force=True)
        return {**base, "outcome": "rejected", "error": "action_retired"}
    # request/dismiss/report tokens authorize the plugin-side modal —
    # nothing is applied here; the human command itself arrives
    # separately as request.create/ops.signal_dismiss/
    # ops.extract_feedback with the full envelope. The
    # stored params go back to the caller so the plugin builds the modal
    # against what was rendered — user input never picks the target.
    if action == "report" and "extract_ref" in tok_params:
        import attachment_feedback
        ref = tok_params["extract_ref"]
        if (not isinstance(ref, dict) or attachment_feedback.target(
                db, {"project_id": card["project_id"], **ref}, cfg=cfg) is None):
            return {**base, "outcome": "rejected", "error": "extraction_changed"}
    if action in ("dismiss", "report"):
        return {**base, "outcome": "applied", "action": action,
                "modal": True, "params": tok_params}
    if action == "request":
        return {**base, "outcome": "applied", "action": action,
                "modal": True, "params": tok_params,
                "form": action_context.task_form(db, card)}
    if action == "stamp_press":
        return _stamp_press(db, base, card, actor, token, tok_params, cfg, now, req)
    if action == "stamp":
        import stamp_write
        form = stamp_write.form(db, card, cfg, actor, now, token)
        if form.get("error"):
            return {**base, "outcome": "rejected", "error": form["error"]}
        return {**base, "outcome": "applied", "action": "stamp", "modal": True,
                "params": {"token": token, "card_id": card["card_id"]}, "form": form}
    return {**base, "outcome": "rejected",
            "error": "action_not_applicable"}


STAMP_PRESS_REASON = "カードから直接操作"


def _stamp_press(db, base, card, actor, token, params, cfg, now, req) -> dict:
    """Build (never apply) the human stamp command of one card press.

    Like MCS's own row: the pressed stamp is added, or taken back when it is
    already the actor's own. The command reuses the receipt route of a
    confirmed form, so execution, readback and restore safety are unchanged."""
    import stamp_write
    form = stamp_write.form(db, card, cfg, actor, now, token)
    if form.get("error"):
        return {**base, "outcome": "rejected", "error": form["error"]}
    # The caller is re-authorized above (gate, operator, token, card) before
    # a retried or double-tapped press replays its first answer.
    command_id = _stamp_command_id(req["command_id"])
    old = db.execute("SELECT receipt_json FROM command_receipts WHERE command_id=?",
                     (command_id,)).fetchone()
    if old:
        # A replay answers what execution concluded, not only the admission.
        out = stamp_write.receipt_result(json.loads(old[0]))
        return {**base, "outcome": out.get("outcome"), "error": out.get("error"),
                "action": "stamp_press", "stamp_op": out.get("stamp_op"),
                "stamp_command_id": command_id,
                **{k: out[k] for k in ("stamp_state", "stamp_error") if out.get(k) is not None}}
    post = next((p for p in form["posts"] if p["message_id"] == params.get("message_id")), None)
    kind, op = params.get("kind"), params.get("op")
    if post is None or kind not in dict(form["types"]) or op not in ("add", "cancel"):
        return {**base, "outcome": "rejected", "error": "stamp_target_invalid"}
    own = post["own"]
    if own["state"] == "pending":
        return {**base, "outcome": "rejected", "error": "stamp_result_unknown"}
    if own["state"] != "observed":
        return {**base, "outcome": "rejected", "error": "stamp_observation_required"}
    # The press means what the card showed: if the own stamp changed since the
    # render, an add would become a cancel (or back), so it is refused instead.
    if own["type"] != params.get("own") or (op == "cancel") != (own["type"] == kind):
        return {**base, "outcome": "rejected", "error": "stamp_own_changed"}
    # The intent ages from the host-recorded click, never from when the runner got to it.
    clicked = req.get("clicked_at")
    if type(clicked) not in (int, float) or not math.isfinite(clicked) or clicked <= 0:
        return {**base, "outcome": "rejected", "error": "stamp_intent_expired"}
    command = {"version": 1, "cmd": "ops.mcs_reaction", "command_id": command_id,
               "actor": actor, "human_confirmed": True, "reason": STAMP_PRESS_REASON,
               "project_id": form["project_id"], "card_id": form["card_id"], "token": token,
               "message_id": post["message_id"], "source_hash": post["source_hash"],
               "form_hash": form["form_hash"], "mcs_user_id": form["mcs_user_id"],
               "expected_own": {"type": own["type"], "observed_at": own["observed_at"]},
               "op": op, "confirmed_at": clicked}
    if op == "add":
        command["reaction_type"] = kind
    return {**base, "outcome": "applied", "action": "stamp_press", "stamp_command": command}


def stamp_press(ledger, req, cfg, root, now, apply_human):
    """op='notification' on a stamp_press token -> its human stamp command, or None.

    The click checks (token, scope, origin, gate, freshness) run read-only;
    ``apply_human`` then applies the command through the human command path."""
    db = cards.connection(ledger)
    tok = db.execute("SELECT action FROM notification_action_tokens WHERE token=?",
                     (req.get("token"),)).fetchone()
    if tok is None or tok["action"] != "stamp_press":
        return None
    now = time.time() if now is None else now
    with db:
        db.execute("BEGIN")
        built = _apply_notification_tx(db, req, cfg, now, [], replay=None)
    if built.get("outcome") != "applied" or "stamp_command" not in built:
        return _await_result(db, built, req)   # refused, or the replay of the first press
    command = built.pop("stamp_command")
    out = apply_human(command)
    # The press answers once; the card shows the MCS-confirmed state after readback.
    return _await_result(db, {**built, "outcome": out.get("outcome"), "error": out.get("error"),
                              "stamp_op": command["op"], "stamp_command_id": command["command_id"],
                              **({"stamp_state": out["stamp_state"]} if out.get("stamp_state") else {})}, req)


def _await_result(db, result, req):
    """A queued press keeps its followup waiting only once execution will answer this click."""
    import stamp_write
    if result.get("stamp_state") == "queued" and not stamp_write.watch_result(
            db, result.get("stamp_command_id"), req.get("request_id")):
        result = {k: v for k, v in result.items() if k != "stamp_state"}
    return result


def _stamp_command_id(click_command_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "mcs-stamp-press:" + click_command_id))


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
                                 allowed=inputs.get("projects"), now=now)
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
        view = meds_view(db, card["project_id"], mid,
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
    from notify_render import inline_text, project_display_name, posted_time_label, room_url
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


def _act_page(db, base, card, tok, tok_params, cfg, now, specs) -> dict:
    if tok["need_ui_rev"] is not None \
            and tok["need_ui_rev"] != card["ui_revision"]:
        return {**base, "outcome": "rejected", "error": "stale_ui",
                "hint": "refresh"}
    page = tok_params.get("page")
    content = card_content(db, card, cfg=cfg)
    if type(page) is not int or not 0 <= page < content["pages"]:
        return {**base, "outcome": "rejected", "error": "bad_page"}
    db.execute(
        "UPDATE notification_cards SET ui_state=?,ui_revision=?,"
        "updated_at=? WHERE card_id=?",
        (json.dumps({"page": page}), card["ui_revision"] + 1,
         now, card["card_id"]))
    # a nav consumes the old tokens — issue the next render so the
    # card actually changes page and carries fresh ui_rev tokens
    # (§2: view操作は適用後に新revision/token)
    new_render = cards.issue_render(db, card["card_id"], cfg, now, specs)
    return {**base, "outcome": "applied", "action": "page",
            "page": page, "delivery_id": new_render}


def _act_body(db, base, card, tok, *, cfg=None, params=None, now=None) -> dict:
    # view-only: answer with the untruncated text of the shown set
    # the click's manifest froze — no state change, no re-render
    man = db.execute(
        "SELECT * FROM notification_view_manifests "
        "WHERE manifest_id=? AND card_id=?",
        (tok["need_manifest_id"], card["card_id"])).fetchone()
    if man is None or man["invalidated"]:
        return {**base, "outcome": "rejected",
                "error": "manifest_invalid"}
    params = params or {}
    now = time.time() if now is None else now
    navigation, token_ctx = [], {}
    can_report = (isinstance(cfg, dict) and card['kind'] == 'thread' and positive(card['project_id'])
                  and notify_scope.interactive_enabled(cfg)
                  and card['transport'] == notify_scope.active_transport(cfg)
                  and isinstance((cfg or {}).get('attachment_ocr'), dict)
                  and cfg['attachment_ocr'].get('enabled') is True)
    mids = []
    if can_report:
        try:
            shown = json.loads(man['shown'] or '[]')
        except (ValueError, TypeError):
            shown = []
        if not isinstance(shown, list) or any(not positive(mid) for mid in shown):
            return {**base, 'outcome': 'rejected', 'error': 'manifest_invalid'}
        own = own_post(card)
        mids = [row[0] for row in db.execute("SELECT message_id FROM messages WHERE project_id=? "
            "AND body_state IS NOT 'deleted' AND (message_id=? OR parent_id=?) "
            "AND message_id IN (SELECT value FROM json_each(?)) AND (? IS NULL OR message_id=?) "
            "ORDER BY message_id", (card['project_id'], card['root_message_id'], card['root_message_id'],
                                     json.dumps(shown), own, own))]
        can_report = bool(mids) and db.execute('SELECT 1 FROM attachments WHERE state IN '
            "('downloaded','pruned') AND message_id IN (SELECT value FROM json_each(?)) LIMIT 1",
            (json.dumps(mids),)).fetchone() is not None
    if params.get('section') == 'ocr':
        if not can_report:
            return {**base, 'outcome': 'rejected', 'error': 'action_not_applicable'}
        from notify_drug_views import attachment_report_view
        refs = []
        try:
            view = attachment_report_view(db, card['project_id'], mids, cfg=cfg,
                                          cursor=params.get('cursor'), report_refs=refs)
        except ValueError:
            return {**base, 'outcome': 'rejected', 'error': 'action_not_applicable'}
        _attachment_report_buttons(db, base, card, now, navigation, token_ctx, refs)
        for label, key in (('前の5ページ', 'prev_cursor'), ('次の5ページ', 'next_cursor')):
            if view[key] is not None:
                _private_button(db, base, card, now, navigation, token_ctx, 'body', label,
                    {'section': 'ocr', 'cursor': view[key]}, need={'manifest_id': man['manifest_id']})
        _private_button(db, base, card, now, navigation, token_ctx, 'body', '本文に戻る', {},
                        need={'manifest_id': man['manifest_id']})
        return {**base, 'outcome': 'applied', 'action': 'list', 'list': view,
                'navigation': navigation, 'token_ctx': token_ctx}
    title, body_text = card_body_text(db, card, man, cfg=cfg)
    if can_report:
        _private_button(db, base, card, now, navigation, token_ctx, 'body', '添付の解析ページを確認',
                        {'section': 'ocr'}, need={'manifest_id': man['manifest_id']})
    return {**base, "outcome": "applied", "action": "body", "title": title, "body": body_text,
            **({'navigation': navigation, 'token_ctx': token_ctx} if navigation else {})}


def _act_task_status(db, base, card, tok, tok_params, cfg, now,
                     specs) -> dict:
    rid, to = tok_params.get("request_id"), tok_params.get("status")
    row = (db.execute(
        "SELECT * FROM requests WHERE request_id=? AND project_id=?",
        (rid, card["project_id"])).fetchone()
        if positive(rid) else None)
    own = own_post(card)
    if row is None or to not in ("in_progress", "done") \
            or (own is not None and row["source_message_id"] != own):
        return {**base, "outcome": "rejected",
                "error": "request_not_found"}
    if tok["need_request_rev"] is not None \
            and tok["need_request_rev"] != row["revision"]:
        return {**base, "outcome": "rejected",
                "error": "stale_task", "hint": "tasks"}
    if row["status"] == to:
        return {**base, "outcome": "applied", "action": "task_status",
                "request_id": rid, "status": to, "absorbed": True,
                "title": row["title"]}
    if row["status"] not in ("open", "in_progress"):
        return {**base, "outcome": "rejected",
                "error": "request_not_open"}
    cur = db.execute(
        "UPDATE requests SET status=?,revision=revision+1,"
        "updated_at=? WHERE request_id=? AND revision=?",
        (to, now, rid, row["revision"]))
    if cur.rowcount != 1:
        # raced transition — answer against what actually landed
        again = db.execute(
            "SELECT status FROM requests WHERE request_id=?",
            (rid,)).fetchone()
        if again and again["status"] == to:
            return {**base, "outcome": "applied",
                    "action": "task_status", "request_id": rid,
                    "status": to, "absorbed": True,
                    "title": row["title"]}
        return {**base, "outcome": "rejected",
                "error": "stale_task", "hint": "tasks"}
    # Refresh the cards that actually display this task, including an older
    # collecting card. Stay inside the caller's borrowed-DB transaction.
    new_render = None
    for affected in db.execute(
            "SELECT * FROM notification_cards WHERE kind='thread' "
            "AND project_id=? AND root_message_id=? AND delivery_state!='revoked'",
            (card["project_id"], card["root_message_id"])).fetchall():
        if own_post(affected) not in (None, row["source_message_id"]):
            continue
        rendered = cards.issue_render(db, affected["card_id"], cfg, now, specs)
        if affected["card_id"] == card["card_id"]:
            new_render = rendered
    return {**base, "outcome": "applied", "action": "task_status",
            "request_id": rid, "status": to, "title": row["title"],
            "revision": row["revision"] + 1, "delivery_id": new_render}


def _act_ack(db, base, req, card, tok, cfg, now, specs) -> dict:
    mid = tok["need_manifest_id"]
    man = db.execute(
        "SELECT * FROM notification_view_manifests "
        "WHERE manifest_id=? AND card_id=?",
        (mid, card["card_id"])).fetchone()
    if man is None or man["invalidated"]:
        return {**base, "outcome": "rejected",
                "error": "manifest_invalid"}
    # toggle: an actor whose ack already covers this content (same
    # source generation + shown set) withdraws it — unless the ack is
    # newer than the button clicked, i.e. a double tap on the stale face
    mine = db.execute(
        """SELECT a.ack_id, a.created_at FROM notification_acknowledgements a
           JOIN notification_view_manifests m
             ON m.manifest_id=a.manifest_id
           WHERE a.card_id=? AND a.actor=? AND a.withdrawn_at IS NULL
             AND m.source_generation=? AND m.shown=?""",
        (card["card_id"], base["actor"], man["source_generation"],
         man["shown"])).fetchall()
    if any(r["created_at"] > tok["created_at"] for r in mine):
        return {**base, "outcome": "applied", "action": "ack",
                "absorbed": True, "manifest_id": mid}
    if mine:
        db.execute(
            "UPDATE notification_acknowledgements SET withdrawn_at=? "
            "WHERE ack_id IN (" + ",".join("?" * len(mine)) + ")",
            [now, *(r["ack_id"] for r in mine)])
        new_render = cards.issue_render(db, card["card_id"], cfg, now, specs)
        return {**base, "outcome": "applied", "action": "ack",
                "withdrawn": True, "manifest_id": mid,
                "delivery_id": new_render}
    db.execute(
        "INSERT INTO notification_acknowledgements("
        "card_id,manifest_id,actor,command_id,receipt_ref,created_at)"
        " VALUES(?,?,?,?,?,?)",
        (card["card_id"], mid, base["actor"], req["command_id"],
         req["command_id"], now))
    shown = json.loads(man["shown"] or "[]")
    # the footer now shows the ack — re-render immediately like a
    # nav click, not at the next sweep (§2: applied state must show
    # in the card itself within the interaction budget)
    new_render = cards.issue_render(db, card["card_id"], cfg, now, specs)
    return {**base, "outcome": "applied", "action": "ack",
            "manifest_id": mid, "shown": shown,
            "delivery_id": new_render}


def _act_assign(db, base, card, tok, actor, cfg, now, specs) -> dict:
    tri = db.execute("SELECT state,owner,updated_at FROM notification_triage"
                     " WHERE card_id=?", (card["card_id"],)).fetchone()
    if tri and tri["state"] == "assigned" and tri["owner"] == actor:
        if (tri["updated_at"] or 0) > tok["created_at"]:
            # double tap on the face that predates this assignment
            return {**base, "outcome": "applied", "action": "assign",
                    "owner": actor, "absorbed": True}
        # the owner taps 担当中 — release back to open
        db.execute(
            "UPDATE notification_triage SET owner=NULL,state='open',"
            "revision=revision+1,last_actor=?,updated_at=? "
            "WHERE card_id=?", (actor, now, card["card_id"]))
        new_render = cards.issue_render(db, card["card_id"], cfg, now, specs)
        return {**base, "outcome": "applied", "action": "assign",
                "owner": None, "released": True, "delivery_id": new_render}
    if tri and tri["owner"] != actor \
            and (tri["updated_at"] or 0) > tok["created_at"]:
        # the owner changed after this face was minted — a takeover must
        # be intentional, from a face that shows the current owner
        return {**base, "outcome": "rejected", "error": "stale_ui",
                "hint": "refresh"}
    # unassigned, or another member takes over
    db.execute(
        """INSERT INTO notification_triage(
             card_id,owner,defer_until,state,revision,last_actor,
             updated_at) VALUES(?,?,NULL,'assigned',1,?,?)
           ON CONFLICT(card_id) DO UPDATE SET
             owner=excluded.owner,defer_until=NULL,state='assigned',
             revision=revision+1,last_actor=excluded.last_actor,
             updated_at=excluded.updated_at""",
        (card["card_id"], actor, actor, now))
    new_render = cards.issue_render(db, card["card_id"], cfg, now, specs)
    return {**base, "outcome": "applied", "action": "assign",
            "owner": actor, "delivery_id": new_render}


def _thread_tasks(db, card, tok, now):
    """The thread card's live task list — requests anchored to the
    thread's own messages — with one transition token per reachable
    status. Each token pins the request's revision so a stale view
    cannot overwrite a concurrent update."""
    if card["kind"] != "thread" or not positive(card["root_message_id"]) \
            or not positive(card["project_id"]):
        return [], {}
    rows = db.execute(
        """SELECT request_id,title,status,assignee,due_date,revision
           FROM requests WHERE project_id=? AND status!='cancelled'
           AND source_message_id IN (
             SELECT message_id FROM messages
             WHERE (message_id=? OR parent_id=?) AND (? IS NULL OR message_id=?))
           ORDER BY CASE status WHEN 'open' THEN 0
                    WHEN 'in_progress' THEN 1 ELSE 2 END,
                    due_date IS NULL, due_date, request_id
           LIMIT ?""",
        (card["project_id"], card["root_message_id"],
         card["root_message_id"], own_post(card), own_post(card),
         TASK_VIEW_LIMIT)).fetchall()
    need = {"source_gen": tok["need_source_gen"],
            "manifest_id": tok["need_manifest_id"],
            "ui_rev": tok["need_ui_rev"]}
    items, token_ctx = [], {}
    for r in rows:
        transitions = {}
        for to, label in (("in_progress", "⏳ 対応中"), ("done", "✅ 完了")):
            if r["status"] == "done" \
                    or (to == "in_progress" and r["status"] == "in_progress"):
                continue
            t = tokens.mint(
                db, card["card_id"], "task_status",
                {"request_id": r["request_id"], "status": to,
                 "ephemeral": True},
                {**need, "request_rev": r["revision"]}, now)
            transitions[to] = {"token": t, "label": label}
            token_ctx[t] = {"action": "task_status",
                            "card_key": card["card_key"],
                            "kind": card["kind"],
                            "project_id": card["project_id"]}
        items.append({**dict(r), "transitions": transitions})
    return items, token_ctx


def _digest_projects(db, card) -> list:
    keys = anchor_keys(card)
    sigs = latest_signals(db, keys)
    return sorted({s["content"].get("project_id") for s in sigs.values()
                   if positive(s["content"].get("project_id"))})


def _origin_card(db, origin):
    """A card is identified by its bound Discord location — never by an
    actor-supplied card_key alone."""
    if not isinstance(origin, dict):
        return None
    mid, ch, app = (origin.get("message_id"), origin.get("channel_id"),
                    origin.get("application_id"))
    if not all(isinstance(v, str) and v for v in (mid, ch, app)):
        return None
    row = db.execute(
        "SELECT * FROM notification_cards WHERE message_id=? "
        "AND channel_id=? AND application_id=? AND transport=? "
        "AND (transport='discord' OR (profile=? AND team_id=?))",
        (mid, ch, app, origin.get("transport", "discord"),
         origin.get("profile"), origin.get("team_id"))).fetchone()
    if row:
        return dict(row)
    if origin.get("transport", "discord") != "discord" \
            or not isinstance(origin.get("thread_id"), str) or not origin["thread_id"]:
        return None
    # A lost thread-button registry may refresh only the card whose
    # durable receipt proves this exact body post and thread belong to it.
    rows = db.execute(
        "SELECT DISTINCT c.* FROM notification_cards c "
        "JOIN notification_renders r ON r.card_id=c.card_id "
        "JOIN notification_render_parts p USING(delivery_id) "
        "WHERE c.transport='discord' AND c.thread_id=? "
        "AND c.channel_id=? AND c.application_id=? "
        "AND p.kind='body_part' AND p.state='delivered' AND p.remote_id=? "
        "LIMIT 2", (origin["thread_id"], ch, app, mid)).fetchall()
    return dict(rows[0]) if len(rows) == 1 else None


def apply_refresh(ledger, req, cfg, now=None) -> dict:
    """op='refresh': self-heal re-render driven by a verified native
    origin (message/channel/application), never a bare card_key.

    Borrow the connection; commit the receipt/render before publishing files.
    """
    db = cards.connection(ledger)
    now = time.time() if now is None else now
    command_id = req["command_id"]
    specs = []
    with db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT payload_hash,receipt_json FROM command_receipts "
            "WHERE command_id=?", (command_id,)).fetchone()
        if old:
            stored = json.loads(old["receipt_json"])
            if old["payload_hash"] != payload_hash(req):
                return {"outcome": "rejected", "error": "command_id_conflict"}
            return stored
        card = _origin_card(db, req.get("origin"))
        if card is None:
            receipt = {"kind": "refresh", "command_id": command_id,
                       "actor": req["actor"], "origin": req.get("origin"),
                       "outcome": "rejected", "error": "card_not_found",
                       "processed_at": now}
        elif not scope_matches(card, req.get("origin") or {}):
            receipt = {"kind": "refresh", "command_id": command_id,
                       "actor": req["actor"], "origin": req.get("origin"),
                       "outcome": "rejected", "error": "scope_mismatch",
                       "processed_at": now}
        elif card["delivery_state"] == "revoked":
            # a refresh on a revoked card must not mint another revoke
            # render — the revocation stands until a new intent arrives
            receipt = {"kind": "refresh", "command_id": command_id,
                       "actor": req["actor"], "origin": req.get("origin"),
                       "card_id": card["card_id"],
                       "project_id": card["project_id"],
                       "outcome": "rejected", "error": "card_revoked",
                       "processed_at": now}
        else:
            cards.issue_render(db, card["card_id"], cfg, now, specs,
                          force=True)
            receipt = {"kind": "refresh", "command_id": command_id,
                       "actor": req["actor"], "origin": req.get("origin"),
                       "card_id": card["card_id"],
                       "project_id": card["project_id"],
                       "outcome": "applied", "processed_at": now,
                       "projects": ([card["project_id"]]
                                    if card["project_id"]
                                    else _digest_projects(db, card))}
        db.execute(
            "INSERT INTO command_receipts VALUES(?,?,?,?,?,?,?)",
            (command_id, payload_hash(req), receipt.get("project_id"),
             None, receipt["outcome"], canonical(receipt).decode(), now))
        cards.mark_snapshot_dirty(db)
    notify_spool.publish_committed(ledger, db, specs, now)
    return receipt

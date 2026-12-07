"""通知イベントを送信用の本文と添付ファイル一覧へ整形する。"""

import json
import os
import re
from contextvars import ContextVar
import initial_import_state
import notify_sender
import signal_notices
import signal_store
import semantic_send_gate
import semantic_render
import structured_view
from mcs_util import file_sha256, html_to_text
from mcs_util import positive
from notify_render import SECTION_RULE, live_notification_rows, thread_stamp_row
from notify_preview import extraction_failed
from notify_signal_text import signal_evidence
from notify_card_identity import project_display_name, project_identity
import clinical_urgency
from notify_system_text import _system_event_text


_NO_RENDER_CONFIG = object()


_RENDER_CONFIG = ContextVar("notify_render_config", default=_NO_RENDER_CONFIG)


# Per-notification file caps; oversized files stay local-only and are
# noted in the text instead of failing the whole send.
_MAX_FILES = 10


_MAX_FILES_BYTES = 23 * 1024 * 1024


def _attachments_map(ledger, mids: list[int]) -> dict:
    """message_id -> attachment rows (all states) for 📎 markers + files."""
    if not mids:
        return {}
    q = ("SELECT attachment_id,message_id,file_id,name,state,local_path,"
         "bytes,sha256 "
         f"FROM attachments WHERE message_id IN ({','.join('?' * len(mids))}) "
         "AND state != 'withdrawn' ORDER BY attachment_id")
    out: dict[int, list] = {}
    for r in ledger.db.execute(q, mids):
        out.setdefault(r["message_id"], []).append(r)
    return out


def _collect_files(att_map: dict, order: list[int],
                   skipped: dict | None = None) -> list[tuple[str, str]]:
    """Downloaded attachment (filename, local_path) pairs for upload —
    message order, max _MAX_FILES, each <= notify_sender.MAX_FILE_BYTES. A downloaded
    file left out (caps, missing, unverifiable) is recorded in
    ``skipped`` as attachment_id -> text marker so the notice can say
    it was not sent instead of listing it as attached."""
    files = []
    total = 0

    def skip(a, why):
        if skipped is not None:
            skipped[a["attachment_id"]] = why

    for mid in order:
        for a in att_map.get(mid, []):
            if a["state"] != "downloaded":
                continue
            if len(files) >= _MAX_FILES:
                skip(a, "件数上限·未送信")
                continue
            if not a["local_path"] or not os.path.exists(a["local_path"]):
                skip(a, "未送信")
                continue
            try:
                size = os.path.getsize(a["local_path"])
            except OSError:
                skip(a, "未送信")
                continue
            if size > notify_sender.MAX_FILE_BYTES:
                skip(a, "25MB超·未送信")
                continue
            if total + size > _MAX_FILES_BYTES:
                skip(a, "容量上限·未送信")
                continue
            if not a["sha256"]:
                skip(a, "未送信")
                continue
            try:
                digest = file_sha256(a["local_path"])
            except OSError:
                skip(a, "未送信")
                continue
            if digest != a["sha256"]:
                skip(a, "未送信")
                continue
            fname = os.path.basename(str(a["name"] or a["file_id"] or "file"))
            # every control char too: LINE WORKS rejects them and the whole notice stalls
            fname = re.sub(r'[\x00-\x1f\x7f"\\]', "_", fname) or "file"
            files.append((fname[:150], a["local_path"]))
            total += size
    return files


def _signal_text(ledger, payload: dict, latest: dict):
    """Render a review-candidate signal notice for delivery.

    The outbox payload keeps its frozen shape (ids + fixed note, never
    message bodies). At send time we resolve display context from the
    ledger: the patient's name into the location line, and the latest
    triggering mention (sender/time/snippet) as a quote so the notice
    says WHO and WHAT without a manual lookup. Degrades silently — a
    missing patient row or a deleted message never fails the send.
    """
    text = payload.get("text")
    if not isinstance(text, str) or not text:
        return text
    lines = text.split("\n")
    pid = payload.get("project_id")
    if type(pid) is int and len(lines) > 1:
        name = project_display_name(ledger.db, pid, sqlite_id=True)
        if name:
            lines[1] = f"{name}（{lines[1]}）"
        _, m = signal_evidence(ledger.db, {**latest, "project_id": pid})
        if m and m["body_state"] != "deleted" and m["body_text"]:
            snippet = " ".join(str(m["body_text"]).split())[:120]
            lines.append(
                f"最新言及 {m['posted_at'] or '?'} "
                f"{m['sender_name'] or '?'}: {snippet}")
        lines.append(f"確認: /mcs {{\"op\":\"timeline\",\"project_id\":{pid}}}")
    return "\n".join(lines)


def _signal_unit_text(ledger, sigs: list[dict]):
    """Render ONE review unit for delivery — a single signal, or a
    merged same-post med_change group. Display context (patient name,
    latest-mention quote, timeline link) is resolved at send time."""
    latest = sigs[0]
    merged = (signal_notices.med_followup_group_notice(sigs)
              if len(sigs) > 1 else None)
    if len(sigs) > 1 and merged is None:
        # a unit that cannot render merged must still show EVERY
        # member — never silently collapse to the first signal
        return "\n\n".join(_signal_unit_text(ledger, [s])
                           for s in sigs)
    sig_view = latest
    if merged is not None:
        mids = sorted({m for s in sigs
                       for m in ((s.get("evidence") or {})
                                 .get("message_ids") or [])
                       if type(m) is int})
        sig_view = {"evidence": {"message_ids": mids}}
    text = _signal_text(
        ledger,
        {"text": merged or signal_notices.signal_notice_text(latest),
         "project_id": latest.get("project_id")},
        sig_view)
    mid, message = signal_evidence(
        ledger.db, {**sig_view, "project_id": latest.get("project_id")})
    urgency = (clinical_urgency.message_urgency(ledger.db, mid)
               if message is not None and mid is not None else None)
    if urgency:
        suffix = (structured_view.urgency_qc_suffix(ledger.db, mid)
                  if urgency == "llm" else "")
        head, sep, tail = text.partition("\n")
        text = (f"{head} — {structured_view.URGENCY_LABEL_PLAIN[urgency]}"
                f"{suffix}{sep}{tail}")
    return text


def _signal_notice_text(ledger, payload: dict, config) -> str:
    """Review-candidate notice: resolve the current explanation/evidence.
    Last-moment gates like semantic_notice: the flag may have been
    turned off, or the signal may have resolved while queued —
    both are terminal drops, not retries."""
    import notify_scope
    if not notify_scope.signals_notify(config()):
        raise semantic_send_gate.StaleSend("signals_notify_disabled")
    # Member keys: a merged same-post med intent carries
    # signal_keys[]; a legacy/single intent carries signal_key.
    skeys = payload.get("signal_keys")
    keys = ([k for k in skeys if type(k) is str and k]
            if isinstance(skeys, list) else [])
    skey = payload.get("signal_key")
    if not keys and type(skey) is str and skey:
        keys = [skey]
    # a member that resolved while queued drops out of a merged
    # notice; only a fully-resolved group cancels the send. Digest
    # payloads carry project_id=None, so the per-event archived
    # gate in flush() can't see them — members of an archived
    # patient drop out here instead.
    open_sigs = [s for _, s in signal_store.open_signal_rows(
        ledger.db, keys)
        if not (s.get("project_id")
                and ledger.is_archived(s["project_id"]))]
    if not open_sigs:
        raise semantic_send_gate.StaleSend("signal_not_open")
    # Rebuild text at send time: notes can change while evidence
    # IDs stay the same, a digest re-groups its live members, and a
    # merged med notice shrinks to whoever is still open.
    if payload.get("digest") is True:
        units = signal_notices.sig_units(
            [(signal_notices.med_group_key(s), s) for s in open_sigs])
        parts = [_signal_unit_text(ledger, us) for us in units]
        text = (f"[MCS] アラートダイジェスト"
                f"（{len(open_sigs)}件）\n\n" + "\n\n".join(parts))
    else:
        text = _signal_unit_text(ledger, open_sigs)
    if not isinstance(text, str) or not text:
        raise ValueError("payload_invalid")
    return text


def _followup_files(ledger, payload: dict, project_id):
    """a body notice went out before this file downloaded — deliver
    just the file now (F11). If the file is no longer sendable
    (pruned/withdrawn/never finished) the intent is terminal."""
    aid = payload.get("attachment_id")
    if not positive(aid):
        raise ValueError("payload_invalid")
    a = ledger.db.execute(
        "SELECT a.message_id,a.file_id,a.name,a.state,a.local_path,a.bytes,a.sha256,m.project_id"
        " FROM attachments a JOIN messages m ON m.message_id=a.message_id"
        " WHERE a.attachment_id=? AND m.body_state IS NOT 'deleted'"
        " AND (? IS NULL OR m.project_id=?)",
        (aid, project_id, project_id)).fetchone()
    if not a or a["state"] != "downloaded" or not a["local_path"]:
        raise semantic_send_gate.StaleSend("attachment_not_ready")
    if initial_import_state.quiet_notification_ids(ledger.db, a["project_id"], [a["message_id"]]):
        raise semantic_send_gate.StaleSend("initial_history")
    # a card's part journal already owns this file (planned, sent or
    # uncertain) — a second send would duplicate it. Held parts never
    # send; their thread failure re-queues this followup instead.
    if ledger.db.execute(
            "SELECT 1 FROM notification_render_parts WHERE attachment_id=?"
            " AND kind='attachment_part'"
            " AND state IN ('pending','delivered','unknown') LIMIT 1",
            (aid,)).fetchone():
        raise semantic_send_gate.StaleSend("attachment_in_card_parts")
    files = _collect_files({a["message_id"]: [a]}, [a["message_id"]])
    if not files:
        raise semantic_send_gate.StaleSend("attachment_unsendable")
    import notify_preview
    preview = notify_preview.notification_preview(
        ledger.db, {"kind": "thread", "project_id": a["project_id"]},
        {"shown": [a["message_id"]]})
    return (f"{preview}\n[MCS] 添付ファイル（後送）\n{a['name'] or 'file'}"), files


def format_event(ledger, ev, config) -> tuple[str, list[tuple[str, str]]]:
    """Returns (content, files). files = [(filename, local_path)] to upload."""
    try:
        payload = json.loads(ev["payload"])
    except (ValueError, TypeError, RecursionError) as e:
        raise ValueError("payload_invalid") from e
    if not isinstance(payload, dict):
        raise ValueError("payload_invalid")
    if ev["kind"] in notify_sender.SYSTEM_ALERT_KINDS:
        import alert_recovery
        # without a ledger (a preview) recovery cannot be proven: the alert is not suppressed
        reason = (alert_recovery.suppression_reason(ledger.db, ev)
                  if ledger is not None else None)
        if reason is not None:
            raise semantic_send_gate.StaleSend(reason)
        return _system_event_text(ev["kind"], payload), []
    if ev["kind"] == "daily_digest":
        # frozen at enqueue (ids and counts only); turning the digest
        # off drops a still-queued one instead of sending it late
        import notify_digest
        if notify_digest.settings(config()) is None:
            raise semantic_send_gate.StaleSend("daily_digest_disabled")
        if ledger.db.execute(
                "SELECT 1 FROM notify_outbox WHERE kind='daily_digest' "
                "AND event_id>?", (ev["event_id"],)).fetchone():
            # a newer day exists — an old summary is never sent late
            raise semantic_send_gate.StaleSend("daily_digest_superseded")
    if ev["kind"] == "task_reminder":
        # the text is frozen at enqueue; the task, card or switch may
        # have changed while it waited
        import notify_card_maintenance
        stale = notify_card_maintenance.task_reminder_stale(
            ledger, config(), ev["event_id"])
        if stale == "outside_hours":
            raise semantic_send_gate.DeferredSend(stale)
        if stale:
            raise semantic_send_gate.StaleSend(stale)
    if ev["kind"] == "periodic_summary":
        # frozen at issue; turning the summary off drops a still-queued one
        import summary_schedule
        current = config()
        if summary_schedule.turned_off(current):
            raise semantic_send_gate.StaleSend("periodic_summary_disabled")
        import notify_flush
        if summary_schedule.settings(current) is None and not notify_flush._has_sent_progress(ev):
            # a mistyped schedule stops new summaries; a queued one not yet started waits until it is
            # fixed (a partly sent one finishes: its remaining chunks do not depend on the schedule)
            raise semantic_send_gate.DeferredSend("periodic_summary_config_invalid")
        # like a patient's own notification (notify_flush._archive_dispatch), an archived patient's
        # entries are not sent: a summary not yet started is fixed without them (and says so) before
        # its first part goes out, so a resumed send relays the same parts; a patient archived among
        # those still listed after a part went out, or a summary queued by an older version with
        # only its text, holds the rest back
        listed = payload.get("project_ids")
        if not isinstance(listed, list) or any(type(pid) is not int for pid in listed):
            raise ValueError("payload_invalid")
        archived = {pid for pid in listed if ledger.is_archived(pid)}
        if archived:
            import notify_periodic_summary
            trimmed = None if notify_flush._has_sent_progress(ev) else \
                notify_periodic_summary.payload_without_archived(ledger.db, payload, archived)
            if trimmed is None:
                raise semantic_send_gate.StaleSend("periodic_summary_archived")
            fixed = json.dumps(trimmed, ensure_ascii=False)
            ledger.outbox_set_payload(ev["event_id"], fixed)
            if isinstance(ev, dict):
                ev["payload"] = fixed        # the flush's own snapshot follows the fixed payload
            return trimmed["text"], []
    if ev["kind"] in ("task_reminder", "daily_digest", "periodic_summary"):
        # Frozen text like semantic_notice — sanitized at enqueue time
        # (mentions defused), the sender just relays it.
        text = payload.get("text")
        if not isinstance(text, str) or not text:
            raise ValueError("payload_invalid")
        return text, []
    if ev["kind"] == "semantic_notice":
        # audited/degraded semantic notice — the payload carries the
        # final text frozen at enqueue time; the sender never re-derives
        # it (INV-14). Two gates are re-checked at the last moment
        # (§18.4/§22.1): mode must still be enforce, and the audited
        # notice's input fingerprint must still be live — a degraded
        # notice is instead suppressed if its base event has since
        # delivered.
        semantic_send_gate.semantic_gate(ledger.db, ev, payload, config())
        text = payload.get("text")
        if not isinstance(text, str) or not text:
            raise ValueError("payload_invalid")
        return text, []
    if ev["kind"] == "signal":
        return _signal_notice_text(ledger, payload, config), []
    # urgent_notice never reaches the text path: flush moves a never-begun
    # one to the card route and holds a begun one (see flush)
    if ev["kind"] == "attachment_followup":
        return _followup_files(ledger, payload, ev["project_id"])
    return _message_notice(ledger, ev, payload, config)


def _msg_rows(ledger, payload: dict, project_id) -> list:
    """message_ids shape check + row load — missing/deleted bodies are
    dropped, a fully-empty result means the intent went stale."""
    ids = payload.get("message_ids") or []
    if (not isinstance(ids, list)
            or any(not positive(mid) for mid in ids)):
        raise ValueError("payload_invalid")
    rows = []
    for mid in ids:
        r = ledger.db.execute("""
          SELECT m.* FROM messages m
          WHERE m.message_id=? AND m.body_state IS NOT 'deleted'
            AND (? IS NULL OR m.project_id=?)""",
            (mid, project_id, project_id)).fetchone()
        if r:
            rows.append(r)
    rows = live_notification_rows(ledger.db, project_id, rows)
    if not rows:
        raise semantic_send_gate.StaleSend("messages_unavailable")
    return rows


def _fmt_row(ledger, ev, att_map: dict, r, indent: str,
             skipped: dict, *, stamps=True, summary_suffix="") -> str:
    s_lines = structured_view.structured_lines(
        ledger.db, r["message_id"], plain=True)
    body = html_to_text(r["body_html"])
    cap = 500 if s_lines else 600
    if len(body) > cap:
        body = body[:cap] + "…"
    who = r["sender_name"] or "不明"
    meta = " / ".join(x for x in (r["profession"], r["organization"]) if x)
    parent = " (返信)" if r["parent_id"] and not indent else ""
    state = "" if r["body_state"] == "full" else f" [{r['body_state']}]"
    # urgency stays on the summary's own 🚨 line (one spelling, owner 2026-10-09)
    pid = r["project_id"]
    identity = project_identity(ledger.db, pid)
    name = (identity["group_name"] or f"project {pid}" if identity and identity["group"]
            else (identity["patient_name"] if identity else None) or ev["project_id"])
    head = (f"{indent}**{name}**"
            f"{parent}{state}\n"
            f"{indent}{who}{f' ({meta})' if meta else ''} — "
            f"{(r['posted_at'] or '?')[:16]}")
    atts = att_map.get(r["message_id"], [])
    att_line = ""
    if atts:
        marks = []
        for a in atts:
            nm = str(a["name"] or a["file_id"] or "file")
            if a["state"] != "downloaded":
                nm += " (未取得)"
            elif a["attachment_id"] in skipped:
                nm += f" ({skipped[a['attachment_id']]})"
            marks.append(nm)
        more = f"、他{len(marks) - 5}件" if len(marks) > 5 else ""
        att_line = f"\n{indent}📎 {'、'.join(marks[:5])}{more}"
    empty = "作成失敗" if not s_lines and extraction_failed(ledger.db, r["message_id"]) else "処理待ち"
    summary = ([f"{indent}📋 要約"] + [f"{indent}・" + ln.replace("\n", f"\n{indent}") for ln in s_lines]
               if s_lines else [f"{indent}📋 要約 {empty}"])
    line = thread_stamp_row(ledger.db, r["message_id"], r["sender_id"]) if stamps else ""
    if line:            # an observed zero needs no row (as on the card)
        summary.append(indent + line)
    return (head + "\n" + "\n".join(summary) + summary_suffix + "\n"
            + indent + SECTION_RULE + "\n" + indent + "📄 本文\n"
            + indent + (body or "(本文なし)") + att_line)


def _message_notice(ledger, ev, payload: dict, config):
    """New-message notice body — replies group under their parent when
    both are new in this event; file order follows the text order."""
    rows = _msg_rows(ledger, payload, ev["project_id"])
    src = payload.get("source", "unread")
    att_map = _attachments_map(ledger, [r["message_id"] for r in rows])
    by_id = {r["message_id"]: r for r in rows}
    parents = [r for r in rows if not r["parent_id"]
               or r["parent_id"] not in by_id]
    kids = {}
    for r in rows:
        if r["parent_id"] and r["parent_id"] in by_id:
            kids.setdefault(r["parent_id"], []).append(r)
    # (row, indent) in text order — files are collected before the rows
    # render so each 📎 line can mark the files that did not go out
    seq = []
    for r in parents:
        seq.append((r, ""))
        seq.extend((k, "↳ ") for k in sorted(
            kids.get(r["message_id"], []),
            key=lambda x: x["posted_at"] or ""))
    skipped: dict = {}
    files = _collect_files(att_map, [r["message_id"] for r, _ in seq],
                           skipped)
    stamps = not (notify_sender.target(config(), ev["kind"]) or "").startswith("lineworks:")
    out = []
    for r, indent in seq:
        summary_suffix = ""
        if not indent:
            try:
                selected_cfg = _RENDER_CONFIG.get()
                if selected_cfg is _NO_RENDER_CONFIG:
                    selected_cfg = config()
                summary_suffix = semantic_render.semantic_summary_block(ledger.db, r, selected_cfg)
            except Exception:
                pass  # A config/summary failure cannot break the base notice.
        out.append(_fmt_row(ledger, ev, att_map, r, indent, skipped, stamps=stamps,
                            summary_suffix=summary_suffix))
    head = f"[MCS {src}] 新着 {len(rows)} 件"
    return (head + "\n\n" + "\n\n".join(out), files)

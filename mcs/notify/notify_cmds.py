"""cmd_int command drain — plugin-facing validated command intake.

Interactive transports and the resident local screen drop files into
data/cmd_int/ (atomic publish is the sender's own job). The runner drains them under the run lock:
read -> validate -> dispatch -> publish a result file under
data/cmd_results/ -> consume. Transport begins establish durable grants
before receipts settle them; interactions run after these dependencies.

Human commands (request.create / ops.signal_dismiss /
ops.extract_feedback and the resident round confirmations) go through the
existing mcs_requests.apply_command gate. Some card-originated operations add
tighter pins (reason mandatory; the dismissal must pin the artifact it saw) —
the card UX can never weaken the human gate.
"""
from __future__ import annotations

import math
import os
import re
import sqlite3
import time
from bisect import bisect_right
from contextlib import suppress

import mcs_requests
import notify_cards
import notify_card_maintenance
import notify_scope
import notify_spool
import notify_action_tokens
import notify_actions
import notify_action_views
import notify_transport
import notify_part_receipts
import notify_transport_settle
from mcs_util import valid_text
from mcs_util import canonical, positive, valid_uuid
from mcs_util import valid_hash

_RECEIPT_OPS = ("transport_receipt", "thread_receipt", "part_receipt")
TRANSPORT_OPS = ("transport_begin",) + _RECEIPT_OPS
NOTIFY_OPS = ("notification", "refresh")
HUMAN_CMDS = ("request.create", "ops.signal_dismiss", "ops.extract_feedback", "ops.handled_outside", "ops.mcs_reaction",
              "ops.mcs_reaction_local", "ops.round_confirmation", "ops.round_confirmation_batch",
               "ops.round_confirmation_withdraw")

LOCAL_SCREEN_CMDS = ("ops.mcs_reaction_local", "ops.round_confirmation",
                     "ops.round_confirmation_batch", "ops.round_confirmation_withdraw")
_VALID_OPS = frozenset(TRANSPORT_OPS) | frozenset(NOTIFY_OPS)
# per-command storage failures that repeat on every retry; busy/locked
# (OperationalError), a damaged file (DatabaseError) and API misuse such as a
# closed connection (ProgrammingError) are not per-command
DETERMINISTIC_DB_ERRORS = (sqlite3.IntegrityError, sqlite3.DataError)

_TOKEN_COMMAND_ID = re.compile(r"^[0-9a-f]{32}:[0-9a-f]{16}$")
_ATTEMPT_ID = re.compile(r"^[0-9a-f]{16}$")
_PART_ATTEMPT_ID = re.compile(r"^p:[0-9a-f]{32}:[A-Za-z0-9:._-]{1,48}$")
_PART_ID = re.compile(r"^[A-Za-z0-9:._-]{1,64}$")
_WORKER_ID = re.compile(r"^[0-9a-f]{16}$")
_CORRELATION = re.compile(r"^[0-9a-f]{32}$")


def _opt_text(v, n) -> bool:
    return valid_text(v, n, nullable=True)


def _id_str(v, n=64) -> bool:
    return isinstance(v, str) and 0 < len(v) <= n


def _fields(req, allowed) -> str | None:
    if req.get("version") in (2, 3):
        allowed = (allowed - {"guild_id"}) | {"transport"}
        if req.get("op") in TRANSPORT_OPS:
            allowed |= {"team_id"}
    return None if req.keys() <= allowed else "unknown_field"


def _delivery_ids(req, cid, attempt_re, worker=False) -> str | None:
    """command/attempt/[worker]/delivery id chain shared by the
    transport ops — check order fixed so the first error code is
    identical to the hand-rolled blocks."""
    if not valid_uuid(cid):
        return "bad_command_id"
    if not (isinstance(req.get("attempt_id"), str)
            and attempt_re.fullmatch(req["attempt_id"])):
        return "bad_attempt_id"
    if worker and not (isinstance(req.get("worker_id"), str)
                       and _WORKER_ID.fullmatch(req["worker_id"])):
        return "bad_worker_id"
    if not valid_uuid(req.get("delivery_id")):
        return "bad_delivery_id"
    return None


def _delivery_integrity(req) -> str | None:
    if not positive(req.get("render_rev")):
        return "bad_render_rev"
    if not valid_hash(req.get("payload_hash")):
        return "bad_payload_hash"
    if not positive(req.get("route_epoch")):
        return "bad_route_epoch"
    return None


def _route_identity(req) -> str | None:
    for k in ("profile", "application_id", "channel_id"):
        if not valid_text(req.get(k), 200 if k == "profile" else 64):
            return f"bad_{k}"
    return None


def _guild_id(req) -> str | None:
    return None if _opt_text(req.get("guild_id"), 64) \
        else "bad_guild_id"


def _correlation(req) -> str | None:
    return None if (isinstance(req.get("correlation"), str)
                    and _CORRELATION.fullmatch(req["correlation"])) \
        else "bad_correlation"


def _part_identity(req) -> str | None:
    if not (isinstance(req.get("part_id"), str)
            and _PART_ID.fullmatch(req["part_id"])):
        return "bad_part_id"
    if req.get("kind") is not None \
            and req["kind"] not in (
                "card", "thread", "body_part", "attachment_part", "file_group"):
        return "bad_kind"
    return None


def _result_fields(req, remote_key) -> str | None:
    """delivered/not_sent/unknown + remote id + error_code — remote_key
    is 'message_id' on transport receipts, 'remote_id' on part
    receipts."""
    if req.get("result") not in ("delivered", "not_sent", "unknown"):
        return "bad_result"
    if req["result"] == "delivered" and not _id_str(req.get(remote_key)):
        return f"bad_{remote_key}"
    if not _opt_text(req.get(remote_key), 64) \
            or not _opt_text(req.get("error_code"), 200):
        return "bad_result_fields"
    return None


def _origin(v, transport="discord") -> bool:
    """Verified native origin the plugin supplies from the interaction —
    application/channel/message identify the card; guild/profile pin
    the deployment; thread_id records a companion-thread click for
    audit only."""
    if not isinstance(v, dict):
        return False
    if transport != "discord":
        return v.keys() <= {"transport", "profile", "application_id", "team_id",
                            "channel_id", "message_id"} \
            and v.get("transport") == transport \
            and all(valid_text(v.get(k), 200 if k == "profile" else 64)
                    for k in ("profile", "application_id", "team_id",
                              "channel_id", "message_id"))
    if v.keys() - {"profile", "application_id", "guild_id",
                   "channel_id", "message_id", "thread_id"}:
        return False
    return all(valid_text(v.get(k), 64) for k in
               ("application_id", "channel_id", "message_id")) \
        and _opt_text(v.get("guild_id"), 64) \
        and _opt_text(v.get("thread_id"), 64) \
        and _opt_text(v.get("profile"), 200)


def _lineworks_actor(req) -> bool:
    prefix = f"lineworks:{req['origin']['team_id']}:"
    user_id = req["actor"].removeprefix(prefix)
    return (req["actor"].startswith(prefix) and _id_str(user_id)
            and ":" not in user_id and not any(ord(c) < 32 for c in user_id))


SCOPE_MAX = 1000


def _input(v) -> bool:
    """Typed input of a view click — the 🔎 keyword, the clicker's
    display name for 📋, and ``projects`` (the plugin's static project
    scope for 📋/🗂 counts). The plugin folds it into the command_id
    suffix so a new input never collides with an earlier receipt."""
    if not isinstance(v, dict) or not v \
            or v.keys() - {"query", "name", "projects"}:
        return False
    scope = v.get("projects")
    if scope is not None and not (
            isinstance(scope, list) and 0 < len(scope) <= SCOPE_MAX
            and all(type(p) is int and 0 < p < 2 ** 63 for p in scope)):
        return False
    return all(valid_text(x, 500 if k == "query" else 120)
               for k, x in v.items() if k != "projects")


_TRANSPORT_BY_VERSION = {v: t for t, v in notify_scope.TRANSPORT_VERSIONS.items()}


def validate_int(req) -> str | None:
    """cmd_int envelope validation — per op, since notification commands
    use a composite '<token>:<actor_hash>' command_id that the common
    UUID validator must never see."""
    if not isinstance(req, dict):
        return "bad_command"
    if type(req.get("version")) is not int or req["version"] not in _TRANSPORT_BY_VERSION:
        return "bad_version"
    op = req.get("op")
    transport = _TRANSPORT_BY_VERSION[req["version"]]
    if transport != "discord":
        if req.get("transport") != transport:
            return "bad_transport"
        if not isinstance(op, str) or op not in _VALID_OPS:
            return "unknown_op"
        if "guild_id" in req:
            return "unknown_field"
        if op in TRANSPORT_OPS and not valid_text(req.get("team_id"), 64):
            return "bad_team_id"
    elif "transport" in req or "team_id" in req:
        return "unknown_field"
    if (not isinstance(op, str) or op not in _VALID_OPS) \
            and req.get("cmd") not in HUMAN_CMDS:
        return "unknown_op"
    cid = req.get("command_id")
    if op == "notification":
        return _val_notification(req, cid, transport)
    if op == "refresh":
        return _val_refresh(req, cid, transport)
    if op == "transport_begin":
        return _val_transport_begin(req, cid)
    if op == "transport_receipt":
        return _val_transport_receipt(req, cid)
    if op == "part_receipt":
        return _val_part_receipt(req, cid)
    if op == "thread_receipt":
        return _val_thread_receipt(req, cid, transport != "discord")
    return None  # human cmd — validated by mcs_requests


def _val_notification(req, cid, transport: str) -> str | None:
    if _fields(req, {"version", "op", "command_id", "actor",
                     "token", "origin", "request_id", "input", "clicked_at"}):
        return "unknown_field"
    if "request_id" in req and not valid_uuid(req["request_id"]):
        return "bad_request_id"
    at = req.get("clicked_at")
    if "clicked_at" in req and (type(at) not in (int, float) or not math.isfinite(at) or at <= 0):
        return "bad_clicked_at"
    if "input" in req and not _input(req["input"]):
        return "bad_input"
    if not isinstance(cid, str) or not _TOKEN_COMMAND_ID.fullmatch(cid):
        return "bad_command_id"
    if not valid_text(req.get("actor"), 120):
        return "bad_actor"
    if not (isinstance(req.get("token"), str)
            and len(req["token"]) == 32):
        return "bad_token"
    if cid.split(":", 1)[0] != req["token"]:
        # the idempotency key must be derived from the token it
        # applies — a mismatched pair could otherwise replay one
        # token under another action's receipt identity
        return "command_id_mismatch"
    if not _origin(req.get("origin"), transport):
        return "bad_origin"
    if transport == "lineworks" and not _lineworks_actor(req):
        return "bad_actor"
    return None


def _val_refresh(req, cid, transport: str) -> str | None:
    if _fields(req, {"version", "op", "command_id", "actor",
                     "origin"}):
        return "unknown_field"
    if not valid_uuid(cid):
        return "bad_command_id"
    if not valid_text(req.get("actor"), 120):
        return "bad_actor"
    if not _origin(req.get("origin"), transport):
        return "bad_origin"
    if transport == "lineworks" and not _lineworks_actor(req):
        return "bad_actor"
    return None


def _val_transport_begin(req, cid) -> str | None:
    if _fields(req, {"version", "op", "command_id", "attempt_id",
                     "worker_id", "delivery_id", "render_rev",
                     "payload_hash", "route_epoch", "profile",
                     "application_id", "guild_id", "channel_id"}):
        return "unknown_field"
    return (_delivery_ids(req, cid, _ATTEMPT_ID, worker=True)
            or _delivery_integrity(req)
            or _route_identity(req)
            or _guild_id(req))


def _val_transport_receipt(req, cid) -> str | None:
    if _fields(req, {"version", "op", "command_id", "attempt_id",
                     "delivery_id", "render_rev", "payload_hash",
                     "route_epoch", "correlation", "profile",
                     "application_id", "guild_id", "channel_id",
                     "result", "message_id", "error_code", "files"}):
        return "unknown_field"
    return (_delivery_ids(req, cid, _ATTEMPT_ID)
            or _delivery_integrity(req)
            or _correlation(req)
            or _route_identity(req)
            or _guild_id(req)
            or _result_fields(req, "message_id")
            or notify_transport_settle.files_echo_error(req))


def _val_part_receipt(req, cid) -> str | None:
    if _fields(req, {"version", "op", "command_id", "attempt_id",
                     "delivery_id", "render_rev", "payload_hash",
                     "route_epoch", "correlation", "profile",
                     "application_id", "guild_id", "channel_id",
                     "part_id", "kind", "result", "remote_id",
                     "error_code", "files"}):
        return "unknown_field"
    return (_delivery_ids(req, cid, _PART_ATTEMPT_ID)
            or _delivery_integrity(req)
            or _correlation(req)
            or _route_identity(req)
            or _guild_id(req)
            or _part_identity(req)
            or _result_fields(req, "remote_id")
            or notify_transport_settle.files_echo_error(req))


def _val_thread_receipt(req, cid, slack: bool) -> str | None:
    allowed = {"version", "op", "command_id", "delivery_id",
               "message_id", "thread_id", "error_code"}
    if slack:
        allowed |= {"profile", "application_id", "channel_id"}
        err = _route_identity(req)
        if err:
            return err
    if _fields(req, allowed):
        return "unknown_field"
    if not valid_uuid(cid):
        return "bad_command_id"
    if not valid_uuid(req.get("delivery_id")):
        return "bad_delivery_id"
    if not _id_str(req.get("message_id")):
        return "bad_message_id"
    if not _opt_text(req.get("thread_id"), 64) \
            or not _opt_text(req.get("error_code"), 200):
        return "bad_result_fields"
    return None


def dispatch(ledger, req, cfg, root, now=None):
    """One validated cmd_int command -> result payload + optional spec
    publications. Human commands forward to the existing apply path."""
    op = req.get("op")
    if op == "notification":
        # A stamp press becomes the same human command a confirmed form sends.
        pressed = notify_actions.stamp_press(
            ledger, req, cfg, root, now,
            lambda command: dispatch(ledger, command, cfg, root, now))
        out = pressed if pressed is not None else notify_actions.apply_notification(ledger, req, cfg, now)
        if out.get("outcome") == "rejected" and out.get("error") in {
                "stale_source", "source_changed", "stamp_target_changed", "stamp_own_changed"}:
            import stamp_write
            return stamp_write.refresh_rejected(ledger, req, out, cfg, now)
        return out
    if op == "refresh":
        return notify_actions.apply_refresh(ledger, req, cfg, now)
    if op == "transport_begin":
        return notify_transport.apply_transport_begin(ledger, req, cfg, now)
    if op == "transport_receipt":
        return notify_transport.apply_transport_receipt(ledger, req, cfg, now)
    if op == "thread_receipt":
        return notify_transport.apply_thread_receipt(ledger, req, cfg, now)
    if op == "part_receipt":
        return notify_part_receipts.apply_part_receipt(ledger, req, cfg, now)
    if req.get("cmd") in HUMAN_CMDS:
        # a confirm can outlive its preview: the kill switch, a pending
        # restore or a transport switch since then must still refuse it
        # human envelopes are version 1 without 'transport' — the
        # adapter-stamped actor prefix (discord:/slack:/lineworks:) names
        # the transport the confirm came from
        active = notify_scope.active_transport(cfg)
        actor = req.get("actor")
        origin = actor.split(":", 1)[0] if isinstance(actor, str) else None
        local_screen = req.get("cmd") in LOCAL_SCREEN_CMDS
        # resident-screen commands arrive from the authenticated local session, not a chat
        # transport: the interactive-transport gate does not apply, the restore hold always does
        if (local_screen and notify_spool.restore_pending(root) is not None) or (
                not local_screen
                and (not notify_scope.interactive_enabled(cfg)
                     or notify_spool.restore_pending(root) is not None
                     or origin != active
                     or ("transport" in req and req["transport"] != active))):
            return {"outcome": "rejected", "error": "interactive_off",
                    "command_id": req.get("command_id")}
        error = _human_cmd_check(req)
        if error:
            return {"outcome": "rejected", "error": error,
                    "command_id": req.get("command_id")}
        out = mcs_requests.apply_command(
            ledger, req, **({"cfg": cfg, "data_dir": root}
                           if req.get("cmd") in ("ops.mcs_reaction", "ops.mcs_reaction_local") else {}))
        if out.get("outcome") == "applied" \
                and req.get("cmd") in ("request.create",
                                       "ops.extract_feedback"):
            # the anchored card's footer lists open tasks / the ⚠ mark —
            # re-render that card now; the drain's bounded sweep may not
            # reach it among many live cards
            # the command is already applied — a failed refresh must never
            # turn its result into a failed dispatch (the sweep catches up)
            try:
                notify_cards.rerender_message_cards(
                    ledger, cfg, req["project_id"],
                    req.get("source_message_id") or req.get("message_id"))
            except Exception as e:  # noqa: BLE001 — best-effort refresh
                out = {**out, "rerender_error": type(e).__name__}
        if req.get("cmd") == "ops.mcs_reaction":
            import stamp_write
            return stamp_write.refresh_rejected(ledger, req, out, cfg, now)
        return out
    return {"outcome": "rejected", "error": "unknown_op"}


def _human_cmd_check(req) -> str | None:
    """Card-UX human commands tighten the existing gate: a reason is
    mandatory and a dismissal must pin the artifact it acted on."""
    if req.get("cmd") in ("ops.signal_dismiss", "ops.handled_outside"):
        if not valid_text(req.get("reason"), 2000):
            return "reason_required"
        if not positive(req.get("expected_signal_artifact_id")):
            return "expected_signal_artifact_id_required"
    if req.get("cmd") == "request.create" \
            and not valid_text(req.get("reason"), 2000):
        return "reason_required"
    return None


SCAN_FACTOR = 16
_DRAIN_CURSOR = ".drain-cursor"


def _scan_window(directory, names, count):
    """Rotate a bounded filename window; the cursor conveys no command authority."""
    after = ""
    try:
        cursor = mcs_requests.read_command(os.path.join(directory, _DRAIN_CURSOR))
        if (isinstance(cursor, dict) and set(cursor) == {"after"}
                and isinstance(cursor["after"], str)
                and 0 < len(cursor["after"]) <= 255
                and cursor["after"].endswith(".json")
                and os.path.basename(cursor["after"]) == cursor["after"]):
            after = cursor["after"]
    except (OSError, ValueError):
        pass
    start = bisect_right(names, after)
    if start == len(names):
        start = 0
    window = names[start:start + count]
    if len(window) < min(count, len(names)):
        window += names[:min(count, len(names)) - len(window)]
    return window


_TRANSPORT_GROUP_LIMIT = 32
_GROUPED_TRANSPORT_OPS = ("transport_begin", "transport_receipt")


def _command_id(path, req):
    cid = req.get("command_id")
    return cid if isinstance(cid, str) else os.path.basename(path)[:-5]


def _command_outcomes(ledger, pending, cfg, root, result, deadline, limit):
    """Commit bounded transport groups; yield only outcomes safe to publish."""
    attempted = index = 0
    while index < len(pending) and attempted < limit:
        if deadline is not None and time.monotonic() > deadline:
            result.setdefault("errors", []).append("cmd_int_drain_deadline")
            return
        path, req = pending[index]
        if req.get("op") not in _GROUPED_TRANSPORT_OPS:
            index += 1
            attempted += 1
            error = validate_int(req)
            cid = _command_id(path, req)
            if error:
                out = {"outcome": "rejected", "error": error, "command_id": cid}
            else:
                try:
                    out = dispatch(ledger, req, cfg, root)
                except DETERMINISTIC_DB_ERRORS as exc:
                    with suppress(sqlite3.Error):
                        notify_cards.connection(ledger).rollback()
                    error = f"storage_rejected:{type(exc).__name__}"
                    out = {"outcome": "rejected", "error": error, "command_id": cid}
                except sqlite3.Error:
                    raise
                except Exception as exc:
                    out = {"outcome": "rejected", "error": f"crash:{type(exc).__name__}",
                           "command_id": cid}
            yield path, req, error, out
            continue
        group_op = req["op"]
        db = notify_cards.connection(ledger)
        committed = []
        scanned = 0
        with notify_transport.transport_transaction(db):
            while (index < len(pending) and attempted < limit
                   and scanned < _TRANSPORT_GROUP_LIMIT):
                path, req = pending[index]
                if req.get("op") != group_op:
                    break
                if deadline is not None and time.monotonic() > deadline:
                    break
                index += 1
                scanned += 1
                error = validate_int(req)
                if (error is None and req["op"] == "transport_receipt"
                        and db.execute("SELECT 1 FROM notification_delivery_attempts WHERE attempt_id=?",
                                       (req["attempt_id"],)).fetchone() is None):
                    continue  # preserve a receipt whose predecessor has not been observed
                attempted += 1
                cid = _command_id(path, req)
                specs, unlinks = [], []
                now = time.time()
                if error:
                    out = {"outcome": "rejected", "error": error, "command_id": cid}
                else:
                    db.execute("SAVEPOINT transport_command")
                    try:
                        if req["op"] == "transport_begin":
                            out = notify_transport.apply_transport_begin_tx(
                                ledger, req, cfg, now, specs, unlinks)
                        else:
                            out = notify_transport.apply_transport_receipt_tx(
                                ledger, req, cfg, now, specs)
                    except DETERMINISTIC_DB_ERRORS as exc:
                        db.execute("ROLLBACK TO transport_command")
                        specs.clear()
                        unlinks.clear()
                        error = f"storage_rejected:{type(exc).__name__}"
                        out = {"outcome": "rejected", "error": error, "command_id": cid}
                    except sqlite3.Error:
                        raise  # a transient/storage failure rolls back every unpublished group item
                    except Exception as exc:
                        db.execute("ROLLBACK TO transport_command")
                        specs.clear()
                        unlinks.clear()
                        out = {"outcome": "rejected", "error": f"crash:{type(exc).__name__}",
                               "command_id": cid}
                    db.execute("RELEASE transport_command")
                    crash = str(out.get("error") or "").startswith("crash:")
                    if crash or out.get("successor_error"):
                        result.setdefault("errors", []).append(
                            f"{req['op']}_{out['error']}" if crash
                            else f"{req['op']}_successor_{out['successor_error']}")
                    if crash and req["op"] == "transport_receipt":
                        continue  # a factual receipt is never consumed by a crash; the next drain retries it
                committed.append((path, req, error, out, specs, unlinks, now))
        for path, req, error, out, specs, unlinks, now in committed:
            try:
                notify_transport.publish_transport_effects(ledger, specs, unlinks, now)
            except OSError as exc:
                # The DB facts committed: retain this command, never publish a false rejection.
                result.setdefault("errors", []).append(
                    f"transport_effect_publish_failed:{type(exc).__name__}")
                continue
            yield path, req, error, out


def _publish_command_result(path, req, error, out, result, res_dir) -> bool:
    """Publish a committed outcome before consuming its exact command file."""
    cid = _command_id(path, req)
    out.setdefault("command_id", cid)
    out["processed_at"] = time.time()
    # Separate each click's response from the durable mutation identity.
    # Reusing token:actor filenames exposes a prior response before this
    # command has passed current authorization/source checks.
    result_id = cid
    if req.get("op") == "notification" and valid_uuid(req.get("request_id")):
        result_id = req["request_id"]
        out["request_id"] = result_id
    safe = "".join(c if c.isalnum() or c in "._-" else "_"
                   for c in str(result_id))[:120] or "unknown"
    try:
        published = notify_spool.publish_file(res_dir, safe + ".json",
                                              canonical(out))
        if notify_actions.LIVE_RESULT_KEYS & out.keys():
            # age it so gc's TOKEN_WRITE_S sweep drops it after
            # LIVE_RESULT_S — view text never sits on disk for a week
            aged = time.time() - notify_action_tokens.TOKEN_WRITE_S \
                + notify_action_views.LIVE_RESULT_S
            with suppress(OSError):
                os.utime(published, (aged, aged))
    except OSError as e:
        result.setdefault("errors", []).append(
            f"result_publish_failed:{safe}:{type(e).__name__}")
        return False                   # keep the command file
    try:
        if error:
            os.replace(path, path + ".invalid")   # forensic quarantine
        else:
            os.unlink(path)
    except OSError as e:
        # the answer is published; the file stays for the next drain
        # (receipts keep a replay idempotent) and the rest proceeds
        result.setdefault("errors", []).append(
            f"cmd_int_consume_failed:{safe}:{type(e).__name__}")
        return False
    return True


def drain_int_commands(ledger, result, cfg, root, deadline=None,
                       limit=32) -> int:
    """Bounded three-class drain of data/cmd_int with dependency-safe receipt retention.
    Begins apply first, then receipts, then interactions. A receipt
    whose attempt does not yet exist waits without a result or consume;
    a persistent filename cursor lets later begins and other ready
    commands progress even when uncertain receipts fill the window. Each
    command gets a result file under data/cmd_results/ and the command
    file is consumed; permanently unparsable files are quarantined
    (publication is atomic, so a parse failure is never mid-write), and
    invalid ones are quarantined like data/cmd."""
    dirs = notify_spool.notify_dirs(root)
    int_dir, res_dir = dirs["cmd_int"], dirs["cmd_results"]
    try:
        names = sorted(n for n in os.listdir(int_dir)
                       if n.endswith(".json"))
    except OSError:
        return 0
    if not names:
        return 0
    # Classify at most the existing parse budget. The cursor is only a
    # scheduling hint: every selected command still passes normal gates.
    window = _scan_window(int_dir, names, limit * SCAN_FACTOR)
    pending = []
    for name in window:
        path = os.path.join(int_dir, name)
        try:
            req = mcs_requests.read_command(path)
            if not isinstance(req, dict):
                raise ValueError("bad_command")
        except ValueError:
            # publication is atomic (mkstemp+rename), so a readable file
            # that fails to parse is permanently corrupt — quarantine it
            # instead of re-reading it on every drain
            with suppress(OSError):
                os.replace(path, path + ".invalid")
            continue
        except OSError:
            continue                       # transient — next drain
        pending.append((path, req))
    if window:
        try:
            notify_spool.publish_file(int_dir, _DRAIN_CURSOR,
                                      canonical({"after": window[-1]}))
        except OSError as e:
            result.setdefault("errors", []).append(
                f"cmd_int_cursor_publish_failed:{type(e).__name__}")
    begins = [p for p in pending
              if p[1].get("op") == "transport_begin"]
    # Receipts apply in filename order; a render planned before its parts'
    # receipts land waits on notify_card_state.PARTS_IN_FLIGHT_SQL instead.
    receipts = [p for p in pending if p[1].get("op") in _RECEIPT_OPS]
    others = [p for p in pending if p[1].get("op") not in TRANSPORT_OPS]
    done = 0
    card_actions = False
    for path, req, error, out in _command_outcomes(
            ledger, begins + receipts + others, cfg, root, result, deadline, limit):
        if not error and req.get("op") not in TRANSPORT_OPS:
            card_actions = True
        if _publish_command_result(path, req, error, out, result, res_dir):
            result["commands"] = result.get("commands", 0) + 1
            done += 1
    if card_actions:
        # applied actions change card content (triage footer, signal
        # state via request.create / ops.signal_dismiss) — re-render
        # drift in THIS drain instead of waiting for the next tick
        # sweep (§7 op budget); the sweep scans oldest-first with a
        # per-call bound, so a deep backlog can still defer it.
        # Transport-only drains skip it: a settled card attempt issues
        # its own successor render (thread and part receipts do not),
        # and recover + the tick sweep remain the unpublished-spec
        # watchdog.
        try:
            notify_card_maintenance.sweep(ledger, cfg)
        except Exception as e:
            result.setdefault("errors", []).append(
                f"cmd_int_sweep:{type(e).__name__}")
    return done

"""Verified links between home-care staff and their external chat or MCS identities."""
from __future__ import annotations

import sqlite3
import time

import homecare_records as records
import homecare_store

KINDS = frozenset({"slack_user", "discord_user", "lineworks_user", "mcs_sender"})


def _external(kind, external_id):
    if kind not in KINDS or not isinstance(external_id, str):
        raise ValueError("invalid_fields")
    external = external_id.strip()
    if not 1 <= len(external) <= 200 or any(ord(char) < 32 for char in external):
        raise ValueError("invalid_fields")
    if kind in ("slack_user", "lineworks_user"):
        parts = external.split(":")
        if len(parts) != 2 or not all(parts):
            raise ValueError("invalid_fields")
    return external


def create(db, staff_id, kind, external_id, *, actor):
    """Register one verified external identity for active staff, as an administrator."""
    external = _external(kind, external_id)
    now = time.time()
    with homecare_store.transaction(db):
        records.require_actor(db, actor, admin=True)
        staff = db.execute("SELECT staff_id FROM staff WHERE staff_id=? AND active=1", (staff_id,)).fetchone()
        if staff is None:
            raise ValueError("not_found")
        try:
            cur = db.execute(
                "INSERT INTO staff_identities(staff_id,kind,external_id,verified_by,verified_at) VALUES(?,?,?,?,?)",
                (staff_id, kind, external, actor, now))
        except sqlite3.IntegrityError as exc:
            raise ValueError("identity_already_linked") from exc
        identity_id = cur.lastrowid
        row = db.execute("SELECT * FROM staff_identities WHERE identity_id=?", (identity_id,)).fetchone()
        homecare_store.audit(db, actor, "staff_identity.create", identity_id, None, dict(row))
        return dict(row)


def end(db, identity_id, *, actor):
    """End one active identity as an administrator; ended rows never resolve again."""
    with homecare_store.transaction(db):
        records.require_actor(db, actor, admin=True)
        before = db.execute("SELECT * FROM staff_identities WHERE identity_id=? AND ended_at IS NULL",
                            (identity_id,)).fetchone()
        if before is None:
            raise ValueError("not_found")
        now = time.time()
        db.execute("UPDATE staff_identities SET ended_at=?,ended_by=? WHERE identity_id=? AND ended_at IS NULL",
                   (now, actor, identity_id))
        after = db.execute("SELECT * FROM staff_identities WHERE identity_id=?", (identity_id,)).fetchone()
        homecare_store.audit(db, actor, "staff_identity.end", identity_id, dict(before), dict(after))
        return dict(after)


def staff_for(db, kind, external_id):
    """The active staff id an active external identity belongs to, or None."""
    try:
        external = _external(kind, external_id)
    except ValueError:
        return None
    row = db.execute(
        "SELECT i.staff_id FROM staff_identities i JOIN staff s ON s.staff_id=i.staff_id "
        "WHERE i.kind=? AND i.external_id=? AND i.ended_at IS NULL AND s.active=1",
        (kind, external)).fetchone()
    return None if row is None else row["staff_id"]


def identities_of(db, staff_id, *, active_only=False):
    """A staff member's identity rows, newest first."""
    sql = "SELECT * FROM staff_identities WHERE staff_id=?"
    if active_only:
        sql += " AND ended_at IS NULL"
    return [dict(row) for row in db.execute(sql + " ORDER BY identity_id DESC", (staff_id,))]


def actor_key(actor):
    """Canonical ``(kind, external_id)`` of a notification actor string, or None."""
    if not isinstance(actor, str):
        return None
    if actor.startswith("slack:"):
        return ("slack_user", actor.removeprefix("slack:"))
    if actor.startswith("discord:"):
        return ("discord_user", actor.removeprefix("discord:"))
    if actor.startswith("lineworks:"):
        return ("lineworks_user", actor.removeprefix("lineworks:"))
    return None


def staff_for_actor(db, actor):
    """The active staff id of a chat actor string, or None."""
    key = actor_key(actor)
    return None if key is None else staff_for(db, *key)

"""Server-side staff sessions and single-use enrollment tokens for the resident screen."""
import hashlib
import secrets
import time

from homecare_store import audit, transaction

SESSION_TTL = 14 * 86400          # fixed, documented in LOCAL_CHAT.md
ENROLLMENT_TTL = 1800             # single-use link, 30 minutes
TOKEN_BYTES = 32


def _digest(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _now(now):
    return time.time() if now is None else now


def issue_enrollment(db, *, staff_id=None, login=None, first_admin=False, now=None) -> str:
    """A single-use enrollment link token.  Only its hash is stored.

    ``first_admin`` enrollments are issuable only while no staff exists and carry
    no fixed login: the redeeming Tailscale login becomes the first staff member's.
    A staff enrollment requires the staff member to already have a tailscale_login."""
    now = _now(now)
    if first_admin:
        if db.execute("SELECT 1 FROM staff").fetchone() is not None:
            raise ValueError("enrollment_not_first")
    else:
        row = db.execute("SELECT tailscale_login, active FROM staff WHERE staff_id=?",
                         (staff_id,)).fetchone() if type(staff_id) is int else None
        if row is None or not row["active"]:
            raise ValueError("enrollment_staff_invalid")
        login = row["tailscale_login"]
        if not login:
            raise ValueError("enrollment_login_unset")
    raw = secrets.token_urlsafe(TOKEN_BYTES)
    with transaction(db):
        db.execute("INSERT INTO staff_enrollments(token_hash,staff_id,tailscale_login,first_admin,"
                   "created_at,expires_at) VALUES(?,?,?,?,?,?)",
                   (_digest(raw), staff_id, (login or "").strip().lower() or None,
                    1 if first_admin else 0, now, now + ENROLLMENT_TTL))
    return raw


def create_session(db, staff_id: int, login: str, now=None) -> str:
    """A new session token for one staff member; only its hash is stored."""
    now = _now(now)
    raw = secrets.token_urlsafe(TOKEN_BYTES)
    db.execute("INSERT INTO staff_sessions(session_hash,staff_id,tailscale_login,created_at,expires_at)"
               " VALUES(?,?,?,?,?)",
               (_digest(raw), staff_id, login.strip().lower(), now, now + SESSION_TTL))
    return raw


def resolve(db, raw, login, now=None):
    """The active staff member this session token authenticates, or None.

    Valid means: the hash exists, the session is neither expired nor revoked, the
    request's Tailscale login is the session's registered login, and the staff
    member is still active with that same login.  Anything else — including a
    well-formed token of another login — is simply not authenticated."""
    if not isinstance(raw, str) or not raw or not isinstance(login, str) or not login.strip():
        return None
    now = _now(now)
    row = db.execute("SELECT staff_id, tailscale_login, expires_at, revoked_at FROM staff_sessions"
                     " WHERE session_hash=?", (_digest(raw),)).fetchone()
    if row is None or row["revoked_at"] is not None or row["expires_at"] <= now:
        return None
    login = login.strip().lower()
    if row["tailscale_login"] != login:
        return None
    staff = db.execute("SELECT staff_id, name, admin, tailscale_login FROM staff"
                       " WHERE staff_id=? AND active=1", (row["staff_id"],)).fetchone()
    if staff is None or (staff["tailscale_login"] or "") != login:
        return None
    db.execute("UPDATE staff_sessions SET last_used_at=? WHERE session_hash=?",
               (now, _digest(raw)))
    return {"staff_id": staff["staff_id"], "name": staff["name"], "admin": bool(staff["admin"])}


def revoke_staff(db, staff_id: int, now=None) -> int:
    """Revoke every live session of one staff member (disable, login change, explicit sign-out-all)."""
    now = _now(now)
    cur = db.execute("UPDATE staff_sessions SET revoked_at=? WHERE staff_id=? AND revoked_at IS NULL",
                     (now, staff_id))
    return cur.rowcount


def revoke_session(db, raw, *, staff_id=None, now=None) -> bool:
    """Revoke one session.  ``staff_id`` scopes the revocation to the owner's own session."""
    now = _now(now)
    clause = "session_hash=? AND revoked_at IS NULL"
    params = [_digest(raw) if isinstance(raw, str) else ""]
    if staff_id is not None:
        clause += " AND staff_id=?"
        params.append(staff_id)
    cur = db.execute(f"UPDATE staff_sessions SET revoked_at=? WHERE {clause}", (now, *params))
    return cur.rowcount > 0


def redeem(db, raw, login, *, registry, name=None, now=None):
    """Redeem a single-use enrollment token for a session, atomically.

    Returns ``(session_token, staff_row)``.  A first-admin enrollment creates the
    first staff member (admin, active, login fixed to the redeeming login) in the
    same transaction.  Every failure — used, expired, revoked, unknown, or a
    login that is not the enrollment's target — refuses without side effects."""
    now = _now(now)
    login = (login or "").strip().lower()
    if not isinstance(raw, str) or not raw or not login:
        raise ValueError("enrollment_invalid")
    digest = _digest(raw)
    with transaction(db):
        row = db.execute("SELECT * FROM staff_enrollments WHERE token_hash=?", (digest,)).fetchone()
        if row is None or row["used_at"] is not None or row["revoked_at"] is not None:
            raise ValueError("enrollment_invalid")
        if row["expires_at"] <= now:
            raise ValueError("enrollment_expired")
        if row["tailscale_login"] is not None and row["tailscale_login"] != login:
            raise ValueError("enrollment_login_mismatch")
        db.execute("UPDATE staff_enrollments SET used_at=? WHERE token_hash=?", (now, digest))
        if row["first_admin"]:
            if db.execute("SELECT 1 FROM staff").fetchone() is not None:
                raise ValueError("enrollment_not_first")
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 60:
                raise ValueError("enrollment_invalid")
            cur = db.execute("INSERT INTO staff(name,tailscale_login,admin,active,version,created_at,updated_at)"
                             " VALUES(?,?,1,1,1,?,?)", (name.strip(), login, now, now))
            staff_id = cur.lastrowid
            audit(db, staff_id, "staff.create", staff_id, None,
                  {"name": name.strip(), "tailscale_login": login, "first_admin": True})
        else:
            staff_id = row["staff_id"]
            staff = db.execute("SELECT 1 FROM staff WHERE staff_id=? AND active=1 AND tailscale_login=?",
                               (staff_id, login)).fetchone()
            if staff is None:
                raise ValueError("enrollment_staff_invalid")
        raw_session = secrets.token_urlsafe(TOKEN_BYTES)
        db.execute("INSERT INTO staff_sessions(session_hash,staff_id,tailscale_login,created_at,expires_at)"
                   " VALUES(?,?,?,?,?)", (_digest(raw_session), staff_id, login, now, now + SESSION_TTL))
        audit(db, staff_id, "session.enroll", staff_id, None, {"login": login})
    staff = db.execute("SELECT staff_id, name, admin FROM staff WHERE staff_id=?", (staff_id,)).fetchone()
    return raw_session, {"staff_id": staff["staff_id"], "name": staff["name"], "admin": bool(staff["admin"])}


def revoke_on_staff_change(db, staff_id: int, *, active: bool, login_changed: bool, actor, now=None) -> None:
    """Sessions die with the identity they prove: disablement or a login change revokes them all."""
    if active and not login_changed:
        return
    now = _now(now)
    count = revoke_staff(db, staff_id, now)
    if count:
        audit(db, actor, "session.revoke_staff", staff_id, None, {"revoked": count})

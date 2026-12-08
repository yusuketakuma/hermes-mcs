"""Staff-session and enrollment lifecycle for the resident screen, fully synthetic."""
import time

import pytest

import homecare_catalog
import homecare_records
import homecare_sessions
import homecare_store


@pytest.fixture
def db(tmp_path):
    registry = homecare_catalog.registry(["pharmacy"])
    conn = homecare_store.connect(tmp_path / "hc.db", registry.modules)
    conn.execute("PRAGMA foreign_keys=ON")
    yield conn, registry
    conn.close()


def test_tables_exist(db):
    conn, _ = db
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"staff_sessions", "staff_enrollments"} <= names


def _first_admin(conn, registry, login="admin@example.invalid", name="管理者"):
    token = homecare_sessions.issue_enrollment(conn, first_admin=True)
    return token, homecare_sessions.redeem(conn, token, login, registry=registry, name=name)


def test_first_admin_redemption_creates_staff_and_session(db):
    conn, registry = db
    _, (session, staff) = _first_admin(conn, registry)
    assert staff["admin"] is True
    assert homecare_sessions.resolve(conn, session, "admin@example.invalid")["staff_id"] == staff["staff_id"]


def test_first_admin_link_is_issuable_only_while_the_register_is_empty(db):
    conn, registry = db
    _first_admin(conn, registry)
    with pytest.raises(ValueError):
        homecare_sessions.issue_enrollment(conn, first_admin=True)


def test_a_token_is_single_use(db):
    conn, registry = db
    token, _ = _first_admin(conn, registry)
    with pytest.raises(ValueError):
        homecare_sessions.redeem(conn, token, "admin@example.invalid", registry=registry, name="x")


def test_an_expired_token_is_refused(db):
    conn, registry = db
    token = homecare_sessions.issue_enrollment(conn, first_admin=True)
    conn.execute("UPDATE staff_enrollments SET expires_at=?", (time.time() - 1,))
    with pytest.raises(ValueError):
        homecare_sessions.redeem(conn, token, "admin@example.invalid", registry=registry, name="x")


def test_another_logins_token_is_refused(db):
    conn, registry = db
    _, (_, staff) = _first_admin(conn, registry)
    conn.execute("UPDATE staff SET tailscale_login='admin@example.invalid' WHERE staff_id=?", (staff["staff_id"],))
    token = homecare_sessions.issue_enrollment(conn, staff_id=staff["staff_id"])
    with pytest.raises(ValueError):
        homecare_sessions.redeem(conn, token, "attacker@example.invalid", registry=registry)
    # the refused attempt did not consume the token for the rightful login either way: it is invalid after use only
    session, again = homecare_sessions.redeem(conn, token, "admin@example.invalid", registry=registry)
    assert again["staff_id"] == staff["staff_id"]


def test_staff_enrollment_needs_a_registered_login(db):
    conn, registry = db
    _, (_, staff) = _first_admin(conn, registry)
    conn.execute("UPDATE staff SET tailscale_login=NULL WHERE staff_id=?", (staff["staff_id"],))
    with pytest.raises(ValueError):
        homecare_sessions.issue_enrollment(conn, staff_id=staff["staff_id"])


def test_session_expiry_and_wrong_login_refuse(db):
    conn, registry = db
    _, (session, staff) = _first_admin(conn, registry)
    assert homecare_sessions.resolve(conn, session, "other@example.invalid") is None
    conn.execute("UPDATE staff_sessions SET expires_at=?", (time.time() - 1,))
    assert homecare_sessions.resolve(conn, session, "admin@example.invalid") is None


def test_disabling_staff_revokes_sessions(db):
    conn, registry = db
    _, (session, staff) = _first_admin(conn, registry)
    conn.execute("UPDATE staff SET tailscale_login='admin@example.invalid' WHERE staff_id=?", (staff["staff_id"],))
    # a second administrator is needed to disable the first without locking out; do it directly here
    homecare_sessions.revoke_staff(conn, staff["staff_id"])
    assert homecare_sessions.resolve(conn, session, "admin@example.invalid") is None


def test_staff_update_login_change_revokes_through_the_records_path(db):
    conn, registry = db
    _, (session, staff) = _first_admin(conn, registry)
    conn.execute("UPDATE staff SET tailscale_login='admin@example.invalid' WHERE staff_id=?", (staff["staff_id"],))
    row = homecare_records.get(conn, "staff", staff["staff_id"])
    # another admin performs the change (self login change is locked)
    conn.execute("INSERT INTO staff(name,tailscale_login,admin,active,version,created_at,updated_at)"
                 " VALUES('管理者2','second@example.invalid',1,1,1,?,?)", (time.time(), time.time()))
    second = conn.execute("SELECT staff_id FROM staff WHERE tailscale_login='second@example.invalid'").fetchone()[0]
    homecare_records.update(conn, "staff", staff["staff_id"],
                            {"tailscale_login": "moved@example.invalid"},
                            expected_version=row["version"], actor=second, registry=registry)
    assert homecare_sessions.resolve(conn, session, "admin@example.invalid") is None
    assert conn.execute("SELECT count(*) FROM staff_qualifications WHERE staff_id=?", (staff["staff_id"],)).fetchone()[0] == 0


def test_first_admin_without_qualifications_can_update_their_staff_record(db):
    conn, registry = db
    _, (_, staff) = _first_admin(conn, registry)
    conn.execute("INSERT INTO staff(name,tailscale_login,admin,active,version,created_at,updated_at)"
                 " VALUES('管理者2','second@example.invalid',1,1,1,?,?)", (time.time(), time.time()))
    second = conn.execute("SELECT staff_id FROM staff WHERE tailscale_login='second@example.invalid'").fetchone()[0]
    row = homecare_records.get(conn, "staff", staff["staff_id"])
    updated = homecare_records.update(conn, "staff", staff["staff_id"], {"kana": "カンリシャ"},
                                      expected_version=row["version"], actor=second, registry=registry)
    assert updated["kana"] == "カンリシャ"
    assert conn.execute("SELECT count(*) FROM staff_qualifications WHERE staff_id=?", (staff["staff_id"],)).fetchone()[0] == 0


def test_revoke_one_session_only(db):
    conn, registry = db
    _, (session, staff) = _first_admin(conn, registry)
    conn.execute("UPDATE staff SET tailscale_login='admin@example.invalid' WHERE staff_id=?", (staff["staff_id"],))
    other = homecare_sessions.create_session(conn, staff["staff_id"], "admin@example.invalid")
    assert homecare_sessions.revoke_session(conn, session, staff_id=staff["staff_id"]) is True
    assert homecare_sessions.resolve(conn, session, "admin@example.invalid") is None
    assert homecare_sessions.resolve(conn, other, "admin@example.invalid") is not None



def test_signout_revokes_only_the_callers_own_session(db):
    conn, registry = db
    _, (session, staff) = _first_admin(conn, registry)
    conn.execute("UPDATE staff SET tailscale_login='admin@example.invalid' WHERE staff_id=?", (staff["staff_id"],))
    other = homecare_sessions.create_session(conn, staff["staff_id"], "admin@example.invalid")
    import homecare_api
    out = homecare_api.write(conn, "session.signout", {"actor": staff["staff_id"], "session": session},
                             registry=registry, allowed=None, mcs_patients=list)
    assert out == {"revoked": True}
    assert homecare_sessions.resolve(conn, session, "admin@example.invalid") is None
    assert homecare_sessions.resolve(conn, other, "admin@example.invalid") is not None
    db_sessions = conn.execute("SELECT count(*) FROM audit_events WHERE kind='session.signout'").fetchone()[0]
    assert db_sessions == 1


def test_admin_revokes_all_sessions_of_a_member(db):
    conn, registry = db
    _, (session, staff) = _first_admin(conn, registry)
    conn.execute("UPDATE staff SET tailscale_login='admin@example.invalid' WHERE staff_id=?", (staff["staff_id"],))
    import homecare_api
    # a non-admin actor (or in this case the only admin targeting themselves) still needs admin rights
    out = homecare_api.write(conn, "session.revoke_staff", {"actor": staff["staff_id"], "staff_id": staff["staff_id"]},
                             registry=registry, allowed=None, mcs_patients=list)
    assert out["revoked"] >= 1
    assert homecare_sessions.resolve(conn, session, "admin@example.invalid") is None


def test_revoke_staff_requires_admin(db):
    conn, registry = db
    _, (session, staff) = _first_admin(conn, registry)
    conn.execute("UPDATE staff SET admin=0 WHERE staff_id=?", (staff["staff_id"],))
    import homecare_api
    import pytest as _pytest
    with _pytest.raises(ValueError):
        homecare_api.write(conn, "session.revoke_staff", {"actor": staff["staff_id"], "staff_id": staff["staff_id"]},
                           registry=registry, allowed=None, mcs_patients=list)

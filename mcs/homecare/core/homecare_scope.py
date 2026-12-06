"""在宅台帳の範囲指定を患者とMCS部屋の集合へ解く。"""
import homecare_facilities as facilities
import homecare_links
import homecare_visits as visits


def ledger_version(db):
    """Audit generation used as the ledger version of a scope result."""
    row = db.execute("SELECT COALESCE(max(event_id),0) FROM audit_events").fetchone()
    return row[0]


def _parse(scope):
    if scope in ("all", "mine", "home"):
        return scope, None
    for prefix in ("person:", "facility:", "unit:"):
        if isinstance(scope, str) and scope.startswith(prefix):
            try:
                value = int(scope[len(prefix):])
            except ValueError:
                break
            if value > 0:
                return prefix[:-1], value
    raise ValueError("bad_scope")


def scope_patients(db, scope, *, actor=None, today=None):
    """Resolve one scope to ledger patient ids, with residency as of ``today`` (the site's day by default)."""
    kind, value = _parse(scope)
    today = today or visits.site_today()
    if kind == "mine":
        if type(actor) is not int or actor <= 0:
            raise ValueError("actor_required")
        return {r[0] for r in db.execute(
            "SELECT patient_id FROM care_team WHERE staff_id=? AND ended_at IS NULL", (actor,))}
    if kind == "all":
        return {r[0] for r in db.execute("SELECT patient_id FROM patients")}
    if kind == "home":
        return scope_patients(db, "all", today=today) - facilities.residents(db, today=today)
    if kind == "person":
        return {value} if db.execute("SELECT 1 FROM patients WHERE patient_id=?", (value,)).fetchone() else set()
    if kind == "facility":
        return facilities.residents(db, today=today, facility_id=value)
    return facilities.residents(db, today=today, unit_id=value)


def scope_projects(db, scope, *, actor=None, mcs_projects=None, today=None):
    """Resolve ``scope`` to home-care patients and linked MCS project ids.

    ``unlinked`` counts selected ledger patients with no current MCS link;
    ``unlinked_mcs`` counts supplied MCS projects with no ledger patient. The
    latter are included only for ``all`` and ``home``, where no assignment,
    facility, or unit can exclude them.
    """
    patients = scope_patients(db, scope, actor=actor, today=today)
    links = homecare_links.current(db)
    linked_projects = {links[patient] for patient in patients if patient in links}
    available = None if mcs_projects is None else {int(p) for p in mcs_projects}
    linked_inverse = set(links.values())
    unlinked_mcs = available - linked_inverse if available is not None else set()
    projects = set(linked_projects)
    kind, _value = _parse(scope)
    if available is not None:
        projects &= available
        if kind in ("all", "home"):
            projects |= unlinked_mcs
    return {"projects": frozenset(projects), "patients": frozenset(patients),
            "unlinked": sum(patient not in links for patient in patients),
            "unlinked_mcs": len(unlinked_mcs), "as_of": ledger_version(db)}

"""在宅台帳の範囲指定を患者とMCS部屋の集合へ解く。"""
import time

import homecare_links


def ledger_version(db):
    """Audit generation used as the ledger version for scope-result caching."""
    row = db.execute("SELECT COALESCE(max(event_id),0) FROM audit_events").fetchone()
    return row[0]


def _ids(db, table):
    return {r[0] for r in db.execute(f"SELECT {table[:-1]}_id FROM {table}")}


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


def scope_patients(db, scope, *, actor=None):
    """Resolve one scope to ledger patient ids before project translation."""
    kind, value = _parse(scope)
    if kind == "mine":
        if type(actor) is not int or actor <= 0:
            raise ValueError("actor_required")
        return {r[0] for r in db.execute(
            "SELECT patient_id FROM care_team WHERE staff_id=? AND ended_at IS NULL", (actor,))}
    if kind == "all":
        return _ids(db, "patients")
    today = time.strftime("%Y-%m-%d")
    current = "started_on<=? AND (ended_on IS NULL OR ended_on>=?)"
    if kind == "home":
        return {r[0] for r in db.execute(
            "SELECT patient_id FROM patients WHERE patient_id NOT IN "
            f"(SELECT patient_id FROM patient_residencies WHERE {current})", (today, today))}
    if kind == "person":
        return {value} if db.execute("SELECT 1 FROM patients WHERE patient_id=?", (value,)).fetchone() else set()
    column = "facility_id" if kind == "facility" else "unit_id"
    return {r[0] for r in db.execute(
        f"SELECT patient_id FROM patient_residencies WHERE {column}=? AND {current}",
        (value, today, today))}


def scope_projects(db, scope, *, actor=None, mcs_projects=None):
    """Resolve ``scope`` to home-care patients and linked MCS project ids.

    ``unlinked`` counts selected ledger patients with no current MCS link;
    ``unlinked_mcs`` counts supplied MCS projects with no ledger patient. The
    latter are included only for ``all`` and ``home``, where no assignment,
    facility, or unit can exclude them.
    """
    patients = scope_patients(db, scope, actor=actor)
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


class ScopeCache:
    """Per-process cache keyed by the ledger's audit generation."""

    def __init__(self):
        self._rows = {}

    def resolve(self, db, scope, *, actor=None, mcs_projects=None):
        version = ledger_version(db)
        available_key = None if mcs_projects is None else frozenset(mcs_projects)
        key = (id(db), version, scope, actor, available_key)
        if key not in self._rows:
            self._rows = {k: v for k, v in self._rows.items() if k[0] == id(db) and k[1] == version}
            self._rows[key] = scope_projects(db, scope, actor=actor, mcs_projects=mcs_projects)
        return self._rows[key]


def active_residency(db, patient_id, on_date=None):
    """The patient's residency row covering ``on_date`` (today by default), or None."""
    on_date = time.strftime("%Y-%m-%d") if on_date is None else on_date
    row = db.execute(
        "SELECT residency_id,patient_id,facility_id,unit_id,started_on,ended_on,note "
        "FROM patient_residencies WHERE patient_id=? AND started_on<=? "
        "AND (ended_on IS NULL OR ended_on>=?) ORDER BY started_on DESC,residency_id DESC LIMIT 1",
        (patient_id, on_date, on_date)).fetchone()
    return None if row is None else dict(row)

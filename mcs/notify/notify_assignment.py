"""Route patient notifications to the assignee's route from the home-care care team (#546).

Resolution chain: MCS project -> linked home-care patient(s) -> active care_team staff ->
verified external identities -> ``notify.assignment.routes`` mapping (actor key -> route id).
Unassigned or unresolved patients fall back to the default route; the shared route keeps a
copy while ``shared`` is ``keep`` (default), and always-pass posts keep one either way.
"""
from __future__ import annotations

import notify_homecare
import notify_scope

_SHARED = ("keep", "replace")


def settings(cfg) -> dict | None:
    """Parsed ``notify.assignment`` config, or None when disabled/absent."""
    notify = notify_scope.notify_cfg(cfg)
    assignment = notify.get("assignment")
    if not isinstance(assignment, dict) or assignment.get("enabled") is not True:
        return None
    routes = assignment.get("routes")
    if not isinstance(routes, dict):
        routes = {}
    mapping = {}
    for actor_key, route_id in routes.items():
        if isinstance(actor_key, str) and isinstance(route_id, str) \
                and notify_scope.route_by_id(cfg, route_id) is not None:
            mapping[actor_key] = route_id
    shared = assignment.get("shared", "keep")
    return {"routes": mapping, "shared": shared if shared in _SHARED else "keep"}


def assignee_staff_ids(hc, project_id, *, office_default: bool = True) -> list:
    """Active care-team staff of the patient(s) linked to this MCS project.

    A patient with no care-team rows at all is every pharmacist's patient (the
    office default); once any row exists — even ended — only the active rows count.
    The default applies per patient: one resident's ended assignment never strips
    a never-assigned roommate of the default. ``office_default=False`` leaves that
    default out and returns only explicit active care-team rows.
    """
    import homecare_links
    patient_ids = homecare_links.patients_of(hc, project_id)
    if not patient_ids:
        return []
    out = []
    defaulted = False
    for patient_id in patient_ids:
        rows = hc.execute(
            """SELECT t.staff_id, t.ended_at FROM care_team t JOIN staff s USING(staff_id)
               WHERE t.patient_id=? AND s.active=1""", (patient_id,)).fetchall()
        if not rows and hc.execute(
                "SELECT 1 FROM care_team WHERE patient_id=? LIMIT 1", (patient_id,)).fetchone() is None:
            defaulted = True
            continue
        for row in rows:
            if row[1] is None and row[0] not in out:
                out.append(row[0])
    if defaulted and office_default:
        for row in hc.execute(
                """SELECT DISTINCT q.staff_id FROM staff_qualifications q JOIN staff s USING(staff_id)
                   WHERE q.code='pharmacy.pharmacist' AND s.active=1 ORDER BY q.staff_id"""):
            if row[0] not in out:
                out.append(row[0])
    return sorted(out)


def assigned_route_id(cfg, project_id, *, office_default: bool = True) -> str | None:
    """The route id of the first care-team assignee reachable for this project, or None.

    ``office_default=False`` counts only an explicit care team, not the office default
    that makes an unassigned patient every pharmacist's patient."""
    stg = settings(cfg)
    if stg is None or not stg["routes"] or not isinstance(project_id, int) or project_id <= 0:
        return None

    def query(hc):
        staff_ids = assignee_staff_ids(hc, project_id, office_default=office_default)
        if not staff_ids:
            return None
        routes = _route_for_staff(hc, stg, staff_ids)
        return routes[0] if routes else None

    return notify_homecare.read(query, None)


def _route_for_staff(hc, stg, staff_ids) -> list[str]:
    """Route ids reachable for the given staff through their verified external identities."""
    if not staff_ids:
        return []
    marks = ",".join("?" for _ in staff_ids)
    out = []
    for row in hc.execute(
            f"""SELECT kind,external_id FROM staff_identities
               WHERE staff_id IN ({marks}) AND ended_at IS NULL
               ORDER BY staff_id, identity_id""", staff_ids):
        prefix = {"slack_user": "slack:", "discord_user": "discord:",
                  "lineworks_user": "lineworks:"}.get(row[0])
        if prefix is None:
            continue
        route_id = stg["routes"].get(prefix + row[1])
        if route_id is not None and route_id not in out:
            out.append(route_id)
    return out


def _duty_routes_for_minute(hc, stg, minute) -> list[str]:
    import homecare_duties
    return _route_for_staff(hc, stg, homecare_duties.duty_staff_ids(hc, minute))


def duty_route_ids(cfg, now=None) -> list[str]:
    """Route ids of the staff on duty at ``now`` (epoch), empty outside duty windows.

    The duty window uses the office clock (JST); a window whose start is after its end
    spans midnight. The ledger being unreadable means no duty routing — the shared and
    assignee routes still carry the event.
    """
    stg = settings(cfg)
    if stg is None or not stg["routes"]:
        return []

    def query(hc):
        import time as time_mod
        from mcs_queries import JST
        import datetime
        local = datetime.datetime.fromtimestamp(now if now is not None else time_mod.time(), tz=JST)
        return _duty_routes_for_minute(hc, stg, local.hour * 60 + local.minute)

    return notify_homecare.read(query, [])


def audience_route_ids(cfg, project_id, *, now=None) -> list[str] | None:
    """Route ids that may currently carry this patient's thread updates, or None.

    The audience is the default route plus the current assignee's and duty routes.
    None means the feature is off or the ledger is unreadable — callers must treat
    that as fully in-audience (fail-open: a ledger hiccup never freezes a card).
    """
    stg = settings(cfg)
    if stg is None or not stg["routes"]:
        return None

    def query(hc):
        import time as time_mod
        import datetime
        from mcs_queries import JST
        ids = {"default"}
        for route_id in _route_for_staff(hc, stg, assignee_staff_ids(hc, project_id)):
            ids.add(route_id)
        local = datetime.datetime.fromtimestamp(now if now is not None else time_mod.time(), tz=JST)
        minute = local.hour * 60 + local.minute
        for route_id in _duty_routes_for_minute(hc, stg, minute):
            ids.add(route_id)
        return sorted(ids)

    return notify_homecare.read(query, None)


def shared_batch_audience_route_ids(cfg, now=None) -> list[str] | None:
    """Route ids that may currently carry a multi-resident batch card's updates.

    Facility/unit batches are shared-route delivery: the shared route and the
    current duty routes, never a resident's own assignee route. None means the
    feature is off or the ledger is unreadable (fail-open, as with one patient).
    """
    stg = settings(cfg)
    if stg is None or not stg["routes"]:
        return None
    def query(hc):
        import time as time_mod
        import datetime
        from mcs_queries import JST
        ids = {"default"}
        local = datetime.datetime.fromtimestamp(now if now is not None else time_mod.time(), tz=JST)
        for route_id in _duty_routes_for_minute(hc, stg, local.hour * 60 + local.minute):
            ids.add(route_id)
        return sorted(ids)

    return notify_homecare.read(query, None)


def card_may_update(cfg, card) -> bool:
    """Whether this card's route is still in the patient's audience.

    Only non-default routes ever leave the audience; unknown resolution is in-audience.
    """
    if not isinstance(cfg, dict) or settings(cfg) is None:
        return True
    try:
        route_id = card["route_id"]
    except (KeyError, IndexError):
        route_id = "default"
    if not isinstance(route_id, str) or not route_id or route_id == "default":
        return True
    pid = card["project_id"] if "project_id" in card.keys() else None
    if not isinstance(pid, int) or pid <= 0:
        return True
    from notify_card_identity import batch_groups
    groups = batch_groups(card)
    if groups is not None and len(groups) > 1:
        audience = shared_batch_audience_route_ids(cfg)
    else:
        audience = audience_route_ids(cfg, pid)
    if audience is None:
        return True
    return route_id in audience


def _assignee_routes(cfg, project_id) -> list[dict]:
    """Every route the patient's current assignees can be reached on, in order."""
    stg = settings(cfg)
    if stg is None or not stg["routes"] or not isinstance(project_id, int) or project_id <= 0:
        return []

    def query(hc):
        out = []
        for route_id in _route_for_staff(hc, stg, assignee_staff_ids(hc, project_id)):
            route = notify_scope.route_by_id(cfg, route_id)
            if route is not None:
                out.append(route)
        return out

    return notify_homecare.read(query, [])


def routes_for_event(cfg, project_id, *, always_pass: bool) -> list[dict]:
    """Canonical routes this event fans out to, default route first.

    Assignees present: their routes lead; the default route stays as a copy while
    ``shared`` is ``keep`` or the post must always pass. Unassigned or unresolved: the
    default route only. Duplicates collapse because several entries can share a scope.
    """
    default = notify_scope.default_route(cfg)
    stg = settings(cfg)
    out = []
    assignees = _assignee_routes(cfg, project_id) if stg is not None else []
    if assignees:
        out.extend(assignees)
        if always_pass or stg["shared"] == "keep":
            if default is not None and all(
                    notify_scope.route_scope(default) != notify_scope.route_scope(seen) for seen in out):
                out.append(default)
    elif default is not None:
        out.append(default)
    if stg is not None:
        for duty_id in duty_route_ids(cfg):
            route = notify_scope.route_by_id(cfg, duty_id)
            if route is not None and all(
                    notify_scope.route_scope(route) != notify_scope.route_scope(seen) for seen in out):
                out.append(route)
    return out

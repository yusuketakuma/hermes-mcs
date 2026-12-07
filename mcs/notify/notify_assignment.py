"""Route patient notifications to the assignee's route from the home-care care team (#546).

Resolution chain: MCS project -> linked home-care patient(s) -> active care_team staff ->
verified external identities -> ``notify.assignment.routes`` mapping (actor key -> route id).
Unassigned or unresolved patients fall back to the default route; the shared route keeps a
copy while ``shared`` is ``keep`` (default), and always-pass posts keep one either way.
"""
from __future__ import annotations

import sqlite3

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


def _open_homecare():
    import mcs_util
    import homecare_store
    path = homecare_store.default_path(mcs_util.HOME)
    if not path.exists():
        return None
    try:
        return homecare_store.connect_readonly(path)
    except (sqlite3.Error, RuntimeError, OSError):
        return None


def assigned_route_id(cfg, project_id) -> str | None:
    """The route id of the first care-team assignee reachable for this project, or None."""
    stg = settings(cfg)
    if stg is None or not stg["routes"] or not isinstance(project_id, int) or project_id <= 0:
        return None
    hc = _open_homecare()
    if hc is None:
        return None
    try:
        import homecare_links
        patient_ids = homecare_links.patients_of(hc, project_id)
        if not patient_ids:
            return None
        marks = ",".join("?" for _ in patient_ids)
        staff_ids = [row[0] for row in hc.execute(
            f"""SELECT DISTINCT t.staff_id FROM care_team t JOIN staff s USING(staff_id)
               WHERE t.patient_id IN ({marks}) AND t.ended_at IS NULL AND s.active=1
               ORDER BY t.staff_id""", patient_ids)]
        if not staff_ids:
            return None
        marks = ",".join("?" for _ in staff_ids)
        for row in hc.execute(
                f"""SELECT kind,external_id FROM staff_identities
                   WHERE staff_id IN ({marks}) AND ended_at IS NULL
                   ORDER BY staff_id, identity_id""", staff_ids):
            prefix = {"slack_user": "slack:", "discord_user": "discord:",
                      "lineworks_user": "lineworks:"}.get(row[0])
            if prefix is None:
                continue
            route_id = stg["routes"].get(prefix + row[1])
            if route_id is not None:
                return route_id
        return None
    except (sqlite3.Error, RuntimeError, OSError):
        return None
    finally:
        hc.close()


def routes_for_event(cfg, project_id, *, always_pass: bool) -> list[dict]:
    """Canonical routes this event fans out to, default route first.

    Assignee present: the assignee route leads; the default route stays as a copy while
    ``shared`` is ``keep`` or the post must always pass. Unassigned or unresolved: the
    default route only. Duplicates collapse because both entries can be the same route.
    """
    default = notify_scope.default_route(cfg)
    route_id = assigned_route_id(cfg, project_id)
    assignee = notify_scope.route_by_id(cfg, route_id) if route_id else None
    stg = settings(cfg)
    if assignee is None or stg is None:
        return [default] if default is not None else []
    out = [assignee]
    if always_pass or stg["shared"] == "keep":
        if default is not None \
                and notify_scope.route_scope(default) != notify_scope.route_scope(assignee):
            out.append(default)
    return out
